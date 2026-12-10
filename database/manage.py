"""Explicit additive migrations; never modify legacy public tables."""
import argparse
import hashlib
from pathlib import Path
from database.connection import transaction

def migrate():
    with transaction() as cur:
        cur.execute('SELECT pg_advisory_xact_lock(782641001)')
        cur.execute('CREATE SCHEMA IF NOT EXISTS blister')
        cur.execute('CREATE TABLE IF NOT EXISTS blister.migrations (name TEXT PRIMARY KEY, sha256 TEXT NOT NULL, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())')
        for path in sorted((Path(__file__).parent / 'migrations').glob('*.sql')):
            sql = path.read_text(encoding='utf-8')
            digest = hashlib.sha256(sql.encode()).hexdigest()
            cur.execute('SELECT sha256 FROM blister.migrations WHERE name=%s', (path.name,))
            old = cur.fetchone()
            if old:
                if old[0] != digest:
                    raise RuntimeError('Applied migration changed: ' + path.name)
                continue
            cur.execute(sql)
            cur.execute('INSERT INTO blister.migrations(name,sha256) VALUES(%s,%s)', (path.name,digest))

if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['init','check'])
    args = parser.parse_args()
    if args.command == 'init':
        migrate()
        print('Additive migration complete; public legacy tables unchanged.')
    else:
        with transaction(readonly=True) as cur:
            cur.execute('SELECT name,applied_at FROM blister.migrations ORDER BY name')
            print(cur.fetchall())
