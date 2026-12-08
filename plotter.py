"""Read SQLite into the existing plotter, with a host-clock seven-day window."""
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from zoneinfo import ZoneInfo

import matplotlib.dates as mdates
import pandas as pd
from thermos.plotter import THERMOS as OriginalPlotter


class THERMOS(OriginalPlotter):
    def __init__(self, config):
        super().__init__(config)
        self.database = Path(config['data_dir']) / config['output_filename']
        self.window_end = time.time()
        self.window_start = self.window_end - float(self.days) * 86400
        if config['plot'].get('start_date'):
            self.window_start = max(self.window_start,
                                    pd.Timestamp(config['plot']['start_date'], tz=self.tz).timestamp())
        self.live_rows = []
        self.outside_rows = []

    def load(self):
        with closing(sqlite3.connect(self.database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            frame = pd.read_sql_query("""
                SELECT sensor AS device_id, recorded_at AS unix_ts,
                       temperature / 100.0 AS temp_c, humidity / 100.0 AS humidity,
                       battery AS battery_mV FROM history
                WHERE recorded_at >= ? AND recorded_at <= ?
            """, db, params=(self.window_start, self.window_end))
            db.row_factory = sqlite3.Row
            self.live_rows = db.execute("""
                SELECT l.* FROM live l JOIN
                (SELECT sensor, MAX(observed_at) AS t FROM live GROUP BY sensor) latest
                ON l.sensor=latest.sensor AND l.observed_at=latest.t
                WHERE l.observed_at >= ? AND l.observed_at <= ?
            """, (self.window_start, self.window_end)).fetchall()
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='outside_temperature_samples'").fetchone():
                self.outside_rows = db.execute("""
                    SELECT recorded_at AS observed_at, temperature / 100.0 AS temp_c
                    FROM outside_temperature_samples
                    WHERE recorded_at >= ? AND recorded_at <= ? ORDER BY recorded_at
                """, (self.window_start, self.window_end)).fetchall()
        if self.devices:
            frame = frame[frame.device_id.isin(self.devices)].copy()
        return self._sanitize_and_split(frame)

    def _finish_figure(self, ax, y_major=None, y_minor=None):
        super()._finish_figure(ax, y_major, y_minor)
        zone = ZoneInfo(self.tz)
        start = pd.Timestamp(self.window_start, unit='s', tz='UTC')
        end = pd.Timestamp(self.window_end, unit='s', tz='UTC')
        ax.set_xlim(start, end)
        ax.xaxis.set_major_locator(mdates.DayLocator(tz=zone))
        ax.xaxis.set_major_formatter(mdates.DateFormatter('%d %b', tz=zone))
        ax.figure.suptitle(f"Temperature · last {self.days} days · {self.tz}", fontsize=18)
        if self.outside_rows and (not self.devices or 'outside_temperature' in self.devices):
            ax.plot([pd.Timestamp(r['observed_at'], unit='s', tz='UTC') for r in self.outside_rows],
                    [r['temp_c'] for r in self.outside_rows], marker='o', markersize=4,
                    linewidth=self.linewidth, drawstyle='steps-post', color=self.colors.get('outside_temperature'),
                    label='outside_temperature · Maastricht (Buienradar.nl / KNMI)')
        for row in self.live_rows:
            sensor = row['sensor']
            if self.devices and sensor not in self.devices:
                continue
            ax.scatter(pd.Timestamp(row['observed_at'], unit='s', tz='UTC'),
                           row['temperature'] / 100, s=35, zorder=5,
                           color=self.colors.get(sensor), edgecolors='white', linewidths=0.6)
