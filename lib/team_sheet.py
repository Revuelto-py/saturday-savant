"""The team page's Team Stats tab: every stat as the team's value, its FBS
percentile and the FBS average, offense beside defense, then the season's
game log. Numbers only, no generated sentences.

Ranking one team needs the whole FBS field, so `field(cur, season)` gathers
every FBS team's value on every row once per season (main.py caches it), and
`sheet(fld, team)` reads one team's rows out of it. `games(...)` builds the
game log from the stored ESPN summaries, the closing lines and the frozen
Savant Forecast.

FBS is the season's savant_ratings field, the same set the percentiles and
ratings are ranked within.
"""
import gzip
import json
import re
import statistics
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo('America/New_York')


def rank_p(rank, n):
    """National rank as a 0-100 percentile, 1st = 100."""
    if rank is None or not n:
        return None
    return 100 if n == 1 else round(100 * (1 - (rank - 1) / (n - 1)))


def ordinal(n):
    return f"{n}{'th' if n % 100 in (11, 12, 13) else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _sg(v, f):
    return (f % v).replace('-', '−')


def fmt_value(v, fmt):
    if v is None:
        return '—'
    if fmt == 'pct':
        return f"{v * 100 if v <= 1 else v:.1f}%"
    if fmt == 'epa':
        return _sg(v, '%+.2f')
    if fmt == 'sgn0':
        return _sg(round(v), '%+d')
    if fmt == 'sgn1':
        return _sg(v, '%+.1f')
    if fmt == 'clock':
        return f"{int(v // 60)}:{int(v % 60):02d}"
    if fmt == '0':
        return f"{int(round(v))}"
    return f"{v:.{int(fmt)}f}"


def _fmt_avg(v, fmt):
    return fmt_value(v, '1' if fmt in ('0', 'sgn0') else fmt)


# ── the rows ──────────────────────────────────────────────────────────────
# (label, format, offense/team accessor, higher is better,
#  defense/opponents accessor, higher is better for this team).
# An accessor takes (team, data) and returns a float or None. None in the
# spec means the site stores no such number for that side.

def _g(t, d, k):
    return (d['ss'].get(t) or {}).get(k, 0.0)


def _pg(k):
    return lambda t, d: _g(t, d, k) / _g(t, d, 'games') if _g(t, d, 'games') else None


def _rate(a, b):
    return lambda t, d: 100 * _g(t, d, a) / _g(t, d, b) if _g(t, d, b) else None


def _div(a, b):
    return lambda t, d: _g(t, d, a) / _g(t, d, b) if _g(t, d, b) else None


def _tot(k):
    return lambda t, d: _g(t, d, k) if t in d['ss'] else None


def _col(src, k):
    def f(t, d):
        row = d[src].get(t)
        return float(row[k]) if row and row.get(k) is not None else None
    return f


def _ypp(o=''):
    def f(t, d):
        plays = _g(t, d, 'rushingAttempts' + o) + _g(t, d, 'passAttempts' + o)
        return _g(t, d, 'totalYards' + o) / plays if plays else None
    return f


def _pts(i):
    return lambda t, d: d['pts'][t][i] / d['pts'][t][2] if t in d['pts'] else None


def _opps_pg(k):
    def f(t, d):
        row, gp = d['ta'].get(t), _g(t, d, 'games')
        return float(row[k]) / gp if row and row.get(k) is not None and gp else None
    return f


