"""Database disk: what is using it, and pruning the parts that are only cache.

Render suspends a Postgres instance that outgrows its disk; the site is down
until it is resumed and the disk has room again (2026-11-21). What counts is
the instance's disk, not just pg_database_size: WAL and dead tuples left by
updates take space too.

Usage:  python3 tools/db_space.py              # report
        python3 tools/db_space.py --prune      # empty the cache tables (lib/db_guard.prune)

The scores cron runs the same guard every ten minutes (lib/db_guard.py): it
prunes on its own past DB_PRUNE_MB and fails the run past DB_ALERT_MB.
"""

import os as _os, sys as _sys
ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if ROOT not in _sys.path:
    _sys.path.insert(0, ROOT)

import os
import sys

import psycopg2
from dotenv import load_dotenv

load_dotenv(_os.path.join(ROOT, '.env'), override=True)

from lib import db_guard


def _mb(b):
    return f'{(b or 0) / 1e6:,.1f} MB'


def db_bytes(cur):
    cur.execute('SELECT pg_database_size(current_database())')
    return cur.fetchone()[0]


def report(cur):
    total = db_bytes(cur)
    print(f'database: {_mb(total)}  (prune at {db_guard.PRUNE_MB:,} MB, alert at {db_guard.ALERT_MB:,} MB)')
    cur.execute("""
        SELECT c.relname, pg_total_relation_size(c.oid), pg_relation_size(c.oid),
               s.n_live_tup, s.n_dead_tup, s.last_autovacuum
          FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
          LEFT JOIN pg_stat_user_tables s ON s.relid = c.oid
         WHERE n.nspname = 'public' AND c.relkind IN ('r', 'm')
         ORDER BY 2 DESC LIMIT 20""")
    print(f"\n{'table':28} {'total':>12} {'heap':>12} {'live':>10} {'dead':>10}  last autovacuum")
    for name, tot, heap, live, dead, av in cur.fetchall():
        print(f'{name:28} {_mb(tot):>12} {_mb(heap):>12} {live or 0:>10,} {dead or 0:>10,}  {av or "-"}')
    for t, col in (('img_store', "split_part(key, '/', 1)"), ('pool_store', 'season::text')):
        try:
            cur.execute(f'SELECT {col}, COUNT(*), SUM(octet_length({"body" if t == "img_store" else "payload"})) '
                        f'FROM {t} GROUP BY 1 ORDER BY 3 DESC NULLS LAST LIMIT 8')
            rows = cur.fetchall()
            print(f'\n{t} by ' + ('key prefix' if t == 'img_store' else 'season') + ':')
            for k, n, b in rows:
                print(f'  {str(k):24} {n:>8,} rows  {_mb(b)}')
        except psycopg2.Error:
            cur.connection.rollback()
    # WAL held back by a replication slot fills a disk no table query shows.
    try:
        cur.execute("""SELECT slot_name, active, pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)
                         FROM pg_replication_slots""")
        for name, active, lag in cur.fetchall():
            print(f'\nreplication slot {name}: active={active}, holding {_mb(lag)} of WAL')
    except psycopg2.Error:
        cur.connection.rollback()
    return total


def main():
    conn = psycopg2.connect(os.getenv('DATABASE_URL'), connect_timeout=20)
    conn.autocommit = True
    cur = conn.cursor()
    if '--prune' in sys.argv:
        db_guard.prune(cur)
        print(f'emptied {", ".join(db_guard.CACHE_TABLES)}')
    report(cur)
    conn.close()


if __name__ == '__main__':
    main()
