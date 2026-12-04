"""Task/assignee and member isolation regression tests using only temporary SQLite databases."""
import asyncio
import hashlib
import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

import access as access_fixtures
import entries as fixtures

relay = fixtures.relay


class TaskTests(unittest.TestCase):
    setUp = fixtures.AdminEntryTests.setUp
    read = fixtures.AdminEntryTests.read
    snapshot = fixtures.AdminEntryTests.snapshot
    write = access_fixtures.AccessTests.write
    issue_agent = access_fixtures.AccessTests.issue_agent

    def test_default_output_keeps_legacy_checksum_and_explicit_null_retry(self):
        item = self.write(self.p + '/entries', self.payload, 201)['id']
        old_checksum = hashlib.sha256(json.dumps(
            [self.payload['status'], self.payload['title'], self.payload['content'], None, [], None, None],
            ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        original = self.snapshot(item)
        self.assertEqual(original['checksum'], old_checksum)
        self.assertEqual((original['kind'], original['assignee_type'], original['assignee_id']), ('output', None, None))
        self.assertEqual(self.write(self.p + '/entries', {**self.payload, 'kind': 'output', 'assignee_type': None, 'assignee_id': None}),
                         {'id': item, 'duplicate': True})
        self.write(self.p + '/entries', {**self.payload, 'kind': 'task'}, 409)
        self.write(self.p + '/entries', {**self.payload, 'assignee_type': 'role', 'assignee_id': 'reader'}, 409)
        self.assertEqual(self.snapshot(item), original)
        detail = self.read(self.p + '/entries/' + str(item))
        self.assertIsNone(detail['assignee_name'])
        self.assertEqual(detail['status'], 'needs_review')

    def test_task_and_assigned_output_keep_author_independent_and_reach_all_read_paths(self):
        identity, issued = self.issue_agent(permissions=['entries:read', 'entries:write'])
        legacy = self.write(self.p + '/keys', {'role': 'writer'}, 201)['token']
        payload = {**self.payload, 'kind': 'task', 'assignee_type': 'agent', 'assignee_id': identity['id']}
        item = self.write(self.p + '/entries', payload, 201)['id']
        row = self.snapshot(item)
        self.assertEqual((row['role'], row['agent_id']), ('writer', None))
        self.assertEqual(row['kind'], 'task')
        self.assertEqual(row['assignee_id'], identity['id'])
        self.assertNotEqual(row['checksum'], relay.entry_payload(**{k: v for k, v in self.payload.items() if k != 'role'})['checksum'])
        self.assertEqual(self.write(self.p + '/entries', payload), {'id': item, 'duplicate': True})
        self.write(self.p + '/entries', {**payload, 'assignee_id': 'ag_' + 'f' * 32}, 409)
        receipt = self.write(self.p + '/entries/' + str(item) + '/review', {'confirmed': True})
        self.assertEqual(receipt['status'], 'needs_review')
        self.assertEqual(receipt['kind'], 'task')
        self.assertEqual(receipt['assignee_name'], identity['name'])
        self.assertEqual({**self.snapshot(item), 'confirmed_at': None,
                          'confirmed_by': None, 'confirmed_by_type': None}, row)
        self.assertEqual((receipt['confirmed_by_type'], receipt['confirmed_by']), ('admin', 'admin'))
        for path, token in ((self.p + '/entries/' + str(item), None),
                            ('/api/v1/entries/' + str(item), legacy),
                            ('/api/v1/workspaces/one/entries/' + str(item), issued['token']),
                            ('/connect/' + issued['token'] + '/api/v1/workspaces/one/entries/' + str(item), None)):
            with self.subTest(path=path.replace(issued['token'], '<token>')):
                value = self.read(path, headers={'Authorization': 'Bearer ' + token} if token else {})
                self.assertEqual((value['kind'], value['assignee_type'], value['assignee_id'], value['assignee_name']),
                                 ('task', 'agent', identity['id'], identity['name']))
        self.assertEqual(self.read(self.p)['items'][0]['assignee_name'], identity['name'])
        context = relay.WHO.set(relay.principal(issued['token']))
        try:
            members = relay.list_members(workspace='one')['members']
            self.assertIn(identity['id'], [m['id'] for m in members])
            self.assertEqual(relay.get_entry(item, workspace='one')['assignee_name'], identity['name'])
            self.assertEqual(asyncio.run(relay.read_changes(workspace='one'))['items'][0]['kind'], 'task')
            output = {k: v for k, v in self.payload.items() if k != 'role'}
            output.update(run_id=str(uuid.uuid4()), kind='output', assignee_type='role', assignee_id='reader')
            second = relay.publish_result(**output, workspace='one')['id']
            self.assertEqual(relay.get_entry(second, workspace='one')['assignee_name'], 'reader')
            self.assertEqual(self.snapshot(second)['agent_id'], identity['id'])
        finally:
            relay.WHO.reset(context)
        with relay.con() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM credential').fetchone()[0], 1)
            self.assertEqual(c.execute('SELECT count(*) FROM agent_credential').fetchone()[0], 1)

    def test_members_exclude_archived_disabled_revoked_unreadable_and_outside_bindings(self):
        readable, key = self.issue_agent('readable', ['entries:read'])
        writable, _ = self.issue_agent('writable', ['entries:read', 'entries:write'])
        empty, _ = self.issue_agent('empty', [])
        disabled, _ = self.issue_agent('disabled', ['entries:read'])
        revoked, _ = self.issue_agent('revoked', ['entries:read'])
        outside, _ = self.issue_agent('outside', ['entries:read'], 'two')
        no_key = self.write('/admin/agents', {'slug': 'no-key', 'name': 'Assignable without credentials'}, 201)
        self.write(self.p + '/agents/' + no_key['id'], {'permissions': ['entries:read']}, method='PUT')
        self.write('/admin/agents/' + disabled['id'] + '/disable', {})
        self.write(self.p + '/agents/' + revoked['id'], {}, method='DELETE')
        self.write(self.p + '/roles/other/archive', {})
        expected = {('role', 'writer'), ('role', 'reader'), ('agent', readable['id']), ('agent', writable['id']), ('agent', no_key['id'])}
        admin = self.read(self.p + '/members')
        self.assertEqual(admin['project'], 'one')
        self.assertEqual({(m['type'], m['id']) for m in admin['members']}, expected)
        for member in admin['members']:
            self.assertTrue(member['read_access'])
            self.assertIn('entries:read', member['permissions'])
            self.assertEqual(member['write_access'], 'entries:write' in member['permissions'])
            self.assertTrue(member['name'])
            self.assertTrue(member['slug'])
        encoded = json.dumps(admin)
        for text in ('digest', 'token', empty['id'], disabled['id'], revoked['id'], outside['id']):
            self.assertNotIn(text, encoded)
        legacy = self.write(self.p + '/keys', {'role': 'reader'}, 201)['token']
        for path, token in (('/api/v1/members', legacy), ('/api/v1/workspaces/one/members', legacy),
                            ('/api/v1/members?workspace=one', key['token']), ('/api/v1/workspaces/one/members', key['token'])):
            self.assertEqual(self.read(path, headers={'Authorization': 'Bearer ' + token}), admin)
        self.read('/api/v1/members', 400, headers={'Authorization': 'Bearer ' + key['token']})
        self.read('/api/v1/members?workspace=two', 403, headers={'Authorization': 'Bearer ' + key['token']})
        self.read('/api/v1/workspaces/two/members', 403, headers={'Authorization': 'Bearer ' + legacy})
        context = relay.WHO.set(relay.principal(legacy))
        try:
            self.assertEqual(relay.list_members(), admin)
            with self.assertRaises(relay.Fault) as failed:
                relay.list_members(workspace='two')
            self.assertEqual(failed.exception.code, 403)
        finally:
            relay.WHO.reset(context)
        payload = {**self.payload, 'kind': 'task', 'assignee_type': 'agent', 'assignee_id': no_key['id']}
        self.write(self.p + '/entries', payload, 201)
        with relay.con() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM agent_credential WHERE agent_id=?', (no_key['id'],)).fetchone()[0], 0)
        self.write(self.p + '/archive', {})
        self.read(self.p + '/members', 404)
        self.read('/api/v1/members?workspace=one', 403, headers={'Authorization': 'Bearer ' + key['token']})

    def test_member_descriptions_and_current_workspace_duties_are_real_and_scoped(self):
        created = self.write(self.p + '/roles', {'slug': 'described', 'name': 'Described', 'description': '负责事实核查'}, 201)
        self.assertEqual(created['description'], '负责事实核查')
        identity = self.write('/admin/agents', {'slug': 'described-agent', 'name': 'Described agent',
                                                'description': '全局简介，仅简介不含其他空间职责'}, 201)
        key = self.write('/admin/agents/' + identity['id'] + '/key', {}, 201)
        for project, duties in (('one', '本空间负责查证'), ('two', 'other-workspace-private-duty')):
            self.write('/admin/projects/' + project + '/agents/' + identity['id'],
                       {'duties': duties, 'permissions': ['entries:read', 'entries:write']}, method='PUT')
        changed = self.write(self.p + '/roles/writer', {'description': '原有角色补充说明'}, method='PATCH')
        self.assertEqual(changed['description'], '原有角色补充说明')
        self.assertEqual(changed['name'], 'writer')
        self.assertEqual(changed['write_access'], 1)
        view = self.read(self.p + '/members')
        role = next(member for member in view['members'] if member['type'] == 'role' and member['id'] == 'described')
        self.assertEqual((role['description'], role['duties']), ('负责事实核查', ''))
        member = next(member for member in view['members'] if member['id'] == identity['id'])
        self.assertEqual((member['description'], member['duties']), (identity['description'], '本空间负责查证'))
        writer = next(member for member in view['members'] if member['type'] == 'role' and member['id'] == 'writer')
        self.assertEqual(writer['description'], '原有角色补充说明')
        self.assertEqual(writer['duties'], '')
        self.assertNotIn('other-workspace-private-duty', json.dumps(view))
        self.assertNotIn(key['token'], json.dumps(view))
        self.assertNotIn('digest', json.dumps(view))
        for role_row in self.read(self.p)['roles']:
            self.assertIn('description', role_row)
        headers = {'Authorization': 'Bearer ' + key['token']}
        self.assertEqual(self.read('/api/v1/workspaces/one/members', headers=headers), view)
        self.assertEqual(self.read('/connect/' + key['token'] + '/api/v1/members?workspace=one'), view)
        ctx = relay.WHO.set(relay.principal(key['token']))
        try:
            self.assertEqual(relay.list_members(workspace='one'), view)
            second = relay.list_members(workspace='two')['members']
            second_member = next(member for member in second if member['id'] == identity['id'])
            self.assertEqual(second_member['description'], identity['description'])
            self.assertEqual(second_member['duties'], 'other-workspace-private-duty')
        finally:
            relay.WHO.reset(ctx)
        self.write(self.p + '/roles/writer', {'description': ''}, method='PATCH')
        self.assertEqual(next(row for row in self.read(self.p)['roles'] if row['slug'] == 'writer')['description'], '')

    def test_role_description_creation_and_patch_validation_and_admin_permissions(self):
        for description in (None, [], 1, 'x' * 1201, '\x00'):
            self.write(self.p + '/roles', {'slug': 'invalid-description', 'name': 'Invalid', 'description': description}, 400)
            self.write(self.p + '/roles/writer', {'description': description}, 400, method='PATCH')
        for path, method, data in ((self.p + '/roles', 'POST', {'slug': 'invalid-description', 'name': 'Invalid', 'description': '\ud800'}),
                                   (self.p + '/roles/writer', 'PATCH', {'description': '\ud800'})):
            response = self.client.request(method, path, content=json.dumps(data),
                                           headers={'Origin': relay.ORIGIN, 'Content-Type': 'application/json'})
            self.assertEqual(response.status_code, 400)
        for data in ({}, {'name': 'changed'}, {'description': 'changed', 'write_access': False},
                     {'description': 'changed', 'slug': 'new'}):
            self.write(self.p + '/roles/writer', data, 400, method='PATCH')
        self.write(self.p + '/roles/writer', {'description': 'x' * 1200}, method='PATCH')
        self.write(self.p + '/roles/writer', {'description': 'missing-origin'}, 403, method='PATCH', origin=False)
        self.write(self.p + '/roles/missing', {'description': ''}, 404, method='PATCH')
        self.write(self.q + '/roles/writer', {'description': ''}, 404, method='PATCH')
        self.write(self.p + '/roles/other/archive', {})
        self.write(self.p + '/roles/other', {'description': ''}, 404, method='PATCH')
        self.write(self.p + '/archive', {})
        self.write(self.p + '/roles/writer', {'description': ''}, 404, method='PATCH')
        self.client.cookies.clear()
        self.write(self.q + '/roles/outside', {'description': ''}, 401, method='PATCH')

    def test_invalid_assignments_are_checked_inside_write_transaction_and_never_partially_saved(self):
        identity, issued = self.issue_agent(permissions=['entries:read'])
        for changes in ({'kind': None}, {'kind': 'event'}, {'kind': []}, {'assignee_type': 'role'},
                        {'assignee_id': 'reader'}, {'assignee_type': 'human', 'assignee_id': 'reader'},
                        {'assignee_type': 'role', 'assignee_id': ''}, {'assignee_type': 'agent', 'assignee_id': 'reader'},
                        {'assignee_type': 'role', 'assignee_id': 'outside'},
                        {'assignee_type': 'agent', 'assignee_id': 'ag_' + 'f' * 32}):
            with self.subTest(changes=changes):
                self.write(self.p + '/entries', {**self.payload, **changes}, 400)
        self.assertEqual(self.read(self.p)['entry_count'], 0)
        real_members = relay.project_members
        observed = []
        def checked_members(c, project):
            observed.append(c.in_transaction)
            return real_members(c, project)
        with mock.patch.object(relay, 'project_members', side_effect=checked_members):
            self.write(self.p + '/entries', {**self.payload, 'assignee_type': 'role', 'assignee_id': 'reader'}, 201)
        self.assertEqual(observed, [True])
        legacy = self.write(self.p + '/keys', {'role': 'writer'}, 201)['token']
        payload = {k: v for k, v in self.payload.items() if k != 'role'}
        payload.update(run_id=str(uuid.uuid4()), kind='task', assignee_type='agent', assignee_id=identity['id'])
        self.write(self.p + '/agents/' + identity['id'], {'permissions': []}, method='PUT')
        response = self.client.post('/api/v1/entries', json=payload, headers={'Authorization': 'Bearer ' + legacy})
        self.assertEqual(response.status_code, 400)
        self.write(self.p + '/roles/reader/archive', {})
        self.write(self.p + '/entries', {**self.payload, 'run_id': str(uuid.uuid4()), 'assignee_type': 'role', 'assignee_id': 'reader'}, 400)
        self.assertEqual(self.read(self.p)['entry_count'], 1)

    def test_historical_assignment_remains_retryable_after_assignee_revoke_disable_or_role_archive(self):
        identity, key = self.issue_agent(permissions=['entries:read'])
        cases = [('agent', identity['id'], lambda: self.write(self.p + '/agents/' + identity['id'], {}, method='DELETE')),
                 ('role', 'reader', lambda: self.write(self.p + '/roles/reader/archive', {}))]
        for assignee_type, assignee_id, deactivate in cases:
            payload = {**self.payload, 'run_id': str(uuid.uuid4()), 'kind': 'task',
                       'assignee_type': assignee_type, 'assignee_id': assignee_id}
            item = self.write(self.p + '/entries', payload, 201)['id']
            before = self.snapshot(item)
            deactivate()
            self.assertEqual(self.write(self.p + '/entries', payload), {'id': item, 'duplicate': True})
            self.write(self.p + '/entries', {**payload, 'run_id': str(uuid.uuid4())}, 400)
            self.assertEqual(self.snapshot(item), before)
            self.assertTrue(self.read(self.p + '/entries/' + str(item))['assignee_name'])
        self.write(self.p + '/agents/' + identity['id'], {'permissions': ['entries:read']}, method='PUT')
        payload = {**self.payload, 'run_id': str(uuid.uuid4()), 'kind': 'task', 'assignee_type': 'agent', 'assignee_id': identity['id']}
        item = self.write(self.p + '/entries', payload, 201)['id']
        self.write('/admin/agents/' + identity['id'] + '/disable', {})
        self.assertEqual(self.write(self.p + '/entries', payload), {'id': item, 'duplicate': True})
        self.write(self.p + '/entries', {**payload, 'run_id': str(uuid.uuid4())}, 400)

    def test_migrated_v3_default_output_retries_match_old_checksum_without_changing_metadata(self):
        from relay_schema import MIGRATIONS
        original_db = relay.DB
        with tempfile.TemporaryDirectory(prefix='relay-v3-retry-') as tmp:
            relay.DB = Path(tmp) / 'v3.db'
            try:
                checksum = hashlib.sha256(json.dumps(['result', 'Old output', 'old body', None, [], None, None],
                                                     separators=(',', ':')).encode()).hexdigest()
                with relay.con() as c:
                    for migration in MIGRATIONS[:3]:
                        migration(c)
                    c.execute('PRAGMA user_version=3')
                    c.execute("INSERT INTO project(slug,name,description,created_at) VALUES('old','Old','','then')")
                    c.execute("INSERT INTO role(project,slug,name,write_access) VALUES('old','author','Author',1)")
                    c.execute('''INSERT INTO entry(project,role,job,run_id,status,title,body,inputs,checksum,created_at,confirmed_at)
                        VALUES('old','author','scan','stable','result','Old output','old body','[]',?,'then','receipt')''', (checksum,))
                relay.initialize()
                payload = {'role': 'author', 'job': 'scan', 'run_id': 'stable', 'status': 'result', 'title': 'Old output', 'content': 'old body'}
                before = self.snapshot(1)
                self.assertEqual(self.write('/admin/projects/old/entries', payload), {'id': 1, 'duplicate': True})
                self.assertEqual(self.write('/admin/projects/old/entries', {**payload, 'kind': 'output', 'assignee_type': None, 'assignee_id': None}),
                                 {'id': 1, 'duplicate': True})
                self.assertEqual(self.snapshot(1), before)
                self.assertEqual(before['checksum'], checksum)
                self.assertEqual(before['confirmed_at'], 'receipt')
            finally:
                relay.DB = original_db


if __name__ == '__main__':
    unittest.main(verbosity=2)
