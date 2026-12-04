"""Cached-principal, expiry and concurrent-write checks on disposable databases."""
import asyncio
import concurrent.futures
import inspect
import hashlib
import json
import os
import secrets
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
IMPORT_HOME = tempfile.TemporaryDirectory(prefix='relay-auth-import-')
IMPORT_ROOT = Path(IMPORT_HOME.name)
(IMPORT_ROOT / 'admin-key').write_text(secrets.token_urlsafe(32))
os.environ.update(RELAY_DB=str(IMPORT_ROOT / 'unused.db'), RELAY_HOST='127.0.0.1:18499',
                  RELAY_ORIGIN='http://127.0.0.1:18499', RELAY_ADMIN_FILE=str(IMPORT_ROOT / 'admin-key'))
import relay


class AuthorizationTests(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.TemporaryDirectory(prefix='relay-auth-')
        self.addCleanup(self.work.cleanup)
        relay.DB = Path(self.work.name) / 'relay.db'
        relay.initialize()
        relay.make_project({'slug': 'one', 'name': 'One'})
        relay.make_project({'slug': 'two', 'name': 'Two'})
        relay.make_role('one', {'slug': 'scout', 'name': 'Legacy scout'})
        self.legacy = relay.principal(relay.issue('one', 'scout')['token'])
        self.agent_id = 'ag_' + secrets.token_hex(16)
        self.key_id = secrets.token_hex(8)
        self.token = 'pa_' + secrets.token_urlsafe(32)
        with relay.con() as c:
            c.execute('INSERT INTO agent(id,slug,name,description,created_at) VALUES(?,?,?,?,?)',
                      (self.agent_id, 'scout', 'Global scout', '', relay.now()))
            c.execute('INSERT INTO agent_credential(id,digest,agent_id,created_at,expires_at) VALUES(?,?,?,?,?)',
                      (self.key_id, hashlib.sha256(self.token.encode()).hexdigest(), self.agent_id,
                       relay.now(), '9999-01-01T00:00:00+00:00'))
            c.execute('INSERT INTO project_agent(project,agent_id,duties,permissions,created_at,updated_at) VALUES(?,?,?,?,?,?)',
                      ('one', self.agent_id, 'Research', json.dumps(sorted(relay.PERMISSIONS)), relay.now(), relay.now()))
        self.agent = relay.principal(self.token)
        with relay.con() as c:
            self.cached = relay.authorize(c, self.agent, 'one', 'entries:write')
        self.payload = dict(job='scan', run_id='fixed', status='result', title='Evidence')

    def fault(self, code, fn, *args, **kwargs):
        with self.assertRaises(relay.Fault) as out:
            result = fn(*args, **kwargs)
            if inspect.isawaitable(result):
                asyncio.run(result)
        self.assertEqual(code, out.exception.code)

    def test_cached_permissions_are_not_authority(self):
        item = relay.publish(self.cached, **self.payload)['id']
        with relay.con() as c:
            c.execute('UPDATE project_agent SET permissions=?', (json.dumps(['entries:read']),))
        self.fault(403, relay.publish, self.cached, **self.payload)
        self.assertEqual(item, relay.entry('one', item, agent=self.cached)['id'])
        with relay.con() as c:
            c.execute('UPDATE project_agent SET permissions=?', ('[]',))
        self.fault(403, relay.changes, 'one', agent=self.cached)
        self.fault(403, relay.entry, 'one', item, agent=self.cached)
        self.fault(403, relay.entry, 'one', item, file=True, agent=self.cached)

    def test_revocation_precedes_idempotent_reply_and_cached_mcp_context(self):
        relay.publish(self.cached, **self.payload)
        with relay.con() as c:
            c.execute('UPDATE agent_credential SET revoked=1')
        self.fault(401, relay.publish, self.cached, **self.payload)
        self.fault(401, relay.changes, 'one', agent=self.cached)
        token = relay.WHO.set(self.agent)
        try:
            self.fault(401, relay.read_changes, workspace='one')
            self.fault(401, relay.list_workspaces)
        finally:
            relay.WHO.reset(token)

    def test_expiry_and_disable_are_checked_again(self):
        with relay.con() as c:
            c.execute('UPDATE agent_credential SET expires_at=?', (relay.now(),))
        self.fault(401, relay.principal, self.token)
        self.fault(401, relay.publish, self.cached, **self.payload)
        with relay.con() as c:
            c.execute("UPDATE agent_credential SET expires_at='9999-01-01T00:00:00+00:00'")
            c.execute('UPDATE agent SET disabled_at=?', (relay.now(),))
        self.fault(401, relay.principal, self.token)
        self.fault(401, relay.discover, self.agent)

    def test_unbinding_blocks_cached_access(self):
        item = relay.publish(self.cached, **self.payload)['id']
        with relay.con() as c:
            c.execute('UPDATE project_agent SET revoked_at=?', (relay.now(),))
        self.fault(403, relay.publish, self.cached, **self.payload)
        self.fault(403, relay.entry, 'one', item, agent=self.cached)
        self.assertEqual([], relay.discover(self.agent)['workspaces'])

    def test_legacy_permission_and_key_are_refreshed(self):
        relay.publish(self.legacy, **self.payload)
        with relay.con() as c:
            c.execute('UPDATE role SET write_access=0')
        self.fault(403, relay.publish, self.legacy, **self.payload)
        with relay.con() as c:
            c.execute('UPDATE credential SET revoked=1')
        self.fault(401, relay.changes, 'one', agent=self.legacy)

    def test_concurrent_idempotency_is_per_author_and_workspace(self):
        def publish(_):
            return relay.publish(self.cached, **self.payload)
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as workers:
            results = list(workers.map(publish, range(16)))
        ids = {row['id'] for row in results}
        self.assertEqual(1, len(ids))
        self.assertEqual(1, sum(not row['duplicate'] for row in results))
        legacy_id = relay.publish(self.legacy, **self.payload)['id']
        self.assertNotIn(legacy_id, ids)
        with relay.con() as c:
            c.execute('INSERT INTO project_agent(project,agent_id,duties,permissions,created_at,updated_at) VALUES(?,?,?,?,?,?)',
                      ('two', self.agent_id, '', json.dumps(sorted(relay.PERMISSIONS)), relay.now(), relay.now()))
            second = relay.authorize(c, self.agent, 'two', 'entries:write')
        other_id = relay.publish(second, **self.payload)['id']
        self.assertNotIn(other_id, ids | {legacy_id})
        with relay.con() as c:
            self.assertEqual(3, c.execute('SELECT count(*) FROM entry').fetchone()[0])
            self.assertIsNone(c.execute('PRAGMA foreign_key_check').fetchone())
            key = dict(c.execute('SELECT * FROM agent_credential').fetchone())
            self.assertNotIn(self.token, key.values())
            self.assertEqual(hashlib.sha256(self.token.encode()).hexdigest(), key['digest'])


    def test_mark_read_rechecks_permissions_and_lifecycle_inside_transaction(self):
        item = relay.publish(self.legacy, **self.payload)['id']
        relay.mark_entries_read(self.cached, [item], 'one')
        with relay.con() as c:
            records = [tuple(row) for row in c.execute('SELECT * FROM entry_read')]
        cases = [
            ("UPDATE project_agent SET permissions='[]'", "UPDATE project_agent SET permissions='[\"entries:read\"]'", 403),
            ("UPDATE project_agent SET revoked_at='revoked'", "UPDATE project_agent SET revoked_at=NULL", 403),
            ("UPDATE agent_credential SET revoked=1", "UPDATE agent_credential SET revoked=0", 401),
            ("UPDATE agent_credential SET expires_at='2000-01-01'", "UPDATE agent_credential SET expires_at='9999-01-01'", 401),
            ("UPDATE agent SET disabled_at='disabled'", "UPDATE agent SET disabled_at=NULL", 401),
            ("UPDATE agent SET archived_at='archived'", "UPDATE agent SET archived_at=NULL", 401),
            ("UPDATE project SET archived_at='archived' WHERE slug='one'", "UPDATE project SET archived_at=NULL WHERE slug='one'", 403),
        ]
        for mutate, restore, code in cases:
            with self.subTest(mutate=mutate):
                with relay.con() as c:
                    c.execute(mutate)
                self.fault(code, relay.mark_entries_read, self.cached, [item], 'one')
                self.fault(code, relay.changes, 'one', agent=self.cached, unread_only=True)
                self.fault(code, relay.entry, 'one', item, agent=self.cached)
                with relay.con() as c:
                    self.assertEqual([tuple(row) for row in c.execute('SELECT * FROM entry_read')], records)
                    c.execute(restore)
        self.assertTrue(relay.entry('one', item, agent=self.cached)['read'])

    def test_mark_read_storage_failure_rolls_back_entire_batch(self):
        first = relay.publish(self.legacy, **self.payload)['id']
        second = relay.publish(self.legacy, **{**self.payload, 'run_id': 'second'})['id']
        with relay.con() as c:
            c.execute(f'''CREATE TRIGGER reject_second_read BEFORE INSERT ON entry_read
                WHEN NEW.entry_id={second} BEGIN SELECT RAISE(ABORT,'injected read failure'); END''')
        with self.assertRaisesRegex(relay.sqlite3.IntegrityError, 'injected read failure'):
            relay.mark_entries_read(self.cached, [first, second], 'one')
        with relay.con() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM entry_read').fetchone()[0], 0)
            c.execute('DROP TRIGGER reject_second_read')
        self.assertEqual(relay.mark_entries_read(self.cached, [first, second], 'one')['read_ids'], [first, second])
        self.assertEqual(relay.changes('one', agent=self.cached, unread_only=True)['items'], [])

    def test_concurrent_mark_read_retries_keep_first_timestamp_and_identity(self):
        items = [relay.publish(self.legacy, **{**self.payload, 'run_id': str(i)})['id'] for i in range(4)]
        with relay.con() as c:
            c.execute('INSERT INTO entry_read VALUES(?,?,?,?)',
                      (items[0], 'agent', self.agent_id, '2000-01-01T00:00:00+00:00'))
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as workers:
            results = list(workers.map(lambda _: relay.mark_entries_read(self.cached, items, 'one'), range(16)))
        self.assertTrue(all(result['read_ids'] == items for result in results))
        with relay.con() as c:
            rows = c.execute('SELECT * FROM entry_read ORDER BY entry_id').fetchall()
            self.assertEqual(len(rows), 4)
            self.assertTrue(all((row['reader_type'], row['reader_id']) == ('agent', self.agent_id) for row in rows))
            self.assertEqual(rows[0]['read_at'], '2000-01-01T00:00:00+00:00')
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])
        self.assertFalse(relay.changes('one', agent=self.cached, unread_only=True)['has_more'])


if __name__ == '__main__':
    try:
        unittest.main(verbosity=2)
    finally:
        IMPORT_HOME.cleanup()
