"""Fetch AP Top 25 polls into ap_rankings — EVERY weekly poll, not just the final.
Also stores the CFP selection committee's weekly top 25 in cfp_rankings (same
CFBD response, no extra call); the bracket projection ranks by it once the
committee starts publishing in November.

CFBD's get_rankings(year) returns one entry per ranking week: the regular-season
polls (week 1 = preseason, then weekly) plus the postseason final. We store all
of them so the site can show the poll as-of any week (rankings page week
selector) and each game's teams at their rank when they played.

prev_rank is each team's rank in the immediately preceding poll (chronological:
regular weeks ascending, then the postseason final), so the rankings page can
show week-over-week movement.

Multi-season table: each run refreshes only the seasons it fetches (DELETE that
season then insert), so other years survive.

Cheap to re-run. The rows CFBD returns are compared against what is stored and
a season is only rewritten when something actually differs, so a run that finds
nothing new touches no rows and does NOT clear the site's page cache. That is
what makes it safe on an hourly schedule: the AP poll's release day moves around
(Sunday most weeks, Tuesday when week 1 runs through Labor Day, January for the
final), so polling often beats trying to guess the day.

Usage:  python3 pipeline/fetch_rankings.py             # active season, all weeks
        python3 pipeline/fetch_rankings.py 2016 2025   # backfill a season range
"""

# This script lives one directory below the repo root; ROOT points back at it so
# .env, the model artifacts and the shared modules resolve the same as before.
import os as _os, sys as _sys
ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if ROOT not in _sys.path:
    _sys.path.insert(0, ROOT)
import os
import sys

import cfbd
import psycopg2
from dotenv import load_dotenv

from lib import espn_rankings
from cfbd_retry import call_with_retry
from lib.season_util import current_cfb_season

load_dotenv(_os.path.join(ROOT, '.env'))

if len(sys.argv) >= 3:
    SEASONS = range(int(sys.argv[1]), int(sys.argv[2]) + 1)
elif len(sys.argv) == 2:
    SEASONS = [int(sys.argv[1])]
else:
    SEASONS = [current_cfb_season()]

configuration = cfbd.Configuration(access_token=os.getenv("CFBD_API_KEY"))
conn = psycopg2.connect(os.getenv('DATABASE_URL'))
cursor = conn.cursor()

for col in ('prev_rank INTEGER', 'season_type TEXT'):
    try:
        cursor.execute(f'ALTER TABLE ap_rankings ADD COLUMN {col.split()[0]} {col.split()[1]}')
        conn.commit()
    except Exception:
        conn.rollback()
# One poll row per team, keyed so a re-run can't duplicate.
cursor.execute('CREATE UNIQUE INDEX IF NOT EXISTS uq_ap_rankings '
               'ON ap_rankings (season, season_type, week, team)')
# The AP's "others receiving votes" — teams outside the 25 that drew points.
# ESPN is the only source (CFBD stops at 25), so this table is filled from the
# same ESPN walk that backs up ap_rankings, and is simply empty when ESPN is.
cursor.execute('''
    CREATE TABLE IF NOT EXISTS ap_others (
        season            INTEGER NOT NULL,
        season_type       TEXT    NOT NULL,
        week              INTEGER NOT NULL,
        team              TEXT    NOT NULL,
        points            INTEGER NOT NULL,
        first_place_votes INTEGER,
        PRIMARY KEY (season, season_type, week, team)
    )
''')
# The committee's weekly top 25 (first release early November, final on
# selection day). CFBD only — it carries the poll in the same response as the AP.
cursor.execute('''
    CREATE TABLE IF NOT EXISTS cfp_rankings (
        season INTEGER NOT NULL,
        week   INTEGER NOT NULL,
        team   TEXT    NOT NULL,
        rank   INTEGER NOT NULL,
        PRIMARY KEY (season, week, team)
    )
''')
# The committee's seeds (backfill/backfill_cfp.py for 2016-25, write_cfp_seeds
# below from 2026), with the quarterfinal bowl each bye seed was sent to.
cursor.execute('''
    CREATE TABLE IF NOT EXISTS cfp_seeds (
        season INTEGER NOT NULL,
        seed   INTEGER NOT NULL,
        team   TEXT NOT NULL,
        PRIMARY KEY (season, seed)
    )
''')
cursor.execute('ALTER TABLE cfp_seeds ADD COLUMN IF NOT EXISTS bowl TEXT')
conn.commit()


def committee_rows(season, rankings):
    """cfp_rankings rows for every committee release CFBD holds for a season."""
    return [(season, wd.week, r.school, r.rank)
            for wd in rankings for poll in wd.polls
            if poll.poll == 'Playoff Committee Rankings'
            for r in poll.ranks]


