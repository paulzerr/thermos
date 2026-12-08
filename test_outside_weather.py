"""Outside measurements retain their source time and cannot become fake fresh data."""
import io
import json
import sqlite3
import tempfile
import time
from datetime import datetime
from zoneinfo import ZoneInfo
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt

from config import CONFIG
from backfill_outside import import_observations
from outside_weather import collect_outside_temperature, repeat_outside_samples
from plotter import THERMOS as Plotter
from sync import Sample, Store


class OutsideWeatherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root: Path = Path(self.tmp.name)
        self.now: float = time.time()
        self.config: dict = {**CONFIG, 'data_dir': str(self.root),
                             'run_dir': str(self.root / 'run1')}
        self.report: dict = {'stationid': 6380, 'timestamp': self.timestamp(self.now - 300),
                             'temperature': -1}

    def timestamp(self, epoch: float) -> str:
        return datetime.fromtimestamp(epoch, ZoneInfo('Europe/Amsterdam')).replace(tzinfo=None).isoformat()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def collect(self, reports: list) -> bool:
        with patch('outside_weather.urlopen', return_value=io.BytesIO(json.dumps({'actual': {'stationmeasurements': reports}}).encode())) as request:
            result: bool = collect_outside_temperature(self.config)
            self.assertEqual(request.call_args.kwargs['timeout'], 15)
            self.assertIn('User-agent', request.call_args.args[0].headers)
            return result

    def test_records_actual_measurement_once_and_audits_full_original(self) -> None:
        database: Path = self.root / self.config['output_filename']
        store = Store(database)
        store.live('T1', self.now, Sample(2100, 5000, 3000), b'original')
        store.close()
        self.assertTrue(self.collect([self.report, {**self.report, 'timestamp': self.timestamp(self.now - 1200), 'temperature': 5},
                                      {**self.report, 'stationid': 6240, 'temperature': 10}]))
        audit: Path = self.root / 'run1/outside_temperature'
        with closing(sqlite3.connect(audit / 'before.sqlite3')) as before:
            self.assertEqual(before.execute('SELECT COUNT(*) FROM outside_temperature').fetchone()[0], 0)
            self.assertEqual(before.execute('SELECT payload FROM live').fetchone()[0], b'original')
        self.assertIn('INSERT INTO outside_temperature', (audit / 'updates.sql').read_text())
        self.assertEqual(json.loads((audit / 'response.json').read_text())['actual']['stationmeasurements'][0], self.report)
        self.config['run_dir'] = str(self.root / 'run2')
        self.assertTrue(self.collect([self.report]))
        with closing(sqlite3.connect(database)) as db:
            row: tuple = db.execute('SELECT station,observed_at,retrieved_at,temperature,payload FROM outside_temperature').fetchone()
            self.assertEqual(row[:2], ('6380', datetime.fromisoformat(self.report['timestamp']).replace(tzinfo=ZoneInfo('Europe/Amsterdam')).timestamp()))
            self.assertGreaterEqual(row[2], self.now)
            self.assertEqual(row[3], -100)
            self.assertEqual(json.loads(row[4]), self.report)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outside_temperature').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT payload FROM live').fetchone()[0], b'original')

    def test_unavailable_stale_future_or_invalid_reports_are_logged_and_not_inserted(self) -> None:
        for reports in ([], [{**self.report, 'temperature': None}], [{**self.report, 'stationid': 6240}],
                        [{**self.report, 'timestamp': self.timestamp(self.now - 4 * 3600)}],
                        [{**self.report, 'timestamp': self.timestamp(self.now + 3600)}],
                        [{**self.report, 'temperature': float('nan')}], [{**self.report, 'timestamp': None}]):
            with self.subTest(reports=reports), self.assertLogs(level='ERROR'):
                self.assertFalse(self.collect(reports))
        with patch('outside_weather.urlopen', side_effect=TimeoutError('network')), self.assertLogs(level='ERROR'):
            self.assertFalse(collect_outside_temperature(self.config))
        self.assertFalse((self.root / self.config['output_filename']).exists())

    def test_repeats_follow_48_second_grid_change_at_observation_and_leave_missing_gaps(self) -> None:
        store = Store(self.root / 'grid.sqlite3')
        try:
            for observed, temperature in ((960, 100), (1560, 200), (3000, 300)):
                store.db.execute('INSERT INTO outside_temperature VALUES (?,?,?,?,?,?)',
                                 ('Buienradar/KNMI', '6380', observed, 3500, temperature, '{}'))
            repeat_outside_samples(store, 48, 3500)
            rows = store.db.execute('SELECT * FROM outside_temperature_samples ORDER BY recorded_at').fetchall()
            self.assertTrue(all(row['recorded_at'] % 48 == 0 for row in rows))
            self.assertEqual(rows[0]['recorded_at'], 960)
            self.assertEqual(rows[0]['temperature'], 100)
            self.assertEqual(next(row['temperature'] for row in rows if row['recorded_at'] == 1584), 200)
            self.assertFalse(any(2160 <= row['recorded_at'] < 3000 for row in rows))
            self.assertTrue(all(row['observed_at'] <= row['recorded_at'] < row['observed_at'] + 600 for row in rows))
            self.assertLess(rows[-1]['recorded_at'], 3500)
            repeat_outside_samples(store, 48, 3500)
            self.assertEqual(store.db.execute('SELECT COUNT(*) FROM outside_temperature_samples').fetchone()[0], len(rows))
        finally:
            store.close()

    def test_plot_includes_one_outside_point_in_the_same_panel(self) -> None:
        self.assertTrue(self.collect([self.report]))
        store = Store(self.root / self.config['output_filename'])
        download: int = store.start_download('T1', 'test', 60, self.now)
        store.synchronize(download, [Sample(2100, 5000, 3000), Sample(2200, 5100, 3000)])
        store.close()
        self.config['plot'] = {**CONFIG['plot'], 'out_dir': str(self.root), 'save_only': False}
        with patch('matplotlib.pyplot.show'):
            path, _, _ = Plotter(self.config).plot()
        try:
            figure = plt.gcf()
            self.assertEqual(len(figure.axes), 1)
            axis = figure.axes[0]
            outside = next(line for line in axis.lines if line.get_label().startswith('outside_temperature'))
            self.assertEqual(set(outside.get_ydata()), {-1})
            self.assertGreater(len(outside.get_ydata()), 1)
            self.assertIn(outside.get_label(), [text.get_text() for text in axis.get_legend().get_texts()])
            self.assertTrue(Path(path).exists())
        finally:
            plt.close('all')

    def test_plot_cutoff_is_optional_and_database_connection_is_read_only(self) -> None:
        self.assertTrue(self.collect([self.report]))
        self.config['plot'] = {**CONFIG['plot'], 'start_date': '2026-12-05'}
        plotter = Plotter(self.config)
        self.assertGreaterEqual(plotter.window_start, datetime(2026, 12, 5, tzinfo=ZoneInfo('Europe/Amsterdam')).timestamp())
        self.assertLessEqual(plotter.window_end - plotter.window_start, 7 * 86400)
        missing = {**self.config, 'output_filename': 'missing.sqlite3'}
        with self.assertRaises(sqlite3.OperationalError):
            Plotter(missing).load()
        self.assertFalse((self.root / 'missing.sqlite3').exists())

    def test_historical_import_is_audited_idempotent_and_preserves_sensor_data(self) -> None:
        database: Path = self.root / self.config['output_filename']
        store = Store(database)
        store.live('T1', self.now, Sample(2100, 5000, 3000), b'original')
        store.close()
        archive: Path = self.root / 'observations.json'
        data: dict = {'source': 'KNMI Dataverkenner', 'station': '0-20000-0-06380',
                      'series': 'aws_tg_10min', 'retrieved_at': 3600,
                      'observations': [{'observed_at': '1970-01-01T00:16:00Z',
                                        'temperature_c': -1.2, 'quality_checked': False},
                                       {'observed_at': '1970-01-01T00:26:00Z',
                                        'temperature_c': None, 'quality_checked': False},
                                       {'observed_at': '1970-01-01T00:50:00Z',
                                        'temperature_c': 3.4, 'quality_checked': False}]}
        archive.write_text(json.dumps(data))
        result: dict = import_observations(self.config, archive, self.root / 'audit1')
        self.assertEqual(result['inserted'], 2)
        self.assertEqual(import_observations(self.config, archive, self.root / 'audit2')['inserted'], 0)
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute('SELECT payload FROM live').fetchone()[0], b'original')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM outside_temperature').fetchone()[0], 2)
            rows: list = db.execute('SELECT recorded_at,temperature,observed_at FROM outside_temperature_samples').fetchall()
            self.assertEqual({row[1] for row in rows}, {-120, 340})
            self.assertFalse(any(1560 <= row[0] < 3000 for row in rows))
            self.assertTrue(all(row[0] % 48 == 0 and row[2] <= row[0] < row[2] + 600 for row in rows))
            self.assertFalse(db.execute('PRAGMA foreign_key_check').fetchall())
        with closing(sqlite3.connect(self.root / 'audit1/before.sqlite3')) as before:
            self.assertEqual(before.execute('SELECT COUNT(*) FROM outside_temperature').fetchone()[0], 0)
        self.assertIn('INSERT INTO outside_temperature', (self.root / 'audit1/updates.sql').read_text())
        data['station'] = 'another station'
        archive.write_text(json.dumps(data))
        with self.assertRaises(ValueError):
            import_observations(self.config, archive, self.root / 'invalid')
        self.assertFalse((self.root / 'invalid').exists())


if __name__ == '__main__':
    unittest.main()
