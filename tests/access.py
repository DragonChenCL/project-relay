"""Path credential and HTTP discovery acceptance against disposable in-process databases."""
import base64
import io
import json
import logging
import unittest
from unittest import mock

import entries as fixtures

relay = fixtures.relay


class AccessTests(unittest.TestCase):
    setUp = fixtures.AdminEntryTests.setUp
    write = fixtures.AdminEntryTests.write
    read = fixtures.AdminEntryTests.read
    snapshot = fixtures.AdminEntryTests.snapshot

    def issue_role(self, role='writer', project='one'):
        issued = self.write('/admin/projects/' + project + '/keys', {'role': role}, 201)
        self.assertEqual(issued['http_url'], relay.ORIGIN + '/connect/' + issued['token'] + '/api/v1')
        return issued

    def issue_agent(self, name='global', permissions=None, project='one'):
        identity = self.write('/admin/agents', {'slug': name, 'name': name}, 201)
        path = '/admin/agents/' + identity['id']
        key = self.write(path + '/key', {}, 201)
        self.assertEqual(key['http_url'], relay.ORIGIN + '/connect/' + key['token'] + '/api/v1')
        self.assertNotIn('url_only', key)
        if permissions is not None:
            self.write('/admin/projects/' + project + '/agents/' + identity['id'], {'permissions': permissions}, method='PUT')
        return identity, key

    def write(self, path, data, code=200, *, origin=True, method='POST'):
        response = self.client.request(method, path, json=data, headers={'Origin': relay.ORIGIN} if origin else {})
        self.assertEqual(response.status_code, code, response.text)
        return response.json()

    def api(self, token, suffix, method='GET', data=None, code=200, headers=None, path=True):
        url = ('/connect/' + token if path else '') + '/api/v1' + suffix
        request_headers = headers or ({} if path else {'Authorization': 'Bearer ' + token})
        response = self.client.request(method, url, json=data, headers=request_headers)
        self.assertEqual(response.status_code, code, response.text)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        return response

    def assert_entry_reader_catalog(self, catalog):
        for endpoint in catalog['endpoints']:
            if endpoint['method'] != 'GET':
                continue
            if endpoint['path'].endswith('/entries/{id}'):
                fields = endpoint['response_fields']
                for name, expected in (('readers', {'type', 'id', 'name', 'read_at'}),
                                       ('unread_by', {'type', 'id', 'name'})):
                    with self.subTest(path=endpoint['path'], field=name):
                        self.assertEqual(fields[name]['type'], 'array')
                        item = fields[name]['items']
                        self.assertEqual(item['type'], 'object')
                        self.assertEqual(set(item['required']), expected)
                        self.assertEqual(set(item['properties']), expected)
                        self.assertEqual(set(item['properties']['type']['enum']), {'role', 'agent'})
                        self.assertEqual(item['properties']['id']['type'], 'string')
                        self.assertEqual(set(item['properties']['name']['type']), {'string', 'null'})
                        if name == 'readers':
                            self.assertEqual(item['properties']['read_at']['type'], 'string')
            elif endpoint['path'].endswith('/entries'):
                for name in ('response_fields', 'item_response_fields'):
                    self.assertFalse({'readers', 'unread_by'} & endpoint.get(name, {}).keys())

    def test_role_path_authorization_supports_every_catalog_operation_and_preserves_bearer(self):
        key = self.issue_role()
        token = key['token']
        blob = b'\x00evidence\xff'
        payload = {k: v for k, v in self.payload.items() if k != 'role'}
        payload.update(file_name='evidence.bin', file_base64=base64.b64encode(blob).decode())
        first = self.api(token, '/entries', 'POST', payload, 201).json()
        item = first['id']
        self.assertEqual(self.api(token, '/entries', 'POST', payload).json(), {'id': item, 'duplicate': True})
        self.assertEqual(self.api(token, '/entries', 'POST', payload, path=False).json(), {'id': item, 'duplicate': True})
        catalog = self.api(token, '/endpoints').json()
        self.assertEqual(catalog['api_version'], 'v1')
        self.assertEqual(catalog['kind'], 'legacy')
        self.assert_entry_reader_catalog(catalog)
        self.assertEqual([w['slug'] for w in catalog['workspaces']], ['one'])
        self.assertNotIn(token, json.dumps(catalog))
        self.assertNotIn('two', json.dumps(catalog))
        expected = {('GET', '/api/v1/' + x) for x in ('endpoints', 'me', 'workspaces', 'workspaces/{workspace}')}
        for prefix in ('/api/v1', '/api/v1/workspaces/{workspace}'):
            expected |= {('GET', prefix + '/' + x) for x in ('members', 'entries', 'entries/{id}', 'entries/{id}/file')}
            expected.add(('POST', prefix + '/entries'))
            expected.add(('POST', prefix + '/entries/{id}/claim'))
        self.assertEqual({(e['method'], e['path']) for e in catalog['endpoints']}, expected)
        for endpoint in catalog['endpoints']:
            with self.subTest(operation=endpoint['method'] + ' ' + endpoint['path']):
                self.assertEqual(endpoint['available_workspaces'], ['one'])
                self.assertTrue(endpoint['operation'])
                suffix = endpoint['path'].replace('/api/v1', '', 1).replace('{workspace}', 'one').replace('{id}', str(item))
                if suffix.endswith('/claim'):
                    self.assertEqual(endpoint['fields'], {})
                    self.assertIn('claimed_by_id', endpoint['response_fields'])
                    self.api(token, suffix, 'POST', {}, 409)
                elif endpoint['method'] == 'POST':
                    self.assertIn('kind', endpoint['fields'])
                    self.assertIn('assignee_type', endpoint['fields'])
                    self.api(token, suffix, 'POST', payload)
                else:
                    response = self.api(token, suffix)
                    if suffix.endswith('/file'):
                        self.assertEqual(response.content, blob)
        self.assertEqual(self.api(token, '/entries/' + str(item)).json()['kind'], 'output')
        self.assertEqual(self.api(token, '/entries/' + str(item), path=False).json()['id'], item)
        self.api(token, '/entries', 'POST', {**payload, 'title': 'changed'}, 409)
        self.api(token, '/workspaces/two/entries', code=403)
        self.api(token, '/entries?workspace=two', code=403)
        self.api(token, '/members?workspace=one&workspace=one', code=400)
        self.api(token, '/workspaces/one/members?workspace=two', code=400)

    def test_readonly_and_binding_permissions_filter_discovery_and_still_enforce_writes(self):
        token = self.issue_role('reader')['token']
        catalog = self.api(token, '/endpoints').json()
        self.assertTrue(any(e['path'].endswith('/members') for e in catalog['endpoints']))
        self.assertTrue(any(e['path'].endswith('/file') for e in catalog['endpoints']))
        self.assertFalse(any(e['method'] == 'POST' for e in catalog['endpoints']))
        payload = {k: v for k, v in self.payload.items() if k != 'role'}
        self.api(token, '/entries', 'POST', payload, 403)
        self.api(token, '/members')
        identity, issued = self.issue_agent(permissions=['entries:read'])
        global_token = issued['token']
        catalog = self.api(global_token, '/endpoints').json()
        self.assert_entry_reader_catalog(catalog)
        self.assertFalse(any(e['permission'] in ('entries:write', 'attachments:read') for e in catalog['endpoints']))
        self.assertFalse(any(e['method'] == 'POST' for e in catalog['endpoints']))
        self.api(global_token, '/workspaces/one/members')
        self.api(global_token, '/workspaces/one/entries', 'POST', payload, 403)
        self.api(global_token, '/workspaces/one/entries/1/file', code=403)
        self.write(self.p + '/agents/' + identity['id'], {'permissions': []}, method='PUT')
        catalog = self.api(global_token, '/endpoints').json()
        self.assertEqual({e['path'] for e in catalog['endpoints']},
                         {'/api/v1/endpoints', '/api/v1/me', '/api/v1/workspaces', '/api/v1/workspaces/{workspace}'})
        self.api(global_token, '/workspaces/one/members', code=403)
        self.api(global_token, '/workspaces/one/entries', code=403)

    def test_global_path_requires_workspace_and_never_discovers_unbound_projects(self):
        identity, issued = self.issue_agent(permissions=sorted(relay.PERMISSIONS))
        token = issued['token']
        unbound, unbound_key = self.issue_agent('unbound')
        empty = self.api(unbound_key['token'], '/endpoints').json()
        self.assertEqual(empty['workspaces'], [])
        self.assertEqual({e['path'] for e in empty['endpoints']}, {'/api/v1/me', '/api/v1/workspaces', '/api/v1/endpoints'})
        self.assertNotIn('one', json.dumps(empty))
        self.assertNotIn('two', json.dumps(empty))
        self.api(token, '/members', code=400)
        self.api(token, '/entries', code=400)
        for suffix in ('/members', '/entries'):
            self.api(token, suffix + '?workspace=one')
            self.api(token, suffix + '?workspace=two', code=403)
        self.api(token, '/workspaces/two', code=403)
        self.api(token, '/workspaces/two/members', code=403)
        self.api(token, '/endpoints?workspace=two', code=403)
        self.api(token, '/endpoints?workspace=one&workspace=one', code=400)
        discovery = self.api(token, '/endpoints?workspace=one').json()
        self.assertEqual([w['slug'] for w in discovery['workspaces']], ['one'])
        payload = {k: v for k, v in self.payload.items() if k != 'role'}
        one = self.api(token, '/entries?workspace=one', 'POST', payload, 201).json()['id']
        self.assertEqual(self.api(token, '/workspaces/one/entries/' + str(one), path=False).json()['agent_id'], identity['id'])
        self.write(self.q + '/agents/' + identity['id'], {'permissions': sorted(relay.PERMISSIONS)}, method='PUT')
        other = self.api(token, '/workspaces/two/entries', 'POST', payload, 201).json()['id']
        self.assertNotEqual(one, other)
        self.api(token, '/workspaces/two/entries/' + str(one), code=404)
        self.api(token, '/workspaces/two/entries', 'POST', {**payload, 'run_id': 'cross-input', 'input_ids': [one]}, 400)
        discovery = self.api(token, '/endpoints?workspace=one').json()
        self.assertNotIn('two', json.dumps(discovery))
        self.write(self.p + '/agents/' + identity['id'], {}, method='DELETE')
        self.api(token, '/workspaces/one/entries', code=403)
        self.assertEqual([w['slug'] for w in self.api(token, '/endpoints').json()['workspaces']], ['two'])

    def test_path_keys_recheck_revocation_expiry_disable_and_archive(self):
        role = self.issue_role()
        token = role['token']
        self.api(token, '/endpoints')
        self.write(self.p + '/keys/' + role['id'] + '/revoke', {})
        self.api(token, '/endpoints', code=404)
        self.api(token, '/endpoints', code=401, path=False)
        identity, issued = self.issue_agent(permissions=['entries:read'])
        token = issued['token']
        with relay.con() as c:
            c.execute('UPDATE agent_credential SET expires_at=? WHERE id=?', (relay.now(), issued['id']))
        self.api(token, '/endpoints', code=404)
        self.api(token, '/endpoints', code=401, path=False)
        token = self.write('/admin/agents/' + identity['id'] + '/key', {}, 201)['token']
        self.write('/admin/agents/' + identity['id'] + '/disable', {})
        self.api(token, '/endpoints', code=404)
        self.write('/admin/agents/' + identity['id'] + '/enable', {})
        token = self.write('/admin/agents/' + identity['id'] + '/key', {}, 201)['token']
        role = self.issue_role()
        self.write(self.p + '/archive', {})
        self.api(role['token'], '/endpoints', code=404)
        self.api(token, '/workspaces/one/members', code=403)
        self.assertEqual(self.api(token, '/endpoints').json()['workspaces'], [])
        self.write(self.p + '/restore', {})
        self.assertEqual(self.api(token, '/endpoints').json()['workspaces'], [])
        self.api(role['token'], '/endpoints', code=404)
        self.write(self.p + '/agents/' + identity['id'], {'permissions': ['entries:read']}, method='PUT')
        self.api(token, '/workspaces/one/members')
        self.write('/admin/agents/' + identity['id'] + '/revoke', {})
        self.api(token, '/endpoints', code=404)

    def test_sensitive_entrypoint_rejects_conflicting_headers_and_never_reaches_admin_or_assets(self):
        token = self.issue_role()['token']
        other = self.issue_role('other')['token']
        self.api(token, '/me', headers={'Authorization': 'Bearer ' + token})
        self.api(token, '/me', headers={'Authorization': 'Bearer ' + other}, code=400)
        self.api(token, '/me', headers={'Authorization': 'Basic example'}, code=400)
        self.api(token, '/me', headers=[('Authorization', 'Bearer ' + token), ('Authorization', 'Bearer ' + token)], code=400)
        for path in ('/connect/invalid/api/v1/me', '/connect/pr_' + 'A' * 43 + '/api/v1/me',
                     '/connect/' + token + '/admin/projects', '/connect/' + token + '/assets/app.js',
                     '/connect/' + token + '/api/v1/admin/projects', '/connect/' + token + '/api/v1/assets/app.js',
                     '/connect/' + token + '/api/v1/%2e%2e/admin/projects', '/connect/' + token + '/api/v1/mcp',
                     '/connect/' + token + '/api/v1/not-found'):
            with self.subTest(path=path.replace(token, '<token>')):
                self.assertEqual(self.client.get(path).status_code, 404)
        identity, issued = self.issue_agent()
        self.assertEqual(self.client.get('/connect/' + issued['token'] + '/mcp').status_code, 404)
        for suffix in ('/endpoints', '/me', '/workspaces', '/members', '/workspaces/one/members'):
            self.assertEqual(self.client.get('/api/v1' + suffix).status_code, 401)
        self.api(token, '/endpoints', headers={'Origin': 'https://outside.invalid'}, code=403)

    def test_uvicorn_access_log_filter_drops_paths_containing_credential(self):
        token = self.issue_role()['token']
        log = logging.getLogger('uvicorn.access')
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        previous_level = log.level
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        try:
            for path in ('/connect/' + token + '/api/v1/me', '/connect/invalid/api/v1/endpoints',
                         '/connect/' + token + '/mcp', '/%2fconnect%2f' + token + '%2fapi%2fv1%2fme',
                         '/%63onnect/' + token + '/api/v1/me', '/connect%2F' + token + '/api/v1/me',
                         '/%63%6f%6E%6e%65%63%74%2f' + token + '/api/v1/me'):
                log.info('%s - "%s %s HTTP/%s" %d', '127.0.0.1:123', 'GET', path, '1.1', 200)
            log.info('%s - "%s %s HTTP/%s" %d', '127.0.0.1:123', 'GET', '/healthz', '1.1', 200)
        finally:
            log.removeHandler(handler)
            log.setLevel(previous_level)
        self.assertIn('/healthz', stream.getvalue())
        self.assertNotIn('connect', stream.getvalue())
        self.assertNotIn(token, stream.getvalue())


if __name__ == '__main__':
    unittest.main(verbosity=2)
