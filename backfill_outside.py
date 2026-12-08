#!/usr/bin/env python3
"""Import the archived Maastricht ten-minute measurements without Bluetooth."""
import fcntl
import json
import math
from datetime import datetime
from pathlib import Path

from config import CONFIG, ROOT
from outside_weather import repeat_outside_samples
from plotter import THERMOS
from sync import Store

ARCHIVE = ROOT / 'reports/2026-12-08-outside-temperature/observations.json'


def import_observations(config: dict, archive: Path, audit_dir: Path) -> dict:
    data: dict = json.loads(archive.read_text())
    if (data['source'], data['station'], data['series']) != (
            'KNMI Dataverkenner', '0-20000-0-06380', 'aws_tg_10min'):
        raise ValueError('Expected Maastricht ten-minute temperature observations')
    retrieved: float = float(data['retrieved_at'])
    rows: list = []
    for report in data['observations']:
        if report['temperature_c'] is None:
            continue
        observed: datetime = datetime.fromisoformat(report['observed_at'])
        temperature: float = float(report['temperature_c'])
        if (observed.tzinfo is None or not math.isfinite(temperature)
                or not math.isfinite(retrieved) or observed.timestamp() > retrieved):
            raise ValueError('Invalid historical weather observation')
        rows.append((data['source'], data['station'], observed.timestamp(), retrieved,
                     round(temperature * 100), json.dumps(report)))
    if not rows:
        raise ValueError('Archive contains no temperature observations')
    store = Store(Path(config['data_dir']) / config['output_filename'], audit_dir=audit_dir)
    try:
        before: int = store.db.total_changes
        with store.db:
            store.db.executemany('''
                INSERT INTO outside_temperature VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(source, station, observed_at) DO NOTHING
            ''', rows)
            inserted: int = store.db.total_changes - before
            repeat_outside_samples(store, min(config['sample_seconds'].values()), retrieved)
        result: dict = {'archive': str(archive), 'observations': len(rows), 'inserted': inserted,
                        'first_observed_at': min(row[2] for row in rows),
                        'last_observed_at': max(row[2] for row in rows),
                        'sample_interval_seconds': min(config['sample_seconds'].values())}
        (audit_dir / 'summary.json').write_text(json.dumps(result, indent=2) + '\n')
        return result
    finally:
        store.close()


if __name__ == '__main__':
    output: Path = Path(CONFIG['data_dir'])
    with (output / 'grab_data.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        audit: Path = output / 'runs' / (datetime.now().strftime('%Y%m%d_%H%M%S') + '_outside_backfill')
        print(json.dumps(import_observations(CONFIG, ARCHIVE, audit), indent=2))
        print(THERMOS(CONFIG).plot()[0])