SECTIONS = [
    ('ovr', 'Overall', 'Offense', 'Defense', [
        ('Points / game', '1', _pts(0), True, _pts(1), False),
        ('Yards / game', '1', _pg('totalYards'), True, _pg('totalYardsOpponent'), False),
        ('Yards / play', '2', _ypp(), True, _ypp('Opponent'), False),
        ('First downs / game', '1', _pg('firstDowns'), True, _pg('firstDownsOpponent'), False),
        ('EPA / play', 'epa', _col('ts', 'off_ppa'), True, _col('ts', 'def_ppa'), False),
        ('Success rate', 'pct', _col('ts', 'off_success_rate'), True, _col('ts', 'def_success_rate'), False),
        ('Explosiveness', '3', _col('ts', 'off_explosiveness'), True, _col('ts', 'def_explosiveness'), False)]),
    ('pass', 'Passing', 'Offense', 'Defense', [
        ('Pass yards / game', '1', _pg('netPassingYards'), True, _pg('netPassingYardsOpponent'), False),
        ('Completion %', 'pct', _rate('passCompletions', 'passAttempts'), True, _rate('passCompletionsOpponent', 'passAttemptsOpponent'), False),
        ('Yards / attempt', '2', _div('netPassingYards', 'passAttempts'), True, _div('netPassingYardsOpponent', 'passAttemptsOpponent'), False),
        ('Passing TDs', '0', _tot('passingTDs'), True, _tot('passingTDsOpponent'), False),
        ('Interceptions', '0', _tot('interceptions'), False, _tot('interceptionsOpponent'), True),
        ('Sacks / game', '2', _pg('sacksOpponent'), False, _pg('sacks'), True),
        ('EPA / pass', 'epa', _col('ts', 'off_passing_plays_ppa'), True, _col('ts', 'def_passing_plays_ppa'), False),
        ('Pass success rate', 'pct', _col('ts', 'off_passing_success_rate'), True, _col('ts', 'def_passing_success_rate'), False),
        ('Pass explosiveness', '3', _col('ts', 'off_passing_explosiveness'), True, _col('ts', 'def_passing_explosiveness'), False)]),
    ('rush', 'Rushing', 'Offense', 'Defense', [
        ('Rush yards / game', '1', _pg('rushingYards'), True, _pg('rushingYardsOpponent'), False),
        ('Yards / carry', '2', _div('rushingYards', 'rushingAttempts'), True, _div('rushingYardsOpponent', 'rushingAttemptsOpponent'), False),
        ('Rushing TDs', '0', _tot('rushingTDs'), True, _tot('rushingTDsOpponent'), False),
        ('EPA / rush', 'epa', _col('ts', 'off_rushing_plays_ppa'), True, _col('ts', 'def_rushing_plays_ppa'), False),
        ('Rush success rate', 'pct', _col('ts', 'off_rushing_success_rate'), True, _col('ts', 'def_rushing_success_rate'), False),
        ('Rush explosiveness', '3', _col('ts', 'off_rushing_explosiveness'), True, _col('ts', 'def_rushing_explosiveness'), False)]),
    ('line', 'Line play and havoc', 'Offense', 'Defense', [
        ('Line yards / carry', '2', _col('ts', 'off_line_yards'), True, _col('ts', 'def_line_yards'), False),
        ('2nd-level yards / carry', '2', _col('ts', 'off_second_level_yards'), True, _col('ts', 'def_second_level_yards'), False),
        ('Open-field yards / carry', '2', _col('ts', 'off_open_field_yards'), True, _col('ts', 'def_open_field_yards'), False),
        ('Stuff rate', 'pct', _col('ts', 'off_stuff_rate'), False, _col('ts', 'def_stuff_rate'), True),
        ('Power success', 'pct', _col('ts', 'off_power_success'), True, _col('ts', 'def_power_success'), False),
        ('Tackles for loss / game', '2', _pg('tacklesForLossOpponent'), False, _pg('tacklesForLoss'), True),
        # team_advanced keeps havoc for defense only
        ('Havoc rate', 'pct', None, None, _col('ta', 'def_havoc_total'), True),
        ('Front-seven havoc', 'pct', None, None, _col('ta', 'def_havoc_front7'), True),
        ('DB havoc', 'pct', None, None, _col('ta', 'def_havoc_db'), True)]),
    ('sit', 'Situational', 'Offense', 'Defense', [
        ('Third down %', 'pct', _rate('thirdDownConversions', 'thirdDowns'), True, _rate('thirdDownConversionsOpponent', 'thirdDownsOpponent'), False),
        ('Fourth down %', 'pct', _rate('fourthDownConversions', 'fourthDowns'), True, _rate('fourthDownConversionsOpponent', 'fourthDownsOpponent'), False),
        ('Trips inside the 40 / game', '2', _opps_pg('off_scoring_opps'), True, _opps_pg('def_scoring_opps'), False),
        ('Points / trip inside the 40', '2', _col('ta', 'off_pts_per_opp'), True, _col('ta', 'def_pts_per_opp'), False),
        # and down-split EPA for offense only
        ('EPA on standard downs', 'epa', _col('ta', 'off_standard_downs_ppa'), True, None, None),
        ('EPA on passing downs', 'epa', _col('ta', 'off_passing_downs_ppa'), True, None, None)]),
    ('to', 'Turnovers and penalties', None, 'Opponents', [
        ('Turnovers / game', '2', _pg('turnovers'), False, _pg('turnoversOpponent'), True),
        ('Fumbles lost', '0', _tot('fumblesLost'), False, _tot('fumblesLostOpponent'), True),
        ('Interceptions thrown', '0', _tot('interceptions'), False, _tot('interceptionsOpponent'), True),
        ('Turnover margin', 'sgn0', lambda t, d: (_g(t, d, 'turnoversOpponent') - _g(t, d, 'turnovers')) if t in d['ss'] else None, True, None, None),
        ('Penalties / game', '1', _pg('penalties'), False, _pg('penaltiesOpponent'), True),
        ('Penalty yards / game', '1', _pg('penaltyYards'), False, _pg('penaltyYardsOpponent'), True)]),
    ('fld', 'Field position and special teams', None, 'Opponents', [
        ('Drive start, yards to go', '1', _col('ta', 'off_field_pos_avg_start'), False, _col('ta', 'def_field_pos_avg_start'), True),
        ('Kick return average', '1', _div('kickReturnYards', 'kickReturns'), True, _div('kickReturnYardsOpponent', 'kickReturnsOpponent'), False),
        ('Punt return average', '1', _div('puntReturnYards', 'puntReturns'), True, _div('puntReturnYardsOpponent', 'puntReturnsOpponent'), False),
        ('Time of possession', 'clock', _pg('possessionTime'), True, _pg('possessionTimeOpponent'), False),
        ('SP+ special teams', 'sgn1', lambda t, d: d['sp_st'].get(t), True, None, None)]),
]


