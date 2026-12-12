"""Savant Performance Rating: one 0-10 number for a QB/RB/WR/TE game.

Box-score points, with each touchdown and interception reweighted by the moment
it came in (score and clock, Real-style): garbage time counts half, a one-score
game's last eight minutes 1.5x, a tying or go-ahead score there 2x. ESPN's own
win-probability series was tried first and rejected: it is stored out of play
order and its model changes between seasons.

Pure functions only (no DB, no main import). The pipeline that attributes plays
and writes player_game_ratings is pipeline/compute_performance_ratings.py.
Design: docs/superpowers/specs/2026-12-10-savant-performance-rating-design.md
"""
import re
import unicodedata

# ── scoring-play text ────────────────────────────────────────────────────────
# 2026 feed:  "B. Pribula pass to X. Brown for 45 yds, for a TD (W. Bettridge KICK)"
#             "J. Denman run for 2 yds, for a TD (K. Lemmermann KICK)"
# older feed: "Kayden Dixon-Wyatt 9 Yd pass from Jayden Maiava (Caden Chittenden Kick)"
#             "Jayden Maiava 1 Yd Run (Caden Chittenden Kick)"
# Names never contain a comma, so the name groups stop at one: a fumble or a
# lateral ("run for 3 yds, X fumbled, recovered by Y, ... for a TD") cannot be
# read as a clean run or catch by whoever is named first.
_TD = r'for a (?:TD|touchdown)\b'
_TD_FORMATS = (
    (re.compile(r'^(?P<passer>[^,]+?) pass to (?P<scorer>[^,]+?)(?: for (?P<yds>\d+) yds?)?,? ' + _TD), 'pass'),
    (re.compile(r'^(?P<scorer>[^,]+?) run for (?P<yds>\d+) yds?,? ' + _TD), 'run'),
    (re.compile(r'^(?P<scorer>[^,]+?) (?P<yds>\d+) Yd pass from (?P<passer>[^,(]+?)(?: \(|\s*$)', re.I), 'pass'),
    (re.compile(r'^(?P<scorer>[^,]+?) (?P<yds>\d+) Yd Run(?: \(|\s*$)', re.I), 'run'),
)


def parse_scoring_play(text):
    """An offensive rushing or receiving TD as {kind, scorer, passer, yards};
    None for anything else (field goals, safeties, return and defensive TDs)."""
    text = (text or '').strip()
    for rx, kind in _TD_FORMATS:
        m = rx.match(text)
        if m:
            return {'kind': kind, 'scorer': m['scorer'].strip(),
                    'passer': m['passer'].strip() if kind == 'pass' else None,
                    'yards': int(m['yds'] or 0)}
    return None


def interception_passer(text):
    """Who threw it, as written in the play text, or None if not an interception.
    2026 text carries a clock and formation first and a jersey number:
    "(06:23) No Huddle-Shotgun #15 G.Davis pass intercepted by #22 E.Dotson"."""
    head, sep, _ = (text or '').partition(' pass intercepted')
    if not sep:
        return None
    if '#' in head:
        return head[head.rindex('#'):].strip()
    head = re.sub(r'^\(\d+:\d+\)\s*', '', head)
    head = re.sub(r'^(No Huddle-)?Shotgun\s+|^No Huddle\s+', '', head)
    return head.strip() or None


_SUFFIXES = {'jr', 'sr', 'ii', 'iii', 'iv', 'v'}


def _tokens(s):
    s = unicodedata.normalize('NFKD', s or '').encode('ascii', 'ignore').decode().lower()
    s = re.sub(r'#\d+', ' ', s).replace('.', ' ').replace('-', '')
    s = re.sub(r"[^a-z ]", '', s)
    return [t for t in s.split() if t not in _SUFFIXES]


def name_key(name):
    """(first token, surname) from play text, with suffixes, punctuation and
    jersey numbers dropped. The first token is whatever ESPN printed: an
    initial ("C."), a longer prefix it uses to tell teammates apart ("Car."),
    or a full first name. Initials after the first ("C.J.") are skipped; a
    multi-word surname is joined. Compare with same_person()."""
    toks = _tokens(name)
    if not toks:
        return ('', '')
    rest = toks[1:]
    while len(rest) > 1 and len(rest[0]) == 1:
        rest = rest[1:]
    return (toks[0], ''.join(rest))


