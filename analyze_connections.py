"""Reproduce the timeout assessment without touching Bluetooth or the database."""
import csv
import hashlib
import json
import math
import random
import shutil
import statistics
import zipfile
from collections import Counter
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

ROOT: Path = Path(__file__).resolve().parent
SOURCE: Path = ROOT / 'output/runs/20261208_130326_075735_long_connection_test'
DEST: Path = ROOT / 'reports/2026-12-08-bluetooth'
SENSORS: tuple = ('T1', 'T3', 'T4', 'T6', 'T7', 'T8')
LIMITS: tuple = (10, 20, 30)


def wilson(successes: int, total: int) -> list:
    z: float = 1.959963984540054
    p: float = successes / total
    center: float = (p + z * z / (2 * total)) / (1 + z * z / total)
    half: float = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / (1 + z * z / total)
    return [max(0, center - half), min(1, center + half)]


def readiness_cost(rows: list) -> float:
    # Successful disconnect is after readiness, so exclude it from this metric.
    # Failed cancellation/disconnect, discovery misses and the 2s retry pause count.
    cost: float = sum(r['elapsed_seconds'] - (r['cleanup_seconds'] if r['outcome'] == 'ready' else 0)
                      + (2 if r['outcome'] != 'ready' else 0) for r in rows)
    successes: int = sum(r['outcome'] == 'ready' for r in rows)
    return cost / successes if successes else math.inf


def survival_curve(rows: list) -> list:
    # Timeout observations are right-censored at the configured deadline, NOT
    # at connect_seconds, which can include cancellation after the deadline.
    data: list = [(r['attempts'][0]['connect_seconds'] if r['outcome'] == 'ready' else r['limit_seconds'],
                   r['outcome'] == 'ready') for r in rows if r['attempts']]
    survival: float = 1.0
    curve: list = [(0.0, survival)]
    for t in sorted({v for v, _ in data}):
        at_risk: int = sum(v >= t for v, _ in data)
        completed: int = sum(v == t and done for v, done in data)
        if completed:
            survival *= 1 - completed / at_risk
            curve.append((t, survival))
    return curve


def model_cost(curve: list, deadline: float, per_attempt: float, per_failure: float = 0) -> float:
    last: float = 0
    survival: float = 1
    area: float = 0
    for t, remaining in curve[1:]:
        if t > deadline:
            break
        area += (t - last) * survival
        last, survival = t, remaining
    area += (deadline - last) * survival
    return (area + per_attempt + survival * per_failure) / (1 - survival)


