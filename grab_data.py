#!/usr/bin/env python3
"""Download all selected sensors, synchronize SQLite, plot the last seven days."""
import fcntl
import logging
import sys
from datetime import datetime
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent


def main():
    # Deployment holds this same lock. Import application code only after it.
    lock_dir = APP_ROOT / 'output'
    lock_dir.mkdir(parents=True, exist_ok=True)
    with (lock_dir / 'grab_data.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('A collection or deployment is already running')
        run_locked()


def run_locked():
    from config import CONFIG
    from downloader import THERMOS as Downloader
    from plotter import THERMOS as Plotter
    from runtime import TerminalTable, file_logging
    from outside_weather import collect_outside_temperature

    data_dir = Path(CONFIG['data_dir'])
    data_dir.mkdir(parents=True, exist_ok=True)
    run_dir = data_dir / 'runs' / datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    table = TerminalTable(sys.stdout)
    config = {**CONFIG, 'run_dir': str(run_dir), 'terminal_table': table}
    try:
        with file_logging(run_dir):
            try:
                collect_outside_temperature(config)
                database = Downloader(config).download()
                logging.info('Downloaded to %s', database)
                temperature, _, _ = Plotter(CONFIG).plot()
                logging.info('Saved seven-day plot: %s', temperature)
            except KeyboardInterrupt:
                logging.info('Stopped; committed data preserved')
            except BaseException:
                logging.exception('Run failed')
                raise SystemExit(1)
    finally:
        table.close()


if __name__ == '__main__':
    main()