def player_key(first, last):
    """(full first name, surname) for a players row, from its own columns, so a
    two-word first name cannot leak into the surname ("C.J." -> "cj")."""
    return (''.join(_tokens(first)), ''.join(_tokens(last)))


def same_person(text_key, pkey):
    """Same surname, and the printed first token starts the player's first name."""
    return bool(text_key[0]) and text_key[1] == pkey[1] and pkey[0].startswith(text_key[0])


# ── moment ───────────────────────────────────────────────────────────────────
def minutes_left(period, clock):
    """Minutes left in regulation. Overtime (period 5+) is 0. A missing clock
    reads as the end of its quarter."""
    if period >= 5:
        return 0
    mm, ss = 0, 0
    m = re.match(r'^\s*(\d+):(\d+)', clock or '')
    if m:
        mm, ss = int(m[1]), int(m[2])
    return (4 - period) * 15 + mm + ss / 60


def moment_weight(margin, t, ties_or_leads):
    """margin: the player's team's score minus the opponent's just before the
    play. t: minutes_left(). Garbage 0.5 / normal 1.0 / clutch 1.5 / clutch
    and it ties or takes the lead 2.0."""
    if abs(margin) > 8 + 0.75 * t:
        return 0.5
    if t <= 8 and abs(margin) <= 8:
        return 2.0 if ties_or_leads else 1.5
    return 1.0


# ── box score ────────────────────────────────────────────────────────────────
# The game's own ESPN box score, not player_game_logs: on 2026-12-10 the stored
# logs (mostly ESPN's per-athlete feed) disagreed with it in 2.6% of skill
# player-games, and where they did the box matched CFBD's season totals far
# more often (INTs 41 to 1, receiving yards 124 to 37). It is also the feed the
# scoring plays come from, so TD counts and plays agree.
_BOX = {('passing', 'YDS'): 'passingYards', ('passing', 'TD'): 'passingTouchdowns',
        ('passing', 'INT'): 'interceptions', ('rushing', 'CAR'): 'rushingAttempts',
        ('rushing', 'YDS'): 'rushingYards', ('rushing', 'TD'): 'rushingTouchdowns',
        ('receiving', 'REC'): 'receptions', ('receiving', 'YDS'): 'receivingYards',
        ('receiving', 'TD'): 'receivingTouchdowns', ('fumbles', 'LOST'): 'fumblesLost'}


def box_stats(summary):
    """{ESPN athlete id: stats under the game-log keys} from a summary's box
    score. Every athlete listed in any category is present, so a returner or
    defender with no offensive line maps to {} (he played, and had none)."""
    out = {}
    for team in ((summary.get('boxscore') or {}).get('players') or []):
        for cat in team.get('statistics') or []:
            for a in cat.get('athletes') or []:
                try:
                    aid = int((a.get('athlete') or {}).get('id'))
                except (TypeError, ValueError):
                    continue
                d = out.setdefault(aid, {})
                for label, v in zip(cat.get('labels') or [], a.get('stats') or []):
                    if (cat.get('name'), label) == ('passing', 'C/ATT') and '/' in str(v):
                        c, att = str(v).split('/', 1)
                        if c.strip().isdigit() and att.strip().isdigit():
                            d['completions'], d['passingAttempts'] = int(c), int(att)
                        continue
                    key = _BOX.get((cat.get('name'), label))
                    if key:
                        try:
                            d[key] = int(float(v))
                        except (TypeError, ValueError):
                            pass
    return out


def box_teams(summary, players, home, away):
    """Put each player on the side the game's own box score lists him under,
    returning how many moved. Logs can file a transfer under his old team
    (2026: 45 rows in 41 games). If most of the game disagrees, that is ESPN and
    the games row swapping home/away, not transfers, so every log stands."""
    comps = (((summary.get('header') or {}).get('competitions') or [{}])[0].get('competitors')) or []
    named = {str(c.get('id')): {'home': home, 'away': away}.get(c.get('homeAway')) for c in comps}
    box = {}
    for team in ((summary.get('boxscore') or {}).get('players') or []):
        for cat in team.get('statistics') or []:
            for a in cat.get('athletes') or []:
                box[str((a.get('athlete') or {}).get('id'))] = named.get(str((team.get('team') or {}).get('id')))
    listed = [p for p in players if box.get(str(p['pid']))]
    moved = [p for p in listed if box[str(p['pid'])] != p['team']]
    if 2 * len(moved) >= len(listed):
        return 0
    for p in moved:
        p['team'] = box[str(p['pid'])]
    return len(moved)


