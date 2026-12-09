"""Season simulator: how often each FBS team reaches each stage (title game,
conference title, Playoff, bye, quarterfinal, semifinal, final, national title).

Two modes, switched by whether the committee has set the bracket (cfp_seeds):

Seed mode (the regular season). The rest of the season is played out n times:
  * completed results are fixed (records from _compute_conference_standings)
  * every remaining game through selection day is decided by its stored Savant
    Forecast probability (game_predictions, scored = 0)
  * a conference title game CFBD has scheduled is played between its two real
    teams at its forecast; a played one keeps its real champion. Until then the
    top two by conference record meet (a tie broken head-to-head among the tied
    teams, then by rating with noise standing in for each league's later
    tiebreakers). Hypothetical title games and Playoff games use the Savant
    Rating gap (logistic, 9-point scale; first round on the higher seed's campus)

  Selection and seeding follow the committee's 2026 protocol:
  * automatic bids for the ACC, Big Ten, Big 12 and SEC champions, and for the
    single highest-ranked team from the American, C-USA, MAC, Mountain West,
    Pac-12 and Sun Belt (champion or not)
  * Notre Dame is in if ranked in the top 12; the rest fill by ranking
  * seeds follow the ranking (top four = byes); an automatic qualifier ranked
    outside the top 12 is seeded last
  * games after selection day are ignored (Army-Navy)

  The committee's RANKING: once the committee has published one this season,
  its latest order is the starting point (mapped onto the stand-in's score
  scale) and each simulated win or loss since moves a team 3.5 points. Before
  that, the stand-in alone: Savant Rating + 3.5 per game over .500 + half the
  strength of schedule. Either way a head-to-head pass follows among near-equal
  teams. Backtested on every 2024-26 committee week: predicting the
  selection-day ranking, the anchored order's mean rank error is 1.90 against
  the stand-in's 2.86 (15 starting weeks, results between them known).

Title mode (after selection day). The committee's twelve teams in its seeds;
the season before it is history. A fixed 12-team bracket is small enough to
weigh every outcome exactly, so there is no sampling: each pair of teams can
only meet in one round, and their chance in it is, in order of preference,
  * the real result, once that game is played
  * the stored Savant Forecast of the real game, once it is scheduled
  * the Savant Forecast model's neutral-site number for the pair, computed by
    pipeline/predict_games.py for every pair in the field (cfp_pairs:{season})
  * the Savant Rating gap, if neither exists yet
The Savant Forecast beats the rating gap on late-season and bowl games
(2025-26, 617 games: Brier 0.189 against 0.193), and it is the number the
game pages show, so the two pages agree.

Run weekly by pipeline/simulate_season.py (and in December and January after
each Playoff result); /simulator reads the stored result.
"""
import math
import random

POWER = ('ACC', 'Big 12', 'Big Ten', 'SEC')
GROUP_OF_SIX = ('American Athletic', 'Conference USA', 'Mid-American',
                'Mountain West', 'Pac-12', 'Sun Belt')
INDEPENDENT = 'FBS Independents'
FIELD = 12
# Home field in Savant Rating points: the walk-forward backtest's fitted edge
# under the 2026-10-07 calibration (2017-26, 5,709 games), applied to the
# on-campus first round.
HFA_PTS = 2.7
SCALE = 9.0
PER_WIN = 3.5
STAGES = ('ccg', 'champ', 'cfp', 'bye', 'qf', 'semi', 'final', 'title')

# The fixed bracket, as seed numbers. First round on the higher seed's campus;
# its winner meets the bye seed named with it. No reseeding.
FIRST_ROUND = ((8, 9, 1), (5, 12, 4), (7, 10, 2), (6, 11, 3))   # (host, visitor, plays)
# Quarterfinals in bracket order: 1 v 8/9 and 4 v 5/12 meet in one semifinal,
# 2 v 7/10 and 3 v 6/11 in the other.


def selection_day(season):
    """First Sunday of December: the committee's final ranking."""
    import datetime
    d = datetime.date(season, 12, 1)
    return (d + datetime.timedelta(days=(6 - d.weekday()) % 7)).isoformat()