def _table(cur, sql, season):
    cur.execute(sql, (season,))
    cols = [c[0] for c in cur.description]
    return {r[0]: dict(zip(cols, r)) for r in cur.fetchall()}


def field(cur, season):
    """Every FBS team's value on every row for one season, plus the rating
    ladders and the opponent ranks the game log prints. Plain dicts, so the
    result caches."""
    cur.execute('SELECT team, net_ranking, net_rating, sos FROM savant_ratings WHERE season = %s', (season,))
    svr = {t: (r, float(n) if n is not None else None, float(s) if s is not None else None)
           for t, r, n, s in cur.fetchall()}
    fbs = set(svr)
    if not fbs:
        return None
    ss = {}
    cur.execute('SELECT team, stat, value FROM team_season_stats WHERE season = %s', (season,))
    for t, k, v in cur.fetchall():
        if t in fbs and v is not None:
            ss.setdefault(t, {})[k] = float(v)
    ts = {t: r for t, r in _table(cur, 'SELECT * FROM team_stats WHERE season = %s', season).items() if t in fbs}
    ta = {t: r for t, r in _table(cur, 'SELECT * FROM team_advanced WHERE season = %s', season).items() if t in fbs}
    pts = {}
    cur.execute('''SELECT home_team, away_team, home_points, away_points FROM games
                   WHERE season = %s AND completed = 1 AND home_points IS NOT NULL''', (season,))
    for h, a, hp, ap in cur.fetchall():
        for t, f, g in ((h, hp, ap), (a, ap, hp)):
            if t in fbs:
                p = pts.setdefault(t, [0, 0, 0])
                p[0] += f; p[1] += g; p[2] += 1
    cur.execute('SELECT team, ranking, rating, special_teams_rating FROM sp_ratings WHERE season = %s', (season,))
    sp = [(t, r, float(v) if v is not None else None, float(st) if st is not None else None) for t, r, v, st in cur.fetchall()]
    sp_st = {t: st for t, _, _, st in sp if t in fbs and st is not None}
    d = dict(ss=ss, ts=ts, ta=ta, pts=pts, sp_st=sp_st)

    rows = {}
    for sid, _, _, _, spec in SECTIONS:
        rows[sid] = []
        for label, fmt, mf, mh, of, oh in spec:
            side = lambda fn: {t: v for t in fbs if (v := fn(t, d)) is not None} if fn else None
            rows[sid].append(dict(label=label, fmt=fmt, m=side(mf), mh=mh, o=side(of), oh=oh))

    cur.execute('SELECT name, slug, COALESCE(logo_dark, logo) FROM teams')
    meta = {n: (s, lg) for n, s, lg in cur.fetchall()}
    lad = lambda items: [dict(team=t, rank=r, v=v, slug=meta.get(t, (None, None))[0], logo=meta.get(t, (None, None))[1])
                         for t, r, v in items]
    return dict(
        n=len(fbs), rows=rows,
        sos={t: x[2] for t, x in svr.items() if x[2] is not None},
        sp_st=sp_st,
        svr_rank={t: x[0] for t, x in svr.items()},
        order_svr=lad(sorted(((t, x[0], x[1]) for t, x in svr.items() if x[0]), key=lambda z: (z[1], z[0]))),
        order_sp=lad(sorted(((t, r, v) for t, r, v, _ in sp if r and t in fbs), key=lambda z: (z[1], z[0]))),
    )


