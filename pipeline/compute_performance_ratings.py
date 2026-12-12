"""Rate every QB/RB/WR/TE game of a season 0-10 (Savant Performance Rating)
and store it in player_game_ratings, which /performances reads.

Inputs, all already stored: player_game_logs (box score per player-game),
players.position, games, and game_summaries (ESPN scoring plays and drive log,
for each TD's and INT's moment). Scoring rules live in lib/performance.py.

Rows are UPSERTed on (player_id, game_id) and never deleted by season, so a
failed or partial run leaves last week's ratings in place.

Usage:  python3 pipeline/compute_performance_ratings.py [season]   # write
        python3 pipeline/compute_performance_ratings.py --dry-run  # audit + top games, no write
        python3 pipeline/compute_performance_ratings.py --calibrate  # print curve anchors
"""
import os as _os, sys as _sys
ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if ROOT not in _sys.path:
    _sys.path.insert(0, ROOT)

import gzip
import json
import os
import sys
from collections import Counter, defaultdict

import psycopg2
from psycopg2.extras import Json, execute_values
from dotenv import load_dotenv

from lib.performance import (QUALIFIES, attribute, box_stats, box_teams, breakdown, dedupe, timeline, parse_scoring_play,
                             player_key, raw_points, to_rating, game_context, minutes_left)
from lib.season_util import current_cfb_season

# The environment wins over .env (see the override footgun in the pipeline notes).
load_dotenv(_os.path.join(ROOT, '.env'))

POS = {'QB': 'QB', 'RB': 'RB', 'FB': 'RB', 'WR': 'WR', 'TE': 'TE'}


def _i(stats, key):
    try:
        return int(float(stats.get(key) or 0))
    except (TypeError, ValueError):
        return 0


def stat_line(pos, s):
    """Short box-score line shown beside the rating."""
    g = lambda k: _i(s, k)
    parts = []
    if pos == 'QB':
        parts += [f"{g('completions')}/{g('passingAttempts')}", f"{g('passingYards')} yds"]
        parts += [f"{g('passingTouchdowns')} TD"] if g('passingTouchdowns') else []
        parts += [f"{g('interceptions')} INT"] if g('interceptions') else []
        parts += [f"{g('rushingYards')} rush yds"] if g('rushingYards') else []
        parts += [f"{g('rushingTouchdowns')} rush TD"] if g('rushingTouchdowns') else []
        parts += [f"{g('receivingTouchdowns')} rec TD"] if g('receivingTouchdowns') else []
    elif pos == 'RB':
        parts += [f"{g('rushingAttempts')} car", f"{g('rushingYards')} yds"]
        parts += [f"{g('rushingTouchdowns')} TD"] if g('rushingTouchdowns') else []
        parts += [f"{g('receptions')} rec, {g('receivingYards')} yds"] if g('receptions') else []
        parts += [f"{g('receivingTouchdowns')} rec TD"] if g('receivingTouchdowns') else []
    else:
        parts += [f"{g('receptions')} rec", f"{g('receivingYards')} yds"]
        parts += [f"{g('receivingTouchdowns')} TD"] if g('receivingTouchdowns') else []
        parts += [f"{g('rushingYards')} rush yds"] if g('rushingYards') else []
        parts += [f"{g('rushingTouchdowns')} rush TD"] if g('rushingTouchdowns') else []
    if pos != 'QB' and g('passingAttempts'):
        parts += [f"{g('completions')}/{g('passingAttempts')} passing"
                  + (f", {g('passingTouchdowns')} TD" if g('passingTouchdowns') else '')]
    if g('fumblesLost'):
        parts += [f"{g('fumblesLost')} fum lost"]
    # The first two parts are the position's lead stat ("6/11 · 178 yds", "0 rec · 0 yds");
    # a WR who played quarterback reads better without a zero there.
    lead = {'QB': g('passingAttempts'), 'RB': g('rushingAttempts')}.get(pos, g('receptions'))
    if not lead and len(parts) > 2:
        parts = parts[2:]
    return ' · '.join(parts)