def logistic(gap):
    return 1 / (1 + math.exp(-gap / SCALE))


def load(cursor, season, standings_fn):
    """Everything a simulation needs, from the database.

    standings_fn is main._compute_conference_standings (passed in so this module
    doesn't import the Flask app)."""
    stand = standings_fn(cursor, season)
    cursor.execute('SELECT team, net_rating, sos FROM savant_ratings WHERE season = %s', (season,))
    rating = {t: (float(n) if n is not None else -10.0, float(s or 0)) for t, n, s in cursor.fetchall()}
    teams = []
    for conf, rows in stand.items():
        for r in rows:
            n = r['name']
            rt, sos = rating.get(n, (-10.0, 0.0))
            teams.append(dict(team=n, conf=conf, w=r['wins'], l=r['losses'],
                              cw=r['conf_wins'], cl=r['conf_losses'], rating=rt, sos=sos))
    idx = {t['team']: i for i, t in enumerate(teams)}

    # Remaining games through selection day, each at its forecast. A conference
    # title game is not one of them: it would count as a league win and then
    # be played a second time by the pairing below. Its two teams are the
    # conference's pairing instead.
    cursor.execute('''
        SELECT p.home_team, p.away_team, p.home_prob, g.notes
          FROM game_predictions p JOIN games g ON g.id = p.game_id
         WHERE p.season = %s AND p.scored = 0 AND COALESCE(g.completed, 0) = 0
           AND LEFT(g.start_date, 10) <= %s
    ''', (season, selection_day(season)))
    games, ccg_set = [], {}
    for h, a, p, notes in cursor.fetchall():
        hi, ai = idx.get(h, -1), idx.get(a, -1)
        if hi < 0 and ai < 0:
            continue
        same = (hi >= 0 and ai >= 0 and teams[hi]['conf'] == teams[ai]['conf']
                and teams[hi]['conf'] != INDEPENDENT)
        if same and 'championship' in (notes or '').lower():
            ccg_set[teams[hi]['conf']] = (hi, ai, float(p))
            continue
        games.append((hi, ai, float(p), same))

    cursor.execute('''SELECT home_team, away_team, home_points, away_points, notes, season_type
                        FROM games WHERE season = %s AND completed = 1 AND home_points IS NOT NULL''', (season,))
    h2h, ccg_done = {}, {}
    for h, a, hp, ap, notes, stype in cursor.fetchall():
        if h in idx and a in idx and hp != ap:
            w, l = (idx[h], idx[a]) if hp > ap else (idx[a], idx[h])
            if stype != 'SeasonType.REGULAR':
                continue
            if 'championship' in (notes or '').lower() and teams[w]['conf'] == teams[l]['conf']:
                ccg_done[teams[w]['conf']] = (w, l)      # (champion, runner-up)
            h2h[(w, l)] = h2h.get((w, l), 0) + 1

    # The committee's latest ranking this season, and each team's net wins
    # since it (games of its week onward: a ranking labelled week K is the one
    # released after week K-1's games).
    committee, since = {}, {}
    try:
        cursor.execute('SELECT MAX(week) FROM cfp_rankings WHERE season = %s', (season,))
        wk = cursor.fetchone()[0]
        if wk is not None:
            cursor.execute('SELECT team, rank FROM cfp_rankings WHERE season = %s AND week = %s', (season, wk))
            committee = {idx[t]: r for t, r in cursor.fetchall() if t in idx}
            cursor.execute('''SELECT home_team, away_team, home_points, away_points FROM games
                               WHERE season = %s AND completed = 1 AND season_type = 'SeasonType.REGULAR'
                                 AND week >= %s AND home_points <> away_points''', (season, wk))
            for h, a, hp, ap in cursor.fetchall():
                for t, won in ((h, hp > ap), (a, ap > hp)):
                    if t in idx:
                        since[idx[t]] = since.get(idx[t], 0) + (1 if won else -1)
    except Exception:
        cursor.connection.rollback()

    # The real bracket, once selection day has come, and its games so far.
    field, cfp_games, pairs = [], [], {}
    try:
        cursor.execute('SELECT team FROM cfp_seeds WHERE season = %s ORDER BY seed', (season,))
        field = [t for t, in cursor.fetchall()]
    except Exception:
        cursor.connection.rollback()
    if len(field) == FIELD:
        cursor.execute('''
            SELECT g.id, g.home_team, g.away_team, g.completed, g.home_points, g.away_points,
                   g.notes, g.start_date, COALESCE(g.neutral_site, 0), p.home_prob
              FROM games g LEFT JOIN game_predictions p ON p.game_id = g.id
             WHERE g.season = %s AND g.notes ILIKE 'College Football Playoff%%'
        ''', (season,))
        for gid, h, a, done, hp, ap, notes, start, neutral, prob in cursor.fetchall():
            if h in field and a in field:
                cfp_games.append(dict(id=gid, home=h, away=a, notes=notes, start=start,
                                      neutral=bool(neutral),
                                      winner=(h if hp > ap else a) if done and hp is not None and hp != ap else None,
                                      home_prob=float(prob) if prob is not None else None))
        try:
            import gzip, json
            cursor.execute('SELECT payload FROM pool_store WHERE key = %s', (f'cfp_pairs:{season}',))
            row = cursor.fetchone()
            if row and row[0]:
                stored = json.loads(gzip.decompress(bytes(row[0])))
                if set(stored.get('teams', ())) == set(field):
                    pairs = stored['p']
        except Exception:
            cursor.connection.rollback()

    cursor.execute('''SELECT home_team, away_team FROM games WHERE season = %s AND completed = 1
                        AND season_type = 'SeasonType.REGULAR' AND notes ILIKE '%%championship%%' ''', (season,))
    in_ccg = {t for pair in cursor.fetchall() for t in pair}
    champs = {r['name'] for rows in stand.values() for r in rows if r.get('is_champion')}
    for t in teams:
        t.update(in_ccg=t['team'] in in_ccg, champ=t['team'] in champs)
    return dict(teams=teams, games=games, h2h=h2h, ccg_set=ccg_set, ccg_done=ccg_done,
                committee=committee, since=since,
                field=field if len(field) == FIELD else [], cfp_games=cfp_games, pairs=pairs)


