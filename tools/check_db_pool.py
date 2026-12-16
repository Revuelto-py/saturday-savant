"""Self-check: get_db() never hands out a connection the server has dropped.

rollback() with no open transaction sends nothing, so it cannot see a dead
socket; get_db() looks for the server's goodbye on the socket instead. Kill the
backend of a pooled connection, then borrow again: the query must work.
python3 tools/check_db_pool.py (main connects its DB pool on import, so .env
must be present).
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import main  # noqa: E402
import psycopg2  # noqa: E402

conn = main.get_db()
cur = conn.cursor()
cur.execute('SELECT pg_backend_pid()')
pid = cur.fetchone()[0]
main.release_db(conn)

killer = psycopg2.connect(os.getenv('DATABASE_URL'), connect_timeout=10)
killer.autocommit = True
killer.cursor().execute('SELECT pg_terminate_backend(%s)', (pid,))
killer.close()
time.sleep(1)

# The pool hands back its most recently returned connection: the dead one.
conn = main.get_db()
cur = conn.cursor()
cur.execute('SELECT pg_backend_pid()')
assert cur.fetchone()[0] != pid, 'got the killed connection back'
main.release_db(conn)
print('db pool: ok (a dropped connection is replaced, not handed out)', flush=True)
os._exit(0)   # skip waiting on the boot warmup thread
