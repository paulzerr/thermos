#!/usr/bin/env python3
# Minimal, parameterized downloader (no CLI) for ATC thermometers.
# - All behavior driven by a config dict passed to THERMOS(...)
# - Default devices = MASTER_DEVICE_LIST (T1..T8)
# - Produces a single CSV at config["data_dir"]/config["output_filename"]

import asyncio
import csv
import struct
import warnings
import time
import sys
import os
import shutil
import re
import math
from pathlib import Path
from datetime import datetime
from typing import List, Dict, Any, Optional, Set, Tuple
from dataclasses import dataclass, field

from .ble_io import ATCBLEClient

warnings.filterwarnings("ignore", category=FutureWarning)

# Service/characteristic used by ATC custom firmware for memo/history
SERVICE_UUID = "00001f10-0000-1000-8000-00805f9b34fb"
CHAR_UUID = "00001f1f-0000-1000-8000-00805f9b34fb"

# Master list (verified) of active sensors (IDs T1..T8 aligned with provided NUMBER 1..8)
MASTER_DEVICE_LIST: List[Dict[str, Any]] = [
    #{"id": "T1", "number": 1, "mac": "A4:C1:38:01:4C:C9", "bt_name": "ATC_4AEAF7"}, # SIMONE
    #{"id": "T3B", "number": 1, "mac": "A4:C1:38:8E:BA:CF", "bt_name": "ATC_8EBACF"}, # CHARL

    {"id": "T1", "number": 1, "mac": "A4:C1:38:4A:EA:F7", "bt_name": "ATC_4AEAF7"},
     {"id": "T2", "number": 2, "mac": "A4:C1:38:B4:CA:DA", "bt_name": "ATC_B4CADA"},
     {"id": "T3", "number": 3, "mac": "A4:C1:38:B8:1C:80", "bt_name": "ATC_B81C80"},
     {"id": "T4", "number": 4, "mac": "A4:C1:38:78:69:29", "bt_name": "ATC_786929"},
     {"id": "T5", "number": 5, "mac": "A4:C1:38:48:4C:8B", "bt_name": "ATC_484C8B"},
     {"id": "T6", "number": 6, "mac": "A4:C1:38:A1:C0:54", "bt_name": "ATC_A1C054"},
     {"id": "T7", "number": 7, "mac": "A4:C1:38:09:D2:A3", "bt_name": "ATC_09D2A3"},
     {"id": "T8", "number": 8, "mac": "A4:C1:38:05:42:E7", "bt_name": "ATC_0542E7"},
]   



# ================================
# sensor locations
# ================================
# 1 - above couch
# 2 - next to overheadprojector
# 3 - window
# 4 - outside
# 5 - oil heater
# 6 - e-heater right side
# 7 - bed
# 8 - bedroom ceiling


# Global locks (file writes only; BLE serialization handled in ble_io)
FILE_LOCK = asyncio.Lock()

# ANSI styling helpers and defaults for table progress
RESET = "\x1b[0m"
BOLD = "\x1b[1m"
_COL_DEFAULT = {
    "red": "31",
    "green": "32",
    "yellow": "33",
    "blue": "34",
    "cyan": "36",
    "white": "37",
    "gray": "90",
}

# Column widths (left-aligned)
ID_W, FIND_W, CONN_W, RX_W, WRITE_W, STATE_W = 3, 12, 13, 10, 10, 32

# ---- ANSI/terminal helpers for stable, non-scrolling table rendering ----
_ANSI_RE = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")

def _strip_ansi(s: str) -> str:
    return _ANSI_RE.sub("", s)

def _term_cols() -> int:
    try:
        return shutil.get_terminal_size().columns
    except Exception:
        try:
            return int(os.environ.get("COLUMNS", "120"))
        except Exception:
            return 120

def _fit_to_cols(text: str, cols: int) -> str:
    raw = _strip_ansi(text)
    if cols <= 0 or len(raw) <= cols:
        return text
    if cols <= 1:
        return "…"
    return raw[:cols - 1] + "…"

def _physical_height(lines: List[str], cols: int) -> int:
    if cols <= 0:
        return max(1, len(lines))
    total = 0
    for line in lines:
        visible = len(_strip_ansi(line))
        rows = max(1, math.ceil(visible / cols)) if cols > 0 else 1
        total += rows
    return total

@dataclass
class DeviceStatus:
    device_id: str
    finding_try: int = 0
    found: bool = False
    connect_try: int = 0
    connected: bool = False
    connection_succeeded: bool = False
    received_total: int = 0
    writing: bool = False
    saved: bool = False
    written_rows: int = 0
    done: bool = False
    error: Optional[str] = None
    state: str = "idle"
    last_update: float = field(default_factory=lambda: time.time())


