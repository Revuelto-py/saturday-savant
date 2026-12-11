"""Every player with stats at an FBS school this season should have a game log,
and every log entry should agree with its games row.

2026-11-28: Tommy Castellanos (Texas Tech) and ~1,000 others showed no game log
and no last-5 strip. The weekly CFBD backfill had written them, and the player
page's ESPN rescan overwrote them with empty results (main.player_detail, fixed
in 68bd2b4). This runs after the weekly backfill and fails if any are missing,
so a regression is caught the same Sunday rather than by a reader.

Not counted: players whose season stats are all below FBS (their games are not
in the games table, so there is no log to build) and offensive linemen (their
page shows the team's line log instead).

2026-12-06: 18 entries for the Big Ten title game kept home/away and W/L from
the hours its games row was flipped, so Indiana players showed a loss. The
backfill now re-syncs every entry to its games row (sync_context); this fails
if any entry's side, opponent or result still disagrees with game_context.

Usage:  python3 tools/check_game_logs.py   # exit 1 and list them if any fail
"""

import os as _os, sys as _sys
ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if ROOT not in _sys.path:
    _sys.path.insert(0, ROOT)

import json
import os
import sys
from collections import Counter

import psycopg2
from dotenv import load_dotenv

from lib.divisions import FCS_CONFS
from lib.performance import game_context
from lib.season_util import current_cfb_season

load_dotenv(_os.path.join(ROOT, '.env'))


def missing_logs(cur, season):
    cur.execute("""
        WITH fbs AS (
            SELECT DISTINCT s.player_id::int AS pid
              FROM player_stats s JOIN teams t ON t.name = s.team
             WHERE s.season = %s AND s.player_id ~ '^[0-9]+$'
               AND t.conference IS NOT NULL AND t.conference <> ALL(%s))
        SELECT p.id, p.first_name || ' ' || p.last_name, p.team, p.position
          FROM fbs f JOIN players p ON p.id = f.pid
          LEFT JOIN player_game_logs g ON g.player_id = f.pid AND g.season = %s
         WHERE COALESCE(p.position, '') NOT IN ('OL', 'OT', 'OG', 'C', 'G', 'T')
           AND (g.log IS NULL OR json_array_length(g.log::json) = 0)
         ORDER BY p.team, p.last_name""", (season, list(FCS_CONFS), season))
    return cur.fetchall()


def disagreements(cur, season):
    """{(game_id, home, away, home_pts, away_pts): entries} for log entries whose
    side, opponent or result differ from their games row."""
    cur.execute('SELECT id, home_team, away_team, home_points, away_points '
                'FROM games WHERE season = %s', (season,))
    games = {r[0]: r for r in cur.fetchall()}
    cur.execute('SELECT log FROM player_game_logs WHERE season = %s', (season,))
    bad = Counter()
    for (log,) in cur.fetchall():
        for e in json.loads(log or '[]'):
            g = games.get(e.get('game_id'))
            ctx = g and game_context(e.get('team'), *g[1:])
            if ctx and (e.get('home_away'), e.get('opponent'), e.get('result')) != ctx:
                bad[g] += 1
    return bad


def main():
    season = current_cfb_season()
    conn = psycopg2.connect(os.getenv('DATABASE_URL'))
    cur = conn.cursor()
    missing = missing_logs(cur, season)
    bad = disagreements(cur, season)
    conn.close()
    if missing:
        print(f'game logs: {len(missing)} {season} player(s) with FBS stats have none, e.g.:')
        for pid, name, team, pos in missing[:20]:
            print(f'  {pid} {name} ({team}, {pos})')
    else:
        print(f'game logs: every {season} player with FBS stats has one')
    if bad:
        print(f'game logs: {sum(bad.values())} {season} entries in {len(bad)} game(s) '
              f'disagree with their games row:')
        for (gid, home, away, hp, ap), n in bad.most_common():
            print(f'  {gid} {away} at {home} {ap}-{hp}: {n} entries')
    else:
        print(f'game logs: every {season} entry matches its games row')
    return 1 if missing or bad else 0


if __name__ == '__main__':
    sys.exit(main())
