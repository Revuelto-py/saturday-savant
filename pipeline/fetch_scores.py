"""Refresh game scores + completion for the active season, every few minutes.

Riders travel with it because this is the one job that runs constantly: missing
game summaries get backfilled and the AP rankings fetch runs on one slot per
hour (see `refresh_rankings`), both non-fatal. Since 2026-12 it is also the only
Render cron job: the stats refresh runs after every pass and the weekly chain on
the Sunday 12:00 UTC run (see `run_weekly`); either failing fails the run.
Scores are the job; if a rider fails the scores still land.

Why this exists separately from pipeline/fetch_data.py: that script is the weekly
DESTRUCTIVE refresh (it DELETEs the season's games / player_stats / player_ppa
and re-inserts them), which is correct once a week but far too heavy — and too
dangerous — to run on a game-day cadence. The site's `games` table is what
drives the scoreboard ticker, the /games grid and each game page's state, so
between Saturday kickoff and the Monday pipeline every result would otherwise
sit at "Scheduled" with no score for ~30 hours.

This does the narrow thing instead: two CFBD reads, then UPDATE the rows whose
score or completion actually changed. It never DELETEs and never INSERTs, so it
cannot wipe a season the way the 2026-07-21 incident did — the worst case is a
no-op. Safe to run every few minutes on game days.

Two reads, because /games alone is not enough: it only populates home_points /
away_points once a game is FINAL. Verified 2026-08-29 during UNC-TCU — every
week-1 game carrying points had completed=True, and the in-progress game
carried None. So a game sat at "Scheduled" with no score for its entire four
hours. /scoreboard is the live endpoint and does carry an in-progress score,
so it supplies scores for games under way; /games stays the sole authority on
whether a game is COMPLETE, so a game can never be marked final early.

A game with points but completed=0 is therefore "in progress", which is how
the site renders a live state without needing to store a clock.

Game pages need no extra step: /game/<id> already falls back to a live ESPN
summary fetch (and stores it) when a completed game has no stored summary, so a
game flips to its played layout as soon as this marks it complete.

Usage:  python3 pipeline/fetch_scores.py              # active season, all weeks
        python3 pipeline/fetch_scores.py --week 1     # one week (smaller payload)
"""

# This script lives one directory below the repo root; ROOT points back at it so
# .env, the model artifacts and the shared modules resolve the same as before.
import os as _os, sys as _sys
ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if ROOT not in _sys.path:
    _sys.path.insert(0, ROOT)
import datetime
import gzip
import json
import os
import subprocess
import sys

import cfbd
from lib import db_guard, espn_board
import psycopg2
import requests
from psycopg2.extras import execute_values
from dotenv import load_dotenv

from cfbd_retry import UpstreamUnavailable, call_with_retry
from lib.season_util import current_cfb_season

# No override: an exported DATABASE_URL wins, matching run_weekly.sh's chain.
load_dotenv(os.path.join(ROOT, '.env'))

SEASON = current_cfb_season()
WEEK = None
if '--week' in sys.argv:
    WEEK = int(sys.argv[sys.argv.index('--week') + 1])

# A season's schedule is ~800-900 games. A response far below that means CFBD
# returned something partial/broken; with UPDATE-only writes that is harmless,
# but bail loudly rather than silently doing a fraction of the work.
MIN_GAMES = 100


ESPN_SUMMARY = ('https://site.api.espn.com/apis/site/v2/sports/football/'
                'college-football/summary')