class THERMOS:
    """
    Downloader facade.

    Minimal config keys (all optional with sane defaults):
      - devices: "master" (default) or list[dict] with keys {id, number, mac, bt_name}
      - data_dir: str or Path (default "data")
      - output_filename: str (default "thermometers.csv")
      - service_uuid, char_uuid
      - scan_timeout, connect_timeout, idle_timeout (floats)
      - retry_pause (float), max_connect_retries (int), max_workers (int)
      - show_progress (bool, default False), progress_hz (float)

    Public API:
      - path = THERMOS(config).download()
      - await THERMOS(config)._async_download()
    """

    def __init__(self, config: Dict[str, Any]):
        self.config = dict(config or {})

        devices_cfg = self.config.get("devices", "master")
        if devices_cfg == "master" or devices_cfg is None:
            self.devices: List[Dict[str, Any]] = MASTER_DEVICE_LIST
        else:
            # assume user provided a list of device dicts
            self.devices = list(devices_cfg)

        self.service_uuid = self.config.get("service_uuid", SERVICE_UUID)
        self.char_uuid = self.config.get("char_uuid", CHAR_UUID)

        self.scan_timeout = float(self.config.get("scan_timeout", 6.0))
        self.connect_timeout = float(self.config.get("connect_timeout", 6.0))
        self.idle_timeout = float(self.config.get("idle_timeout", 4.0))
        self.retry_pause = float(self.config.get("retry_pause", 2.0))
        self.max_connect_retries = int(self.config.get("max_connect_retries", 10))
        self.max_workers = int(self.config.get("max_workers", 8))

        self.show_progress = bool(self.config.get("show_progress", False))
        self.progress_hz = float(self.config.get("progress_hz", 2.0))
        self.serialize_scan = bool(self.config.get("serialize_scan", True))
        # Progress/table configuration (restores original unchanging, colored table)
        self.progress_style = self.config.get("progress_style", "table")  # "table" or "plain"
        pt = dict(self.config.get("progress_table", {}))
        self.progress_use_colors = bool(pt.get("use_colors", True))
        self.ID_W = int(pt.get("id_width", ID_W))
        self.FIND_W = int(pt.get("find_width", FIND_W))
        self.CONN_W = int(pt.get("connect_width", CONN_W))
        self.RX_W = int(pt.get("rx_width", RX_W))
        self.WRITE_W = int(pt.get("write_width", WRITE_W))
        self.STATE_W = int(pt.get("state_width", STATE_W))
        self.COL = {**_COL_DEFAULT, **dict(pt.get("colors", {}))}

        # Instantiate BLE I/O client (encapsulates all Bluetooth-specific operations)
        self.ble = ATCBLEClient(
            service_uuid=self.service_uuid,
            char_uuid=self.char_uuid,
            scan_timeout=self.scan_timeout,
            connect_timeout=self.connect_timeout,
            idle_timeout=self.idle_timeout,
            retry_pause=self.retry_pause,
            max_connect_retries=self.max_connect_retries,
            serialize_scan=self.serialize_scan,
        )
 
        data_dir = self.config.get("data_dir", "data")
        output_filename = self.config.get("output_filename", "thermometers.csv")
        self.data_dir = Path(data_dir)
        self.data_path = self.data_dir / output_filename

        # Track existing records to avoid duplicates: (device_id, unix_ts)
        self.existing_records: Set[Tuple[str, int]] = set()

        # Device statuses populated in run_all
        self.status_by_id: Dict[str, DeviceStatus] = {}
        # Progress rendering state for stable in-place updates (track physical lines)
        self._last_phys_lines = 0
        self._cursor_hidden = False

    @staticmethod
    def parse_memo_packet(data: bytearray):
        # Delegate to BLE I/O parser to keep a single source of truth.
        return ATCBLEClient.parse_memo_packet(data)

    async def scan_for_device(self, status: DeviceStatus, target_mac: str, target_name: str) -> Optional[Any]:
        return await self.ble.scan_for_device(status, target_mac, target_name)

    async def connect_and_read(self, status: DeviceStatus, address: str) -> List[Any]:
        return await self.ble.connect_and_read(status, address)

    async def append_rows(self, device_id: str, rows: List[Any]) -> None:
        status = self.status_by_id[device_id]

        # Filter out duplicates
        new_rows = []
        for r in rows:
            # r is (ts, temp, humi, volt)
            ts = r[0]
            if (device_id, ts) not in self.existing_records:
                new_rows.append(r)
                self.existing_records.add((device_id, ts))

        if not new_rows:
            status.written_rows = 0
            status.done = True
            status.state = "done (0 new)"
            status.last_update = time.time()
            return

        async with FILE_LOCK:
            status.writing = True
            status.state = "writing"
            status.last_update = time.time()
            self.data_dir.mkdir(parents=True, exist_ok=True)
            with open(self.data_path, "a", newline="") as f:
                writer = csv.writer(f)
                for (ts, t, h, v) in new_rows:
                    writer.writerow([
                        device_id,
                        ts,
                        datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S"),
                        t,
                        h,
                        v
                    ])
            status.writing = False
            status.written_rows = len(new_rows)
            status.error = None
            status.done = True
            status.state = f"done ({len(new_rows)} new)"
            status.last_update = time.time()

    async def run_single(self, target: Dict[str, Any]) -> None:
        device_id = target["id"]
        mac = target["mac"]
        name = target["bt_name"]
        status = self.status_by_id[device_id]

        while True:
            dev = await self.scan_for_device(status, mac, name)
            if dev is not None:
                rows = await self.connect_and_read(status, dev.address)
                if rows:
                    await self.append_rows(device_id, rows)
                    return
            await asyncio.sleep(self.retry_pause)

    async def init_output(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        # Only create if it doesn't exist
        if not self.data_path.exists():
            with open(self.data_path, "w", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["device_id", "unix_ts", "datetime", "temp_c", "humidity", "battery_mV"])

    async def load_existing_records(self) -> None:
        if not self.data_path.exists():
            return
        
        try:
            # Simple read to populate the set of known (device_id, ts)
            with open(self.data_path, "r", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    try:
                        did = row.get("device_id")
                        uts = row.get("unix_ts")
                        if did and uts:
                            self.existing_records.add((did, int(uts)))
                    except ValueError:
                        pass
        except Exception as e:
            print(f"Warning: Failed to load existing records: {e}")

    def _render_progress(self, start_time: float) -> None:
        elapsed = time.time() - start_time
        lines = [f"Parallel ATC collection -> {self.data_path.resolve()}",
                 f"Elapsed: {elapsed:5.1f}s"]
        for d in self.devices:
            s = self.status_by_id.get(d["id"])
            if not s:
                continue
            lines.append(
                f"{s.device_id} | scan:{s.finding_try:>2} "
                f"conn:{s.connect_try:>2}{'*' if s.connected else ''} "
                f"rx:{s.received_total:>4} "
                f"write:{'Y' if s.writing else ('D' if s.done else '-')}"
                f" state:{s.state}"
            )
        print("\n".join(lines))

    def _render_table(self, start_time: float) -> None:
        elapsed = time.time() - start_time

        headers = ["ID", "FIND", "CONNECT", "RX(total)", "WRITE", "STATE"]
        widths = (self.ID_W, self.FIND_W, self.CONN_W, self.RX_W, self.WRITE_W, self.STATE_W)
        header_line = " | ".join(h.ljust(w) for h, w in zip(headers, widths))
        sep_line = "-+-".join("-" * w for w in widths)

        def color_txt(text: str, code: str) -> str:
            if self.progress_use_colors:
                return f"\x1b[{code}m{text}{RESET}"
            return text

        cols = _term_cols()

        new_lines: List[str] = []
        title_visible = f"Parallel ATC collection -> {self.data_path.resolve()}"
        title_fitted = _fit_to_cols(title_visible, cols)
        new_lines.append(BOLD + title_fitted + RESET)
        new_lines.append(f"Elapsed: {elapsed:5.1f}s   Updated: {datetime.now().strftime('%H:%M:%S')}")
        new_lines.append("")
        new_lines.append(BOLD + header_line + RESET)
        new_lines.append(sep_line)

        for d in self.devices:
            s = self.status_by_id.get(d["id"])
            if not s:
                continue

            # FIND column
            find_text = f"found({s.finding_try})" if s.found else f"try {s.finding_try}"
            find_padded = find_text.ljust(self.FIND_W)
            find_col = color_txt(find_padded, self.COL["green"] if s.found else self.COL["yellow"])

            # CONNECT column
            if s.connect_try == 0:
                conn_text = "-"
                conn_padded = conn_text.ljust(self.CONN_W)
                conn_col = conn_padded
            else:
                if s.connected:
                    conn_text = f"ok({s.connect_try})"
                    conn_padded = conn_text.ljust(self.CONN_W)
                    conn_col = color_txt(conn_padded, self.COL["green"])
                else:
                    conn_text = f"try {s.connect_try}"
                    conn_padded = conn_text.ljust(self.CONN_W)
                    conn_col = color_txt(conn_padded, self.COL["yellow"])

            # RX column
            rx_text = "-" if s.received_total == 0 else str(s.received_total)
            rx_padded = rx_text.ljust(self.RX_W)
            rx_colored = rx_padded if s.received_total == 0 else color_txt(rx_padded, self.COL["blue"])

            # WRITE column
            if s.writing:
                write_text = "writing"
                write_padded = write_text.ljust(self.WRITE_W)
                write_colored = color_txt(write_padded, self.COL["yellow"])
            elif s.done:
                write_text = "done"
                write_padded = write_text.ljust(self.WRITE_W)
                write_colored = color_txt(write_padded, self.COL["green"])
            else:
                write_text = "-"
                write_padded = write_text.ljust(self.WRITE_W)
                write_colored = write_padded

            # STATE column
            if s.done:
                state_text = "done"
                state_color = self.COL["green"]
            elif s.error or s.state == "connect_failed":
                state_text = (f"error: {s.error}" if s.error else "connect_failed")[:self.STATE_W]
                state_color = self.COL["red"]
            elif s.state in ("scanning", "connecting", "writing"):
                state_text = s.state[:self.STATE_W]
                state_color = self.COL["yellow"]
            elif s.state in ("receiving",):
                state_text = s.state[:self.STATE_W]
                state_color = self.COL["blue"]
            elif s.state in ("received",):
                state_text = s.state[:self.STATE_W]
                state_color = self.COL["green"]
            else:
                state_text = s.state[:self.STATE_W]
                state_color = self.COL["white"]
            state_padded = state_text.ljust(self.STATE_W)
            state_col = color_txt(state_padded, state_color) if state_color else state_padded

            row = " | ".join([
                s.device_id.ljust(self.ID_W),
                find_col,
                conn_col,
                rx_colored,
                write_colored,
                state_col,
            ])
            new_lines.append(row)

        # Calculate previous and current physical line counts to handle wrapping correctly
        new_phys = _physical_height(new_lines, cols)

        # Move cursor to the start of previous block and clear downwards
        if self._last_phys_lines > 0:
            sys.stdout.write(f"\x1b[{self._last_phys_lines}F\x1b[J")
        else:
            if not self._cursor_hidden:
                sys.stdout.write("\x1b[?25l")  # hide cursor
                self._cursor_hidden = True

        # Write full new block
        sys.stdout.write("\n".join(new_lines) + "\n")
        sys.stdout.flush()
        self._last_phys_lines = new_phys

    async def _progress_task(self, start_time: float, refresh_hz: float) -> None:
        period = 1.0 / max(0.1, refresh_hz)
        while True:
            all_finished = all(s.done or s.state == "connect_failed" for s in self.status_by_id.values())
            if self.progress_style == "table":
                self._render_table(start_time)
            else:
                self._render_progress(start_time)
            if all_finished:
                break
            await asyncio.sleep(period)
        if self.progress_style == "table":
            self._render_table(start_time)
        else:
            self._render_progress(start_time)
        # restore cursor visibility after final render
        if self._cursor_hidden:
            sys.stdout.write("\x1b[?25h")
            sys.stdout.flush()
            self._cursor_hidden = False

    async def run_all(self) -> None:
        await self.init_output()
        await self.load_existing_records()
        # Initialize statuses
        self.status_by_id = {d["id"]: DeviceStatus(d["id"]) for d in self.devices}

        start = time.time()
        sem: Optional[asyncio.Semaphore] = None
        if self.max_workers and self.max_workers > 0:
            sem = asyncio.Semaphore(self.max_workers)

        async def _wrapped(target: Dict[str, Any]):
            if sem is None:
                await self.run_single(target)
            else:
                async with sem:
                    await self.run_single(target)

        tasks = [asyncio.create_task(_wrapped(t)) for t in self.devices]
        progress_task = None
        if self.show_progress:
            progress_task = asyncio.create_task(self._progress_task(start_time=start, refresh_hz=self.progress_hz))
        await asyncio.gather(*tasks)
        if progress_task:
            await progress_task
        print(f"Completed. Data saved to: {self.data_path.resolve()}")

    async def _async_download(self) -> str:
        await self.run_all()
        return str(self.data_path.resolve())

    def download(self) -> str:
        """
        Run the full download synchronously.
        Returns the absolute path of the generated CSV.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop and loop.is_running():
            # Keep things minimal: require the async API when inside a running loop.
            raise RuntimeError("download() called from within an active event loop; use: await THERMOS(config)._async_download()")
        return asyncio.run(self._async_download())
