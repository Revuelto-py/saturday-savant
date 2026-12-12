"""Self-check for the Savant Performance Rating (lib/performance.py and the
attribution in pipeline/compute_performance_ratings.py). No database needed.

Usage:  python3 tools/check_performance_ratings.py
"""
import os as _os, sys as _sys
ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if ROOT not in _sys.path:
    _sys.path.insert(0, ROOT)

from lib.performance import (parse_scoring_play, interception_passer, name_key, same_person, player_key,
                             minutes_left, moment_weight, raw_points, to_rating, QUALIFIES,
                             game_context, explain, tier)

# ── scoring-play text, both ESPN formats ─────────────────────────────────────
assert parse_scoring_play('B. Pribula pass to X. Brown for 45 yds, for a TD (W. Bettridge KICK)') == \
    {'kind': 'pass', 'scorer': 'X. Brown', 'passer': 'B. Pribula', 'yards': 45}
assert parse_scoring_play('J. Denman run for 2 yds, for a TD (K. Lemmermann KICK)') == \
    {'kind': 'run', 'scorer': 'J. Denman', 'passer': None, 'yards': 2}
assert parse_scoring_play('X. Brown run for 1 yd, for a TD (W. Bettridge KICK)')['yards'] == 1
# some games drop the comma before "for a TD"
assert parse_scoring_play('D. Hill run for 4 yds for a TD (C. Talty KICK)')['scorer'] == 'D. Hill'
assert parse_scoring_play('M. Griffis pass to J. Melvin for 1 yd for a TD (N. Perez KICK)')['passer'] == 'M. Griffis'
assert parse_scoring_play('Kayden Dixon-Wyatt 9 Yd pass from Jayden Maiava (Caden Chittenden Kick)') == \
    {'kind': 'pass', 'scorer': 'Kayden Dixon-Wyatt', 'passer': 'Jayden Maiava', 'yards': 9}
assert parse_scoring_play('Jayden Maiava 1 Yd Run (Caden Chittenden Kick)') == \
    {'kind': 'run', 'scorer': 'Jayden Maiava', 'passer': None, 'yards': 1}
assert parse_scoring_play('Austin Carlisle 1 Yd Run (Abram Murray PAT blocked)')['scorer'] == 'Austin Carlisle'
assert parse_scoring_play('G. Davidson run for 75 yds for a touchdown')['yards'] == 75
assert parse_scoring_play("T. Fa'avae pass to B. Karhu, for a TD (G. Glasgow KICK)") == \
    {'kind': 'pass', 'scorer': 'B. Karhu', 'passer': "T. Fa'avae", 'yards': 0}
for not_offense in ('A. Burrell 20 yd FG GOOD',
                    # fumbles and laterals: whoever "scored" is not a clean runner/receiver
                    'T. McLeish run for -10 yds, T. McLeish fumbled, recovered by Z. Moultrie-Goddard, Z. Moultrie-Goddard returned for a TD',
                    'Jar. Curtis run for 1 yd, Jar. Curtis fumbled, recovered by Jar. Curtis, Jar. Curtis returned for a TD (B. Taylor KICK)',
                    'T. Hughes pass, lat. to E. Richardson for 4 yds, lat. to S. Harris for 8 yds, for a TD (E. Sandvik KICK)',
                    'D. Coleman pass to B. Burton for 3 yds, B. Burton fumbled, forced by C. McKenzie, recovered by C. McKenzie, C. McKenzie run for 5 yds, for a TD', 'Trajan Sinatra 22 Yd Field Goal  ',
                    'B. Allen pass intercepted, D. Saunders return  for 35 yds, for a TD (J. Echeverria Lozano KICK)',
                    'Team Safety'):
    assert parse_scoring_play(not_offense) is None, not_offense

assert interception_passer('(06:23) No Huddle-Shotgun #15 G.Davis pass intercepted by #22 E.Dotson at the') == '#15 G.Davis'
assert interception_passer('Wilton Speight pass intercepted Ronnie Harrison return for 0 yds') == 'Wilton Speight'
assert interception_passer('Jerod Evans run for 4 yds to the NDame 38') is None

