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
`grab_data.py`. Settings are in `config.py`. It selects T1, T2, T3, T4, T6, T7,
and T8, retries Bluetooth failures indefinitely, downloads recent history with
verified overlap, updates `output/thermometers.sqlite3`, and saves
`output/temperature.png` covering the last seven days in Amsterdam time.
Paths are relative to this folder, independent of the current working directory.
The legacy Bluetooth and plotting helpers are bundled in `thermos/`, so this repository is self-contained.

After an authorized GitHub push, deploy the exact pushed commit to VIM3 using
the [deployment workflow](VIM3_DEPLOYMENT.md). It preserves the board's database,
environment, `hci0`, December 5 plotting cutoff and read-only Android service.
Machine-specific overrides live in untracked `config.local.json`. Collection
takes the deployment lock before importing app code. Unattended updating is
proposed in that workflow and remains disabled.

The read-only Android endpoint source is `phone_server.py`. It includes T2
(`A4:C1:38:B4:CA:DA`, label `floor`) along with the other sensors and weather.
The existing Android app discovers these series from the JSON response; no APK
update is needed. The endpoint remains a separate service: a collector deployment
alone does not update its installed `/home/khadas/thermos-phone/server.py` copy.
See the phone endpoint section in [the deployment workflow](VIM3_DEPLOYMENT.md).

