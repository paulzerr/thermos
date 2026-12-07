#!/usr/bin/env python3
"""
Central configuration loader for THERMOS.

Search order (first found wins):
 1) Environment variable THERMOS_CONFIG pointing to a JSON file
 2) Explicit path passed to load_config/find_config_path
 3) Repository root config.json (one directory above the thermos package)
 4) Current working directory config.json

Structure:
{
  "service_uuid": "00001f10-0000-1000-8000-00805f9b34fb",
  "char_uuid":    "00001f1f-0000-1000-8000-00805f9b34fb",
  "devices": [
    {"id": "T1", "number": 1, "mac": "...", "bt_name": "..."},
    ...
  ]
}

If no file is found, DEFAULT_CONFIG below is used.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

DEFAULT_CONFIG: Dict[str, Any] = {
    "service_uuid": "00001f10-0000-1000-8000-00805f9b34fb",
    "char_uuid": "00001f1f-0000-1000-8000-00805f9b34fb",
    "devices": [
        # {"id": "T1", "number": 1, "mac": "A4:C1:38:4A:EA:F7", "bt_name": "ATC_4AEAF7"},
        # {"id": "T2", "number": 2, "mac": "A4:C1:38:B4:CA:DA", "bt_name": "ATC_B4CADA"},
        # {"id": "T3", "number": 3, "mac": "A4:C1:38:B8:1C:80", "bt_name": "ATC_B81C80"},
        # {"id": "T4", "number": 4, "mac": "A4:C1:38:78:69:29", "bt_name": "ATC_786929"},
        # {"id": "T5", "number": 5, "mac": "A4:C1:38:48:4C:8B", "bt_name": "ATC_484C8B"},
        # {"id": "T6", "number": 6, "mac": "A4:C1:38:A1:C0:54", "bt_name": "ATC_A1C054"},
        # {"id": "T7", "number": 7, "mac": "A4:C1:38:09:D2:A3", "bt_name": "ATC_09D2A3"},
        # {"id": "T8", "number": 8, "mac": "A4:C1:38:05:42:E7", "bt_name": "ATC_0542E7"},
        {"id": "M1", "number": 1, "mac": "A4:C1:38:32:97:9D", "bt_name": "ATC_0542E7"},
    ],
}

def _env_config_path() -> Optional[Path]:
    env = os.environ.get("THERMOS_CONFIG")
    if not env:
        return None
    p = Path(env).expanduser()
    return p if p.is_file() else None

def _default_search_paths() -> List[Path]:
    # repo root is one level above this file's directory
    repo_root = Path(__file__).resolve().parent.parent
    return [
        repo_root / "config.json",
        Path.cwd() / "config.json",
    ]

def find_config_path(candidate: Optional[Union[str, Path]] = None) -> Optional[Path]:
    # 1) env
    p = _env_config_path()
    if p:
        return p
    # 2) explicit
    if candidate:
        p = Path(candidate).expanduser()
        if p.is_file():
            return p
    # 3) defaults
    for d in _default_search_paths():
        if d.is_file():
            return d
    return None

def load_config(path: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    p = find_config_path(path)
    if p:
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
            # Minimal validation
            if not isinstance(data, dict):
                raise ValueError("config root must be an object")
            return data
        except Exception:
            # Fall through to default
            pass
    return DEFAULT_CONFIG.copy()

def get_devices(cfg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    cfg = cfg or load_config()
    devices = cfg.get("devices", DEFAULT_CONFIG["devices"])
    # Ensure it's a list of dicts
    return list(devices)

def get_service_uuid(cfg: Optional[Dict[str, Any]] = None) -> str:
    cfg = cfg or load_config()
    return str(cfg.get("service_uuid", DEFAULT_CONFIG["service_uuid"]))

def get_char_uuid(cfg: Optional[Dict[str, Any]] = None) -> str:
    cfg = cfg or load_config()
    return str(cfg.get("char_uuid", DEFAULT_CONFIG["char_uuid"]))