# ── names: initials, suffixes, jersey numbers, hyphens ──────────────────────
assert name_key('C. Kimmons IV') == ('c', 'kimmons') and name_key('Cameron Kimmons') == ('cameron', 'kimmons')
assert name_key('#9 W.Shields') == ('w', 'shields')
assert name_key('D. Murray Jr.') == ('d', 'murray')
assert name_key('C.J. Smith') == ('c', 'smith')
assert name_key('K. Dixon-Wyatt') == ('k', 'dixonwyatt')
assert name_key('J. Echeverria Lozano') == ('j', 'echeverrialozano')
# ESPN separates teammates with a longer first-name prefix ("Car. Cheeks" vs "Cash Cheeks")
assert name_key('Car. Cheeks') == ('car', 'cheeks')
assert player_key('Carver', 'Cheeks') == ('carver', 'cheeks') and player_key('C.J.', 'Smith') == ('cj', 'smith')
assert same_person(name_key('C. Kimmons IV'), player_key('Cameron', 'Kimmons IV'))
assert same_person(name_key('Car. Cheeks'), player_key('Carver', 'Cheeks'))
assert not same_person(name_key('Car. Cheeks'), player_key('Cash', 'Cheeks'))
assert same_person(name_key('C.J. Smith'), player_key('C.J.', 'Smith'))
assert same_person(name_key('CJ Smith'), player_key('C.J.', 'Smith'))
assert not same_person(name_key('Cameron Kimmons'), player_key('Cam', 'Kimmons'))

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

# ── attribution: which player each TD / INT belongs to, and its moment ──────
from lib.performance import attribute, dedupe, box_stats


def summary(scoring=(), plays=(), final=None):
    """scoring rows: (text, period, clock, away, home[, ESPN team id]).
    final: (away, home) on the header; defaults to the last row's score."""
    rows = [r if len(r) == 6 else r + (None,) for r in scoring]
    fa, fh = final or ((rows[-1][3], rows[-1][4]) if rows else (0, 0))
    return {'header': {'competitions': [{'competitors': [{'homeAway': 'home', 'id': '1', 'score': str(fh)},
                                                         {'homeAway': 'away', 'id': '2', 'score': str(fa)}]}]},
            'scoringPlays': [dict({'text': t, 'period': {'number': p}, 'clock': {'displayValue': c},
                                   'awayScore': aw, 'homeScore': hm}, **({'team': {'id': tid}} if tid else {}))
                             for t, p, c, aw, hm, tid in rows],
            'drives': {'previous': [{'plays': list(plays)}]}}


def pl(pid, team, first, last, **stats):
    return {'pid': pid, 'team': team, 'key': player_key(first, last), 'stats': stats}


TD = 'Z. Zed run for 1 yd, for a TD (K KICK)'   # a scorer nobody here is
FG = 'A. Kicker 30 yd FG GOOD'
# away 20, home 17 after three quarters, every step a clean score
TO_20_17 = [(TD, 1, '10:00', 7, 0), (TD, 1, '5:00', 7, 7), (TD, 2, '10:00', 14, 7), (TD, 2, '5:00', 14, 14),
            (FG, 3, '10:00', 17, 14), (FG, 3, '8:00', 17, 17), (FG, 3, '5:00', 20, 17)]
GW = ('J. Smith pass to T. Jones for 20 yds, for a TD (K. Kicker KICK)', 4, '2:00', 20, 24)
QB_WR = [pl(1, 'Home U', 'Jake', 'Smith', passingTouchdowns=1, passingAttempts=30),
         pl(2, 'Home U', 'Tom', 'Jones', receivingTouchdowns=1)]

# A 4th-quarter go-ahead TD pass that holds up: QB and receiver both get 2.0
# and the Game-winner tag.
out = attribute(summary(TO_20_17 + [GW]), QB_WR, 'Home U')
assert out[1]['td_m'] == {'pass': [2.0]} and out[1]['tag'] == 'Game-winner', out
assert out[2]['td_m'] == {'rec': [2.0]} and out[2]['tag'] == 'Game-winner', out

