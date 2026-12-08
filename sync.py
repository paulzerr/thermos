"""SQLite storage and value-sequence alignment; device timestamps are unused."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Sample:
    temperature: int  # hundredths of a degree
    humidity: int     # hundredths of a percent
    battery: int      # millivolts

    @property
    def key(self):
        return (self.temperature, self.humidity, self.battery)


def occurrences(sequence, pattern):
    """KMP search, including overlapping matches (linear time)."""
    if not pattern:
        return []
    prefix = [0] * len(pattern)
    j = 0
    for i in range(1, len(pattern)):
        while j and pattern[i] != pattern[j]:
            j = prefix[j - 1]
        if pattern[i] == pattern[j]:
            j += 1
        prefix[i] = j
    result, j = [], 0
    for i, value in enumerate(sequence):
        while j and value != pattern[j]:
            j = prefix[j - 1]
        if value == pattern[j]:
            j += 1
        if j == len(pattern):
            result.append(i - j + 1)
            j = prefix[j - 1]
    return result


class Store:
    def __init__(self, path, minimum_overlap=8, audit_dir=None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.audit = None
        if audit_dir is not None:
            audit_dir = Path(audit_dir)
            audit_dir.mkdir(parents=True, exist_ok=True)
            existed = self.path.exists()
            if existed:
                with closing(sqlite3.connect(self.path)) as source:
                    with closing(sqlite3.connect(audit_dir / "before.sqlite3")) as target:
                        source.backup(target)
            (audit_dir / "before_state.json").write_text(json.dumps({
                "path": str(self.path), "existed": existed,
                "backup": "before.sqlite3" if existed else None,
            }, indent=2))
            self.audit = (audit_dir / "updates.sql").open("a", buffering=1)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        if self.audit:
            self.db.set_trace_callback(lambda sql: self.audit.write(sql + ";\n"))
        self.minimum_overlap = minimum_overlap
        self.db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS downloads (
                id INTEGER PRIMARY KEY, sensor TEXT NOT NULL,
                started_at REAL NOT NULL, finished_at REAL, address TEXT,
                status TEXT NOT NULL DEFAULT 'receiving', alignment TEXT,
                sample_seconds REAL NOT NULL, received INTEGER DEFAULT 0,
                inserted INTEGER DEFAULT 0, matched INTEGER DEFAULT 0,
                detail TEXT
            );
            CREATE TABLE IF NOT EXISTS packets (
                download_id INTEGER NOT NULL REFERENCES downloads(id),
                ordinal INTEGER NOT NULL, received_at REAL NOT NULL,
                payload BLOB NOT NULL, PRIMARY KEY(download_id, ordinal)
            );
            CREATE TABLE IF NOT EXISTS history (
                sensor TEXT NOT NULL, seq INTEGER NOT NULL,
                recorded_at REAL NOT NULL, temperature INTEGER NOT NULL,
                humidity INTEGER NOT NULL, battery INTEGER NOT NULL,
                time_basis TEXT NOT NULL, download_id INTEGER NOT NULL,
                PRIMARY KEY(sensor, seq)
            );
            CREATE INDEX IF NOT EXISTS history_time ON history(recorded_at);
            CREATE TABLE IF NOT EXISTS live (
                id INTEGER PRIMARY KEY, sensor TEXT NOT NULL,
                observed_at REAL NOT NULL, temperature INTEGER NOT NULL,
                humidity INTEGER, battery INTEGER, payload BLOB NOT NULL
            );
            CREATE INDEX IF NOT EXISTS live_time ON live(sensor, observed_at);
            CREATE TABLE IF NOT EXISTS outside_temperature (
                source TEXT NOT NULL, station TEXT NOT NULL,
                observed_at REAL NOT NULL, retrieved_at REAL NOT NULL,
                temperature INTEGER NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(source, station, observed_at)
            );
            CREATE TABLE IF NOT EXISTS outside_temperature_samples (
                recorded_at INTEGER PRIMARY KEY, temperature INTEGER NOT NULL,
                source TEXT NOT NULL, station TEXT NOT NULL, observed_at REAL NOT NULL,
                FOREIGN KEY(source, station, observed_at)
                    REFERENCES outside_temperature(source, station, observed_at)
            );
        """)
        self.db.commit()

    def start_download(self, sensor, address, interval, observed_at=None):
        row = self.db.execute(
            "INSERT INTO downloads(sensor,started_at,address,sample_seconds) VALUES(?,?,?,?)",
            (sensor, time.time() if observed_at is None else observed_at, address, interval),
        )
        self.db.commit()
        return row.lastrowid

    def packet(self, download_id, ordinal, observed_at, payload):
        self.db.execute("INSERT INTO packets VALUES(?,?,?,?)",
                        (download_id, ordinal, observed_at, bytes(payload)))
        if ordinal % 128 == 0:
            self.db.commit()

    def live(self, sensor, observed_at, sample, payload):
        self.db.execute("INSERT INTO live(sensor,observed_at,temperature,humidity,battery,payload) VALUES(?,?,?,?,?,?)",
                        (sensor, observed_at, sample.temperature, sample.humidity,
                         sample.battery, bytes(payload)))
        self.db.commit()

    def interrupted(self, download_id, reason):
        self.db.execute("UPDATE downloads SET status='partial',finished_at=?,detail=? WHERE id=?",
                        (time.time(), reason, download_id))
        self.db.commit()

    def synchronize(self, download_id, samples):
        """Samples are chronological. Keep old times; append by system-clock anchors.

        Every measurement is identified by its position, never by its value alone.
        A unique sequence ending at the database's newest record establishes the
        position of the new download. All overlapping values must then agree.
        """
        batch = self.db.execute("SELECT * FROM downloads WHERE id=?", (download_id,)).fetchone()
        sensor, now, interval = batch['sensor'], batch['started_at'], batch['sample_seconds']
        old = self.db.execute("SELECT * FROM history WHERE sensor=? ORDER BY seq", (sensor,)).fetchall()
        keys = [s.key for s in samples]
        if not samples:
            raise ValueError("An empty history cannot be synchronized")
        offset, matched, method = 0, 0, "initial_estimate"
        if old:
            old_keys = [(r['temperature'], r['humidity'], r['battery']) for r in old]
            length = min(len(old), max(self.minimum_overlap, 64))
            position = None
            while length <= len(old):
                pattern = old_keys[-length:]
                found = occurrences(keys, pattern)
                # Even a unique all-identical run cannot prove how many new
                # identical records have appeared. Preserve it for later review.
                if len(found) == 1 and len(set(pattern)) >= 3 and length >= self.minimum_overlap:
                    position = found[0]
                    break
                if length == len(old):
                    break
                length = min(len(old), length * 2)
            if position is None:
                return self._finish(download_id, len(samples), 0, 0, "unmatched",
                                    "No unique value-sequence overlap; raw download retained, existing times unchanged.")
            offset = old[-length]['seq'] - position
            known = {r['seq']: r for r in old}
            for i, sample in enumerate(samples):
                if offset + i in known:
                    row = known[offset + i]
                    if sample.key != (row['temperature'], row['humidity'], row['battery']):
                        return self._finish(download_id, len(samples), 0, 0, "unmatched",
                                            "Conflicting overlapping values; raw download retained.")
                    matched += 1
            method = "overlap"
        first = old[0] if old else None
        last = old[-1] if old else None
        new_count = max(0, offset + len(samples) - 1 - last['seq']) if last else len(samples)
        if last and new_count and now <= last['recorded_at']:
            return self._finish(download_id, len(samples), 0, matched, "unmatched",
                                "System clock moved backwards; history times preserved.")
        inserted = 0
        with self.db:
            for i, sample in enumerate(samples):
                seq = offset + i
                if first and first['seq'] <= seq <= last['seq']:
                    continue
                if not old:
                    recorded_at = now - (len(samples) - 1 - i) * interval
                    basis = "initial_estimate"
                elif seq < first['seq']:
                    recorded_at = first['recorded_at'] - (first['seq'] - seq) * interval
                    basis = "backfill_estimate"
                else:
                    # Interpolate between two real host-clock download anchors.
                    # Preserve every existing timestamp, including identical re-downloads.
                    recorded_at = last['recorded_at'] + (now - last['recorded_at']) * (seq - last['seq']) / new_count
                    basis = "overlap_interpolated"
                self.db.execute("INSERT INTO history VALUES(?,?,?,?,?,?,?,?)",
                                (sensor, seq, recorded_at, *sample.key, basis, download_id))
                inserted += 1
        return self._finish(download_id, len(samples), inserted, matched,
                            "unchanged" if old and not inserted else method, None)

    def _finish(self, download_id, received, inserted, matched, method, detail):
        self.db.execute("UPDATE downloads SET status='complete',finished_at=?,received=?,inserted=?,matched=?,alignment=?,detail=? WHERE id=?",
                        (time.time(), received, inserted, matched, method, detail, download_id))
        self.db.commit()
        return dict(received=received, inserted=inserted, matched=matched,
                    alignment=method, detail=detail)

    def close(self):
        self.db.commit()
        self.db.close()
        if self.audit:
            self.audit.close()
