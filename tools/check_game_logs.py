"""Every player with stats at an FBS school this season should have a game log.

2026-11-28: Tommy Castellanos (Texas Tech) and ~1,000 others showed no game log
and no last-5 strip. The weekly CFBD backfill had written them, and the player
page's ESPN rescan overwrote them with empty results (main.player_detail, fixed
in 68bd2b4). This runs after the weekly backfill and fails if any are missing,
so a regression is caught the same Sunday rather than by a reader.

Not counted: players whose season stats are all below FBS (their games are not
in the games table, so there is no log to build) and offensive linemen (their
page shows the team's line log instead).

Usage:  python3 tools/check_game_logs.py   # exit 1 and list them if any are missing
"""

import os as _os, sys as _sys
ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if ROOT not in _sys.path:
    _sys.path.insert(0, ROOT)

import os
import sys

import psycopg2
from dotenv import load_dotenv

from lib.divisions import FCS_CONFS
from lib.season_util import current_cfb_season

load_dotenv(_os.path.join(ROOT, '.env'), override=True)


def main():
    season = current_cfb_season()
    conn = psycopg2.connect(os.getenv('DATABASE_URL'))
    cur = conn.cursor()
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
    missing = cur.fetchall()
    conn.close()
    if not missing:
        print(f'game logs: every {season} player with FBS stats has one')
        return 0
    print(f'game logs: {len(missing)} {season} player(s) with FBS stats have none, e.g.:')
    for pid, name, team, pos in missing[:20]:
        print(f'  {pid} {name} ({team}, {pos})')
    return 1


if __name__ == '__main__':
    sys.exit(main())
