#!/usr/bin/env python3
"""Prepare a reviewable VIM3 update, then apply an explicitly approved plan."""
import argparse
import hashlib
import io
import json
import shlex
import subprocess
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SSH = Path('/home/rainfern/ALL_PROJECTS/temp_sensor_server/vim3/ssh.sh')
APP = '/home/khadas/thermos'


def protected(name: str) -> bool:
    first = Path(name).parts[0]
    return first in ('.git', '.venv', 'output', 'config.local.json') or first.startswith('.env')


def prepare(sha: str, evidence: Path) -> None:
    evidence.mkdir(parents=True, mode=0o700, exist_ok=True)
    evidence.chmod(0o700)
    if (evidence / 'plan.json').exists():
        raise ValueError('Use a new plan directory to retain deployment logs')
    sha = subprocess.check_output(['git', 'rev-parse', sha + '^{commit}'], cwd=ROOT, text=True).strip()
    published = subprocess.check_output(['git', 'ls-remote', 'origin', 'refs/heads/master'], cwd=ROOT, text=True).split()[0]
    if published != sha:
        raise ValueError('Deploy only the exact published master commit')
    payload = subprocess.check_output(['git', 'archive', '--format=tar.gz', sha, '--', '.', ':(exclude)output'], cwd=ROOT)
    (evidence / 'source.tar.gz').write_bytes(payload)
    with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
        sources = {m.name: archive.extractfile(m).read() for m in archive.getmembers() if m.isfile()}
        if any(not (m.isfile() or m.isdir()) for m in archive.getmembers()):
            raise ValueError('Source deployment supports regular files and directories only')
    if any(protected(name) for name in sources):
        raise ValueError('Source payload contains protected paths')
    inspection = """import fcntl,hashlib,json,subprocess,sys
from pathlib import Path
from urllib.request import urlopen
app=Path('/home/khadas/thermos')
def protected(name):
 first=Path(name).parts[0]
 return first in ('.git','.venv','output','config.local.json') or first.startswith('.env')
def digest(path):
 return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
with (app/'output/grab_data.lock').open('rb') as lock:
 fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
 state=subprocess.check_output(['systemctl','show','thermos.service','--property=ActiveState','--value'],text=True).strip()
 if state not in ('inactive','failed'):raise SystemExit('Collection is active; defer deployment')
 branch=subprocess.run(['git','symbolic-ref','--quiet','HEAD'],cwd=app,text=True,capture_output=True).stdout.strip()
 if branch not in ('','refs/heads/master'):raise SystemExit('Expected master or a pinned deployment commit')
 old=subprocess.check_output(['git','ls-tree','-r','--name-only','HEAD'],cwd=app,text=True).splitlines()
 paths=sorted(set(json.loads(sys.argv[1]))|{name for name in old if not protected(name)})
 local=app/'config.local.json'
 if local.exists():
  settings=json.loads(local.read_text())
  if settings.get('adapter')!='hci0' or settings.get('plot',{}).get('start_date')!='2026-12-05':raise SystemExit('Review unexpected board overrides')
 phone=urlopen('http://127.0.0.1:8080/temperatures.json',timeout=10).read()
 if json.loads(phone)['schema']!=1:raise SystemExit('Expected phone schema 1')
 print(json.dumps({'before_sha':subprocess.check_output(['git','rev-parse','HEAD'],cwd=app,text=True).strip(),
 'originals':{name:digest(app/name) for name in paths},'database_sha256':digest(app/'output/thermometers.sqlite3'),
 'png_sha256':digest(app/'output/temperature.png'),'local_config_before_sha256':digest(local),
 'phone_source_sha256':digest(Path('/home/khadas/thermos-phone/server.py')),
 'phone_sha256':hashlib.sha256(phone).hexdigest()}))
"""
    command = APP + '/.venv/bin/python -c ' + shlex.quote(inspection) + ' ' + shlex.quote(json.dumps(list(sources)))
    state = json.loads(subprocess.check_output([str(SSH), 'vim3', command], timeout=30))
    digest = lambda data: hashlib.sha256(data).hexdigest()
    plan = {**state, 'sha': sha, 'app': APP, 'stage': '/home/khadas/.thermos-stage-' + sha[:12],
            'payload_sha256': digest(payload), 'sources': {name: digest(data) for name, data in sources.items()},
            'local_config': '{"adapter":"hci0","plot":{"start_date":"2026-12-05"}}\n',
            'database_migrations': [], 'collection_start': False, 'backups_created': False,
            'deployment_paths_existed': False}
    check = 'test ! -e ' + shlex.quote(plan['stage'])
    subprocess.run([str(SSH), 'vim3', check], check=True, timeout=15)
    (evidence / 'plan.json').write_text(json.dumps(plan, indent=2) + '\n')
    changes = [{'path': name, 'before_sha256': plan['originals'].get(name),
                'after_sha256': plan['sources'].get(name)}
               for name in sorted(plan['originals'].keys() | plan['sources'].keys())
               if plan['originals'].get(name) != plan['sources'].get(name)]
    (evidence / 'changes.json').write_text(json.dumps(changes, indent=2) + '\n')
    print(json.dumps({'plan': str(evidence / 'plan.json'), 'before': state['before_sha'], 'after': sha,
                      'source_changes': str(evidence / 'changes.json'), 'database_migrations': [],
                      'backups_created': False,
                      'preserve': ['database/output/audits', '.venv', 'phone service', 'hci0', 'December 5 cutoff']}, indent=2))


def apply(evidence: Path) -> None:
    plan = json.loads((evidence / 'plan.json').read_text())
    script = subprocess.check_output(['git', 'show', plan['sha'] + ':tools/vim3_apply.py'], cwd=ROOT, text=True)
    command = APP + '/.venv/bin/python -c ' + shlex.quote(script) + ' ' + shlex.quote(json.dumps(plan))
    with (evidence / 'source.tar.gz').open('rb') as source, (evidence / 'apply.log').open('w') as log:
        result = subprocess.run([str(SSH), 'vim3', command], stdin=source, stdout=log, stderr=subprocess.STDOUT, timeout=240)
    print((evidence / 'apply.log').read_text())
    if result.returncode:
        raise SystemExit(result.returncode)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('prepare', 'apply'))
    parser.add_argument('evidence', type=Path, help='Private local plan/log directory')
    parser.add_argument('--sha', help='Exact already-pushed master SHA, required for prepare')
    args = parser.parse_args()
    if args.action == 'prepare':
        if not args.sha:
            parser.error('prepare requires --sha')
        prepare(args.sha, args.evidence.resolve())
    else:
        apply(args.evidence.resolve())
