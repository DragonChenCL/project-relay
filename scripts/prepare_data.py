"""Prepare the mounted deployment directory without importing the application."""
import argparse
import os
import re
import secrets
import shutil
import sqlite3
import stat
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit


def check_origin(host, origin):
    try:
        url = urlsplit(origin)
        port = url.port
    except ValueError as error:
        raise ValueError('RELAY_ORIGIN is not a valid HTTP(S) origin') from error
    if (url.scheme not in ('http', 'https') or not url.hostname or url.netloc != host
            or url.username is not None or url.password is not None
            or url.path or url.query or url.fragment or any(ch.isspace() for ch in host)
            or '*' in host or (port is not None and not 1 <= port <= 65535)):
        raise ValueError('RELAY_ORIGIN must be an HTTP(S) origin whose authority exactly matches RELAY_HOST; no trailing slash')


def contains_encrypted_credentials(db):
    source_uri = Path(db).resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(source_uri, uri=True)) as source:
        exists = source.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_credential'").fetchone()
        if exists is None:
            return False
        columns = {row[1] for row in source.execute('PRAGMA table_info(agent_credential)')}
        if 'encrypted_token' not in columns:
            return False
        return source.execute('SELECT 1 FROM agent_credential WHERE encrypted_token IS NOT NULL LIMIT 1').fetchone() is not None


def prepare(data, *, check=False):
    data = Path(data)
    if not data.is_dir() or data.is_symlink():
        raise ValueError('deployment data must be an existing directory, not a symlink')
    key = data / 'admin-key'
    credential_key = data / 'credential-encryption.key'
    db = data / 'relay.db'
    backups = data / 'backups'
    for path in (key, credential_key, db, backups):
        if path.is_symlink():
            raise ValueError(f'{path.name} must not be a symlink')
    if key.exists():
        if not key.is_file() or not re.fullmatch(r'[A-Za-z0-9_-]{43}', key.read_text().strip()):
            raise ValueError('existing admin-key is invalid; it was not replaced')
    elif db.exists():
        raise ValueError('existing relay.db is missing its admin-key; restore the key before deployment')
    if credential_key.exists():
        if not credential_key.is_file() or len(credential_key.read_bytes()) != 32:
            raise ValueError('credential-encryption.key must be a 32-byte regular file')
        if check and stat.S_IMODE(credential_key.stat().st_mode) != 0o600:
            raise ValueError('credential-encryption.key must have mode 0600')
    if db.exists() and not db.is_file():
        raise ValueError('relay.db must be a regular file')
    if db.exists() and contains_encrypted_credentials(db) and not credential_key.exists():
        raise ValueError('relay.db contains encrypted agent credentials but credential-encryption.key is missing')
    if backups.exists() and not backups.is_dir():
        raise ValueError('backups must be a directory')
    if not os.access(data, os.W_OK | os.X_OK):
        raise ValueError('data directory is not writable by the container UID/GID')
    if check:
        return None

    os.umask(0o077)
    if not key.exists():
        with key.open('x') as handle:
            handle.write(secrets.token_urlsafe(32) + '\n')
        print('Created administrator key: data/admin-key')
    key.chmod(0o600)
    if credential_key.exists():
        credential_key.chmod(0o600)
    if not db.exists():
        return None

    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    backup = backups / f'{stamp}-{secrets.token_hex(4)}'
    backup.mkdir(parents=True, mode=0o700)
    source_uri = db.resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(source_uri, uri=True)) as source:
        with closing(sqlite3.connect(backup / 'relay.db')) as target:
            source.backup(target)
    shutil.copy2(key, backup / 'admin-key')
    if credential_key.exists():
        shutil.copy2(credential_key, backup / 'credential-encryption.key')
        (backup / 'credential-encryption.key').chmod(0o600)
    print(f'Pre-upgrade backup: data/backups/{backup.name}')
    return backup


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='validate without changing files')
    args = parser.parse_args()
    try:
        check_origin(os.environ['RELAY_HOST'], os.environ['RELAY_ORIGIN'])
        prepare(os.environ.get('RELAY_DATA_DIR', '/app/data'), check=args.check)
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.exit(1, f'Data preparation failed: {error}\n')


if __name__ == '__main__':
    main()