# ── Title mode ──────────────────────────────────────────────────────────────

def bracket_matrix(data):
    """P[i][j]: the chance seed i+1 beats seed j+1 in the one round they can meet.
    Also returns where each number came from (result / forecast / model / rating),
    and the real games keyed by seed pair."""
    T = {t['team']: t for t in data['teams']}
    field = data['field']
    seed = {t: s for s, t in enumerate(field)}
    R = [T[t]['rating'] if t in T else -10.0 for t in field]
    hosts = {(h - 1, v - 1) for h, v, _ in FIRST_ROUND}
    real = {}
    for g in data.get('cfp_games') or ():
        real[frozenset((seed[g['home']], seed[g['away']]))] = g
    pairs = data.get('pairs') or {}
    n = len(field)
    P = [[0.5] * n for _ in range(n)]
    src = [[''] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            g = real.get(frozenset((i, j)))
            if g and g['winner']:
                p, how = (1.0 if g['winner'] == field[i] else 0.0), 'result'
            elif g and g['home_prob'] is not None:
                p = g['home_prob'] if g['home'] == field[i] else 1 - g['home_prob']
                how = 'forecast'
            elif (i, j) in hosts:
                p, how = logistic(R[i] - R[j] + HFA_PTS), 'rating'
            elif f'{field[i]}|{field[j]}' in pairs:
                p, how = pairs[f'{field[i]}|{field[j]}'], 'model'
            elif f'{field[j]}|{field[i]}' in pairs:
                p, how = 1 - pairs[f'{field[j]}|{field[i]}'], 'model'
            else:
                p, how = logistic(R[i] - R[j]), 'rating'
            P[i][j], P[j][i] = p, 1 - p
            src[i][j] = src[j][i] = how
    return P, src, real


def bracket_odds(P):
    """Exact stage odds for the fixed 12-team bracket. Returns (per-seed stage
    probabilities, every game's slot in bracket order with who reaches it)."""
    def game(X, Y):
        out = {}
        for a, pa in X.items():
            for b, pb in Y.items():
                if pa and pb:
                    out[a] = out.get(a, 0.0) + pa * pb * P[a][b]
                    out[b] = out.get(b, 0.0) + pa * pb * P[b][a]
        return out

    slots = []
    qf_in = []
    for h, v, bye in FIRST_ROUND:
        X, Y = {h - 1: 1.0}, {v - 1: 1.0}
        win = game(X, Y)
        slots.append(dict(round='first', top=X, bottom=Y, win=win))
        qf_in.append(({bye - 1: 1.0}, win))
    qf = []
    for X, Y in qf_in:
        win = game(X, Y)
        slots.append(dict(round='quarter', top=X, bottom=Y, win=win))
        qf.append(win)
    sf = []
    for X, Y in ((qf[0], qf[1]), (qf[2], qf[3])):
        win = game(X, Y)
        slots.append(dict(round='semi', top=X, bottom=Y, win=win))
        sf.append(win)
    champ = game(sf[0], sf[1])
    slots.append(dict(round='final', top=sf[0], bottom=sf[1], win=champ))

    n = len(P)
    odds = [dict(cfp=1.0, bye=1.0 if i < 4 else 0.0, qf=0.0, semi=0.0, final=0.0, title=0.0)
            for i in range(n)]
    for s in slots:
        key = {'first': 'qf', 'quarter': 'semi', 'semi': 'final', 'final': 'title'}[s['round']]
        for t, p in s['win'].items():
            odds[t][key] += p
    for i in range(4):
        odds[i]['qf'] = 1.0
    return odds, slots


def title_odds(data):
    """Title mode: the committee's field, every outcome weighed exactly."""
    T = data['teams']
    field = data['field']
    P, src, real = bracket_matrix(data)
    odds, slots = bracket_odds(P)
    seed_of = {t: s for s, t in enumerate(field, start=1)}
    out = []
    for t in T:
        row = dict(team=t['team'], conf=t['conf'], w=t['w'], l=t['l'], proj_wins=t['w'],
                   ccg=1.0 if t['in_ccg'] else 0.0, champ=1.0 if t['champ'] else 0.0,
                   mean_seed=seed_of.get(t['team']))
        o = odds[seed_of[t['team']] - 1] if t['team'] in seed_of else {}
        row.update({k: round(o.get(k, 0.0), 4) for k in ('cfp', 'bye', 'qf', 'semi', 'final', 'title')})
        out.append(row)
    out.sort(key=lambda r: (-r['title'], -r['final'], -r['cfp'], -r['w'], r['team']))

    def names(d):
        return {field[i]: round(p, 4) for i, p in sorted(d.items(), key=lambda kv: -kv[1]) if p > 0}
    games = []
    for s in slots:
        top, bottom = s['top'], s['bottom']
        g = None
        if len(top) == 1 and len(bottom) == 1:
            g = real.get(frozenset((next(iter(top)), next(iter(bottom)))))
        else:
            # A later round's real game, once both teams are known.
            for gg in real.values():
                a, b = field.index(gg['home']), field.index(gg['away'])
                if (top.get(a, 0) == 1 and bottom.get(b, 0) == 1) or (top.get(b, 0) == 1 and bottom.get(a, 0) == 1):
                    g = gg
        games.append(dict(round=s['round'], top=names(top), bottom=names(bottom), win=names(s['win']),
                          game=dict(id=g['id'], home=g['home'], away=g['away'], notes=g['notes'],
                                    start=g['start'], winner=g['winner']) if g else None))
    decided = sorted(g['id'] for g in real.values() if g['winner'])
    return dict(n=None, exact=True, teams=out, set=True, field=field, games=games,
                matrix=[[round(p, 4) for p in row] for row in P], source=src, decided=decided)


# ── Seed mode ───────────────────────────────────────────────────────────────

def simulate(data, n=10000, seed=20261010):
    """Seed mode: run n seasons; returns per-team stage probabilities plus mean
    seed and projected wins. Asserts the protocol's invariants on every season.
    Once the committee has set the bracket, title_odds instead."""
    T, G, H = data['teams'], data['games'], data['h2h']
    nT = len(T)
    if nT < FIELD or not any(t['conf'] in GROUP_OF_SIX for t in T):
        return None
    idx = {t['team']: i for i, t in enumerate(T)}
    if len([t for t in data.get('field') or () if t in idx]) == FIELD:
        return title_odds(data)
    rnd = random.Random(seed).random
    R = [t['rating'] for t in T]
    SOS = [t['sos'] for t in T]
    nd = next((i for i, t in enumerate(T) if t['team'] == 'Notre Dame'), -1)
    confs = {}
    for i, t in enumerate(T):
        if t['conf'] != INDEPENDENT:
            confs.setdefault(t['conf'], []).append(i)
    ccg_set, ccg_done = data.get('ccg_set') or {}, data.get('ccg_done') or {}

    # The ranking's starting point. With a committee ranking: its order, on the
    # stand-in's score scale (the k-th ranked team takes the k-th best stand-in
    # score), each team's record then as the ranking saw it. Without one, the
    # stand-in itself.
    since = data.get('since') or {}
    net0 = [t['w'] - t['l'] - since.get(i, 0) for i, t in enumerate(T)]
    f0 = [R[i] + PER_WIN * net0[i] + 0.5 * SOS[i] for i in range(nT)]
    committee = data.get('committee') or {}
    if committee:
        ranked = sorted(committee, key=committee.get)
        rest = sorted((i for i in range(nT) if i not in committee), key=lambda i: -f0[i])
        base = [0.0] * nT
        for i, v in zip(ranked + rest, sorted(f0, reverse=True)):
            base[i] = v
    else:
        base = f0

    def pr(a, b):
        return logistic(R[a] - R[b])

    def play(a, b):
        return a if rnd() < pr(a, b) else b

    def host(h, a):
        # First-round games are on the higher seed's campus, not neutral.
        return h if rnd() < logistic(R[h] - R[a] + HFA_PTS) else a

    pair_games = {}
    for gi, (h, a, _, _) in enumerate(G):
        if h >= 0 and a >= 0:
            pair_games.setdefault(frozenset((h, a)), []).append(gi)

    count = {k: [0] * nT for k in STAGES}
    seed_sum, win_sum = [0] * nT, [0] * nT
    seed_hist = [[0] * FIELD for _ in range(nT)]

    def bracket(f):
        r1 = {bye: host(f[h - 1], f[v - 1]) for h, v, bye in FIRST_ROUND}
        q = [play(f[bye - 1], r1[bye]) for _, _, bye in FIRST_ROUND]
        f1, f2 = play(q[0], q[1]), play(q[2], q[3])
        title = play(f1, f2)
        for s, t in enumerate(f, start=1):
            count['cfp'][t] += 1; seed_sum[t] += s; seed_hist[t][s - 1] += 1
            if s <= 4: count['bye'][t] += 1; count['qf'][t] += 1
        for t in r1.values(): count['qf'][t] += 1
        for t in q: count['semi'][t] += 1
        count['final'][f1] += 1; count['final'][f2] += 1
        count['title'][title] += 1

    res = [0] * len(G)

    def beat(x, y):
        """x's wins over y: played games plus this season's simulated ones."""
        k = H.get((x, y), 0)
        for gi in pair_games.get(frozenset((x, y)), ()):
            k += res[gi] == x
        return k

    for _ in range(n):
        w = [t['w'] for t in T]; l = [t['l'] for t in T]
        cw = [t['cw'] for t in T]; cl = [t['cl'] for t in T]
        for gi, (h, a, p, same) in enumerate(G):
            win, lose = (h, a) if rnd() < p else (a, h)
            res[gi] = win
            if win >= 0: w[win] += 1
            if lose >= 0: l[lose] += 1
            if same: cw[win] += 1; cl[lose] += 1
        champ_of, ccg = {}, {}
        for conf, mem in confs.items():
            if conf in ccg_done:
                # Played: the real champion; its result is already in the
                # records and in the head-to-head table.
                ch, ru = ccg_done[conf]
                champ_of[conf] = ch
                count['ccg'][ch] += 1; count['ccg'][ru] += 1; count['champ'][ch] += 1
                continue
            if conf in ccg_set:
                a, b, p = ccg_set[conf]
                ch = a if rnd() < p else b
                w[ch] += 1; l[b if ch == a else a] += 1
            else:
                pct = {i: cw[i] / max(1, cw[i] + cl[i]) for i in mem}
                group = {}
                for i in mem:
                    group.setdefault(pct[i], []).append(i)

                def tiebreak(i):
                    tied = group[pct[i]]
                    if len(tied) < 2:
                        return 0.5
                    won = sum(beat(i, j) for j in tied if j != i)
                    lost = sum(beat(j, i) for j in tied if j != i)
                    return won / (won + lost) if won + lost else 0.5
                ranked = sorted(mem, key=lambda i: (-pct[i], -tiebreak(i), -(R[i] + rnd() * 4)))
                a, b = ranked[0], ranked[1]
                ch = play(a, b)
                w[ch] += 1; l[b if ch == a else a] += 1
            champ_of[conf] = ch; ccg[frozenset((a, b))] = ch
            count['ccg'][a] += 1; count['ccg'][b] += 1; count['champ'][ch] += 1

        def h2h_net(x, y):
            net = beat(x, y) - beat(y, x)
            c = ccg.get(frozenset((x, y)))     # this season's simulated title game
            if c is not None:
                net += 1 if c == x else -1
            return net

        score = [base[i] + PER_WIN * (w[i] - l[i] - net0[i]) for i in range(nT)]
        order = sorted(range(nT), key=lambda i: -score[i])
        for i in range(30):
            hi, lo = order[i], order[i + 1]
            if score[hi] - score[lo] < 4 and h2h_net(lo, hi) > 0:
                order[i], order[i + 1] = lo, hi
        pos = {t: i + 1 for i, t in enumerate(order)}

        auto = [champ_of[c] for c in POWER if c in champ_of]
        auto.append(next(t for t in order if T[t]['conf'] in GROUP_OF_SIX))
        if nd >= 0 and pos[nd] <= FIELD:
            auto.append(nd)
        field = list(dict.fromkeys(auto))
        for t in order:
            if len(field) >= FIELD:
                break
            if t not in field:
                field.append(t)
        auto_set = set(auto)
        field.sort(key=lambda t: (t in auto_set and pos[t] > FIELD, pos[t]))
        assert len(field) == FIELD and sum(T[t]['conf'] in POWER and champ_of.get(T[t]['conf']) == t for t in field) == len(POWER)

        bracket(field)
        for i in range(nT): win_sum[i] += w[i]

    out = []
    for i, t in enumerate(T):
        row = dict(team=t['team'], conf=t['conf'], w=t['w'], l=t['l'],
                   proj_wins=round(win_sum[i] / n, 2),
                   mean_seed=round(seed_sum[i] / count['cfp'][i], 2) if count['cfp'][i] else None)
        row.update({k: round(count[k][i] / n, 4) for k in STAGES})
        if count['cfp'][i]:
            row['seeds'] = [round(c / n, 4) for c in seed_hist[i]]   # chance of each seed, 1-12
        out.append(row)
    out.sort(key=lambda r: (-r['cfp'], -r['title'], r['team']))
    return dict(n=n, teams=out, set=False, anchored=bool(committee))


if __name__ == '__main__':
    # Self-check on a synthetic league: invariants hold and stronger is likelier.
    confs = list(POWER) + list(GROUP_OF_SIX)
    teams = [dict(team=f'T{c}{k}', conf=c, w=3, l=1, cw=1, cl=1, rating=20 - 2 * k + (10 if c in POWER else 0), sos=0,
                  in_ccg=False, champ=False)
             for c in confs for k in range(6)]
    idx = {t['team']: i for i, t in enumerate(teams)}
    data = dict(teams=teams, games=[], h2h={})
    r = simulate(data, n=400)
    by = {x['team']: x for x in r['teams']}
    assert abs(sum(x['cfp'] for x in r['teams']) - FIELD) < 1e-6
    assert abs(sum(x['qf'] for x in r['teams']) - 8) < 1e-6
    assert abs(sum(x['cfp'] for x in r['teams'] if x['conf'] in GROUP_OF_SIX) - 1) < 0.2
    assert by['TSEC0']['cfp'] > by['TSEC5']['cfp']
    for s in range(FIELD):
        assert abs(sum(x['seeds'][s] for x in r['teams'] if 'seeds' in x) - 1) < 1e-6
    assert all(abs(sum(x['seeds']) - x['cfp']) < 1e-6 for x in r['teams'] if 'seeds' in x)

    # A scheduled title game: only its two teams can win the conference.
    sec4, sec5 = idx['TSEC4'], idx['TSEC5']
    r = simulate(dict(teams=teams, games=[], h2h={}, ccg_set={'SEC': (sec4, sec5, 0.5)}), n=400)
    by = {x['team']: x for x in r['teams']}
    assert by['TSEC4']['ccg'] == by['TSEC5']['ccg'] == 1 and by['TSEC0']['ccg'] == 0
    assert abs(by['TSEC4']['champ'] + by['TSEC5']['champ'] - 1) < 1e-9 and by['TSEC4']['cfp'] >= by['TSEC4']['champ']
    # A played one keeps its champion, every season.
    r = simulate(dict(teams=teams, games=[], h2h={}, ccg_done={'SEC': (sec5, sec4)}), n=200)
    by = {x['team']: x for x in r['teams']}
    assert by['TSEC5']['champ'] == 1 and by['TSEC5']['cfp'] == 1

    # A tie at the cut is broken head-to-head: TACC1 beat TACC0, so TACC1 is in.
    acc0, acc1 = idx['TACC0'], idx['TACC1']
    r = simulate(dict(teams=teams, games=[], h2h={(acc1, acc0): 1}), n=300)
    by = {x['team']: x for x in r['teams']}
    assert by['TACC1']['ccg'] == 1

    # The committee anchor: rank a weak team first and it is seeded first.
    weak = idx['TBig Ten5']
    committee = {weak: 1, idx['TSEC0']: 2}
    r = simulate(dict(teams=teams, games=[], h2h={}, committee=committee), n=300)
    by = {x['team']: x for x in r['teams']}
    assert r['anchored'] and by['TBig Ten5']['bye'] > 0.5, by['TBig Ten5']

    # Title mode: exact, sums hold, a played game is locked.
    pick = [t['team'] for t in teams[::5]][:FIELD]
    data = dict(teams=teams, games=[], h2h={}, field=pick, cfp_games=[], pairs={})
    r = simulate(data, n=400)
    by = {x['team']: x for x in r['teams']}
    assert r['set'] and r['exact'] and all(by[t]['cfp'] == 1 and by[t]['mean_seed'] == s for s, t in enumerate(pick, start=1))
    for k, total in (('cfp', 12), ('bye', 4), ('qf', 8), ('semi', 4), ('final', 2), ('title', 1)):
        assert abs(sum(x[k] for x in r['teams']) - total) < 1e-3, (k, sum(x[k] for x in r['teams']))
    # 12 beats 5 on 5's campus: 12 reaches the quarterfinal every time, 5 never.
    data['cfp_games'] = [dict(id=1, home=pick[4], away=pick[11], notes='College Football Playoff First Round Game',
                              start='', neutral=False, winner=pick[11], home_prob=0.9)]
    r = simulate(data)
    by = {x['team']: x for x in r['teams']}
    assert by[pick[11]]['qf'] == 1 and by[pick[4]]['qf'] == 0 and r['decided'] == [1]
    assert abs(sum(x['title'] for x in r['teams']) - 1) < 1e-6
    # A scheduled game's stored forecast is used as is.
    data['cfp_games'][0].update(winner=None, home_prob=0.73)
    r = simulate(data)
    by = {x['team']: x for x in r['teams']}
    assert abs(by[pick[4]]['qf'] - 0.73) < 1e-4
    print('ok')
