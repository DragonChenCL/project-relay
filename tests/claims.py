"""Task claims and member descriptions against disposable SQLite databases only."""
import asyncio
import concurrent.futures
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from unittest import mock

import access as access_fixtures
import entries as fixtures

relay = fixtures.relay
CLAIM_COLUMNS = {'claimed_by_type', 'claimed_by_id', 'claimed_at', 'claim_source'}
CLAIM_FIELDS = CLAIM_COLUMNS | {'claimed_by_name'}


class ClaimTests(unittest.TestCase):
    setUp = fixtures.AdminEntryTests.setUp
    read = fixtures.AdminEntryTests.read
    snapshot = fixtures.AdminEntryTests.snapshot
    write = access_fixtures.AccessTests.write
    issue_role = access_fixtures.AccessTests.issue_role
    issue_agent = access_fixtures.AccessTests.issue_agent
    api = access_fixtures.AccessTests.api

    def task(self, **changes):
        payload = {**self.payload, 'run_id': str(uuid.uuid4()), 'kind': 'task', **changes}
        return self.write(self.p + '/entries', payload, 201)['id'], payload

    def self_claim(self, token, item, code=200, *, workspace=None, path=False):
        suffix = ('/workspaces/' + workspace if workspace else '') + '/entries/' + str(item) + '/claim'
        return self.api(token, suffix, 'POST', {}, code, path=path).json()

    def admin_claim(self, item, claimant_type='role', claimant_id='writer', code=200):
        return self.write(self.p + '/entries/' + str(item) + '/claim',
                          {'claimant_type': claimant_type, 'claimant_id': claimant_id}, code)

    def assert_immutable(self, before, after):
        self.assertEqual({k: v for k, v in before.items() if k not in CLAIM_COLUMNS},
                         {k: v for k, v in after.items() if k not in CLAIM_COLUMNS})

    def assert_admin_view(self, admin_view, agent_view):
        self.assertNotIn('read', admin_view, 'administrator views have no agent read perspective')
        self.assertEqual(admin_view, {key: value for key, value in agent_view.items() if key != 'read'})

    def test_legacy_self_claim_is_idempotent_without_changing_publish(self):
        token = self.issue_role()['token']
        item, payload = self.task()
        before = self.snapshot(item)
        unclaimed = self.read(self.p + '/entries/' + str(item))
        self.assertEqual({key: unclaimed[key] for key in CLAIM_FIELDS}, {key: None for key in CLAIM_FIELDS})
        with mock.patch.object(relay, 'now', return_value='2025-01-01T00:00:00+00:00'):
            first = self.self_claim(token, item)
        self.assertEqual({k: first[k] for k in CLAIM_FIELDS}, {
            'claimed_by_type': 'role', 'claimed_by_id': 'writer', 'claimed_by_name': 'writer',
            'claimed_at': '2025-01-01T00:00:00+00:00', 'claim_source': 'self'})
        self.assertEqual(first['status'], 'needs_review')
        self.assertIsNone(first['assignee_type'])
        self.assertIsNone(first['confirmed_at'])
        self.assert_immutable(before, self.snapshot(item))
        with mock.patch.object(relay, 'now', return_value='2030-01-01T00:00:00+00:00'):
            second_key = self.issue_role()['token']
            self.assertEqual(self.self_claim(second_key, item, path=True), first)
            self.assertIs(first['read'], True)
            self.assert_admin_view(self.admin_claim(item), first)
        self.assertEqual(self.write(self.p + '/entries', payload), {'id': item, 'duplicate': True})
        self.assertEqual(self.snapshot(item)['checksum'], before['checksum'])
        other = self.issue_role('other')['token']
        self.self_claim(other, item, 409)
        self.admin_claim(item, claimant_id='other', code=409)
        self.assert_admin_view(self.read(self.p + '/entries/' + str(item)), first)

    def test_global_identity_claim_path_http_mcp_and_derived_name(self):
        identity, key = self.issue_agent(permissions=['entries:read', 'entries:write'])
        token = key['token']
        item, payload = self.task(assignee_type='agent', assignee_id=identity['id'])
        first = self.self_claim(token, item, workspace='one', path=True)
        self.assertEqual((first['claimed_by_type'], first['claimed_by_id'], first['claimed_by_name']),
                         ('agent', identity['id'], identity['name']))
        self.assertNotEqual(first['claimed_by_id'], key['id'])
        self.assertEqual(first['claim_source'], 'self')
        self.assertEqual((first['role'], first['agent_id']), ('writer', None))
        before = self.snapshot(item)
        ctx = relay.WHO.set(relay.principal(token))
        try:
            self.assertEqual(relay.claim_task(item, workspace='one'), first)
            self.assertEqual(relay.get_entry(item, workspace='one'), first)
            self.assertEqual(asyncio.run(relay.read_changes(workspace='one'))['items'][0]['claimed_by_id'], identity['id'])
        finally:
            relay.WHO.reset(ctx)
        for endpoint in ('/entries/' + str(item), '/workspaces/one/entries/' + str(item)):
            query = '?workspace=one' if endpoint.startswith('/entries') else ''
            self.assertEqual(self.api(token, endpoint + query).json(), first)
            self.assertEqual(self.api(token, endpoint + query, path=False).json(), first)
        self.assertEqual(self.read(self.p)['items'][0]['claimed_at'], first['claimed_at'])
        self.assertEqual(self.api(token, '/entries?workspace=one').json()['items'][0]['claimed_by_id'], identity['id'])
        new = self.write('/admin/agents/' + identity['id'] + '/key', {}, 201)
        self.assertEqual(self.self_claim(new['token'], item, workspace='one'), first)
        with relay.con() as c:
            c.execute('UPDATE agent SET name=? WHERE id=?', ('Current claimant name', identity['id']))
        current = self.read(self.p + '/entries/' + str(item))
        self.assertEqual(current['claimed_by_name'], 'Current claimant name')
        self.assertEqual(current['assignee_name'], 'Current claimant name')
        self.assertEqual(self.snapshot(item), before)
        self.assertEqual(self.write(self.p + '/entries', payload), {'id': item, 'duplicate': True})

    def test_admin_claim_without_credentials_preserves_source_for_self_retry(self):
        identity = self.write('/admin/agents', {'slug': 'without-key', 'name': 'No key'}, 201)
        self.write(self.p + '/agents/' + identity['id'], {'permissions': ['entries:read', 'entries:write']}, method='PUT')
        item, _ = self.task(assignee_type='agent', assignee_id=identity['id'])
        first = self.admin_claim(item, 'agent', identity['id'])
        self.assertEqual(first['claim_source'], 'admin')
        self.assertEqual(self.admin_claim(item, 'agent', identity['id']), first)
        with relay.con() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM agent_credential').fetchone()[0], 0)
            self.assertEqual(c.execute('SELECT count(*) FROM credential').fetchone()[0], 0)
        token = self.write('/admin/agents/' + identity['id'] + '/key', {}, 201)['token']
        self.assertEqual(self.self_claim(token, item, workspace='one'), {**first, 'read': False})
        role_task, _ = self.task(assignee_type='role', assignee_id='other')
        role_first = self.admin_claim(role_task, claimant_id='other')
        role_token = self.issue_role('other')['token']
        self.assertEqual(self.self_claim(role_token, role_task), {**role_first, 'read': False})

    def test_assignee_rules_and_readonly_nomination_remain_compatible(self):
        writer = self.issue_role()['token']
        other = self.issue_role('other')['token']
        readonly = self.issue_role('reader')['token']
        identity, key = self.issue_agent(permissions=['entries:read', 'entries:write'])
        for kind, assignee_id, correct, workspace in (('role', 'other', other, None), ('agent', identity['id'], key['token'], 'one')):
            item, _ = self.task(assignee_type=kind, assignee_id=assignee_id)
            before = self.snapshot(item)
            self.self_claim(writer, item, 403)
            self.admin_claim(item, code=403)
            self.assertEqual(self.snapshot(item), before)
            claimed = self.self_claim(correct, item, workspace=workspace)
            self.assertEqual((claimed['assignee_type'], claimed['assignee_id']), (kind, assignee_id))
            self.self_claim(writer, item, 409)
        item, _ = self.task(assignee_type='role', assignee_id='reader')
        self.assertIn('permission', self.self_claim(readonly, item, 403)['error'])
        self.assertIn('entries:write', self.admin_claim(item, claimant_id='reader', code=403)['error'])
        self.assertIsNone(self.snapshot(item)['claimed_at'])
        identity, key = self.issue_agent('read-agent', ['entries:read'])
        item, _ = self.task(assignee_type='agent', assignee_id=identity['id'])
        self.self_claim(key['token'], item, 403, workspace='one')
        self.admin_claim(item, 'agent', identity['id'], 403)

    def test_strict_json_and_origin_cookie_checks_cannot_spoof_identity(self):
        token = self.issue_role()['token']
        item, _ = self.task()
        endpoint = '/api/v1/entries/' + str(item) + '/claim'
        for data in ({'claimed_by_type': 'role', 'claimed_by_id': 'other'}, {'claimant_type': 'role', 'claimant_id': 'other'},
                     {'claim_source': 'admin'}, {'claimed_at': 'old'}, {'workspace': 'one'}, [], None, '', 1):
            response = self.client.post(endpoint, json=data, headers={'Authorization': 'Bearer ' + token})
            self.assertIn(response.status_code, (400, 415))
        self.assertEqual(self.client.post(endpoint, content='{}', headers={'Authorization': 'Bearer ' + token}).status_code, 415)
        endpoint = self.p + '/entries/' + str(item) + '/claim'
        for data in ({}, {'claimant_type': 'role'}, {'claimant_id': 'writer'},
                     {'claimant_type': 'person', 'claimant_id': 'writer'}, {'claimant_type': [], 'claimant_id': 'writer'},
                     {'claimant_type': 'agent', 'claimant_id': 'writer'}, {'claimant_type': 'role', 'claimant_id': None},
                     {'claimant_type': 'role', 'claimant_id': 'writer', 'claim_source': 'self'}):
            self.write(endpoint, data, 400)
        self.write(endpoint, {'claimant_type': 'role', 'claimant_id': 'writer'}, 403, origin=False)
        self.assertIsNone(self.snapshot(item)['claimed_at'])
        self.client.cookies.clear()
        self.write(endpoint, {'claimant_type': 'role', 'claimant_id': 'writer'}, 401)
        self.assertIsNone(self.snapshot(item)['claimed_at'])
        value = self.self_claim(token, item)
        self.assertEqual((value['claimed_by_type'], value['claimed_by_id']), ('role', 'writer'))

    def test_output_cross_workspace_inactive_members_and_route_boundaries(self):
        token = self.issue_role()['token']
        output = self.write(self.p + '/entries', self.payload, 201)['id']
        before = self.snapshot(output)
        self.self_claim(token, output, 409, path=True)
        self.admin_claim(output, code=409)
        self.assertEqual(self.snapshot(output), before)
        self.self_claim(token, 999999, 404)
        self.admin_claim(999999, code=404)
        item, _ = self.task()
        self.self_claim(token, item, 403, workspace='two')
        self.write(self.q + '/entries/' + str(item) + '/claim', {'claimant_type': 'role', 'claimant_id': 'outside'}, 404)
        self.admin_claim(item, claimant_id='outside', code=403)
        outside, key = self.issue_agent('outside', ['entries:read', 'entries:write'], 'two')
        self.self_claim(key['token'], item, 403, workspace='one')
        self.admin_claim(item, 'agent', outside['id'], 403)
        disabled, _ = self.issue_agent('disabled', ['entries:read', 'entries:write'])
        self.write('/admin/agents/' + disabled['id'] + '/disable', {})
        self.admin_claim(item, 'agent', disabled['id'], 403)
        self.write(self.p + '/roles/other/archive', {})
        self.admin_claim(item, claimant_id='other', code=403)
        for suffix in ('/entries/1/review', '/entries/1/release', '/claim', '/entries/claim', '/entries/1/claim/extra',
                       '/workspaces/one/roles/writer', '/workspaces/one/entries/1/claim/extra'):
            self.api(token, suffix, 'POST', {}, 404)
        self.api(token, '/entries/' + str(item) + '/claim', code=405)
        self.assertIsNone(self.snapshot(item)['claimed_at'])

    def test_global_workspace_selector_and_permissions_follow_existing_contract(self):
        identity, key = self.issue_agent(permissions=['entries:read', 'entries:write'])
        token = key['token']
        item, _ = self.task()
        self.self_claim(token, item, 400)
        self.api(token, '/entries/' + str(item) + '/claim?workspace=one&workspace=one', 'POST', {}, 400)
        self.api(token, '/workspaces/one/entries/' + str(item) + '/claim?workspace=two', 'POST', {}, 400)
        first = self.api(token, '/entries/' + str(item) + '/claim?workspace=one', 'POST', {}).json()
        self.assertEqual(first['claimed_by_id'], identity['id'])
        self.write(self.p + '/agents/' + identity['id'], {'permissions': ['entries:read']}, method='PUT')
        self.self_claim(token, item, 403, workspace='one')
        self.admin_claim(item, 'agent', identity['id'], 403)
        self.assert_admin_view(self.read(self.p + '/entries/' + str(item)), first)
        self.write(self.p + '/agents/' + identity['id'], {}, method='DELETE')
        self.self_claim(token, item, 403, workspace='one', path=True)
        self.admin_claim(item, 'agent', identity['id'], 403)

    def test_cached_identity_rechecks_lifecycle_and_permissions_inside_transaction(self):
        identity, key = self.issue_agent(permissions=['entries:read', 'entries:write'])
        principal = relay.principal(key['token'])
        item, _ = self.task()
        before = self.snapshot(item)
        observed = []
        authorize = relay.authorize
        def checked_authorize(c, *args, **kwargs):
            observed.append(c.in_transaction)
            return authorize(c, *args, **kwargs)
        cases = [
            ("UPDATE agent_credential SET revoked=1", "UPDATE agent_credential SET revoked=0", 401),
            ("UPDATE agent_credential SET expires_at='2000-01-01'", "UPDATE agent_credential SET expires_at='9999-01-01'", 401),
            ("UPDATE agent SET disabled_at='disabled'", "UPDATE agent SET disabled_at=NULL", 401),
            ("UPDATE project_agent SET revoked_at='revoked'", "UPDATE project_agent SET revoked_at=NULL", 403),
            ("UPDATE project_agent SET permissions='[]'", "UPDATE project_agent SET permissions='[\"entries:read\",\"entries:write\"]'", 403),
            ("UPDATE project SET archived_at='archived' WHERE slug='one'", "UPDATE project SET archived_at=NULL", 403),
        ]
        ctx = relay.WHO.set(principal)
        try:
            with mock.patch.object(relay, 'authorize', side_effect=checked_authorize):
                for mutation, restore, code in cases:
                    with self.subTest(mutation=mutation):
                        with relay.con() as c:
                            c.execute(mutation)
                        with self.assertRaises(relay.Fault) as failed:
                            relay.claim_task(item, workspace='one')
                        self.assertEqual(failed.exception.code, code)
                        self.assertEqual(self.snapshot(item), before)
                        self.self_claim(key['token'], item, code, workspace='one')
                        with relay.con() as c:
                            c.execute(restore)
                self.assertEqual(relay.claim_task(item, workspace='one')['claimed_by_id'], identity['id'])
        finally:
            relay.WHO.reset(ctx)
        self.assertTrue(observed and all(observed))

    def test_legacy_cached_claimant_permissions_and_key_are_refreshed(self):
        issued = self.issue_role()
        principal = relay.principal(issued['token'])
        item, _ = self.task()
        first = relay.claim(principal, item)
        for mutation, restore, code in (
            ("UPDATE role SET write_access=0 WHERE slug='writer'", "UPDATE role SET write_access=1 WHERE slug='writer'", 403),
            ("UPDATE role SET archived_at='archived' WHERE slug='writer'", "UPDATE role SET archived_at=NULL", 401),
            ("UPDATE credential SET revoked=1", "UPDATE credential SET revoked=0", 401),
            ("UPDATE project SET archived_at='archived' WHERE slug='one'", "UPDATE project SET archived_at=NULL", 401)):
            with relay.con() as c:
                c.execute(mutation)
            with self.assertRaises(relay.Fault) as failed:
                relay.claim(principal, item)
            self.assertEqual(failed.exception.code, code)
            self.self_claim(issued['token'], item, 404 if code == 401 else code, path=True)
            with relay.con() as c:
                c.execute(restore)
        self.assertEqual(relay.claim(principal, item), first)

    def test_concurrent_different_claimants_have_one_winner_and_same_identity_retries(self):
        identities = [(relay.principal(self.issue_role(role)['token']), None) for role in ('writer', 'other')]
        for i in range(4):
            _, key = self.issue_agent('concurrent-' + str(i), ['entries:read', 'entries:write'])
            identities.append((relay.principal(key['token']), 'one'))
        item, _ = self.task()
        before = self.snapshot(item)
        gate = threading.Barrier(len(identities))
        def attempt(identity):
            gate.wait(timeout=10)
            try:
                return 200, relay.claim(identity[0], item, identity[1])
            except relay.Fault as error:
                return error.code, None
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(identities)) as pool:
            results = list(pool.map(attempt, identities))
        self.assertEqual(sorted(status for status, _ in results), [200] + [409] * (len(identities) - 1))
        index = next(i for i, (status, _) in enumerate(results) if status == 200)
        winner = results[index][1]
        principal, workspace = identities[index]
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            retries = list(pool.map(lambda _: relay.claim(principal, item, workspace), range(12)))
        self.assertEqual(retries, [winner] * 12)
        self.assert_immutable(before, self.snapshot(item))

    def test_failure_after_write_rolls_back_claim_and_allows_retry(self):
        token = self.issue_role()['token']
        item, _ = self.task()
        before = self.snapshot(item)
        with mock.patch.object(relay, 'pack', side_effect=RuntimeError('injected claim failure')):
            with self.assertRaisesRegex(RuntimeError, 'injected claim failure'):
                relay.claim(relay.principal(token), item)
        self.assertEqual(self.snapshot(item), before)
        self.assertEqual(self.self_claim(token, item)['claimed_by_id'], 'writer')

    def test_v4_task_and_default_output_retry_after_migration_and_claim(self):
        from relay_schema import MIGRATIONS
        original_db = relay.DB
        with tempfile.TemporaryDirectory(prefix='relay-v4-claim-') as tmp:
            relay.DB = Path(tmp) / 'v4.db'
            try:
                with relay.con() as c:
                    for migration in MIGRATIONS[:4]:
                        migration(c)
                    c.execute('PRAGMA user_version=4')
                    c.execute("INSERT INTO project(slug,name,description,created_at) VALUES('old','Old','','then')")
                    c.execute("INSERT INTO role(project,slug,name,write_access) VALUES('old','writer','Writer',1)")
                    payloads = [dict(job='scan', run_id='output', status='result', title='Old output'),
                                dict(job='scan', run_id='task', status='needs_review', title='Old task', kind='task', assignee_type='role', assignee_id='writer')]
                    for payload in payloads:
                        c.execute('''INSERT INTO entry(project,role,job,run_id,status,title,body,inputs,checksum,created_at,confirmed_at,kind,assignee_type,assignee_id)
                            VALUES('old','writer',:job,:run_id,:status,:title,:content,'[]',:checksum,'then','received',:kind,:assignee_type,:assignee_id)''', relay.entry_payload(**payload))
                relay.initialize()
                token = self.issue_role(project='old')['token']
                for item, payload in enumerate(payloads, 1):
                    before = self.snapshot(item)
                    self.assertEqual(self.write('/admin/projects/old/entries', {'role': 'writer', **payload}), {'id': item, 'duplicate': True})
                    if payload.get('kind') == 'task':
                        self.assertEqual(relay.claim(relay.principal(token), item)['claimed_by_name'], 'Writer')
                        self.assert_immutable(before, self.snapshot(item))
                        self.assertEqual(self.write('/admin/projects/old/entries', {'role': 'writer', **payload}), {'id': item, 'duplicate': True})
                    else:
                        self.assertEqual(self.snapshot(item), before)
            finally:
                relay.DB = original_db


if __name__ == '__main__':
    unittest.main(verbosity=2)
