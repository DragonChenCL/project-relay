"""Admin agent lifecycle and encrypted credential management API tests."""
import hashlib
import json
import secrets
import stat
import unittest

import entries as fixtures

relay = fixtures.relay


class AgentAdminTests(unittest.TestCase):
    setUp = fixtures.AdminEntryTests.setUp
    write = fixtures.AdminEntryTests.write

    def call(self, path, method='GET', data=None, code=200, *, token=None, origin=True):
        headers = {}
        if origin and method not in ('GET', 'HEAD', 'OPTIONS'):
            headers['Origin'] = relay.ORIGIN
        if token:
            headers['Authorization'] = 'Bearer ' + token
        response = self.client.request(method, path, json=data, headers=headers)
        self.assertEqual(response.status_code, code, response.text)
        return response

    def create_agent(self, slug='admin-agent'):
        return self.call('/admin/agents', 'POST', {'slug': slug, 'name': 'Admin agent',
                                                    'description': 'Before'}, 201).json()

    def test_admin_can_edit_global_name_and_description(self):
        identity = self.create_agent('edit-agent')
        path = '/admin/agents/' + identity['id']
        updated = self.call(path, 'PATCH', {'name': 'Edited agent', 'description': 'Edited global description'}).json()
        self.assertEqual((updated['name'], updated['description']), ('Edited agent', 'Edited global description'))
        self.assertEqual(self.call(path).json()['agent']['description'], 'Edited global description')
        self.assertIn('agent.updated', {event['action'] for event in self.call(path).json()['events']})

    def test_new_key_is_encrypted_and_admin_can_retrieve_it_but_agent_cannot(self):
        identity = self.create_agent('visible-key')
        issued = self.call('/admin/agents/' + identity['id'] + '/key', 'POST', {}, 201).json()
        token = issued['token']
        row = self.call('/admin/agent-credentials').json()['credentials'][0]
        self.assertEqual(row['id'], issued['id'])
        self.assertTrue(row['viewable'])
        self.assertEqual(row['id_prefix'], issued['id'][:8])
        self.assertEqual(row['token_prefix'], 'pa_')
        self.assertEqual(row['status'], 'active')
        self.assertNotIn(token, json.dumps(row))
        retrieved = self.call('/admin/agent-credentials/' + issued['id']).json()
        self.assertEqual(retrieved['token'], token)
        with relay.con() as c:
            stored = dict(c.execute('SELECT * FROM agent_credential WHERE id=?', (issued['id'],)).fetchone())
        self.assertEqual(stored['digest'], hashlib.sha256(token.encode()).hexdigest())
        self.assertIsNotNone(stored['encrypted_token'])
        self.assertNotIn(token, json.dumps(stored))
        key_file = relay.DB.parent / 'credential-encryption.key'
        self.assertTrue(key_file.is_file())
        self.assertEqual(stat.S_IMODE(key_file.stat().st_mode), 0o600)
        original_key = key_file.read_bytes()
        key_file.write_bytes(b'X' * 32)
        self.call('/admin/agents/' + identity['id'] + '/key', 'POST', {}, 500)
        with relay.con() as c:
            still_active = c.execute('SELECT revoked FROM agent_credential WHERE id=?', (issued['id'],)).fetchone()
        self.assertFalse(still_active['revoked'], 'failed encryption must leave the prior credential active')
        key_file.write_bytes(original_key)
        key_file.unlink()
        self.call('/admin/agent-credentials/' + issued['id'], code=500)
        self.call('/admin/agents/' + identity['id'] + '/key', 'POST', {}, 500)
        self.assertFalse(key_file.exists(), 'missing key must not be silently regenerated for encrypted records')

        self.client.cookies.clear()
        self.call('/admin/agent-credentials', code=401, token=token)
        self.call('/admin/agent-credentials/' + issued['id'], code=401, token=token)
        self.call('/admin/agent-credentials/' + issued['id'] + '/rotate', 'POST', {}, 401, token=token)
        self.call('/api/v1/admin-credentials', token=token, code=404)

    def test_digest_only_credential_can_be_rotated_and_old_key_is_revoked(self):
        identity = self.create_agent('legacy-key')
        old_token = 'pa_' + secrets.token_urlsafe(32)
        old_id = secrets.token_hex(8)
        with relay.con() as c:
            c.execute('''INSERT INTO agent_credential(id,digest,agent_id,created_at,expires_at)
                VALUES(?,?,?,?,?)''', (old_id, hashlib.sha256(old_token.encode()).hexdigest(), identity['id'],
                                        relay.now(), '9999-01-01T00:00:00+00:00'))
        legacy = next(row for row in self.call('/admin/agent-credentials').json()['credentials']
                      if row['id'] == old_id)
        self.assertFalse(legacy['viewable'])
        self.assertEqual(legacy['status'], 'active')
        self.call('/admin/agent-credentials/' + old_id, code=409)
        rotated = self.call('/admin/agent-credentials/' + old_id + '/rotate', 'POST', {}, 201).json()
        self.assertNotEqual(rotated['token'], old_token)
        self.call('/api/v1/me', token=old_token, code=401)
        self.assertEqual(self.call('/admin/agent-credentials/' + rotated['id']).json()['token'], rotated['token'])
        with relay.con() as c:
            row = c.execute('SELECT revoked,encrypted_token FROM agent_credential WHERE id=?', (old_id,)).fetchone()
        self.assertTrue(row['revoked'])
        self.assertIsNone(row['encrypted_token'])

    def test_delete_invalidates_credentials_unbinds_and_preserves_historical_author(self):
        identity = self.create_agent('delete-agent')
        path = '/admin/agents/' + identity['id']
        issued = self.call(path + '/key', 'POST', {}, 201).json()
        token = issued['token']
        self.call(self.p + '/agents/' + identity['id'], 'PUT', {
            'duties': 'Publish history', 'permissions': sorted(relay.PERMISSIONS)}, 200)
        entry = self.call('/api/v1/workspaces/one/entries', 'POST', {
            'job': 'admin-delete', 'run_id': 'history', 'status': 'result',
            'title': 'Keep this record', 'content': 'Historical content stays readable.'}, 201,
            token=token).json()
        archived = self.call(path, 'DELETE', {}, 200).json()['agent']
        self.assertTrue(archived['archived_at'])
        self.call('/api/v1/me', token=token, code=401)
        self.call('/connect/' + token + '/api/v1/me', code=404)
        mcp_response = self.client.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'},
                                        headers={'Authorization': 'Bearer ' + token})
        self.assertEqual(mcp_response.status_code, 401, mcp_response.text)
        historical = self.call(self.p + '/entries/' + str(entry['id'])).json()
        self.assertEqual(historical['content'], 'Historical content stays readable.')
        self.assertEqual(historical['agent_id'], identity['id'])
        self.assertEqual(historical['agent_name'], 'Admin agent')
        with relay.con() as c:
            key = c.execute('SELECT revoked FROM agent_credential WHERE id=?', (issued['id'],)).fetchone()
            binding = c.execute('SELECT revoked_at FROM project_agent WHERE project=? AND agent_id=?',
                                ('one', identity['id'])).fetchone()
            stored_entry = c.execute('SELECT agent_id,body FROM entry WHERE id=?', (entry['id'],)).fetchone()
        self.assertTrue(key['revoked'])
        self.assertTrue(binding['revoked_at'])
        self.assertEqual((stored_entry['agent_id'], stored_entry['body']),
                         (identity['id'], 'Historical content stays readable.'))
        listed = next(row for row in self.call('/admin/agent-credentials').json()['credentials']
                      if row['id'] == issued['id'])
        self.assertEqual(listed['status'], 'archived')
        self.assertEqual(self.call('/admin/agents/' + identity['id'] + '/key', 'POST', {}, 409).status_code, 409)


if __name__ == '__main__':
    unittest.main(verbosity=2)