def load(cur, season):
    """(games {id: row}, by_game {game_id: [player-game dicts]}, skipped count)."""
    cur.execute('''SELECT id, home_team, away_team, start_date, week, season_type, home_points, away_points
                     FROM games WHERE season = %s AND completed = 1''', (season,))
    games = {r[0]: r for r in cur.fetchall()}
    cur.execute('''SELECT l.player_id, p.first_name, p.last_name, p.position, p.active_2026, l.log
                     FROM player_game_logs l JOIN players p ON p.id = l.player_id
                    WHERE l.season = %s AND p.position = ANY(%s)''', (season, list(POS)))
    by_game, skipped = defaultdict(list), Counter()
    for pid, first, last, position, active, log in cur.fetchall():
        for e in json.loads(log or '[]'):
            if (e.get('result') or '')[:1] not in ('W', 'L', 'T'):
                skipped['undecided'] += 1
                continue
            if e.get('game_id') not in games:
                skipped['game not in games table'] += 1
                continue
            by_game[e['game_id']].append({
                'pid': pid, 'name': f'{first} {last}', 'key': player_key(first, last),
                'pos': POS[position], 'team': e.get('team'), 'stats': e.get('stats') or {}, 'entry': e,
                'active': active})
    for gid, ps in by_game.items():
        kept = dedupe(ps)
        skipped['duplicate player record'] += len(ps) - len(kept)
        by_game[gid] = kept
    return games, by_game, skipped


def compute(conn, season):
    """Every rated player-game as a row dict, plus attribution counts."""
    cur = conn.cursor()
    games, by_game, skipped = load(cur, season)
    audit = Counter(skipped)
    unmatched = []
    rows = []
    # Named cursor: summaries stream a few at a time (Render's 512 MB).
    sc = conn.cursor(name='perf_summaries')
    sc.itersize = 25
    sc.execute('SELECT game_id, summary_gz FROM game_summaries WHERE game_id = ANY(%s)', (list(by_game),))
    summaries_seen = set()
    for gid, gz in sc:
        summaries_seen.add(gid)
        _rate_game(games[gid], by_game[gid], json.loads(gzip.decompress(bytes(gz))), rows, audit, unmatched)
    sc.close()
    for gid in set(by_game) - summaries_seen:
        audit['games without a summary'] += 1
        _rate_game(games[gid], by_game[gid], {}, rows, audit, unmatched)
    return rows, audit, unmatched


def _rate_game(game, players, summary, rows, audit, unmatched):
    gid, home, away, start, week, stype, home_pts, away_pts = game
    # The game's box score is the stat source; the stored log is the fallback
    # for the few players it lists under another id (see lib/performance.py).
    box = box_stats(summary)
    for p in players:
        if p['pid'] in box:
            p['stats'] = box[p['pid']]
            audit['stats from box score'] += 1
        else:
            audit['stats from game log (not in box score)'] += 1
    # ...and so is the side he played for: before attribution and game_context read p['team']
    audit['team from box score (log had the other team)'] += box_teams(summary, players, home, away)
    reconciled = timeline(summary)[1] if summary else None     # None: no feed, so no claim either way
    if summary:
        audit['games reconciled' if reconciled else 'games NOT reconciled (moments neutral)'] += 1
    moments = attribute(summary, players, home)
    # Audit: every offensive TD the feed parsed should land on exactly one rated
    # player, unless the scorer is a position we don't rate.
    credited_names = set()
    for p in players:
        mo = moments.get(p['pid'], {'td_m': {}, 'int_m': []})
        s = p['stats']
        for kind, key in (('rush', 'rushingTouchdowns'), ('rec', 'receivingTouchdowns'), ('pass', 'passingTouchdowns')):
            audit[f'{kind} TD box'] += _i(s, key)
            audit[f'{kind} TD matched'] += len(mo['td_m'].get(kind, []))
        if _i(s, 'passingAttempts'):
            audit['INT box'] += _i(s, 'interceptions')
            audit['INT matched'] += len(mo['int_m'])
        raw = raw_points(p['pos'], s, mo['td_m'], mo['int_m'])
        e = p['entry']
        ctx = game_context(p['team'], home, away, home_pts, away_pts)
        audit['side and result from games row' if ctx else 'side and result from game log'] += 1
        side, opp, result = ctx or (e.get('home_away'), e.get('opponent'), e.get('result'))
        rows.append({
            'player_id': p['pid'], 'game_id': gid, 'game_date': start, 'week': week, 'season_type': stype,
            'team': p['team'], 'opponent': opp, 'home_away': side,
            'result': result, 'pos': p['pos'], 'raw': round(raw, 2),
            'rating': to_rating(p['pos'], raw), 'tag': mo.get('tag'), 'line': stat_line(p['pos'], s),
            'qualified': QUALIFIES[p['pos']](s), 'name': p['name'],
            # how the score was built: point lines, then each TD / INT in game order
            'breakdown': {'reconciled': reconciled, 'items': breakdown(p['pos'], s, mo['td_m'], mo['int_m']),
                          'plays': sorted(mo.get('plays', []), key=lambda x: (x['q'] or 0, -minutes_left(x['q'] or 0, x['clock'])))}})
    for sp in summary.get('scoringPlays') or []:
        td = parse_scoring_play(sp.get('text'))
        if td:
            audit['offensive TD plays parsed'] += 1
    if len(unmatched) < 400:
        names = {p['key'] for p in players}
        from lib.performance import name_key
        for sp in summary.get('scoringPlays') or []:
            td = parse_scoring_play(sp.get('text'))
            if td and name_key(td['scorer']) not in names and not any(
                    k[1] == name_key(td['scorer'])[1] for k in names):
                unmatched.append((gid, sp.get('text')))