# A listed scoring play that changes nothing (a fumble the feed filed as a
# score) is skipped, and the game still reconciles.
NOOP = ('T. Hines run for 7 yds, T. Hines fumbled, recovered by K. Kostus', 4, '1:00', 20, 24)
assert attribute(summary(TO_20_17 + [GW, NOOP]), QB_WR, 'Home U')[1]['td_m'] == {'pass': [2.0]}

# The feed's scores don't add up (a 16-point "safety"): every TD in that game
# is neutral and untagged rather than weighted off a wrong score.
BAD = [(TD, 1, '10:00', 7, 0), ('J. Mandal sacked for a SAFETY', 2, '7:14', 7, 16), (TD, 2, '5:00', 7, 7)]
out = attribute(summary(BAD + [(FG, 3, '5:00', 20, 17), GW]), QB_WR, 'Home U')
assert out[1]['td_m'] == {'pass': [1.0]} and out[1]['tag'] is None, out
# The last listed score isn't the final (plays missing from the list): neutral.
out = attribute(summary(TO_20_17 + [GW], final=(27, 24)), QB_WR, 'Home U')
assert out[1]['td_m'] == {'pass': [1.0]} and out[1]['tag'] is None, out
# ESPN says the other team scored it: neutral.
out = attribute(summary(TO_20_17 + [GW[:5] + ('2',)]), QB_WR, 'Home U')
assert out[1]['td_m'] == {'pass': [1.0]} and out[1]['tag'] is None, out
assert attribute(summary(TO_20_17 + [GW[:5] + ('1',)]), QB_WR, 'Home U')[1]['td_m'] == {'pass': [2.0]}

# Same go-ahead score in the 1st quarter: weight 1.0 and no tag.
s = summary([('J. Smith run for 5 yds, for a TD (K. Kicker KICK)', 1, '9:00', 0, 7)])
out = attribute(s, [pl(1, 'Home U', 'Jake', 'Smith', rushingTouchdowns=1)], 'Home U')
assert out[1]['td_m'] == {'rush': [1.0]} and out[1]['tag'] is None, out

# Two players with the same initial and surname: the TD goes to neither.
out = attribute(s, [pl(1, 'Home U', 'Jake', 'Smith', rushingTouchdowns=1),
                    pl(3, 'Home U', 'Jalen', 'Smith', rushingTouchdowns=1)], 'Home U')
assert out == {}, out

# ESPN's longer prefixes tell same-initial teammates apart.
s2 = summary([('E. Colson pass to Car. Cheeks for 13 yds, for a TD (K KICK)', 1, '9:00', 0, 7),
              ('E. Colson pass to Cash Cheeks for 9 yds, for a TD (K KICK)', 2, '9:00', 0, 14)])
out = attribute(s2, [pl(6, 'Home U', 'Carver', 'Cheeks', receivingTouchdowns=1),
                     pl(7, 'Home U', 'Cash', 'Cheeks', receivingTouchdowns=1)], 'Home U')
assert out[6]['td_m'] == {'rec': [1.0]} and out[7]['td_m'] == {'rec': [1.0]}, out

# A namesake on the OTHER team is never a candidate.
out = attribute(s, [pl(1, 'Home U', 'Jake', 'Smith', rushingTouchdowns=1),
                    pl(3, 'Away St', 'Jalen', 'Smith', rushingTouchdowns=1)], 'Home U')
assert list(out) == [1], out

# Nickname in the feed ("Bobby" for Robert): surname alone, unique on that
# side with a TD left, is enough.
s = summary([('Bobby Jones 5 Yd Run (K. Kicker Kick)', 2, '3:00', 0, 7)])
out = attribute(s, [pl(4, 'Home U', 'Robert', 'Jones', rushingTouchdowns=1)], 'Home U')
assert out[4]['td_m'] == {'rush': [1.0]}, out

# The box score caps it: one rushing TD in the box, two plays with his name.
s = summary([('J. Smith run for 5 yds, for a TD (K KICK)', 1, '9:00', 0, 7),
             ('J. Smith run for 3 yds, for a TD (K KICK)', 2, '9:00', 0, 14)])
