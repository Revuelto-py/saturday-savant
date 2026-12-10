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
_TD_FORMATS = (
    (re.compile(r'^(?P<passer>.+?) pass to (?P<scorer>.+?) for (?P<yds>\d+) yds?, for a TD\b'), 'pass'),
    (re.compile(r'^(?P<scorer>.+?) run for (?P<yds>\d+) yds?, for a TD\b'), 'run'),
    (re.compile(r'^(?P<scorer>.+?) (?P<yds>\d+) Yd pass from (?P<passer>.+?)(?: \(|\s*$)', re.I), 'pass'),
    (re.compile(r'^(?P<scorer>.+?) (?P<yds>\d+) Yd Run(?: \(|\s*$)', re.I), 'run'),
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
                    'yards': int(m['yds'])}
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
    """(first initial, last name) with suffixes, punctuation and jersey numbers
    dropped, so "C. Kimmons IV" and "Cameron Kimmons" meet. Initials after the
    first ("C.J.") are skipped; a multi-word surname is joined."""
    toks = _tokens(name)
    if not toks:
        return ('', '')
    rest = toks[1:]
    while len(rest) > 1 and len(rest[0]) == 1:
        rest = rest[1:]
    return (toks[0][0], ''.join(rest))


def player_key(first, last):
    """name_key for a players row, from its own first/last columns, so a
    two-word first name cannot leak into the surname."""
    f, l = _tokens(first), _tokens(last)
    return ((f[0][0] if f else ''), ''.join(l))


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


# ── points -> 0-10 ───────────────────────────────────────────────────────────
# (raw, rating) per position: the median qualifying 2026 game -> 5.0, 90th
# percentile -> 7.5, 99th -> 9.0, 99.8th -> 10.0. Frozen: a later game never
# moves an earlier rating. Set from `compute_performance_ratings.py --calibrate`.
ANCHORS = {
    'QB': [(10.0, 5.0), (20.0, 7.5), (30.0, 9.0), (36.0, 10.0)],
    'RB': [(5.0, 5.0), (12.0, 7.5), (20.0, 9.0), (26.0, 10.0)],
    'WR': [(4.0, 5.0), (12.0, 7.5), (20.0, 9.0), (26.0, 10.0)],
    'TE': [(3.0, 5.0), (9.0, 7.5), (16.0, 9.0), (21.0, 10.0)],
}


def to_rating(pos, raw):
    pts = [(0.0, 0.0)] + ANCHORS[pos]
    if raw <= 0:
        return 0.0
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        if raw <= x1:
            return round(y0 + (raw - x0) / (x1 - x0) * (y1 - y0), 1)
    return 10.0


QUALIFIES = {
    'QB': lambda s: _n(s, 'passingAttempts') >= 10,
    'RB': lambda s: _n(s, 'rushingAttempts') + _n(s, 'receptions') >= 6,
    'WR': lambda s: _n(s, 'receptions') >= 1,
    'TE': lambda s: _n(s, 'receptions') >= 1,
}
