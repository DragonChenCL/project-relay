"""MCP feature acceptance through the official SDK and an isolated local service.

Run with ``.venv/bin/python tests/mcp_features.py``. This file always provisions
its own temporary database, admin key and listening socket; it never uses an
existing RELAY_DB, RELAY_TEST_URL, deployment, or the repository's .relay data.
"""
import asyncio
import base64
import functools
import hashlib
import json
import logging
import os
import secrets
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import AsyncExitStack
from datetime import timedelta
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


ROOT = Path(__file__).resolve().parents[1]
READ = ['entries:read']
WRITE = ['entries:read', 'entries:write']
ALL = WRITE + ['attachments:read', 'attachments:write']
TOOLS = {
    'list_workspaces', 'project_info', 'list_members', 'list_roles', 'define_role',
    'set_member_role', 'update_member', 'update_workspace', 'publish_result',
    'read_changes', 'get_entry', 'read_attachment', 'confirm_entry',
    'claim_task', 'release_task', 'complete_task',
}
IMMUTABLE = {
    'id', 'project', 'role', 'agent_id', 'job', 'run_id', 'status', 'title',
    'body', 'source_url', 'inputs', 'file_name', 'file_blob', 'checksum',
    'created_at', 'kind', 'assignee_type', 'assignee_id', 'priority', 'due_at',
}
for logger in ('httpx', 'httpcore', 'mcp'):
    logging.getLogger(logger).setLevel(logging.WARNING)


def protocol_case(test):
    """Keep MCP task-group entry and exit in the same asyncio task."""
    @functools.wraps(test)
    async def wrapped(self):
        async with AsyncExitStack() as stack:
            self.stack = stack
            self.sessions = {}
            self.initializations = {}
            self.pending = []
            try:
                await test(self)
            finally:
                for task in self.pending:
                    if not task.done():
                        task.cancel()
                if self.pending:
                    await asyncio.gather(*self.pending, return_exceptions=True)
    return wrapped


class MCPFeatureTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = tempfile.TemporaryDirectory(prefix='relay-mcp-features-')
        cls.fixture_root = Path(cls.work.name).resolve()
        cls.db = cls.fixture_root / 'relay.db'
        cls.admin_key = secrets.token_urlsafe(32)
        key_file = cls.fixture_root / 'admin-key'
        key_file.write_text(cls.admin_key)
        key_file.chmod(0o600)
        cls.service_log = cls.fixture_root / 'service.log'
        cls.log_handle = cls.service_log.open('wb')
        cls.process = None
        cls.addClassCleanup(cls.stop_service)
        # Hand uvicorn an already-bound socket to avoid port-selection races.
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen(128)
            cls.host = '127.0.0.1:' + str(listener.getsockname()[1])
            cls.base = 'http://' + cls.host
            environment = {**os.environ, 'RELAY_DB': str(cls.db),
                           'RELAY_ADMIN_FILE': str(key_file), 'RELAY_HOST': cls.host,
                           'RELAY_ORIGIN': cls.base, 'PYTHONUNBUFFERED': '1'}
            cls.process = subprocess.Popen(
                [sys.executable, '-m', 'uvicorn', 'relay:app', '--fd', str(listener.fileno()),
                 '--no-access-log', '--log-level', 'warning'], cwd=ROOT, env=environment,
                stdout=cls.log_handle, stderr=subprocess.STDOUT,
                pass_fds=(listener.fileno(),),
            )
        deadline = time.monotonic() + 20
        with httpx.Client(base_url=cls.base, timeout=0.5, trust_env=False) as client:
            while time.monotonic() < deadline:
                if cls.process.poll() is not None:
                    raise RuntimeError('isolated relay exited: ' + cls.service_log.read_text()[-6000:])
                try:
                    if client.get('/healthz').status_code == 200:
                        return
                except httpx.HTTPError:
                    pass
                time.sleep(0.05)
        raise RuntimeError('isolated relay did not become healthy: ' + cls.service_log.read_text()[-6000:])

    @classmethod
    def stop_service(cls):
        try:
            if cls.process is not None and cls.process.poll() is None:
                cls.process.terminate()
                try:
                    cls.process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    cls.process.kill()
                    cls.process.wait(timeout=10)
        finally:
            cls.log_handle.close()
            cls.work.cleanup()

    async def asyncSetUp(self):
        self.http = httpx.AsyncClient(base_url=self.base, timeout=10, trust_env=False)
        self.addAsyncCleanup(self.http.aclose)
        await self.req('/admin/login', 'POST', {'key': self.admin_key})
        suffix = secrets.token_hex(5)
        self.workspace, self.other_workspace = 'mcp-' + suffix, 'other-' + suffix
        self.p = '/admin/projects/' + self.workspace
        self.q = '/admin/projects/' + self.other_workspace
        for slug in (self.workspace, self.other_workspace):
            await self.req('/admin/projects', 'POST', {'slug': slug, 'name': slug}, 201)
        self.role_keys = {}
        for role, writable in (('writer', True), ('other', True), ('reader', False)):
            await self.req(self.p + '/roles', 'POST', {
                'slug': role, 'name': role, 'write_access': writable,
                'description': 'original ' + role,
            }, 201)
            self.role_keys[role] = await self.req(self.p + '/keys', 'POST', {'role': role}, 201)
        self.writer, self.writer_key = await self.agent('writer-' + suffix, ALL, both=True)
        self.worker, self.worker_key = await self.agent('worker-' + suffix, ALL)
        self.reader, self.reader_key = await self.agent('reader-' + suffix, READ)
        self.token = self.writer_key['token']
        self.worker_token = self.worker_key['token']
        self.reader_token = self.reader_key['token']

    async def req(self, path, method='GET', data=None, code=200):
        response = await self.http.request(method, path, json=data, headers={'Origin': self.base})
        self.assertEqual(response.status_code, code, f'{method} {path}: {response.status_code}')
        self.assertIn('no-store', response.headers.get('Cache-Control', ''))
        return response.json()

    async def agent(self, slug, permissions, *, both=False):
        identity = await self.req('/admin/agents', 'POST', {
            'slug': slug, 'name': slug, 'description': 'registered ' + slug,
        }, 201)
        key = await self.req('/admin/agents/' + identity['id'] + '/key', 'POST', {}, 201)
        for workspace in (self.workspace, self.other_workspace) if both else (self.workspace,):
            await self.req('/admin/projects/' + workspace + '/agents/' + identity['id'], 'PUT', {
                'permissions': permissions, 'duties': 'original duties',
            })
        return identity, key

    async def session(self, token=None, *, url_only=False):
        token = token or self.token
        cache_key = (token, url_only)
        if cache_key not in self.sessions:
            headers = {} if url_only else {'Authorization': 'Bearer ' + token}
            client = await self.stack.enter_async_context(httpx.AsyncClient(headers=headers, timeout=15, trust_env=False))
            path = '/connect/' + token + '/mcp' if url_only else '/mcp'
            read_stream, write_stream, _ = await self.stack.enter_async_context(
                streamable_http_client(self.base + path, http_client=client))
            session = await self.stack.enter_async_context(ClientSession(
                read_stream, write_stream, read_timeout_seconds=timedelta(seconds=15)))
            self.initializations[cache_key] = await session.initialize()
            self.sessions[cache_key] = session
        return self.sessions[cache_key]

    async def call(self, name, arguments=None, *, token=None, workspace=None, error=False, url_only=False):
        arguments = dict(arguments or {})
        if name != 'list_workspaces':
            arguments.setdefault('workspace', workspace or self.workspace)
        result = await (await self.session(token, url_only=url_only)).call_tool(name, arguments)
        message = '\n'.join(getattr(item, 'text', '') for item in result.content)
        self.assertEqual(bool(result.isError), error, f'{name}: {message[:1600]}')
        if error:
            return result
        value = result.structuredContent
        if value is None:
            value = json.loads(message)
        self.assertIsInstance(value, dict, name)
        return value

    async def publish(self, *, token=None, workspace=None, **changes):
        payload = {'job': 'mcp-features', 'run_id': secrets.token_hex(10), 'status': 'needs_review',
                   'title': 'MCP acceptance evidence', 'content': 'Immutable evidence', **changes}
        result = await self.call('publish_result', payload, token=token, workspace=workspace)
        return result['id'], payload

    async def detail(self, item, **kwargs):
        return await self.call('get_entry', {'id': item}, **kwargs)

    def snapshot(self, item):
        self.assertEqual(self.db.parent, self.fixture_root)
        with sqlite3.connect(self.db) as connection:
            connection.row_factory = sqlite3.Row
            row = connection.execute('SELECT * FROM entry WHERE id=?', (item,)).fetchone()
            self.assertIsNotNone(row)
            return dict(row)

    def assert_immutable(self, before, after):
        self.assertEqual({key: before[key] for key in IMMUTABLE if key in before},
                         {key: after[key] for key in IMMUTABLE if key in after})

    def workspace_metadata_snapshot(self):
        """Compare all fixture identities, grants and keys, not just the caller."""
        self.assertEqual(self.db.parent, self.fixture_root)
        tables = ('project', 'role', 'agent', 'project_agent', 'credential',
                  'agent_credential', 'identity_event')
        with sqlite3.connect(self.db.as_uri() + '?mode=ro', uri=True) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute('BEGIN')
            return {table: [dict(row) for row in connection.execute(
                f'SELECT * FROM {table} ORDER BY rowid')] for table in tables}

    async def member(self, member_id, *, member_type='agent', **kwargs):
        members = (await self.call('list_members', **kwargs))['members']
        return next(row for row in members if row['id'] == member_id and row['type'] == member_type)

    def start(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.pending.append(task)
        return task

    @protocol_case
    async def test_01_initialize_versions_and_discoverable_contract(self):
        versions = []
        for token, url_only in ((self.token, False), (self.role_keys['writer']['token'], True)):
            session = await self.session(token, url_only=url_only)
            initialized = self.initializations[(token, url_only)]
            self.assertEqual(initialized.serverInfo.name, 'project-relay')
            version = initialized.serverInfo.version
            self.assertIsInstance(version, str)
            self.assertTrue(version.strip())
            versions.append(version)
            context = await self.call('project_info', token=token, url_only=url_only)
            self.assertEqual(context['server_version'], version)
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            self.assertTrue(TOOLS <= tools.keys(), TOOLS - tools.keys())
            self.assertTrue({'kind', 'status', 'task_status', 'assignee_id', 'assignee_type',
                             'unclaimed_only', 'wait_seconds', 'after', 'limit', 'exclude_own',
                             'workspace'} <= tools['read_changes'].inputSchema['properties'].keys())
            self.assertIn('attachments', tools['publish_result'].inputSchema['properties'])
            self.assertTrue({'attachment_id', 'index', 'offset', 'limit'} <=
                            tools['read_attachment'].inputSchema['properties'].keys())
            for name in ('update_member', 'update_workspace', 'define_role', 'set_member_role'):
                self.assertFalse({'permissions', 'write_access', 'token', 'keys'} &
                                 tools[name].inputSchema['properties'].keys(), name)
        self.assertEqual(versions[0], versions[1])
        print('MCP initialize/project_info version agreement: ' + versions[0])

    @protocol_case
    async def test_02_confirmation_retains_first_identity_and_time_on_retry(self):
        item, payload = await self.publish()
        before = self.snapshot(item)
        first = await self.call('confirm_entry', {'id': item})
        self.assertEqual((first['confirmed_by_type'], first['confirmed_by']), ('agent', self.writer['id']))
        self.assertNotEqual(first['confirmed_by'], self.writer_key['id'])
        self.assertTrue(first['confirmed_at'])
        await asyncio.sleep(1.05)
        repeated = await self.call('confirm_entry', {'id': item}, token=self.worker_token)
        for field in ('confirmed_at', 'confirmed_by', 'confirmed_by_type'):
            self.assertEqual(repeated[field], first[field])
        rotated = await self.req('/admin/agents/' + self.writer['id'] + '/key', 'POST', {}, 201)
        again = await self.call('confirm_entry', {'id': item}, token=rotated['token'])
        for field in ('confirmed_at', 'confirmed_by', 'confirmed_by_type'):
            self.assertEqual(again[field], first[field])
        self.assertEqual(await self.call('publish_result', payload, token=rotated['token']),
                         {'id': item, 'duplicate': True})
        self.assert_immutable(before, self.snapshot(item))

    @protocol_case
    async def test_03_confirmation_legacy_identity_readonly_scope_and_spoof_guards(self):
        item, _ = await self.publish()
        before = self.snapshot(item)
        for token in (self.reader_token, self.role_keys['reader']['token']):
            await self.call('confirm_entry', {'id': item}, token=token, error=True)
        await self.call('confirm_entry', {'id': item}, workspace=self.other_workspace, error=True)
        await self.call('confirm_entry', {'id': item}, token=self.role_keys['writer']['token'],
                        workspace=self.other_workspace, error=True)
        await self.call('confirm_entry', {'id': 9_999_999}, error=True)
        self.assertEqual(self.snapshot(item), before)
        first = await self.call('confirm_entry', {'id': item}, token=self.role_keys['other']['token'], url_only=True)
        self.assertEqual((first['confirmed_by_type'], first['confirmed_by']), ('role', 'other'))
        self.assert_immutable(before, self.snapshot(item))
        spoof_item, _ = await self.publish()
        spoof_before = self.snapshot(spoof_item)
        attempt = await (await self.session()).call_tool('confirm_entry', {
            'id': spoof_item, 'workspace': self.workspace,
            'confirmed_by': self.worker['id'], 'confirmed_by_type': 'admin',
        })
        if attempt.isError:
            self.assertEqual(self.snapshot(spoof_item), spoof_before)
        else:
            confirmed = await self.detail(spoof_item)
            self.assertEqual((confirmed['confirmed_by_type'], confirmed['confirmed_by']),
                             ('agent', self.writer['id']))
            self.assert_immutable(spoof_before, self.snapshot(spoof_item))

    @protocol_case
    async def test_04_roles_can_be_defined_updated_and_read_without_granting_write(self):
        await self.call('define_role', {'slug': 'reviewer', 'name': 'Reviewer', 'description': 'Review evidence'})
        roles = (await self.call('list_roles'))['roles']
        reviewer = next(row for row in roles if row['slug'] == 'reviewer')
        self.assertEqual((reviewer['name'], reviewer['description']), ('Reviewer', 'Review evidence'))
        self.assertFalse(reviewer['write_access'])
        await self.call('define_role', {'slug': 'reviewer', 'name': 'Evidence reviewer', 'description': 'Updated duties'})
        await self.call('define_role', {'slug': 'writer', 'name': 'Writer renamed', 'description': 'Still writable'})
        roles = (await self.call('list_roles', token=self.reader_token))['roles']
        self.assertEqual(sum(row['slug'] == 'reviewer' for row in roles), 1)
        self.assertEqual(next(row for row in roles if row['slug'] == 'reviewer')['description'], 'Updated duties')
        self.assertTrue(next(row for row in roles if row['slug'] == 'writer')['write_access'])
        self.assertEqual(next(row for row in roles if row['slug'] == 'writer')['name'], 'Writer renamed')
        for token in (self.reader_token, self.role_keys['reader']['token']):
            await self.call('define_role', {'slug': 'forbidden', 'name': 'Forbidden'}, token=token, error=True)
        await (await self.session()).call_tool('define_role', {
            'workspace': self.workspace, 'slug': 'escalate', 'name': 'Escalate', 'write_access': True,
        })
        definitions = (await self.call('list_roles'))['roles']
        self.assertFalse(any(row['slug'] == 'escalate' and row['write_access'] for row in definitions))
        await self.call('list_roles', token=self.worker_token, workspace=self.other_workspace, error=True)
        self.assertNotIn('reviewer', {row['slug'] for row in (await self.call('list_roles', workspace=self.other_workspace))['roles']})
        visible = json.dumps(await self.call('list_roles'))
        self.assertNotIn(self.token, visible)
        self.assertNotIn('digest', visible)

    @protocol_case
    async def test_05_member_role_assignments_allow_real_agent_claim_and_can_be_cleared(self):
        await self.call('define_role', {'slug': 'reviewer', 'name': 'Reviewer'})
        await self.call('set_member_role', {'member_id': self.worker['id'], 'role_slug': 'reviewer'})
        self.assertEqual((await self.member(self.worker['id']))['role'], 'reviewer')
        item, _ = await self.publish(kind='task', assignee_type='role', assignee_id='reviewer')
        await self.call('claim_task', {'id': item}, error=True)
        claimed = await self.call('claim_task', {'id': item}, token=self.worker_token)
        self.assertEqual((claimed['claimed_by_type'], claimed['claimed_by_id']), ('agent', self.worker['id']))
        self.assertEqual((claimed['assignee_type'], claimed['assignee_id']), ('role', 'reviewer'))
        await self.call('release_task', {'id': item}, token=self.worker_token)
        await self.call('set_member_role', {'member_id': self.worker['id'], 'role_slug': None})
        self.assertIsNone((await self.member(self.worker['id']))['role'])
        await self.call('claim_task', {'id': item}, token=self.worker_token, error=True)
        await self.call('set_member_role', {'member_id': self.worker['id'], 'role_slug': 'missing-role'}, error=True)
        await self.call('set_member_role', {'member_id': self.worker['id'], 'role_slug': 'writer'},
                        workspace=self.other_workspace, error=True)
        await self.call('set_member_role', {'member_id': self.worker['id'], 'role_slug': 'writer'},
                        token=self.reader_token, error=True)
        await self.call('set_member_role', {'member_id': self.reader['id'], 'role_slug': 'reviewer'})
        await self.call('claim_task', {'id': item}, token=self.reader_token, error=True)
        self.assertEqual((await self.member(self.reader['id']))['permissions'], READ)

    @protocol_case
    async def test_06_member_and_workspace_metadata_edits_preserve_grants_and_keys(self):
        admin_path = '/admin/agents/' + self.writer['id']
        before = await self.req(admin_path)
        await self.call('update_member', {'member_id': self.writer['id'],
                                         'description': 'Shared global description', 'duties': 'Workspace-specific duties'})
        here = await self.member(self.writer['id'])
        there = await self.member(self.writer['id'], workspace=self.other_workspace)
        self.assertEqual(here['description'], 'Shared global description')
        self.assertEqual(there['description'], 'Shared global description')
        self.assertEqual(here['duties'], 'Workspace-specific duties')
        self.assertEqual(there['duties'], 'original duties')
        self.assertEqual(set(here['permissions']), set(ALL))
        await self.call('update_member', {'member_id': 'writer', 'member_type': 'role',
                                         'description': 'Legacy role description'})
        legacy = await self.member('writer', member_type='role')
        self.assertEqual(legacy['description'], 'Legacy role description')
        self.assertTrue(legacy['write_access'])
        await self.call('update_workspace', {'description': 'Explicit collaboration context'})
        self.assertEqual((await self.call('project_info'))['project']['description'], 'Explicit collaboration context')
        self.assertEqual((await self.call('project_info', workspace=self.other_workspace))['project']['description'], '')
        after = await self.req(admin_path)
        self.assertEqual(after['keys'], before['keys'])
        self.assertEqual({row['project']: row['permissions'] for row in after['bindings']},
                         {row['project']: row['permissions'] for row in before['bindings']})
        await self.call('update_member', {'member_id': self.writer['id'], 'description': '', 'duties': ''})
        self.assertEqual((await self.member(self.writer['id']))['description'], '')
        self.assertEqual((await self.member(self.writer['id']))['duties'], '')

    @protocol_case
    async def test_07_metadata_tools_enforce_readonly_scope_and_never_expose_privilege_edits(self):
        before = await self.req('/admin/agents/' + self.reader['id'])
        for tool, arguments in (
            ('update_member', {'member_id': self.reader['id'], 'description': 'forbidden'}),
            ('update_workspace', {'description': 'forbidden'}),
            ('set_member_role', {'member_id': self.reader['id'], 'role_slug': 'writer'}),
        ):
            for token in (self.reader_token, self.role_keys['reader']['token']):
                await self.call(tool, arguments, token=token, error=True)
            await self.call(tool, arguments, token=self.worker_token, workspace=self.other_workspace, error=True)
        for arguments in (
            {'member_id': self.reader['id'], 'permissions': ALL},
            {'member_id': self.reader['id'], 'write_access': True},
            {'member_id': self.reader['id'], 'token': self.token},
            {'member_id': self.reader['id'], 'keys': ['forged']},
        ):
            await (await self.session()).call_tool('update_member', {
                'workspace': self.workspace, 'description': before['agent']['description'], **arguments,
            })
        await (await self.session()).call_tool('update_workspace', {
            'workspace': self.workspace, 'description': 'Allowed description edit', 'permissions': ALL,
        })
        after = await self.req('/admin/agents/' + self.reader['id'])
        self.assertEqual(after['agent'], before['agent'])
        self.assertEqual({row['project']: row['permissions'] for row in after['bindings']},
                         {row['project']: row['permissions'] for row in before['bindings']})
        self.assertEqual(after['keys'], before['keys'])

    async def filtered(self, filters, *, limit=2):
        result, after = [], 0
        for _ in range(100):
            page = await self.call('read_changes', {**filters, 'after': after, 'limit': limit})
            ids = [item['id'] for item in page['items']]
            self.assertEqual(ids, sorted(ids))
            self.assertLessEqual(len(ids), limit)
            self.assertTrue(all(item > after for item in ids))
            self.assertFalse(set(ids) & set(result))
            result.extend(ids)
            if ids:
                self.assertEqual(page['next_after'], ids[-1])
            if not page['has_more']:
                return result
            self.assertTrue(ids, 'has_more without advancing the filtered cursor')
            self.assertGreater(page['next_after'], after)
            after = page['next_after']
        self.fail('filtered pagination never terminated')

    @protocol_case
    async def test_08_combined_filters_and_pagination_have_no_omissions_or_duplicates(self):
        # Expected values are recorded from fixture intent, independently of
        # the server's returned status/filter fields.
        specifications = [
            ('output', 'result', None, None, None, True),
            ('output', 'failed', None, None, None, False),
            ('output', 'no_change', None, None, None, True),
            ('output', 'needs_review', None, None, None, False),
            ('task', 'needs_review', 'role', 'writer', 'open', True),
            ('task', 'result', None, None, 'claimed', False),
            ('task', 'needs_review', 'agent', self.worker['id'], 'done', True),
            ('task', 'failed', 'role', 'other', 'open', False),
            ('task', 'no_change', None, None, 'open', True),
            ('task', 'result', 'agent', self.writer['id'], 'open', True),
            ('output', 'result', 'agent', self.worker['id'], None, False),
            ('task', 'needs_review', None, None, 'done', False),
        ]
        known = []
        for index, (kind, status, assignee_type, assignee_id, task_status, own) in enumerate(specifications):
            item, _ = await self.publish(token=self.token if own else self.worker_token,
                                         kind=kind, status=status, assignee_type=assignee_type, assignee_id=assignee_id)
            known.append(dict(id=item, kind=kind, status=status, assignee_type=assignee_type,
                              assignee_id=assignee_id, task_status=task_status, own=own))
            if task_status in ('claimed', 'done') or index == 8:
                claimant = self.token if index == 11 else self.worker_token
                await self.call('claim_task', {'id': item}, token=claimant)
                if task_status == 'done':
                    await self.call('complete_task', {'id': item}, token=claimant)
                elif index == 8:
                    await self.call('release_task', {'id': item}, token=claimant)
        await self.publish(workspace=self.other_workspace, kind='task', status='needs_review')
        filters = [{}, {'exclude_own': True}, {'kind': 'output'}, {'kind': 'task'}]
        filters += [{'status': status} for status in ('result', 'no_change', 'failed', 'needs_review')]
        filters += [{'task_status': status} for status in ('open', 'claimed', 'done')]
        filters += [
            {'kind': 'task', 'unclaimed_only': True},
            {'kind': 'task', 'unclaimed_only': True, 'exclude_own': True},
            {'assignee_type': 'role'}, {'assignee_id': self.worker['id']},
            {'assignee_type': 'agent', 'assignee_id': self.worker['id']},
            {'kind': 'task', 'status': 'needs_review', 'task_status': 'done',
             'assignee_type': 'agent', 'assignee_id': self.worker['id']},
            {'kind': 'task', 'task_status': 'open', 'assignee_type': 'role', 'unclaimed_only': True},
            {'kind': 'output', 'status': 'needs_review', 'exclude_own': True},
            {'kind': 'task', 'status': 'result', 'task_status': 'open',
             'assignee_type': 'agent', 'assignee_id': self.writer['id']},
        ]
        for query in filters:
            with self.subTest(filters=query):
                expected = [row['id'] for row in known if
                            all(row[key] == value for key, value in query.items()
                                if key not in ('exclude_own', 'unclaimed_only')) and
                            (not query.get('exclude_own') or not row['own']) and
                            (not query.get('unclaimed_only') or row['task_status'] == 'open')]
                self.assertEqual(await self.filtered(query), expected)
        page = await self.call('read_changes', {'after': known[5]['id'], 'limit': 1, 'kind': 'task', 'task_status': 'open'})
        self.assertEqual([row['id'] for row in page['items']], [known[7]['id']])
        self.assertTrue(page['has_more'])

    @protocol_case
    async def test_09_filters_validate_values_and_global_workspace_is_required(self):
        for query in ({'kind': 'memo'}, {'status': 'done'}, {'task_status': 'blocked'},
                      {'assignee_type': 'person'}, {'wait_seconds': -1}, {'wait_seconds': 31},
                      {'limit': 0}, {'limit': 101}, {'after': -1}):
            await self.call('read_changes', query, error=True)
        session = await self.session()
        result = await session.call_tool('read_changes', {'wait_seconds': 0})
        self.assertTrue(result.isError, 'global keys must explicitly select a workspace')
        await self.call('read_changes', token=self.worker_token, workspace=self.other_workspace, error=True)

    @protocol_case
    async def test_10_claim_release_reclaim_complete_preserves_payload_and_links_results(self):
        item, payload = await self.publish(kind='task', status='needs_review', priority=3,
                                           due_at='2031-01-02T03:04:05+08:00')
        before = self.snapshot(item)
        opened = await self.detail(item)
        self.assertEqual(opened['task_status'], 'open')
        self.assertEqual(opened['priority'], 3)
        self.assertEqual(opened['due_at'], '2031-01-01T19:04:05+00:00')
        self.assertEqual(await self.call('publish_result', {**payload, 'due_at': opened['due_at']}),
                         {'id': item, 'duplicate': True})
        claimed = await self.call('claim_task', {'id': item}, token=self.worker_token)
        self.assertEqual(claimed['task_status'], 'claimed')
        retried = await self.call('claim_task', {'id': item}, token=self.worker_token)
        self.assertEqual(retried['claimed_at'], claimed['claimed_at'])
        released = await self.call('release_task', {'id': item}, token=self.worker_token)
        self.assertEqual(released['task_status'], 'open')
        for field in ('claimed_by_type', 'claimed_by_id', 'claimed_at', 'claim_source'):
            self.assertIsNone(released[field])
        await self.call('claim_task', {'id': item})
        result_a, _ = await self.publish(status='result', input_ids=[item], title='First task result')
        result_b, _ = await self.publish(status='no_change', input_ids=[item], title='Second task result')
        completed = await self.call('complete_task', {'id': item, 'result_ids': [result_b, result_a]})
        self.assertEqual(completed['task_status'], 'done')
        self.assertEqual(set(completed['result_ids']), {result_a, result_b})
        self.assertEqual(completed['status'], 'needs_review')
        for result_id in (result_a, result_b):
            self.assertIn(item, (await self.detail(result_id))['input_ids'])
        finished = self.snapshot(item)
        retry = await self.call('complete_task', {'id': item, 'result_ids': [result_a, result_b]})
        self.assertEqual(retry, completed)
        self.assertEqual(self.snapshot(item), finished)
        self.assertEqual(await self.call('publish_result', payload), {'id': item, 'duplicate': True})
        self.assert_immutable(before, self.snapshot(item))
        await self.call('release_task', {'id': item}, error=True)
        await self.call('claim_task', {'id': item}, error=True)
        self.assertEqual((await self.detail(item))['task_status'], 'done')

    @protocol_case
    async def test_11_task_transitions_reject_unclaimed_outputs_wrong_members_and_readonly(self):
        for changes in ({'priority': -1}, {'priority': 6}, {'due_at': '2031-01-02T03:04:05'},
                        {'due_at': 'not-a-date'}, {'due_at': '2031-99-99T00:00:00Z'},
                        {'kind': 'output', 'priority': 1}, {'kind': 'output', 'due_at': '2031-01-02T00:00:00Z'}):
            await self.call('publish_result', {
                'job': 'invalid-task-schedule', 'run_id': secrets.token_hex(8), 'status': 'needs_review',
                'title': 'Invalid task schedule', 'kind': 'task', **changes,
            }, error=True)
        item, _ = await self.publish(kind='task')
        output, _ = await self.publish(kind='output')
        before = self.snapshot(item)
        for name in ('release_task', 'complete_task'):
            await self.call(name, {'id': item}, error=True)
            await self.call(name, {'id': output}, error=True)
            await self.call(name, {'id': 9_999_999}, error=True)
        self.assertEqual(self.snapshot(item), before)
        await self.call('claim_task', {'id': item}, token=self.worker_token)
        claimed = self.snapshot(item)
        for name in ('release_task', 'complete_task'):
            await self.call(name, {'id': item}, error=True)
            await self.call(name, {'id': item}, token=self.reader_token, error=True)
            await self.call(name, {'id': item}, workspace=self.other_workspace, error=True)
            await self.call(name, {'id': item, 'claimed_by_id': self.worker['id']}, error=True)
            self.assertEqual(self.snapshot(item), claimed)
        await self.call('complete_task', {'id': item}, token=self.worker_token)
        await self.call('complete_task', {'id': item}, error=True)
        await self.call('complete_task', {'id': item}, token=self.worker_token)
        self.assertEqual((await self.detail(item))['result_ids'], [])

    @protocol_case
    async def test_12_completion_references_require_same_workspace_outputs_and_retry_consistency(self):
        item, _ = await self.publish(kind='task')
        other_task, _ = await self.publish(kind='task')
        outside, _ = await self.publish(workspace=self.other_workspace, status='result')
        result, _ = await self.publish(status='result', input_ids=[item])
        second, _ = await self.publish(status='result', input_ids=[item])
        unrelated, _ = await self.publish(status='result', input_ids=[])
        await self.call('claim_task', {'id': item})
        claimed = self.snapshot(item)
        for invalid in ([outside], [other_task], [9_999_999], [item], [unrelated]):
            await self.call('complete_task', {'id': item, 'result_ids': invalid}, error=True)
            self.assertEqual(self.snapshot(item), claimed)
        completed = await self.call('complete_task', {'id': item, 'result_ids': [result]})
        await self.call('complete_task', {'id': item, 'result_ids': [second]}, error=True)
        self.assertEqual(await self.detail(item), completed)
        self.assert_immutable(claimed, self.snapshot(item))

    @protocol_case
    async def test_13_concurrent_protocol_claims_have_one_owner(self):
        item, _ = await self.publish(kind='task')
        contenders = [await self.session(token) for token in (self.token, self.worker_token, self.role_keys['writer']['token'])]
        gate = asyncio.Event()
        async def attempt(session):
            await gate.wait()
            return await session.call_tool('claim_task', {'id': item, 'workspace': self.workspace})
        attempts = [self.start(attempt(session)) for session in contenders]
        gate.set()
        results = await asyncio.gather(*attempts)
        self.assertEqual(sum(not result.isError for result in results), 1)
        owner = await self.detail(item)
        self.assertEqual(owner['task_status'], 'claimed')
        self.assertTrue(owner['claimed_at'])
        winner = next(index for index, result in enumerate(results) if not result.isError)
        retry = await contenders[winner].call_tool('claim_task', {'id': item, 'workspace': self.workspace})
        self.assertFalse(retry.isError)
        retried = retry.structuredContent or json.loads(retry.content[0].text)
        self.assertEqual(retried['claimed_at'], owner['claimed_at'])

    async def download(self, item, expected, *, selector=None, limit=65_539, token=None):
        offset, pieces = 0, []
        for _ in range(100):
            chunk = await self.call('read_attachment', {'id': item, **(selector or {}), 'offset': offset, 'limit': limit}, token=token)
            data = base64.b64decode(chunk['base64'], validate=True)
            self.assertEqual(chunk['total_size'], len(expected))
            self.assertLessEqual(len(data), limit)
            self.assertEqual(data, expected[offset:offset + limit])
            pieces.append(data)
            if chunk['eof']:
                self.assertEqual(offset + len(data), len(expected))
                self.assertIn(chunk['next_offset'], (None, len(expected)))
                break
            self.assertTrue(data)
            self.assertEqual(chunk['next_offset'], offset + len(data))
            offset = chunk['next_offset']
        else:
            self.fail('attachment chunk pagination never reached EOF')
        downloaded = b''.join(pieces)
        self.assertEqual(hashlib.sha256(downloaded).hexdigest(), hashlib.sha256(expected).hexdigest())
        return len(pieces)

    @protocol_case
    async def test_14_multiple_attachments_publish_chunk_read_and_sha256_round_trip(self):
        small = '第一份证据\n'.encode() + b'\x00\xff'
        large = bytes(range(256)) * 1701 + b'large attachment end\x00'
        self.assertGreater(len(large), 256_000)
        attachments = [{'file_name': name, 'file_base64': base64.b64encode(blob).decode()}
                       for name, blob in (('证据.txt', small), ('large-evidence.bin', large))]
        item, payload = await self.publish(status='result', attachments=attachments)
        detail = await self.detail(item)
        self.assertEqual([row['file_name'] for row in detail['attachments']], ['证据.txt', 'large-evidence.bin'])
        self.assertEqual(len(detail['attachments']), 2)
        self.assertEqual(await self.call('publish_result', payload), {'id': item, 'duplicate': True})
        first = await self.call('read_attachment', {'id': item})
        self.assertEqual(base64.b64decode(first['base64'], validate=True), small)
        self.assertTrue(first['eof'])
        count = await self.download(item, large, selector={'index': 1})
        self.assertGreater(count, 1)
        metadata = detail['attachments'][1]
        self.assertIn('id', metadata)
        await self.download(item, large, selector={'attachment_id': metadata['id']}, limit=113_117)
        await self.download(item, small, selector={'attachment_id': detail['attachments'][0]['id']})
        eof = await self.call('read_attachment', {'id': item, 'index': 1, 'offset': len(large), 'limit': 1})
        self.assertEqual(eof['base64'], '')
        self.assertTrue(eof['eof'])
        changed = {**payload, 'attachments': [attachments[0], {**attachments[1], 'file_name': 'different.bin'}]}
        await self.call('publish_result', changed, error=True)
        self.assertEqual(len((await self.detail(item))['attachments']), 2)
        print('MCP attachment SHA256 verified: 2 files, large_bytes=' + str(len(large)) + ', chunks=' + str(count))

    @protocol_case
    async def test_15_legacy_single_attachment_remains_readable_and_chunkable(self):
        for name, blob in (('legacy.txt', b'legacy evidence\x00\xff'), ('legacy-large.bin', b'old-format\x00' * 31_001)):
            item, payload = await self.publish(status='result', file_name=name,
                                              file_base64=base64.b64encode(blob).decode())
            detail = await self.detail(item)
            self.assertEqual(detail['file_name'], name)
            self.assertEqual(detail['file_size'], len(blob))
            self.assertEqual(len(detail['attachments']), 1)
            await self.download(item, blob)
            self.assertEqual(await self.call('publish_result', payload), {'id': item, 'duplicate': True})
            if len(blob) < 256_000:
                old = await self.call('read_attachment', {'id': item}, token=self.role_keys['writer']['token'], url_only=True)
                self.assertEqual((old['file_name'], base64.b64decode(old['base64'])), (name, blob))

    @protocol_case
    async def test_16_attachment_selectors_permissions_and_validation(self):
        attachment = {'file_name': 'proof.bin', 'file_base64': base64.b64encode(b'evidence\x00').decode()}
        item, _ = await self.publish(attachments=[attachment])
        other, _ = await self.publish(attachments=[attachment])
        foreign_attachment = (await self.detail(other))['attachments'][0]['id']
        for arguments in ({'offset': -1}, {'limit': 0}, {'limit': 256_001}, {'index': -1},
                          {'index': 1}, {'attachment_id': foreign_attachment}, {'offset': 10_000},
                          {'attachment_id': (await self.detail(item))['attachments'][0]['id'], 'index': 0}):
            await self.call('read_attachment', {'id': item, **arguments}, error=True)
        await self.call('read_attachment', {'id': item}, token=self.reader_token, error=True)
        await self.call('read_attachment', {'id': item}, workspace=self.other_workspace, error=True)
        await self.req(self.p + '/agents/' + self.worker['id'], 'PUT', {'permissions': WRITE})
        await self.call('publish_result', {'job': 'no-file-grant', 'run_id': 'once', 'status': 'result',
                                          'title': 'No attachment grant', 'attachments': [attachment]},
                        token=self.worker_token, error=True)
        for changes in ({'attachments': [attachment] * 9},
                        {'attachments': [{'file_name': '../escape', 'file_base64': attachment['file_base64']}]},
                        {'attachments': [{'file_name': 'bad.bin', 'file_base64': '!invalid!'}]},
                        {'attachments': [attachment], 'file_name': 'legacy.bin', 'file_base64': attachment['file_base64']}):
            await self.call('publish_result', {'job': 'invalid-files', 'run_id': secrets.token_hex(8),
                                              'status': 'result', 'title': 'Invalid attachment', **changes}, error=True)

    @protocol_case
    async def test_17_long_poll_wakes_on_publish_without_blocking_other_requests(self):
        await self.session(self.worker_token)
        await self.session()
        baseline, _ = await self.publish()
        waiting = self.start(self.call('read_changes', {'after': baseline, 'wait_seconds': 6}, token=self.worker_token))
        await asyncio.sleep(0.2)
        self.assertFalse(waiting.done(), 'long poll returned before a matching new entry')
        started = time.monotonic()
        await asyncio.wait_for(self.call('project_info'), timeout=1.5)
        item, _ = await asyncio.wait_for(self.publish(title='Wake the pending reader'), timeout=1.5)
        published_at = time.monotonic()
        page = await asyncio.wait_for(waiting, timeout=1.5)
        self.assertEqual([row['id'] for row in page['items']], [item])
        self.assertEqual(page['next_after'], item)
        self.assertLess(published_at - started, 1.5, 'waiting reader blocked concurrent requests')
        self.assertLess(time.monotonic() - published_at, 1.5, 'new entry failed to wake reader promptly')

    @protocol_case
    async def test_18_long_poll_timeout_zero_wait_and_filtered_wakeup(self):
        baseline, _ = await self.publish()
        started = time.monotonic()
        zero = await self.call('read_changes', {'after': baseline, 'wait_seconds': 0})
        self.assertEqual(zero['items'], [])
        self.assertLess(time.monotonic() - started, 1)
        started = time.monotonic()
        expired = await self.call('read_changes', {'after': baseline, 'wait_seconds': 1})
        elapsed = time.monotonic() - started
        self.assertEqual(expired['items'], [])
        self.assertGreaterEqual(elapsed, 0.8)
        self.assertLess(elapsed, 2.5)
        self.assertFalse(expired['has_more'])
        waiting = self.start(self.call('read_changes', {'after': baseline, 'wait_seconds': 6,
                                                       'kind': 'task', 'unclaimed_only': True}))
        await asyncio.sleep(0.15)
        await self.publish(kind='output')
        await asyncio.sleep(0.15)
        self.assertFalse(waiting.done(), 'nonmatching entry ended a filtered long poll')
        task, _ = await self.publish(kind='task')
        page = await asyncio.wait_for(waiting, timeout=1.5)
        self.assertEqual([row['id'] for row in page['items']], [task])

    @protocol_case
    async def test_19_pending_long_poll_rechecks_binding_revocation_before_returning_data(self):
        await self.session(self.worker_token)
        baseline, _ = await self.publish()
        waiting = self.start(self.call('read_changes', {'after': baseline, 'wait_seconds': 6},
                                       token=self.worker_token, error=True))
        await asyncio.sleep(0.2)
        self.assertFalse(waiting.done())
        await asyncio.wait_for(self.req(self.p + '/agents/' + self.worker['id'], 'DELETE'), timeout=1.5)
        marker = 'private-after-binding-revocation-' + secrets.token_hex(8)
        await self.publish(title=marker)
        denied = await asyncio.wait_for(waiting, timeout=1.5)
        self.assertNotIn(marker, denied.model_dump_json())
        await self.call('read_changes', token=self.worker_token, error=True)

    @protocol_case
    async def test_20_pending_long_poll_rechecks_credential_revocation_before_returning_data(self):
        await self.session(self.worker_token)
        baseline, _ = await self.publish()
        waiting = self.start(self.call('read_changes', {'after': baseline, 'wait_seconds': 6},
                                       token=self.worker_token, error=True))
        await asyncio.sleep(0.2)
        self.assertFalse(waiting.done())
        await asyncio.wait_for(self.req('/admin/agents/' + self.worker['id'] + '/revoke', 'POST', {}), timeout=1.5)
        marker = 'private-after-key-revocation-' + secrets.token_hex(8)
        await self.publish(title=marker)
        denied = await asyncio.wait_for(waiting, timeout=1.5)
        self.assertNotIn(marker, denied.model_dump_json())
        response = await self.http.get('/api/v1/workspaces/' + self.workspace + '/entries',
                                       headers={'Authorization': 'Bearer ' + self.worker_token})
        self.assertEqual(response.status_code, 401)

    @protocol_case
    async def test_21_multiple_maximum_files_cross_old_request_cap_and_keep_size_limits(self):
        first = (b'first-proof\x00' * 181_819)[:2_000_000]
        second = (bytes(range(256)) * 7_813)[:2_000_000]
        self.assertEqual((len(first), len(second)), (2_000_000, 2_000_000))
        attachments = [{'file_name': name, 'file_base64': base64.b64encode(blob).decode()}
                       for name, blob in (('maximum-a.bin', first), ('maximum-b.bin', second))]
        self.assertGreater(len(json.dumps(attachments).encode()), 5_300_000)
        item, _ = await self.publish(status='result', attachments=attachments)
        manifest = (await self.detail(item))['attachments']
        self.assertEqual(len(manifest), 2)
        for index, blob in enumerate((first, second)):
            for offset in (0, len(blob) - 32_003):
                chunk = await self.call('read_attachment', {
                    'id': item, 'index': index, 'offset': offset, 'limit': 32_003,
                })
                actual = base64.b64decode(chunk['base64'], validate=True)
                expected = blob[offset:offset + 32_003]
                self.assertEqual(chunk['total_size'], 2_000_000)
                self.assertEqual(hashlib.sha256(actual).digest(), hashlib.sha256(expected).digest())
        tiny = [{'file_name': 'piece-' + str(index) + '.txt',
                 'file_base64': base64.b64encode(('piece-' + str(index)).encode()).decode()}
                for index in range(8)]
        eight, _ = await self.publish(attachments=tiny)
        self.assertEqual(len((await self.detail(eight))['attachments']), 8)
        await self.call('publish_result', {
            'job': 'too-large-file', 'run_id': 'once', 'status': 'result', 'title': 'Per-file cap',
            'attachments': [{'file_name': 'too-large.bin',
                             'file_base64': base64.b64encode(first + b'x').decode()}],
        }, error=True)
        print('MCP request body above 5.3 MB accepted; 2 x 2,000,000-byte files and 8-file boundary verified')

    @protocol_case
    async def test_22_workspace_context_schema_is_discoverable_and_defaults_are_empty(self):
        expected = {'slug': self.workspace, 'name': self.workspace,
                    'description': '', 'goal': '', 'conventions': ''}
        for token, url_only in ((self.token, False), (self.role_keys['writer']['token'], False),
                                (self.role_keys['writer']['token'], True)):
            with self.subTest(legacy=token != self.token, url_only=url_only):
                session = await self.session(token, url_only=url_only)
                tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                schema = tools['update_workspace'].inputSchema
                properties = schema['properties']
                self.assertEqual(set(properties), {'description', 'workspace', 'goal', 'conventions'})
                self.assertEqual(list(properties)[:2], ['description', 'workspace'])
                for field in ('description', 'goal', 'conventions'):
                    self.assertNotIn(field, schema.get('required', []))
                    self.assertIn('default', properties[field])
                    self.assertIsNone(properties[field]['default'])
                    self.assertEqual({option.get('type') for option in properties[field]['anyOf']},
                                     {'string', 'null'})
                context = await self.call('project_info', token=token, url_only=url_only)
                self.assertEqual(context['schema_version'], 8)
                self.assertEqual(context['project'], expected)
        for token in (self.reader_token, self.role_keys['reader']['token']):
            self.assertEqual((await self.call('project_info', token=token))['project'], expected)
        admin_project = (await self.req(self.p))['project']
        self.assertEqual({field: admin_project[field] for field in expected}, expected)

    @protocol_case
    async def test_23_workspace_context_partial_updates_clear_and_isolate_without_security_changes(self):
        expected_snapshot = self.workspace_metadata_snapshot()
        projects = {row['slug']: row for row in expected_snapshot['project']}
        cases = [
            (self.workspace, {'goal': '共同目标 🎯', 'conventions': '共享约定\n保留证据'},
             {'goal': '共同目标 🎯', 'conventions': '共享约定\n保留证据'}),
            (self.workspace, {'description': None, 'goal': 'Revised goal', 'conventions': None},
             {'goal': 'Revised goal'}),
            (self.workspace, {'goal': None, 'conventions': 'Revised conventions'},
             {'conventions': 'Revised conventions'}),
            (self.workspace, {'description': 'Legacy description-only update'},
             {'description': 'Legacy description-only update'}),
            (self.other_workspace, {'goal': 'Other workspace goal', 'conventions': 'Other rules'},
             {'goal': 'Other workspace goal', 'conventions': 'Other rules'}),
            (self.workspace, {'description': None, 'goal': '', 'conventions': None}, {'goal': ''}),
            (self.workspace, {'description': None, 'goal': None, 'conventions': ''}, {'conventions': ''}),
            (self.workspace, {'description': ''}, {'description': ''}),
        ]
        for workspace, arguments, changes in cases:
            with self.subTest(workspace=workspace, fields=tuple(arguments), changes=changes):
                result = await self.call('update_workspace', arguments, workspace=workspace)
                projects[workspace].update(changes)
                expected = {field: projects[workspace][field]
                            for field in ('slug', 'name', 'description', 'goal', 'conventions')}
                self.assertEqual(result, {'project': expected})
                self.assertEqual((await self.call('project_info', workspace=workspace))['project'], expected)
                admin_project = (await self.req('/admin/projects/' + workspace))['project']
                self.assertEqual({field: admin_project[field] for field in expected}, expected)
                self.assertEqual(self.workspace_metadata_snapshot(), expected_snapshot)
        for workspace in (self.workspace, self.other_workspace):
            expected = {field: projects[workspace][field]
                        for field in ('slug', 'name', 'description', 'goal', 'conventions')}
            self.assertEqual((await self.call('project_info', workspace=workspace))['project'], expected)

    @protocol_case
    async def test_24_workspace_context_legacy_bearer_and_url_only_preserve_all_grants_and_keys(self):
        expected_snapshot = self.workspace_metadata_snapshot()
        project = next(row for row in expected_snapshot['project'] if row['slug'] == self.workspace)
        for url_only in (False, True):
            with self.subTest(url_only=url_only):
                session = await self.session(self.role_keys['writer']['token'], url_only=url_only)
                # Legacy callers may still omit workspace and send only description.
                for arguments in (
                    {'goal': 'Legacy goal ' + str(url_only), 'conventions': 'Legacy shared rules'},
                    {'description': 'Legacy description ' + str(url_only)},
                ):
                    result = await session.call_tool('update_workspace', arguments)
                    self.assertFalse(result.isError, result.model_dump_json()[:1600])
                    project.update(arguments)
                    expected = {field: project[field]
                                for field in ('slug', 'name', 'description', 'goal', 'conventions')}
                    self.assertEqual(result.structuredContent or json.loads(result.content[0].text),
                                     {'project': expected})
                    self.assertEqual((await self.call('project_info', token=self.role_keys['writer']['token'],
                                                      url_only=url_only))['project'], expected)
                    self.assertEqual(self.workspace_metadata_snapshot(), expected_snapshot)
                attempt = await session.call_tool('update_workspace', {
                    'goal': 'Only metadata may change', 'permissions': [], 'write_access': False,
                    'token': 'forged', 'keys': ['forged'],
                })
                if not attempt.isError:
                    project['goal'] = 'Only metadata may change'
                    expected = {field: project[field]
                                for field in ('slug', 'name', 'description', 'goal', 'conventions')}
                    self.assertEqual(attempt.structuredContent or json.loads(attempt.content[0].text),
                                     {'project': expected})
                self.assertEqual(self.workspace_metadata_snapshot(), expected_snapshot)
        self.assertEqual((await self.call('project_info', workspace=self.other_workspace))['project'],
                         {'slug': self.other_workspace, 'name': self.other_workspace,
                          'description': '', 'goal': '', 'conventions': ''})

    @protocol_case
    async def test_25_workspace_context_rechecks_readonly_scope_permissions_and_binding(self):
        changes = {'description': 'Must not persist', 'goal': 'Forbidden goal',
                   'conventions': 'Forbidden conventions'}
        await self.call('update_workspace', {'goal': 'Authorized goal', 'conventions': 'Authorized rules'},
                        token=self.worker_token)
        before = self.workspace_metadata_snapshot()
        for token, url_only in ((self.reader_token, False), (self.role_keys['reader']['token'], False),
                                (self.role_keys['reader']['token'], True)):
            await self.call('update_workspace', changes, token=token, url_only=url_only, error=True)
            self.assertEqual(self.workspace_metadata_snapshot(), before)
        session = await self.session()
        for selector in ({}, {'workspace': None}, {'workspace': ''}):
            result = await session.call_tool('update_workspace', {**changes, **selector})
            self.assertTrue(result.isError, 'global keys must explicitly select a valid workspace')
            self.assertEqual(self.workspace_metadata_snapshot(), before)
        for token, url_only in ((self.worker_token, False), (self.role_keys['writer']['token'], False),
                                (self.role_keys['writer']['token'], True)):
            await self.call('update_workspace', changes, token=token, url_only=url_only,
                            workspace=self.other_workspace, error=True)
            self.assertEqual(self.workspace_metadata_snapshot(), before)
        # The worker session already wrote successfully; cached authorization must not survive changes.
        for permissions in (READ, []):
            await self.req(self.p + '/agents/' + self.worker['id'], 'PUT', {'permissions': permissions})
            before = self.workspace_metadata_snapshot()
            await self.call('update_workspace', changes, token=self.worker_token, error=True)
            self.assertEqual(self.workspace_metadata_snapshot(), before)
        await self.req(self.p + '/agents/' + self.worker['id'], 'PUT', {'permissions': ALL})
        await self.call('update_workspace', {'goal': 'Write access restored'}, token=self.worker_token)
        await self.req(self.p + '/agents/' + self.worker['id'], 'DELETE')
        before = self.workspace_metadata_snapshot()
        await self.call('update_workspace', changes, token=self.worker_token, error=True)
        self.assertEqual(self.workspace_metadata_snapshot(), before)
        self.assertEqual((await self.call('project_info'))['project']['goal'], 'Write access restored')
        self.assertEqual((await self.call('project_info'))['project']['conventions'], 'Authorized rules')

    @protocol_case
    async def test_26_workspace_context_limits_types_and_empty_updates_are_atomic(self):
        maximum = {'description': '简' * 1200, 'goal': '🎯' * 2400, 'conventions': '共享约定' * 3000}
        expected_snapshot = self.workspace_metadata_snapshot()
        project = next(row for row in expected_snapshot['project'] if row['slug'] == self.workspace)
        result = await self.call('update_workspace', maximum)
        project.update(maximum)
        expected = {field: project[field]
                    for field in ('slug', 'name', 'description', 'goal', 'conventions')}
        self.assertEqual(result, {'project': expected})
        self.assertEqual((await self.call('project_info'))['project'], expected)
        self.assertEqual(self.workspace_metadata_snapshot(), expected_snapshot)
        invalid = [
            ('omitted', {}),
            ('description-null', {'description': None}),
            ('goal-null', {'goal': None}),
            ('conventions-null', {'conventions': None}),
            ('all-null', {'description': None, 'goal': None, 'conventions': None}),
            ('privilege-fields-only', {'permissions': ALL, 'keys': ['forged']}),
        ]
        for field, limit in (('description', 1200), ('goal', 2400), ('conventions', 12000)):
            for label, value in (('too-long', '界' * (limit + 1)), ('nul', 'before\x00after'),
                                 ('number', 123), ('boolean', False), ('list', []), ('object', {})):
                # Valid sibling fields must not persist when any one field is rejected.
                invalid.append((field + '-' + label, {
                    'description': 'Partial description must not persist',
                    'goal': 'Partial goal must not persist',
                    'conventions': 'Partial conventions must not persist', field: value,
                }))
        for label, arguments in invalid:
            with self.subTest(invalid=label):
                await self.call('update_workspace', arguments, error=True)
                self.assertEqual(self.workspace_metadata_snapshot(), expected_snapshot)
        self.assertEqual((await self.call('project_info'))['project'], expected)
        admin_project = (await self.req(self.p))['project']
        self.assertEqual({field: admin_project[field] for field in expected}, expected)


if __name__ == '__main__':
    unittest.main(verbosity=2)
