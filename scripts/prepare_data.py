"""Prepare the mounted deployment directory without importing the application."""
import argparse
import os
import re
import secrets
import shutil
import sqlite3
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


def prepare(data, *, check=False):
    data = Path(data)
    if not data.is_dir() or data.is_symlink():
        raise ValueError('deployment data must be an existing directory, not a symlink')
    key = data / 'admin-key'
    db = data / 'relay.db'
    backups = data / 'backups'
    for path in (key, db, backups):
        if path.is_symlink():
            raise ValueError(f'{path.name} must not be a symlink')
    if key.exists():
        if not key.is_file() or not re.fullmatch(r'[A-Za-z0-9_-]{43}', key.read_text().strip()):
            raise ValueError('existing admin-key is invalid; it was not replaced')
    elif db.exists():
        raise ValueError('existing relay.db is missing its admin-key; restore the key before deployment')
    if db.exists() and not db.is_file():
        raise ValueError('relay.db must be a regular file')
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
