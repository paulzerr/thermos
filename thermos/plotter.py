#!/usr/bin/env python3
# Parameterized plotter (no CLI) for single-file CSV produced by data_grabber.THERMOS

import os
import pandas as pd
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib.ticker import MultipleLocator, NullFormatter, FuncFormatter
from pathlib import Path
from typing import Dict, Optional, Tuple, List, Any

# TZ support: prefer Python 3.9+ zoneinfo, fallback to python-dateutil if unavailable
try:
    from zoneinfo import ZoneInfo  # Python &#62;= 3.9
except Exception:
    ZoneInfo = None
    try:
        from dateutil import tz as _dateutil_tz  # Fallback for Python &#60; 3.9
    except Exception:
        _dateutil_tz = None


class THERMOS:
    """
    Plotter facade.

    Config keys (under config["plot"] unless noted):
      - data_dir (top-level): default "data"
      - output_filename (top-level): default "thermometers.csv"
      - csv_path: optional explicit path, overrides data_dir/output_filename
      - out_dir: default data_dir/plots
      - tz: default "Europe/Amsterdam"
      - min_year: default 2016
      - max_future_hours: default 24
      - devices: optional list of device IDs to include
      - days: optional number of trailing days to plot, counted back from the newest sample
      - save_only: False to show figures after saving
      - figsize: (w,h) default (16,9)
      - linewidth: default 1.6
      - colors: dict mapping device_id &#45;&#62; color string
      - legend: dict with keys ncol, frameon, framealpha, facecolor, edgecolor
      - temperature_ylim: optional [min, max] for the main temperature subplot
      - temperature_top_devices: device IDs shown in the upper temperature subplot
      - y_ticks: dict per chart {"temperature": {"major":1.0,"minor":0.2}, ...}
      - grid: dict with keys {"major_color","#666666","major_alpha",0.65,"major_lw",1.1,
                              "minor_color","#B5B5B5","minor_alpha",0.35,"minor_lw",0.7,"minor_ls","--"}
    """

    def __init__(self, config: Dict[str, Any]):
        self.config = dict(config or {})
        p = dict(self.config.get("plot", {}))

        self.data_dir = Path(self.config.get("data_dir", "data"))
        default_csv = self.data_dir / self.config.get("output_filename", "thermometers.csv")
        self.csv_path = Path(self.config.get("csv_path", default_csv))

        self.out_dir = Path(p.get("out_dir", self.data_dir / "plots"))
        self.tz = p.get("tz", "Europe/Amsterdam")
        self.min_year = 2016
        self.max_future_hours = int(p.get("max_future_hours", 24))
        self.devices = p.get("devices")  # None or list[str]
        self.days = p.get("days")
        self.save_only = bool(p.get("save_only", False))

        self.figsize = tuple(p.get("figsize", (16, 9)))
        self.linewidth = float(p.get("linewidth", 1.6))
        self.temperature_ylim = p.get("temperature_ylim", (0, 30))
        self.temperature_top_devices = set(p.get("temperature_top_devices", ("T5", "T6")))
        self.colors: Dict[str, str] = dict(p.get("colors", {}))
        self.device_names = dict(p.get("names", {
            "T1": "couch",
            "T2": "floor",
            "T3": "windowsill",
            "T4": "outside",
            "T5": "oil heater",
            "T6": "e-heater",
            "T7": "bed",
            "T8": "bedroom ceiling"
        }))
        self.legend = {
            "ncol": int(p.get("legend", {}).get("ncol", 1)),
            "frameon": bool(p.get("legend", {}).get("frameon", True)),
            "framealpha": float(p.get("legend", {}).get("framealpha", 0.5)),
            "facecolor": p.get("legend", {}).get("facecolor", "white"),
            "edgecolor": p.get("legend", {}).get("edgecolor", "#cccccc"),
        }
        self.y_ticks = p.get("y_ticks", {
            "temperature": {"major": 5.0, "minor": 1.0},
            "humidity": {"major": 5.0, "minor": 1.0},
            "battery": {"major": 100.0, "minor": 20.0},
        })
        self.grid = p.get("grid", {
            "major_color": "#333333", "major_alpha": 0.8, "major_lw": 0.8,
            "minor_color": "#888888", "minor_alpha": 0.5, "minor_lw": 0.8, "minor_ls": "-",
        })

    # ---------- time parsing helpers ----------
    @staticmethod
    def _parse_time_columns(df, tz: str) -> Tuple[Any, Optional[Any]]:
        dt_utc = None
        normalized_unix = None

        if "unix_ts" in df.columns:
            unix_series = pd.to_numeric(df["unix_ts"], errors="coerce")
            if unix_series.dropna().median() > 1e11:
                normalized_unix = (unix_series / 1000.0).astype("float")
            else:
                normalized_unix = unix_series.astype("float")
            dt_utc = pd.to_datetime(normalized_unix, unit="s", utc=True, errors="coerce")

        if (dt_utc is None or dt_utc.isna().all()) and "datetime" in df.columns:
            parsed = pd.to_datetime(df["datetime"], errors="coerce", utc=False)
            tzinfo_obj = None
            if 'ZoneInfo' in globals() and ZoneInfo is not None:
                try:
                    tzinfo_obj = ZoneInfo(tz)
                except Exception:
                    tzinfo_obj = None
            if tzinfo_obj is None and '_dateutil_tz' in globals() and _dateutil_tz is not None:
                tzinfo_obj = _dateutil_tz.gettz(tz)
            if getattr(parsed.dt, "tz", None) is None and tzinfo_obj is not None:
                parsed = parsed.dt.tz_localize(tzinfo_obj)
            dt_utc = parsed.dt.tz_convert("UTC")

        if dt_utc is None or dt_utc.isna().all():
            return df, None

        # target tz
        if isinstance(tz, str) and tz.lower() == "utc":
            df["dt"] = dt_utc
        else:
            tzinfo_obj = None
            if 'ZoneInfo' in globals() and ZoneInfo is not None:
                try:
                    tzinfo_obj = ZoneInfo(tz)
                except Exception:
                    tzinfo_obj = None
            if tzinfo_obj is None and '_dateutil_tz' in globals() and _dateutil_tz is not None:
                tzinfo_obj = _dateutil_tz.gettz(tz)
            if tzinfo_obj is not None:
                df["dt"] = dt_utc.dt.tz_convert(tzinfo_obj)
            else:
                print(f"[thermos-plotter] TZ '{tz}' not available; using UTC")
                df["dt"] = dt_utc

        if normalized_unix is not None:
            df["unix_ts"] = pd.to_numeric(normalized_unix, errors="coerce").round().astype("Int64")

        return df, dt_utc

    def _sanitize_and_split(self, df_all: Any) -> Dict[str, Any]:
        required = {"device_id"}
        if not required.issubset(df_all.columns):
            raise ValueError(f"CSV missing required column(s): {required - set(df_all.columns)}")

        for col in ["temp_c", "humidity", "battery_mV"]:
            if col in df_all.columns:
                df_all[col] = pd.to_numeric(df_all[col], errors="coerce")

        df_all, dt_utc_series = self._parse_time_columns(df_all, self.tz)
        if dt_utc_series is None or dt_utc_series.isna().all():
            raise ValueError("No usable timestamps from unix_ts or datetime")

        now_utc = pd.Timestamp.now(tz="UTC")
        min_utc = pd.Timestamp(f"{self.min_year}-01-01 00:00:00", tz="UTC")
        max_utc = now_utc + pd.Timedelta(hours=self.max_future_hours)
        valid_mask = (dt_utc_series >= min_utc) & (dt_utc_series <= max_utc)

        dropped = int((~valid_mask).sum())
        if dropped > 0:
            print(f"[thermos-plotter] Dropping {dropped} out-of-window samples (min_year={self.min_year}, max_future_hours={self.max_future_hours})")

        df_all = df_all.loc[valid_mask].copy()

        result: Dict[str, Any] = {}
        for dev, df in df_all.groupby("device_id"):
            keep_cols = [c for c in ["device_id", "unix_ts", "dt", "temp_c", "humidity", "battery_mV"] if c in df.columns]
            dfx = df[keep_cols].copy()

            if "unix_ts" in dfx.columns:
                dfx = dfx.sort_values("unix_ts").drop_duplicates(subset=["unix_ts"])
            else:
                dfx = dfx.sort_values("dt").drop_duplicates(subset=["dt"])

            result[dev] = dfx

        if result:
            devices = ", ".join(sorted(result.keys()))
            print(f"[thermos-plotter] Loaded data for devices: {devices}")

        return result

    # ---------- plotting ----------
    def _finish_figure(self, ax, y_major=None, y_minor=None):
        ax.set_xlabel("Time", labelpad=6)

        # X-axis: Major at 00 (date label), Minor at 06, 12, 18
        ax.xaxis.set_major_locator(mdates.HourLocator(byhour=[0]))
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d"))
        ax.xaxis.set_minor_locator(mdates.HourLocator(byhour=[6, 12, 18]))
        ax.xaxis.set_minor_formatter(NullFormatter())
        
        # Slightly smaller font for x-axis
        ax.tick_params(axis="x", labelsize="small")

        if y_major is not None:
            ax.yaxis.set_major_locator(MultipleLocator(y_major))
        if y_minor is not None:
            ax.yaxis.set_minor_locator(MultipleLocator(y_minor))

        ax.grid(which="major", axis="both",
                color=self.grid.get("major_color", "#666666"),
                alpha=self.grid.get("major_alpha", 0.65),
                linewidth=self.grid.get("major_lw", 1.1))
        ax.grid(which="minor", axis="both",
                color=self.grid.get("minor_color", "#B5B5B5"),
                alpha=self.grid.get("minor_alpha", 0.35),
                linewidth=self.grid.get("minor_lw", 0.7),
                linestyle=self.grid.get("minor_ls", "-"))

        ax.margins(x=0.01, y=0.05)

    def _style_defaults(self):
        plt.rcParams.update({
            "axes.titlesize": 20,
            "axes.labelsize": 14,
            "xtick.labelsize": 12,
            "ytick.labelsize": 12,
            "legend.fontsize": 12,
        })

    def load(self) -> Dict[str, Any]:
        if not os.path.exists(self.csv_path):
            raise FileNotFoundError(f"Input CSV not found: {self.csv_path}")
        df_all = pd.read_csv(self.csv_path)
        if self.devices:
            df_all = df_all[df_all["device_id"].isin(self.devices)].copy()
        return self._sanitize_and_split(df_all)

    def plot(self) -> Tuple[str, str, str]:
        data_by_dev = self.load()
        if not data_by_dev:
            raise RuntimeError("No data to plot (after filtering).")

        os.makedirs(self.out_dir, exist_ok=True)
        self._style_defaults()

        # Assign colors to ensure distinctness across subplots
        default_colors = plt.rcParams['axes.prop_cycle'].by_key()['color']
        dev_colors = {}
        for i, dev in enumerate(sorted(data_by_dev.keys())):
            if dev in self.colors:
                dev_colors[dev] = self.colors[dev]
            else:
                dev_colors[dev] = default_colors[i % len(default_colors)]

        # Temperature
        if self.temperature_top_devices:
            fig_t, (ax_t1, ax_t2) = plt.subplots(2, 1, figsize=self.figsize, sharex=True,
                                               gridspec_kw={'height_ratios': [1, 4], 'hspace': 0.05})
        else:
            fig_t, ax_t2 = plt.subplots(figsize=self.figsize)
            ax_t1 = None

        top_devs = self.temperature_top_devices
        
        for dev, df in sorted(data_by_dev.items()):
            if "dt" in df.columns and "temp_c" in df.columns and not df["temp_c"].dropna().empty:
                label = f"{dev} - {self.device_names.get(dev)}" if dev in self.device_names else dev
                color = dev_colors.get(dev)
                if dev in top_devs:
                    ax_t1.plot(df["dt"], df["temp_c"], label=label, linewidth=self.linewidth, color=color)
                else:
                    ax_t2.plot(df["dt"], df["temp_c"], label=label, linewidth=self.linewidth, color=color)

        if self.days is not None:
            latest_dt = max(
                df["dt"].max()
                for df in data_by_dev.values()
                if "dt" in df.columns and not df["dt"].dropna().empty
            )
            start_dt = latest_dt - pd.Timedelta(days=float(self.days))
            ax_t2.set_xlim(start_dt, latest_dt)

        if ax_t1 is not None:
            # Top plot styling (High Temp)
            ax_t1.set_ylim(15, 55)
            ax_t1.set_yticks([20, 30, 40, 50])
        
            # Grid for top plot: X-axis matches bottom (major+minor), Y-axis only major
            ax_t1.grid(which="major", axis="both",
                       color=self.grid.get("major_color"),
                       alpha=self.grid.get("major_alpha"),
                       linewidth=self.grid.get("major_lw"))
            ax_t1.grid(which="minor", axis="x",
                       color=self.grid.get("minor_color"),
                       alpha=self.grid.get("minor_alpha"),
                       linewidth=self.grid.get("minor_lw"),
                       linestyle=self.grid.get("minor_ls"))

            ax_t1.legend(ncol=self.legend["ncol"], frameon=self.legend["frameon"], framealpha=self.legend["framealpha"],
                         facecolor=self.legend["facecolor"], edgecolor=self.legend["edgecolor"])
            ax_t1.margins(x=0.01, y=0.05)

        # Bottom plot styling (Normal Temp)
        ax_t2.set_ylabel("Temperature (°C)", labelpad=6)
        if self.temperature_ylim is not None:
            ax_t2.set_ylim(*self.temperature_ylim)
        yt = self.y_ticks.get("temperature", {})
        self._finish_figure(ax_t2, y_major=yt.get("major"), y_minor=yt.get("minor"))
        ax_t2.legend(ncol=self.legend["ncol"], frameon=self.legend["frameon"], framealpha=self.legend["framealpha"],
                     facecolor=self.legend["facecolor"], edgecolor=self.legend["edgecolor"])

        temp_path = str(self.out_dir / "temperature.png")
        #fig_t.tight_layout()
        fig_t.savefig(temp_path, dpi=150)

        # Humidity
        #fig_h, ax_h = plt.subplots(figsize=self.figsize)
        #for dev, df in sorted(data_by_dev.items()):
        #    if "dt" in df.columns and "humidity" in df.columns and not df["humidity"].dropna().empty:
        #        label = f"{dev} - {self.device_names.get(dev)}" if dev in self.device_names else dev
        #        ax_h.plot(df["dt"], df["humidity"], label=label, linewidth=self.linewidth, color=self.colors.get(dev))
        #ax_h.set_ylabel("Humidity (%)", labelpad=6)
        #yh = self.y_ticks.get("humidity", {})
        #self._finish_figure(ax_h, y_major=yh.get("major"), y_minor=yh.get("minor"))
        #ax_h.legend(ncol=self.legend["ncol"], frameon=self.legend["frameon"], framealpha=self.legend["framealpha"],
        #            facecolor=self.legend["facecolor"], edgecolor=self.legend["edgecolor"])
        #hum_path = str(self.out_dir / "humidity.png")
        #fig_h.tight_layout()
        #fig_h.savefig(hum_path, dpi=150)

        # Battery
        #fig_b, ax_b = plt.subplots(figsize=self.figsize)
        #for dev, df in sorted(data_by_dev.items()):
        #    if "dt" in df.columns and "battery_mV" in df.columns and not df["battery_mV"].dropna().empty:
        #        label = f"{dev} - {self.device_names.get(dev)}" if dev in self.device_names else dev
        #        ax_b.plot(df["dt"], df["battery_mV"], label=label, linewidth=self.linewidth, color=self.colors.get(dev))
        #ax_b.set_ylabel("Battery (mV)", labelpad=6)
        #yb = self.y_ticks.get("battery", {})
        #self._finish_figure(ax_b, y_major=yb.get("major"), y_minor=yb.get("minor"))
        #ax_b.legend(ncol=self.legend["ncol"], frameon=self.legend["frameon"], framealpha=self.legend["framealpha"],
        #            facecolor=self.legend["facecolor"], edgecolor=self.legend["edgecolor"])
        #batt_path = str(self.out_dir / "battery.png")
        #fig_b.tight_layout()
        #fig_b.savefig(batt_path, dpi=150)

        if not self.save_only:
            plt.show()
        else:
            plt.close(fig_t)
            #plt.close(fig_h)
            #plt.close(fig_b)

        return temp_path, None, None
