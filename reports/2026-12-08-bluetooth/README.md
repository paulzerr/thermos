# Bluetooth timeout assessment — 8 December 2026

**30 seconds is the best tested limit. About 25 seconds is a reasonable next
candidate, but these data cannot prove an exact optimum.** A longer allowance
does not slow a fast connection: it ends immediately when ready. Shorter limits
save time only when abandoning an attempt is better than letting it finish.

The current configuration stays at 30 seconds. No further Bluetooth changes
were made for this assessment.

## What we measured

54 connection-only slots over 17 minutes, using one adapter (`hci1`). Each sensor
received three slots at each limit, with rotating sensor and timeout order.
Each slot started a fresh search of up to 12 seconds. Fifteen searches missed;
39 slots reached an actual connection attempt. No histories were downloaded.
An earlier invalid run with a logging bug is excluded entirely.

| Limit | Connected / actual attempts | Search misses / slots | Extra connection attempts per success | Estimated seconds per readiness, including retries |
|---|---:|---:|---:|---:|
| 10 s | 7/12 | 6/18 | 0.71 | 36.7 s |
| 20 s | 10/13 | 5/18 | 0.30 | 29.0 s |
| 30 s | 14/14 | 4/18 | 0 | 20.9 s |

The cost calculation is:

`[sum(trial elapsed − successful disconnect time) + 2 s × unsuccessful slots] / successes`

This includes actual discovery time, missed searches, failed connections,
cancellation and failed cleanup, plus the application's two-second retry pause.
Successful disconnect happens after readiness, so it is excluded from that
metric. Including successful disconnect gives 44.4, 36.2 and 25.6 seconds per
success respectively. History transfer time is not measured. These are pooled
throughput estimates, not predictions of when a complete six-sensor run ends;
the actual queue gives other sensors a turn between retries.

Compared with 20 seconds, the 30-second arm had about 28% lower time per
readiness in this sample. Some of that difference is chance variation in
discovery and cleanup, not necessarily the timeout itself.

## Calculating the tradeoff and its risks

We must not treat a 10-second timeout as evidence that the connection could
never succeed. The readiness time is unknown beyond its deadline. Cancellation
can also extend the recorded call duration beyond that deadline.

`analyze_connections.py` therefore uses a Kaplan–Meier readiness curve: successes
are events; timeouts are censored at their configured deadline. For a hypothetical
limit `t`, it calculates:

`expected time per readiness = [integral(remaining probability, 0..t) + H + remaining_probability(t) × C] / success_probability(t)`

`H` is discovery/other overhead paid per attempt; `C` is extra failed-attempt
cleanup/retry cost. The model assumes comparable radio conditions, independent
censoring and repeatable attempts. Those are approximations for this small,
mixed-sensor experiment, not established properties of the system.

Across integer limits from 5 to 30 seconds, the model's lowest cost starts at
24 seconds and is flat through 30. The slowest observed success was 23.86 s.
This remains true with `H` from 0 to 20 seconds and `C` from 0 to 5 seconds.
**The flat tail is a consequence of having no measured success beyond 23.86 s
and no failure at 30 s; it does not prove that future connections cannot take
longer.** It also means the model predicts no observed speed benefit from
reducing 30 to 25 in the current sample.

At an illustrative five-second overhead per attempt, the modeled costs are
28.9 s at a 10-second limit, 19.8 s at 20, and 17.0 s at either 25 or 30.
These hypothetical values use common overhead to isolate the timeout tradeoff;
they are separate from the measured costs in the table above.

If 10% of future attempts were completely stuck and the rest followed the
observed readiness distribution, cutting 30 to 25 would save roughly
`5 × 0.10 / 0.90 = 0.56 s` per eventual success. Conversely, an attempt that
would finish between 25 and 30 would be discarded and incur another retry.
The experiment cannot estimate either kind of unobserved tail reliably.

Even 14/14 at 30 seconds has a wide 95% Wilson success interval: **78.5–100%**.
The corresponding intervals at 10 and 20 are 32.0–80.7% and 49.7–91.8%.
These intervals assume independent trials; shared radio conditions can make
uncertainty larger. A descriptive sensor-stratified bootstrap gives readiness
cost ranges of 23.1–70.1 s, 19.5–46.4 s and 17.7–25.2 s, respectively.
The intervals overlap; this is evidence favoring a longer limit, not a precise
guarantee about the best setting.

