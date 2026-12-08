"""Repeated connection-only trials, rotating limits fairly across all sensors."""
import asyncio
import fcntl
import json
import logging
import platform
import shutil
import statistics
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path

PROJECT = Path('/home/rainfern/ALL_PROJECTS/thermos')
sys.path.insert(0, str(PROJECT))
from config import CONFIG
from runtime import file_logging
from bleak import BleakClient, BleakScanner
from bleak.exc import BleakDeviceNotFoundError, BleakError
from bleak.backends.bluezdbus.manager import get_global_bluez_manager

LIMITS = (10.0, 20.0, 30.0)
ROUNDS = 3
RUN = PROJECT / 'output' / 'runs' / (datetime.now().strftime('%Y%m%d_%H%M%S_%f') + '_long_connection_test')
RESULTS = []
START = time.monotonic()
STREAM = sys.stdout
PREVIOUS = None
STATES = {d['id']: 'waiting' for d in CONFIG['devices']}


def event(event_type, **fields):
    row = {'at': datetime.now(timezone.utc).isoformat(), 'event': event_type, **fields}
    with (RUN / 'events.jsonl').open('a') as f:
        f.write(json.dumps(row, default=str) + '\n')
    logging.info('%s', json.dumps(row, default=str))


def display(final=False):
    global PREVIOUS
    if not STREAM.isatty() and not final:
        return
    widths = (3, 10, 10, 10, 24)
    def line(cells):
        return ' | '.join(str(v)[:w].ljust(w) for v, w in zip(cells, widths))
    rows = []
    for sensor in STATES:
        counts = []
        for limit in LIMITS:
            trials = [r for r in RESULTS if r['sensor'] == sensor and r['limit_seconds'] == limit]
            counts.append(f"{sum(r['outcome'] == 'ready' for r in trials)}/{len(trials)}")
        rows.append(line((sensor, *counts, STATES[sensor])))
    if PREVIOUS is None:
        header = line(('ID', '10s OK/TRY', '20s OK/TRY', '30s OK/TRY', 'STATE'))
        STREAM.write(('\x1b[?25l' if STREAM.isatty() else '') + header + '\n' + '-' * len(header) + '\n' + '\n'.join(rows) + '\n')
    elif STREAM.isatty():
        for i, row in enumerate(rows):
            if row != PREVIOUS[i]:
                n = len(rows) - i
                STREAM.write(f'\x1b[{n}F\x1b[2K{row}\x1b[{n}E')
    PREVIOUS = rows
    STREAM.flush()


def save_summary(aborted=None):
    groups = {}
    for limit in LIMITS:
        rows = [r for r in RESULTS if r['limit_seconds'] == limit]
        attempts = [a for r in rows for a in r['attempts']]
        real = [a for a in attempts if a['outcome'] in ('ready', 'connect_timeout', 'connect_error')]
        ready = [a for a in real if a['outcome'] == 'ready']
        def median(key, records):
            vals = [r[key] for r in records if r.get(key) is not None]
            return round(statistics.median(vals), 3) if vals else None
        groups[int(limit)] = {
            'trial_slots': len(rows), 'outcomes': dict(Counter(r['outcome'] for r in rows)),
            'connection_attempts': len(attempts), 'real_connection_attempts': len(real),
            'ready': len(ready), 'timeouts': sum(a['outcome'] == 'connect_timeout' for a in attempts),
            'forgotten_device_errors': sum(a['outcome'] == 'device_forgotten' for a in attempts),
            'median_ready_seconds': median('connect_seconds', ready),
            'median_physical_link_seconds': median('physical_link_seconds', ready),
            'median_service_setup_seconds': median('service_setup_seconds', ready),
            'max_ready_seconds': max((a['connect_seconds'] for a in ready), default=None),
            'total_trial_seconds': round(sum(r['elapsed_seconds'] for r in rows), 3),
            'total_connection_seconds': round(sum(a.get('connect_seconds', 0) for a in attempts), 3),
        }
    summary = {'planned_trials': ROUNDS * len(CONFIG['devices']) * len(LIMITS),
               'completed_trials': len(RESULTS), 'elapsed_seconds': round(time.monotonic() - START, 2),
               'aborted': aborted, 'by_limit': groups}
    (RUN / 'summary.json').write_text(json.dumps(summary, indent=2))
    return summary


