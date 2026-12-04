"""Transactional schema upgrades; legacy authors are never inferred as agents."""
import sqlite3
import time

LEGACY_SCHEMA = '''
CREATE TABLE IF NOT EXISTS project(slug TEXT PRIMARY KEY,name TEXT NOT NULL,description TEXT NOT NULL,created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS role(project TEXT NOT NULL REFERENCES project(slug),slug TEXT NOT NULL,name TEXT NOT NULL,write_access INTEGER NOT NULL,PRIMARY KEY(project,slug));
CREATE TABLE IF NOT EXISTS credential(id TEXT PRIMARY KEY,digest TEXT UNIQUE NOT NULL,project TEXT NOT NULL,role TEXT NOT NULL,created_at TEXT NOT NULL,revoked INTEGER NOT NULL DEFAULT 0,FOREIGN KEY(project,role) REFERENCES role(project,slug));
CREATE TABLE IF NOT EXISTS entry(id INTEGER PRIMARY KEY AUTOINCREMENT,project TEXT NOT NULL,role TEXT NOT NULL,job TEXT NOT NULL,run_id TEXT NOT NULL,status TEXT NOT NULL,title TEXT NOT NULL,body TEXT NOT NULL,source_url TEXT,inputs TEXT NOT NULL,file_name TEXT,file_blob BLOB,checksum TEXT NOT NULL,created_at TEXT NOT NULL,UNIQUE(project,role,job,run_id),FOREIGN KEY(project,role) REFERENCES role(project,slug));
CREATE INDEX IF NOT EXISTS entry_project_id ON entry(project,id);
CREATE INDEX IF NOT EXISTS entry_project_role_id ON entry(project,role,id DESC);
'''


def legacy(c):
    for statement in LEGACY_SCHEMA.split(';'):
        if statement.strip():
            c.execute(statement)
    for table in ('project', 'role'):
        if not any(row['name'] == 'archived_at' for row in c.execute(f'PRAGMA table_info({table})')):
            c.execute(f'ALTER TABLE {table} ADD COLUMN archived_at TEXT')


def global_agents(c):
    c.execute('''CREATE TABLE agent(
        id TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, name TEXT NOT NULL,
        description TEXT NOT NULL, created_at TEXT NOT NULL, disabled_at TEXT)''')
    c.execute('''CREATE TABLE agent_credential(
        id TEXT PRIMARY KEY, digest TEXT NOT NULL UNIQUE,
        agent_id TEXT NOT NULL REFERENCES agent(id), created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL, revoked INTEGER NOT NULL DEFAULT 0 CHECK(revoked IN (0,1)))''')
    c.execute('CREATE UNIQUE INDEX agent_one_active_key ON agent_credential(agent_id) WHERE revoked=0')
    c.execute('''CREATE TABLE project_agent(
        project TEXT NOT NULL REFERENCES project(slug), agent_id TEXT NOT NULL REFERENCES agent(id),
        duties TEXT NOT NULL, permissions TEXT NOT NULL, created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL, revoked_at TEXT, PRIMARY KEY(project,agent_id))''')
    c.execute('CREATE INDEX project_agent_identity ON project_agent(agent_id,project)')
    c.execute('''CREATE TABLE identity_event(
        id INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT NOT NULL REFERENCES agent(id),
        project TEXT REFERENCES project(slug), action TEXT NOT NULL, actor TEXT NOT NULL,
        details TEXT NOT NULL, created_at TEXT NOT NULL)''')
    # SQLite cannot drop NOT NULL in place. Copy explicit columns to retain every
    # legacy ID, blob, checksum, timestamp and author, with no identity mapping.
    previous_sequence = c.execute("SELECT seq FROM sqlite_sequence WHERE name='entry'").fetchone()
    c.execute('''CREATE TABLE entry_next(
        id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT NOT NULL REFERENCES project(slug),
        role TEXT, agent_id TEXT REFERENCES agent(id), job TEXT NOT NULL, run_id TEXT NOT NULL,
        status TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL, source_url TEXT,
        inputs TEXT NOT NULL, file_name TEXT, file_blob BLOB, checksum TEXT NOT NULL,
        created_at TEXT NOT NULL, UNIQUE(project,role,job,run_id),
        FOREIGN KEY(project,role) REFERENCES role(project,slug),
        CHECK((role IS NOT NULL AND agent_id IS NULL) OR (role IS NULL AND agent_id IS NOT NULL)))''')
    columns = 'id,project,role,job,run_id,status,title,body,source_url,inputs,file_name,file_blob,checksum,created_at'
    c.execute(f'INSERT INTO entry_next({columns}) SELECT {columns} FROM entry')
    c.execute('DROP TABLE entry')
    c.execute('ALTER TABLE entry_next RENAME TO entry')
    if previous_sequence is not None:
        current_sequence = c.execute("SELECT seq FROM sqlite_sequence WHERE name='entry'").fetchone()
        sequence = max(previous_sequence[0], current_sequence[0] if current_sequence else 0)
        c.execute("DELETE FROM sqlite_sequence WHERE name='entry'")
        c.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('entry',?)", (sequence,))
    c.execute('CREATE INDEX entry_project_id ON entry(project,id)')
    c.execute('CREATE INDEX entry_project_role_id ON entry(project,role,id DESC)')
    c.execute('CREATE UNIQUE INDEX entry_agent_run ON entry(project,agent_id,job,run_id) WHERE agent_id IS NOT NULL')


