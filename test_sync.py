"""Meaningful regression cases for clock-independent history reconciliation."""
import asyncio
import io
import json
import struct
import sqlite3
import subprocess
import tempfile
import unittest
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
        with sqlite3.connect(self.store.path) as reopened:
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
                async def connect(self):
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
                self.assertEqual(writes, [b'\x35\xff\xff\x00\x00'])
                self.assertEqual(store.db.execute('SELECT count(*) FROM history').fetchone()[0], 9)
                self.assertEqual(store.db.execute('SELECT status FROM downloads').fetchone()[0], 'complete')
            finally:
                store.close()


class BluetoothDiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.target = next(d for d in MASTER_DEVICE_LIST if d['id'] == 'T7')
        self.runner = Downloader({
            'devices': [self.target], 'data_dir': self.tmp.name,
            'output_filename': 'test.sqlite3', 'sample_seconds': {'T7': 1800},
            'retry_pause': 0, 'adapter': 'hci0',
            'scan_timeout': 0.001,
        })
        await self.runner.init_output()
        self.runner.status_by_id = {'T7': DeviceStatus('T7')}
        self.runner.results = {'T7': {'inserted': 0, 'alignment': 'unchanged'}}
        self.runner.ble.connect_and_read = AsyncMock(return_value=[Sample(2000, 4000, 3000)])
        # A correct MAC must suffice even when no name is advertised.
        self.device = SimpleNamespace(address=self.target['mac'], name=None)

    async def asyncTearDown(self):
        self.runner.store.close()
        self.tmp.cleanup()

    def reports(self):
        return [json.loads(line) for line in self.runner.discovery_log.read_text().splitlines()]

    async def test_matching_mac_connects_with_or_without_temperature(self):
        cases = [({}, False),
                 ({'0000fcd2': bytes.fromhex('400164')}, False),  # Battery only.
                 ({'unknown-service': b'unknown payload'}, False),
                 ({'0000fcd2': bytes.fromhex('4002a609')}, True)]
        for service_data, decoded in cases:
            with self.subTest(service_data=service_data):
                self.runner.status_by_id['T7'].done = False
                async def scan(detect, **kwargs):
                    self.assertEqual(kwargs['adapter'], 'hci0')
                    advertisement = SimpleNamespace(local_name=None, rssi=-61, service_data=service_data)
                    self.assertTrue(detect(self.device, advertisement))
                    return self.device
                with patch('downloader.BleakScanner', scanner_stub(scan)):
                    await self.runner.run_single(self.target)
                report = self.reports()[-1]
                self.assertEqual(report['outcome'], 'found')
                self.assertEqual(report['target_events'], 1)
                self.assertEqual(report['last_target_rssi_dbm'], -61)
                self.assertEqual(report['temperature_decoded'], decoded)
        self.assertEqual(self.runner.ble.connect_and_read.await_count, len(cases))
        self.assertEqual(self.runner.store.db.execute('SELECT count(*) FROM live').fetchone()[0], 1)

    async def test_decoder_failure_does_not_block_discovery(self):
        async def scan(detect, **kwargs):
            self.assertTrue(detect(self.device, SimpleNamespace(
                local_name=None, rssi=-70, service_data={})))
            return self.device
        with patch('downloader.BleakScanner', scanner_stub(scan)), \
             patch('downloader.advertisement_sample', side_effect=ValueError('bad payload')):
            await self.runner.run_single(self.target)
        self.runner.ble.connect_and_read.assert_awaited_once()
        report = self.reports()[0]
        self.assertEqual(report['outcome'], 'found')
        self.assertIn('bad payload', report['decode_error'])

    async def test_diagnostics_distinguish_silence_other_devices_and_scanner_errors(self):
        attempt = 0
        async def scan(detect, **kwargs):
            nonlocal attempt
            attempt += 1
            if attempt == 1:
                return None
            if attempt == 2:
                self.assertFalse(detect(SimpleNamespace(address='other', name='other'),
                    SimpleNamespace(local_name='other', rssi=-50, service_data={})))
                return None
            if attempt == 3:
                raise RuntimeError('scanner unavailable')
            self.assertTrue(detect(self.device, SimpleNamespace(
                local_name=None, rssi=-62, service_data={})))
            return self.device
        with patch('downloader.BleakScanner', scanner_stub(scan)):
            await self.runner.run_single(self.target)
        reports = self.reports()
        self.assertEqual([r['outcome'] for r in reports],
                         ['no_advertisements', 'target_not_seen', 'scan_error', 'found'])
        self.assertEqual([r['advertisement_events'] for r in reports], [0, 1, 0, 1])
        self.assertEqual([r['unique_devices'] for r in reports], [0, 1, 0, 1])
        self.assertIsNone(reports[1]['last_target_seen_at'])
        self.assertIn('scanner unavailable', reports[2]['scan_error'])
        self.runner.ble.connect_and_read.assert_awaited_once()

    async def test_last_sighting_survives_unsuccessful_retry(self):
        attempt = 0
        self.runner.ble.connect_and_read.side_effect = [BleakDeviceNotFoundError(self.target['mac']), [Sample(2000, 4000, 3000)]]
        async def scan(detect, **kwargs):
            nonlocal attempt
            attempt += 1
            if attempt == 2:
                return None
            self.assertTrue(detect(self.device, SimpleNamespace(
                local_name=None, rssi=-60 - attempt, service_data={})))
            return self.device
        with patch('downloader.BleakScanner', scanner_stub(scan)):
            await self.runner.run_single(self.target)
        first, absent, last = self.reports()
        self.assertEqual(absent['last_target_seen_at'], first['last_target_seen_at'])
        self.assertEqual(absent['last_target_rssi_dbm'], -61)
        self.assertEqual(last['last_target_rssi_dbm'], -63)
        self.assertEqual(absent['outcome'], 'no_advertisements')

    async def test_generic_device_not_found_rediscovers_and_keeps_scan_active_until_connected(self):
        active, states = False, []
        device = self.device
        class Scanner:
            def __init__(self, detection_callback, adapter):
                self.callback = detection_callback
            async def start(self):
                nonlocal active
                active = True
                self.callback(device, SimpleNamespace(local_name=None, rssi=-60, service_data={}))
            async def stop(self):
                nonlocal active
                active = False
        async def read(status, device, stop_scanning):
            states.append(active)
            if len(states) == 1:
                # This exact form came from the installed BlueZ backend.
                raise BleakError("device 'dev_A4_C1_38_09_D2_A3' not found")
            await stop_scanning()
            return [Sample(2000, 4000, 3000)]
        self.runner.ble.connect_and_read.side_effect = read
        with patch('downloader.BleakScanner', Scanner):
            await asyncio.wait_for(self.runner.run_single(self.target), 2)
        self.assertEqual(states, [False, True])
        self.assertEqual(len(self.reports()), 2)
        self.assertTrue(self.runner.status_by_id['T7'].done)
        self.assertFalse(active)

    async def test_advertised_name_remains_a_discovery_fallback(self):
        async def scan(detect, **kwargs):
            device = SimpleNamespace(address='alternate-address', name=None)
            self.assertTrue(detect(device, SimpleNamespace(
                local_name=self.target['bt_name'], rssi=-68, service_data={})))
            return device
        with patch('downloader.BleakScanner', scanner_stub(scan)):
            await self.runner.run_single(self.target)
        self.runner.ble.connect_and_read.assert_awaited_once()
        self.assertEqual(self.reports()[0]['outcome'], 'found')

    def test_t1_uses_observed_mac_address(self):
        t1 = next(d for d in MASTER_DEVICE_LIST if d['id'] == 'T1')
        self.assertEqual(t1['mac'], 'A4:C1:38:4A:EA:F7')


class BluetoothQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_radio_cleanup_prevents_other_queued_sensors_from_starting(self):
        with tempfile.TemporaryDirectory() as tmp:
            targets = [d for d in MASTER_DEVICE_LIST if d['id'] in ('T7', 'T8')]
            runner = Downloader({'devices': targets, 'data_dir': tmp,
                                 'sample_seconds': {'T7': 1800, 'T8': 1800},
                                 'adapter': 'hci0', 'retry_pause': 0})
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
                runner.store.close()

    async def test_radio_is_exclusive_retries_are_fair_and_done_sensors_never_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            targets = [d for d in MASTER_DEVICE_LIST if d['id'] in ('T7', 'T8')]
            runner = Downloader({'devices': targets, 'data_dir': tmp,
                                 'sample_seconds': {'T7': 1800, 'T8': 1800},
                                 'adapter': 'hci0', 'retry_pause': 0})
            await runner.init_output()
            runner.status_by_id = {d['id']: DeviceStatus(d['id']) for d in targets}
            order, active, peak = [], 0, 0
            async def scan(detect, **kwargs):
                for target in targets:
                    detect(SimpleNamespace(address=target['mac'], name=None),
                           SimpleNamespace(local_name=None, rssi=-60, service_data={}))
            async def read(status, device, stop_scanning):
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                order.append(status.device_id)
                try:
                    await stop_scanning()
                    await asyncio.sleep(0.01)
                    if order == ['T7']:
                        raise TimeoutError('first attempt failed')
                    runner.results[status.device_id] = {'inserted': 0, 'alignment': 'unchanged'}
                    return [Sample(2000, 4000, 3000)]
                finally:
                    active -= 1
            runner.ble.connect_and_read = AsyncMock(side_effect=read)
            try:
                with patch('downloader.BleakScanner', scanner_stub(scan)):
                    await asyncio.wait_for(asyncio.gather(*(runner.run_single(t) for t in targets)), 2)
                self.assertEqual(order, ['T7', 'T8', 'T7'])
                self.assertEqual(peak, 1)
                self.assertTrue(all(s.done for s in runner.status_by_id.values()))
                await runner.run_single(targets[0])
                self.assertEqual(order, ['T7', 'T8', 'T7'])
            finally:
                runner.store.close()

    async def test_scan_remains_active_until_connect_and_stops_before_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'data.sqlite3')
            ble = DatabaseBLEClient(service_uuid='s', char_uuid='c', scan_timeout=1,
                connect_timeout=1, idle_timeout=1, retry_pause=0, max_connect_retries=1, serialize_scan=True)
            events, active = [], True
            class Client:
                is_connected = False
                def __init__(self, device, **kwargs):
                    self.device = device
                async def connect(client):
                    self.assertTrue(active)
                    self.assertFalse(isinstance(client.device, str))
                    client.is_connected = True
                async def disconnect(client):
                    client.is_connected = False
            async def stop():
                nonlocal active
                active = False
            async def read(status, client, download_id):
                self.assertFalse(active)
                self.assertTrue(client.is_connected)
                return [Sample(2000, 4000, 3000)]
            ble.adapter, ble.store, ble.intervals = 'hci0', store, {'T7': 1800}
            ble.log_event = lambda name, **fields: events.append((name, fields))
            ble.read_history = AsyncMock(side_effect=read)
            status = DeviceStatus('T7')
            try:
                with patch('downloader.BleakClient', Client):
                    await ble.connect_and_read(status, SimpleNamespace(address='test'), stop)
                    active = True
                    await ble.connect_and_read(status, SimpleNamespace(address='test'), stop)
                    status.done = True
                    await ble.connect_and_read(status, SimpleNamespace(address='test'))
                self.assertEqual(status.connect_try, 2)
                self.assertFalse(status.connected)
                self.assertEqual(sum(name == 'connect_success' for name, _ in events), 2)
            finally:
                store.close()


class RuntimeTests(unittest.TestCase):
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
            with patch('grab_data.CONFIG', config), patch('sys.stdout', stream), \
                 patch('grab_data.collect_outside_temperature') as weather, \
                 patch('grab_data.Downloader') as downloader, patch('grab_data.Plotter') as plotter:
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