out = attribute(s, [pl(1, 'Home U', 'Jake', 'Smith', rushingTouchdowns=1)], 'Home U')
assert out[1]['td_m'] == {'rush': [1.0]}, out

# Garbage time: up 28 in the 4th.
s = summary([(TD, 1, '9:00', 0, 7), (TD, 2, '9:00', 0, 14), (TD, 3, '9:00', 0, 21), (TD, 3, '1:00', 0, 28),
             ('J. Smith run for 5 yds, for a TD (K KICK)', 4, '10:00', 0, 35)])
out = attribute(s, [pl(1, 'Home U', 'Jake', 'Smith', rushingTouchdowns=1)], 'Home U')
assert out[1]['td_m'] == {'rush': [0.5]}, out

# Interception: the throwing team's only QB with an INT in the box takes it.
# The score before it comes from the reconciled scoring plays (away 20, home 17
# at 3:00 of the 4th), not the drive log's own score fields, which are noisier
# (here deliberately wrong at 0-0).
def int_play(period, clock):
    return {'type': {'text': 'Pass Interception Return'}, 'period': {'number': period},
            'clock': {'displayValue': clock}, 'awayScore': 0, 'homeScore': 0, 'start': {'team': {'id': '1'}},
            'text': f'({clock}) Shotgun #7 J.Smith pass intercepted by #2 X.Young at the 30'}
QBS = [pl(1, 'Home U', 'Jake', 'Smith', interceptions=1, passingAttempts=30),
       pl(5, 'Home U', 'Ty', 'Backup', interceptions=0, passingAttempts=2)]
out = attribute(summary(TO_20_17, plays=[int_play(4, '3:00')]), QBS, 'Home U')
assert out[1]['int_m'] == [1.5], out   # down 3, 3 minutes left: clutch
assert 5 not in out
# ... and in a game whose scores don't reconcile, neutral
out = attribute(summary(BAD, plays=[int_play(4, '3:00')]), QBS, 'Home U')
assert out[1]['int_m'] == [1.0], out
# ... but never when the play names someone else: a receiver's trick-play pass
# is not the QB's interception (2026: 9 of 1,071 single-QB credits named another passer)
trick = dict(int_play(4, '3:00'), text='(3:00) Shotgun #87 J.Ulrich pass intercepted by #2 X.Young at the 30')
out = attribute(summary(TO_20_17, plays=[trick]), QBS, 'Home U')
assert 1 not in out, out
# a play whose passer can't be read still goes to the only QB who threw one
out = attribute(summary(TO_20_17, plays=[dict(int_play(4, '3:00'), text='pass intercepted by X.Young')]), QBS, 'Home U')
assert out[1]['int_m'] == [1.5], out

# One player stored under two ids (Akron's Marcel Williams, 2026) with the
# same box score: rate him once, under the active record.
twins = [dict(pl(4244849, 'Akron', 'Marcel', 'Williams', receptions=5), active=0),
         dict(pl(5193341, 'Akron', 'Marcel', 'Williams', receptions=5), active=1),
         dict(pl(9, 'Akron', 'Mike', 'Williams', receptions=2), active=1)]
assert sorted(p['pid'] for p in dedupe(twins)) == [9, 5193341]
# same name, different box score: two real players, keep both
assert len(dedupe([dict(pl(1, 'A', 'Jo', 'Li', receptions=1), active=1),
                   dict(pl(2, 'A', 'Jo', 'Li', receptions=3), active=1)])) == 2

