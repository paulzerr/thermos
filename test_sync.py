"""Meaningful regression cases for clock-independent history reconciliation."""
import asyncio
import io
import json
import struct
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sync import Sample, Store, occurrences
from downloader import THERMOS as Downloader, DatabaseBLEClient, RadioCleanupError, advertisement_sample, memo_sample
from thermos.data_grabber import DeviceStatus, MASTER_DEVICE_LIST
from bleak.exc import BleakDeviceNotFoundError, BleakError
from runtime import TerminalTable, file_logging


def scanner_stub(scan):
    class Scanner:
        def __init__(self, detection_callback, adapter):
            self.callback, self.adapter = detection_callback, adapter
        async def start(self):
            await scan(self.callback, adapter=self.adapter)
        async def stop(self):
            pass
    return Scanner


def values(start, end):
    return [Sample(2000 + i % 19, 4000 + i, 3000 - i % 7) for i in range(start, end)]


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'data.sqlite3')

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def ingest(self, samples, now, interval=60):
        download = self.store.start_download('T7', 'test', interval, now)
        return self.store.synchronize(download, samples)

    def history(self):
        return [tuple(r) for r in self.store.db.execute('SELECT * FROM history ORDER BY seq')]

    def test_initial_anchor_and_cadence(self):
        result = self.ingest(values(0, 100), 10000)
        rows = self.history()
        self.assertEqual(result['inserted'], 100)
        self.assertEqual(rows[0][2], 10000 - 99 * 60)
        self.assertEqual(rows[-1][2], 10000)
        self.assertTrue(all(r[6] == 'initial_estimate' for r in rows))

    def test_repeat_download_does_not_move_times(self):
        self.ingest(values(0, 100), 10000)
        before = self.history()
        result = self.ingest(values(0, 100), 20000)
        self.assertEqual(result['alignment'], 'unchanged')
        self.assertEqual(self.history(), before)

    def test_rolling_buffer_overlap_and_host_anchor(self):
        self.ingest(values(0, 100), 10000)
        before = self.history()
        result = self.ingest(values(30, 130), 11800)
        self.assertEqual(result['inserted'], 30)
        self.assertEqual(result['matched'], 70)
        self.assertEqual(self.history()[:100], before)
        self.assertEqual(self.history()[-1][2], 11800)

    def test_duplicate_values_are_separate_measurements(self):
        original = values(0, 100)
        self.ingest(original, 10000)
        result = self.ingest(original + [original[-1], original[-1]], 10120)
        self.assertEqual(result['inserted'], 2)
        self.assertEqual(len(self.history()), 102)

    def test_flat_history_is_not_falsely_synchronized(self):
        flat = [Sample(2000, 4000, 3000)] * 100
        self.ingest(flat, 10000)
        before = self.history()
        result = self.ingest(flat, 10120)
        self.assertEqual(result['alignment'], 'unmatched')
        self.assertEqual(self.history(), before)

    def test_conflicting_overlap_is_preserved_for_review(self):
        self.ingest(values(0, 100), 10000)
        incoming = values(0, 110)
        incoming[5] = Sample(999, 999, 999)
        result = self.ingest(incoming, 10600)
        self.assertEqual(result['alignment'], 'unmatched')
        self.assertEqual(len(self.history()), 100)

    def test_no_overlap_does_not_overwrite_old_history(self):
        self.ingest(values(0, 100), 10000)
        result = self.ingest(values(1000, 1100), 20000)
        self.assertEqual(result['alignment'], 'unmatched')
        self.assertEqual(len(self.history()), 100)

    def test_backwards_system_clock_is_not_silently_applied(self):
        self.ingest(values(0, 100), 10000)
        result = self.ingest(values(0, 110), 9000)
        self.assertEqual(result['alignment'], 'unmatched')
        self.assertEqual(len(self.history()), 100)

    def test_partial_packets_survive_reopening_database(self):
        batch = self.store.start_download('T7', 'test', 60, 10000)
        self.store.packet(batch, 1, 10001, b'partial packet')
        self.store.interrupted(batch, 'disconnected')
        with closing(sqlite3.connect(self.store.path)) as reopened:
            self.assertEqual(reopened.execute('SELECT payload FROM packets').fetchone()[0], b'partial packet')
            self.assertEqual(reopened.execute('SELECT status FROM downloads').fetchone()[0], 'partial')

    def test_timestamp_bytes_never_affect_memo_values(self):
        frame = b'\x35\x01\x00' + b'\x00' * 4 + struct.pack('<hHH', 2470, 4000, 3000)
        changed_clock = frame[:3] + b'\xff' * 4 + frame[7:]
        self.assertEqual(memo_sample(frame), memo_sample(changed_clock))
        self.assertEqual(memo_sample(frame).temperature, 2470)

    def test_known_live_frames(self):
        bthome = bytes.fromhex('4000ea016402a60903a00f')
        sample, _ = advertisement_sample({'0000fcd2-0000-1000-8000-00805f9b34fb': bthome})
        self.assertEqual(sample.temperature, 2470)
        pvvx = bytes.fromhex('29697838c1a47809ec10290c64f105')
        sample, _ = advertisement_sample({'0000181a-0000-1000-8000-00805f9b34fb': pvvx})
        self.assertEqual(sample.temperature, 2424)
        self.assertEqual(sample.battery, 3113)

    def test_overlapping_subsequence_matches(self):
        self.assertEqual(occurrences([1, 1, 1, 1], [1, 1]), [0, 1, 2])

    def test_config_preserves_new_entrypoint_import(self):
        folder = Path(__file__).resolve().parent
        code = f"import sys; sys.path.insert(0, {str(folder)!r}); import config, grab_data; print(grab_data.__file__)"
        imported = subprocess.check_output([sys.executable, '-c', code], cwd=folder.parent, text=True).strip()
        self.assertEqual(Path(imported).resolve(), folder / 'grab_data.py')