async def trial(manager, target, limit, round_number, slot):
    sensor = target['id']
    record = {'slot': slot, 'round': round_number, 'sensor': sensor, 'limit_seconds': limit,
              'at': datetime.now(timezone.utc).isoformat(), 'adapter': CONFIG['adapter'], 'attempts': []}
    trial_start = time.monotonic()
    keep_scan = False
    try:
        for recovery in range(2):
            candidate, client, watcher = None, None, None
            scan_active = False
            link_at, connect_start = None, None
            found = asyncio.Event()
            def detect(device, advertisement):
                nonlocal candidate
                matches = (device.address.upper() == target['mac'].upper()
                           or device.name == target['bt_name'] or advertisement.local_name == target['bt_name'])
                event('advertisement', sensor=sensor, slot=slot, address=device.address,
                      name=advertisement.local_name or device.name, rssi_dbm=advertisement.rssi,
                      matched=matches,
                      service_data={k: bytes(v).hex() for k, v in advertisement.service_data.items()})
                if matches and not found.is_set():
                    candidate = device
                    record['rssi_dbm'] = advertisement.rssi
                    found.set()
            def connected_changed(connected):
                nonlocal link_at
                if connected and connect_start is not None and link_at is None:
                    link_at = time.monotonic()
                event('physical_connection_changed', sensor=sensor, slot=slot, connected=connected)
            scanner = BleakScanner(detection_callback=detect, adapter=CONFIG['adapter'])
            scan_start = time.monotonic()
            attempt = None
            STATES[sensor] = f'round {round_number}: find'
            display()
            try:
                event('scan_start', sensor=sensor, slot=slot, recovery=recovery)
                await scanner.start()
                scan_active = True
                await asyncio.wait_for(found.wait(), CONFIG['scan_timeout'])
                record.setdefault('scans', []).append(round(time.monotonic() - scan_start, 3))
                path = candidate.details['path']
                if manager.is_connected(path):
                    record['outcome'] = 'already_connected'
                    event('preexisting_connection_skipped', sensor=sensor, slot=slot)
                    break
                watcher = manager.add_device_watcher(path, connected_changed, lambda *_: None)
                if not keep_scan:
                    await scanner.stop()
                    scan_active = False
                attempt = {'keep_scan': keep_scan, 'outcome': 'connecting'}
                record['attempts'].append(attempt)
                STATES[sensor] = f'round {round_number}: {int(limit)}s'
                display()
                client = BleakClient(candidate, adapter=CONFIG['adapter'], timeout=limit)
                connect_start = time.monotonic()
                event('connect_start', sensor=sensor, slot=slot, limit_seconds=limit, keep_scan=keep_scan)
                await asyncio.wait_for(client.connect(), limit)
                if not client.is_connected:
                    raise ConnectionError('Connect returned without an active link')
                ready_at = time.monotonic()
                attempt['outcome'] = 'ready'
                attempt['connect_seconds'] = round(ready_at - connect_start, 3)
                attempt['physical_link_seconds'] = round(link_at - connect_start, 3) if link_at is not None else None
                attempt['service_setup_seconds'] = round(ready_at - link_at, 3) if link_at is not None else None
                record['outcome'] = 'ready'
                event('ready', sensor=sensor, slot=slot, **attempt)
            except Exception as exc:
                missing = (isinstance(exc, BleakDeviceNotFoundError) or
                           isinstance(exc, BleakError) and str(exc).startswith("device '") and str(exc).endswith("' not found"))
                if attempt is None:
                    record['outcome'] = 'discovery_failed'
                    record['error'] = repr(exc)
                    record.setdefault('scans', []).append(round(time.monotonic() - scan_start, 3))
                else:
                    attempt['outcome'] = ('device_forgotten' if missing else
                                          'connect_timeout' if isinstance(exc, TimeoutError) else 'connect_error')
                    attempt['error'] = repr(exc)
                    attempt['connect_seconds'] = round(time.monotonic() - connect_start, 3)
                    attempt['physical_link_seconds'] = round(link_at - connect_start, 3) if link_at is not None else None
                    record['outcome'] = attempt['outcome']
                event('trial_error', sensor=sensor, slot=slot, error=repr(exc), outcome=record['outcome'])
                logging.exception('Trial %s error', slot)
            finally:
                STATES[sensor] = 'closing connection'
                display()
                cleanup_start = time.monotonic()
                if scan_active:
                    try:
                        await asyncio.wait_for(scanner.stop(), 10)
                    except Exception as exc:
                        record['scan_stop_error'] = repr(exc)
                if client is not None:
                    try:
                        await asyncio.wait_for(client.disconnect(), 30)
                    except Exception as exc:
                        record.setdefault('cleanup_errors', []).append(repr(exc))
                        event('disconnect_error', sensor=sensor, slot=slot, error=repr(exc))
                    still_connected = client.is_connected or manager.is_connected(candidate.details['path'])
                    record['still_connected_after_cleanup'] = still_connected
                    if still_connected:
                        record['outcome'] = 'cleanup_failed'
                        raise RuntimeError(f'{sensor} still connected after cleanup; test stopped')
                if watcher is not None:
                    manager.remove_device_watcher(watcher)
                record['cleanup_seconds'] = round(time.monotonic() - cleanup_start, 3)
                event('cleanup_complete', sensor=sensor, slot=slot, seconds=record['cleanup_seconds'])
            if record['outcome'] == 'device_forgotten' and recovery == 0:
                keep_scan = True
                event('rediscover_for_retry', sensor=sensor, slot=slot)
                continue
            break
    finally:
        record['elapsed_seconds'] = round(time.monotonic() - trial_start, 3)
        record.setdefault('outcome', 'interrupted')
        RESULTS.append(record)
        with (RUN / 'trials.jsonl').open('a') as f:
            f.write(json.dumps(record) + '\n')
        event('trial_complete', **record)
        save_summary()
        STATES[sensor] = f"{record['outcome']} ({len(RESULTS)}/54)"
        display()