# Stats come from the game's own ESPN box score (it agreed with CFBD's season
# totals far more often than the stored game logs did, 2026-12-10).
bx = {'boxscore': {'players': [{'team': {'displayName': 'T'}, 'statistics': [
    {'name': 'passing', 'labels': ['C/ATT', 'YDS', 'AVG', 'TD', 'INT', 'QBR'],
     'athletes': [{'athlete': {'id': '5141571'}, 'stats': ['18/29', '247', '8.5', '1', '2', '--']}]},
    {'name': 'rushing', 'labels': ['CAR', 'YDS', 'AVG', 'TD', 'LONG'],
     'athletes': [{'athlete': {'id': '5141571'}, 'stats': ['6', '-12', '-2.0', '0', '9']}]},
    {'name': 'receiving', 'labels': ['REC', 'YDS', 'AVG', 'TD', 'LONG'],
     'athletes': [{'athlete': {'id': '77'}, 'stats': ['4', '104', '26.0', '1', '61']}]},
    {'name': 'fumbles', 'labels': ['FUM', 'LOST', 'REC'],
     'athletes': [{'athlete': {'id': '77'}, 'stats': ['1', '1', '0']}]},
    {'name': 'kickReturns', 'labels': ['NO', 'YDS'],
     'athletes': [{'athlete': {'id': '99'}, 'stats': ['2', '41']}]}]}]}}
b = box_stats(bx)
assert b[5141571] == {'completions': 18, 'passingAttempts': 29, 'passingYards': 247, 'passingTouchdowns': 1,
                      'interceptions': 2, 'rushingAttempts': 6, 'rushingYards': -12, 'rushingTouchdowns': 0}, b
assert b[77] == {'receptions': 4, 'receivingYards': 104, 'receivingTouchdowns': 1, 'fumblesLost': 1}, b
# in the box only as a returner: he is in the game with no offensive stats,
# and that answer wins over whatever his stored log says
assert b[99] == {}, b
assert box_stats({}) == {}

# The box score also says which side each athlete played for. A transfer's log
# can file him under his old team (2026: 45 rows in 41 games, every one the home
# team); the box score's side wins.
from lib.performance import box_teams
def bt(*rows):   # (athlete id, ESPN team id); team 1 is home, 2 away
    return {'header': {'competitions': [{'competitors': [{'homeAway': 'home', 'id': '1'}, {'homeAway': 'away', 'id': '2'}]}]},
            'boxscore': {'players': [{'team': {'id': tid}, 'statistics': [
                {'name': 'receiving', 'labels': ['REC'], 'athletes': [{'athlete': {'id': str(aid)}, 'stats': ['1']}]}]}
                for aid, tid in rows]}}
ps = [pl(1, 'Home U', 'Al', 'One'), pl(2, 'Home U', 'Bo', 'Two'), pl(3, 'Away U', 'Cy', 'Three'), pl(4, 'Home U', 'Di', 'Four')]
assert box_teams(bt((1, '1'), (2, '2'), (3, '2')), ps, 'Home U', 'Away U') == 1
assert [p['team'] for p in ps] == ['Home U', 'Away U', 'Away U', 'Home U']   # 4 isn't in the box: his log stands
# Most of the game disagreeing is ESPN and the games row swapping home/away, not
# transfers: every log stands.
ps = [pl(1, 'Home U', 'Al', 'One'), pl(2, 'Home U', 'Bo', 'Two'), pl(3, 'Away U', 'Cy', 'Three')]
assert box_teams(bt((1, '2'), (2, '2'), (3, '1')), ps, 'Home U', 'Away U') == 0
assert [p['team'] for p in ps] == ['Home U', 'Home U', 'Away U']
assert box_teams({}, ps, 'Home U', 'Away U') == 0

# No summary at all (or one without plays): nothing attributed, no crash.
assert attribute({}, [pl(1, 'Home U', 'Jake', 'Smith', rushingTouchdowns=1)], 'Home U') == {}

# ── side, opponent and result come from the games row, never the player's log ─
# (logs of the 2026 Big Ten title game kept CFBD's flipped sides: Indiana "L 31-21")
assert game_context('Indiana', 'Indiana', 'UCLA', 31, 21) == ('home', 'UCLA', 'W 31-21')
assert game_context('UCLA', 'Indiana', 'UCLA', 31, 21) == ('away', 'Indiana', 'L 31-21')
assert game_context('Rice', 'Florida Atlantic', 'Rice', 51, 49) == ('away', 'Florida Atlantic', 'L 51-49')
assert game_context('Nobody', 'Indiana', 'UCLA', 31, 21) is None
assert game_context('Indiana', 'Indiana', 'UCLA', None, None) is None

