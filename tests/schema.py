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
        'role': {'description': '', 'duties': ''},
        'project_agent': {'role_slug': None},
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


class SchemaMigrationTests(unittest.TestCase):
    def assert_v2(self, c: sqlite3.Connection, expected: dict | None = None,
                  expected_archived: bool = False) -> None:
        self.assertEqual(c.execute('PRAGMA user_version').fetchone()[0], relay_schema.SCHEMA_VERSION)
        self.assertTrue({'project', 'role', 'credential', 'entry', 'agent',
                         'agent_credential', 'project_agent', 'identity_event'} <= table_names(c))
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
