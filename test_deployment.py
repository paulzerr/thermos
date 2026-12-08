"""Deployment must preserve operating data and roll source back on failure."""
import fcntl
import hashlib
import io
import json
import sqlite3
import tempfile
import os
import subprocess
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import tarfile

from tools import deploy_vim3, vim3_apply


class DeploymentTests(unittest.TestCase):
    def test_git_head_update_supports_pinned_and_master_deployments_without_touching_output(self):
        for detached in (False, True):
            with self.subTest(detached=detached), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                env = {**os.environ, 'GIT_AUTHOR_NAME': 'Thermos test', 'GIT_COMMITTER_NAME': 'Thermos test',
                       'GIT_AUTHOR_EMAIL': 'test@example.invalid', 'GIT_COMMITTER_EMAIL': 'test@example.invalid'}
                def git(*args):
                    return subprocess.check_output(['git', *args], cwd=root, env=env, text=True, stderr=subprocess.DEVNULL).strip()
                git('init', '-b', 'master')
                (root / 'source.py').write_text('old')
                (root / 'output').mkdir()
                (root / 'output/data').write_text('repository data')
                git('add', '.')
                git('commit', '-qm', 'old release')
                old = git('rev-parse', 'HEAD')
                (root / 'source.py').write_text('new')
                git('rm', '--cached', 'output/data')
                git('commit', '-qam', 'new release')
                new = git('rev-parse', 'HEAD')
                if detached:
                    git('update-ref', '--no-deref', 'HEAD', old)
                    git('read-tree', old)
                else:
                    git('reset', '--mixed', old)
                (root / 'output/data').write_text('board operating data')
                git('read-tree', new)
                git('update-ref', 'HEAD', new, old)
                self.assertEqual(git('rev-parse', 'HEAD'), new)
                self.assertEqual((root / 'output/data').read_text(), 'board operating data')
                self.assertEqual(git('ls-files', 'output/data'), '')
                branch = subprocess.run(['git', 'symbolic-ref', '--quiet', 'HEAD'], cwd=root, text=True, capture_output=True)
                self.assertEqual(branch.returncode, 1 if detached else 0)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.app = self.root / 'app'
        (self.app / 'output').mkdir(parents=True)
        (self.app / '.git').mkdir()
        (self.app / '.git/original').write_text('original Git state')
        (self.app / '.venv').mkdir()
        (self.app / '.venv/keep').write_text('existing environment')
        (self.app / 'output/grab_data.lock').touch()
        (self.app / 'output/temperature.png').write_bytes(b'original PNG')
        (self.app / 'module.py').write_text('old source')
        with closing(sqlite3.connect(self.app / 'output/thermometers.sqlite3')) as db:
            db.execute('CREATE TABLE readings(value INTEGER)')
            db.execute('INSERT INTO readings VALUES(123)')
            db.commit()
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode='w:gz') as archive:
            member = tarfile.TarInfo('module.py')
            member.size = len(b'new source')
            archive.addfile(member, io.BytesIO(b'new source'))
        self.payload = payload.getvalue()
        self.phone = json.dumps({'schema': 1, 'sensors': [{'id': 'T1', 'name': 'couch', 'points': [[1796700000, 20.1]]}]}).encode()
        digest = lambda data: hashlib.sha256(data).hexdigest()
        self.plan = {'app': str(self.app), 'stage': str(self.root / 'stage'),
            'sha': 'newsha', 'before_sha': 'oldsha', 'payload_sha256': digest(self.payload),
            'sources': {'module.py': digest(b'new source')}, 'originals': {'module.py': digest(b'old source')},
            'database_sha256': vim3_apply.digest(self.app / 'output/thermometers.sqlite3'),
            'png_sha256': digest(b'original PNG'), 'local_config_before_sha256': None,
            'local_config': '{"adapter":"hci0","plot":{"start_date":"2026-12-05"}}',
            'phone_source_sha256': 'original-phone', 'phone_sha256': digest(self.phone)}

    def tearDown(self):
        self.tmp.cleanup()

    def mocks(self, fail_activation=False):
        stack = ExitStack()
        original_digest = vim3_apply.digest
        def digest(path):
            return 'original-phone' if str(path) == '/home/khadas/thermos-phone/server.py' else original_digest(path)
        def run(args, cwd):
            if fail_activation and args[:2] == ['git', 'read-tree']:
                raise RuntimeError('activation failed')
        stack.enter_context(patch.object(vim3_apply, 'digest', side_effect=digest))
        stack.enter_context(patch.object(vim3_apply, 'run', side_effect=run))
        stack.enter_context(patch.object(vim3_apply.subprocess, 'check_output',
            side_effect=lambda args, **kwargs: 'inactive' if args[0] == 'systemctl' else 'oldsha'))
        stack.enter_context(patch.object(vim3_apply.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(self.payload))))
        stack.enter_context(patch.object(vim3_apply, 'urlopen', return_value=io.BytesIO(self.phone)))
        return stack

    def test_source_activation_preserves_db_output_environment_and_phone_contract(self):
        with self.mocks():
            result = vim3_apply.apply(self.plan)
        self.assertEqual((self.app / 'module.py').read_text(), 'new source')
        self.assertEqual(vim3_apply.digest(self.app / 'output/thermometers.sqlite3'), self.plan['database_sha256'])
        self.assertEqual((self.app / 'output/temperature.png').read_bytes(), b'original PNG')
        self.assertEqual((self.app / '.venv/keep').read_text(), 'existing environment')
        self.assertEqual(result['phone_schema'], 1)
        self.assertFalse(result['collection_started'])
        self.assertFalse(result['backups_created'])
        self.assertFalse((self.root / 'rollback').exists())

    def test_activation_failure_restores_original_source_config_and_git_state(self):
        with self.mocks(fail_activation=True), self.assertRaises(RuntimeError):
            vim3_apply.apply(self.plan)
        self.assertEqual((self.app / 'module.py').read_text(), 'old source')
        self.assertEqual((self.app / '.git/original').read_text(), 'original Git state')
        self.assertFalse((self.app / 'config.local.json').exists())
        self.assertEqual(vim3_apply.digest(self.app / 'output/thermometers.sqlite3'), self.plan['database_sha256'])

    def test_running_collection_defers_before_creating_staging_or_rollback(self):
        with (self.app / 'output/grab_data.lock').open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.mocks(), self.assertRaises(BlockingIOError):
                vim3_apply.apply(self.plan)
        self.assertFalse((self.root / 'stage').exists())
        self.assertFalse((self.root / 'rollback').exists())

    def test_changed_database_rejects_stale_plan_before_remote_mutation(self):
        self.plan['database_sha256'] = 'stale snapshot'
        with self.mocks(), self.assertRaises(RuntimeError):
            vim3_apply.apply(self.plan)
        self.assertFalse((self.root / 'stage').exists())

    def test_operating_paths_are_excluded_but_gitignore_is_source(self):
        for path in ('output/thermometers.sqlite3', '.venv/bin/python', '.git/config', '.env', 'config.local.json'):
            self.assertTrue(deploy_vim3.protected(path))
        self.assertFalse(deploy_vim3.protected('.gitignore'))
