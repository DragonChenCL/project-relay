"""Isolated regression tests for the transactional SQLite schema migration."""
from __future__ import annotations

import concurrent.futures
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import relay_schema

LEGACY_ENTRY_COLUMNS = (
    'id,project,role,job,run_id,status,title,body,source_url,inputs,'
    'file_name,file_blob,checksum,created_at'
)
CLAIM_DEFAULTS = dict(claimed_by_type=None, claimed_by_id=None, claimed_at=None, claim_source=None)


def with_claim_defaults(table: str, rows: list[dict]) -> list[dict]:
    defaults = {
        'entry': {**CLAIM_DEFAULTS, 'confirmed_by': None, 'confirmed_by_type': None,
                  'completed_at': None, 'result_ids': '[]', 'priority': None, 'due_at': None},
        'project': {'goal': '', 'conventions': ''},
        'role': {'description': '', 'duties': ''},
        'project_agent': {'role_slug': None},
        'agent': {'archived_at': None},
        'agent_credential': {'encrypted_token': None, 'token_prefix': None},
    }.get(table, {})
    result = [{**defaults, **row} for row in rows]
    if table == 'entry':
        for row in result:
            if row.get('confirmed_at') is not None and row['confirmed_by'] is None:
                row.update(confirmed_by='admin', confirmed_by_type='admin')
    return result


def connect(path: Path) -> sqlite3.Connection:
    c = sqlite3.connect(path, timeout=20, isolation_level=None)
    c.row_factory = sqlite3.Row
    c.execute('PRAGMA foreign_keys=ON')
    return c


def create_legacy(c: sqlite3.Connection, *, archived_columns: bool, high_sequence: int = 900) -> None:
    """Create representative v0 data without calling the code under test."""
    for statement in relay_schema.LEGACY_SCHEMA.split(';'):
        if statement.strip():
            c.execute(statement)
    if archived_columns:
        c.execute('ALTER TABLE project ADD COLUMN archived_at TEXT')
        c.execute('ALTER TABLE role ADD COLUMN archived_at TEXT')

    c.execute('INSERT INTO project(slug,name,description,created_at) VALUES(?,?,?,?)',
              ('alpha', 'Alpha', 'first workspace', '2024-01-01T00:00:00+00:00'))
    c.execute('INSERT INTO project(slug,name,description,created_at) VALUES(?,?,?,?)',
              ('beta', 'Beta', 'second workspace', '2024-01-02T00:00:00+00:00'))
    c.execute('INSERT INTO role(project,slug,name,write_access) VALUES(?,?,?,?)',
              ('alpha', 'scout', 'Alpha scout', 1))
    c.execute('INSERT INTO role(project,slug,name,write_access) VALUES(?,?,?,?)',
              ('beta', 'scout', 'Beta scout', 0))
    if archived_columns:
        c.execute("UPDATE project SET archived_at='2024-02-01T00:00:00+00:00' WHERE slug='beta'")
        c.execute("UPDATE role SET archived_at='2024-02-02T00:00:00+00:00' WHERE project='beta'")

    c.execute('INSERT INTO credential(id,digest,project,role,created_at,revoked) VALUES(?,?,?,?,?,?)',
              ('aaaaaaaaaaaaaaaa', 'digest-active', 'alpha', 'scout', '2024-01-03T00:00:00+00:00', 0))
    c.execute('INSERT INTO credential(id,digest,project,role,created_at,revoked) VALUES(?,?,?,?,?,?)',
              ('bbbbbbbbbbbbbbbb', 'digest-revoked', 'beta', 'scout', '2024-01-04T00:00:00+00:00', 1))

    rows = [
        (7, 'alpha', 'scout', 'scan', 'first', 'result', 'Evidence', 'body α',
         'https://example.invalid/a', '[]', 'evidence.bin', b'\x00evidence\xff',
         'a' * 64, '2024-01-05T06:07:08+00:00'),
        (8, 'alpha', 'scout', 'review', 'second', 'needs_review', 'Follow-up', 'body β',
         None, '[7]', None, None, 'b' * 64, '2024-01-06T07:08:09+00:00'),
        (18, 'beta', 'scout', 'scan', 'first', 'failed', 'Other workspace', 'body γ',
         None, '[]', None, None, 'c' * 64, '2024-01-07T08:09:10+00:00'),
    ]
    c.executemany(
        'INSERT INTO entry(id,project,role,job,run_id,status,title,body,source_url,inputs,file_name,file_blob,checksum,created_at) '
        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)', rows)
    c.execute('UPDATE sqlite_sequence SET seq=? WHERE name=?', (high_sequence, 'entry'))