def fill_missing_summaries(conn, season, limit=12):
    """Fetch the ESPN summary for games that have finished but whose detail the
    site does not hold yet — scoring plays, drives, box score.

    This is what makes a completed game's page fill in on the same timescale as
    its score. The weekly chain also loads summaries, but a Thursday-night game
    would otherwise show a bare final score until Monday, and the game page's
    own on-demand fetch could poison itself: it stored whatever ESPN returned,
    so a thin blob written seconds after the whistle became the permanent answer.

    Bounded on purpose — recent games only, a handful per run — because this
    runs every ten minutes and must stay cheap on a night with nothing to do.
    """
    cur = conn.cursor()
    try:
        # Pull the stored blob and ask what it CONTAINS, rather than how big it
        # is. A summary ESPN serves minutes after the whistle can carry the box
        # score, leaders and win probability — tens of KB — while `drives` is
        # still empty, and drives are what the game page builds its scoring
        # plays and drive chart from. A size threshold called those healthy.
        cur.execute("""
            SELECT g.id, s.summary_gz
              FROM games g
              LEFT JOIN game_summaries s ON s.game_id = g.id
             WHERE g.season = %s AND g.completed = 1
               AND g.start_date IS NOT NULL AND g.start_date <> ''
               AND g.start_date::timestamptz > now() - interval '4 days'
             ORDER BY g.start_date DESC
             LIMIT 200
        """, (season,))
        rows = cur.fetchall()
    except Exception as exc:
        conn.rollback()
        print(f'summary scan skipped ({exc})', flush=True)
        return 0

    ids = []
    for gid, blob in rows:
        if blob is None:
            ids.append(gid)
            continue
        try:
            d = json.loads(gzip.decompress(bytes(blob)))
        except Exception:
            ids.append(gid)          # unreadable is as good as missing
            continue
        if not (d.get('scoringPlays') or (d.get('drives') or {}).get('previous')):
            ids.append(gid)
    ids = ids[:limit]

    stored = 0
    for gid in ids:
        try:
            r = requests.get(ESPN_SUMMARY, params={'event': gid}, timeout=10)
            if not r.ok:
                continue
            data = r.json()
        except Exception:
            continue
        # Only a summary that actually carries the detail. Without this the
        # thin-blob problem just moves here.
        if not (data.get('scoringPlays') or (data.get('drives') or {}).get('previous')):
            continue
        blob = gzip.compress(json.dumps(data).encode())
        try:
            cur.execute("""
                INSERT INTO game_summaries (game_id, summary_gz) VALUES (%s, %s)
                ON CONFLICT (game_id) DO UPDATE SET summary_gz = EXCLUDED.summary_gz
                 WHERE length(EXCLUDED.summary_gz) > length(game_summaries.summary_gz)
            """, (gid, blob))
            # A refetch no bigger than what is stored writes nothing, and must
            # not count: a stored summary triggers a site-wide cache clear.
            stored += cur.rowcount
            conn.commit()
        except Exception:
            conn.rollback()
    if ids:
        print(f'summaries: {len(ids)} game(s) missing detail, {stored} stored', flush=True)
    return stored



# ── AP poll piggyback ───────────────────────────────────────────────────────
# The AP releases its Top 25 on Sunday afternoon (~14:00 ET), but the weekly
# chain runs Sunday 08:00 ET — six hours too early, every single week. That gap
# is meant to be covered by a separate hourly Render cron
# (docs/RENDER_CRON.md), which has not been provisioned; the poll therefore sat
# unfetched until someone ran the script by hand, and the site showed last
# week's Top 25 for days.
#
# This job already runs every 10 minutes and is demonstrably alive, so it is the
# cheapest reliable place to put an hourly check. Firing on one slot per hour
# reproduces the missing cron's cadence without adding infrastructure.
#
# The slot is deliberately NOT the top of the hour: if the standalone hourly
# cron (`0 * * * *`) is ever created, two concurrent runs would each try to
# DELETE and re-INSERT the season and one would lose on the unique index. At
# :30 the two can coexist, and the loser of any race self-heals an hour later.
RANKINGS_MINUTE = 30


def refresh_rankings(now=None):
    """Run the AP rankings fetch once an hour. Returns True if it ran.

    Entirely non-fatal, and isolated in a subprocess: fetch_rankings.py does its
    work at import time and calls sys.exit(), so importing it here would end the
    scores run. Scores are the job; this is the bonus.
    """
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if not (RANKINGS_MINUTE <= now.minute < RANKINGS_MINUTE + 10):
        return False

    script = os.path.join(ROOT, 'pipeline', 'fetch_rankings.py')
    try:
        proc = subprocess.run([sys.executable, script], capture_output=True,
                              text=True, timeout=300)
    except subprocess.TimeoutExpired:
        print('rankings: timed out after 300s — skipped', flush=True)
        return False
    except Exception as exc:                      # noqa: BLE001 - never fatal
        print(f'rankings: could not run ({exc.__class__.__name__}: {exc})', flush=True)
        return False

    # fetch_rankings.py prints one summary line per season and clears the site
    # cache itself when it writes, so there is nothing to do here but surface it.
    tail = [ln for ln in (proc.stdout or '').splitlines() if ln.strip()][-3:]
    for line in tail:
        print(f'rankings: {line}', flush=True)
    if proc.returncode != 0:
        err = (proc.stderr or '').strip().splitlines()[-1:] or ['no stderr']
        print(f'rankings: exited {proc.returncode} — {err[0]}', flush=True)
    return True


# ── The other two jobs ride this one (2026-12) ───────────────────────────────
# Render bills every cron job a $1 monthly minimum however little it runs, and
# the three jobs together ran about $0.50 of compute a month. So the stats
# refresh and the weekly chain, each a cron job of its own until December 2026,
# now run from this job's __main__. Both stream to this run's log, and a
# failure of either fails the run, so Render's failure email still arrives.

