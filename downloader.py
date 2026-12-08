"""The existing THERMOS downloader, with SQLite/value-based synchronization."""
import asyncio
import json
import logging
import math
import platform
import struct
import time
from datetime import datetime, timezone
from pathlib import Path
from importlib.metadata import version

from bleak import BleakClient, BleakScanner
from bleak.exc import BleakDeviceNotFoundError, BleakError
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from thermos.ble_io import ATCBLEClient
from thermos.data_grabber import THERMOS as OriginalDownloader, DeviceStatus
from sync import Sample, Store


class RadioCleanupError(RuntimeError):
    """Stop the run when the radio cannot be released safely."""


def memo_sample(frame):
    """Extract only values; bytes 3..6 (the sensor clock) are irrelevant."""
    if len(frame) >= 13 and frame[0] == 0x35 and int.from_bytes(frame[1:3], 'little'):
        return Sample(*struct.unpack_from('<hHH', frame, 7))
    return None


def advertisement_sample(service_data):
    """Decode the live formats used by these sensors; skip encrypted frames."""
    for uuid, payload in service_data.items():
        data = bytes(payload)
        if uuid.startswith("0000181a") and len(data) == 15:
            return Sample(*struct.unpack_from("<hHH", data, 6)), data
        if uuid.startswith("0000181a") and len(data) == 13:
            return Sample(struct.unpack_from(">h", data, 6)[0] * 10,
                          data[8] * 100, int.from_bytes(data[10:12], "big")), data
        if uuid.startswith("0000fcd2") and data and data[0] == 0x40:
            sizes = {0: 1, 1: 1, 2: 2, 3: 2, 12: 2, 16: 1, 17: 1}
            fields, pos = {}, 1
            while pos < len(data):
                obj = data[pos]
                pos += 1
                if obj not in sizes or pos + sizes[obj] > len(data):
                    break
                value = int.from_bytes(data[pos:pos + sizes[obj]], "little", signed=obj == 2)
                fields[obj] = value
                pos += sizes[obj]
            if 2 in fields:
                return Sample(fields[2], fields.get(3), fields.get(12)), data
    return None


