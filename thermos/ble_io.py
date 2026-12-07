"""
BLE I/O primitives for ATC thermometers, extracted from data_grabber.THERMOS.
Do not change behavior; this module is a thin adapter to isolate Bluetooth-specific logic.
"""

import asyncio
import struct
import time
from typing import Any, List, Optional

from bleak import BleakScanner, BleakClient

# Serialize BLE operations across tasks to minimize BlueZ backend issues.
BLE_LOCK = asyncio.Lock()


class ATCBLEClient:
    def __init__(
        self,
        *,
        service_uuid: str,
        char_uuid: str,
        scan_timeout: float,
        connect_timeout: float,
        idle_timeout: float,
        retry_pause: float,
        max_connect_retries: int,
        serialize_scan: bool,
    ) -> None:
        self.service_uuid = service_uuid
        self.char_uuid = char_uuid
        self.scan_timeout = float(scan_timeout)
        self.connect_timeout = float(connect_timeout)
        self.idle_timeout = float(idle_timeout)
        self.retry_pause = float(retry_pause)
        self.max_connect_retries = int(max_connect_retries)
        self.serialize_scan = bool(serialize_scan)

    @staticmethod
    def parse_memo_packet(data: bytearray):
        # Same memo frame layout as original implementation
        if len(data) >= 13 and data[0] == 0x35:
            ts = int.from_bytes(data[3:7], "little")
            temp = struct.unpack("<h", data[7:9])[0] / 100.0
            humi = int.from_bytes(data[9:11], "little") / 100.0
            volt = int.from_bytes(data[11:13], "little")
            return ts, temp, humi, volt
        return None

    async def scan_for_device(self, status: Any, target_mac: str, target_name: str) -> Optional[Any]:
        status.state = "scanning"
        status.finding_try += 1
        status.error = None
        status.last_update = time.time()
        try:
            if self.serialize_scan:
                async with BLE_LOCK:
                    devices = await BleakScanner.discover(timeout=self.scan_timeout)
            else:
                devices = await BleakScanner.discover(timeout=self.scan_timeout)
            tmac = target_mac.upper()
            for d in devices:
                name = getattr(d, "name", None)
                if d.address.upper() == tmac or (name is not None and name == target_name):
                    status.found = True
                    status.error = None
                    status.last_update = time.time()
                    return d
            status.found = False
            return None
        except Exception as e:
            # Handle BlueZ "InProgress" and other backend errors gracefully; retry on next cycle
            status.error = str(e)
            status.found = False
            status.state = "scan_error"
            status.last_update = time.time()
            return None

    async def connect_and_read(self, status: Any, address: str) -> List[Any]:
        samples: List[Any] = []
        client: Optional[BleakClient] = None

        for attempt in range(1, self.max_connect_retries + 1):
            status.state = "connecting"
            status.connect_try = attempt
            status.error = None
            status.last_update = time.time()
            try:
                # Serialize connecting
                async with BLE_LOCK:
                    client = BleakClient(address, timeout=self.connect_timeout)
                    await client.connect()
                if client.is_connected:
                    status.connected = True
                    status.error = None
                    break
            except Exception as e:
                status.error = str(e)
            finally:
                if client and not client.is_connected:
                    try:
                        await client.disconnect()
                    except Exception:
                        pass
            await asyncio.sleep(self.retry_pause)
        else:
            status.state = "connect_failed"
            return samples

        try:
            # Resolve characteristic (no lock; already connected)
            services = client.services or await client.get_services()
            svc = services.get_service(self.service_uuid)
            if svc is None:
                raise RuntimeError(f"service {self.service_uuid} not found")
            char = svc.get_characteristic(self.char_uuid)
            if char is None:
                raise RuntimeError(f"characteristic {self.char_uuid} not found")

            last_rx = time.time()

            def cb(_, data: bytearray):
                nonlocal samples, last_rx
                last_rx = time.time()
                parsed = ATCBLEClient.parse_memo_packet(data)
                if parsed:
                    samples.append(parsed)
                    status.received_total = len(samples)
                    status.state = "receiving"
                    status.error = None
                    status.last_update = time.time()

            await client.start_notify(char.uuid, cb)

            # Commands to request memo/history
            await client.write_gatt_char(char.uuid, b"\x55")
            await asyncio.sleep(1.0)
            await client.write_gatt_char(char.uuid, b"\x35\xFF\xFF\x00\x00")

            # Reflect receiving state immediately (before first packet)
            status.state = "receiving"
            status.last_update = time.time()

            # Wait until no packets for idle_timeout
            while time.time() - last_rx < self.idle_timeout:
                await asyncio.sleep(0.3)

            status.state = "writing"
            status.error = None
            return samples

        finally:
            try:
                await client.disconnect()
            except Exception:
                pass