# The slot is judged by when this run STARTED, not when the rider is reached:
# the scores pass and the stats refresh run first and can take minutes, and a
# chain that is late to its own slot simply would not run that week.
STARTED = datetime.datetime.now(datetime.timezone.utc)


def is_weekly_slot(t):
    """Sunday 12:00-12:09 UTC (08:00 ET), the old weekly cron's `0 12 * * 0`.
    Saturday's last game ends ~03:30 ET, and nothing kicks off 06:00-14:00 UTC,
    so the scores runs this chain holds up have nothing to do."""
    return t.weekday() == 6 and t.hour == 12 and t.minute < 10


def refresh_stats():
    """Season totals + percentiles (pipeline/refresh_stats.py), every run.
    Its own gate exits in about a second when nothing has finished. The timeout
    keeps a stuck run from holding up the next scores pass; it counts as a
    failure, and the stats marker only advances on a write, so the next run
    simply tries again."""
    script = os.path.join(ROOT, 'pipeline', 'refresh_stats.py')
    try:
        return subprocess.run([sys.executable, script], timeout=600).returncode
    except subprocess.TimeoutExpired:
        print('stats: timed out after 600s', flush=True)
        return 1


def run_weekly(started=None):
    """The weekly chain (run_weekly.sh) on the Sunday 12:00 UTC run; 0 otherwise.
    No timeout, as when it was its own job: Render ends a run at 12 hours."""
    if not is_weekly_slot(started or STARTED):
        return 0
    return subprocess.run(['bash', os.path.join(ROOT, 'run_weekly.sh')],
                          env={**os.environ, 'PYTHON': sys.executable}).returncode


def has_live_window(cur, season):
    """Is any game live, imminent, or still waiting on its final?

    This job runs every ten minutes all year — 144 times a day, ~53,000 a year —
    and Render bills a cron by the second. Most of those runs have nothing to
    do: the offseason has no games at all, and in season the slate leaves whole
    days and nights empty. Each one still pulled CFBD's entire schedule (3,679
    rows for 2026, because it spans every division) and issued an UPDATE per row
    against a table that carries 888 of them.

    So ask the schedule already in Postgres instead of the calendar. The docs
    are right that a day-or-hour window is the wrong tool — kickoffs land on
    every weekday and a fixed window gets DST wrong twice a year — but the games
    table knows exactly when the next one starts, and it is one cheap query on
    9,520 rows.

    The window stays open for two days behind a kickoff, so a game CFBD
    finalises hours late is still picked up, and opens 15 minutes ahead of one
    so the first score is never missed.
    """
    cur.execute("""
        SELECT EXISTS (
            SELECT 1 FROM games
             WHERE season = %s
               AND completed = 0
               AND start_date IS NOT NULL AND start_date <> ''
               AND start_date::timestamptz BETWEEN now() - interval '2 days'
                                               AND now() + interval '15 minutes'
        )
    """, (season,))
    return bool(cur.fetchone()[0])