Each `grab_data.py` run also fetches **outside_temperature** for Maastricht, NL,
before the Bluetooth downloads, using the free
[Buienradar.nl observation feed](https://www.buienradar.nl/overbuienradar/gratis-weerdata).
Its Maastricht station (`6380`) supplies KNMI observations updated every ten
minutes. It needs no API key. These are station measurements near Maastricht
Airport, not city-center measurements or modeled forecasts.

The `outside_temperature` SQLite table retains each original report, temperature
in hundredths of °C, source, station, observation time and computer retrieval
time. Naive feed timestamps are interpreted in Europe/Amsterdam. Original
reports are deduplicated by source, station and observation time.
`outside_temperature_samples` repeats these values on a 48-second grid, matching
the fastest configured sensor (`min(sample_seconds)`). Every repeated row
references its original report: duplication adds no measurement precision.
A new observation replaces the previous value from its own measurement time.
Missing reporting intervals stay empty; values are not carried forward beyond
ten minutes. The earlier saved NOAA METAR observation is retained, with a
30-minute validity limit for its repeated values. Repeats extend only as far as
the current collection time and are plotted as steps in the same panel.

Observations over three hours old or more than five minutes in the future are
rejected and logged. Network failures are logged without stopping Bluetooth
collection. Request/response files, a full database before snapshot and exact
SQL are saved in the run's `outside_temperature/` folder. This feature fetches
the latest report once per data run; it does not install continuous polling or
recover reports missed between runs. The saved KNMI archive provides a
measured historical backfill from KNMI's public Data Explorer, from 1 December
2026 through 8 December 2026. Its ten-minute observations use the same
48-second duplication grid and ten-minute validity limit. They are provisional
station measurements, not modeled temperatures. The original source response,
request and normalized observations are saved in
[`reports/2026-12-08-outside-temperature/`](reports/2026-12-08-outside-temperature/).
To reimport that saved archive and redraw the plot, without Bluetooth or network
access, run `python backfill_outside.py`. Reimporting does not duplicate reports.
It takes the downloader's lock and saves a full database before snapshot plus
the exact SQL in `output/runs/`. This command imports the included archive;
it does not fetch future historical data automatically.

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
- **Live temperatures are separate** from stored, averaged history. When the
  discovery advertisement includes a decodable temperature, it is timestamped
  with the system clock and shown as a dot on the graph. A sensor is accepted by
  MAC address or name even without a temperature payload. The newest logged
  average can lag the display.

The configured logging intervals are 48 seconds (T1), 120 seconds (T4), and
1,800 seconds (T2/T3/T6/T7/T8), based on the observed logging cadence. Change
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

The terminal shows one table and updates changed rows in place. A completed
sensor keeps `ok (N)` in CONNECT, where N is the total connection-attempt count;
it never returns to the queue. Redirected output contains only the final table.
WRITE becomes `done` as soon as the database save finishes; STATE separately
shows `disconnecting` until the radio has been released.

Each run saves `run.log` (application messages, errors, tracebacks, warnings,
and Bluetooth-library debug messages), `events.jsonl` (timed queue, scan,
connection, transfer, save and disconnect events), and `discovery.jsonl`.
`bluetooth-service.log` captures the system Bluetooth service's messages for
the run, including crashes or restarts. The final sensor statuses and cumulative
connection counts are saved in the event log even when a run is stopped.
Advertisements, including signal strength and service payloads, are logged.
Every history notification remains in SQLite and the SQL audit. Diagnostic
messages and plotting messages go to files, not into the terminal table.

Discovery summaries are appended to the run's `discovery.jsonl`.
`no_advertisements` means no advertisement callbacks arrived; `target_not_seen`
means other devices appeared; `found` means the sensor matched its MAC or name,
regardless of temperature decoding. `scan_error` records a scanner failure.
The summaries include advertisement-event counts for that wait, the cumulative
number of unique devices seen in the run, target sightings, optional decoding errors, and the target's last-seen UTC time and
RSSI in dBm, retained across retries within that run. Event counts represent
Bleak callbacks, not every packet transmitted over the air.

One adapter is selected at the start of the run and kept for the entire run.
This computer uses `adapter: "hci1"`, the adapter used in the live tests.
On a different computer, set `adapter` in `config.py` to its adapter name, or
`None` to select a powered adapter automatically once at startup.
`parallel_devices: 3` limits simultaneous sensor sessions on that one adapter.
Connection setup takes turns, while connected sensors download, save and
release their links in parallel. There are no separate Bluetooth worker
processes or extra adapters. The database writes run in one event loop.

The app loads the known sensor objects already held by BlueZ on the selected
adapter. These can connect without waiting for a new sighting. One shared
background scan refreshes all configured entries together while sensors wait to
connect; a Python cache alone cannot keep an unpaired BlueZ entry alive.
If a sensor is absent or BlueZ forgets it, the same scanner finds it, including sensors that are
not yet at the front of the connection queue. Scanning stays active until
every sensor is connected or finished. BlueZ was observed deleting waiting
unpaired entries roughly half a minute after their last sighting, even during
a scan; a Python object cannot prevent that deletion. Lost entries still
trigger fresh discovery and retry. Once no unconnected sensor is
waiting, discovery stops. If a sensor was forgotten, discovery stays active
through its successful reconnection before it can stop again. Retries reuse their sensor
object; device-not-found failures invalidate only that sensor and wait for a
fresh advertisement. This does not
pair devices or change persistent Bluetooth settings. BlueZ can discard
unpaired objects between runs; a fresh advertisement is then still necessary.
Stable addresses and names are already recorded in `config.py`'s device list.
Bleak's existing service cache is reused when available; after a failed attempt
the next connection resolves services again instead of trusting that cache.
The incoming notification channel is explicitly closed before disconnecting.
Disconnect errors are logged and do not invalidate saved history when the link
is already closed.
Failed attempts release their session slot and rejoin the queue behind other
sensors. Finished sensors never reconnect. There are no hidden address-based
searches. Attempts are counted across the whole run, with success, failure and
duration logged. The connection timeout remains configurable separately from
scanning and stalled-transfer timeouts. Its timer starts when that sensor
actually begins connecting, not while it waits for another connection setup.
The default connection allowance is 30 seconds. An 8 December 2026 test ran 54
connection-only trials over 17 minutes, rotating 10/20/30-second limits across
all six sensors for three rounds on one adapter. After excluding 15 searches
that did not find the sensor, connections succeeded 7/12 times at 10 seconds,
10/13 at 20 seconds, and 14/14 at 30 seconds. Successful connections took
3.2–23.9 seconds. This run favored 30 seconds; it does not establish a universal
success rate or simultaneous-connection capacity. Successful attempts proceed
immediately without waiting out the allowance.
The [saved timeout assessment](reports/2026-12-08-bluetooth/README.md) includes
retry costs, uncertainty, per-sensor differences, discovery misses and all 54
original trial records. About 25 seconds is an untested candidate; the best
tested limit remains 30 seconds. Reproduce the analysis with
`python analyze_connections.py`; it reads saved data and does not use Bluetooth.
The [incremental/parallel validation](reports/2026-12-08-incremental-bluetooth/README.md)
records four successful six-sensor rounds, including a final 108-second round
with the current three-slot policy and no connection retries. All prior sensor
rows and timestamps were verified unchanged.

Bluetooth cancellation and disconnect cleanup can add time beyond the connection
limit. A session retains its slot through cleanup. If a connection remains
active after cleanup fails, the run stops and cleans up the other sessions.

## Smaller history downloads

The firmware accepts a record limit, so no device timestamp is needed to
request a smaller download. With existing database history, the first request
covers the age of its newest host-timed record, plus one hour and 64 extra
records for matching, using the configured per-sensor cadence. For a sensor
with no saved history, it starts with roughly two days (at least 64 records).
This time estimate chooses the record count only; alignment still compares
temperature, humidity and battery values and preserves existing timestamps.

The original synchronization checks are retained: a unique sequence ending at
the database's newest record, at least eight matching records, at least three
distinct value combinations, and agreement across every overlapping record.
The app normally requests enough for the stronger 64-record matching pattern.
If alignment fails, it doubles the request on the same connection and tries
again. Each request has its own raw-packet journal and database download row.
Expansion stops when alignment succeeds, the firmware returns its entire
available history, or the protocol's 65,535-record limit is reached. If even
full history cannot align, existing data stays intact and the terminal explicitly
shows `unmatched`; raw data and the reason remain available for review.
A complete contiguous response and its explicit end marker are required;
interrupted transfers are never merged as successful partial histories.

Only read-history requests `35 <limit uint16 little-endian> 00 00` are sent.
`35 ff ff 00 00` is the maximum-history fallback. The old optional `55`
configuration request is omitted: history reads do not need it. Device clock
and configuration settings are not changed. Protocol reference:
[pvvx firmware history transfer](https://github.com/pvvx/ATC_MiThermometer/blob/master/src/ble.c)
and [command parser](https://github.com/pvvx/ATC_MiThermometer/blob/master/src/cmd_parser.c).

Run the synchronization regression tests:

```bash
cd /home/rainfern/ALL_PROJECTS/thermos
python -m unittest discover -v
```

## Local database and plot preview

The running database `output/thermometers.sqlite3` is local data: it is ignored
by Git and is never shipped with source updates. Collection creates it as needed.
Existing local and VIM3 databases remain on disk when Git tracking is removed.
SQLite contains raw packets, history, live observations, and alignment provenance.
The repository retains `output/temperature.png` as a plot preview.
Runtime backups, SQL audit logs, lock files, and console logs stay local and are
excluded from Git.

On the initial run, T3 history was recovered from a previous raw capture plus
a partial current transfer, using host capture times and matching values. Its
newest five logged records were unavailable at that point; recovery provenance
is stored in the database. A later successful download can fill that gap.