def create_v6(c: sqlite3.Connection) -> None:
    """Build a genuine v6 database, including archived and global-agent data."""
    create_legacy(c, archived_columns=True, high_sequence=1100)
    for migration in relay_schema.MIGRATIONS[:6]:
        migration(c)
    c.execute('PRAGMA user_version=6')
    c.execute("UPDATE project SET description='工作空间简介\n保留原文' WHERE slug='alpha'")
    c.execute("UPDATE role SET description='角色简介',duties='收集证据与交班' WHERE project='alpha'")
    c.executemany('INSERT INTO agent(id,slug,name,description,created_at,disabled_at) VALUES(?,?,?,?,?,?)', [
        ('a', 'agent-a', 'Active agent', 'Global description', 'registered', None),
        ('b', 'agent-b', 'Archived member', 'Historical description', 'registered', 'disabled'),
    ])
    c.executemany('''INSERT INTO agent_credential(id,digest,agent_id,created_at,expires_at,revoked)
        VALUES(?,?,?,?,?,?)''', [
        ('global-active', 'global-digest-active', 'a', 'issued', 'expires', 0),
        ('global-revoked', 'global-digest-revoked', 'b', 'issued', 'expires', 1),
    ])
    c.executemany('''INSERT INTO project_agent(
        project,agent_id,duties,permissions,created_at,updated_at,revoked_at,role_slug)
        VALUES(?,?,?,?,?,?,?,?)''', [
        ('alpha', 'a', '负责证据核验', '["entries:read","entries:write","attachments:read","attachments:write"]',
         'bound', 'updated', None, 'scout'),
        ('beta', 'b', 'Archived duties', '["entries:read"]', 'bound', 'updated', 'revoked', 'scout'),
    ])
    c.executemany('''INSERT INTO identity_event(agent_id,project,action,actor,details,created_at)
        VALUES(?,?,?,?,?,?)''', [
        ('a', 'alpha', 'bound', 'admin', '{"role_slug":"scout"}', 'bound'),
        ('b', 'beta', 'revoked', 'admin', '{"reason":"archived"}', 'revoked'),
    ])
    c.execute('''INSERT INTO entry(
        id,project,role,agent_id,job,run_id,status,title,body,source_url,inputs,checksum,created_at)
        VALUES(1001,'alpha',NULL,'a','global','rich-v6','result','Global evidence','正文与附件',
               'https://example.invalid/global','[7,8]',?,'published')''', ('d' * 64,))
    c.execute('''UPDATE entry SET kind='task',assignee_type='agent',assignee_id='a',
        claimed_by_type='agent',claimed_by_id='a',claimed_at='claimed',claim_source='self',
        confirmed_at='received',confirmed_by='scout',confirmed_by_type='role',
        completed_at='completed',result_ids='[1001]',priority=5,due_at='2026-12-05T12:00:00+00:00'
        WHERE id=8''')
    c.execute("UPDATE entry SET kind='task',assignee_type='role',assignee_id='scout',priority=0 WHERE id=18")
    import hashlib
    for position, blob in enumerate((b'\x00global\xff', '另一份附件'.encode())):
        c.execute('''INSERT INTO entry_attachment(entry_id,position,file_name,file_blob,checksum)
            VALUES(1001,?,?,?,?)''',
                  (position, f'evidence-{position}.bin', blob, hashlib.sha256(blob).hexdigest()))
    c.executemany('''INSERT INTO task_event(entry_id,action,actor_type,actor_id,result_ids,created_at)
        VALUES(8,?,?,?,?,?)''', [
        ('claimed', 'role', 'scout', '[]', 'first-claim'),
        ('released', 'role', 'scout', '[]', 'released'),
        ('claimed', 'agent', 'a', '[]', 'claimed'),
        ('completed', 'agent', 'a', '[1001]', 'completed'),
    ])
    for table, sequence in (('entry', 1200), ('entry_attachment', 1300),
                            ('identity_event', 1400), ('task_event', 1500)):
        c.execute('UPDATE sqlite_sequence SET seq=? WHERE name=?', (sequence, table))


def create_v8(c: sqlite3.Connection) -> None:
    """Build rich v8 history, including workspace context and credential metadata."""
    create_v6(c)
    for migration in relay_schema.MIGRATIONS[6:8]:
        migration(c)
    c.execute('PRAGMA user_version=8')
    c.execute("UPDATE project SET goal='目标：核验证据\n保留历史',conventions='使用稳定智能体 ID' WHERE slug='alpha'")
    c.execute("UPDATE project SET goal='归档目标',conventions='历史约定' WHERE slug='beta'")
    c.execute("UPDATE agent SET archived_at='2025-03-04T05:06:07+00:00' WHERE id='b'")
    c.execute("""UPDATE agent_credential SET encrypted_token='v8-encrypted-token',token_prefix='rly_v8'
        WHERE id='global-active'""")


def rows_as_dicts(c: sqlite3.Connection, table: str) -> list[dict]:
    return [dict(row) for row in c.execute(f'SELECT * FROM {table} ORDER BY rowid')]


def legacy_snapshot(c: sqlite3.Connection) -> dict:
    result = {}
    for table in ('project', 'role', 'credential'):
        result[table] = rows_as_dicts(c, table)
    # v0 databases without archive columns migrate them as NULL.
    for table in ('project', 'role'):
        if 'archived_at' not in {r['name'] for r in c.execute(f'PRAGMA table_info({table})')}:
            for row in result[table]:
                row['archived_at'] = None
    result['entry'] = [dict(row) for row in c.execute(
        f'SELECT {LEGACY_ENTRY_COLUMNS} FROM entry ORDER BY id')]
    return result


