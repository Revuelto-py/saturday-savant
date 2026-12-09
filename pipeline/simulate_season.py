"""Season simulator — weekly step (end of the cron chain, after predict_games).

Plays the rest of the active season out (season_sim.simulate), or once the
committee has set the bracket weighs every way it can finish, and stores the
result in pool_store as simulator:{season}, which /simulator reads. Needs the
fresh Savant Forecast predictions, so it runs after predict_games.

Usage:  python3 pipeline/simulate_season.py              # active season
        python3 pipeline/simulate_season.py 2026
        python3 pipeline/simulate_season.py --dry        # print, store nothing
        python3 pipeline/simulate_season.py --if-stale   # the 10-minute tick

--if-stale is how the title odds keep up with the Playoff between weekly runs:
cron_tick.py runs it every tick in December and January. It answers from two
small queries, before the app is imported, and goes on only when the bracket
has been set since the stored run or a Playoff game has finished since it.
"""
import os as _os, sys as _sys
ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if ROOT not in _sys.path:
    _sys.path.insert(0, ROOT)
import datetime
import sys
import time

from lib.season_util import current_cfb_season

N = 10000
args = [a for a in sys.argv[1:] if not a.startswith('--')]
DRY = '--dry' in sys.argv
season = int(args[0]) if args else current_cfb_season()


def stale(season):
    """Is the stored result behind the bracket? Cheap: no app import."""
    import gzip
    import json
    import psycopg2
    from dotenv import load_dotenv
    load_dotenv(_os.path.join(ROOT, '.env'))
    conn = psycopg2.connect(_os.getenv('DATABASE_URL'))
    try:
        cur = conn.cursor()
        cur.execute('SELECT COUNT(*) FROM cfp_seeds WHERE season = %s', (season,))
        if cur.fetchone()[0] != 12:
            return False
        cur.execute("""SELECT id FROM games WHERE season = %s AND completed = 1
                         AND notes ILIKE 'College Football Playoff%%'""", (season,))
        done = sorted(r[0] for r in cur.fetchall())
        cur.execute('SELECT payload FROM pool_store WHERE key = %s', (f'simulator:{season}',))
        row = cur.fetchone()
        stored = json.loads(gzip.decompress(bytes(row[0]))) if row and row[0] else {}
        return not stored.get('exact') or stored.get('decided') != done
    finally:
        conn.close()


if '--if-stale' in sys.argv and not stale(season):
    print(f'{season}: title odds are current')
    sys.exit(0)

_os.environ.setdefault('POOL_BACKFILL', '1')
import main
from lib import season_sim

conn = main.get_db()
try:
    data = season_sim.load(conn.cursor(), season, main._compute_conference_standings)
finally:
    main.release_db(conn)
# Something must be left to decide: a game, a title game (scheduled, or played
# with the bracket still to come) or the set bracket.
if not (data['games'] or data['field'] or data['ccg_set'] or data['ccg_done']):
    print(f'{season}: no remaining forecast games — nothing to simulate (kept the stored result)')
    sys.exit(0)
t0 = time.time()
result = season_sim.simulate(data, n=N)
if result is None:
    sys.exit(f'{season}: not enough teams to simulate')
result.update(season=season, games=len(data['games']),
              ran_at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='minutes'))
if result.get('exact'):
    print(f'{season}: title odds over the set bracket, {len(result["decided"])} Playoff game(s) decided, '
          f'{sum(s == "model" for row in result["source"] for s in row) // 2} pairing(s) from the forecast model')
else:
    print(f'{season}: simulated {N:,} seasons over {len(data["games"])} games in {time.time() - t0:.0f}s'
          f'{" (anchored to the committee ranking)" if result.get("anchored") else ""}')
for r in result['teams'][:12]:
    print(f"  {r['team']:<18}{r['cfp']:>7.1%}{r['bye']:>7.1%}{r['qf']:>7.1%}{r['semi']:>7.1%}{r['final']:>7.1%}{r['title']:>7.1%}")
if DRY:
    sys.exit(0)
main._pool_store_put(f'simulator:{season}', season, result)
try:
    from lib.cache_notify import notify_cache_clear
    notify_cache_clear()
except Exception:
    pass