class BluetoothCompletionTests(unittest.IsolatedAsyncioTestCase):
    async def test_complete_read_survives_disconnect_cleanup_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'data.sqlite3')
            writes = []
            class Client:
                is_connected = False
                services = SimpleNamespace(get_service=lambda _: SimpleNamespace(
                    get_characteristic=lambda _: SimpleNamespace(uuid='history')))
                def __init__(self, *args, **kwargs):
                    pass
                async def connect(self, **kwargs):
                    self.is_connected = True
                async def start_notify(self, uuid, callback):
                    self.callback = callback
                    # A reconnect can expose residual packets from an older read.
                    # Journal them, but do not mix them into the new request.
                    callback(None, b'\x35\x01\x00' + b'\x00'*4 + struct.pack('<hHH', 999, 999, 999))
                async def stop_notify(self, uuid):
                    self.notifications_stopped = True
                async def write_gatt_char(self, uuid, payload):
                    writes.append(payload)
                    for i in range(1, 10):
                        frame = b'\x35' + i.to_bytes(2, 'little') + b'\xff'*4 + struct.pack('<hHH', 2000+i, 4000, 3000)
                        self.callback(None, frame)
                    self.callback(None, b'\x35\x00\x00')
                async def disconnect(self):
                    self_test.assertTrue(self.notifications_stopped)
                    self.is_connected = False
                    raise EOFError('cleanup failed after successful history')
            ble = DatabaseBLEClient(service_uuid='service', char_uuid='history',
                scan_timeout=1, connect_timeout=1, idle_timeout=1, retry_pause=0,
                max_connect_retries=1, serialize_scan=True)
            ble.store, ble.intervals, ble.results = store, {'T7': 60}, {}
            ble.adapter, ble.log_event = None, lambda *args, **kwargs: None
            self_test = self
            try:
                with patch('downloader.BleakClient', Client):
                    rows = await ble.connect_and_read(DeviceStatus('T7'), SimpleNamespace(address='test'))
                self.assertEqual(len(rows), 9)
                self.assertEqual(writes, [struct.pack('<BHH', 0x35, 2880, 0)])
                self.assertEqual(store.db.execute('SELECT count(*) FROM history').fetchone()[0], 9)
                self.assertEqual(store.db.execute('SELECT status FROM downloads').fetchone()[0], 'complete')
            finally:
                store.close()


class RecentHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / 'data.sqlite3')
        self.ble = DatabaseBLEClient(service_uuid='s', char_uuid='c', scan_timeout=1,
            connect_timeout=1, idle_timeout=0.01, retry_pause=0, max_connect_retries=1, serialize_scan=True)
        self.events = []
        self.ble.store, self.ble.results, self.ble.intervals = self.store, {}, {'T7': 60}
        self.ble.log_event = lambda name, **fields: self.events.append((name, fields))

    async def asyncTearDown(self):
        self.store.close()
        self.tmp.cleanup()

    async def test_count_uses_host_age_plus_hour_and_overlap_or_two_days_for_empty_database(self):
        self.assertEqual(self.ble.history_count('T7'), 2880)
        download = self.store.start_download('T7', 'test', 60, 100000)
        self.store.synchronize(download, values(0, 100))
        with patch('downloader.time.time', return_value=100600):
            self.assertEqual(self.ble.history_count('T7'), 134)
        with patch('downloader.time.time', return_value=1e10):
            self.assertEqual(self.ble.history_count('T7'), 65535)

    async def test_insufficient_overlap_expands_on_same_connection_and_preserves_old_times(self):
        initial = self.store.start_download('T7', 'test', 60, 100000)
        self.store.synchronize(initial, values(0, 100))
        before = [tuple(r) for r in self.store.db.execute('SELECT * FROM history ORDER BY seq')]
        writes = []
        class Client:
            is_connected = True
            address = 'test'
            services = SimpleNamespace(get_service=lambda _: SimpleNamespace(
                get_characteristic=lambda _: SimpleNamespace(uuid='c')))
            async def start_notify(client, uuid, callback):
                client.callback = callback
            async def stop_notify(client, uuid):
                pass
            async def write_gatt_char(client, uuid, payload):
                writes.append(payload)
                count = int.from_bytes(payload[1:3], 'little')
                for i, sample in enumerate(reversed(values(0, 110)[-count:]), 1):
                    # The bogus device clock cannot influence matching or ordering.
                    client.callback(None, b'\x35' + i.to_bytes(2, 'little') + b'\xff'*4
                                    + struct.pack('<hHH', *sample.key))
                client.callback(None, b'\x35\x00\x00')
        batch = self.store.start_download('T7', 'test', 60, 100600)
        with patch.object(self.ble, 'history_count', return_value=64):
            rows = await self.ble.read_history(DeviceStatus('T7'), Client(), batch)
        self.assertEqual([int.from_bytes(p[1:3], 'little') for p in writes], [64, 128])
        self.assertEqual(len(rows), 110)
        self.assertEqual(self.ble.results['T7']['inserted'], 10)
        self.assertEqual(self.ble.results['T7']['matched'], 100)
        self.assertEqual([tuple(r) for r in self.store.db.execute('SELECT * FROM history ORDER BY seq LIMIT 100')], before)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM packets').fetchone()[0], 176)

    async def test_short_complete_history_cannot_be_expanded_forever_when_no_match_exists(self):
        batch = self.store.start_download('T7', 'test', 60)
        self.ble.results['T7'] = {'alignment': 'unmatched', 'detail': 'no overlap'}
        self.ble._read_history = AsyncMock(return_value=values(0, 9))
        with patch.object(self.ble, 'history_count', return_value=64):
            rows = await self.ble.read_history(DeviceStatus('T7'), SimpleNamespace(address='test'), batch)
        self.assertEqual(len(rows), 9)
        self.ble._read_history.assert_awaited_once()

    async def test_interrupted_expansion_marks_its_own_download_and_retains_previous_attempt(self):
        initial = self.store.start_download('T7', 'test', 60, 100000)
        self.store.synchronize(initial, values(0, 100))
        batch = self.store.start_download('T7', 'test', 60, 100600)
        calls = 0
        async def read(status, client, download_id, count):
            nonlocal calls
            calls += 1
            if calls == 1:
                rows = values(1000, 1000 + count)
                self.ble.results['T7'] = self.store.synchronize(download_id, rows)
                return rows
            self.store.packet(download_id, 1, 100601, b'partial expansion')
            raise ConnectionError('expanded transfer disconnected')
        self.ble._read_history = AsyncMock(side_effect=read)
        with patch.object(self.ble, 'history_count', return_value=64), self.assertRaises(ConnectionError):
            await self.ble.read_history(DeviceStatus('T7'), SimpleNamespace(address='test'), batch)
        records = self.store.db.execute('SELECT status,alignment FROM downloads WHERE id>=? ORDER BY id', (batch,)).fetchall()
        self.assertEqual([tuple(r) for r in records], [('complete', 'unmatched'), ('partial', None)])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM history').fetchone()[0], 100)

    async def test_interrupted_transfer_does_not_merge_a_prefix(self):
        class Client:
            is_connected = True
            services = SimpleNamespace(get_service=lambda _: SimpleNamespace(
                get_characteristic=lambda _: SimpleNamespace(uuid='c')))
            async def start_notify(client, uuid, callback):
                client.callback = callback
            async def stop_notify(client, uuid):
                pass
            async def write_gatt_char(client, uuid, payload):
                client.callback(None, b'\x35\x01\x00' + b'\0'*4 + struct.pack('<hHH', 2000, 4000, 3000))
                client.is_connected = False
        batch = self.store.start_download('T7', 'test', 60)
        with self.assertRaises(ConnectionError):
            await self.ble._read_history(DeviceStatus('T7'), Client(), batch, 64)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM history').fetchone()[0], 0)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM packets').fetchone()[0], 1)


class BluetoothDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.targets = [d for d in MASTER_DEVICE_LIST if d['id'] in ('T7', 'T8')]
        self.target = self.targets[0]
        self.manager_patch = patch('bleak.backends.bluezdbus.manager.get_global_bluez_manager',
                                   AsyncMock(return_value=SimpleNamespace(_properties={})))
        self.manager_patch.start()
        self.runner = Downloader({'devices': self.targets, 'data_dir': self.tmp.name,
            'output_filename': 'test.sqlite3', 'sample_seconds': {'T7': 1800, 'T8': 1800},
            'retry_pause': 0, 'adapter': 'hci0', 'scan_timeout': 0.001})
        await self.runner.init_output()
        self.runner.status_by_id = {d['id']: DeviceStatus(d['id']) for d in self.targets}
        self.runner.results.update({d['id']: {'inserted': 0, 'alignment': 'unchanged'} for d in self.targets})
        self.runner.ble.connect_and_read = AsyncMock(return_value=[Sample(2000, 4000, 3000)])

    async def asyncTearDown(self):
        if self.runner.scanner is not None:
            await self.runner.scanner.stop()
        self.runner.store.close()
        self.manager_patch.stop()
        self.tmp.cleanup()

    async def test_one_shared_scan_remembers_all_known_sensors_and_reuses_them(self):
        starts = []
        async def scan(detect, **kwargs):
            starts.append(kwargs['adapter'])
            self.assertFalse(detect(SimpleNamespace(address='other', name='other'),
                SimpleNamespace(local_name=None, rssi=-50, service_data={})))
            for target in self.targets:
                self.assertTrue(detect(SimpleNamespace(address=target['mac'], name=None),
                    SimpleNamespace(local_name=None, rssi=-60, service_data={})))
        with patch('downloader.BleakScanner', scanner_stub(scan)):
            await asyncio.gather(*(self.runner.run_single(t) for t in self.targets))
            await self.runner.run_single(self.target)
        self.assertEqual(starts, ['hci0'])
        self.assertEqual(self.runner.ble.connect_and_read.await_count, 2)
        self.assertTrue(all(s.done for s in self.runner.status_by_id.values()))

    async def test_name_and_mac_matches_do_not_require_decodable_temperature(self):
        async def scan(detect, **kwargs):
            self.assertTrue(detect(SimpleNamespace(address=self.target['mac'], name=None),
                SimpleNamespace(local_name=None, rssi=-61, service_data={})))
            self.assertTrue(detect(SimpleNamespace(address='alternate', name=None),
                SimpleNamespace(local_name=self.targets[1]['bt_name'], rssi=-62, service_data={})))
        with patch('downloader.BleakScanner', scanner_stub(scan)), \
             patch('downloader.advertisement_sample', side_effect=ValueError('bad payload')):
            await asyncio.gather(*(self.runner.run_single(t) for t in self.targets))
        self.assertTrue(all(s.done for s in self.runner.status_by_id.values()))
        self.assertIn('bad payload', self.runner.seen['T7']['decode_error'])

    async def test_forgotten_cached_device_is_rediscovered_on_the_same_adapter(self):
        cached = SimpleNamespace(address=self.target['mac'], name=None)
        self.runner.device_cache['T7'] = cached
        self.runner.found['T7'].set()
        calls = 0
        async def read(status, device):
            nonlocal calls
            calls += 1
            if calls == 1:
                asyncio.get_running_loop().call_later(0.01, self.runner.detect, cached,
                    SimpleNamespace(local_name=None, rssi=-61, service_data={}))
                raise BleakError("device 'dev_A4_C1_38_09_D2_A3' not found")
            return [Sample(2000, 4000, 3000)]
        self.runner.ble.connect_and_read.side_effect = read
        starts = []
        async def scan(detect, **kwargs):
            starts.append(kwargs['adapter'])
            detect(cached, SimpleNamespace(local_name=None, rssi=-61, service_data={}))
        with patch('downloader.BleakScanner', scanner_stub(scan)):
            await asyncio.wait_for(self.runner.run_single(self.target), 2)
        self.assertEqual(starts, ['hci0'])
        self.assertEqual(self.runner.ble.connect_and_read.await_count, 2)
        events = [json.loads(l)['event'] for l in self.runner.events_log.read_text().splitlines()]
        self.assertIn('device_cache_invalidated', events)

    async def test_warm_cache_starts_one_background_refresh_without_waiting_for_new_sightings(self):
        for target in self.targets:
            self.runner.device_cache[target['id']] = SimpleNamespace(address=target['mac'], name=None)
            self.runner.found[target['id']].set()
        starts = []
        async def scan(detect, **kwargs):
            starts.append(kwargs['adapter'])
            # No advertisements: known objects must still connect immediately.
        with patch('downloader.BleakScanner', scanner_stub(scan)):
            await asyncio.wait_for(asyncio.gather(*(self.runner.run_single(t) for t in self.targets)), 1)
        self.assertEqual(starts, ['hci0'])
        self.assertTrue(all(s.done for s in self.runner.status_by_id.values()))

    async def test_silence_other_devices_and_scanner_errors_are_logged(self):
        async def silent(detect, **kwargs):
            pass
        async def others(detect, **kwargs):
            detect(SimpleNamespace(address='other', name=None),
                   SimpleNamespace(local_name=None, rssi=-70, service_data={}))
        async def broken(detect, **kwargs):
            raise RuntimeError('scanner unavailable')
        for scan in (silent, others, broken):
            if self.runner.scanner is not None:
                await self.runner.scanner.stop()
                self.runner.scanner = None
            with patch('downloader.BleakScanner', scanner_stub(scan)):
                if scan is broken:
                    with self.assertRaises(RuntimeError):
                        await self.runner.discover(self.target)
                else:
                    self.assertIsNone(await self.runner.discover(self.target))
        reports = [json.loads(l) for l in self.runner.discovery_log.read_text().splitlines()]
        self.assertEqual([r['outcome'] for r in reports],
                         ['no_advertisements', 'target_not_seen', 'scan_error'])

    async def test_bluez_cache_is_reused_only_from_the_selected_adapter(self):
        props = {'Address': self.target['mac'], 'Name': self.target['bt_name']}
        other = {'Address': self.targets[1]['mac'], 'Name': self.targets[1]['bt_name']}
        manager = SimpleNamespace(_properties={
            '/org/bluez/hci0/dev_cached': {'org.bluez.Device1': props},
            '/org/bluez/hci1/dev_other': {'org.bluez.Device1': other}})
        runner = Downloader(self.runner.config)
        with patch('bleak.backends.bluezdbus.manager.get_global_bluez_manager', AsyncMock(return_value=manager)):
            await runner.init_output()
        try:
            self.assertEqual(list(runner.device_cache), ['T7'])
            self.assertEqual(runner.device_cache['T7'].details['path'], '/org/bluez/hci0/dev_cached')
        finally:
            runner.store.close()

    async def test_shared_scan_keeps_waiting_cache_entries_fresh_until_every_sensor_connects(self):
        self.runner.device_cache.update({d['id']: SimpleNamespace(address=d['mac']) for d in self.targets})
        scanner = SimpleNamespace(stop=AsyncMock())
        self.runner.scanner = scanner
        self.runner.keep_scanning.add('T7')
        await self.runner.pause_scanning()
        scanner.stop.assert_not_awaited()
        self.runner.status_by_id['T7'].connected = True
        await self.runner.pause_scanning('T7')
        scanner.stop.assert_not_awaited()
        self.runner.status_by_id['T8'].connected = True
        await self.runner.pause_scanning('T8')
        scanner.stop.assert_awaited_once()
        self.assertIsNone(self.runner.scanner)

    def test_t1_uses_observed_mac_address(self):
        self.assertEqual(next(d for d in MASTER_DEVICE_LIST if d['id'] == 'T1')['mac'], 'A4:C1:38:4A:EA:F7')


class BluetoothQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.manager_patch = patch('bleak.backends.bluezdbus.manager.get_global_bluez_manager',
                                   AsyncMock(return_value=SimpleNamespace(_properties={})))
        self.manager_patch.start()

    async def asyncTearDown(self):
        self.manager_patch.stop()

    async def test_downloads_overlap_but_never_exceed_configured_slots_or_restart_done_sensors(self):
        with tempfile.TemporaryDirectory() as tmp:
            targets = [d for d in MASTER_DEVICE_LIST if d['id'] in ('T1', 'T3', 'T4', 'T6', 'T7', 'T8')]
            runner = Downloader({'devices': targets, 'data_dir': tmp, 'parallel_devices': 3,
                'sample_seconds': {d['id']: 1800 for d in targets}, 'adapter': 'hci0', 'retry_pause': 0})
            await runner.init_output()
            runner.status_by_id = {d['id']: DeviceStatus(d['id']) for d in targets}
            active, peak, attempts = 0, 0, []
            async def scan(detect, **kwargs):
                for target in targets:
                    detect(SimpleNamespace(address=target['mac'], name=None),
                           SimpleNamespace(local_name=None, rssi=-60, service_data={}))
            async def read(status, device):
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                attempts.append(status.device_id)
                try:
                    await asyncio.sleep(0.01)
                    if status.device_id == 'T1' and attempts.count('T1') == 1:
                        raise TimeoutError('first attempt failed')
                    runner.results[status.device_id] = {'inserted': 0, 'alignment': 'unchanged'}
                    return [Sample(2000, 4000, 3000)]
                finally:
                    active -= 1
            runner.ble.connect_and_read = AsyncMock(side_effect=read)
            try:
                with patch('downloader.BleakScanner', scanner_stub(scan)):
                    await asyncio.wait_for(asyncio.gather(*(runner.run_single(t) for t in targets)), 2)
                self.assertEqual(peak, 3)
                self.assertEqual(len(attempts), 7)
                self.assertTrue(all(s.done for s in runner.status_by_id.values()))
                await runner.run_single(targets[0])
                self.assertEqual(len(attempts), 7)
            finally:
                if runner.scanner:
                    await runner.scanner.stop()
                runner.store.close()

    async def test_failed_radio_cleanup_prevents_queued_sensors_from_starting(self):
        with tempfile.TemporaryDirectory() as tmp:
            targets = [d for d in MASTER_DEVICE_LIST if d['id'] in ('T7', 'T8')]
            runner = Downloader({'devices': targets, 'data_dir': tmp, 'parallel_devices': 1,
                'sample_seconds': {'T7': 1800, 'T8': 1800}, 'adapter': 'hci0', 'retry_pause': 0})
            await runner.init_output()
            runner.status_by_id = {d['id']: DeviceStatus(d['id']) for d in targets}
            async def scan(detect, **kwargs):
                for target in targets:
                    detect(SimpleNamespace(address=target['mac'], name=None),
                           SimpleNamespace(local_name=None, rssi=-60, service_data={}))
            runner.ble.connect_and_read = AsyncMock(side_effect=RadioCleanupError('still connected'))
            try:
                with patch('downloader.BleakScanner', scanner_stub(scan)):
                    results = await asyncio.gather(*(runner.run_single(t) for t in targets), return_exceptions=True)
                self.assertTrue(all(isinstance(r, RadioCleanupError) for r in results))
                self.assertEqual(runner.ble.connect_and_read.await_count, 1)
            finally:
                if runner.scanner:
                    await runner.scanner.stop()
                runner.store.close()

    async def test_connects_take_turns_while_connected_sensors_download(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'data.sqlite3')
            ble = DatabaseBLEClient(service_uuid='s', char_uuid='c', scan_timeout=1,
                connect_timeout=1, idle_timeout=1, retry_pause=0, max_connect_retries=1, serialize_scan=True)
            connecting, reading, peak_connecting, peak_reading = 0, 0, 0, 0
            adapters = []
            class Client:
                is_connected = False
                def __init__(self, device, **kwargs):
                    self.address = device.address
                    adapters.append(kwargs['adapter'])
                async def connect(client, **kwargs):
                    nonlocal connecting, peak_connecting
                    connecting += 1
                    peak_connecting = max(peak_connecting, connecting)
                    await asyncio.sleep(0.01)
                    connecting -= 1
                    client.is_connected = True
                async def disconnect(client):
                    client.is_connected = False
            async def read(status, client, download_id):
                nonlocal reading, peak_reading
                reading += 1
                peak_reading = max(peak_reading, reading)
                await asyncio.sleep(0.04)
                reading -= 1
                return [Sample(2000, 4000, 3000)]
            ble.adapter, ble.store, ble.intervals = 'hci0', store, {'T7': 1800, 'T8': 1800}
            ble.log_event = lambda *args, **fields: None
            ble.read_history = AsyncMock(side_effect=read)
            try:
                with patch('downloader.BleakClient', Client):
                    await asyncio.gather(*(ble.connect_and_read(DeviceStatus(s), SimpleNamespace(address=s)) for s in ('T7', 'T8')))
                self.assertEqual(peak_connecting, 1)
                self.assertEqual(peak_reading, 2)
                self.assertEqual(adapters, ['hci0', 'hci0'])
            finally:
                store.close()