# ── stat line: a position's lead stat shows only when non-zero, or when it is all there is ─
from pipeline.compute_performance_ratings import stat_line
assert stat_line('WR', {'receptions': 0, 'rushingYards': 109, 'completions': 10, 'passingAttempts': 17,
                        'passingTouchdowns': 2}) == '109 rush yds · 10/17 passing, 2 TD'   # James Tyre, AAC title game
assert stat_line('WR', {'receptions': 0}) == '0 rec · 0 yds'
assert stat_line('TE', {'receptions': 4, 'receivingYards': 81, 'receivingTouchdowns': 2}) == '4 rec · 81 yds · 2 TD'
assert stat_line('RB', {'receptions': 3, 'receivingYards': 40}) == '3 rec, 40 yds'
assert stat_line('RB', {'rushingAttempts': 22, 'rushingYards': 212, 'rushingTouchdowns': 3}) == '22 car · 212 yds · 3 TD'
assert stat_line('QB', {'rushingYards': 20}) == '20 rush yds'
assert stat_line('QB', {'completions': 6, 'passingAttempts': 11, 'passingYards': 178}) == '6/11 · 178 yds'

# ── breakdown: how a game's score was built, for the card's "how it was scored" panel ─
# Each credited TD / INT keeps its moment: quarter, clock, the player's team's
# margin just before it (None when the game doesn't reconcile), weight and tag.
out = attribute(summary(TO_20_17 + [GW]), QB_WR, 'Home U')
assert out[1]['plays'] == [{'kind': 'pass', 'm': 2.0, 'q': 4, 'clock': '2:00', 'margin': -3, 'tag': 'Game-winner'}], out
assert out[2]['plays'] == [{'kind': 'rec', 'm': 2.0, 'q': 4, 'clock': '2:00', 'margin': -3, 'tag': 'Game-winner'}], out
out = attribute(summary(BAD + [(FG, 3, '5:00', 20, 17), GW]), QB_WR, 'Home U')
assert out[1]['plays'] == [{'kind': 'pass', 'm': 1.0, 'q': 4, 'clock': '2:00', 'margin': None, 'tag': None}], out
out = attribute(summary(TO_20_17, plays=[int_play(4, '3:00')]), QBS, 'Home U')
assert out[1]['plays'] == [{'kind': 'int', 'm': 1.5, 'q': 4, 'clock': '3:00', 'margin': -3, 'tag': None}], out

# The parts add up to raw_points exactly, in reading order, zero lines left out.
from lib.performance import breakdown
qb = {'passingAttempts': 11, 'completions': 6, 'passingYards': 178, 'passingTouchdowns': 1, 'interceptions': 1,
      'rushingAttempts': 20, 'rushingYards': 180, 'rushingTouchdowns': 5, 'fumblesLost': 1}
td_m, int_m = {'rush': [2.0, 1.5, 1.0, 0.5], 'pass': [1.0]}, [1.5]      # one rush TD unmatched: 1.0
items = breakdown('QB', qb, td_m, int_m)
assert [i['label'] for i in items] == ['Passing yards', 'Passing TDs', 'Incompletions', 'Interceptions',
                                       'Rushing yards', 'Rushing TDs', 'Fumbles lost'], items