def entry_confirmation(c):
    # Receipt is admin metadata; historical output and its checksum stay intact.
    c.execute('ALTER TABLE entry ADD COLUMN confirmed_at TEXT')


def entry_assignment(c):
    c.execute("ALTER TABLE entry ADD COLUMN kind TEXT NOT NULL DEFAULT 'output' CHECK(kind IN ('output','task'))")
    c.execute("ALTER TABLE entry ADD COLUMN assignee_type TEXT CHECK(assignee_type IN ('role','agent'))")
    c.execute('''ALTER TABLE entry ADD COLUMN assignee_id TEXT
        CHECK((assignee_type IS NULL AND assignee_id IS NULL)
           OR (assignee_type IS NOT NULL AND assignee_id IS NOT NULL))''')


def entry_claims(c):
    # Claim ownership is mutable metadata, separate from the immutable payload.
    c.execute("ALTER TABLE role ADD COLUMN description TEXT NOT NULL DEFAULT ''")
    c.execute("ALTER TABLE entry ADD COLUMN claimed_by_type TEXT CHECK(claimed_by_type IN ('role','agent'))")
    c.execute('ALTER TABLE entry ADD COLUMN claimed_by_id TEXT')
    c.execute('ALTER TABLE entry ADD COLUMN claimed_at TEXT')
    c.execute('''ALTER TABLE entry ADD COLUMN claim_source TEXT CHECK(claim_source IN ('self','admin'))
        CHECK((claimed_by_type IS NULL AND claimed_by_id IS NULL AND claimed_at IS NULL AND claim_source IS NULL)
           OR (claimed_by_type IS NOT NULL AND claimed_by_id IS NOT NULL AND claimed_at IS NOT NULL
               AND claim_source IS NOT NULL AND kind='task'))''')


