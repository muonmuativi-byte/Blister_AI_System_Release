import os
from contextlib import contextmanager
import psycopg2
from core import settings  # Load project .env before reading environment.

def get_connection():
    return psycopg2.connect(
        host=os.getenv('BLISTER_DB_HOST', '127.0.0.1'), port=int(os.getenv('BLISTER_DB_PORT', '5432')),
        dbname=os.getenv('BLISTER_DB_NAME', 'blister_ai'), user=os.getenv('BLISTER_DB_USER', 'admin'),
        password=os.getenv('BLISTER_DB_PASSWORD', ''), connect_timeout=3,
        options='-c timezone=UTC -c statement_timeout=5000 -c lock_timeout=3000')

@contextmanager
def transaction(*, readonly=False):
    conn = get_connection()
    try:
        conn.set_session(readonly=readonly, isolation_level='REPEATABLE READ' if readonly else 'READ COMMITTED')
        with conn:
            with conn.cursor() as cursor:
                yield cursor
    finally:
        conn.close()