assert abs(sum(i['pts'] for i in items) - raw_points('QB', qb, td_m, int_m)) < 1e-9
rush = items[5]
assert (rush['n'], rush['per'], rush['w'], rush['pts']) == (5, 6, 6.0, 36.0), rush   # 2+1.5+1+0.5+1 = 6 weighted TDs
assert (items[3]['n'], items[3]['per'], items[3]['w'], items[3]['pts']) == (1, -3, 1.5, -4.5), items[3]
assert (items[0]['n'], items[0]['per'], items[0]['w']) == (178, 0.04, 178), items[0]
rb = {'rushingAttempts': 22, 'rushingYards': 212, 'rushingTouchdowns': 3, 'receptions': 2, 'receivingYards': 15}
items = breakdown('RB', rb, {}, [])
assert [i['label'] for i in items] == ['Rushing yards', 'Rushing TDs', 'Carries', 'Receptions', 'Receiving yards'], items
assert abs(sum(i['pts'] for i in items) - raw_points('RB', rb, {}, [])) < 1e-9
# a receiver's interceptions in the log are a defender's stat, not thrown: no line, as in raw_points
assert breakdown('WR', {'receptions': 3, 'receivingYards': 40, 'interceptions': 1}, {}, []) == [
    {'label': 'Receptions', 'n': 3, 'per': 0.5, 'w': 3, 'pts': 1.5},
    {'label': 'Receiving yards', 'n': 40, 'per': 0.1, 'w': 40, 'pts': 4.0}]

# ── the /performances drawer: lines, moments, the curve ──────────────────────
M = '−'
bd = {'reconciled': True,
      'items': [{'label': 'Passing yards', 'n': 178, 'per': 0.04, 'w': 178, 'pts': 7.12},
                {'label': 'Interceptions', 'n': 1, 'per': -3, 'w': 1.5, 'pts': -4.5},
                {'label': 'Rushing TDs', 'n': 2, 'per': 6, 'w': 3.0, 'pts': 18.0}],
      'plays': [{'kind': 'int', 'm': 1.5, 'q': 4, 'clock': '6:10', 'margin': -3, 'tag': None},
                {'kind': 'rush', 'm': 1.0, 'q': 2, 'clock': '5:00', 'margin': 14, 'tag': None},
                {'kind': 'rush', 'm': 2.0, 'q': 5, 'clock': '0:00', 'margin': 0, 'tag': 'Game-winner'}]}
R = to_rating
e = explain('QB', 20.62, R('QB', 20.62), bd, 58.87)
assert [(i['label'], i['detail'], i['pts'], i['neg']) for i in e['items']] == [
    ('Passing yards', '178 × 0.04', '+7.12', False),
    ('Interceptions', f'1 × {M}3, moments {M}1.50', f'{M}4.50', True),
    ('Rushing TDs', '2 × 6, moments +6.00', '+18.00', False)], e['items']
assert e['total'] == '20.62'
assert [(p['w'], p['cls'], p['kind'], p['when'], p['sit'], p['tag']) for p in e['plays']] == [
    ('×1.5', 'x15', 'Interception', 'Q4 6:10', 'down 3', None),
    ('×1', 'x1', 'Rushing TD', 'Q2 5:00', 'up 14', None),
    ('×2', 'x2', 'Rushing TD', 'OT', 'tied', 'Game-winner')], e['plays']
assert e['note'] == '', e['note']
assert [(c['y'], c['x'], c['label'], c['on']) for c in e['cells']] == [
    ('5.0', '12.2 pts', 'Typical', True), ('7.5', '28.2 pts', 'Top 10%', True),
    ('9.0', '41.9 pts', 'Top 1%', False), ('10.0', '58.9 pts', 'Best', False)], e['cells']
assert e['sentence'] == f"20.62 points falls between 12.2 and 28.2 on the quarterback scale, so it rates {to_rating('QB', 20.62):.1f}.", e['sentence']
# the sentence quotes the stored rating (rated from unrounded points), never a recomputation from the 2-dp raw
assert explain('WR', 1.2, 1.3, bd, 51.7)['sentence'].endswith('so it rates 1.3.')
# the season's best names itself only when it IS the stored max, not the rounded anchor
assert explain('QB', 58.87, R('QB', 58.87), bd, 58.87)['sentence'] == '58.87 points is the most by any quarterback this season, so it sets 10.0.'
assert [c['on'] for c in explain('QB', 58.87, R('QB', 58.87), bd, 58.87)['cells']] == [False, False, False, True]
assert 'most by any' not in explain('QB', 58.85, R('QB', 58.85), bd, 58.87)['sentence']
assert explain('QB', 59.5, R('QB', 59.5), bd, 60.0)['sentence'] == '59.50 points is past the best on the quarterback scale, so it rates 10.0.'
# a game past the scale's best is capped there, even as the season's new best: it doesn't "set" 10.0
assert explain('QB', 61.0, 10.0, bd, 61.0)['sentence'] == '61.00 points is past the best on the quarterback scale, so it rates 10.0.'
# ...but the game the scale's best was taken from sets it, even when that best was rounded down (RB 57.82 -> 57.8)
assert explain('RB', 57.82, 10.0, bd, 57.82)['sentence'] == '57.82 points is the most by any running back this season, so it sets 10.0.'
assert explain('QB', 5.0, R('QB', 5.0), bd, 58.87)['sentence'].startswith('5.00 points falls between 0 and 12.2')
assert [c['on'] for c in explain('QB', 5.0, R('QB', 5.0), bd, 58.87)['cells']] == [True, False, False, False]
assert explain('RB', -1.2, R('RB', -1.2), {'reconciled': True, 'items': [], 'plays': []}, 57.82)['sentence'] == \
    f'{M}1.20 points is at or below zero, so it rates 0.0.'