class DatabaseBLEClient(ATCBLEClient):
    """One connection attempt and a value-checked, bounded history read.

    Incoming frames are journaled immediately. A zero-index history terminator,
    plus contiguous record indexes, distinguishes complete and interrupted reads.
    No clock/config-setting commands are sent. The optional 0x55 config command
    in the old downloader is unnecessary for reading history.
    """
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.connect_lock = asyncio.Lock()
        self.use_services_cache = {}
        self.pause_scanning = None

    def event(self, event, **fields):
        self.log_event(event, **fields)

    def history_count(self, sensor: str) -> int:
        latest = self.store.db.execute(
            'SELECT MAX(recorded_at) FROM history WHERE sensor=?', (sensor,)).fetchone()[0]
        interval = self.intervals[sensor]
        seconds = max(0, time.time() - latest) + 3600 if latest is not None else 2 * 86400
        return min(65535, max(64, math.ceil(seconds / interval) + (64 if latest is not None else 0)))

    async def connect_and_read(self, status, device):
        if status.done:
            return []
        status.state, status.error = 'waiting to connect', None
        status.connection_succeeded = False
        started = time.monotonic()
        client = BleakClient(device, timeout=self.connect_timeout, adapter=self.adapter,
                            disconnected_callback=lambda _: self.event(
                                'link_disconnected', sensor=status.device_id))
        try:
            # BlueZ establishes one link at a time; other links keep downloading.
            async with self.connect_lock:
                if self.pause_scanning is not None:
                    await self.pause_scanning()
                status.state = 'connecting'
                status.connect_try += 1
                started = time.monotonic()
                self.event('connect_start', sensor=status.device_id, attempt=status.connect_try,
                           address=device.address, timeout_seconds=self.connect_timeout,
                           service_cache=self.use_services_cache.get(status.device_id, True))
                await asyncio.wait_for(client.connect(
                    dangerous_use_bleak_cache=self.use_services_cache.get(status.device_id, True)),
                    timeout=self.connect_timeout)
            if not client.is_connected:
                raise ConnectionError('Connect returned without an active connection')
            status.connected = True
            status.connection_succeeded = True
            status.state = 'connected'
            self.event('connect_success', sensor=status.device_id, attempt=status.connect_try,
                       seconds=round(time.monotonic() - started, 3))
            if self.pause_scanning is not None:
                await self.pause_scanning(status.device_id)
            download_id = self.store.start_download(
                status.device_id, device.address, self.intervals[status.device_id])
            return await self.read_history(status, client, download_id)
        except BaseException as exc:
            self.event('attempt_failed', sensor=status.device_id, attempt=status.connect_try,
                       phase=status.state, seconds=round(time.monotonic() - started, 3),
                       error=repr(exc), error_type=type(exc).__name__)
            self.use_services_cache[status.device_id] = False
            logging.getLogger(__name__).exception('Sensor %s attempt failed', status.device_id)
            raise
        finally:
            status.state = 'disconnecting'
            self.event('disconnect_start', sensor=status.device_id)
            disconnect_started = time.monotonic()
            try:
                await asyncio.wait_for(client.disconnect(), timeout=30.0)
            except Exception as exc:
                self.event('disconnect_error', sensor=status.device_id, error=repr(exc))
            finally:
                status.connected, status.writing = client.is_connected, False
                self.event('disconnect_end', sensor=status.device_id, connected=status.connected,
                           seconds=round(time.monotonic() - disconnect_started, 3))
                if status.connected:
                    raise RadioCleanupError(f'{status.device_id} is still connected after cleanup')

    async def read_history(self, status, client, download_id):
        count = self.history_count(status.device_id)
        while True:
            try:
                rows = await self._read_history(status, client, download_id, count)
            except BaseException as exc:
                self.store.interrupted(download_id, repr(exc))
                raise
            result = self.results[status.device_id]
            if result['alignment'] != 'unmatched' or count == 65535 or len(rows) < count:
                return rows
            count = min(65535, count * 2)
            self.event('history_expand', sensor=status.device_id, requested_records=count,
                       reason=result['detail'])
            download_id = self.store.start_download(
                status.device_id, client.address, self.intervals[status.device_id])

    async def _read_history(self, status, client, download_id, count):
        samples, finished, errors = {}, asyncio.Event(), []
        last_rx, packet_no = time.monotonic(), 0
        requested = False
        notifications_enabled, char = False, None
        status.received_total = 0

        def callback(_, frame):
            nonlocal last_rx, packet_no
            try:
                packet_no += 1
                self.store.packet(download_id, packet_no, time.time(), frame)
                if not requested or finished.is_set() or not frame or frame[0] != 0x35:
                    return
                last_rx = time.monotonic()
                index = int.from_bytes(frame[1:3], "little")
                if len(frame) == 3 and index == 0:
                    self.event('history_end', sensor=status.device_id, received=len(samples))
                    finished.set()
                elif len(frame) >= 13 and index:
                    # Bytes 3..6 contain the untrusted device timestamp.
                    # Deliberately never read or use those bytes for alignment.
                    sample = memo_sample(frame)
                    if index in samples and samples[index] != sample:
                        raise ValueError("Conflicting duplicate history index")
                    samples[index] = sample
                    status.received_total = len(samples)
                    status.state = "receiving"
                    if len(samples) == 1 or len(samples) % 1000 == 0:
                        self.event('history_progress', sensor=status.device_id,
                                   received=len(samples), index=index)
            except Exception as exc:
                errors.append(exc)
                finished.set()

        try:
            services = client.services
            service = services.get_service(self.service_uuid)
            char = service.get_characteristic(self.char_uuid) if service else None
            if char is None:
                raise RuntimeError("History characteristic unavailable")
            await client.start_notify(char.uuid, callback)
            notifications_enabled = True
            self.event('notifications_enabled', sensor=status.device_id)
            # Keep the original downloader's settling delay before requesting
            # history; it prevents losing the first notifications on BlueZ.
            await asyncio.sleep(1.0)
            last_rx = time.monotonic()
            requested = True
            payload = struct.pack('<BHH', 0x35, count, 0)
            self.event('history_request', sensor=status.device_id, payload=payload.hex(),
                       requested_records=count)
            await client.write_gatt_char(char.uuid, payload)
            status.state = "receiving"
            while not finished.is_set():
                if not client.is_connected:
                    raise ConnectionError("Disconnected before end of history")
                if time.monotonic() - last_rx > self.idle_timeout:
                    raise TimeoutError("History stalled before its end marker; retrying")
                try:
                    await asyncio.wait_for(finished.wait(), 0.3)
                except asyncio.TimeoutError:
                    pass
            if errors:
                raise errors[0]
            if not samples or len(samples) > count or sorted(samples) != list(range(1, len(samples) + 1)):
                raise ValueError("Incomplete history indexes; retrying")
            rows = [samples[i] for i in sorted(samples, reverse=True)]
            status.state, status.writing = 'saving', True
            self.event('save_start', sensor=status.device_id, received=len(rows))
            result = self.store.synchronize(download_id, rows)
            self.results[status.device_id] = result
            status.saved, status.written_rows = result['alignment'] != 'unmatched', result['inserted']
            self.event('save_complete', sensor=status.device_id, **result)
            return rows
        finally:
            self.store.db.commit()
            status.writing = False
            if notifications_enabled and client.is_connected:
                try:
                    await asyncio.wait_for(client.stop_notify(char.uuid), timeout=5.0)
                    self.event('notifications_disabled', sensor=status.device_id)
                except Exception as exc:
                    self.event('notifications_stop_error', sensor=status.device_id, error=repr(exc))


