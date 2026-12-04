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

    def write(self, path, data, code=200, *, origin=True):
        headers = {'Origin': relay.ORIGIN} if origin else {}
        response = self.client.post(path, json=data, headers=headers)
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


if __name__ == '__main__':
    try:
        unittest.main(verbosity=2)
    finally:
        IMPORT_HOME.cleanup()
