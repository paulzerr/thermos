# Incremental history and parallel Bluetooth validation

The final six-sensor round completed in **108.162 seconds**, on **hci1 only**,
with one actual connection attempt per sensor and no history expansions or
alignment failures. Each transfer took **0.121–0.243 seconds**. Received counts
were T1 142, T3 67, T4 96, T6 67, T7 67 and T8 67. Every accepted response
matched at least 64 existing temperature/humidity/battery records. Device
timestamps were ignored.

The application permits three simultaneous sensor sessions. Connection setup
takes turns while existing sessions can download, save and disconnect. One
shared scanner refreshes all six known devices. Cached BlueZ objects can be
used immediately without waiting for another sighting. On this machine BlueZ
can discard waiting unpaired objects after roughly 30 seconds without hearing
them again, even while scanning; a Python cache cannot prevent this. Forgotten
objects are invalidated individually and recovered by the shared scanner.
Scanning ends once every sensor is connected or finished.

## Live checks

| Slots | Seconds | Scan policy | Actual connection attempts | Result |
|---|---:|---|---:|---|
| 3 | 109.266 | Scan through end | 6 | All six aligned |
| 6 | 90.474 | Stop when all cached | 8 | All six aligned; two waiting entries expired |
| 3 | 129.049 | Keep scan until connected or finished | 8 | All six aligned; two waiting entries expired |
| 3 | 108.162 | Same, with shared refresh for warm caches too | 6 | All six aligned |

These are functional checks, not a controlled statistical comparison: scanning
policy, discovery order, signal conditions, and requested record counts varied.
The six-slot run had two physically connected sensors at once. Three slots
remain the conservative default; these runs do not establish an optimal slot
count. Small transfers often finish before the next connection is ready, so
the observed benefit is overlapping transfers/cleanup with connection setup.
Deterministic tests separately verify overlapping downloads, serialized setup,
the three-session cap, retry fairness and cleanup after a failed connection.

Timings include discovery, connection, transfer, synchronization and disconnect
cleanup; the timer starts before downloader initialization. The outside-weather
fetch and plot rendering are outside this timing. Every run had a temporary
five-minute test deadline; the production downloader still retries indefinitely.
No live check reached its deadline. Full run logs, Bluetooth before states,
database before snapshots and exact SQL remain in the local `output/runs/`
directories named in `validation.json`.

## Bounded requests and synchronization

The firmware's existing `0x35` history command accepts a maximum record index:
`35 <uint16 limit, little-endian> 00 00`. Starting at offset zero returns the
newest records and a zero-index end marker. This was checked against the
[firmware command parser](https://github.com/pvvx/ATC_MiThermometer/blob/master/src/cmd_parser.c)
and [notification loop](https://github.com/pvvx/ATC_MiThermometer/blob/master/src/ble.c),
then confirmed by the actual devices returning the requested bounded histories.

The first request estimates the number of records since the database's newest
host-timed record, adds one hour and 64 overlap records, and caps the result at
65,535. Without existing history it starts with two days, at least 64 records.
No device clock is queried or used. The existing strict value alignment checks
are retained. If matching fails, the request doubles on the same connection,
up to full available history. This expansion path is verified with deterministic
tests; it was not needed in these live rounds. A complete contiguous response
with an end marker is required before merging. Interrupted expansions mark
their own download as partial, retaining each earlier attempt independently.
If full available history still cannot align, the terminal shows `unmatched`
and `not merged`, with the original history preserved.

`database_verification.json` confirms that all 129,597 original history rows,
727,430 raw packets, 35 live observations and 38 download records remain exactly
unchanged. The final database contains 129,989 history rows. SQLite integrity
and foreign-key checks pass. The output plot was refreshed after each round.

`validation.json` contains the per-run/per-sensor results and timings.
