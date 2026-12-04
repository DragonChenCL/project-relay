"""HTTP/MCP acceptance for global identities and explicit workspace grants."""
import base64
import json
import secrets
from check import ADMIN, handshake, make_project, mcp, req, role, tool

READ = ['entries:read']
WRITE = ['entries:read', 'entries:write']
ALL = WRITE + ['attachments:read', 'attachments:write']


def main():
    suffix = secrets.token_hex(5)
    req('/admin/agents', code=401)
    req('/admin/login', 'POST', {'key': ADMIN})
    one, two, hidden = ('agent-one-' + suffix, 'agent-two-' + suffix, 'hidden-' + suffix)
    p = make_project(one, 'Global identity acceptance')
    q = make_project(two, 'Second authorized workspace')
    outside = make_project(hidden, 'Unbound workspace')
    legacy = role(p, 'scout')['token']
    alien = role(outside, 'scout')['token']
    fixture = {'slug': 'scout-' + suffix, 'name': 'Global scout', 'description': 'Registered once'}
    req('/admin/agents', 'POST', fixture, 403, origin='https://outside.invalid')
    agent = req('/admin/agents', 'POST', fixture, 201)
    agent_id = agent['id']; admin_agent = '/admin/agents/' + agent_id
    req('/admin/agents', 'POST', fixture, 409)
    assert sum(a['id'] == agent_id for a in req('/admin/agents')['agents']) == 1
    req(admin_agent + '/key', 'POST', {'expires_in_days': 0}, 400)
    req(admin_agent + '/key', 'POST', {'expires_in_days': True}, 400)
    req(admin_agent + '/key', 'POST', {'expires_in_days': 366}, 400)
    issued = req(admin_agent + '/key', 'POST', {}, 201)
    token = issued['token']
    assert token.startswith('pa_') and 'url_only' not in issued
    assert token not in json.dumps(req('/admin/agents'))
    assert 'digest' not in json.dumps(req(admin_agent))
    assert token not in json.dumps(req(admin_agent))
    handshake(token, False)
    identity = req('/api/v1/me', token=token)
    assert identity['agent']['id'] == agent_id and identity['workspaces'] == []
    assert tool(token, False, 'list_workspaces', {})['workspaces'] == []
    req('/connect/' + token + '/mcp', 'POST', {}, 404, raw=True)
    req('/api/v1/entries', code=400, token=token)
    req('/api/v1/workspaces/' + one, code=403, token=token)
    req('/api/v1/workspaces/' + hidden, code=403, token=token)
    req('/api/v1/workspaces/nonexistent-workspace', code=403, token=token)
    tool(token, False, 'project_info', {}, err=True)
    tool(token, False, 'project_info', {'workspace': one}, err=True)
    tool(token, False, 'read_changes', {'workspace': hidden}, err=True)

    binding = p + '/agents/' + agent_id
    second_binding = q + '/agents/' + agent_id
    req(binding, 'PUT', {'permissions': ALL}, 403, origin='https://outside.invalid')
    for permissions in (['unknown'], ['entries:write'], ['attachments:read'], ['entries:read', 'attachments:write']):
        req(binding, 'PUT', {'permissions': permissions}, 400)
    empty = req(binding, 'PUT', {'duties': 'Observe workspace context'})
    assert empty['permissions'] == []
    assert req('/api/v1/workspaces/' + one, token=token)['duties'] == 'Observe workspace context'
    endpoint = '/api/v1/workspaces/' + one + '/entries'
    second = '/api/v1/workspaces/' + two + '/entries'
    req(endpoint, code=403, token=token)
    tool(token, False, 'read_changes', {'workspace': one}, err=True)
    payload = {'job': 'scan', 'run_id': 'first', 'status': 'result', 'title': 'Same run, distinct identity'}
    req(endpoint, 'POST', payload, 403, token)
    tool(token, False, 'publish_result', {**payload, 'workspace': one}, err=True)

    req(binding, 'PUT', {'duties': 'Read entries only', 'permissions': READ})
    req(second_binding, 'PUT', {'duties': 'Write in second workspace', 'permissions': ALL})
    discovery = tool(token, False, 'list_workspaces', {})
    assert {row['slug'] for row in discovery['workspaces']} == {one, two}
    assert {row['slug'] for row in req('/api/v1/workspaces', token=legacy)['workspaces']} == {one}
    req('/api/v1/workspaces/' + two, code=403, token=legacy)
    req('/api/v1/entries?workspace=' + two, code=403, token=legacy)
    tool(legacy, False, 'project_info', {'workspace': two}, err=True)
    assert req('/api/v1/me', token=legacy) == {'project': one, 'role': 'scout', 'write_access': 1}
    context = tool(token, False, 'project_info', {'workspace': one})
    assert context['permissions'] == READ and context['write_access'] is False
    assert context['agent_id'] == agent_id and context['role'] is None

    blob = b'global evidence\x00\n'
    attachment = {**payload, 'file_name': 'evidence.txt', 'file_base64': base64.b64encode(blob).decode()}
    legacy_id = req('/api/v1/entries', 'POST', attachment, 201, legacy)['id']
    external_id = req('/api/v1/entries', 'POST', payload, 201, alien)['id']
    assert req(endpoint + '/' + str(legacy_id), token=token)['agent_id'] is None
    req(endpoint + '/' + str(external_id), code=404, token=token)
    req(endpoint + '/' + str(legacy_id) + '/file', code=403, token=token)
    tool(token, False, 'read_attachment', {'workspace': one, 'id': legacy_id}, err=True)
    req(endpoint, 'POST', payload, 403, token)
    req(binding, 'PUT', {'duties': 'Read evidence', 'permissions': READ + ['attachments:read']})
    assert req(endpoint + '/' + str(legacy_id) + '/file', token=token, raw=True) == blob
    assert base64.b64decode(tool(token, False, 'read_attachment', {'workspace': one, 'id': legacy_id})['base64']) == blob
    req(endpoint + '/' + str(external_id) + '/file', code=404, token=token)
    tool(token, False, 'get_entry', {'workspace': one, 'id': external_id}, err=True)
    tool(token, False, 'read_attachment', {'workspace': one, 'id': external_id}, err=True)

    req(binding, 'PUT', {'duties': 'Publish without attachments', 'permissions': WRITE})
    req(endpoint, 'POST', attachment, 403, token)
    tool(token, False, 'publish_result', {**attachment, 'workspace': one}, err=True)
    first = tool(token, False, 'publish_result', {**payload, 'workspace': one})['id']
    assert first != legacy_id
    assert req(endpoint, 'POST', payload, 200, token) == {'id': first, 'duplicate': True}
    req(endpoint, 'POST', {**payload, 'title': 'Conflicting retry'}, 409, token)
    req(endpoint, 'POST', {**payload, 'run_id': 'invalid-reference', 'input_ids': [external_id]}, 400, token)
    req(endpoint, 'POST', {**payload, 'run_id': 'spoof', 'agent_id': agent_id}, 400, token)
    assert req(endpoint + '/' + str(first), token=token)['agent_id'] == agent_id
    assert req(endpoint + '/' + str(first), token=token)['role'] is None
    assert req(endpoint + '/' + str(first), token=token)['agent_name'] == 'Global scout'
    assert tool(token, False, 'get_entry', {'workspace': one, 'id': first})['id'] == first
    assert [row['id'] for row in req(endpoint + '?exclude_own=1', token=token)['items']] == [legacy_id]
    assert [row['id'] for row in tool(token, False, 'read_changes', {'workspace': one, 'exclude_own': True})['items']] == [legacy_id]
    assert [row['id'] for row in req('/api/v1/entries?exclude_own=1', token=legacy)['items']] == [first]
    assert req('/api/v1/entries?workspace=' + one, token=token)['project'] == one
    req(endpoint + '?workspace=' + two, code=400, token=token)
    req(endpoint + '?workspace=' + one + '&workspace=' + one, code=400, token=token)
    page = req(endpoint + '?limit=1', token=token)
    assert page['has_more'] and page['next_after'] == legacy_id
    assert req(endpoint + '?after=' + str(legacy_id), token=token)['items'][0]['id'] == first

    req(binding, 'PUT', {'duties': 'Full evidence workflow', 'permissions': ALL})
    attached = tool(token, False, 'publish_result', {**attachment, 'workspace': one, 'run_id': 'attached', 'input_ids': [legacy_id]})['id']
    assert req(endpoint + '/' + str(attached) + '/file', token=token, raw=True) == blob
    assert req(p + '/entries/' + str(attached))['input_ids'] == [legacy_id]
    other_workspace_id = req(second, 'POST', payload, 201, token)['id']
    assert other_workspace_id not in (first, legacy_id)
    req(second + '/' + str(first), code=404, token=token)
    req(second, 'POST', {**payload, 'run_id': 'cross-input', 'input_ids': [first]}, 400, token)
    other_agent = req('/admin/agents', 'POST', {'slug': 'other-' + suffix, 'name': 'Other identity'}, 201)
    other_token = req('/admin/agents/' + other_agent['id'] + '/key', 'POST', {}, 201)['token']
    req(p + '/agents/' + other_agent['id'], 'PUT', {'permissions': WRITE})
    assert req(endpoint, 'POST', payload, 201, other_token)['id'] not in (first, legacy_id, other_workspace_id)

    req(binding, 'DELETE', {}, 403, origin='https://outside.invalid')
    req(binding, 'DELETE')
    req(binding, 'DELETE')
    assert {row['slug'] for row in req('/api/v1/workspaces', token=token)['workspaces']} == {two}
    req(endpoint, code=403, token=token)
    req(endpoint, 'POST', payload, 403, token)
    tool(token, False, 'get_entry', {'workspace': one, 'id': first}, err=True)
    assert req(second, token=token)['items'][0]['id'] == other_workspace_id
    req(binding, 'PUT', {'permissions': ALL})
    req(p + '/archive', 'POST', {})
    assert {row['slug'] for row in req('/api/v1/workspaces', token=token)['workspaces']} == {two}
    req(p + '/restore', 'POST', {})
    req(endpoint, code=403, token=token)
    req(binding, 'PUT', {'permissions': ALL})
    assert req(endpoint + '/' + str(first), token=token)['id'] == first

    req(p + '/roles/scout', 'PATCH', {'description': 'Legacy workspace researcher'})
    req(binding, 'PUT', {'permissions': ALL, 'duties': 'Read evidence and coordinate task claims'})
    workspace_members = tool(token, False, 'list_members', {'workspace': one})
    assert workspace_members == req(p + '/members')
    own_member = next(member for member in workspace_members['members'] if member['type'] == 'agent' and member['id'] == agent_id)
    assert own_member['description'] == fixture['description']
    assert own_member['duties'] == 'Read evidence and coordinate task claims'
    legacy_member = next(member for member in workspace_members['members'] if member['type'] == 'role' and member['id'] == 'scout')
    assert legacy_member['description'] == 'Legacy workspace researcher' and legacy_member['duties'] == ''
    req(p + '/agents/' + other_agent['id'], 'PUT', {'permissions': WRITE})
    task = {**payload, 'run_id': 'assigned-task', 'kind': 'task', 'assignee_type': 'agent', 'assignee_id': other_agent['id']}
    task_id = tool(token, False, 'publish_result', {**task, 'workspace': one})['id']
    task_entry = tool(token, False, 'get_entry', {'workspace': one, 'id': task_id})
    assert task_entry['kind'] == 'task' and task_entry['assignee_name'] == 'Other identity'
    assert task_entry['agent_id'] == agent_id and task_entry['status'] == payload['status']
    assert req('/connect/' + token + '/api/v1/workspaces/' + one + '/entries', 'POST', task) == {'id': task_id, 'duplicate': True}
    tool(token, False, 'claim_task', {'workspace': one, 'id': task_id}, err=True)
    req(endpoint + '/' + str(task_id) + '/claim', 'POST', {}, 403, token)
    claimed = tool(other_token, False, 'claim_task', {'workspace': one, 'id': task_id})
    assert (claimed['claimed_by_type'], claimed['claimed_by_id'], claimed['claimed_by_name']) == ('agent', other_agent['id'], 'Other identity')
    assert claimed['claim_source'] == 'self' and claimed['claimed_at']
    assert req('/connect/' + other_token + '/api/v1/workspaces/' + one + '/entries/' + str(task_id) + '/claim', 'POST', {}) == claimed
    assert req(p + '/entries/' + str(task_id) + '/claim', 'POST', {'claimant_type': 'agent', 'claimant_id': other_agent['id']}) == {k: v for k, v in claimed.items() if k != 'read'}
    assert claimed['read'] is False
    req(endpoint + '/' + str(task_id) + '/claim', 'POST', {}, 409, token)
    assert tool(token, False, 'get_entry', {'workspace': one, 'id': task_id}) == {**claimed, 'read': True}
    assert req(endpoint + '/' + str(task_id), token=token) == {**claimed, 'read': True}
    assert req(p + '/entries', 'POST', {'role': 'scout', 'job': 'legacy-claim', 'run_id': 'once', 'status': 'result', 'title': 'Claimable task', 'kind': 'task'}, 201)
    legacy_task = req(p)['items'][0]['id']
    admin_registered = req(p + '/entries/' + str(legacy_task) + '/claim', 'POST', {'claimant_type': 'role', 'claimant_id': 'scout'})
    assert admin_registered['claim_source'] == 'admin' and admin_registered['claimed_by_type'] == 'role'
    legacy = req(p + '/keys', 'POST', {'role': 'scout'}, 201)['token']
    assert tool(legacy, True, 'claim_task', {'id': legacy_task}) == {**admin_registered, 'read': True}
    assert tool(legacy, False, 'claim_task', {'id': legacy_task}) == {**admin_registered, 'read': True}
    tool(token, False, 'claim_task', {'workspace': one, 'id': first}, err=True)
    tool(token, False, 'list_members', {'workspace': hidden}, err=True)

    rotated = req(admin_agent + '/key', 'POST', {'expires_in_days': 1}, 201)
    req('/api/v1/me', code=401, token=token)
    req('/mcp', 'POST', {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}, 401, token)
    token = rotated['token']
    assert tool(token, False, 'project_info', {'workspace': one})['agent_id'] == agent_id
    req(admin_agent + '/revoke', 'POST', {})
    req('/api/v1/me', code=401, token=token)
    token = req(admin_agent + '/key', 'POST', {}, 201)['token']
    req(admin_agent + '/disable', 'POST', {})
    req('/api/v1/me', code=401, token=token)
    req(admin_agent + '/key', 'POST', {}, 409)
    req(binding, 'PUT', {'permissions': ALL}, 409)
    req(admin_agent + '/enable', 'POST', {})
    req('/api/v1/me', code=401, token=token)
    fresh = req(admin_agent + '/key', 'POST', {}, 201)['token']
    assert {row['slug'] for row in req('/api/v1/me', token=fresh)['workspaces']} == {one, two}
    detail = req(admin_agent)
    events = {row['action'] for row in detail['events']}
    assert {'agent.created', 'credential.rotated', 'credential.revoked', 'binding.updated',
            'binding.revoked', 'binding.revoked_on_archive', 'agent.disabled', 'agent.enabled'} <= events
    assert sum(not key['revoked'] for key in detail['keys']) == 1
    assert fresh not in json.dumps(detail) and 'digest' not in json.dumps(detail)
    req('/admin/logout', 'POST', {})
    print('PASS: global identity, scoped HTTP/MCP grants, attachment permissions, legacy isolation, stable authors, idempotency, binding/archive revocation, rotation, disable and audit')


if __name__ == '__main__':
    main()
