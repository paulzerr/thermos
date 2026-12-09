import hashlib
import http.client
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
import phone_server as server


class FileServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.database = Path(cls.directory.name) / 'temperatures.sqlite3'
        cls.original_database = server.DATABASE
        server.DATABASE = cls.database
        with sqlite3.connect(cls.database) as db:
            db.executescript('''
                CREATE TABLE history(sensor TEXT, seq INTEGER, recorded_at REAL, temperature INTEGER);
                CREATE TABLE live(id INTEGER, sensor TEXT, observed_at REAL, temperature INTEGER);
                CREATE TABLE outside_temperature_samples(recorded_at INTEGER PRIMARY KEY, temperature INTEGER NOT NULL);
            ''')
            db.executemany('INSERT INTO history VALUES(?,?,?,?)', [
                ('T1', 0, server.START - 60, 1900), ('T1', 1, server.START, 2010),
                ('T1', 2, server.START + 60, 2020), ('T1', 3, server.START + 60, 2030),
                ('T3', 0, server.START, 1800), ('T4', 0, server.START + 60, 800),
                ('T6', 0, server.START, 2200), ('T7', 0, server.START, 2100),
                ('T8', 0, server.START, 2300), ('T2', 0, server.START, 2400),
            ])
            db.executemany('INSERT INTO live VALUES(?,?,?,?)', [
                (1, 'T1', server.START + 60, 2040), (2, 'T1', server.START + 120, 2050),
            ])
        cls.http = ThreadingHTTPServer(('127.0.0.1', 0), server.Handler)
        cls.thread = threading.Thread(target=cls.http.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.http.shutdown()
        cls.http.server_close()
        cls.thread.join()
        server.DATABASE = cls.original_database
        cls.directory.cleanup()

    def request(self, method, path):
        connection = http.client.HTTPConnection(*self.http.server_address)
        connection.request(method, path)
        response = connection.getresponse()
        status, content, headers = response.status, response.read(), dict(response.getheaders())
        connection.close()
        return status, content, headers

    def test_real_readings_labels_cutoff_and_read_only(self):
        before = hashlib.sha256(self.database.read_bytes()).hexdigest()
        status, content, headers = self.request('GET', '/temperatures.json')
        self.assertEqual(status, 200)
        self.assertEqual(headers['Cache-Control'], 'no-store')
        data = json.loads(content)
        self.assertFalse(data['sample'])
        self.assertEqual(len(data['sensors']), 8)
        t2 = next(sensor for sensor in data['sensors'] if sensor['id'] == 'T2')
        self.assertEqual(t2['name'], 'floor')
        self.assertEqual(t2['points'], [[server.START, 24.0]])
        self.assertEqual(data['sensors'][0]['name'], 'couch')
        self.assertEqual(data['sensors'][-1]['name'], 'outside temperature')
        self.assertEqual(data['sensors'][-1]['points'], [])
        self.assertEqual(data['sensors'][0]['points'], [
            [server.START, 20.1], [server.START + 60, 20.3], [server.START + 120, 20.5],
        ])
        for sensor in data['sensors']:
            times = [point[0] for point in sensor['points']]
            self.assertTrue(all(b > a for a, b in zip(times, times[1:])))
            if times: self.assertGreaterEqual(times[0], server.START)
        self.assertEqual(hashlib.sha256(self.database.read_bytes()).hexdigest(), before)

    def test_head(self):
        status, content, headers = self.request('HEAD', '/temperatures.json')
        self.assertEqual(status, 200)
        self.assertEqual(content, b'')
        self.assertEqual(int(headers['Content-Length']), len(server.readings()))

    def test_no_browsing_traversal_or_writes(self):
        for path in ['/', '/../server.py', '/server.py', '/%2e%2e/etc/passwd']:
            self.assertEqual(self.request('GET', path)[0], 404)
        self.assertEqual(self.request('POST', '/temperatures.json')[0], 501)

    def test_new_database_readings_are_visible_without_export(self):
        with sqlite3.connect(self.database) as db:
            db.execute('INSERT INTO live VALUES(?,?,?,?)', (3, 'T3', server.START + 3600, 1875))
        data = json.loads(self.request('GET', '/temperatures.json')[1])
        sensor = next(row for row in data['sensors'] if row['id'] == 'T3')
        self.assertEqual(sensor['points'][-1], [server.START + 3600, 18.75])

    def test_outside_temperature_uses_celsius_and_cutoff(self):
        with sqlite3.connect(self.database) as db:
            db.executemany('INSERT INTO outside_temperature_samples VALUES(?,?)', [(server.START - 60, 600), (server.START, 725), (server.START + 3600, 850)])
        try:
            sensor = json.loads(self.request('GET', '/temperatures.json')[1])['sensors'][-1]
            self.assertEqual(sensor['id'], 'outside_temperature')
            self.assertEqual(sensor['points'], [[server.START, 7.25], [server.START + 3600, 8.5]])
        finally:
            with sqlite3.connect(self.database) as db: db.execute('DELETE FROM outside_temperature_samples')


if __name__ == '__main__':
    unittest.main()
