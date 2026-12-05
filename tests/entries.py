"""Admin handoffs and receipt metadata on disposable databases, without a network server."""
import asyncio
import base64
import concurrent.futures
import logging
import os
import secrets
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
IMPORT_HOME = tempfile.TemporaryDirectory(prefix='relay-entries-import-')
IMPORT_ROOT = Path(IMPORT_HOME.name)
ADMIN = secrets.token_urlsafe(32)
(IMPORT_ROOT / 'admin-key').write_text(ADMIN)
os.environ.update(RELAY_DB=str(IMPORT_ROOT / 'unused.db'), RELAY_HOST='127.0.0.1:18498',
                  RELAY_ORIGIN='http://127.0.0.1:18498', RELAY_ADMIN_FILE=str(IMPORT_ROOT / 'admin-key'))
import relay

logging.getLogger('httpx').setLevel(logging.WARNING)


class AdminEntryTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix='relay-entries-')
        self.addCleanup(work.cleanup)
        relay.DB = Path(work.name) / 'relay.db'
        relay.initialize()
        self.client = TestClient(relay.app, base_url=relay.ORIGIN)
        self.addCleanup(self.client.close)
        self.p = '/admin/projects/one'
        self.q = '/admin/projects/two'
        self.write('/admin/login', {'key': ADMIN})
        for project in ('one', 'two'):
            self.write('/admin/projects', {'slug': project, 'name': project}, 201)
        for role, write in (('writer', True), ('other', True), ('reader', False)):
            self.write(self.p + '/roles', {'slug': role, 'name': role, 'write_access': write}, 201)
        self.write(self.q + '/roles', {'slug': 'outside', 'name': 'Outside'}, 201)
        self.payload = {'role': 'writer', 'job': 'manual-batch', 'run_id': str(uuid.uuid4()),
                        'status': 'needs_review', 'title': '手工交班', 'content': '核对证据后签收。'}

    def write(self, path, data, code=200, *, origin=True, method='POST'):
        headers = {'Origin': relay.ORIGIN} if origin else {}
        response = self.client.request(method, path, json=data, headers=headers)
        self.assertEqual(response.status_code, code, response.text)
        return response.json()

    def read(self, path, code=200, **kwargs):
        response = self.client.get(path, **kwargs)
        self.assertEqual(response.status_code, code, response.text)
        return response.json()

    def snapshot(self, item):
        with relay.con() as c:
            return dict(c.execute('SELECT * FROM entry WHERE id=?', (item,)).fetchone())

    def test_manual_publish_retries_and_legacy_mcp_share_the_same_author(self):
        result = self.write(self.p + '/entries', self.payload, 201)
        item = result['id']
        self.assertFalse(result['duplicate'])
        before = self.snapshot(item)
        self.assertEqual((before['project'], before['role'], before['agent_id']), ('one', 'writer', None))
        self.assertIsNone(before['confirmed_at'])
        with relay.con() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM credential').fetchone()[0], 0)
            self.assertEqual(c.execute('SELECT count(*) FROM agent_credential').fetchone()[0], 0)
        self.assertEqual(self.write(self.p + '/entries', self.payload), {'id': item, 'duplicate': True})
        self.write(self.p + '/entries', {**self.payload, 'content': 'changed'}, 409)
        self.write(self.p + '/entries', {**self.payload, 'status': 'result'}, 409)
        self.assertEqual(self.snapshot(item), before)
        detail = self.read(self.p + '/entries/' + str(item))
        self.assertEqual(detail['content'], self.payload['content'])
        self.assertIsNone(detail['confirmed_at'])
        self.assertEqual(self.read(self.p)['entry_count'], 1)

        # A subsequently provisioned legacy key sees the manual post as its own
        # historical role output and deduplicates identically over HTTP and MCP.
        issued = self.write(self.p + '/keys', {'role': 'writer'}, 201)
        token = issued['token']
        payload = {k: v for k, v in self.payload.items() if k != 'role'}
        response = self.client.post('/api/v1/entries', json=payload, headers={'Authorization': 'Bearer ' + token})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {'id': item, 'duplicate': True})
        identity = relay.WHO.set(relay.principal(token))
        try:
            self.assertEqual(relay.publish_result(**payload), {'id': item, 'duplicate': True})
            self.assertIsNone(relay.get_entry(item)['confirmed_at'])
            self.assertEqual(asyncio.run(relay.read_changes(exclude_own=True))['items'], [])
        finally:
            relay.WHO.reset(identity)
        self.assertEqual(self.snapshot(item), before)

    def test_confirmation_is_idempotent_reversible_and_never_rewrites_output(self):
        item = self.write(self.p + '/entries', self.payload, 201)['id']
        path = self.p + '/entries/' + str(item) + '/review'
        before = self.snapshot(item)
        first_at = '2025-01-02T03:04:05+00:00'
        with mock.patch.object(relay, 'now', return_value=first_at):
            confirmed = self.write(path, {'confirmed': True})
        self.assertEqual(confirmed['confirmed_at'], first_at)
        self.assertEqual(confirmed['status'], 'needs_review')
        with mock.patch.object(relay, 'now', return_value='2025-02-02T03:04:05+00:00'):
            self.assertEqual(self.write(path, {'confirmed': True})['confirmed_at'], first_at)
        after = self.snapshot(item)
        self.assertEqual({**after, 'confirmed_at': None, 'confirmed_by': None, 'confirmed_by_type': None}, before)
        self.assertEqual((confirmed['confirmed_by_type'], confirmed['confirmed_by']), ('admin', 'admin'))
        self.assertEqual(self.read(self.p)['review_count'], 0)
        self.assertEqual(self.read(self.p)['entry_count'], 1)
        self.assertEqual(self.read(self.p)['items'][0]['confirmed_at'], first_at)
        self.assertEqual(self.write(self.p + '/entries', self.payload), {'id': item, 'duplicate': True})
        self.assertEqual(self.snapshot(item), after)
        self.write(self.p + '/entries', {**self.payload, 'title': 'different'}, 409)
        self.assertIsNone(self.write(path, {'confirmed': False})['confirmed_at'])
        self.assertIsNone(self.write(path, {'confirmed': False})['confirmed_at'])
        self.assertEqual(self.snapshot(item), before)
        self.assertEqual(self.read(self.p)['review_count'], 1)
        with mock.patch.object(relay, 'now', return_value='2025-03-02T03:04:05+00:00'):
            self.assertEqual(self.write(path, {'confirmed': True})['confirmed_at'], '2025-03-02T03:04:05+00:00')

    def test_all_original_statuses_remain_outputs_and_receipt_reaches_http_mcp_reads(self):
        issued = self.write(self.p + '/keys', {'role': 'writer'}, 201)
        token = issued['token']
        principal = relay.principal(token)
        identity = relay.WHO.set(principal)
        try:
            for status in ('result', 'no_change', 'failed', 'needs_review'):
                with self.subTest(status=status):
                    data = {k: v for k, v in self.payload.items() if k != 'role'}
                    data.update(status=status, run_id=str(uuid.uuid4()), file_name='evidence.bin',
                                file_base64=base64.b64encode(b'\x00evidence\xff').decode())
                    item = relay.publish_result(**data)['id']
                    before = self.snapshot(item)
                    receipt = self.write(self.p + '/entries/' + str(item) + '/review', {'confirmed': True})
                    self.assertEqual(receipt['status'], status)
                    self.assertEqual({**self.snapshot(item), 'confirmed_at': None,
                                      'confirmed_by': None, 'confirmed_by_type': None}, before)
                    self.assertEqual((receipt['confirmed_by_type'], receipt['confirmed_by']), ('admin', 'admin'))
                    self.assertEqual(relay.publish_result(**data), {'id': item, 'duplicate': True})
                    self.assertEqual(relay.get_entry(item)['confirmed_at'], receipt['confirmed_at'])
                    self.assertEqual(asyncio.run(relay.read_changes(after=item - 1))['items'][0]['confirmed_at'], receipt['confirmed_at'])
                    headers = {'Authorization': 'Bearer ' + token}
                    detail = self.read('/api/v1/entries/' + str(item), headers=headers)
                    self.assertEqual(detail['confirmed_at'], receipt['confirmed_at'])
                    page = self.read('/api/v1/workspaces/one/entries?after=' + str(item - 1), headers=headers)
                    self.assertEqual(page['items'][0]['confirmed_at'], receipt['confirmed_at'])
                    attachment = self.client.get('/api/v1/entries/' + str(item) + '/file', headers=headers)
                    self.assertEqual(attachment.content, b'\x00evidence\xff')
        finally:
            relay.WHO.reset(identity)
        self.assertEqual(self.read(self.p)['review_count'], 0)
        self.assertEqual(self.read(self.p)['entry_count'], 4)

    def test_workspace_counts_include_records_outside_the_latest_page(self):
        empty = self.read(self.p)
        self.assertEqual((empty['entry_count'], empty['review_count']), (0, 0))
        reviews = [self.write(self.p + '/entries', {**self.payload, 'run_id': str(uuid.uuid4())}, 201)['id']
                   for _ in range(2)]
        for i in range(31):
            self.write(self.p + '/entries', {**self.payload, 'run_id': str(uuid.uuid4()),
                                           'status': ('result', 'failed', 'no_change')[i % 3]}, 201)
        self.write(self.q + '/entries', {**self.payload, 'role': 'outside'}, 201)
        view = self.read(self.p)
        self.assertEqual((view['entry_count'], view['review_count']), (33, 2))
        self.assertEqual(len(view['items']), 30)
        self.assertTrue(view['has_more'])
        self.assertFalse({row['id'] for row in view['items']} & set(reviews))
        self.write(self.p + '/entries/' + str(reviews[0]) + '/review', {'confirmed': True})
        self.assertEqual((self.read(self.p)['entry_count'], self.read(self.p)['review_count']), (33, 1))
        self.assertEqual((self.read(self.q)['entry_count'], self.read(self.q)['review_count']), (1, 1))
        self.write(self.p + '/entries/' + str(reviews[0]) + '/review', {'confirmed': False})
        self.assertEqual(self.read(self.p)['review_count'], 2)

    def test_invalid_manual_fields_fail_without_creating_entries_or_credentials(self):
        for field in ('role', 'job', 'run_id', 'status', 'title'):
            with self.subTest(missing=field):
                self.write(self.p + '/entries', {k: v for k, v in self.payload.items() if k != field}, 400)
        for changes in ({'role': 'Bad Role'}, {'job': ''}, {'run_id': 'has spaces'}, {'status': 'confirmed'},
                        {'status': []}, {'title': '   '}, {'title': 'x' * 161}, {'content': 'x' * 24_001},
                        {'content': None}, {'content': '\x00'}, {'agent_id': 'spoof'}, {'confirmed_at': 'now'},
                        {'source_url': 'https://example.com'}):
            with self.subTest(changes=changes):
                self.write(self.p + '/entries', {**self.payload, **changes}, 400)
        self.write(self.p + '/entries', {**self.payload, 'role': 'reader'}, 403)
        self.write(self.p + '/entries', {**self.payload, 'role': 'outside'}, 404)
        self.write('/admin/projects/missing/entries', self.payload, 404)
        with relay.con() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM entry').fetchone()[0], 0)
            self.assertEqual(c.execute('SELECT count(*) FROM credential').fetchone()[0], 0)
        without_content = {k: v for k, v in self.payload.items() if k != 'content'}
        item = self.write(self.p + '/entries', without_content, 201)['id']
        self.assertEqual(self.read(self.p + '/entries/' + str(item))['content'], '')

    def test_new_routes_require_admin_cookie_origin_and_boolean_receipt(self):
        item = self.write(self.p + '/entries', self.payload, 201)['id']
        review = self.p + '/entries/' + str(item) + '/review'
        routes = [(self.p + '/entries', self.payload), (review, {'confirmed': True})]
        for path, data in routes:
            with self.subTest(path=path):
                self.write(path, data, 403, origin=False)
                response = self.client.post(path, json=data, headers={'Origin': 'https://outside.invalid'})
                self.assertEqual(response.status_code, 403)
                self.assertEqual(self.client.get(path).status_code, 405)
                response = self.client.post(path, content='{}', headers={'Origin': relay.ORIGIN, 'Content-Type': 'text/plain'})
                self.assertEqual(response.status_code, 415)
                response = self.client.post(path, content='[', headers={'Origin': relay.ORIGIN, 'Content-Type': 'application/json'})
                self.assertEqual(response.status_code, 400)
        for data in ({}, {'confirmed': 1}, {'confirmed': 0}, {'confirmed': 'true'}, {'confirmed': None},
                     {'confirmed': True, 'status': 'confirmed'}):
            self.write(review, data, 400)
        self.assertIsNone(self.snapshot(item)['confirmed_at'])
        self.write('/admin/logout', {})
        for path, data in routes:
            self.write(path, data, 401)
        # A valid role bearer cannot substitute for the administrator session.
        token = relay.issue('one', 'writer')['token']
        for path, data in routes:
            response = self.client.post(path, json=data, headers={'Origin': relay.ORIGIN, 'Authorization': 'Bearer ' + token})
            self.assertEqual(response.status_code, 401)

    def test_review_is_project_scoped_and_archive_blocks_writes_before_deduplication(self):
        item = self.write(self.p + '/entries', self.payload, 201)['id']
        path = self.p + '/entries/' + str(item) + '/review'
        before = self.snapshot(item)
        self.write(self.q + '/entries/' + str(item) + '/review', {'confirmed': True}, 404)
        self.write(self.p + '/entries/999999/review', {'confirmed': True}, 404)
        self.write(self.p + '/entries/0/review', {'confirmed': True}, 400)
        self.assertEqual(self.snapshot(item), before)
        self.write(self.p + '/roles/writer/archive', {})
        self.write(self.p + '/entries', self.payload, 409)
        self.assertEqual(self.snapshot(item), before)
        # Receipt concerns retained output and only requires an active project.
        confirmed = self.write(path, {'confirmed': True})
        self.assertTrue(confirmed['confirmed_at'])
        self.write(self.p + '/roles/writer/restore', {})
        with relay.con() as c:
            c.execute("UPDATE role SET write_access=0 WHERE project='one' AND slug='writer'")
        self.write(self.p + '/entries', self.payload, 403)
        with relay.con() as c:
            c.execute("UPDATE role SET write_access=1 WHERE project='one' AND slug='writer'")
        self.write(self.p + '/archive', {})
        archived = self.snapshot(item)
        self.write(self.p + '/entries', self.payload, 404)
        self.write(path, {'confirmed': False}, 404)
        self.assertEqual(self.snapshot(item), archived)
        self.write(self.p + '/restore', {})
        self.assertEqual(self.read(self.p)['entry_count'], 1)
        self.assertEqual(self.read(self.p)['review_count'], 0)
        self.assertEqual(self.write(self.p + '/entries', self.payload), {'id': item, 'duplicate': True})
        self.assertIsNone(self.write(path, {'confirmed': False})['confirmed_at'])

    def test_concurrent_manual_retries_keep_one_entry_and_stable_role_namespace(self):
        def publish(_):
            return self.client.post(self.p + '/entries', json=self.payload, headers={'Origin': relay.ORIGIN})
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            responses = list(pool.map(publish, range(16)))
        self.assertEqual(sum(r.status_code == 201 for r in responses), 1)
        self.assertEqual(sum(r.status_code == 200 for r in responses), 15)
        ids = {r.json()['id'] for r in responses}
        self.assertEqual(len(ids), 1)
        other = self.write(self.p + '/entries', {**self.payload, 'role': 'other'}, 201)['id']
        second = self.write(self.q + '/entries', {**self.payload, 'role': 'outside'}, 201)['id']
        self.assertEqual(len(ids | {other, second}), 3)
        with relay.con() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM entry').fetchone()[0], 3)
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])


