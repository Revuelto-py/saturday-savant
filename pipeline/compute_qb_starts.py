"""Derive each team's starting quarterback per game into qb_starts.

No feed publishes games started for college players. CFBD has nothing, and
ESPN's per-game roster flags starters only from 2026 on. What every stored ESPN
summary (game_summaries, 2016 on) does carry is the box score, which lists
passers by athlete id, and the play-by-play, whose text names the players. So
the starter is the quarterback named first in his team's plays: a pass, a
scramble, a QB keeper. Handoffs name only the back, so they never mislead.

Candidates are the team's box-score passers plus any rusher we know is a QB
(a starter can leave before throwing: Rutgers' Dylan Lonergan, 2026, one
carry). A candidate we know plays elsewhere (a receiver's trick-play pass) is
dropped. A candidate missing from `players`, such as most FCS opponents, is
kept, since we can't rule him out. A summary with no play-by-play falls back
to the passer with the most attempts, and the row's `method` records it.

Measured against ESPN's 2026 starter flags: 584 of 587 sampled team-games
(99.5%). The fallback covers about 1% of team-games, all of them summaries
without plays.

    python3 pipeline/compute_qb_starts.py              # games not yet derived
    python3 pipeline/compute_qb_starts.py --season 2025
    python3 pipeline/compute_qb_starts.py --all
"""
import os as _os, sys as _sys
ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if ROOT not in _sys.path:
    _sys.path.insert(0, ROOT)
import argparse
import gzip
import json
import os
import re

import psycopg2
from psycopg2.extras import execute_values
from dotenv import load_dotenv

load_dotenv(_os.path.join(ROOT, '.env'))

DDL = '''
    CREATE TABLE IF NOT EXISTS qb_starts (
        game_id    BIGINT  NOT NULL,
        team_id    INTEGER NOT NULL,      -- ESPN team id, from the summary
        season     INTEGER NOT NULL,
        player_id  INTEGER,               -- NULL: no passer at all that game
        method     TEXT    NOT NULL,      -- only | text | most_att | none
        PRIMARY KEY (game_id, team_id)
    )
'''


_ACTION = re.compile(r' (?:pass|run|rush|sacked|scramble|kneel|spike)', re.I)