def write_committee(cursor, season, rankings):
    """Replace the season's committee rows when they changed; True if written.
    An empty response writes nothing, so an outage never blanks a ranking."""
    wanted = committee_rows(season, rankings)
    if not wanted:
        return False
    cursor.execute('SELECT season, week, team, rank FROM cfp_rankings WHERE season = %s', (season,))
    if set(wanted) == set(cursor.fetchall()):
        return False
    cursor.execute('DELETE FROM cfp_rankings WHERE season = %s', (season,))
    cursor.executemany('INSERT INTO cfp_rankings (season, week, team, rank) VALUES (%s, %s, %s, %s)', wanted)
    conn.commit()
    print(f"{season}: committee rankings UPDATED — {len(wanted)} rows "
          f"(latest week {max(r[1] for r in wanted)})", flush=True)
    return True


def write_cfp_seeds(cursor, season, id_map):
    """Store the committee's real bracket in cfp_seeds once ESPN lists it; True
    if written. Until then the season has no rows and /bracket, the rankings
    strip and the seed tags project the field from the latest ranking. From
    2026 on only (earlier seasons come from backfill/backfill_cfp.py), and only
    a complete bracket: a partial or unmappable one writes nothing."""
    if season < 2026:
        return False
    cursor.execute('SELECT team, seed, bowl FROM cfp_seeds WHERE season = %s', (season,))
    have = set(cursor.fetchall())
    if len(have) == 12:
        return False                  # set on selection day; it does not move
    espn = espn_rankings.cfp_bracket(season)
    wanted = {(id_map.get(tid), seed, bowl) for tid, (seed, bowl) in espn.items()}
    if not espn or any(t is None for t, _, _ in wanted):
        return False
    cursor.execute('DELETE FROM cfp_seeds WHERE season = %s', (season,))
    cursor.executemany('INSERT INTO cfp_seeds (season, seed, team, bowl) VALUES (%s, %s, %s, %s)',
                       [(season, s, t, b) for t, s, b in wanted])
    conn.commit()
    print(f"{season}: CFP bracket set — "
          + ', '.join(f'{s}.{t}' for t, s, _ in sorted(wanted, key=lambda w: w[1])), flush=True)
    return True


def ap_polls(rankings):
    """All AP Top 25 weeks CFBD holds for one season, chronological.

    Normalised to plain dicts — [(week, 'regular'|'postseason', [{team, rank,
    points, first_place_votes}])] — so ESPN-sourced weeks can sit beside these
    in the same list.
    """
    out = []
    for wd in rankings:
        stype = 'postseason' if 'post' in str(wd.season_type or '').lower() else 'regular'
        for poll in wd.polls:
            if poll.poll == 'AP Top 25':
                out.append((wd.week, stype, [
                    {'team': r.school, 'rank': r.rank,
                     'points': getattr(r, 'points', None),
                     'first_place_votes': getattr(r, 'first_place_votes', None)}
                    for r in poll.ranks]))
    out.sort(key=lambda x: (0 if x[1] == 'regular' else 1, x[0]))
    return out


def espn_id_map(cursor):
    """{espn team id: our team name}, read out of the ESPN CDN logo URLs already
    stored on `teams`. There is no espn_id column; the id is the logo filename."""
    cursor.execute('SELECT name, logo, logo_dark FROM teams '
                   'WHERE logo IS NOT NULL OR logo_dark IS NOT NULL')
    out = {}
    for name, logo, dark in cursor.fetchall():
        for url in (logo, dark):
            tid = espn_rankings.team_id_from_logo(url)
            if tid:
                out.setdefault(tid, name)
    return out


def merge_espn(season, polls, id_map, espn_polls):
    """Fill weeks CFBD has no poll for from ESPN, and report what was added.

    CFBD keeps precedence on every week it has an opinion about; this only adds
    weeks that are missing entirely. A poll whose teams don't all resolve to a
    name is SKIPPED rather than stored with a hole in it — CFBD will supply that
    week later, and a top 25 missing its #17 looks broken in a way a one-week
    delay does not.
    """
    have = {(wk, st) for wk, st, _ in polls}
    added = []
    for p in espn_polls:
        key = (p['week'], p['season_type'])
        if key in have:
            continue
        names = [id_map.get(r['espn_id']) for r in p['ranks']]
        missing = [r['espn_id'] for r, n in zip(p['ranks'], names) if not n]
        if missing:
            print(f"  ESPN {p['season_type']} week {p['week']}: skipped — "
                  f"{len(missing)} team id(s) not in `teams`: {missing}", flush=True)
            continue
        polls.append((p['week'], p['season_type'], [
            {'team': n, 'rank': r['rank'], 'points': r['points'],
             'first_place_votes': r['first_place_votes']}
            for r, n in zip(p['ranks'], names)]))
        added.append(f"{p['season_type']} week {p['week']}")
    polls.sort(key=lambda x: (0 if x[1] == 'regular' else 1, x[0]))
    return added


