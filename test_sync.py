"""Meaningful regression cases for clock-independent history reconciliation."""
import struct
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sync import Sample, Store, occurrences
from downloader import DatabaseBLEClient, advertisement_sample, memo_sample
from thermos.data_grabber import DeviceStatus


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
                async def write_gatt_char(self, uuid, payload):
                    writes.append(payload)
                    for i in range(1, 10):
                        frame = b'\x35' + i.to_bytes(2, 'little') + b'\xff'*4 + struct.pack('<hHH', 2000+i, 4000, 3000)
                        self.callback(None, frame)
                    self.callback(None, b'\x35\x00\x00')
                async def disconnect(self):
                    raise EOFError('cleanup failed after successful history')
            ble = DatabaseBLEClient(service_uuid='service', char_uuid='history',
                scan_timeout=1, connect_timeout=1, idle_timeout=1, retry_pause=0,
                max_connect_retries=1, serialize_scan=True)
            ble.store, ble.intervals, ble.results = store, {'T7': 60}, {}
            try:
                with patch('downloader.BleakClient', Client):
                    rows = await ble.connect_and_read(DeviceStatus('T7'), SimpleNamespace(address='test'))
                self.assertEqual(len(rows), 9)
                self.assertEqual(writes, [b'\x35\xff\xff\x00\x00'])
                self.assertEqual(store.db.execute('SELECT count(*) FROM history').fetchone()[0], 9)
                self.assertEqual(store.db.execute('SELECT status FROM downloads').fetchone()[0], 'complete')
            finally:
                store.close()


if __name__ == '__main__':
    unittest.main()
