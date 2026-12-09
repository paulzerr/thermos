"""Read the logger database for the phone; serve the installable APK."""
import json
import sqlite3
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
DATABASE = Path('/home/khadas/thermos/output/thermometers.sqlite3')
START = datetime(2026, 12, 8, tzinfo=ZoneInfo('Europe/Amsterdam')).timestamp()
SENSORS = {
    'T1': 'couch', 'T2': 'floor', 'T3': 'windowsill', 'T4': 'outside',
    'T6': 'e-heater', 'T7': 'bed', 'T8': 'bedroom ceiling',
    'outside_temperature': 'outside temperature',
}


def readings():
    points = {sensor: {} for sensor in SENSORS}
    with closing(sqlite3.connect(DATABASE.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('BEGIN')
        window = (START, time.time())
        history = db.execute('''
            SELECT sensor, recorded_at, temperature / 100.0 FROM history
            WHERE recorded_at >= ? AND recorded_at <= ? ORDER BY recorded_at, seq
        ''', window).fetchall()
        latest = db.execute('''
            SELECT sensor, observed_at, temperature / 100.0 FROM live l
            WHERE observed_at = (SELECT MAX(observed_at) FROM live WHERE sensor=l.sensor)
            AND observed_at >= ? AND observed_at <= ? ORDER BY id
        ''', window).fetchall()
        outside = db.execute('''
            SELECT recorded_at, temperature / 100.0 FROM outside_temperature_samples
            WHERE recorded_at >= ? AND recorded_at <= ? ORDER BY recorded_at
        ''', window).fetchall()
    for sensor, timestamp, temperature in history + latest:
        if sensor in points:
            points[sensor][timestamp] = temperature
    points['outside_temperature'] = dict(outside)
    return json.dumps({
        'schema': 1, 'timezone': 'Europe/Amsterdam', 'unit': '°C', 'sample': False,
        'sensors': [{'id': sensor, 'name': name, 'points': sorted(points[sensor].items())}
                    for sensor, name in SENSORS.items()],
    }, separators=(',', ':')).encode()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.serve(head=False)

    def do_HEAD(self):
        self.serve(head=True)

    def serve(self, head):
        if self.path == '/temperatures.json':
            try:
                content = readings()
            except sqlite3.Error as error:
                self.log_error('Cannot read temperatures: %s', error)
                self.send_error(503, 'Temperature database unavailable')
                return
            content_type = 'application/json; charset=utf-8'
        elif self.path == '/thermos.apk' and (ROOT / 'thermos.apk').is_file():
            content = (ROOT / 'thermos.apk').read_bytes()
            content_type = 'application/vnd.android.package-archive'
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(content)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        if not head:
            self.wfile.write(content)


if __name__ == '__main__':
    ThreadingHTTPServer(('0.0.0.0', 8080), Handler).serve_forever()