# ── attribution ──────────────────────────────────────────────────────────────
def dedupe(players):
    """One game's player list with identity twins collapsed: the same team,
    name and identical box score stored under two player ids (Akron's Marcel
    Williams, 2026). Keeps the active record, then the newer id. Without this
    the performance is listed twice and, as namesakes, neither twin can be
    credited with a TD."""
    import json
    best = {}
    for p in players:
        k = (p['team'], p['key'], json.dumps(p['stats'], sort_keys=True))
        if k not in best or (p.get('active') or 0, p['pid']) > (best[k].get('active') or 0, best[k]['pid']):
            best[k] = p
    return list(best.values())


def timeline(summary):
    """(rows, ok): the scoring plays that move the score cleanly, each as
    (play, side, score before, score after) with scores as (away, home), and
    whether the whole game reconciles (see attribute())."""
    comps = (((summary.get('header') or {}).get('competitions') or [{}])[0].get('competitors')) or []
    espn_side = {str(c.get('id')): c.get('homeAway') for c in comps}
    sps = summary.get('scoringPlays') or []
    final = {c.get('homeAway'): c.get('score') for c in comps}
    rows, prev, ok = [], (0, 0), True
    for sp in sps:
        a_, h_ = int(sp.get('awayScore') or 0), int(sp.get('homeScore') or 0)
        da, dh = a_ - prev[0], h_ - prev[1]
        if (da, dh) == (0, 0):
            continue
        sd = 'away' if da else 'home'
        named = espn_side.get(str((sp.get('team') or {}).get('id')))
        if da < 0 or dh < 0 or (da and dh) or max(da, dh) not in (2, 3, 6, 7, 8) or (named and named != sd):
            ok = False
            continue
        rows.append((sp, sd, prev, (a_, h_)))
        prev = (a_, h_)
    try:
        ok = ok and prev == (int(final['away']), int(final['home']))
    except (KeyError, TypeError, ValueError):
        ok = False

    return rows, ok


_TAG_RANK = {'Game-winner': 3, 'Go-ahead': 2, 'Tying': 1, None: 0}


