"""Run over SSH by deploy_vim3.py after read-only inspection and plan review."""
import fcntl
import hashlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tarfile
from contextlib import closing
from pathlib import Path
from urllib.request import urlopen


def digest(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def run(args: list[str], cwd: Path) -> None:
    subprocess.run(args, cwd=cwd, check=True, timeout=90,
                   env={**os.environ, 'MPLBACKEND': 'Agg', 'GIT_TERMINAL_PROMPT': '0',
                        'PYTHONDONTWRITEBYTECODE': '1'})


def apply(plan: dict) -> dict:
    app, stage = (Path(plan[key]) for key in ('app', 'stage'))
    database = app / 'output/thermometers.sqlite3'
    python = str(app / '.venv/bin/python')
    with (app / 'output/grab_data.lock').open('rb') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = subprocess.check_output(['systemctl', 'show', 'thermos.service', '--property=ActiveState', '--value'], text=True).strip()
        if state not in ('inactive', 'failed'):
            raise RuntimeError('Collection is running; defer deployment')
        if stage.exists():
            raise RuntimeError('Deployment paths already exist; review previous evidence')
        head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=app, text=True).strip()
        if head != plan['before_sha'] or digest(database) != plan['database_sha256']:
            raise RuntimeError('Board changed since capture; prepare a new plan')
        if digest(app / 'output/temperature.png') != plan['png_sha256']:
            raise RuntimeError('Output changed since capture')
        for name, expected in plan['originals'].items():
            if digest(app / name) != expected:
                raise RuntimeError('Source changed since capture: ' + name)
        if digest(app / 'config.local.json') != plan['local_config_before_sha256']:
            raise RuntimeError('Board configuration changed since capture')
        phone_source = Path('/home/khadas/thermos-phone/server.py')
        if digest(phone_source) != plan['phone_source_sha256']:
            raise RuntimeError('Phone server changed since capture')
        payload = sys.stdin.buffer.read()
        if hashlib.sha256(payload).hexdigest() != plan['payload_sha256']:
            raise ValueError('Source archive checksum mismatch')
        stage.mkdir(mode=0o700)
        with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
            archive.extractall(stage, filter='data')
        for name, expected in plan['sources'].items():
            if digest(stage / name) != expected:
                raise ValueError('Staged source checksum mismatch: ' + name)
        local_config = app / 'config.local.json'
        (stage / 'config.local.json').write_text(local_config.read_text() if local_config.exists() else plan['local_config'])
        # Dependencies/tests run against scratch data, never the operating DB.
        run([python, '-m', 'pip', 'check'], stage)
        dependency_check = '''from importlib.metadata import version
from packaging.requirements import Requirement
from pathlib import Path
for line in Path('requirements.txt').read_text().splitlines():
 if line.strip() and not line.startswith('#'):
  requirement=Requirement(line)
  assert version(requirement.name) in requirement.specifier, line
'''
        run([python, '-c', dependency_check], stage)
        run([python, '-m', 'unittest', 'discover', '-q'], stage)
        # Transient undo state only: no backup files or repository copies.
        previous = {name: (app / name).read_bytes() if expected is not None else None
                    for name, expected in plan['originals'].items()}
        try:
            # Fetch Git objects only. Never checkout/reset the working output.
            run(['git', '-c', 'http.connectTimeout=10', '-c', 'http.lowSpeedLimit=1000',
                 '-c', 'http.lowSpeedTime=20', 'fetch', 'origin', 'master'], app)
            run(['git', 'cat-file', '-e', plan['sha'] + '^{commit}'], app)
            for name in plan['sources']:
                target = app / name
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(stage / name, target)
            for name in plan['originals'].keys() - plan['sources'].keys():
                (app / name).unlink(missing_ok=True)
            if not local_config.exists():
                local_config.write_text(plan['local_config'])
            run(['git', 'read-tree', plan['sha']], app)
            run(['git', 'update-ref', 'refs/heads/master', plan['sha'], plan['before_sha']], app)
            for name, expected in plan['sources'].items():
                if digest(app / name) != expected:
                    raise ValueError('Installed source mismatch: ' + name)
            if digest(database) != plan['database_sha256'] or digest(app / 'output/temperature.png') != plan['png_sha256']:
                raise ValueError('Operating output changed during deployment')
            with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as db:
                integrity = db.execute('PRAGMA integrity_check').fetchone()[0]
                if integrity != 'ok' or db.execute('PRAGMA foreign_key_check').fetchall():
                    raise ValueError('Database integrity check failed')
            phone_bytes = urlopen('http://127.0.0.1:8080/temperatures.json', timeout=10).read()
            phone = json.loads(phone_bytes)
            if hashlib.sha256(phone_bytes).hexdigest() != plan['phone_sha256'] or phone['schema'] != 1:
                raise ValueError('Phone schema/data changed')
            if digest(phone_source) != plan['phone_source_sha256']:
                raise ValueError('Phone server changed')
            run(['systemctl', 'is-active', 'thermos-file.service'], app)
        except BaseException:
            for name, content in previous.items():
                if content is None:
                    (app / name).unlink(missing_ok=True)
                else:
                    (app / name).parent.mkdir(parents=True, exist_ok=True)
                    (app / name).write_bytes(content)
            if plan['local_config_before_sha256'] is None:
                local_config.unlink(missing_ok=True)
            run(['git', 'read-tree', plan['before_sha']], app)
            run(['git', 'update-ref', 'refs/heads/master', plan['before_sha']], app)
            raise
        return {'sha': plan['sha'], 'database_sha256': digest(database), 'integrity': integrity,
                'phone_schema': phone['schema'], 'phone_sensor_ids': [s['id'] for s in phone['sensors']],
                'adapter': json.loads(local_config.read_text())['adapter'], 'backups_created': False,
                'collection_started': False, 'database_migrations': []}


if __name__ == '__main__':
    print(json.dumps(apply(json.loads(sys.argv[1])), sort_keys=True))