def main() -> None:
    DEST.mkdir(parents=True, exist_ok=True)
    # Once copied, the report is reproducible even if output/runs is cleaned.
    if SOURCE.exists():
        for name in ('trials.jsonl', 'summary.json', 'plan.json', 'benchmark.py'):
            shutil.copyfile(SOURCE / name, DEST / name)
        with zipfile.ZipFile(DEST / 'original_logs.zip', 'w', zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(SOURCE.iterdir()):
                if path.is_file():
                    archive.write(path, path.name)
    rows: list = [json.loads(line) for line in (DEST / 'trials.jsonl').read_text().splitlines()]
    assert len(rows) == 54 and Counter((r['sensor'], r['limit_seconds']) for r in rows) == Counter(
        {(s, t): 3 for s in SENSORS for t in LIMITS})
    with zipfile.ZipFile(DEST / 'original_logs.zip') as archive:
        events: list = [json.loads(line) for line in archive.read('events.jsonl').splitlines()]
    by_limit: dict = {}
    for limit in LIMITS:
        group: list = [r for r in rows if r['limit_seconds'] == limit]
        attempts: int = sum(bool(r['attempts']) for r in group)
        ready: int = sum(r['outcome'] == 'ready' for r in group)
        by_limit[limit] = {
            'ready': ready, 'connection_attempts': attempts, 'discovery_misses': len(group) - attempts,
            'success_95pct_wilson': wilson(ready, attempts),
            'seconds_per_ready_with_retries': readiness_cost(group),
            'seconds_per_full_trial_success': (sum(r['elapsed_seconds'] for r in group)
                                              + 2 * (len(group) - ready)) / ready,
            'extra_attempts_per_success': (attempts - ready) / ready,
        }
    by_sensor: dict = {}
    for sensor in SENSORS:
        group: list = [r for r in rows if r['sensor'] == sensor]
        connected: list = [r for r in group if r['attempts']]
        times: list = [r['attempts'][0]['connect_seconds'] for r in connected if r['outcome'] == 'ready']
        by_sensor[sensor] = {
            'searches': len(group), 'discovery_misses': sum(r['outcome'] == 'discovery_failed' for r in group),
            'ready': len(times), 'connection_attempts': len(connected),
            'median_success_seconds': statistics.median(times), 'max_success_seconds': max(times),
            'median_rssi_dbm': statistics.median(r['rssi_dbm'] for r in connected),
            'ready_per_actual_attempt_by_limit': {
                t: [sum(r['outcome'] == 'ready' for r in connected if r['limit_seconds'] == t),
                    sum(r['limit_seconds'] == t for r in connected)] for t in LIMITS},
        }
    missed: list = []
    for row in rows:
        if row['outcome'] == 'discovery_failed':
            adverts: list = [e for e in events if e['event'] == 'advertisement' and e['slot'] == row['slot']]
            missed.append({'slot': row['slot'], 'sensor': row['sensor'], 'callbacks': len(adverts),
                           'unique_devices': len({e['address'] for e in adverts}),
                           'target_callbacks': sum(e['matched'] for e in adverts)})
    curve: list = survival_curve(rows)
    modeled: list = [{'timeout_seconds': t, 'seconds_per_ready_at_5s_attempt_overhead': model_cost(curve, t, 5)}
                    for t in range(5, 31)]
    sensitivity: list = []
    for overhead in (0, 2, 5, 10, 20):
        for failed_cost in (0, 2, 5):
            costs: dict = {t: model_cost(curve, t, overhead, failed_cost) for t in range(5, 31)}
            best: float = min(costs.values())
            sensitivity.append({'per_attempt_seconds': overhead, 'per_failure_seconds': failed_cost,
                                'optimal_integer_timeouts': [t for t, cost in costs.items() if abs(cost - best) < 1e-9]})
    # Descriptive uncertainty only: preserve the balanced sensor/limit design.
    # This cannot account for shared radio conditions or changes over time.
    rng = random.Random(20261208)
    bootstrap: dict = {t: [] for t in LIMITS}
    for _ in range(5000):
        for limit in LIMITS:
            draw: list = []
            for sensor in SENSORS:
                group = [r for r in rows if r['sensor'] == sensor and r['limit_seconds'] == limit]
                draw.extend(rng.choices(group, k=3))
            bootstrap[limit].append(readiness_cost(draw))
    for t in LIMITS:
        vals: list = sorted(bootstrap[t])
        by_limit[t]['descriptive_bootstrap_95pct_cost'] = [vals[125], vals[4874]]
    assessment: dict = {'source': SOURCE.name, 'by_limit': by_limit, 'by_sensor': by_sensor,
                        'discovery_misses': missed, 'kaplan_meier_curve': curve, 'model_grid': modeled,
                        'overhead_sensitivity': sensitivity,
                        'assumptions': ['Repeated attempts have the same readiness distribution.',
                            'Timeout censoring is independent of underlying readiness time.',
                            'Sensor mix and radio conditions remain comparable.',
                            'Pooled throughput does not predict the completion time of a six-sensor batch.',
                            'The zero estimated tail after 23.86s reflects the small sample, not certainty.']}
    (DEST / 'assessment.json').write_text(json.dumps(assessment, indent=2))
    with (DEST / 'trials.csv').open('w', newline='') as stream:
        fields: list = ['slot', 'round', 'sensor', 'limit_seconds', 'outcome', 'scan_seconds',
                        'connect_seconds', 'cleanup_seconds', 'elapsed_seconds', 'rssi_dbm']
        writer = csv.DictWriter(stream, fieldnames=fields, lineterminator='\n')
        writer.writeheader()
        for row in rows:
            flat: dict = {k: row.get(k, '') for k in fields}
            flat['scan_seconds'] = sum(row['scans'])
            flat['connect_seconds'] = row['attempts'][0]['connect_seconds'] if row['attempts'] else ''
            writer.writerow(flat)
    fig, axes = plt.subplots(1, 2, figsize=(12, 4), layout='constrained')
    axes[0].bar([str(t) for t in LIMITS], [by_limit[t]['seconds_per_ready_with_retries'] for t in LIMITS], color='#4278a8')
    axes[0].set(xlabel='Tested timeout (seconds)', ylabel='Seconds per successful readiness',
                title='Measured cost including failed searches and retries')
    for i, t in enumerate(LIMITS):
        axes[0].text(i, by_limit[t]['seconds_per_ready_with_retries'] + .4,
                     f"{by_limit[t]['ready']}/{by_limit[t]['connection_attempts']} connected", ha='center')
    for overhead in (0, 5, 10):
        axes[1].plot(range(5, 31), [model_cost(curve, t, overhead) for t in range(5, 31)],
                     label=f'{overhead}s overhead per attempt')
    axes[1].set(xlabel='Hypothetical timeout (seconds)', ylabel='Modeled seconds per readiness',
                title='Illustration using censored data; 25s was not tested')
    axes[1].axvline(25, color='gray', linestyle='--')
    axes[1].legend()
    for ax in axes:
        ax.grid(axis='y', alpha=.2)
    fig.savefig(DEST / 'timeout_tradeoff.png', dpi=150)
    plt.close(fig)
    manifest: dict = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                      for p in DEST.iterdir() if p.name in ('trials.jsonl', 'original_logs.zip', 'benchmark.py', 'plan.json', 'summary.json')}
    (DEST / 'sha256.json').write_text(json.dumps(manifest, indent=2))
    print(json.dumps(by_limit, indent=2))


if __name__ == '__main__':
    main()