def attribute(summary, players, home_team):
    """Moment weights for one game's TDs and INTs, keyed by player.

    summary: the stored ESPN summary. players: that game's rated logs as
    {'pid', 'team', 'key' (player_key), 'stats'}. home_team: games.home_team.
    Returns {pid: {'td_m': {'pass'|'rush'|'rec': [m, ...]}, 'int_m': [m, ...],
    'tag': 'Game-winner'|'Go-ahead'|'Tying'|None, 'plays': [...]}} for players
    with a match. Each play is {'kind', 'm', 'q', 'clock', 'margin', 'tag'}:
    margin is the player's team's lead just before it, None when the game
    doesn't reconcile (its weight is then the neutral 1.0).

    A play is credited only to a single player on the right side who still has
    that kind of TD (or INT) left in his box score. The full key (initial and
    surname) wins; the surname alone is a fallback for nicknames. Zero or
    several candidates leave the play unattributed, so it counts at a neutral
    1.0 in raw_points. It is never guessed.
    """
    comps = (((summary.get('header') or {}).get('competitions') or [{}])[0].get('competitors')) or []
    espn_side = {str(c.get('id')): c.get('homeAway') for c in comps}

    def side(p):
        return 'home' if p['team'] == home_team else 'away'

    left = {p['pid']: {'rush': int(_n(p['stats'], 'rushingTouchdowns')),
                       'rec': int(_n(p['stats'], 'receivingTouchdowns')),
                       'pass': int(_n(p['stats'], 'passingTouchdowns')),
                       'int': int(_n(p['stats'], 'interceptions')) if _n(p['stats'], 'passingAttempts') > 0 else 0}
            for p in players}
    out = {}

    def find(name, sd, kind, cands=None):
        # sd None: side unknown, so both teams are searched and only a unique
        # match across the whole game counts.
        cands = cands if cands is not None else [p for p in players
                                                  if sd in (None, side(p)) and left[p['pid']][kind] > 0]
        k = name_key(name)
        hit = [p for p in cands if same_person(k, p['key'])] or [p for p in cands if k[1] and p['key'][1] == k[1]]
        return hit[0] if len(hit) == 1 else None

    def credit(p, kind, m, tag, x, mg):
        left[p['pid']][kind] -= 1
        o = out.setdefault(p['pid'], {'td_m': {}, 'int_m': [], 'tag': None, 'plays': []})
        o['plays'].append({'kind': kind, 'm': m, 'q': int(((x.get('period') or {}).get('number')) or 0) or None,
                           'clock': (x.get('clock') or {}).get('displayValue'), 'margin': mg, 'tag': tag})
        if kind == 'int':
            o['int_m'].append(m)
        else:
            o['td_m'].setdefault(kind, []).append(m)
        if _TAG_RANK[tag] > _TAG_RANK[o['tag']]:
            o['tag'] = tag

    # The scoring timeline: each listed scoring play carries the score after it
    # (PAT included). ESPN's list is sometimes wrong (a 2026 pick-six filed at
    # 0-28 between 7-35 and 7-42, a "safety" worth 16, plays missing at the
    # end), so the moment of a play is only trusted when the whole game
    # reconciles: every listed score moves one side by 2, 3, 6, 7 or 8, agrees
    # with ESPN's scoring team, and the last one is the final. Otherwise every
    # TD and INT in the game is neutral (1.0) and untagged. Plays that change
    # nothing (a fumble the feed filed as a score) are skipped.
    sps = summary.get('scoringPlays') or []
    rows, ok = timeline(summary)
    prev = rows[-1][3] if rows else (0, 0)

    def margin(sd, score):
        return (score[1] - score[0]) if sd == 'home' else (score[0] - score[1])

    def when(x):
        period = int(((x.get('period') or {}).get('number')) or 0)
        return period, minutes_left(period, (x.get('clock') or {}).get('displayValue'))

    winner = ('home' if prev[1] > prev[0] else 'away' if prev[0] > prev[1] else None) if ok else None
    # The winner's last lead-taking score is the game-winner, whatever kind it was.
    gw = max((i for i, (_, sd, b, a) in enumerate(rows) if sd == winner and margin(sd, b) <= 0 < margin(sd, a)),
             default=None)
    context = {id(sp): (i, sd, margin(sd, b), margin(sd, a)) for i, (sp, sd, b, a) in enumerate(rows)}

    for sp in sps:
        td = parse_scoring_play(sp.get('text'))
        if not td:
            continue
        m, tag, before = 1.0, None, None
        if ok and id(sp) in context:
            i, sd, before, after = context[id(sp)]
            period, t = when(sp)
            m = moment_weight(before, t, before <= 0 <= after)
            if period >= 4:
                tag = ('Game-winner' if i == gw else 'Go-ahead' if before <= 0 < after
                       else 'Tying' if before < 0 == after else None)
        else:
            # Still credit the right player, at 1.0. Neither the score nor
            # ESPN's scoring team is trusted for the side here, so find()
            # needs a unique match across both teams.
            sd = None
        kind = 'rush' if td['kind'] == 'run' else 'rec'
        p = find(td['scorer'], sd, kind)
        if p:
            credit(p, kind, m, tag, sp, before)
        if td['passer']:
            p = find(td['passer'], sd, 'pass')
            if p:
                credit(p, 'pass', m, tag, sp, before)

    # Interceptions live in the drive log. The score before one is the last
    # reconciled scoring play strictly earlier in the game; the drive log's own
    # score fields are noisier than the scoring timeline.
    for drive in ((summary.get('drives') or {}).get('previous') or []):
        for play in drive.get('plays') or []:
            if 'Interception' not in ((play.get('type') or {}).get('text') or ''):
                continue
            sd = espn_side.get(str(((play.get('start') or {}).get('team') or {}).get('id')))
            if not sd:
                continue
            m, mg = 1.0, None
            if ok:
                period, t = when(play)
                earlier = [r for r in rows if (when(r[0])[0], -when(r[0])[1]) < (period, -t)]
                score = max(earlier, key=lambda r: (when(r[0])[0], -when(r[0])[1]))[3] if earlier else (0, 0)
                mg = margin(sd, score)
                m = moment_weight(mg, t, False)
            cands = [p for p in players if side(p) == sd and left[p['pid']]['int'] > 0]
            # The only QB with an INT left takes it unless the text names another
            # passer (a receiver's trick-play throw); an unreadable passer is no veto.
            thrower = interception_passer(play.get('text')) or ''
            alone = len(cands) == 1 and name_key(thrower)[1] in ('', cands[0]['key'][1])
            p = cands[0] if alone else find(thrower, sd, 'int', cands)
            if p:
                credit(p, 'int', m, None, play, mg)
    return out


