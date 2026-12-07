#!/usr/bin/env python3
"""Download all selected sensors, synchronize SQLite, plot the last seven days."""
import fcntl
from pathlib import Path

from config import CONFIG
from downloader import THERMOS as Downloader
from plotter import THERMOS as Plotter


def main():
    # Prevent a second cron/manual run from downloading into the same DB.
    data_dir = Path(CONFIG['data_dir'])
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / 'grab_data.lock').open('w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('Another synchronized downloader is already running.')
        database = Downloader(CONFIG).download()
        print(f'Downloaded to: {database}')
        temperature, _, _ = Plotter(CONFIG).plot()
        print(f'Saved seven-day plot: {temperature}')


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('\nStopped; received packets and synchronized history remain in SQLite.')
