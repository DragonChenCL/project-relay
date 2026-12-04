"""Exercise deployment preparation and shell orchestration without a Docker daemon."""
import importlib.util
import json
import os
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('prepare_data', ROOT / 'scripts' / 'prepare_data.py')
prep = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prep)

FAKE_DOCKER = r'''#!/usr/bin/env python3
import json, os, sqlite3, subprocess, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ['DOCKER_TEST_LOG'], 'a') as log:
    log.write(json.dumps(args) + '\n')
if args == ['info']:
    sys.exit(1 if os.environ.get('DOCKER_TEST_NO_DAEMON') else 0)
if args == ['compose', 'version']:
    sys.exit(0)
if not args or args[0] != 'compose':
    sys.exit('Unexpected Docker command')
options = args[1:]
root = Path(options[options.index('--project-directory') + 1])
config = Path(options[options.index('--env-file') + 1])
while options and options[0].startswith('--'):
    options = options[2:]
step = options[0]
if step == 'run':
    step = 'check' if '--check' in options else 'prepare'
if step == os.environ.get('DOCKER_TEST_FAIL'):
    sys.exit('Injected Docker failure: ' + step)
if step in ('check', 'prepare'):
    env = dict(os.environ)
    for line in config.read_text().splitlines():
        if line and not line.startswith('#'):
            key, value = line.split('=', 1)
            env.setdefault(key, value)
    env['RELAY_DATA_DIR'] = str(root / 'data')
    result = subprocess.run([sys.executable, str(root / 'scripts' / 'prepare_data.py')]
                            + (['--check'] if step == 'check' else []), env=env)
    sys.exit(result.returncode)
if step not in ('config', 'build', 'stop', 'up', 'ps'):
    sys.exit('Unexpected Compose action: ' + step)
'''


class DataPreparationTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix='relay-deploy-data-')
        self.addCleanup(work.cleanup)
        self.data = Path(work.name)
        old_mask = os.umask(0o077)
        self.addCleanup(os.umask, old_mask)

    def test_check_does_not_write_and_key_is_generated_once(self):
        prep.prepare(self.data, check=True)
        self.assertEqual([], list(self.data.iterdir()))
        prep.prepare(self.data)
        key = (self.data / 'admin-key').read_bytes()
        self.assertRegex(key.decode().strip(), r'^[A-Za-z0-9_-]{43}$')
        self.assertEqual(0o600, stat.S_IMODE((self.data / 'admin-key').stat().st_mode))
        prep.prepare(self.data)
        self.assertEqual(key, (self.data / 'admin-key').read_bytes())
        self.assertFalse((self.data / 'relay.db').exists())

    def test_wal_backup_preserves_data_and_original_key(self):
        prep.prepare(self.data)
        key = (self.data / 'admin-key').read_bytes()
        credential_key = self.data / 'credential-encryption.key'
        credential_key.write_bytes(secrets.token_bytes(32))
        credential_key.chmod(0o600)
        with sqlite3.connect(self.data / 'relay.db') as writer:
            writer.execute('PRAGMA journal_mode=WAL')
            writer.execute('CREATE TABLE evidence(id INTEGER PRIMARY KEY, body TEXT, attachment BLOB)')
            writer.execute('INSERT INTO evidence VALUES(?,?,?)', (17, 'original author and evidence', b'\x00attachment\xff'))
            writer.commit()
            self.assertTrue((self.data / 'relay.db-wal').exists())
            prep.prepare(self.data, check=True)
            self.assertFalse((self.data / 'backups').exists())
            backup = prep.prepare(self.data)
            with sqlite3.connect(backup / 'relay.db') as restored:
                self.assertEqual([(17, 'original author and evidence', b'\x00attachment\xff')],
                                 restored.execute('SELECT * FROM evidence').fetchall())
                self.assertEqual('ok', restored.execute('PRAGMA integrity_check').fetchone()[0])
            self.assertEqual(key, (backup / 'admin-key').read_bytes())
            self.assertEqual(credential_key.read_bytes(), (backup / 'credential-encryption.key').read_bytes())
            self.assertEqual(0o600, stat.S_IMODE((backup / 'credential-encryption.key').stat().st_mode))
            self.assertEqual(key, (self.data / 'admin-key').read_bytes())
            self.assertNotEqual(backup, prep.prepare(self.data))

    def test_invalid_or_missing_key_does_not_get_replaced(self):
        key = self.data / 'admin-key'
        key.write_text('invalid')
        with self.assertRaisesRegex(ValueError, 'invalid'):
            prep.prepare(self.data)
        self.assertEqual('invalid', key.read_text())
        key.unlink()
        with sqlite3.connect(self.data / 'relay.db') as db:
            db.execute('CREATE TABLE existing(id INTEGER)')
        with self.assertRaisesRegex(ValueError, 'missing its admin-key'):
            prep.prepare(self.data)
        self.assertFalse(key.exists())

    def test_encrypted_database_cannot_deploy_without_its_private_key(self):
        prep.prepare(self.data)
        with sqlite3.connect(self.data / 'relay.db') as db:
            db.execute('CREATE TABLE agent_credential(encrypted_token TEXT)')
            db.execute("INSERT INTO agent_credential VALUES('ciphertext')")
        with self.assertRaisesRegex(ValueError, 'credential-encryption.key is missing'):
            prep.prepare(self.data, check=True)
        self.assertFalse((self.data / 'credential-encryption.key').exists())
        self.assertFalse((self.data / 'backups').exists())

    def test_symlink_targets_are_rejected(self):
        target = self.data / 'outside'
        target.write_text('unchanged')
        key = self.data / 'admin-key'
        key.symlink_to(target)
        with self.assertRaisesRegex(ValueError, 'symlink'):
            prep.prepare(self.data)
        self.assertEqual('unchanged', target.read_text())

    def test_origin_must_match_host(self):
        for host, origin in [('127.0.0.1:18457', 'http://127.0.0.1:18457'),
                             ('relay.example.com', 'https://relay.example.com'),
                             ('[::1]:18457', 'http://[::1]:18457')]:
            prep.check_origin(host, origin)
        for host, origin in [('relay.example.com', 'https://other.example.com'),
                             ('relay.example.com', 'https://relay.example.com/'),
                             ('relay.example.com', 'https://relay.example.com/path'),
                             ('relay.example.com', 'https://user:password@relay.example.com'),
                             ('relay.example.com', 'ftp://relay.example.com'),
                             ('relay.example.com:bad', 'https://relay.example.com:bad')]:
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                prep.check_origin(host, origin)


class DeploymentScriptTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix='relay-deploy-script-')
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.root = self.work / 'repository with spaces'
        (self.root / 'scripts').mkdir(parents=True)
        for name in ('deploy.sh', 'compose.yaml'):
            shutil.copy2(ROOT / name, self.root / name)
        shutil.copy2(ROOT / 'scripts' / 'prepare_data.py', self.root / 'scripts' / 'prepare_data.py')
        shim = self.work / 'bin'
        shim.mkdir()
        (shim / 'docker').write_text(FAKE_DOCKER)
        (shim / 'docker').chmod(0o755)
        self.log = self.work / 'docker.log'
        self.env = {key: value for key, value in os.environ.items() if not key.startswith('RELAY_')}
        self.env.update(PATH=str(shim) + os.pathsep + os.environ['PATH'], DOCKER_TEST_LOG=str(self.log))

    def run_script(self, *args, code=0, **env):
        result = subprocess.run(['bash', str(self.root / 'deploy.sh'), *args], cwd=self.work,
                                env={**self.env, **env}, capture_output=True, text=True)
        self.assertEqual(code, result.returncode, result.stdout + result.stderr)
        return result

    def commands(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def actions(self):
        result = []
        for args in self.commands():
            if '--file' not in args:
                continue
            tail = args[args.index('--file') + 2:]
            result.append('check' if '--check' in tail else 'prepare' if 'prepare_data.py' in tail else tail[0])
        return result

    def test_init_preserves_config_and_needs_no_docker(self):
        self.run_script('--init-only', DOCKER_TEST_NO_DAEMON='1')
        config = self.root / 'data' / 'deploy.env'
        self.assertIn('RELAY_BIND=127.0.0.1', config.read_text())
        config.write_text('RELAY_HOST=relay.example.com\nRELAY_ORIGIN=https://relay.example.com\n')
        expected = config.read_bytes()
        self.run_script('--init-only')
        self.assertEqual(expected, config.read_bytes())
        self.assertEqual([], self.commands())
        self.assertEqual(0o700, stat.S_IMODE(config.parent.stat().st_mode))
        self.assertEqual(0o600, stat.S_IMODE(config.stat().st_mode))

    def test_deploy_order_and_repeated_deploy_keep_key_and_backup(self):
        first = self.run_script()
        self.assertEqual(['config', 'build', 'check', 'stop', 'prepare', 'up', 'ps'], self.actions())
        data = self.root / 'data'
        key = (data / 'admin-key').read_text().strip()
        self.assertNotIn(key, first.stdout + first.stderr)
        with sqlite3.connect(data / 'relay.db') as db:
            db.execute('CREATE TABLE retained(id INTEGER)')
            db.execute('INSERT INTO retained VALUES(42)')
        credential_secret = secrets.token_bytes(32)
        (data / 'credential-encryption.key').write_bytes(credential_secret)
        (data / 'credential-encryption.key').chmod(0o600)
        result = self.run_script()
        self.assertEqual(key, (data / 'admin-key').read_text().strip())
        self.assertNotIn(key, result.stdout + result.stderr)
        backups = list((data / 'backups').iterdir())
        self.assertEqual(1, len(backups))
        with sqlite3.connect(backups[0] / 'relay.db') as db:
            self.assertEqual([(42,)], db.execute('SELECT * FROM retained').fetchall())
        self.assertEqual(credential_secret, (backups[0] / 'credential-encryption.key').read_bytes())
        self.assertEqual(0o600, stat.S_IMODE((backups[0] / 'credential-encryption.key').stat().st_mode))
        up = next(args for args in self.commands() if '--wait-timeout' in args)
        self.assertIn('--wait', up)

    def test_build_or_preflight_failure_does_not_stop_service(self):
        for failed in ('build', 'check'):
            with self.subTest(failed=failed):
                self.log.write_text('')
                self.run_script(code=1, DOCKER_TEST_FAIL=failed)
                self.assertNotIn('stop', self.actions())
                self.assertNotIn('up', self.actions())

    def test_prepare_failure_does_not_start_service(self):
        self.run_script(code=1, DOCKER_TEST_FAIL='prepare')
        self.assertEqual(['config', 'build', 'check', 'stop', 'prepare'], self.actions())

    def test_unavailable_daemon_does_not_create_data(self):
        self.run_script(code=1, DOCKER_TEST_NO_DAEMON='1')
        self.assertFalse((self.root / 'data').exists())

    def test_legacy_database_is_not_silently_replaced_with_empty_database(self):
        legacy = self.root / '.relay'
        legacy.mkdir()
        (legacy / 'relay.db').write_bytes(b'untouched fixture')
        self.run_script(code=1)
        self.assertEqual(b'untouched fixture', (legacy / 'relay.db').read_bytes())
        self.assertEqual([], self.actions())
        self.assertFalse((self.root / 'data' / 'admin-key').exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