class RuntimeTests(unittest.TestCase):
    def test_collection_takes_deployment_lock_before_application_imports(self):
        import builtins
        import fcntl
        import grab_data
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / 'output'
            output.mkdir()
            original_import = builtins.__import__
            def guarded_import(name, *args, **kwargs):
                self.assertNotIn(name, ('config', 'downloader', 'plotter', 'runtime', 'outside_weather'))
                return original_import(name, *args, **kwargs)
            with (output / 'grab_data.lock').open('a') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with patch('grab_data.APP_ROOT', Path(tmp)), patch('builtins.__import__', guarded_import), self.assertRaises(SystemExit):
                    grab_data.main()

    def test_machine_settings_override_defaults_without_replacing_other_plot_settings(self):
        import runpy
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = Path(__file__).with_name('config.py')
            (root / 'config.py').write_text(source.read_text())
            (root / 'config.local.json').write_text(json.dumps({'adapter': 'hci0', 'plot': {'start_date': '2026-12-05'}}))
            config = runpy.run_path(str(root / 'config.py'))['CONFIG']
            self.assertEqual(config['adapter'], 'hci0')
            self.assertEqual(config['plot']['start_date'], '2026-12-05')
            self.assertEqual(config['plot']['days'], 7)
            self.assertEqual(config['parallel_devices'], 3)

    def test_entrypoint_sends_download_and_plot_messages_to_files(self):
        import grab_data
        with tempfile.TemporaryDirectory() as tmp:
            config = {'data_dir': tmp}
            def download(instance_config):
                print('download diagnostic')
                instance_config['terminal_table'].render(
                    [DeviceStatus('T7', done=True, connect_try=2)], final=True)
                return 'test.sqlite3'
            def plot():
                print('plot diagnostic')
                return 'temperature.png', None, None
            stream = io.StringIO()
            with patch('grab_data.APP_ROOT', Path(tmp)), patch('config.CONFIG', config), patch('sys.stdout', stream), \
                 patch('outside_weather.collect_outside_temperature') as weather, \
                 patch('downloader.THERMOS') as downloader, patch('plotter.THERMOS') as plotter:
                downloader.side_effect = lambda cfg: SimpleNamespace(download=lambda: download(cfg))
                plotter.return_value.plot.side_effect = plot
                grab_data.main()
                weather.assert_called_once()
                self.assertIn('run_dir', weather.call_args.args[0])
            self.assertEqual(stream.getvalue().count('CONNECT'), 1)
            self.assertNotIn('diagnostic', stream.getvalue())
            log = next(Path(tmp).glob('runs/*/run.log')).read_text()
            self.assertIn('download diagnostic', log)
            self.assertIn('plot diagnostic', log)

    def test_terminal_header_is_drawn_once_and_finished_connections_show_success(self):
        stream = io.StringIO()
        stream.isatty = lambda: True
        table = TerminalTable(stream)
        status = DeviceStatus('T7', connect_try=3, state='connecting')
        table.render([status])
        status.saved, status.connection_succeeded, status.state = True, True, 'disconnecting'
        table.render([status])
        self.assertIn('disconnecting', stream.getvalue())
        self.assertIn('done', stream.getvalue())
        status.done, status.connected = True, False
        table.render([status], final=True)
        table.close()
        output = stream.getvalue()
        self.assertEqual(output.count('CONNECT'), 1)
        self.assertIn('ok (3)', output)
        self.assertIn('\x1b[1F', output)

    def test_redirected_output_has_only_one_final_table(self):
        stream = io.StringIO()
        table = TerminalTable(stream)
        table.render([DeviceStatus('T7')])
        self.assertEqual(stream.getvalue(), '')
        table.render([DeviceStatus('T7', done=True, connect_try=1)], final=True)
        self.assertEqual(stream.getvalue().count('CONNECT'), 1)

    def test_unmatched_history_is_not_reported_as_a_successful_merge(self):
        stream = io.StringIO()
        table = TerminalTable(stream)
        table.render([DeviceStatus('T7', done=True, state='unmatched', connect_try=1)], final=True)
        self.assertIn('unmatched', stream.getvalue())
        self.assertIn('not merged', stream.getvalue())

    def test_prints_errors_and_library_diagnostics_are_saved_only_to_file(self):
        import logging
        logging.getLogger('bleak').isEnabledFor(logging.DEBUG)
        with tempfile.TemporaryDirectory() as tmp:
            with file_logging(Path(tmp)):
                print('printed diagnostic')
                print('stderr diagnostic', file=sys.stderr)
                logging.getLogger('bleak').debug('Bluetooth diagnostic')
            text = (Path(tmp) / 'run.log').read_text()
            self.assertIn('printed diagnostic', text)
            self.assertIn('stderr diagnostic', text)
            self.assertIn('Bluetooth diagnostic', text)


if __name__ == '__main__':
    unittest.main()