def main():
    key = os.getenv('CFBD_API_KEY')
    if not key:
        print('CFBD_API_KEY not set — cannot fetch scores', flush=True)
        return 1

    changed = live = finals = espn_live = summaries = retimed = 0
    games, board = [], []

    conn = psycopg2.connect(os.getenv('DATABASE_URL'))
    try:
        cur = conn.cursor()

        # An explicit --week is a manual run; never gate that on the clock.
        if WEEK is None and not has_live_window(cur, SEASON):
            # Nothing playing, nothing about to, nothing awaiting a final: skip
            # both upstreams and the whole update pass. The summary backfill
            # still runs (it is one bounded query that finds nothing when there
            # is nothing) and so does the hourly rankings rider below — a poll
            # lands on quiet Sunday afternoons with no game on the board.
            summaries = fill_missing_summaries(conn, SEASON)
            extra = f', {summaries} summary(ies) stored' if summaries else ''
            print(f'{SEASON}: nothing live, imminent or awaiting a final — '
                  f'skipped the CFBD and ESPN fetches{extra}', flush=True)
        else:
            with cfbd.ApiClient(cfbd.Configuration(access_token=key)) as api:
                games_api = cfbd.GamesApi(api)
                # CFBD's origin restarts behind Cloudflare, which answers 5xx
                # while it does. Unretried, that single response ended the run.
                try:
                    if WEEK:
                        games = call_with_retry('games', games_api.get_games,
                                                SEASON, week=WEEK)
                    else:
                        games = call_with_retry('games', games_api.get_games,
                                                SEASON)
                except UpstreamUnavailable as exc:
                    # Not a failure worth waking anyone for: this is an
                    # UPDATE-only job whose worst case is a no-op, and the next
                    # run is ten minutes out. A bad key or a 404 still raises.
                    print(f'{exc} — skipping this run, next one in ~10 minutes',
                          flush=True)
                    return 0
                # Live board for games under way. Non-fatal: if it fails we
                # still apply the finals below.
                try:
                    board = call_with_retry('scoreboard', games_api.get_scoreboard)
                except Exception as exc:
                    print(f'scoreboard unavailable ({exc}) — finals only',
                          flush=True)
                    board = []

            if not WEEK and len(games) < MIN_GAMES:
                print(f'CFBD returned only {len(games)} games for {SEASON} '
                      f'(expected >= {MIN_GAMES}) — not applying', flush=True)
                return 1

            # Kickoff times. Networks set most of them a week or two out, after
            # the schedule was stored with a midnight placeholder, and nothing
            # else rewrote start_date: a game whose time came late kept showing
            # "12:00 AM", and the live window (measured from kickoff) shut on it
            # before it began (UCLA at Minnesota, 2026-11-07, stored 00:00 ET,
            # kicked off at noon). The /games response above already carries
            # the current time and TBD flag; finished games are left as stored.
            #
            # The sides too. A title game is stored before CFBD settles which
            # team is home, and every pass below writes points by position: the
            # 2026 Big Ten title game stayed stored as UCLA at home after CFBD
            # made Indiana the home team, so UCLA got Indiana's 31 and was
            # crowned champion on /standings and /bracket.
            times = [(g.id, str(g.start_date), 1 if g.start_time_tbd else 0, g.home_team, g.away_team)
                     for g in games if g.start_date and g.home_team and g.away_team]
            if times:
                retimed = len(execute_values(cur, """
                    UPDATE games AS g
                       SET start_date = v.sd, start_time_tbd = v.tbd,
                           home_team = v.ht, away_team = v.at
                      FROM (VALUES %s) AS v(id, sd, tbd, ht, at)
                     WHERE g.id = v.id AND g.completed = 0
                       AND (g.start_date IS DISTINCT FROM v.sd
                         OR COALESCE(g.start_time_tbd, 0) IS DISTINCT FROM v.tbd
                         OR g.home_team IS DISTINCT FROM v.ht
                         OR g.away_team IS DISTINCT FROM v.at)
                  RETURNING 1
                """, times, template='(%s::bigint, %s, %s::int, %s, %s)', page_size=1000, fetch=True))

            # Finals pass, as ONE statement. CFBD answers with every division —
            # 3,679 rows against the 888 this table carries for 2026 — so the
            # old row-at-a-time loop spent roughly three quarters of its round
            # trips on ids that matched nothing.
            rows = [
                (g.id, g.home_points, g.away_points, 1 if g.completed else 0,
                 g.home_team, g.away_team)
                for g in games
                # /games reports points=None for anything not yet final,
                # including a game under way. Writing that back would null out
                # the score the board pass below just wrote, so those rows are
                # left alone entirely — without this the two passes fight.
                if not (g.home_points is None and g.away_points is None
                        and not g.completed)
            ]
            if rows:
                # IS DISTINCT FROM treats NULL correctly, so an unplayed game
                # stays untouched and the count below is a real "what moved".
                updated = execute_values(cur, """
                    UPDATE games AS g
                       SET home_points = v.hp,
                           away_points = v.ap,
                           completed   = v.done,
                           -- points are by side, so the sides travel with them
                           home_team   = COALESCE(v.ht, g.home_team),
                           away_team   = COALESCE(v.at, g.away_team)
                      FROM (VALUES %s) AS v(id, hp, ap, done, ht, at)
                     WHERE g.id = v.id
                       AND (g.home_points IS DISTINCT FROM v.hp
                         OR g.away_points IS DISTINCT FROM v.ap
                         OR g.completed   IS DISTINCT FROM v.done
                         OR g.home_team   IS DISTINCT FROM COALESCE(v.ht, g.home_team)
                         OR g.away_team   IS DISTINCT FROM COALESCE(v.at, g.away_team))
                  RETURNING 1
                """, rows,
                    template='(%s::bigint, %s::int, %s::int, %s::int, %s, %s)',
                    page_size=1000, fetch=True)
                changed = len(updated)

            # Live pass. The board carries BOTH the running score and the moment
            # a game ends, and it learns of the ending well before /games does —
            # which is why completion is taken from here rather than waiting for
            # the finals pass. Rows are matched by id, so a board entry for a
            # game we do not carry is a no-op.
            for g in board:
                status = getattr(getattr(g, 'status', None), 'value',
                                 getattr(g, 'status', None))
                if status not in ('in_progress', 'completed'):
                    continue
                hp = getattr(getattr(g, 'home_team', None), 'points', None)
                ap = getattr(getattr(g, 'away_team', None), 'points', None)
                if hp is None or ap is None:
                    continue
                done_flag = 1 if status == 'completed' else 0
                cur.execute("""
                    UPDATE games
                       SET home_points = %s, away_points = %s, completed = %s
                     WHERE id = %s
                       AND completed = 0
                       AND (home_points IS DISTINCT FROM %s
                         OR away_points IS DISTINCT FROM %s
                         OR completed    IS DISTINCT FROM %s)
                """, (hp, ap, done_flag, g.id, hp, ap, done_flag))
                if cur.rowcount:
                    live += 1
                    finals += done_flag
            changed += live

            # ESPN pass — CFBD's gaps only. A late kickoff keeps `scheduled` on
            # CFBD's board for the whole delay (SMU at Florida State,
            # 2026-09-07: two hours late, no score on CFBD, already in the first
            # quarter on ESPN), and both passes above skip a game in that state.
            #
            # Guarded the same way the board pass is: `completed = 0` in the
            # WHERE, so this can never touch a game CFBD has already finalised.
            board_states = {}
            for g in board:
                st = getattr(getattr(g, 'status', None), 'value',
                             getattr(g, 'status', None))
                board_states[str(g.id)] = st
            for gid, g in (espn_board.fetch() or {}).items():
                if g['state'] not in ('live', 'final'):
                    continue
                if board_states.get(gid) in ('in_progress', 'completed'):
                    continue          # CFBD already has an opinion; it wins
                if g['home'] is None or g['away'] is None:
                    continue
                done_flag = 1 if g['state'] == 'final' else 0
                cur.execute("""
                    UPDATE games
                       SET home_points = %s, away_points = %s, completed = %s
                     WHERE id = %s
                       AND completed = 0
                       AND (home_points IS DISTINCT FROM %s
                         OR away_points IS DISTINCT FROM %s
                         OR completed    IS DISTINCT FROM %s)
                """, (g['home'], g['away'], done_flag, int(gid),
                      g['home'], g['away'], done_flag))
                if cur.rowcount:
                    espn_live += 1
            changed += espn_live + retimed
            conn.commit()

            cur.execute('SELECT COUNT(*) FROM games WHERE season = %s AND completed = 1',
                        (SEASON,))
            done = cur.fetchone()[0]
            # A finished game's page is only as good as its stored summary, so
            # pull any that are missing while we are already here and already
            # know the season. Non-fatal: scores are the job, this is the bonus.
            summaries = fill_missing_summaries(conn, SEASON)

            scope = f'week {WEEK}' if WEEK else 'all weeks'
            print(f'{SEASON} {scope}: {len(games)} games checked, {changed} updated '
                  f'({live} live, {finals} just finished, {espn_live} via ESPN, '
                  f'{retimed} kickoff time(s) moved) '
                  f'({done} completed this season)', flush=True)
    finally:
        conn.close()

    # Only poke the live cache when something actually changed — this runs on a
    # tight loop during game days and a no-op run should cost the site nothing.
    if changed or summaries:
        try:
            from lib.cache_notify import notify_cache_clear
            # A game FINISHING ripples much wider than a score moving: team
            # records, its own page's layout, standings. That is rare enough
            # (tens of times a week) to justify the full clear. A score merely
            # moving is frequent and narrow, so it stays scoped.
            notify_cache_clear(scope=None if (finals or summaries) else 'scores')
        except Exception:
            pass

    # Runs on its own hourly slot, independent of whether any score moved — a
    # new poll arrives on quiet Sunday afternoons when nothing is being played.
    refresh_rankings()
    return 0


if __name__ == '__main__':
    # The disk watchdog rides this job because it runs every ten minutes all
    # year and is demonstrably alive (lib/db_guard.py; the 2026-11-21 outage).
    # It runs even when main() fails, and an over-size database fails the run.
    # So do the stats and weekly riders: they were separate jobs until 2026-12
    # and must not start depending on the scores pass.
    try:
        rc = main()
    finally:
        stats = refresh_stats()
        weekly = run_weekly()
        guard = db_guard.check()
    sys.exit(rc or stats or weekly or guard)