def poll_rows(season, polls):
    """Every row this season should hold, in insert order. prev_rank is the
    team's rank in the immediately preceding poll, so it is built by walking the
    polls chronologically — across BOTH sources, which is why ESPN's own
    `previous` field is ignored (it disagrees with the stored preseason poll)."""
    rows = []
    prev_map = {}              # team -> rank in the previous poll
    for week, stype, ranks in polls:
        for r in ranks:
            rows.append((r['team'], r['rank'], r['points'],
                         r['first_place_votes'], week, season,
                         prev_map.get(r['team']), stype))
        prev_map = {r['team']: r['rank'] for r in ranks}
    return rows


def others_rows(season, espn_polls, id_map):
    """ap_others rows for every ESPN poll. A team ESPN names that isn't in
    `teams` (usually an FCS school drawing a few votes) is left out rather than
    stored under an id nobody can link to."""
    rows = []
    for p in espn_polls:
        for r in p.get('others') or []:
            name = id_map.get(r['espn_id'])
            if name:
                rows.append((season, p['season_type'], p['week'], name,
                             r['points'], r['first_place_votes']))
    return rows


def write_others(cursor, season, espn_polls, id_map):
    """Replace the season's ap_others rows when they changed; True if written.
    An empty ESPN response writes nothing, for the same reason ap_rankings
    never deletes on one."""
    if not espn_polls:
        return False
    wanted = others_rows(season, espn_polls, id_map)
    cursor.execute('''SELECT season, season_type, week, team, points, first_place_votes
                        FROM ap_others WHERE season = %s''', (season,))
    if set(wanted) == set(cursor.fetchall()):
        return False
    cursor.execute('DELETE FROM ap_others WHERE season = %s', (season,))
    cursor.executemany('''
        INSERT INTO ap_others (season, season_type, week, team, points, first_place_votes)
        VALUES (%s, %s, %s, %s, %s, %s)
    ''', wanted)
    conn.commit()
    print(f"{season}: others receiving votes — {len(wanted)} rows", flush=True)
    return True


def stored_rows(cursor, season):
    cursor.execute('''SELECT team, rank, points, first_place_votes, week, season,
                             prev_rank, season_type
                        FROM ap_rankings WHERE season = %s''', (season,))
    return cursor.fetchall()


changed_seasons = []

id_map = espn_id_map(cursor)

with cfbd.ApiClient(configuration) as api_client:
    rankings_api = cfbd.RankingsApi(api_client)
    for season in SEASONS:
        # Fewer attempts: this loop can span many seasons when called with a
        # range, and this script also rides the ten-minute scores cron.
        rankings = call_with_retry(f'rankings {season}',
                                   rankings_api.get_rankings,
                                   year=season, attempts=3)
        polls = ap_polls(rankings)
        if write_committee(cursor, season, rankings) and season not in changed_seasons:
            changed_seasons.append(season)
        if write_cfp_seeds(cursor, season, id_map) and season not in changed_seasons:
            changed_seasons.append(season)

        # CFBD can lag the poll's release by days. Fill only the weeks it has
        # nothing for; see espn_rankings for which ESPN endpoint to trust.
        espn_polls = espn_rankings.ap_polls(season)
        added = merge_espn(season, polls, id_map, espn_polls)
        if added:
            print(f"{season}: filled from ESPN — {', '.join(added)}", flush=True)
        if write_others(cursor, season, espn_polls, id_map):
            changed_seasons.append(season)

        if not polls:
            # Never delete on an empty response — an outage at BOTH sources must
            # leave last week's poll standing rather than blank the page.
            print(f"{season}: no AP poll data", flush=True)
            continue

        wanted = poll_rows(season, polls)
        if set(wanted) == set(stored_rows(cursor, season)):
            print(f"{season}: unchanged ({len(polls)} polls, "
                  f"latest {polls[-1][1]} week {polls[-1][0]}) — no write", flush=True)
            continue

        cursor.execute('DELETE FROM ap_rankings WHERE season = %s', (season,))
        cursor.executemany('''
            INSERT INTO ap_rankings
                (team, rank, points, first_place_votes, week, season, prev_rank, season_type)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ''', wanted)
        conn.commit()
        if season not in changed_seasons:
            changed_seasons.append(season)
        print(f"{season}: UPDATED — {len(polls)} polls, {len(wanted)} rows "
              f"(latest: {polls[-1][1]} week {polls[-1][0]})", flush=True)

conn.close()
print("AP rankings fetch complete")


# Only when something actually moved. An hourly run that finds no new poll must
# not clear the page cache — that would keep every page permanently cold for the
# six days a week when the poll doesn't change.
if changed_seasons:
    try:
        from lib.cache_notify import notify_cache_clear
        notify_cache_clear()
        print(f"cache cleared for {changed_seasons}", flush=True)
    except Exception:
        pass
