# This script lives one directory below the repo root; ROOT points back at it so
# .env, the model artifacts and the shared modules resolve the same as before.
import os as _os, sys as _sys
ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if ROOT not in _sys.path:
    _sys.path.insert(0, ROOT)
import cfbd
import psycopg2
import os
from dotenv import load_dotenv
from cfbd_retry import call_with_retry
from lib.season_util import current_cfb_season

load_dotenv(_os.path.join(ROOT, '.env'))

SEASON = current_cfb_season()

configuration = cfbd.Configuration(access_token=os.getenv("CFBD_API_KEY"))
conn = psycopg2.connect(os.getenv('DATABASE_URL'))
cursor = conn.cursor()

with cfbd.ApiClient(configuration) as api_client:
    stats_api = cfbd.StatsApi(api_client)
    advanced = call_with_retry('advanced team stats',
                               stats_api.get_advanced_season_stats,
                               year=SEASON, exclude_garbage_time=True)

# The DELETE below is atomic with the INSERTs that follow, so a reader never
# sees a half-empty table — but a SHORT fetch would still replace 136 teams
# with whatever came back. This makes that impossible, which is what lets this
# script run between chains rather than only once a week.
cursor.execute('SELECT count(*) FROM team_stats WHERE season = %s', (SEASON,))
_stored = cursor.fetchone()[0]
if _stored and len(advanced) < _stored * 0.80:
    print(f"Refusing to write: CFBD returned {len(advanced)} teams against "
          f"{_stored} stored. Nothing changed.")
    conn.close()
    _sys.exit(1)

# Multi-season table — only refresh the active season so prior years (loaded by
# backfill/backfill_history.py) survive.
cursor.execute('DELETE FROM team_stats WHERE season = %s', (SEASON,))
saved = 0
for s in advanced:
    try:
        o = s.offense
        d = s.defense
        cursor.execute('''
            INSERT INTO team_stats VALUES (
                %s,
                %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
            )
        ''', (
            s.team,
            getattr(o, 'plays', None), getattr(o, 'drives', None),
            getattr(o, 'ppa', None), getattr(o, 'total_ppa', None),
            getattr(o, 'success_rate', None), getattr(o, 'explosiveness', None),
            getattr(o, 'power_success', None), getattr(o, 'stuff_rate', None),
            getattr(o, 'line_yards', None), getattr(o, 'open_field_yards', None),
            getattr(o, 'second_level_yards', None),
            getattr(o, 'rushing_plays', None) and getattr(o.rushing_plays, 'ppa', None),
            getattr(o, 'passing_plays', None) and getattr(o.passing_plays, 'ppa', None),
            getattr(o, 'rushing_plays', None) and getattr(o.rushing_plays, 'success_rate', None),
            getattr(o, 'passing_plays', None) and getattr(o.passing_plays, 'success_rate', None),
            getattr(o, 'rushing_plays', None) and getattr(o.rushing_plays, 'explosiveness', None),
            getattr(o, 'passing_plays', None) and getattr(o.passing_plays, 'explosiveness', None),

            getattr(d, 'plays', None), getattr(d, 'drives', None),
            getattr(d, 'ppa', None), getattr(d, 'total_ppa', None),
            getattr(d, 'success_rate', None), getattr(d, 'explosiveness', None),
            getattr(d, 'power_success', None), getattr(d, 'stuff_rate', None),
            getattr(d, 'line_yards', None), getattr(d, 'open_field_yards', None),
            getattr(d, 'second_level_yards', None),
            getattr(d, 'rushing_plays', None) and getattr(d.rushing_plays, 'ppa', None),
            getattr(d, 'passing_plays', None) and getattr(d.passing_plays, 'ppa', None),
            getattr(d, 'rushing_plays', None) and getattr(d.rushing_plays, 'success_rate', None),
            getattr(d, 'passing_plays', None) and getattr(d.passing_plays, 'success_rate', None),
            getattr(d, 'rushing_plays', None) and getattr(d.rushing_plays, 'explosiveness', None),
            getattr(d, 'passing_plays', None) and getattr(d.passing_plays, 'explosiveness', None),
        ))
        saved += 1
    except Exception as e:
        conn.rollback()
        print(f"Error on {s.team}: {e}")

# The positional INSERT above fills every column except the trailing `season`
# (added later by backfill/migrate_seasons.py), so tag the freshly-inserted rows.
cursor.execute('UPDATE team_stats SET season = %s WHERE season IS NULL', (SEASON,))
conn.commit()
conn.close()
print(f"Saved {saved} teams")

# Verify
conn = psycopg2.connect(os.getenv('DATABASE_URL'))
cursor = conn.cursor()
cursor.execute("SELECT team, off_ppa, def_ppa, off_success_rate, def_success_rate FROM team_stats WHERE team IN ('Penn State','Alabama','Georgia')")
for r in cursor.fetchall():
    print(r)
conn.close()


# ── Basic season totals: yards, touchdowns, downs, for and against ─────────
# CFBD /stats/season, one row per team per stat, the opponent's figure under the
# same name + 'Opponent'. Stored as it arrives; the team leaderboards pivot it.
# Postseason games are included, as they are in every other season total here.
# `--basic-all` backfills every season from 2016.
from psycopg2.extras import execute_values
BASIC_SEASONS = range(2016, SEASON + 1) if '--basic-all' in _sys.argv else [SEASON]
conn = psycopg2.connect(os.getenv('DATABASE_URL'))
cursor = conn.cursor()
cursor.execute('''CREATE TABLE IF NOT EXISTS team_season_stats (
    team TEXT NOT NULL, season INTEGER NOT NULL, stat TEXT NOT NULL, value REAL,
    PRIMARY KEY (season, team, stat))''')
conn.commit()
with cfbd.ApiClient(configuration) as api_client:
    stats_api = cfbd.StatsApi(api_client)
    for yr in BASIC_SEASONS:
        rows = []
        for r in call_with_retry('season team stats', stats_api.get_team_stats, year=yr):
            try:
                rows.append((r.team, yr, r.stat_name, float(r.stat_value.actual_instance)))
            except (TypeError, ValueError):
                pass
        teams = len({r[0] for r in rows})
        # Same short-fetch guard as team_stats above, per season.
        cursor.execute('SELECT count(DISTINCT team) FROM team_season_stats WHERE season = %s', (yr,))
        stored = cursor.fetchone()[0]
        if stored and teams < stored * 0.80:
            print(f'{yr}: basic stats — CFBD returned {teams} teams against {stored} stored; unchanged')
            continue
        cursor.execute('DELETE FROM team_season_stats WHERE season = %s', (yr,))
        execute_values(cursor, 'INSERT INTO team_season_stats (team, season, stat, value) VALUES %s', rows)
        conn.commit()
        print(f'{yr}: basic stats — {teams} teams, {len(rows)} values')
conn.close()


# Data changed — tell the live site to drop its in-memory page cache so the
# update is visible immediately instead of after the cache TTL.
try:
    from lib.cache_notify import notify_cache_clear
    notify_cache_clear()
except Exception:
    pass