**Recommendation:** retain 30 as the supported default. If reducing the maximum
wait matters, compare 25 against 30 in another balanced experiment. Avoid a
universal 10-second limit. Per-sensor limits are plausible, but three slots per
sensor/limit are too few to tune them confidently.

![Timeout cost comparison](timeout_tradeoff.png)

## The sensors are not equal in this run

Each sensor had nine searches. Connection successes below exclude searches
that did not find the sensor. All limits are pooled in the success-time columns;
those columns omit timed-out attempts and therefore are biased toward faster
successes. They are descriptive, not a fair estimate of each sensor's full
readiness distribution.

| Sensor | Search misses / 9 | Connected / attempts | Median successful time | Slowest success | Median signal |
|---|---:|---:|---:|---:|---:|
| T1 | 1 | 8/8 | 4.3 s | 8.8 s | −68 dBm |
| T3 | 3 | 5/6 | 10.8 s | 15.7 s | −77 dBm |
| T4 | 2 | 6/7 | 11.7 s | 23.9 s | −78 dBm |
| T6 | 2 | 4/7 | 11.5 s | 13.5 s | −76 dBm |
| T7 | 3 | 3/6 | 8.8 s | 22.6 s | −72 dBm |
| T8 | 4 | 5/5 | 11.7 s | 17.4 s | −82 dBm |

Less-negative signal numbers are stronger. T1 was the easiest; T6 and T7 had
the most connection timeouts. T8 had the most search misses and weakest median
signal, but connected every time it was found. Signal alone does not explain
everything: T7 had a stronger signal than several better-performing sensors.
This does not establish defective sensors; placement, interference, firmware
and shared adapter behavior could contribute.

Per-limit successes / actual attempts:

| Sensor | 10 s | 20 s | 30 s |
|---|---:|---:|---:|
| T1 | 3/3 | 2/2 | 3/3 |
| T3 | 1/2 | 2/2 | 2/2 |
| T4 | 0/1 | 3/3 | 3/3 |
| T6 | 1/2 | 1/3 | 2/2 |
| T7 | 1/3 | 1/2 | 1/1 |
| T8 | 1/1 | 1/1 | 3/3 |

## Why 15 searches missed

The miss rate was **15/54 = 27.8%** for a fresh, bounded 12-second search.
In every missed slot the scanner received advertisements from other devices
(3–22 callbacks, 2–10 distinct devices), but zero from the requested sensor.
No target advertisement was rejected for missing temperature data. Matching
uses the same MAC/name rules as the application and never requires a decoded
temperature. Thus these trials do not implicate the old decoding filter.

Repeatedly starting/stopping scans and rapidly reconnecting is different from
a normal history-download run. The production downloader also reuses its
discovered device on connection retries; the benchmark deliberately searched
afresh each slot. This means 28% is not the percentage of complete application
runs that will fail. It is still real lost time, and discovery is not solved.

Misses happened both after a trial of the same sensor (9/36 such slots) and
after a different sensor (6/17, excluding the first slot). Immediate repeated
connection to the same sensor is therefore not a sufficient explanation.
No scanner exception other than the search deadline and no Bluetooth service
crash/restart were identified in this run. Actual advertisement losses,
receiver/BlueZ delivery behavior and scan-cycle effects cannot be separated by
these callback logs. Packet-level evidence or a controlled longer-scan versus
repeated-short-scan comparison would be needed to pinpoint that cause.

The earlier small live checks already had occasional misses. They do not form
a controlled before/after comparison. **There is no demonstrated matching-rule
regression, but these data cannot rule out a scan-lifecycle regression.**

## Saved evidence and reproduction

- `trials.csv`: all 54 slots in a spreadsheet-friendly format.
- `trials.jsonl`: complete original trial records and timings.
- `summary.json`, `plan.json`, `benchmark.py`: original summary, plan and experiment.
- `original_logs.zip`: full original logs, events, Bluetooth before-state and
  configuration-change records; the original folder is also retained in `output/runs/`.
- `assessment.json`: derived costs, uncertainty, per-sensor results and each
  missed search's advertisement counts.
- `sha256.json`: checksums of the saved source artifacts.

Reproduce the derived JSON/CSV/plot with `python analyze_connections.py` from
the project folder. This reads saved files only; it does not use Bluetooth or
change the database. The source archive is compressed but retains every file
from the valid original experiment.
