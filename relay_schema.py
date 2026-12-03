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


MIGRATIONS = (legacy, global_agents)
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