assert explain('WR', 3.0, R('WR', 3.0), {'reconciled': True, 'items': [], 'plays': []}, 51.7)['cells'][0]['label'] == 'Typical'
# notes: no TDs/INTs; an unreconciled game; TDs the play-by-play never named
assert explain('WR', 4.0, R('WR', 4.0), {'reconciled': True, 'items': [{'label': 'Receptions', 'n': 2, 'per': 0.5, 'w': 2, 'pts': 1.0}],
                           'plays': []}, 51.7)['note'] == 'No touchdowns or interceptions: every point came from the box score lines.'
un = dict(bd, reconciled=False, plays=[dict(p, m=1.0, margin=None, tag=None) for p in bd['plays']])
assert explain('QB', 20.62, R('QB', 20.62), un, 58.87)['note'] == \
    "This game's scoring plays don't add up to its final score, so every touchdown and interception in it counts at ×1."
assert explain('QB', 20.62, R('QB', 20.62), un, 58.87)['plays'][0]['sit'] == ''
# (unmatched can mean unnamed, a name two teammates share, or one past his box
# score's count: "couldn't tie", not "didn't name")
assert explain('QB', 20.62, R('QB', 20.62), dict(bd, plays=bd['plays'][:1]), 58.87)['note'] == \
    "Also at ×1: 2 rushing TDs the play-by-play couldn't tie to this player."
assert explain('QB', 20.62, R('QB', 20.62), dict(bd, plays=bd['plays'][:2]), 58.87)['note'] == \
    "Also at ×1: 1 rushing TD the play-by-play couldn't tie to this player."
assert explain('QB', 20.62, R('QB', 20.62), dict(bd, plays=[]), 58.87)['note'] == \
    "At ×1: 1 interception and 2 rushing TDs the play-by-play couldn't tie to this player."
# no summary stored for the game: there is no play-by-play to blame
assert explain('QB', 20.62, R('QB', 20.62), dict(bd, reconciled=None, plays=[]), 58.87)['note'] == \
    "At ×1: 1 interception and 2 rushing TDs, as this game has no play-by-play."
assert explain('QB', 20.62, R('QB', 20.62), None, 58.87)['items'] == [] and explain('QB', 20.62, R('QB', 20.62), None, 58.87)['note'] == ''
assert explain('QB', 20.62, R('QB', 20.62), {k: v for k, v in un.items() if k != 'reconciled'}, 58.87)['note'] == ''   # no flag stored: no claim
assert explain('QB', 20.62, R('QB', 20.62), bd, 58.87)['plays'][2]['when'] == 'OT' and \
    explain('QB', 20.62, R('QB', 20.62), dict(bd, plays=[dict(bd['plays'][0], q=6)]), 58.87)['plays'][0]['when'] == '2OT'
# tier comes from raw against the anchors, not the rounded rating
assert [tier('QB', x) for x in (41.9, 41.89, 28.2, 12.2, 12.1)] == ['top 1%', 'top 10%', 'top 10%', 'top 50%', 'bottom 50%']

print('performance ratings: ok')
