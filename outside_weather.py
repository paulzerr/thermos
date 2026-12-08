"""Ten-minute Maastricht observations, repeated on the fastest sensor's grid."""
import json
import logging
import math
import time
from datetime import datetime
from pathlib import Path
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from sync import Store


def repeat_outside_samples(store: Store, interval: float, until: float) -> None:
    """Keep raw observations intact; repeats explicitly reference their source."""
    reports: list = store.db.execute('SELECT * FROM outside_temperature ORDER BY observed_at, source').fetchall()
    rows: list = []
    for i, report in enumerate(reports):
        # Do not extend an old reading across missing reporting intervals.
        validity: int = 600 if report['source'] == 'Buienradar/KNMI' else 1800
        end: float = min(until, report['observed_at'] + validity)
        if i + 1 < len(reports):
            end = min(end, reports[i + 1]['observed_at'])
        tick: int = math.ceil(report['observed_at'] / interval)
        while tick * interval < end:
            rows.append((round(tick * interval), report['temperature'], report['source'],
                         report['station'], report['observed_at']))
            tick += 1
    store.db.executemany('''
        INSERT INTO outside_temperature_samples VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(recorded_at) DO UPDATE SET temperature=excluded.temperature,
            source=excluded.source, station=excluded.station, observed_at=excluded.observed_at
    ''', rows)


def collect_outside_temperature(config: dict) -> bool:
    settings: dict = config['outside_temperature']
    station: str = settings['station']
    url: str = 'https://data.buienradar.nl/2.0/feed/json'
    audit_dir: Path = Path(config['run_dir']) / 'outside_temperature'
    audit_dir.mkdir(parents=True, exist_ok=True)
    (audit_dir / 'request.json').write_text(json.dumps({'url': url, 'station': station}))
    try:
        request = Request(url, headers={'User-Agent': 'thermos/1.0 (Maastricht temperature logger)'})
        with urlopen(request, timeout=15) as response:
            payload: str = response.read().decode('utf-8')
        retrieved_at: float = time.time()
        (audit_dir / 'response.json').write_text(payload)
        reports: list = json.loads(payload)['actual']['stationmeasurements']
        report: dict = max((r for r in reports if str(r['stationid']) == station and r.get('temperature') is not None),
                           key=lambda r: r['timestamp'])
        measurement_time: datetime = datetime.fromisoformat(report['timestamp'])
        if measurement_time.tzinfo is None:
            measurement_time = measurement_time.replace(tzinfo=ZoneInfo('Europe/Amsterdam'))
        observed_at: float = measurement_time.timestamp()
        temperature: float = float(report['temperature'])
        if not math.isfinite(temperature) or not math.isfinite(observed_at):
            raise ValueError('Non-finite outside observation')
        if not -300 <= retrieved_at - observed_at <= 3 * 3600:
            raise ValueError('Outside observation is over three hours old or in the future')
    except Exception:
        logging.exception('outside_temperature unavailable; continuing sensor collection without a new outside value')
        return False

    database: Path = Path(config['data_dir']) / config['output_filename']
    # Store captures a full before snapshot and the exact executed SQL.
    store = Store(database, audit_dir=audit_dir)
    try:
        with store.db:
            inserted: int = store.db.execute('''
                INSERT INTO outside_temperature
                    (source, station, observed_at, retrieved_at, temperature, payload)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(source, station, observed_at) DO NOTHING
            ''', ('Buienradar/KNMI', station, observed_at, retrieved_at,
                  round(temperature * 100), json.dumps(report))).rowcount
            interval: float = min(config['sample_seconds'].values())
            repeat_outside_samples(store, interval, retrieved_at)
        logging.info('outside_temperature station=%s temperature_c=%s observed_at=%s retrieved_at=%s inserted=%s',
                     station, temperature, observed_at, retrieved_at, inserted)
        logging.info('outside_temperature repeated sample interval_seconds=%s', interval)
    finally:
        store.close()
    return True