def table_names(c: sqlite3.Connection) -> set[str]:
    return {r['name'] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def database_snapshot(c: sqlite3.Connection) -> dict:
    return {
        'version': c.execute('PRAGMA user_version').fetchone()[0],
        'schema': [tuple(row) for row in c.execute(
            'SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name')],
        'data': {table: rows_as_dicts(c, table) for table in table_names(c)},
        'sequences': rows_as_dicts(c, 'sqlite_sequence'),
    }


class SchemaMigrationTests(unittest.TestCase):
    def assert_v2(self, c: sqlite3.Connection, expected: dict | None = None,
                  expected_archived: bool = False) -> None:
        self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], relay_schema.SCHEMA_VERSION)
        self.assertTrue({'project', 'role', 'credential', 'entry', 'agent',
                         'agent_credential', 'project_agent', 'identity_event', 'entry_read'} <= table_names(c))
        self.assertEqual(c.execute('SELECT count(*) FROM entry_read').fetchone()[0], 0)
        if expected is not None:
            for table in ('project', 'role', 'credential'):
                self.assertEqual(rows_as_dicts(c, table), with_claim_defaults(table, expected[table]), table)
            got_entries = [dict(row) for row in c.execute(
                f'SELECT {LEGACY_ENTRY_COLUMNS} FROM entry ORDER BY id')]
            self.assertEqual(got_entries, expected['entry'])
            # No role-name guessing is permitted: migrated historical authors stay legacy.
            self.assertTrue(all(r['agent_id'] is None for r in c.execute('SELECT agent_id FROM entry')))
            self.assertEqual(c.execute('SELECT count(*) FROM agent').fetchone()[0], 0)
            self.assertEqual(c.execute('SELECT count(*) FROM project_agent').fetchone()[0], 0)
            self.assertEqual(c.execute('SELECT count(*) FROM identity_event').fetchone()[0], 0)
        self.assertIn('confirmed_at', {r['name'] for r in c.execute('PRAGMA table_info(entry)')})
        self.assertTrue(all(r['confirmed_at'] is None for r in c.execute('SELECT confirmed_at FROM entry')))
        self.assertTrue(all((r['kind'], r['assignee_type'], r['assignee_id']) == ('output', None, None)
                            for r in c.execute('SELECT kind,assignee_type,assignee_id FROM entry')))
        self.assertTrue(all(dict(row) == CLAIM_DEFAULTS for row in c.execute(
            'SELECT claimed_by_type,claimed_by_id,claimed_at,claim_source FROM entry')))
        self.assertTrue(all(row['description'] == '' for row in c.execute('SELECT description FROM role')))
        project_columns = {row['name']: row for row in c.execute('PRAGMA table_info(project)')}
        for name in ('goal', 'conventions'):
            column = project_columns[name]
            self.assertEqual((column['type'], column['notnull'], column['dflt_value']), ('TEXT', 1, "''"))
            self.assertTrue(all(row[name] == '' for row in c.execute(f'SELECT {name} FROM project')))
        self.assertEqual(c.execute('SELECT count(*) FROM agent_credential').fetchone()[0], 0)
        self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])
        for table in ('project', 'role'):
            names = {r['name'] for r in c.execute(f'PRAGMA table_info({table})')}
            self.assertIn('archived_at', names)
            if not expected_archived:
                self.assertTrue(all(r['archived_at'] is None for r in c.execute(
                    f'SELECT archived_at FROM {table}')))

    def test_empty_database_and_repeated_initialization(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-empty-') as tmp:
            path = Path(tmp) / 'empty.sqlite'
            c = connect(path)
            relay_schema.migrate(c)
            self.assert_v2(c)
            first_names = table_names(c)
            relay_schema.migrate(c)
            self.assertEqual(table_names(c), first_names)
            self.assert_v2(c)
            c.close()

    def test_v0_without_archive_columns_preserves_data_and_sequence(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-v0-') as tmp:
            path = Path(tmp) / 'legacy.sqlite'
            c = connect(path)
            create_legacy(c, archived_columns=False, high_sequence=900)
            expected = legacy_snapshot(c)
            relay_schema.migrate(c)
            self.assert_v2(c, expected)
            self.assertEqual(c.execute("SELECT seq FROM sqlite_sequence WHERE name='entry'").fetchone()[0], 900)
            c.execute(
                'INSERT INTO entry(project,role,job,run_id,status,title,body,inputs,checksum,created_at) '
                'VALUES(?,?,?,?,?,?,?,?,?,?)',
                ('alpha', 'scout', 'new', 'after-migration', 'result', 'New', '', '[]', 'd' * 64,
                 '2024-02-03T00:00:00+00:00'))
            self.assertGreater(c.execute('SELECT last_insert_rowid()').fetchone()[0], 900)
            c.close()

    def test_v0_with_archive_columns_and_duplicate_role_names(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-archive-') as tmp:
            path = Path(tmp) / 'archived.sqlite'
            c = connect(path)
            create_legacy(c, archived_columns=True, high_sequence=950)
            expected = legacy_snapshot(c)
            relay_schema.migrate(c)
            self.assert_v2(c, expected, expected_archived=True)
            self.assertEqual(c.execute("SELECT archived_at FROM project WHERE slug='beta'").fetchone()[0],
                             '2024-02-01T00:00:00+00:00')
            self.assertEqual(c.execute("SELECT archived_at FROM role WHERE project='beta'").fetchone()[0],
                             '2024-02-02T00:00:00+00:00')
            self.assertEqual(c.execute('SELECT count(*) FROM role WHERE slug=?', ('scout',)).fetchone()[0], 2)
            c.close()

    def test_v1_to_v2_preserves_old_rows_without_inventing_agents(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-v1-') as tmp:
            path = Path(tmp) / 'v1.sqlite'
            c = connect(path)
            create_legacy(c, archived_columns=False, high_sequence=920)
            relay_schema.MIGRATIONS[0](c)
            c.execute('PRAGMA user_version=1')
            expected = legacy_snapshot(c)
            relay_schema.migrate(c)
            self.assert_v2(c, expected)
            self.assertEqual(c.execute("SELECT seq FROM sqlite_sequence WHERE name='entry'").fetchone()[0], 920)
            c.close()

    def test_mid_migration_failure_rolls_back_and_retry_succeeds(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-rollback-') as tmp:
            path = Path(tmp) / 'rollback.sqlite'
            c = connect(path)
            create_legacy(c, archived_columns=False, high_sequence=930)
            expected = legacy_snapshot(c)
            before_tables = table_names(c)
            original_global_agents = relay_schema.global_agents

            def fail_after_global_agents(conn: sqlite3.Connection) -> None:
                original_global_agents(conn)
                raise RuntimeError('injected migration failure')

            with mock.patch.object(relay_schema, 'MIGRATIONS',
                                   (relay_schema.MIGRATIONS[0], fail_after_global_agents)):
                with self.assertRaisesRegex(RuntimeError, 'injected migration failure'):
                    relay_schema.migrate(c)
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], 0)
            self.assertEqual(table_names(c), before_tables)
            for table in ('project', 'role'):
                self.assertNotIn('archived_at', {r['name'] for r in c.execute(f'PRAGMA table_info({table})')})
            self.assertEqual(legacy_snapshot(c), expected)
            self.assertEqual(c.execute("SELECT seq FROM sqlite_sequence WHERE name='entry'").fetchone()[0], 930)

            relay_schema.migrate(c)
            self.assert_v2(c, expected)
            c.close()

    def test_v2_confirmation_migration_preserves_both_author_types_and_sequence(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-v2-') as tmp:
            c = connect(Path(tmp) / 'v2.sqlite')
            create_legacy(c, archived_columns=False, high_sequence=960)
            for migration in relay_schema.MIGRATIONS[:2]:
                migration(c)
            c.execute('PRAGMA user_version=2')
            c.execute("INSERT INTO agent(id,slug,name,description,created_at) VALUES('a','agent-a','A','','now')")
            c.execute('''INSERT INTO entry(project,role,agent_id,job,run_id,status,title,body,inputs,file_name,file_blob,checksum,created_at)
                VALUES('alpha',NULL,'a','global','first','no_change','Global evidence','body','[]','evidence.bin',?,?,'now')''',
                      (b'\x00global\xff', 'd' * 64))
            before = {table: rows_as_dicts(c, table) for table in table_names(c)}
            sequence = c.execute("SELECT seq FROM sqlite_sequence WHERE name='entry'").fetchone()[0]
            relay_schema.migrate(c)
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], relay_schema.SCHEMA_VERSION)
            for table, rows in before.items():
                expected = [{**r, 'confirmed_at': None, 'kind': 'output', 'assignee_type': None, 'assignee_id': None} for r in rows] if table == 'entry' else rows
                self.assertEqual(rows_as_dicts(c, table), with_claim_defaults(table, expected), table)
            self.assertEqual(c.execute("SELECT seq FROM sqlite_sequence WHERE name='entry'").fetchone()[0], sequence)
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])
            c.execute("UPDATE entry SET confirmed_at='receipt-time' WHERE id=7")
            relay_schema.migrate(c)
            self.assertEqual(c.execute('SELECT confirmed_at FROM entry WHERE id=7').fetchone()[0], 'receipt-time')
            c.close()

    def test_confirmation_migration_failure_rolls_back_column_data_and_version(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-confirm-rollback-') as tmp:
            c = connect(Path(tmp) / 'v2.sqlite')
            create_legacy(c, archived_columns=False, high_sequence=970)
            for migration in relay_schema.MIGRATIONS[:2]:
                migration(c)
            c.execute('PRAGMA user_version=2')
            before = {table: rows_as_dicts(c, table) for table in table_names(c)}
            before_schema = c.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name').fetchall()

            def fail_after_confirmation(conn: sqlite3.Connection) -> None:
                relay_schema.entry_confirmation(conn)
                conn.execute("UPDATE entry SET confirmed_at='injected'")
                raise RuntimeError('injected confirmation migration failure')

            with mock.patch.object(relay_schema, 'MIGRATIONS', relay_schema.MIGRATIONS[:2] + (fail_after_confirmation,)):
                with self.assertRaisesRegex(RuntimeError, 'injected confirmation migration failure'):
                    relay_schema.migrate(c)
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], 2)
            self.assertEqual(c.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name').fetchall(), before_schema)
            self.assertNotIn('confirmed_at', {r['name'] for r in c.execute('PRAGMA table_info(entry)')})
            for table, rows in before.items():
                self.assertEqual(rows_as_dicts(c, table), rows, table)
            self.assertEqual(c.execute("SELECT seq FROM sqlite_sequence WHERE name='entry'").fetchone()[0], 970)
            relay_schema.migrate(c)
            self.assertTrue(all(r['confirmed_at'] is None for r in c.execute('SELECT confirmed_at FROM entry')))
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], relay_schema.SCHEMA_VERSION)
            c.close()

    def test_v3_assignment_migration_preserves_receipt_authors_checksum_and_sequence(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-v3-') as tmp:
            c = connect(Path(tmp) / 'v3.sqlite')
            create_legacy(c, archived_columns=True, high_sequence=980)
            for migration in relay_schema.MIGRATIONS[:3]:
                migration(c)
            c.execute('PRAGMA user_version=3')
            c.execute("UPDATE entry SET confirmed_at='received' WHERE id=8")
            before = {table: rows_as_dicts(c, table) for table in table_names(c)}
            relay_schema.migrate(c)
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], relay_schema.SCHEMA_VERSION)
            for table, rows in before.items():
                expected = [{**r, 'kind': 'output', 'assignee_type': None, 'assignee_id': None} for r in rows] if table == 'entry' else rows
                self.assertEqual(rows_as_dicts(c, table), with_claim_defaults(table, expected), table)
            self.assertEqual(c.execute("SELECT seq FROM sqlite_sequence WHERE name='entry'").fetchone()[0], 980)
            relay_schema.migrate(c)
            self.assertEqual(c.execute('SELECT confirmed_at FROM entry WHERE id=8').fetchone()[0], 'received')
            for statement in ("UPDATE entry SET kind='unknown' WHERE id=7",
                              "UPDATE entry SET assignee_type='role' WHERE id=7",
                              "UPDATE entry SET assignee_id='scout' WHERE id=7",
                              "UPDATE entry SET assignee_type='person',assignee_id='scout' WHERE id=7"):
                with self.assertRaises(sqlite3.IntegrityError):
                    c.execute(statement)
            c.execute("UPDATE entry SET kind='task',assignee_type='role',assignee_id='scout' WHERE id=7")
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])
            c.close()

    def test_assignment_migration_failure_rolls_back_every_new_column_and_version(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-assignee-rollback-') as tmp:
            c = connect(Path(tmp) / 'v3.sqlite')
            create_legacy(c, archived_columns=False, high_sequence=990)
            for migration in relay_schema.MIGRATIONS[:3]:
                migration(c)
            c.execute('PRAGMA user_version=3')
            c.execute("UPDATE entry SET confirmed_at='received' WHERE id=8")
            before = {table: rows_as_dicts(c, table) for table in table_names(c)}
            schema = c.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name').fetchall()

            def fail_after_assignment(conn: sqlite3.Connection) -> None:
                relay_schema.entry_assignment(conn)
                conn.execute("UPDATE entry SET kind='task',assignee_type='role',assignee_id='scout' WHERE id=7")
                raise RuntimeError('injected assignment migration failure')

            with mock.patch.object(relay_schema, 'MIGRATIONS', relay_schema.MIGRATIONS[:3] + (fail_after_assignment,)):
                with self.assertRaisesRegex(RuntimeError, 'injected assignment migration failure'):
                    relay_schema.migrate(c)
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], 3)
            self.assertEqual(c.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name').fetchall(), schema)
            self.assertNotIn('kind', {r['name'] for r in c.execute('PRAGMA table_info(entry)')})
            for table, rows in before.items():
                self.assertEqual(rows_as_dicts(c, table), rows, table)
            relay_schema.migrate(c)
            self.assertEqual(c.execute("SELECT seq FROM sqlite_sequence WHERE name='entry'").fetchone()[0], 990)
            self.assertEqual(c.execute('SELECT confirmed_at FROM entry WHERE id=8').fetchone()[0], 'received')
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], relay_schema.SCHEMA_VERSION)
            c.close()

    def test_v4_claim_migration_preserves_entries_assignments_receipts_and_sequence(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-v4-') as tmp:
            c = connect(Path(tmp) / 'v4.sqlite')
            create_legacy(c, archived_columns=True, high_sequence=995)
            for migration in relay_schema.MIGRATIONS[:4]:
                migration(c)
            c.execute('PRAGMA user_version=4')
            c.execute("UPDATE entry SET kind='task',assignee_type='role',assignee_id='scout',confirmed_at='received' WHERE id=8")
            before = {table: rows_as_dicts(c, table) for table in table_names(c)}
            relay_schema.migrate(c)
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], relay_schema.SCHEMA_VERSION)
            for table, rows in before.items():
                self.assertEqual(rows_as_dicts(c, table), with_claim_defaults(table, rows), table)
            self.assertEqual(c.execute("SELECT seq FROM sqlite_sequence WHERE name='entry'").fetchone()[0], 995)
            for statement in ("UPDATE entry SET claimed_by_type='role' WHERE id=8",
                              "UPDATE entry SET claimed_by_id='scout' WHERE id=8",
                              "UPDATE entry SET claimed_at='time' WHERE id=8",
                              "UPDATE entry SET claim_source='self' WHERE id=8",
                              "UPDATE entry SET claimed_by_type='person',claimed_by_id='scout',claimed_at='time',claim_source='self' WHERE id=8",
                              "UPDATE entry SET claimed_by_type='role',claimed_by_id='scout',claimed_at='time',claim_source='unknown' WHERE id=8",
                              "UPDATE entry SET claimed_by_type='role',claimed_by_id='scout',claimed_at='time',claim_source='self' WHERE id=7"):
                with self.subTest(statement=statement), self.assertRaises(sqlite3.IntegrityError):
                    c.execute(statement)
            c.execute("UPDATE entry SET claimed_by_type='role',claimed_by_id='scout',claimed_at='time',claim_source='self' WHERE id=8")
            c.execute("UPDATE role SET description='真实角色简介' WHERE project='alpha' AND slug='scout'")
            claimed = rows_as_dicts(c, 'entry')
            relay_schema.migrate(c)
            self.assertEqual(rows_as_dicts(c, 'entry'), claimed)
            self.assertEqual(c.execute("SELECT description FROM role WHERE project='alpha'").fetchone()[0], '真实角色简介')
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])
            c.close()

    def test_v4_claim_migration_failure_rolls_back_schema_data_description_and_version(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-claim-rollback-') as tmp:
            c = connect(Path(tmp) / 'v4.sqlite')
            create_legacy(c, archived_columns=True, high_sequence=996)
            for migration in relay_schema.MIGRATIONS[:4]:
                migration(c)
            c.execute('PRAGMA user_version=4')
            c.execute("UPDATE entry SET kind='task',assignee_type='role',assignee_id='scout',confirmed_at='received' WHERE id=8")
            before = {table: rows_as_dicts(c, table) for table in table_names(c)}
            schema = c.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name').fetchall()

            def fail_after_claims(conn: sqlite3.Connection) -> None:
                relay_schema.entry_claims(conn)
                conn.execute("UPDATE entry SET claimed_by_type='role',claimed_by_id='scout',claimed_at='time',claim_source='admin' WHERE id=8")
                conn.execute("UPDATE role SET description='injected'")
                raise RuntimeError('injected claim migration failure')

            with mock.patch.object(relay_schema, 'MIGRATIONS', relay_schema.MIGRATIONS[:4] + (fail_after_claims,)):
                with self.assertRaisesRegex(RuntimeError, 'injected claim migration failure'):
                    relay_schema.migrate(c)
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], 4)
            self.assertEqual(c.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name').fetchall(), schema)
            for table, rows in before.items():
                self.assertEqual(rows_as_dicts(c, table), rows, table)
            self.assertEqual(c.execute("SELECT seq FROM sqlite_sequence WHERE name='entry'").fetchone()[0], 996)
            relay_schema.migrate(c)
            for table, rows in before.items():
                self.assertEqual(rows_as_dicts(c, table), with_claim_defaults(table, rows), table)
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], relay_schema.SCHEMA_VERSION)
            c.close()

    def test_v5_collaboration_migration_preserves_bindings_blobs_receipts_and_sequence(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-v5-') as tmp:
            c = connect(Path(tmp) / 'v5.sqlite')
            create_legacy(c, archived_columns=True, high_sequence=998)
            for migration in relay_schema.MIGRATIONS[:5]:
                migration(c)
            c.execute('PRAGMA user_version=5')
            c.execute("INSERT INTO agent(id,slug,name,description,created_at) VALUES('a','agent-a','A','Global description','before')")
            c.execute("INSERT INTO project_agent(project,agent_id,duties,permissions,created_at,updated_at) VALUES('alpha','a','Duties','[\"entries:read\",\"entries:write\"]','before','later')")
            c.execute("UPDATE entry SET kind='task',claimed_by_type='role',claimed_by_id='scout',claimed_at='claimed',claim_source='self',confirmed_at='received' WHERE id=8")
            before = {table: rows_as_dicts(c, table) for table in table_names(c)}
            relay_schema.migrate(c)
            for table, rows in before.items():
                self.assertEqual(rows_as_dicts(c, table), with_claim_defaults(table, rows), table)
            receipt = c.execute('SELECT confirmed_at,confirmed_by,confirmed_by_type FROM entry WHERE id=8').fetchone()
            self.assertEqual(tuple(receipt), ('received', 'admin', 'admin'))
            attachment = c.execute('SELECT entry_id,position,file_name,file_blob,checksum FROM entry_attachment').fetchone()
            import hashlib
            self.assertEqual(tuple(attachment), (7, 0, 'evidence.bin', b'\x00evidence\xff', hashlib.sha256(b'\x00evidence\xff').hexdigest()))
            self.assertEqual(c.execute('SELECT count(*) FROM task_event').fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT seq FROM sqlite_sequence WHERE name='entry'").fetchone()[0], 998)
            c.execute("UPDATE project_agent SET role_slug='scout' WHERE project='alpha'")
            c.execute("INSERT INTO role(project,slug,name,write_access) VALUES('beta','other','Other',1)")
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute("UPDATE project_agent SET role_slug='other' WHERE project='alpha'")
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])
            snapshot = {table: rows_as_dicts(c, table) for table in table_names(c)}
            relay_schema.migrate(c)
            self.assertEqual({table: rows_as_dicts(c, table) for table in table_names(c)}, snapshot)
            c.close()

    def test_v6_agent_credential_migration_keeps_digest_only_records_unrecoverable(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-v6-') as tmp:
            c = connect(Path(tmp) / 'v6.sqlite')
            create_legacy(c, archived_columns=False, high_sequence=1001)
            for migration in relay_schema.MIGRATIONS[:6]:
                migration(c)
            c.execute('PRAGMA user_version=6')
            c.execute("INSERT INTO agent(id,slug,name,description,created_at) VALUES('a','agent-a','A','History author','before')")
            c.execute("INSERT INTO agent_credential(id,digest,agent_id,created_at,expires_at) VALUES('0123456789abcdef','digest-only','a','created','9999-01-01T00:00:00+00:00')")
            before_agent = dict(c.execute("SELECT * FROM agent WHERE id='a'").fetchone())
            before_key = dict(c.execute("SELECT * FROM agent_credential WHERE id='0123456789abcdef'").fetchone())
            relay_schema.migrate(c)
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], relay_schema.SCHEMA_VERSION)
            self.assertEqual({**before_agent, 'archived_at': None},
                             dict(c.execute("SELECT * FROM agent WHERE id='a'").fetchone()))
            self.assertEqual({**before_key, 'encrypted_token': None, 'token_prefix': None},
                             dict(c.execute("SELECT * FROM agent_credential WHERE id='0123456789abcdef'").fetchone()))
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])
            c.close()

    def test_v6_failure_rolls_back_binding_rebuild_attachments_and_receipts(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-v6-rollback-') as tmp:
            c = connect(Path(tmp) / 'v5.sqlite')
            create_legacy(c, archived_columns=False, high_sequence=999)
            for migration in relay_schema.MIGRATIONS[:5]:
                migration(c)
            c.execute('PRAGMA user_version=5')
            c.execute("UPDATE entry SET confirmed_at='received' WHERE id=8")
            before = {table: rows_as_dicts(c, table) for table in table_names(c)}
            schema = c.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name').fetchall()
            def fail_after_collaboration(conn):
                relay_schema.collaboration_features(conn)
                raise RuntimeError('injected collaboration failure')
            with mock.patch.object(relay_schema, 'MIGRATIONS', relay_schema.MIGRATIONS[:5] + (fail_after_collaboration,)):
                with self.assertRaisesRegex(RuntimeError, 'injected collaboration failure'):
                    relay_schema.migrate(c)
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], 5)
            self.assertEqual(c.execute('SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name').fetchall(), schema)
            self.assertEqual({table: rows_as_dicts(c, table) for table in table_names(c)}, before)
            self.assertEqual(c.execute("SELECT seq FROM sqlite_sequence WHERE name='entry'").fetchone()[0], 999)
            relay_schema.migrate(c)
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], relay_schema.SCHEMA_VERSION)
            self.assertEqual(c.execute('SELECT count(*) FROM entry_attachment').fetchone()[0], 1)
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])
            c.close()

    def test_v6_to_v7_preserves_archived_projects_rich_data_and_sequences(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-v6-context-') as tmp:
            c = connect(Path(tmp) / 'v6.sqlite')
            create_v6(c)
            before = database_snapshot(c)
            project_columns = [dict(row) for row in c.execute('PRAGMA table_info(project)')]
            self.assertEqual(before['version'], 6)
            self.assertFalse({'goal', 'conventions'} & {row['name'] for row in project_columns})
            self.assertIsNotNone(before['data']['project'][1]['archived_at'])
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])

            with mock.patch.object(relay_schema, 'MIGRATIONS', relay_schema.MIGRATIONS[:7]), \
                    mock.patch.object(relay_schema, 'SCHEMA_VERSION', 7):
                relay_schema.migrate(c)

            after = database_snapshot(c)
            self.assertEqual(after['version'], 7)
            expected_data = {**before['data'], 'project': with_claim_defaults('project', before['data']['project'])}
            self.assertEqual(after['data'], expected_data)
            self.assertEqual(after['sequences'], before['sequences'])
            self.assertEqual([row for row in after['schema'] if row[1] != 'project'],
                             [row for row in before['schema'] if row[1] != 'project'])
            columns = [dict(row) for row in c.execute('PRAGMA table_info(project)')]
            self.assertEqual(columns[:-2], project_columns)
            self.assertEqual([(row['name'], row['type'], row['notnull'], row['dflt_value'])
                              for row in columns[-2:]],
                             [('goal', 'TEXT', 1, "''"), ('conventions', 'TEXT', 1, "''")])
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])
            c.close()

    def test_workspace_context_defaults_constraints_persistence_and_reinitialization(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-context-persistence-') as tmp:
            path = Path(tmp) / 'context.sqlite'
            c = connect(path)
            relay_schema.migrate(c)
            c.executemany('''INSERT INTO project(slug,name,description,created_at,archived_at)
                VALUES(?,?,?,?,?)''', [
                ('active', 'Active', '简介', 'created', None),
                ('archived', 'Archived', '历史简介', 'created', 'archived-at'),
            ])
            self.assertEqual([tuple(row) for row in c.execute(
                'SELECT goal,conventions,typeof(goal),typeof(conventions) FROM project ORDER BY slug')],
                [('', '', 'text', 'text'), ('', '', 'text', 'text')])
            for name in ('goal', 'conventions'):
                with self.subTest(column=name), self.assertRaises(sqlite3.IntegrityError):
                    c.execute(f"UPDATE project SET {name}=NULL WHERE slug='active'")
            contexts = [
                ('目标：保留 Unicode、引号 \' 和换行\n第二行', '共享约定\n  保留缩进与末尾空格  ', 'active'),
                ('归档目标', '历史约定 <script>纯文本</script>', 'archived'),
            ]
            c.executemany('UPDATE project SET goal=?,conventions=? WHERE slug=?', contexts)
            self.assertEqual([tuple(row) for row in c.execute(
                'SELECT goal,conventions,slug FROM project ORDER BY slug')], contexts)
            expected = database_snapshot(c)
            for _ in range(2):
                relay_schema.migrate(c)
                self.assertEqual(database_snapshot(c), expected)
            c.close()

            c = connect(path)
            self.assertEqual(database_snapshot(c), expected)
            relay_schema.migrate(c)
            self.assertEqual(database_snapshot(c), expected)
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])
            c.close()

    def assert_v7_failure_rolls_back_and_retry_succeeds(self, failing_migration, *, after_version_update=False) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-v7-rollback-') as tmp:
            path = Path(tmp) / 'v6.sqlite'
            c = connect(path)
            create_v6(c)
            before = database_snapshot(c)
            migration_connection = c
            if after_version_update:
                def execute(statement, *args):
                    result = c.execute(statement, *args)
                    if statement == 'PRAGMA user_version=7':
                        self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], 7)
                        raise RuntimeError('injected workspace context failure after version update')
                    return result

                migration_connection = mock.Mock(wraps=c)
                migration_connection.execute.side_effect = execute
            with mock.patch.object(relay_schema, 'MIGRATIONS', relay_schema.MIGRATIONS[:6] + (failing_migration,)):
                with self.assertRaisesRegex(RuntimeError, 'injected workspace context failure'):
                    relay_schema.migrate(migration_connection)
            self.assertFalse(c.in_transaction)
            self.assertEqual(database_snapshot(c), before)
            self.assertFalse({'goal', 'conventions'} & {
                row['name'] for row in c.execute('PRAGMA table_info(project)')})
            c.close()

            c = connect(path)
            self.assertEqual(database_snapshot(c), before)
            with mock.patch.object(relay_schema, 'MIGRATIONS', relay_schema.MIGRATIONS[:7]), \
                    mock.patch.object(relay_schema, 'SCHEMA_VERSION', 7):
                relay_schema.migrate(c)
                after = database_snapshot(c)
                self.assertEqual(after['version'], 7)
                self.assertEqual(after['data'], {
                    **before['data'], 'project': with_claim_defaults('project', before['data']['project'])})
                self.assertEqual(after['sequences'], before['sequences'])
                self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])
                relay_schema.migrate(c)
                self.assertEqual(database_snapshot(c), after)
            c.close()

    def test_v7_failure_after_first_column_rolls_back_and_retry_succeeds(self) -> None:
        def fail_after_goal(conn: sqlite3.Connection) -> None:
            def execute(statement, *args):
                result = conn.execute(statement, *args)
                if statement.startswith('ALTER TABLE project ADD COLUMN goal '):
                    self.assertIn('goal', {row['name'] for row in conn.execute('PRAGMA table_info(project)')})
                    self.assertNotIn('conventions', {row['name'] for row in conn.execute('PRAGMA table_info(project)')})
                    conn.execute("UPDATE project SET name='injected',goal='injected' WHERE slug='beta'")
                    raise RuntimeError('injected workspace context failure after first column')
                return result

            failing_connection = mock.Mock(wraps=conn)
            failing_connection.execute.side_effect = execute
            relay_schema.workspace_context(failing_connection)

        self.assert_v7_failure_rolls_back_and_retry_succeeds(fail_after_goal)

    def test_v7_failure_after_both_context_fields_written_rolls_back_and_retry_succeeds(self) -> None:
        def fail_after_context(conn: sqlite3.Connection) -> None:
            relay_schema.workspace_context(conn)
            conn.execute("UPDATE project SET goal='injected goal',conventions='injected conventions',description='injected'")
            conn.execute("UPDATE entry SET body='injected' WHERE id=7")

        self.assert_v7_failure_rolls_back_and_retry_succeeds(fail_after_context, after_version_update=True)

    def assert_v9_upgrade_preserved(self, c: sqlite3.Connection, before: dict) -> None:
        after = database_snapshot(c)
        self.assertEqual(after['version'], 9)
        self.assertEqual(after['data'], {**before['data'], 'entry_read': []})
        self.assertEqual(after['sequences'], before['sequences'])
        self.assertEqual([row for row in after['schema'] if row[2] != 'entry_read'], before['schema'])
        self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])

    def test_v8_to_v9_preserves_all_history_schema_and_sequences(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-v8-reads-') as tmp:
            c = connect(Path(tmp) / 'v8.sqlite')
            create_v8(c)
            before = database_snapshot(c)
            self.assertEqual(before['version'], 8)
            self.assertNotIn('entry_read', before['data'])
            self.assertEqual(len(relay_schema.MIGRATIONS), 9)
            self.assertEqual(relay_schema.SCHEMA_VERSION, 9)

            relay_schema.migrate(c)
            self.assert_v9_upgrade_preserved(c, before)
            self.assertEqual([(row['name'], row['type'], row['notnull'], row['pk'])
                              for row in c.execute('PRAGMA table_info(entry_read)')], [
                ('entry_id', 'INTEGER', 1, 1), ('reader_type', 'TEXT', 1, 2),
                ('reader_id', 'TEXT', 1, 3), ('read_at', 'TEXT', 1, 0),
            ])
            self.assertEqual([(row['table'], row['from'], row['to'])
                              for row in c.execute('PRAGMA foreign_key_list(entry_read)')],
                             [('entry', 'entry_id', 'id')])
            self.assertEqual([row['name'] for row in c.execute('PRAGMA index_info(entry_read_reader)')],
                             ['reader_type', 'reader_id', 'entry_id'])
            c.execute('''INSERT INTO entry(project,role,job,run_id,status,title,body,inputs,checksum,created_at)
                VALUES('alpha','scout','after-v9','new','result','New','','[]',?,'now')''', ('e' * 64,))
            self.assertEqual(c.execute('SELECT last_insert_rowid()').fetchone()[0], 1201)
            c.close()

    def test_entry_read_constraints_and_reader_identity_namespaces(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-read-constraints-') as tmp:
            c = connect(Path(tmp) / 'reads.sqlite')
            create_v8(c)
            relay_schema.migrate(c)
            c.execute("INSERT INTO role(project,slug,name,write_access) VALUES('alpha','a','Same ID as agent',1)")
            statement = 'INSERT INTO entry_read(entry_id,reader_type,reader_id,read_at) VALUES(?,?,?,?)'
            expected = [
                (7, 'agent', 'a', '2026-03-01T01:02:03+00:00'),
                (7, 'agent', 'b', '2026-03-01T01:02:04+00:00'),
                (7, 'role', 'a', '2026-03-01T01:02:05+00:00'),
                (7, 'role', 'scout', '2026-03-01T01:02:06+00:00'),
                (8, 'agent', 'a', '2026-03-01T01:02:07+00:00'),
                (18, 'role', 'scout', '2026-03-01T01:02:08+00:00'),
            ]
            c.executemany(statement, expected)
            for values, error in [
                ((7, 'agent', 'a', 'later'), 'UNIQUE'),
                ((7, 'admin', 'a', 'now'), 'CHECK'),
                ((7, '', 'a', 'now'), 'CHECK'),
                ((None, 'agent', 'a', 'now'), 'NOT NULL'),
                ((7, None, 'a', 'now'), 'NOT NULL'),
                ((7, 'agent', None, 'now'), 'NOT NULL'),
                ((7, 'agent', 'a', None), 'NOT NULL'),
                ((999999, 'agent', 'a', 'now'), 'FOREIGN KEY'),
            ]:
                with self.subTest(values=values), self.assertRaisesRegex(sqlite3.IntegrityError, error):
                    c.execute(statement, values)
            self.assertEqual([tuple(row) for row in c.execute('SELECT * FROM entry_read ORDER BY rowid')], expected)
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'FOREIGN KEY'):
                c.execute('DELETE FROM entry WHERE id=18')
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])
            c.close()

    def test_entry_read_reinitialization_preserves_records_and_timestamps(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-read-persistence-') as tmp:
            path = Path(tmp) / 'reads.sqlite'
            c = connect(path)
            create_v8(c)
            relay_schema.migrate(c)
            c.executemany('INSERT INTO entry_read(entry_id,reader_type,reader_id,read_at) VALUES(?,?,?,?)', [
                (7, 'agent', 'a', '2026-03-01T01:02:03.123456+00:00'),
                (7, 'role', 'scout', '2026-03-01T09:02:03+08:00'),
                (18, 'role', 'scout', '2026-03-01T01:02:04+00:00'),
                (1001, 'agent', 'b', '2026-03-01T01:02:05+00:00'),
            ])
            expected = database_snapshot(c)
            for _ in range(2):
                relay_schema.migrate(c)
                self.assertEqual(database_snapshot(c), expected)
            c.close()

            c = connect(path)
            self.assertEqual(database_snapshot(c), expected)
            relay_schema.migrate(c)
            self.assertEqual(database_snapshot(c), expected)
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])
            c.close()

    def assert_v9_failure_rolls_back_and_retry_succeeds(self, failing_statement: str) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-v9-rollback-') as tmp:
            path = Path(tmp) / 'v8.sqlite'
            c = connect(path)
            create_v8(c)
            before = database_snapshot(c)

            def execute(statement, *args):
                result = c.execute(statement, *args)
                if statement.startswith(failing_statement):
                    self.assertIn('entry_read', table_names(c))
                    index_names = {row['name'] for row in c.execute('PRAGMA index_list(entry_read)')}
                    if failing_statement.startswith('CREATE TABLE'):
                        self.assertNotIn('entry_read_reader', index_names)
                    else:
                        self.assertIn('entry_read_reader', index_names)
                    self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0],
                                     9 if failing_statement.startswith('PRAGMA') else 8)
                    c.execute("INSERT INTO entry_read VALUES(7,'agent','a','injected')")
                    c.execute("UPDATE entry SET body='injected' WHERE id=7")
                    c.execute("UPDATE agent_credential SET encrypted_token='injected' WHERE id='global-active'")
                    c.execute("UPDATE sqlite_sequence SET seq=9999 WHERE name='entry'")
                    raise RuntimeError('injected entry read migration failure')
                return result

            failing_connection = mock.Mock(wraps=c)
            failing_connection.execute.side_effect = execute
            with self.assertRaisesRegex(RuntimeError, 'injected entry read migration failure'):
                relay_schema.migrate(failing_connection)
            self.assertFalse(c.in_transaction)
            self.assertEqual(database_snapshot(c), before)
            self.assertNotIn('entry_read', table_names(c))
            c.close()

            c = connect(path)
            self.assertEqual(database_snapshot(c), before)
            relay_schema.migrate(c)
            self.assert_v9_upgrade_preserved(c, before)
            after = database_snapshot(c)
            relay_schema.migrate(c)
            self.assertEqual(database_snapshot(c), after)
            c.close()

    def test_v9_failure_after_table_or_index_creation_rolls_back_and_retry_succeeds(self) -> None:
        for statement in ('CREATE TABLE entry_read(', 'CREATE INDEX entry_read_reader '):
            with self.subTest(statement=statement):
                self.assert_v9_failure_rolls_back_and_retry_succeeds(statement)

    def test_v9_failure_after_version_update_rolls_back_and_retry_succeeds(self) -> None:
        self.assert_v9_failure_rolls_back_and_retry_succeeds('PRAGMA user_version=9')

    def test_concurrent_initialization_is_serialized(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-concurrent-') as tmp:
            path = Path(tmp) / 'concurrent.sqlite'
            sqlite3.connect(path).close()
            workers = 6
            gate = threading.Barrier(workers)

            def initialize() -> int:
                c = connect(path)
                try:
                    gate.wait(timeout=10)
                    relay_schema.migrate(c)
                    return c.execute('PRAGMA user_version').fetchone()[0]
                finally:
                    c.close()

            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(initialize) for _ in range(workers)]
                versions = [f.result(timeout=40) for f in futures]
            self.assertEqual(versions, [relay_schema.SCHEMA_VERSION] * workers)
            c = connect(path)
            self.assert_v2(c)
            c.close()

    def test_future_schema_version_is_rejected_without_database_writes(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-future-') as tmp:
            path = Path(tmp) / 'future.sqlite'
            c = connect(path)
            c.execute('CREATE TABLE sentinel(value TEXT NOT NULL)')
            c.execute("INSERT INTO sentinel VALUES('untouched')")
            future = relay_schema.SCHEMA_VERSION + 7
            c.execute(f'PRAGMA user_version={future}')
            c.close()

            c = connect(path)
            before_mode = c.execute('PRAGMA journal_mode').fetchone()[0]
            before_schema = c.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall()
            with self.assertRaisesRegex(RuntimeError, 'unsupported database schema version'):
                relay_schema.migrate(c)
            self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], future)
            self.assertEqual(c.execute("SELECT value FROM sentinel").fetchone()[0], 'untouched')
            self.assertEqual(c.execute(
                "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name").fetchall(),
                before_schema)
            self.assertEqual(c.execute('PRAGMA journal_mode').fetchone()[0], before_mode,
                             'rejecting a future schema must not change persistent journal mode')
            c.close()

    def test_v2_entry_author_check_and_foreign_keys_are_enforced(self) -> None:
        with tempfile.TemporaryDirectory(prefix='relay-schema-constraints-') as tmp:
            path = Path(tmp) / 'constraints.sqlite'
            c = connect(path)
            relay_schema.migrate(c)
            c.execute("INSERT INTO project(slug,name,description,created_at) VALUES('p','P','','now')")
            c.execute("INSERT INTO role(project,slug,name,write_access) VALUES('p','legacy','Legacy',1)")
            c.execute("INSERT INTO agent(id,slug,name,description,created_at) VALUES('a','agent-a','A','','now')")
            base = ('p', 'job', 'run', 'result', 'title', '', '[]', 'e' * 64, 'now')
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute(
                    'INSERT INTO entry(project,role,agent_id,job,run_id,status,title,body,inputs,checksum,created_at) '
                    'VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                    ('p', 'legacy', 'a', *base[1:]))
            with self.assertRaises(sqlite3.IntegrityError):
                c.execute(
                    'INSERT INTO entry(project,role,agent_id,job,run_id,status,title,body,inputs,checksum,created_at) '
                    'VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                    ('p', None, None, *base[1:]))
            c.execute(
                'INSERT INTO entry(project,role,agent_id,job,run_id,status,title,body,inputs,checksum,created_at) '
                'VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                ('p', None, 'a', *base[1:]))
            self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(), [])
            c.close()


if __name__ == '__main__':
    unittest.main(verbosity=2)
