"""Disk watchdog for the Postgres instance.

2026-11-21: share-card PNGs cached in img_store reached 60,586 rows and 14 GB,
filled the 15 GB disk, and Postgres stopped; the site was down until the disk
was enlarged, then moved to a 5 GB disk to keep the bill low. Nothing
was watching the size. This does, every ten minutes,
riding pipeline/fetch_scores.py:

  over DB_PRUNE_MB  empty the cache tables. Both are rebuilt on demand, so
                    nothing is lost but warm-up time.
  over DB_ALERT_MB  even after that: exit non-zero, so the cron run is marked
                    failed (Render's failure notification) and its log names the
                    largest tables.

Normal size is ~0.9 GB on a 5 GB disk: pruning starts near twice that, and the
alert leaves 2 GB of room (WAL needs some too). Raise both if the disk grows.
Self-check: python -m lib.db_guard   (reports, prunes nothing)
"""

import os

import psycopg2

PRUNE_MB = int(os.getenv('DB_PRUNE_MB', '1750'))
ALERT_MB = int(os.getenv('DB_ALERT_MB', '3000'))

# Cache tables only, spelled out: their names go into SQL text.
#   img_store   draft headshot strips (main._img_store_put, capped at 64 MB)
#   pool_store  percentile peer pools (pipeline/backfill_pools.py refills them)
CACHE_TABLES = ('img_store', 'pool_store')


def size_mb(cur):
    cur.execute('SELECT pg_database_size(current_database())')
    return cur.fetchone()[0] / 1e6


def largest(cur, n=8):
    cur.execute("""
        SELECT c.relname, pg_total_relation_size(c.oid) / 1e6
          FROM pg_class c JOIN pg_namespace ns ON ns.oid = c.relnamespace
         WHERE ns.nspname = 'public' AND c.relkind IN ('r', 'm')
         ORDER BY 2 DESC LIMIT %s""", (n,))
    return cur.fetchall()


def prune(cur):
    """TRUNCATE, not DELETE: it hands the disk back at once and writes almost
    no WAL, which matters when the disk is the thing running out."""
    for t in CACHE_TABLES:
        cur.execute('SELECT to_regclass(%s)', (t,))
        if cur.fetchone()[0]:
            cur.execute(f'TRUNCATE {t}')


def check(dsn=None, apply=True):
    """0 when the database is comfortably sized (pruning first if needed),
    1 when it is over the alert line. A connection failure is left to the
    caller's own error: a full disk already fails the job that hit it."""
    try:
        conn = psycopg2.connect(dsn or os.getenv('DATABASE_URL'), connect_timeout=15)
    except psycopg2.Error as e:
        print(f'db guard: could not connect ({e})', flush=True)
        return 0
    try:
        conn.autocommit = True
        cur = conn.cursor()
        mb = size_mb(cur)
        if apply and mb > PRUNE_MB:
            print(f'db guard: database is {mb:,.0f} MB, over {PRUNE_MB:,} MB; '
                  f'emptying the cache tables {", ".join(CACHE_TABLES)}', flush=True)
            prune(cur)
            mb = size_mb(cur)
        if mb > ALERT_MB:
            tops = ', '.join(f'{t} {s:,.0f} MB' for t, s in largest(cur))
            print(f'DB SIZE ALERT: database is {mb:,.0f} MB, over the {ALERT_MB:,} MB alert line '
                  f'after pruning caches. Largest tables: {tops}. '
                  f'Run tools/db_space.py and find what is growing before the disk fills.', flush=True)
            return 1
        print(f'db guard: {mb:,.0f} MB (prune at {PRUNE_MB:,}, alert at {ALERT_MB:,})', flush=True)
        return 0
    finally:
        conn.close()


if __name__ == '__main__':
    import sys
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.env'), override=True)
    assert PRUNE_MB < ALERT_MB, 'the alert line must sit above the prune line'
    sys.exit(check(apply=False))