# ── points ───────────────────────────────────────────────────────────────────
def _n(stats, key):
    try:
        return float(stats.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def _weighted(count, ms):
    """Sum of moment weights for `count` box-score events, the first len(ms)
    matched to plays and the rest (unmatched) at a neutral 1.0."""
    count = int(count)
    ms = list(ms or [])[:count]
    return sum(ms) + (count - len(ms)) * 1.0


def raw_points(pos, stats, td_m, int_m):
    """Box-score points with TDs and INTs moment-weighted. The same terms apply
    to every position (a receiver's trick-play TD pass is real production);
    only the per-carry charge is RB-only, since a QB's college rushing line
    already carries his sack yardage."""
    att = _n(stats, 'passingAttempts')
    pts = (0.04 * _n(stats, 'passingYards')
           + 4 * _weighted(_n(stats, 'passingTouchdowns'), td_m.get('pass'))
           - 0.25 * max(0.0, att - _n(stats, 'completions'))
           + 0.1 * _n(stats, 'rushingYards')
           + 6 * _weighted(_n(stats, 'rushingTouchdowns'), td_m.get('rush'))
           + 0.5 * _n(stats, 'receptions')
           + 0.1 * _n(stats, 'receivingYards')
           + 6 * _weighted(_n(stats, 'receivingTouchdowns'), td_m.get('rec'))
           - 2 * _n(stats, 'fumblesLost'))
    # The game log files a defender's interceptions under the same key as a
    # passer's, so only count them as thrown when he actually threw.
    if att > 0:
        pts -= 3 * _weighted(_n(stats, 'interceptions'), int_m)
    if pos == 'RB':
        pts -= 0.15 * _n(stats, 'rushingAttempts')
    return pts


# The same sum as raw_points, line by line, for the "how it was scored" panel:
# (label, box-score key, points per unit, which moment weights apply).
_LINES = (('Passing yards', 'passingYards', 0.04, None), ('Passing TDs', 'passingTouchdowns', 4, 'pass'),
          ('Incompletions', None, -0.25, None), ('Interceptions', 'interceptions', -3, 'int'),
          ('Rushing yards', 'rushingYards', 0.1, None), ('Rushing TDs', 'rushingTouchdowns', 6, 'rush'),
          ('Carries', 'rushingAttempts', -0.15, None), ('Receptions', 'receptions', 0.5, None),
          ('Receiving yards', 'receivingYards', 0.1, None), ('Receiving TDs', 'receivingTouchdowns', 6, 'rec'),
          ('Fumbles lost', 'fumblesLost', -2, None))


def breakdown(pos, stats, td_m, int_m):
    """raw_points as its non-zero lines: {'label', 'n', 'per', 'w', 'pts'}, where
    w is n for a plain stat and the summed moment weights for TDs and INTs, and
    pts = per * w. The lines sum to raw_points exactly (the check asserts it)."""
    att = _n(stats, 'passingAttempts')
    out = []
    for label, key, per, mom in _LINES:
        if key is None:
            n = max(0.0, att - _n(stats, 'completions'))
        elif (mom == 'int' and att <= 0) or (key == 'rushingAttempts' and pos != 'RB'):
            continue
        else:
            n = _n(stats, key)
        if not n:
            continue
        w = n if mom is None else _weighted(n, int_m if mom == 'int' else td_m.get(mom))
        n, w = (int(n) if n == int(n) else n), (int(w) if mom is None and w == int(w) else w)
        out.append({'label': label, 'n': n, 'per': per, 'w': w, 'pts': per * w})
    return out


# ── points -> 0-10 ───────────────────────────────────────────────────────────
# (raw, rating) per position: the median qualifying 2026 game -> 5.0, 90th
# percentile -> 7.5, 99th -> 9.0, and the season's best game -> 10.0, so the
# top 1% spreads over 9-10 instead of tying at 10. Frozen: a later game never
# moves an earlier rating, and one better than 2026's best caps at 10.0.
# Set from `compute_performance_ratings.py --calibrate`.
ANCHORS = {   # calibrated 2026-12-10 on 2026 games through the conference title games
    'QB': [(12.2, 5.0), (28.2, 7.5), (41.9, 9.0), (58.9, 10.0)],  # n=1786
    'RB': [(6.8, 5.0), (19.4, 7.5), (35.7, 9.0), (57.8, 10.0)],   # n=3259
    'WR': [(4.8, 5.0), (16.3, 7.5), (30.2, 9.0), (51.7, 10.0)],   # n=7022
    'TE': [(2.8, 5.0), (10.6, 7.5), (20.8, 9.0), (36.4, 10.0)],   # n=2630
}


def to_rating(pos, raw):
    pts = [(0.0, 0.0)] + ANCHORS[pos]
    if raw <= 0:
        return 0.0
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if raw <= x1:
            return round(y0 + (raw - x0) / (x1 - x0) * (y1 - y0), 1)
    return 10.0


def tier(pos, raw):
    """Where raw points sit among the position's qualifying games (the anchors
    are the median, 90th and 99th percentiles), not read off the rounded rating."""
    a = [x for x, _ in ANCHORS[pos]]
    return 'top 1%' if raw >= a[2] else 'top 10%' if raw >= a[1] else 'top 50%' if raw >= a[0] else 'bottom 50%'


# ── the /performances drawer ─────────────────────────────────────────────────
_MINUS = '−'
_POS_NAME = {'QB': 'quarterback', 'RB': 'running back', 'WR': 'receiver', 'TE': 'tight end'}
_KIND = {'pass': 'TD pass', 'rush': 'Rushing TD', 'rec': 'TD catch', 'int': 'Interception'}
_EVENTS = {'Passing TDs': ('pass', 'TD pass', 'TD passes'), 'Rushing TDs': ('rush', 'rushing TD', 'rushing TDs'),
           'Receiving TDs': ('rec', 'TD catch', 'TD catches'), 'Interceptions': ('int', 'interception', 'interceptions')}


def _signed(x):
    return ('+' if x >= 0 else _MINUS) + f'{abs(x):.2f}'


def _plain(x):
    return (_MINUS if x < 0 else '') + f'{abs(x):g}'


def explain(pos, raw, rating, bd, season_best):
    """A stored breakdown as the drawer reads it: each point line, each TD/INT's
    moment, a note on anything counted at x1, and where raw lands on the curve.
    rating is the stored one: it was rated from the unrounded points, so
    to_rating(raw) on the 2-dp raw is a tenth off at 141 of 19,225 2026 ties.
    season_best is the season's highest raw at pos, so "the most by any" is
    claimed only for the game that holds it."""
    bd = bd or {}
    items = []
    for it in bd.get('items') or []:
        d = f"{_plain(it['n'])} × {_plain(it['per'])}"
        if it['w'] != it['n']:
            d += f", moments {_signed((it['w'] - it['n']) * it['per'])}"
        items.append({'label': it['label'], 'detail': d, 'pts': _signed(it['pts']), 'neg': it['pts'] < 0})
    plays = []
    for p in bd.get('plays') or []:
        q, mg = p['q'] or 0, p['margin']
        plays.append({'w': f"×{p['m']:g}", 'cls': {2.0: 'x2', 1.5: 'x15', 0.5: 'x05'}.get(p['m'], 'x1'),
                      'kind': _KIND[p['kind']],
                      'when': '' if not q else f"Q{q} {p['clock']}" if q <= 4 else 'OT' if q == 5 else f'{q - 4}OT',
                      'sit': '' if mg is None else 'tied' if mg == 0 else f'down {-mg}' if mg < 0 else f'up {mg}',
                      'tag': p['tag']})
    events = sum(it['n'] for it in bd.get('items') or [] if it['label'] in _EVENTS)
    notes = []
    if bd and not events:
        notes.append('No touchdowns or interceptions: every point came from the box score lines.')
    elif events and bd.get('reconciled') is False:
        notes.append("This game's scoring plays don't add up to its final score, "
                     "so every touchdown and interception in it counts at ×1.")
    # Box-score TDs/INTs with no credited play: unnamed, a name two teammates
    # share, one past his box count, or no play-by-play stored at all.
    shown = [p['kind'] for p in bd.get('plays') or []]
    rest = [f"{n:g} {one if n == 1 else many}" for it in bd.get('items') or [] if it['label'] in _EVENTS
            for kind, one, many in [_EVENTS[it['label']]] if (n := it['n'] - shown.count(kind)) > 0]
    if rest:
        what = ' and '.join([', '.join(rest[:-1]), rest[-1]] if len(rest) > 1 else rest)
        why = (', as this game has no play-by-play.' if 'reconciled' in bd and bd['reconciled'] is None
               else " the play-by-play couldn't tie to this player.")
        notes.append(f"{'Also at' if shown else 'At'} ×1: {what}{why}")
    a, name = ANCHORS[pos], _POS_NAME[pos]
    pts = [(0.0, 0.0)] + a
    seg = next((i for i in range(1, len(pts)) if raw <= pts[i][0]), None)
    if raw <= 0:
        sentence, on = f'{_MINUS if raw < 0 else ""}{abs(raw):.2f} points is at or below zero, so it rates 0.0.', set()
    elif season_best is not None and raw >= season_best and rating == 10.0 and round(raw, 1) <= a[-1][0]:
        # the game the scale's best was taken from (rounded to 0.1, so 57.82 sets a 57.8 best)
        sentence, on = f'{raw:.2f} points is the most by any {name} this season, so it sets 10.0.', {3}
    elif seg is None:   # past the scale's best (a bowl game beating it): capped there, not "setting" it
        sentence, on = f'{raw:.2f} points is past the best on the {name} scale, so it rates 10.0.', {3}
    else:
        (x0, _), (x1, _) = pts[seg - 1], pts[seg]
        sentence = f'{raw:.2f} points falls between {x0:g} and {x1:g} on the {name} scale, so it rates {rating:.1f}.'
        on = {seg - 2, seg - 1}
    cells = [{'y': f'{y:.1f}', 'x': f'{x:g} pts', 'label': label, 'on': i in on}
             for i, ((x, y), label) in enumerate(zip(a, ('Typical', 'Top 10%', 'Top 1%', 'Best')))]
    return {'items': items, 'total': f'{raw:.2f}', 'plays': plays, 'note': ' '.join(notes),
            'cells': cells, 'sentence': sentence, 'pos_name': name}


QUALIFIES = {
    'QB': lambda s: _n(s, 'passingAttempts') >= 10,
    'RB': lambda s: _n(s, 'rushingAttempts') + _n(s, 'receptions') >= 6,
    'WR': lambda s: _n(s, 'receptions') >= 1,
    'TE': lambda s: _n(s, 'receptions') >= 1,
}


def game_context(team, home, away, home_pts, away_pts):
    """(home_away, opponent, result) for team from its games row: 'W 31-21', the
    higher score first. None when the team isn't in the row or it has no score.
    The games row is the authority: player logs can keep a home/away flip CFBD
    later corrected (the 2026 Big Ten title game)."""
    if home_pts is None or away_pts is None or team not in (home, away):
        return None
    side, opp = ('home', away) if team == home else ('away', home)
    mine, theirs = (home_pts, away_pts) if side == 'home' else (away_pts, home_pts)
    wl = 'W' if mine > theirs else 'L' if mine < theirs else 'T'
    return side, opp, f'{wl} {max(mine, theirs)}-{min(mine, theirs)}'