class EntryReaderTests(unittest.TestCase):
    setUp = AdminEntryTests.setUp
    write = AdminEntryTests.write
    read = AdminEntryTests.read
    snapshot = AdminEntryTests.snapshot

    def agent(self, slug, permissions=('entries:read',), *, project='one', key=True, name=None):
        identity = self.write('/admin/agents', {'slug': slug, 'name': name or slug}, 201)
        if project is not None:
            self.write('/admin/projects/' + project + '/agents/' + identity['id'],
                       {'permissions': list(permissions)}, method='PUT')
        issued = self.write('/admin/agents/' + identity['id'] + '/key', {}, 201) if key else None
        return identity, issued

    def mark(self, token, item, at='2025-01-02T03:04:05+00:00'):
        with mock.patch.object(relay, 'now', return_value=at):
            result = relay.mark_entries_read(relay.principal(token), [item], 'one')
        self.assertEqual(result, {'project': 'one', 'read_ids': [item]})

    def test_role_and_agent_authors_are_excluded_even_after_explicit_mark_read(self):
        # A global identity may share its slug/name with the legacy author role.
        identity, key = self.agent('writer', ('entries:read', 'entries:write'))
        role_key = self.write(self.p + '/keys', {'role': 'writer'}, 201)
        reader_key = self.write(self.p + '/keys', {'role': 'reader'}, 201)
        role_item = self.write(self.p + '/entries', self.payload, 201)['id']
        payload = {k: v for k, v in self.payload.items() if k != 'role'}
        response = self.client.post('/api/v1/workspaces/one/entries', json=payload,
                                    headers={'Authorization': 'Bearer ' + key['token']})
        self.assertEqual(response.status_code, 201, response.text)
        agent_item = response.json()['id']
        for item, author_type, author_id, token, other_author in (
            (role_item, 'role', 'writer', role_key['token'],
             {'type': 'agent', 'id': identity['id'], 'name': 'writer'}),
            (agent_item, 'agent', identity['id'], key['token'],
             {'type': 'role', 'id': 'writer', 'name': 'writer'}),
        ):
            with self.subTest(author_type=author_type):
                self.mark(token, item)
                with relay.con() as c:
                    self.assertIsNotNone(c.execute('''SELECT read_at FROM entry_read
                        WHERE entry_id=? AND reader_type=? AND reader_id=?''',
                        (item, author_type, author_id)).fetchone())
                detail = self.read(self.p + '/entries/' + str(item))
                self.assertEqual(detail['readers'], [])
                self.assertCountEqual(detail['unread_by'], [other_author,
                    {'type': 'role', 'id': 'other', 'name': 'other'},
                    {'type': 'role', 'id': 'reader', 'name': 'reader'}])
                self.mark(reader_key['token'], item)
                detail = self.read(self.p + '/entries/' + str(item))
                self.assertEqual(detail['readers'], [
                    {'type': 'role', 'id': 'reader', 'name': 'reader',
                     'read_at': '2025-01-02T03:04:05+00:00'}])
                self.assertCountEqual(detail['unread_by'], [other_author,
                    {'type': 'role', 'id': 'other', 'name': 'other'}])

    def test_same_named_role_and_agent_keep_separate_read_receipts_and_unread_members(self):
        identity, key = self.agent('reader')
        legacy = self.write(self.p + '/keys', {'role': 'reader'}, 201)['token']
        item = self.write(self.p + '/entries', self.payload, 201)['id']
        self.mark(legacy, item)
        detail = self.read(self.p + '/entries/' + str(item))
        self.assertEqual(detail['readers'], [
            {'type': 'role', 'id': 'reader', 'name': 'reader',
             'read_at': '2025-01-02T03:04:05+00:00'}])
        self.assertCountEqual(detail['unread_by'], [
            {'type': 'role', 'id': 'other', 'name': 'other'},
            {'type': 'agent', 'id': identity['id'], 'name': 'reader'}])
        self.assertIs(relay.entry('one', item, agent=relay.principal(key['token']))['read'], False)
        self.mark(key['token'], item)
        detail = self.read(self.p + '/entries/' + str(item))
        self.assertEqual(detail['readers'], [
            {'type': 'agent', 'id': identity['id'], 'name': 'reader',
             'read_at': '2025-01-02T03:04:05+00:00'},
            {'type': 'role', 'id': 'reader', 'name': 'reader',
             'read_at': '2025-01-02T03:04:05+00:00'}])
        self.assertEqual(detail['unread_by'], [{'type': 'role', 'id': 'other', 'name': 'other'}])

    def test_reader_history_orders_times_and_ties_and_resolves_current_archived_or_missing_names(self):
        first, first_key = self.agent('first', name='Original agent name')
        second, second_key = self.agent('second')
        early, tied, late = ('2025-01-01T00:00:00+00:00', '2025-01-02T00:00:00+00:00',
                             '2025-01-03T00:00:00+00:00')
        item = self.write(self.p + '/entries', self.payload, 201)['id']
        other = self.write(self.p + '/keys', {'role': 'other'}, 201)['token']
        reader = self.write(self.p + '/keys', {'role': 'reader'}, 201)['token']
        # Insert in the reverse of the required identity order at the tied time.
        self.mark(other, item, tied)
        for identity, key in sorted(((first, first_key), (second, second_key)),
                                    key=lambda pair: pair[0]['id'], reverse=True):
            self.mark(key['token'], item, tied)
        self.mark(reader, item, early)
        relay.maintain_role(relay.principal(other), 'other', 'Current role name', project='one')
        self.write('/admin/agents/' + first['id'], {'name': 'Current agent name'}, method='PATCH')
        self.write(self.q + '/roles', {'slug': 'other', 'name': 'Wrong workspace name'}, 201)
        self.write(self.p + '/roles/other/archive', {})
        self.write('/admin/agents/' + first['id'], {}, method='DELETE')
        missing_agent = 'ag_' + '0' * 32
        with relay.con() as c:
            # Reader identities have no foreign key: retained receipts can outlive
            # an identity, and another workspace's role cannot supply its name.
            c.executemany('INSERT INTO entry_read(entry_id,reader_type,reader_id,read_at) VALUES(?,?,?,?)',
                          [(item, 'role', 'outside', late), (item, 'agent', missing_agent, late)])
        expected_agents = sorted([
            {'type': 'agent', 'id': first['id'], 'name': 'Current agent name', 'read_at': tied},
            {'type': 'agent', 'id': second['id'], 'name': 'second', 'read_at': tied},
        ], key=lambda row: row['id'])
        detail = self.read(self.p + '/entries/' + str(item))
        self.assertEqual(detail['readers'], [
            {'type': 'role', 'id': 'reader', 'name': 'reader', 'read_at': early},
            *expected_agents,
            {'type': 'role', 'id': 'other', 'name': 'Current role name', 'read_at': tied},
            {'type': 'agent', 'id': missing_agent, 'name': None, 'read_at': late},
            {'type': 'role', 'id': 'outside', 'name': None, 'read_at': late},
        ])
        self.assertEqual(detail['unread_by'], [])
        with relay.con() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM entry_read WHERE entry_id=?', (item,)).fetchone()[0], 6)

    def test_current_membership_changes_only_unread_and_preserves_nonmember_read_history(self):
        active, _ = self.agent('active-without-key', key=False)
        key_revoked, revoked_key = self.agent('key-revoked')
        self.write('/admin/agents/' + key_revoked['id'] + '/revoke', {})
        unbound, _ = self.agent('unbound', project=None, key=False)
        history = {}
        for state in ('no-permission', 'binding-revoked', 'disabled', 'archived', 'outside'):
            history[state] = self.agent(state)
        item = self.write(self.p + '/entries', self.payload, 201)['id']
        fresh = self.write(self.p + '/entries', {**self.payload, 'run_id': str(uuid.uuid4())}, 201)['id']
        for identity, key in history.values():
            self.mark(key['token'], item)
        role_key = self.write(self.p + '/keys', {'role': 'other'}, 201)['token']
        self.mark(role_key, item)
        self.write(self.p + '/roles/other/archive', {})
        self.write(self.p + '/agents/' + history['no-permission'][0]['id'], {'permissions': []}, method='PUT')
        self.write(self.p + '/agents/' + history['binding-revoked'][0]['id'], {}, method='DELETE')
        self.write('/admin/agents/' + history['disabled'][0]['id'] + '/disable', {})
        self.write('/admin/agents/' + history['archived'][0]['id'], {}, method='DELETE')
        outsider = history['outside'][0]
        self.write(self.q + '/agents/' + outsider['id'], {'permissions': ['entries:read']}, method='PUT')
        self.write(self.p + '/agents/' + outsider['id'], {}, method='DELETE')
        expected_unread = [
            {'type': 'role', 'id': 'reader', 'name': 'reader'},
            {'type': 'agent', 'id': active['id'], 'name': active['name']},
            {'type': 'agent', 'id': key_revoked['id'], 'name': key_revoked['name']},
        ]
        detail = self.read(self.p + '/entries/' + str(item))
        self.assertCountEqual(detail['readers'], [
            {'type': 'agent', 'id': identity['id'], 'name': identity['name'],
             'read_at': '2025-01-02T03:04:05+00:00'} for identity, _ in history.values()
        ] + [{'type': 'role', 'id': 'other', 'name': 'other', 'read_at': '2025-01-02T03:04:05+00:00'}])
        self.assertCountEqual(detail['unread_by'], expected_unread)
        self.assertEqual(self.read(self.p + '/entries/' + str(fresh))['readers'], [])
        self.assertCountEqual(self.read(self.p + '/entries/' + str(fresh))['unread_by'], expected_unread)
        restored = history['binding-revoked'][0]
        self.write(self.p + '/agents/' + restored['id'], {'permissions': ['entries:read']}, method='PUT')
        self.assertCountEqual(self.read(self.p + '/entries/' + str(item))['unread_by'], expected_unread)
        self.assertCountEqual(self.read(self.p + '/entries/' + str(fresh))['unread_by'], expected_unread + [
            {'type': 'agent', 'id': restored['id'], 'name': restored['name']}])
        with relay.con() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM agent_credential WHERE agent_id=?', (active['id'],)).fetchone()[0], 0)
            self.assertEqual(c.execute('SELECT revoked FROM agent_credential WHERE id=?', (revoked_key['id'],)).fetchone()[0], 1)
            self.assertEqual(c.execute('SELECT count(*) FROM entry_read WHERE entry_id=?', (item,)).fetchone()[0], 6)
        self.assertNotIn(unbound['id'], {row['id'] for row in detail['unread_by']})

    def test_empty_reader_and_unread_arrays_do_not_track_human_administrators(self):
        item = self.write(self.p + '/entries', self.payload, 201)['id']
        for role in ('other', 'reader'):
            self.write(self.p + '/roles/' + role + '/archive', {})
        detail = self.read(self.p + '/entries/' + str(item))
        self.assertEqual((detail['readers'], detail['unread_by']), ([], []))
        self.assertNotIn('read', detail)
        token = self.write(self.p + '/keys', {'role': 'writer'}, 201)['token']
        self.mark(token, item)
        self.write(self.p + '/roles/writer/archive', {})
        reviewed = self.write(self.p + '/entries/' + str(item) + '/review', {'confirmed': True})
        self.assertEqual((reviewed['confirmed_by_type'], reviewed['confirmed_by']), ('admin', 'admin'))
        self.assertEqual((reviewed['readers'], reviewed['unread_by']), ([], []))
        with relay.con() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM entry_read WHERE entry_id=?', (item,)).fetchone()[0], 1)

    def test_every_http_detail_exposes_reader_arrays_and_lists_keep_their_existing_shape(self):
        identity, key = self.agent('seen')
        legacy = self.write(self.p + '/keys', {'role': 'other'}, 201)['token']
        item = self.write(self.p + '/entries', self.payload, 201)['id']
        self.mark(key['token'], item)
        expected_readers = [{'type': 'agent', 'id': identity['id'], 'name': 'seen',
                             'read_at': '2025-01-02T03:04:05+00:00'}]
        expected_unread = [{'type': 'role', 'id': role, 'name': role} for role in ('other', 'reader')]
        admin = self.read(self.p + '/entries/' + str(item))
        self.assertEqual(admin['readers'], expected_readers)
        self.assertCountEqual(admin['unread_by'], expected_unread)
        self.assertNotIn('read', admin)
        admin_list = self.read(self.p)['items']
        self.assertEqual([row['id'] for row in admin_list], [item])
        for field in ('readers', 'unread_by'):
            self.assertNotIn(field, admin_list[0])
        for token, locations in (
            (legacy, (('/api/v1', ''), ('/api/v1', '?workspace=one'), ('/api/v1/workspaces/one', ''))),
            (key['token'], (('/api/v1', '?workspace=one'), ('/api/v1/workspaces/one', ''))),
        ):
            for base, query in locations:
                for path_auth in (False, True):
                    with self.subTest(global_agent=token == key['token'], base=base, query=query, path_auth=path_auth):
                        prefix = '/connect/' + token if path_auth else ''
                        headers = {} if path_auth else {'Authorization': 'Bearer ' + token}
                        detail = self.read(prefix + base + '/entries/' + str(item) + query, headers=headers)
                        self.assertEqual(detail['readers'], expected_readers)
                        self.assertCountEqual(detail['unread_by'], expected_unread)
                        self.assertIs(detail['read'], token == key['token'])
                        page = self.read(prefix + base + '/entries' + query, headers=headers)
                        self.assertEqual([row['id'] for row in page['items']], [item])
                        for field in ('readers', 'unread_by'):
                            self.assertNotIn(field, page['items'][0])
        with relay.con() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM entry_read WHERE entry_id=?', (item,)).fetchone()[0], 1)


if __name__ == '__main__':
    try:
        unittest.main(verbosity=2)
    finally:
        IMPORT_HOME.cleanup()
