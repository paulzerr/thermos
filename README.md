# Thermometers synchronized with the computer clock

Install the Python dependencies once:

```bash
python -m pip install -r requirements.txt
```

Run from any working directory:

```bash
python /home/rainfern/ALL_PROJECTS/thermos/grab_data.py
```

The entry point has the same download-then-plot flow as the original
`grab_data.py`. Settings are in `config.py`. It selects T1, T3, T4, T6, T7,
and T8, retries Bluetooth failures indefinitely, downloads their full stored
history, updates `output/thermometers.sqlite3`, and saves
`output/temperature.png` covering the last seven days in Amsterdam time.
Paths are relative to this folder, independent of the current working directory.
The legacy Bluetooth and plotting helpers are bundled in `thermos/`, so this repository is self-contained.

To redraw without downloading:

```bash
python /home/rainfern/ALL_PROJECTS/thermos/plot_data.py
```

## Time and synchronization

- **Device timestamps are never used**, including for ordering, spacing, matching,
  or duplicate detection. Raw packets retain their original bytes for auditing.
  The transfer's record indexes supply order, newest to oldest.
- **First import is an estimate.** Its newest history record is anchored at the
  system-clock download start. Older records are spaced using the per-sensor
  `sample_seconds` config. Actual logging phase is unknown; historical changes
  to the logging interval cannot be reconstructed from values alone. The initial
  backfill is therefore approximate, not a recovery of exact historical dates.
- **Later imports match sequences of all three values:** temperature, humidity,
  and battery voltage. A unique sequence ending at the database's newest sample
  must match, and every overlapping record must agree. This handles ring-buffer
  rollover while keeping repeated measurements as distinct samples.
- Matched records keep their timestamps. New records are interpolated between
  the last saved record's time and the new system-clock download anchor. An
  identical re-download adds nothing and never moves the history forward.
- Flat, ambiguous, conflicting, or nonoverlapping history is retained in the
  raw-packet tables and flagged `unmatched`. It is not silently assigned dates
  or merged. A clock moving backwards is also flagged.
- **Live temperatures are separate** from stored, averaged history. A live
  advertisement captured during discovery is timestamped with the system clock
  and shown as a dot on the graph. The newest logged average can lag the display.

The configured logging intervals are 48 seconds (T1), 120 seconds (T4), and
1,800 seconds (T3/T6/T7/T8), based on the observed logging cadence. Change
`sample_seconds` if device logging settings change. It does not configure sensors.

## Persistence and retries

Raw notifications are written as they arrive, committed every 128 packets and
on completion/interruption. A transfer is accepted only after its explicit
end marker and contiguous record indexes. Disconnections/stalls trigger another
attempt; there is no overall deadline. Ctrl+C stops the runner and preserves
the received packets. A process crash can lose at most the uncommitted packet
batch; already synchronized history is committed transactionally.

Each run saves a complete pre-run SQLite backup (or a declaration that no
database existed), plus the exact executed SQL in `output/runs/`. The lock file
prevents overlapping manual/cron runs. No scheduler is installed automatically.
The database contains all history, live observations, raw downloads, and alignment
results; the plotted window is seven days.

Bluetooth connection/scanning behavior follows `thermos/ble_io.py`. Only the
read-history request `35 ff ff 00 00` is sent. The old optional `55` configuration
request is omitted: history reads do not need it. Device clock and configuration
settings are not changed. Protocol reference:
[pvvx firmware history transfer](https://github.com/pvvx/ATC_MiThermometer/blob/master/src/ble.c)
and [command parser](https://github.com/pvvx/ATC_MiThermometer/blob/master/src/cmd_parser.c).

Run the synchronization regression tests:

```bash
cd /home/rainfern/ALL_PROJECTS/thermos
python -m unittest -v test_sync
```

## Included output

The repository includes `output/thermometers.sqlite3` and `output/temperature.png`.
SQLite contains raw packets, history, live observations, and alignment provenance.
Runtime backups, SQL audit logs, lock files, and console logs stay local and are
excluded from Git.

On the initial run, T3 history was recovered from a previous raw capture plus
a partial current transfer, using host capture times and matching values. Its
newest five logged records were unavailable at that point; recovery provenance
is stored in the database. A later successful download can fill that gap.