def collaboration_features(c):
    c.execute('ALTER TABLE entry ADD COLUMN confirmed_by TEXT')
    c.execute("ALTER TABLE entry ADD COLUMN confirmed_by_type TEXT CHECK(confirmed_by_type IN ('agent','role','admin'))")
    c.execute("UPDATE entry SET confirmed_by='admin',confirmed_by_type='admin' WHERE confirmed_at IS NOT NULL")
    c.execute('ALTER TABLE entry ADD COLUMN completed_at TEXT')
    c.execute("ALTER TABLE entry ADD COLUMN result_ids TEXT NOT NULL DEFAULT '[]'")
    c.execute('ALTER TABLE entry ADD COLUMN priority INTEGER CHECK(priority BETWEEN 0 AND 5)')
    c.execute('ALTER TABLE entry ADD COLUMN due_at TEXT')
    c.execute("ALTER TABLE role ADD COLUMN duties TEXT NOT NULL DEFAULT ''")
    c.execute('''CREATE TABLE project_agent_next(
        project TEXT NOT NULL REFERENCES project(slug), agent_id TEXT NOT NULL REFERENCES agent(id),
        duties TEXT NOT NULL, permissions TEXT NOT NULL, created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL, revoked_at TEXT, role_slug TEXT,
        PRIMARY KEY(project,agent_id), FOREIGN KEY(project,role_slug) REFERENCES role(project,slug))''')
    c.execute('''INSERT INTO project_agent_next(project,agent_id,duties,permissions,created_at,updated_at,revoked_at)
        SELECT project,agent_id,duties,permissions,created_at,updated_at,revoked_at FROM project_agent''')
    c.execute('DROP TABLE project_agent')
    c.execute('ALTER TABLE project_agent_next RENAME TO project_agent')
    c.execute('CREATE INDEX project_agent_identity ON project_agent(agent_id,project)')
    c.execute('''CREATE TABLE entry_attachment(
        id INTEGER PRIMARY KEY AUTOINCREMENT, entry_id INTEGER NOT NULL REFERENCES entry(id),
        position INTEGER NOT NULL CHECK(position >= 0), file_name TEXT NOT NULL,
        file_blob BLOB NOT NULL, checksum TEXT NOT NULL, UNIQUE(entry_id,position))''')
    import hashlib
    for row in c.execute('SELECT id,file_name,file_blob FROM entry WHERE file_name IS NOT NULL').fetchall():
        c.execute('INSERT INTO entry_attachment(entry_id,position,file_name,file_blob,checksum) VALUES(?,0,?,?,?)',
                  (row['id'], row['file_name'], row['file_blob'], hashlib.sha256(row['file_blob']).hexdigest()))
    c.execute('''CREATE TABLE task_event(
        id INTEGER PRIMARY KEY AUTOINCREMENT, entry_id INTEGER NOT NULL REFERENCES entry(id),
        action TEXT NOT NULL CHECK(action IN ('claimed','released','completed')),
        actor_type TEXT NOT NULL CHECK(actor_type IN ('role','agent')), actor_id TEXT NOT NULL,
        result_ids TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL)''')
    c.execute('CREATE INDEX task_event_entry ON task_event(entry_id,id DESC)')


def workspace_context(c):
    c.execute("ALTER TABLE project ADD COLUMN goal TEXT NOT NULL DEFAULT ''")
    c.execute("ALTER TABLE project ADD COLUMN conventions TEXT NOT NULL DEFAULT ''")


def agent_archive_and_credential_cipher(c):
    c.execute('ALTER TABLE agent ADD COLUMN archived_at TEXT')
    c.execute('ALTER TABLE agent_credential ADD COLUMN encrypted_token TEXT')
    c.execute('ALTER TABLE agent_credential ADD COLUMN token_prefix TEXT')


def entry_reads(c):
    # Reader IDs retain their identity namespace; authors are implicitly read in
    # the application, so historical entries require no synthetic read records.
    c.execute('''CREATE TABLE entry_read(
        entry_id INTEGER NOT NULL REFERENCES entry(id),
        reader_type TEXT NOT NULL CHECK(reader_type IN ('agent','role')),
        reader_id TEXT NOT NULL, read_at TEXT NOT NULL,
        PRIMARY KEY(entry_id,reader_type,reader_id))''')
    c.execute('CREATE INDEX entry_read_reader ON entry_read(reader_type,reader_id,entry_id)')


MIGRATIONS = (legacy, global_agents, entry_confirmation, entry_assignment, entry_claims, collaboration_features,
              workspace_context, agent_archive_and_credential_cipher, entry_reads)
SCHEMA_VERSION = len(MIGRATIONS)


def migrate(c):
    """Serialize upgrades and commit schema, data and version in one transaction."""
    version = c.execute('PRAGMA user_version').fetchone()[0]
    if not 0 <= version <= SCHEMA_VERSION:
        raise RuntimeError(f'unsupported database schema version: {version}')
    # Changing journal mode can return SQLITE_BUSY without invoking SQLite's
    # busy handler when several first-start processes race. Retry this pragma
    # briefly; schema/data upgrades themselves remain one serialized transaction.
    deadline = time.monotonic() + 5
    while True:
        try:
            c.execute('PRAGMA journal_mode=WAL')
            break
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
    c.execute('BEGIN IMMEDIATE')
    try:
        version = c.execute('PRAGMA user_version').fetchone()[0]
        if not 0 <= version <= SCHEMA_VERSION:
            raise RuntimeError(f'unsupported database schema version: {version}')
        if version < SCHEMA_VERSION:
            for index in range(version, SCHEMA_VERSION):
                MIGRATIONS[index](c)
                c.execute(f'PRAGMA user_version={index + 1}')
            if c.execute('PRAGMA foreign_key_check').fetchone() is not None:
                raise RuntimeError('database upgrade failed foreign key validation')
        c.commit()
    except BaseException:
        c.rollback()
        raise
