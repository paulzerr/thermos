"""The existing THERMOS downloader, with SQLite/value-based synchronization."""
import asyncio
import json
import struct
import sys
import time
from datetime import datetime

from bleak import BleakClient
from thermos.ble_io import ATCBLEClient, BLE_LOCK
from thermos.data_grabber import THERMOS as OriginalDownloader
from sync import Sample, Store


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
    """Same scanning/connection retries and history request as thermos.ble_io.

    Incoming frames are journaled immediately. A zero-index history terminator,
    plus contiguous record indexes, distinguishes complete and interrupted reads.
    No clock/config-setting commands are sent. The optional 0x55 config command
    in the old downloader is unnecessary for reading history.
    """
    async def connect_and_read(self, status, device):
        client = None
        for attempt in range(1, self.max_connect_retries + 1):
            status.state, status.connect_try, status.error = "connecting", attempt, None
            try:
                async with BLE_LOCK:
                    # A discovered object avoids an extra scan initially. If
                    # BlueZ evicts it, fall back to the original address-based
                    # connection approach, which resolves a fresh device.
                    client = BleakClient(device if attempt == 1 else device.address,
                                         timeout=self.connect_timeout,
                                         adapter=getattr(self, 'adapter', None))
                    await client.connect()
                if client.is_connected:
                    status.connected = True
                    break
            except Exception as exc:
                status.error = repr(exc)
            finally:
                if client and not client.is_connected:
                    await client.disconnect()
            await asyncio.sleep(self.retry_pause)
        else:
            return []

        download_id = self.store.start_download(
            status.device_id, device.address, self.intervals[status.device_id])
        samples, finished, errors = {}, asyncio.Event(), []
        last_rx, packet_no = time.monotonic(), 0
        requested = False
        status.received_total = 0

        def callback(_, frame):
            nonlocal last_rx, packet_no
            try:
                packet_no += 1
                self.store.packet(download_id, packet_no, time.time(), frame)
                if not requested or not frame or frame[0] != 0x35:
                    return
                last_rx = time.monotonic()
                index = int.from_bytes(frame[1:3], "little")
                if len(frame) == 3 and index == 0:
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
            # Keep the original downloader's settling delay before requesting
            # history; it prevents losing the first notifications on BlueZ.
            await asyncio.sleep(1.0)
            last_rx = time.monotonic()
            requested = True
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
            result = self.store.synchronize(download_id, rows)
            self.results[status.device_id] = result
            return rows
        except BaseException as exc:
            self.store.interrupted(download_id, repr(exc))
            raise
        finally:
            self.store.db.commit()
            try:
                await client.disconnect()
            except Exception:
                # BlueZ cleanup can fail after a successful transfer. Match the
                # original downloader: do not discard/retry an already saved read.
                pass
            finally:
                status.connected = False


class THERMOS(OriginalDownloader):
    """Keep the old download() facade and infinite retry/progress behavior."""
    async def init_output(self):
        audit_dir = self.data_dir / "runs" / datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        self.store = Store(self.data_path, self.config.get("minimum_overlap", 8), audit_dir)
        self.results = {}
        self.ble = DatabaseBLEClient(
            service_uuid=self.service_uuid, char_uuid=self.char_uuid,
            scan_timeout=self.scan_timeout, connect_timeout=self.connect_timeout,
            idle_timeout=self.idle_timeout, retry_pause=self.retry_pause,
            max_connect_retries=self.max_connect_retries, serialize_scan=self.serialize_scan)
        self.ble.store, self.ble.results = self.store, self.results
        self.ble.adapter = self.config.get('adapter')
        self.ble.intervals = self.config["sample_seconds"]
        print(f"Database: {self.data_path.resolve()}\nBefore snapshot / SQL audit: {audit_dir}", flush=True)

    async def load_existing_records(self):
        pass  # History positions and values, rather than timestamps, are in SQLite.

    async def run_single(self, target):
        status = self.status_by_id[target["id"]]
        live_received = False
        # Reuse the existing scanner. Its returned BLEDevice avoids a redundant
        # implicit scan during connection. Bluetooth failures retry indefinitely.
        from bleak import BleakScanner
        while True:
            try:
                status.state = "scanning"
                status.finding_try += 1
                def detect(device, advertisement):
                    nonlocal live_received
                    matches = (device.address.upper() == target['mac'].upper()
                               or device.name == target['bt_name'])
                    if matches and not live_received:
                        parsed = advertisement_sample(advertisement.service_data)
                        if parsed:
                            sample, payload = parsed
                            self.store.live(target['id'], time.time(), sample, payload)
                            live_received = True
                    # Some BTHome packets only contain GPIO/battery events.
                    # Wait for an actual temperature before accepting discovery.
                    return matches and live_received
                async with BLE_LOCK:
                    device = await BleakScanner.find_device_by_filter(
                        detect, timeout=self.scan_timeout,
                        adapter=self.config.get('adapter'))
                if device:
                    status.found = True
                    rows = await self.connect_and_read(status, device)
                    if rows:
                        result = self.results[target['id']]
                        status.written_rows = result['inserted']
                        status.done = True
                        status.state = f"{result['alignment']} ({result['inserted']} new)"
                        print(f"\n{target['id']}: {json.dumps(result)}", flush=True)
                        return
            except Exception as exc:
                status.error, status.state = repr(exc), "retrying"
                print(f"\n{target['id']}: {exc!r}; retrying", flush=True)
            await asyncio.sleep(self.retry_pause)

    async def _async_download(self):
        try:
            await self.run_all()
            return str(self.data_path.resolve())
        finally:
            if hasattr(self, "store"):
                self.store.close()
            if self._cursor_hidden:
                sys.stdout.write("\x1b[?25h")
                sys.stdout.flush()
                self._cursor_hidden = False