def write(conn, season, rows):
    cur = conn.cursor()
    cur.execute('''CREATE TABLE IF NOT EXISTS player_game_ratings (
        player_id INT NOT NULL, season INT NOT NULL, game_id BIGINT NOT NULL,
        game_date TEXT, week INT, season_type TEXT, team TEXT, opponent TEXT,
        home_away TEXT, result TEXT, pos TEXT, raw REAL, rating REAL, tag TEXT, line TEXT,
        PRIMARY KEY (player_id, game_id))''')
    cur.execute('CREATE INDEX IF NOT EXISTS player_game_ratings_rank ON player_game_ratings (season, pos, rating DESC)')
    # how each score was built, for the /performances drawer (lib.performance.explain)
    cur.execute('ALTER TABLE player_game_ratings ADD COLUMN IF NOT EXISTS breakdown JSONB')
    cols = ('player_id', 'game_id', 'game_date', 'week', 'season_type', 'team', 'opponent',
            'home_away', 'result', 'pos', 'raw', 'rating', 'tag', 'line', 'breakdown')
    execute_values(cur, f'''
        INSERT INTO player_game_ratings (season, {", ".join(cols)}) VALUES %s
        ON CONFLICT (player_id, game_id) DO UPDATE SET
        {", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c not in ('player_id', 'game_id'))}, season = EXCLUDED.season
    ''', [(season,) + tuple(Json(r[c]) if c == 'breakdown' else r[c] for c in cols) for r in rows], page_size=1000)
    conn.commit()


def calibrate(rows):
    for pos in ('QB', 'RB', 'WR', 'TE'):
        q = sorted(r['raw'] for r in rows if r['pos'] == pos and r['qualified'])
        pick = lambda p: round(q[min(len(q) - 1, int(p * len(q)))], 1)
        print(f"    '{pos}': [({pick(.5)}, 5.0), ({pick(.9)}, 7.5), ({pick(.99)}, 9.0), ({round(q[-1], 1)}, 10.0)],"
              f"  # n={len(q)}")


def report(rows, audit, unmatched):
    for k in sorted(audit):
        print(f'  {k}: {audit[k]}')
    for kind in ('rush', 'rec', 'pass'):
        b, m = audit[f'{kind} TD box'], audit[f'{kind} TD matched']
        print(f'  {kind} TDs attributed: {m}/{b} ({m / b:.1%})' if b else '')
    b, m = audit['INT box'], audit['INT matched']
    print(f'  INTs attributed: {m}/{b} ({m / b:.1%})' if b else '')
    print(f'  scoring plays naming no rated player: {len(unmatched)} (first 15)')
    for gid, t in unmatched[:15]:
        print(f'    {gid}  {t}')
    for pos in ('QB', 'RB', 'WR', 'TE'):
        print(f'\n  top {pos}')
        for r in sorted((r for r in rows if r['pos'] == pos), key=lambda r: -r['raw'])[:12]:
            print(f"    {r['rating']:4.1f} {r['raw']:6.1f}  {r['name'][:24]:24} {r['team'][:14]:14} "
                  f"{r['home_away'][:1]} {r['opponent'][:14]:14} {r['result']:9} {r['tag'] or '':11} {r['line']}")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    season = int(args[0]) if args else current_cfb_season()
    conn = psycopg2.connect(os.getenv('DATABASE_URL'))
    rows, audit, unmatched = compute(conn, season)
    if '--calibrate' in sys.argv:
        calibrate(rows)
    elif '--dry-run' in sys.argv:
        report(rows, audit, unmatched)
    else:
        write(conn, season, rows)
        print(f'performance ratings {season}: {len(rows)} player-games written')
    conn.close()


if __name__ == '__main__':
    main()