class THERMOS(OriginalDownloader):
    """Shared discovery and bounded parallel downloads on one adapter."""
    async def init_output(self):
        self.run_dir = Path(self.config.get('run_dir') or
                            self.data_dir / 'runs' / datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
        self.store = Store(self.data_path, self.config.get('minimum_overlap', 8), self.run_dir)
        self.discovery_log = self.run_dir / 'discovery.jsonl'
        self.events_log = self.run_dir / 'events.jsonl'
        self.slots = asyncio.Semaphore(self.config.get('parallel_devices', 3))
        self.scan_lock = asyncio.Lock()
        self.scanner = None
        self.device_cache = {}
        self.seen = {}
        self.live_received = set()
        self.keep_scanning = set()
        self.found = {d['id']: asyncio.Event() for d in self.devices}
        self.advertisement_events = 0
        self.seen_addresses = set()
        self.radio_failed = False
        self.results = {}
        self.ble = DatabaseBLEClient(
            service_uuid=self.service_uuid, char_uuid=self.char_uuid,
            scan_timeout=self.scan_timeout, connect_timeout=self.connect_timeout,
            idle_timeout=self.idle_timeout, retry_pause=self.retry_pause,
            max_connect_retries=1, serialize_scan=True)
        self.ble.store, self.ble.results = self.store, self.results
        self.ble.adapter = self.config.get('adapter')
        if self.ble.adapter is None:
            from bleak.backends.bluezdbus.manager import get_global_bluez_manager
            manager = await get_global_bluez_manager()
            self.ble.adapter = manager.get_default_adapter().rsplit('/', 1)[-1]
        self.ble.intervals = self.config['sample_seconds']
        self.ble.log_event = self.event
        self.ble.pause_scanning = self.pause_scanning
        # BlueZ already remembers the same six devices across application runs.
        # Reuse only objects on our one selected adapter, never address-based scans.
        from bleak.backends.bluezdbus.manager import get_global_bluez_manager
        manager = await get_global_bluez_manager()
        (self.run_dir / 'before_bluetooth.json').write_text(
            json.dumps(manager._properties, default=str, indent=2))
        prefix = f'/org/bluez/{self.ble.adapter}/'
        for path, interfaces in manager._properties.items():
            props = interfaces.get('org.bluez.Device1')
            if props is None or not path.startswith(prefix):
                continue
            for target in self.devices:
                if props['Address'].upper() == target['mac'].upper():
                    self.device_cache[target['id']] = BLEDevice(
                        props['Address'], props.get('Name'), {'path': path, 'props': props})
                    self.found[target['id']].set()
        self.event('device_cache_loaded', sensors=list(self.device_cache), adapter=self.ble.adapter)
        self.event('run_start', sensors=[d['id'] for d in self.devices],
                   adapter=self.ble.adapter or 'default', database=str(self.data_path.resolve()),
                   python_version=platform.python_version(), bleak_version=version('bleak'),
                   config={k: v for k, v in self.config.items() if k != 'terminal_table'})

    def event(self, event, **fields):
        record = {'at': datetime.now(timezone.utc).isoformat(), 'event': event, **fields}
        with self.events_log.open('a') as log:
            log.write(json.dumps(record, default=str) + '\n')
        logging.getLogger(__name__).info('%s', json.dumps(record, default=str))

    def detect(self, candidate: BLEDevice, advertisement: AdvertisementData) -> bool:
        self.advertisement_events += 1
        self.seen_addresses.add(candidate.address.upper())
        target = next((d for d in self.devices if candidate.address.upper() == d['mac'].upper()
                       or candidate.name == d['bt_name'] or advertisement.local_name == d['bt_name']), None)
        self.event('advertisement', sensor=target['id'] if target else None, address=candidate.address,
                   name=advertisement.local_name or candidate.name, rssi_dbm=advertisement.rssi,
                   matched=target is not None,
                   service_data={k: bytes(v).hex() for k, v in advertisement.service_data.items()})
        if target is None:
            return False
        sensor = target['id']
        previous = self.seen.get(sensor, {})
        self.seen[sensor] = {'last_target_seen_at': datetime.now(timezone.utc).isoformat(),
                             'last_target_rssi_dbm': advertisement.rssi,
                             'target_events': previous.get('target_events', 0) + 1,
                             'temperature_decoded': previous.get('temperature_decoded', False)}
        self.device_cache[sensor] = candidate
        self.found[sensor].set()
        if sensor not in self.live_received:
            try:
                parsed = advertisement_sample(advertisement.service_data)
                if parsed is not None:
                    sample, payload = parsed
                    self.store.live(sensor, time.time(), sample, payload)
                    self.live_received.add(sensor)
                    self.seen[sensor]['temperature_decoded'] = True
            except Exception as exc:
                self.seen[sensor]['decode_error'] = repr(exc)
                self.event('advertisement_decode_error', sensor=sensor, error=repr(exc))
        return True

    async def pause_scanning(self, connected_sensor: str | None = None) -> None:
        if connected_sensor is not None:
            self.keep_scanning.discard(connected_sensor)
        if self.scanner is None or self.keep_scanning or len(self.device_cache) < len(self.devices):
            return
        if any(not (status.done or status.connected) for status in self.status_by_id.values()):
            return
        async with self.scan_lock:
            if self.scanner is not None:
                try:
                    await self.scanner.stop()
                except Exception as exc:
                    self.radio_failed = True
                    raise RadioCleanupError('Shared scanner could not be stopped') from exc
                self.scanner = None
                self.event('scan_stopped', shared=True, reason='all_sensors_connected_or_done')

    async def ensure_scanning(self) -> None:
        async with self.scan_lock:
            if self.scanner is None:
                self.scanner = BleakScanner(detection_callback=self.detect, adapter=self.ble.adapter)
                self.event('scan_start', shared=True, adapter=self.ble.adapter)
                try:
                    await self.scanner.start()
                except BaseException:
                    scanner, self.scanner = self.scanner, None
                    await scanner.stop()
                    raise

    async def discover(self, target: dict) -> BLEDevice | None:
        sensor = target['id']
        if sensor in self.device_cache:
            # Unpaired BlueZ entries can expire even if loaded at startup.
            # Refresh all waiting devices together, without waiting to rediscover each.
            await self.ensure_scanning()
            self.event('device_cache_hit', sensor=sensor, adapter=self.ble.adapter)
            return self.device_cache[sensor]
        status = self.status_by_id[sensor]
        status.state, status.error = 'scanning', None
        status.finding_try += 1
        started = time.time()
        initial_events = self.advertisement_events
        initial_target_events = self.seen.get(sensor, {}).get('target_events', 0)
        diagnostics = {'sensor': sensor, 'attempt': status.finding_try, 'adapter': self.ble.adapter,
                       'temperature_decoded': False, 'target_events': 0}
        try:
            await self.ensure_scanning()
            try:
                await asyncio.wait_for(self.found[sensor].wait(), self.scan_timeout)
            except asyncio.TimeoutError:
                pass
        except (Exception, asyncio.CancelledError) as exc:
            diagnostics['scan_error'] = repr(exc)
            raise
        finally:
            diagnostics.update(self.seen.get(sensor, {}))
            diagnostics.update({
                'started_at': datetime.fromtimestamp(started, timezone.utc).isoformat(),
                'elapsed_seconds': round(time.time() - started, 2),
                'advertisement_events': self.advertisement_events - initial_events,
                'unique_devices_seen_this_run': len(self.seen_addresses),
                'target_events': self.seen.get(sensor, {}).get('target_events', 0) - initial_target_events,
                'outcome': ('scan_error' if 'scan_error' in diagnostics else
                            'found' if sensor in self.device_cache else
                            'target_not_seen' if self.advertisement_events > initial_events else 'no_advertisements'),
            })
            with self.discovery_log.open('a') as log:
                log.write(json.dumps(diagnostics) + '\n')
            self.event('discovery', **diagnostics)
        return self.device_cache.get(sensor)

    async def run_single(self, target):
        status = self.status_by_id[target['id']]
        while not status.done:
            try:
                device = await self.discover(target)
                if device is None:
                    await asyncio.sleep(self.retry_pause)
                    continue
                status.found, status.state = True, 'queued'
                queued_at = time.monotonic()
                self.event('queued', sensor=target['id'])
                async with self.slots:
                    if self.radio_failed:
                        raise RadioCleanupError('Run halted after Bluetooth cleanup failed')
                    self.event('slot_acquired', sensor=target['id'],
                               waited_seconds=round(time.monotonic() - queued_at, 3))
                    rows = await self.ble.connect_and_read(status, device)
                    if rows:
                        result = self.results[target['id']]
                        status.written_rows = result['inserted']
                        status.done, status.error = True, result.get('detail')
                        status.state = 'unmatched' if result['alignment'] == 'unmatched' else 'done'
                        self.event('sensor_done', sensor=target['id'], **result)
                        return
            except asyncio.CancelledError:
                self.event('sensor_cancelled', sensor=target['id'])
                raise
            except RadioCleanupError:
                self.radio_failed = True
                self.event('radio_cleanup_failed', sensor=target['id'])
                raise
            except Exception as exc:
                status.error, status.state = repr(exc), 'retrying'
                self.event('retry', sensor=target['id'], error=repr(exc), error_type=type(exc).__name__)
                missing = (isinstance(exc, BleakDeviceNotFoundError) or
                           isinstance(exc, BleakError) and str(exc).startswith("device '")
                           and str(exc).endswith("' not found"))
                if missing:
                    self.device_cache.pop(target['id'], None)
                    self.found[target['id']].clear()
                    self.keep_scanning.add(target['id'])
                    self.event('device_cache_invalidated', sensor=target['id'])
            await asyncio.sleep(self.retry_pause)

    async def run_all(self):
        self.status_by_id = {d['id']: DeviceStatus(d['id'], state='queued') for d in self.devices}
        tasks = []
        table = self.config.get('terminal_table')
        async def refresh():
            while True:
                table.render(self.status_by_id.values())
                await asyncio.sleep(1 / max(0.1, self.progress_hz))
        progress = None
        try:
            if table is not None:
                table.render(self.status_by_id.values())
            await self.init_output()
            tasks = [asyncio.create_task(self.run_single(d), name=d['id']) for d in self.devices]
            progress = asyncio.create_task(refresh()) if table is not None else None
            await asyncio.gather(*tasks)
            self.event('run_complete', unmatched=[sensor for sensor, result in self.results.items()
                                                if result['alignment'] == 'unmatched'])
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if getattr(self, 'scanner', None) is not None:
                await self.scanner.stop()
                self.scanner = None
                self.event('scan_stopped', shared=True)
            if progress is not None:
                progress.cancel()
                await asyncio.gather(progress, return_exceptions=True)
            for status in self.status_by_id.values():
                if not status.done:
                    status.state = 'stopped'
            if hasattr(self, 'events_log'):
                self.event('run_summary', sensors=[vars(s) for s in self.status_by_id.values()])
            if table is not None:
                table.render(self.status_by_id.values(), final=True)

    async def _async_download(self):
        try:
            await self.run_all()
            return str(self.data_path.resolve())
        finally:
            if hasattr(self, 'store'):
                self.store.close()
