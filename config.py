"""Settings for the independent, system-clock-based thermometer app."""
from pathlib import Path
import json

ROOT = Path(__file__).resolve().parent
from thermos.data_grabber import MASTER_DEVICE_LIST

SENSORS = ("T1", "T2", "T3", "T4", "T6", "T7", "T8")
CONFIG = {
    "devices": [dict(d) for d in MASTER_DEVICE_LIST if d["id"] in SENSORS],
    "data_dir": str(ROOT / "output"),
    "output_filename": "thermometers.sqlite3",
    "scan_timeout": 12.0,
    "connect_timeout": 30.0,
    "idle_timeout": 6.0,
    "retry_pause": 2.0,
    "adapter": "hci1",  # The single adapter used in the live connection tests.
    "progress_hz": 4.0,
    "parallel_devices": 3,
    "outside_temperature": {"location": "Maastricht, NL", "station": "6380"},
    # Seconds between stored averages. Used only for the initial estimated
    # backfill and older records; overlap alignment never uses device clocks.
    "sample_seconds": {"T1": 48.0, "T2": 1800.0, "T3": 1800.0, "T4": 120.0,
                       "T6": 1800.0, "T7": 1800.0, "T8": 1800.0},
    "minimum_overlap": 8,
    "plot": {
        "out_dir": str(ROOT / "output"),
        "tz": "Europe/Amsterdam",
        "days": 7,
        "devices": [*SENSORS, "outside_temperature"],
        "save_only": True,
        "figsize": (16, 9),
        "linewidth": 1.3,
        "temperature_ylim": None,
        "temperature_top_devices": [],
        "legend": {"ncol": 3},
        "colors": {"T1": "#1f77b4", "T2": "#ff7f0e", "T3": "#2ca02c", "T4": "#d62728",
                   "T6": "#8c564b", "T7": "#e377c2", "T8": "#7f7f7f",
                   "outside_temperature": "#17becf"},
    },
}

# Keep machine-specific settings outside the tracked source.
local_config = ROOT / 'config.local.json'
if local_config.exists():
    overrides: dict = json.loads(local_config.read_text())
    CONFIG.update({key: value for key, value in overrides.items() if key != 'plot'})
    CONFIG['plot'].update(overrides.get('plot', {}))