def ladder(order, team):
    """Where the team sits in a rating: the top 7 when it is among them, else
    the top 3, a gap (None), and the team between its two neighbours."""
    idx = next((i for i, x in enumerate(order) if x['team'] == team), None)
    if idx is None or idx < 7:
        return order[:7]
    return order[:3] + [None] + order[max(idx - 1, 3):idx + 2]


def _place(vals, team, high):
    """The team's value, rank (ties share the better rank), field size and
    FBS average on one side of one row."""
    if not vals or team not in vals:
        return None
    me = vals[team]
    r = 1 + sum(1 for v in vals.values() if (v > me if high else v < me))
    return dict(v=me, rank=r, n=len(vals), pct=rank_p(r, len(vals)), avg=statistics.mean(vals.values()))


def rank_of(vals, team, high=True):
    p = _place(vals, team, high)
    return p['rank'] if p else None


def sheet(fld, team):
    """The phase tables for one team: per row, each side's text, percentile,
    rank and FBS average, or the reason a side is blank."""
    out = []
    for sid, title, left, right, _ in SECTIONS:
        rows = []
        for r in fld['rows'][sid]:
            cells = []
            for side, high in (('m', r['mh']), ('o', r['oh'])):
                p = _place(r[side], team, high) if r[side] is not None else None
                if p:
                    p['txt'] = fmt_value(p['v'], r['fmt'])
                    p['avg_txt'] = _fmt_avg(p['avg'], r['fmt'])
                    p['ord'] = ordinal(p['rank'])
                    p['pord'] = ordinal(p['pct'])
                cells.append(p)
            if not any(cells):
                continue
            na = ('Already counts both sides' if r['label'] == 'Turnover margin'
                  else f'Rated for {team} only' if r['label'] == 'SP+ special teams' else 'No data')
            rows.append(dict(label=r['label'], m=cells[0], o=cells[1], na=na))
        if rows:
            out.append(dict(id=sid, title=title, left=left or team, right=right, rows=rows))
    return out


def _espn_id(logo):
    m = re.search(r'/(\d+)\.png', logo or '')
    return m.group(1) if m else None


def _box_sides(gz, team, espn_id, home):
    """(team's box, opponent's box) from a stored ESPN summary."""
    try:
        teams = (json.loads(gzip.decompress(gz)).get('boxscore') or {}).get('teams') or []
    except Exception:
        return None, None
    if len(teams) != 2:
        return None, None
    boxes = [({s.get('name'): s.get('displayValue') for s in (t.get('statistics') or [])}, t) for t in teams]
    def mine(t):
        tm = t.get('team') or {}
        if espn_id and str(tm.get('id')) == espn_id:
            return True
        return tm.get('location') == team
    hit = [i for i, (_, t) in enumerate(boxes) if mine(t)]
    if len(hit) != 1:
        hit = [i for i, (_, t) in enumerate(boxes) if t.get('homeAway') == ('home' if home else 'away')]
    if len(hit) != 1:
        return None, None
    i = hit[0]
    return boxes[i][0], boxes[1 - i][0]


def _kick_et(start):
    try:
        dt = datetime.fromisoformat(str(start).replace('Z', '+00:00'))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt = dt.astimezone(ET)
    return f'{dt:%b} {dt.day}'


