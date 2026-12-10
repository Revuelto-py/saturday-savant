"""Self-check for the Savant Performance Rating (lib/performance.py and the
attribution in pipeline/compute_performance_ratings.py). No database needed.

Usage:  python3 tools/check_performance_ratings.py
"""
import os as _os, sys as _sys
ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if ROOT not in _sys.path:
    _sys.path.insert(0, ROOT)

from lib.performance import (parse_scoring_play, interception_passer, name_key,
                             minutes_left, moment_weight, raw_points, to_rating, QUALIFIES)

# ── scoring-play text, both ESPN formats ─────────────────────────────────────
assert parse_scoring_play('B. Pribula pass to X. Brown for 45 yds, for a TD (W. Bettridge KICK)') == \
    {'kind': 'pass', 'scorer': 'X. Brown', 'passer': 'B. Pribula', 'yards': 45}
assert parse_scoring_play('J. Denman run for 2 yds, for a TD (K. Lemmermann KICK)') == \
    {'kind': 'run', 'scorer': 'J. Denman', 'passer': None, 'yards': 2}
assert parse_scoring_play('X. Brown run for 1 yd, for a TD (W. Bettridge KICK)')['yards'] == 1
assert parse_scoring_play('Kayden Dixon-Wyatt 9 Yd pass from Jayden Maiava (Caden Chittenden Kick)') == \
    {'kind': 'pass', 'scorer': 'Kayden Dixon-Wyatt', 'passer': 'Jayden Maiava', 'yards': 9}
assert parse_scoring_play('Jayden Maiava 1 Yd Run (Caden Chittenden Kick)') == \
    {'kind': 'run', 'scorer': 'Jayden Maiava', 'passer': None, 'yards': 1}
assert parse_scoring_play('Austin Carlisle 1 Yd Run (Abram Murray PAT blocked)')['scorer'] == 'Austin Carlisle'
for not_offense in ('A. Burrell 20 yd FG GOOD', 'Trajan Sinatra 22 Yd Field Goal  ',
                    'B. Allen pass intercepted, D. Saunders return  for 35 yds, for a TD (J. Echeverria Lozano KICK)',
                    'Team Safety'):
    assert parse_scoring_play(not_offense) is None, not_offense

assert interception_passer('(06:23) No Huddle-Shotgun #15 G.Davis pass intercepted by #22 E.Dotson at the') == '#15 G.Davis'
assert interception_passer('Wilton Speight pass intercepted Ronnie Harrison return for 0 yds') == 'Wilton Speight'
assert interception_passer('Jerod Evans run for 4 yds to the NDame 38') is None

# ── names: initials, suffixes, jersey numbers, hyphens ──────────────────────
assert name_key('C. Kimmons IV') == name_key('Cameron Kimmons') == ('c', 'kimmons')
assert name_key('#9 W.Shields') == ('w', 'shields')
assert name_key('D. Murray Jr.') == ('d', 'murray')
assert name_key('C.J. Smith') == ('c', 'smith')
assert name_key('K. Dixon-Wyatt') == name_key('Kayden Dixon-Wyatt') == ('k', 'dixonwyatt')
assert name_key('J. Echeverria Lozano') == ('j', 'echeverrialozano')

# ── clock ────────────────────────────────────────────────────────────────────
assert minutes_left(4, '8:00') == 8.0
assert minutes_left(1, '15:00') == 60.0
assert minutes_left(2, '0:30') == 30.5
assert minutes_left(5, '') == 0
assert minutes_left(6, '0:00') == 0

# ── moment tiers ─────────────────────────────────────────────────────────────
assert moment_weight(21, 15, False) == 0.5      # up 21 entering the 4th: garbage
assert moment_weight(-35, 30, False) == 0.5     # down 35 at the half: garbage either side
assert moment_weight(3, 5, False) == 1.5        # one score, last 8 minutes
assert moment_weight(-3, 5, True) == 2.0        # ... and it takes the lead
assert moment_weight(0, 0, True) == 2.0         # overtime
assert moment_weight(7, 40, False) == 1.0
assert moment_weight(14, 50, False) == 1.0      # 14-0 in the 1st is not garbage

# ── raw points ───────────────────────────────────────────────────────────────
qb = {'completions': 20, 'passingAttempts': 30, 'passingYards': 300, 'passingTouchdowns': 3,
      'interceptions': 1, 'rushingAttempts': 5, 'rushingYards': 40, 'rushingTouchdowns': 1, 'fumblesLost': 0}
# 12 yds + 4*(2+1+1 unmatched) - 0.25*10 inc - 3*1.5 + 4 rush + 6*0.5
assert abs(raw_points('QB', qb, {'pass': [2.0, 1.0], 'rush': [0.5]}, [1.5]) - 28.0) < 1e-9
rb = {'rushingAttempts': 20, 'rushingYards': 120, 'rushingTouchdowns': 2, 'receptions': 3,
      'receivingYards': 25, 'fumblesLost': 1}
# 12 yds - 3 carries + 12 TDs (1 matched, 1 unmatched) + 1.5 rec + 2.5 rec yds - 2 fumble
assert abs(raw_points('RB', rb, {'rush': [1.0]}, []) - 23.0) < 1e-9
# a two-way WR's "interceptions" are ones he CAUGHT on defense: no charge without a pass thrown
wr = {'receptions': 5, 'receivingYards': 80, 'receivingTouchdowns': 1, 'interceptions': 1, 'passingAttempts': 0}
assert abs(raw_points('WR', wr, {}, []) - 16.5) < 1e-9
assert raw_points('TE', {}, {}, []) == 0

# ── points -> 0-10 ───────────────────────────────────────────────────────────
for pos in ('QB', 'RB', 'WR', 'TE'):
    assert to_rating(pos, -5) == 0 and to_rating(pos, 0) == 0
    assert to_rating(pos, 10_000) == 10
    seq = [to_rating(pos, x / 2) for x in range(0, 200)]
    assert seq == sorted(seq), pos

assert QUALIFIES['QB']({'passingAttempts': 10}) and not QUALIFIES['QB']({'passingAttempts': 9})
assert QUALIFIES['RB']({'rushingAttempts': 4, 'receptions': 2}) and not QUALIFIES['RB']({'rushingAttempts': 5})
assert QUALIFIES['WR']({'receptions': 1}) and not QUALIFIES['TE']({'receptions': 0})

print('performance ratings: ok')