def starters(summary, pos):
    """{espn team id: (player id or None, method)} for one game summary."""
    plays = [(str((dv.get('team') or {}).get('id')), p.get('text') or '')
             for dv in (summary.get('drives') or {}).get('previous', [])
             for p in dv.get('plays', [])]
    out = {}
    for tm in (summary.get('boxscore') or {}).get('players', []):
        tid = str(tm['team']['id'])
        cands, seen = [], set()
        for st in tm.get('statistics', []):
            if st.get('name') not in ('passing', 'rushing'):
                continue
            for a in st.get('athletes', []):
                ath = a.get('athlete') or {}
                pid = str(ath.get('id'))
                att = 0
                if st['name'] == 'passing':
                    try:
                        att = int(str(a['stats'][0]).split('/')[1])
                    except (IndexError, ValueError, KeyError):
                        pass
                    if att <= 0:
                        continue
                elif pos.get(pid) != 'QB':
                    continue
                if pid in seen:
                    continue
                seen.add(pid)
                cands.append((pid, ath.get('displayName') or '', ath.get('firstName') or '',
                              ath.get('lastName') or '', att))
        cands = [x for x in cands if pos.get(x[0], 'QB') == 'QB'] or cands
        if not cands:
            out[tid] = (None, 'none')
            continue
        if len(cands) == 1:
            out[tid] = (cands[0][0], 'only')
            continue
        # Play text spells a name in full ("Darius Wade pass incomplete") or
        # as "#8 C.Hurst pass incomplete", depending on the season's feed.
        names = []
        for pid, dn, fn, ln, _ in cands:
            vs = {dn}
            if fn and ln:
                vs |= {f'{fn[0]}.{ln}', f'{fn[0]}. {ln}'}
            names.append((pid, [v for v in vs if v]))
        # The box score and the play text can disagree on a first name: the
        # box says "Tommy Castellanos", the plays "Thomas Castellanos", so a
        # full-name match missed him and credited his relief QB with three
        # 2023 starts. So the last name with any first name of the same
        # initial also counts ("Thomas"/"Tommy", "Michael"/"Mike"), but only
        # as the play's actor (the words before "pass", "run", "sacked"),
        # never as a receiver or tackler further along. The initial is what
        # keeps "#0 D.Williams rush" (a back) from crediting QB Cardell
        # Williams.
        lasts = [ln for _p, _d, _f, ln, _a in cands]
        by_last = [(pid, re.compile(rf"\b{re.escape(fn[0])}[\w'.-]*\.?\s*{re.escape(ln)}\b"))
                   for pid, _d, fn, ln, _a in cands if fn and ln and lasts.count(ln) == 1]
        found = None
        for ptid, text in plays:
            if ptid != tid:
                continue
            hits = [(min(text.find(v) for v in vs if v in text), pid)
                    for pid, vs in names if any(v in text for v in vs)]
            if not hits:
                verb = _ACTION.search(text)
                actor = text[:verb.start()] if verb else ''
                hits = [(m.start(), pid) for pid, rx in by_last if (m := rx.search(actor))]
            if hits:
                found = min(hits)[1]
                break
        out[tid] = (found, 'text') if found else (max(cands, key=lambda x: x[4])[0], 'most_att')
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--season', type=int)
    ap.add_argument('--all', action='store_true')
    args = ap.parse_args()

    conn = psycopg2.connect(os.getenv('DATABASE_URL'), keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3)
    cur = conn.cursor()
    cur.execute(DDL)
    cur.execute('CREATE INDEX IF NOT EXISTS idx_qb_starts_player ON qb_starts (player_id)')
    conn.commit()

    cur.execute("SELECT id::text, position FROM players WHERE position IS NOT NULL")
    pos = dict(cur.fetchall())

    if args.all:
        where, params = '', ()
    elif args.season:
        where, params = 'WHERE g.season = %s', (args.season,)
    else:
        where, params = 'WHERE NOT EXISTS (SELECT 1 FROM qb_starts q WHERE q.game_id = s.game_id)', ()

    # A named cursor streams the blobs: the cron box has 512 MB, and a
    # season of summaries is ~25 MB compressed and ten times that parsed.
    # Writes go through their own connection in batches, so a dropped
    # connection late in a full backfill keeps everything flushed before it.
    wconn = psycopg2.connect(os.getenv('DATABASE_URL'), keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=3)
    wcur = wconn.cursor()

    def flush(batch):
        execute_values(wcur, '''
            INSERT INTO qb_starts (game_id, team_id, season, player_id, method) VALUES %s
            ON CONFLICT (game_id, team_id) DO UPDATE SET
                season = EXCLUDED.season, player_id = EXCLUDED.player_id, method = EXCLUDED.method
        ''', batch)
        wconn.commit()

    read = conn.cursor(name='qb_starts_read')
    read.itersize = 50
    read.execute(f'SELECT s.game_id, g.season, s.summary_gz FROM game_summaries s '
                 f'JOIN games g ON g.id = s.game_id {where}', params)
    batch, games, by = [], 0, {}
    for gid, season, gz in read:
        games += 1
        try:
            summary = json.loads(gzip.decompress(bytes(gz)))
        except (OSError, ValueError):
            continue
        for tid, (pid, method) in starters(summary, pos).items():
            try:
                batch.append((gid, int(tid), season, int(pid) if pid else None, method))
            except ValueError:
                continue
            by[method] = by.get(method, 0) + 1
        if games % 200 == 0:
            flush(batch)
            batch = []
    if batch:
        flush(batch)
    read.close()
    print(f'qb_starts: {games} games, {sum(by.values())} team-games {by}')
    wconn.close()
    conn.close()


if __name__ == '__main__':
    main()