async def main():
    manager = await get_global_bluez_manager()
    (RUN / 'before_bluetooth.json').write_text(json.dumps(manager._properties, default=str, indent=2))
    event('benchmark_start', python=platform.python_version(), bleak=version('bleak'),
          adapter=CONFIG['adapter'], limits=LIMITS, rounds=ROUNDS, config=CONFIG)
    targets = CONFIG['devices']
    slot = 0
    for round_index in range(ROUNDS):
        order = targets[round_index:] + targets[:round_index]
        for target in order:
            sensor_index = targets.index(target)
            rotate = (sensor_index + round_index) % len(LIMITS)
            limits = LIMITS[rotate:] + LIMITS[:rotate]
            for limit in limits:
                slot += 1
                await trial(manager, target, limit, round_index + 1, slot)
                await asyncio.sleep(1)
    for sensor in STATES:
        STATES[sensor] = 'finished'
    event('benchmark_complete', summary=save_summary())


RUN.mkdir(parents=True)
shutil.copy2(__file__, RUN / 'benchmark.py')
(RUN / 'plan.json').write_text(json.dumps({'limits': LIMITS, 'rounds': ROUNDS, 'trials': 54,
    'adapter': CONFIG['adapter'], 'order': 'rotate sensor order and timeout order each round',
    'measures': ['discovery', 'physical link', 'ready after service enumeration', 'cleanup'],
    'scope': 'connection only; no history or sensor setting commands'}, indent=2))
with (PROJECT / 'output' / 'grab_data.lock').open('w') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    display()
    try:
        with file_logging(RUN):
            try:
                asyncio.run(main())
            except BaseException as exc:
                logging.exception('Benchmark interrupted')
                save_summary(aborted=repr(exc))
                raise SystemExit(1)
    finally:
        display(final=True)
        if STREAM.isatty():
            STREAM.write('\x1b[?25h')
            STREAM.flush()