def games(cur, team, season, team_logo, svr_rank):
    """The season's game log and the Results tiles it feeds."""
    cur.execute('''SELECT g.id, g.week, g.season_type, g.notes, g.home_team, g.away_team, g.home_points,
                          g.away_points, g.completed, g.neutral_site, g.start_date,
                          p.home_prob, p.predicted_margin, b.spread, b.over_under
                     FROM games g
                     LEFT JOIN game_predictions p ON p.game_id = g.id
                     LEFT JOIN betting_lines b ON b.game_id = g.id
                    WHERE g.season = %s AND (g.home_team = %s OR g.away_team = %s)
                    ORDER BY g.start_date''', (season, team, team))
    rows = cur.fetchall()
    if not rows:
        return None
    done_ids = [r[0] for r in rows if r[8] and r[6] is not None]
    gz = {}
    if done_ids:
        cur.execute('SELECT game_id, summary_gz FROM game_summaries WHERE game_id = ANY(%s)', (done_ids,))
        gz = dict(cur.fetchall())
    cur.execute('SELECT name, COALESCE(logo_dark, logo) FROM teams WHERE name = ANY(%s)',
                (list({r[5] if r[4] == team else r[4] for r in rows}),))
    logos = dict(cur.fetchall())
    espn_id = _espn_id(team_logo)

    log, upcoming = [], None
    for gid, wk, stype, notes, h, a, hp, ap, done, ns, start, prob, pm, spread, ou in rows:
        home = h == team
        opp = a if home else h
        post = 'post' in str(stype or '').lower()
        g = dict(id=gid, week=wk, opp=opp, logo=logos.get(opp), opp_rank=svr_rank.get(opp),
                 site='vs' if ns else ('' if home else '@'),
                 label=('CFP' if post and 'playoff' in (notes or '').lower() else 'Bowl' if post else str(wk)))
        if prob is not None:
            g['prob'] = round(100 * (float(prob) if home else 1 - float(prob)))
            g['fc_margin'] = round(float(pm) if home else -float(pm), 1)
        if done and hp is not None:
            pf, pa = (hp, ap) if home else (ap, hp)
            g.update(pf=pf, pa=pa, won=pf > pa, margin=pf - pa)
            if 'fc_margin' in g:
                g['vs_fc'] = round(g['margin'] - g['fc_margin'], 1)
            if spread is not None:
                my = float(spread) if home else -float(spread)   # negative = this team favoured
                g['spread'] = my
                g['ats'] = round(g['margin'] + my, 1)
            mb, ob = _box_sides(gz[gid], team, espn_id, home) if gid in gz else (None, None)
            if mb:
                third = lambda b: (b.get('thirdDownEff') or '').replace('-', '/') or None
                g['box'] = [(mb.get(k), ob.get(k)) for k in ('totalYards', 'netPassingYards', 'rushingYards')]
                g['box'] += [(third(mb), third(ob)), (mb.get('turnovers'), ob.get('turnovers')),
                             (mb.get('possessionTime') or None, ob.get('possessionTime') or None)]
            log.append(g)
        elif not done and upcoming is None:
            g['date'] = _kick_et(start)
            upcoming = g
    if not log and not upcoming:
        return None
    close = [g for g in log if abs(g['margin']) <= 8]
    vs = [g['vs_fc'] for g in log if 'vs_fc' in g]
    return dict(
        log=log, next=upcoming,
        has_fc=any('prob' in g for g in log) or bool(upcoming and 'prob' in upcoming),
        pf=sum(g['pf'] for g in log), pa=sum(g['pa'] for g in log),
        close_w=sum(g['won'] for g in close), close_l=sum(not g['won'] for g in close),
        vs_fc_avg=round(sum(vs) / len(vs), 1) if vs else None,
        beat_fc=sum(1 for x in vs if x > 0), fc_n=len(vs),
    )


if __name__ == '__main__':
    assert rank_p(1, 138) == 100 and rank_p(138, 138) == 0 and rank_p(5, 138) == 97
    assert fmt_value(0.4612, 'pct') == '46.1%' and fmt_value(-0.123, 'epa') == '−0.12'
    assert fmt_value(1993, 'clock') == '33:13' and fmt_value(5, 'sgn0') == '+5'
    assert _place({'A': 3.0, 'B': 3.0, 'C': 1.0}, 'B', True)['rank'] == 1
    assert _place({'A': 3.0, 'B': 3.0, 'C': 1.0}, 'C', False)['rank'] == 1
    assert ordinal(11) == '11th' and ordinal(22) == '22nd'
    o = [dict(team=str(i)) for i in range(1, 21)]
    assert [x['team'] for x in ladder(o, '5')] == [str(i) for i in range(1, 8)]
    assert [x and x['team'] for x in ladder(o, '12')] == ['1', '2', '3', None, '11', '12', '13']
    assert [x and x['team'] for x in ladder(o, '20')] == ['1', '2', '3', None, '19', '20']
    print('ok')
