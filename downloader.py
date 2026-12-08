"""The existing THERMOS downloader, with SQLite/value-based synchronization."""
import asyncio
import json
import logging
import platform
import struct
import time
from datetime import datetime, timezone
from pathlib import Path
from importlib.metadata import version

from bleak import BleakClient, BleakScanner
from bleak.exc import BleakDeviceNotFoundError, BleakError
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
    """One connection attempt and full history read, managed by the radio queue.

    Incoming frames are journaled immediately. A zero-index history terminator,
    plus contiguous record indexes, distinguishes complete and interrupted reads.
    No clock/config-setting commands are sent. The optional 0x55 config command
    in the old downloader is unnecessary for reading history.
    """
    def event(self, event, **fields):
        self.log_event(event, **fields)

    async def connect_and_read(self, status, device, stop_scanning=None):
        if status.done:
            return []
        status.state, status.error = 'connecting', None
        status.connection_succeeded = False
        status.connect_try += 1
        started = time.monotonic()
        download_id = None
        client = BleakClient(device, timeout=self.connect_timeout, adapter=self.adapter,
                            disconnected_callback=lambda _: self.event(
                                'link_disconnected', sensor=status.device_id))
        self.event('connect_start', sensor=status.device_id, attempt=status.connect_try,
                   address=device.address, timeout_seconds=self.connect_timeout)
        try:
            await asyncio.wait_for(client.connect(), timeout=self.connect_timeout)
            if not client.is_connected:
                raise ConnectionError('Connect returned without an active connection')
            status.connected = True
            status.connection_succeeded = True
            status.state = 'connected'
            self.event('connect_success', sensor=status.device_id, attempt=status.connect_try,
                       seconds=round(time.monotonic() - started, 3))
            # Keep discovery running through connection establishment: BlueZ can
            # forget an unconnected device when scanning stops.
            if stop_scanning is not None:
                await stop_scanning()
            download_id = self.store.start_download(
                status.device_id, device.address, self.intervals[status.device_id])
            return await self.read_history(status, client, download_id)
        except BaseException as exc:
            self.event('attempt_failed', sensor=status.device_id, attempt=status.connect_try,
                       phase=status.state, seconds=round(time.monotonic() - started, 3),
                       error=repr(exc), error_type=type(exc).__name__)
            logging.getLogger(__name__).exception('Sensor %s attempt failed', status.device_id)
            if download_id is not None:
                self.store.interrupted(download_id, repr(exc))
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
            self.event('history_request', sensor=status.device_id, payload='35ffff0000')
            await client.write_gatt_char(char.uuid, b"\x35\xff\xff\x00\x00")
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
            if not samples or sorted(samples) != list(range(1, len(samples) + 1)):
                raise ValueError("Incomplete history indexes; retrying")
            rows = [samples[i] for i in sorted(samples, reverse=True)]
            status.state, status.writing = 'saving', True
            self.event('save_start', sensor=status.device_id, received=len(rows))
            result = self.store.synchronize(download_id, rows)
            self.results[status.device_id] = result
            status.saved, status.written_rows = True, result['inserted']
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
    """One radio queue; each sensor retains its connection through a full read."""
    async def init_output(self):
        self.run_dir = Path(self.config.get('run_dir') or
                            self.data_dir / 'runs' / datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
        self.store = Store(self.data_path, self.config.get('minimum_overlap', 8), self.run_dir)
        self.discovery_log = self.run_dir / 'discovery.jsonl'
        self.events_log = self.run_dir / 'events.jsonl'
        self.radio_lock = asyncio.Lock()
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
        self.event('run_start', sensors=[d['id'] for d in self.devices],
                   adapter=self.ble.adapter or 'default', database=str(self.data_path.resolve()),
                   python_version=platform.python_version(), bleak_version=version('bleak'),
                   config={k: v for k, v in self.config.items() if k != 'terminal_table'})

    def event(self, event, **fields):
        record = {'at': datetime.now(timezone.utc).isoformat(), 'event': event, **fields}
        with self.events_log.open('a') as log:
            log.write(json.dumps(record, default=str) + '\n')
        logging.getLogger(__name__).info('%s', json.dumps(record, default=str))

    async def run_single(self, target):
        status = self.status_by_id[target['id']]
        live_received = False
        last_seen_at: float | None = None
        last_rssi: int | None = None
        device = None
        keep_scanning_for_connect = False
        while not status.done:
            status.state = 'queued'
            queued_at = time.monotonic()
            self.event('queued', sensor=target['id'])
            async with self.radio_lock:
                if self.radio_failed:
                    raise RadioCleanupError('Run halted after Bluetooth cleanup failed')
                if status.done:
                    return
                self.event('radio_acquired', sensor=target['id'],
                           waited_seconds=round(time.monotonic() - queued_at, 3))
                scanner = None
                async def stop_scanning():
                    nonlocal scanner
                    if scanner is not None:
                        active, scanner = scanner, None
                        try:
                            await active.stop()
                            self.event('scan_stopped', sensor=target['id'])
                        except Exception as exc:
                            self.event('scan_stop_error', sensor=target['id'], error=repr(exc))
                            self.radio_failed = True
                            raise RadioCleanupError('Scanner could not be stopped') from exc
                try:
                    if device is None:
                        status.state, status.error = 'scanning', None
                        status.finding_try += 1
                        seen_addresses: set[str] = set()
                        diagnostics = {'sensor': target['id'], 'attempt': status.finding_try,
                                       'adapter': self.ble.adapter or 'default',
                                       'advertisement_events': 0, 'target_events': 0,
                                       'temperature_decoded': False}
                        parsed_live = None
                        found = asyncio.Event()
                        def detect(candidate, advertisement):
                            nonlocal device, parsed_live, last_seen_at, last_rssi
                            diagnostics['advertisement_events'] += 1
                            seen_addresses.add(candidate.address.upper())
                            matches = (candidate.address.upper() == target['mac'].upper()
                                       or candidate.name == target['bt_name']
                                       or advertisement.local_name == target['bt_name'])
                            self.event('advertisement', sensor=target['id'], address=candidate.address,
                                       name=advertisement.local_name or candidate.name,
                                       rssi_dbm=advertisement.rssi, matched=matches,
                                       service_data={k: bytes(v).hex() for k, v in advertisement.service_data.items()})
                            if matches:
                                diagnostics['target_events'] += 1
                                diagnostics['address'] = candidate.address
                                last_seen_at, last_rssi = time.time(), advertisement.rssi
                                if not found.is_set():
                                    device = candidate
                                    if not live_received:
                                        try:
                                            parsed_live = advertisement_sample(advertisement.service_data)
                                            diagnostics['temperature_decoded'] = parsed_live is not None
                                        except Exception as exc:
                                            diagnostics['decode_error'] = repr(exc)
                                    found.set()
                            return matches
                        started_at = time.time()
                        try:
                            scanner = BleakScanner(detection_callback=detect, adapter=self.ble.adapter)
                            self.event('scan_start', sensor=target['id'], timeout_seconds=self.scan_timeout)
                            await scanner.start()
                            try:
                                await asyncio.wait_for(found.wait(), self.scan_timeout)
                            except asyncio.TimeoutError:
                                pass
                        except (Exception, asyncio.CancelledError) as exc:
                            diagnostics['scan_error'] = repr(exc)
                            logging.getLogger(__name__).exception('Sensor %s scan failed', target['id'])
                            raise
                        finally:
                            diagnostics.update({
                                'started_at': datetime.fromtimestamp(started_at, timezone.utc).isoformat(),
                                'elapsed_seconds': round(time.time() - started_at, 2),
                                'unique_devices': len(seen_addresses),
                                'outcome': ('scan_error' if 'scan_error' in diagnostics else
                                            'found' if device is not None else
                                            'target_not_seen' if seen_addresses else 'no_advertisements'),
                                'last_target_seen_at': (datetime.fromtimestamp(last_seen_at, timezone.utc).isoformat()
                                                        if last_seen_at is not None else None),
                                'last_target_rssi_dbm': last_rssi,
                            })
                            with self.discovery_log.open('a') as log:
                                log.write(json.dumps(diagnostics) + '\n')
                            self.event('discovery', **diagnostics)
                        if parsed_live is not None:
                            sample, payload = parsed_live
                            self.store.live(target['id'], last_seen_at, sample, payload)
                            live_received = True
                    if device is not None:
                        status.found = True
                        if not keep_scanning_for_connect:
                            await stop_scanning()
                        rows = await self.ble.connect_and_read(status, device, stop_scanning)
                        if rows:
                            status.written_rows = self.results[target['id']]['inserted']
                            status.done, status.error, status.state = True, None, 'done'
                            self.event('sensor_done', sensor=target['id'], **self.results[target['id']])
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
                    self.event('retry', sensor=target['id'], error=repr(exc),
                               error_type=type(exc).__name__)
                    missing_device = (isinstance(exc, BleakDeviceNotFoundError) or
                                      isinstance(exc, BleakError) and str(exc).startswith("device '")
                                      and str(exc).endswith("' not found"))
                    if missing_device:
                        device = None
                        status.found = False
                        keep_scanning_for_connect = True
                        self.event('rediscovery_required', sensor=target['id'], keep_scanning_for_connect=True)
                    elif isinstance(exc, TimeoutError):
                        keep_scanning_for_connect = False
                finally:
                    await stop_scanning()
                    self.event('radio_released', sensor=target['id'])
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
            self.event('run_complete')
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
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
