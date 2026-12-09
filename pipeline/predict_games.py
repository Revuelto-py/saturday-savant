"""Savant Forecast — weekly prediction + scoring step (end of the cron chain).

Two passes, both against the game_predictions table:

  1. SCORE: any previously predicted game that has since completed gets its
     result recorded (home_won, correct). Scored rows are frozen — the
     prediction that was on the page before kickoff is the one the public
     accuracy tracker is graded on, never retro-edited.
  2. PREDICT: every not-yet-completed FBS-vs-FBS game of the active season
     gets a fresh forecast (win probability + expected margin). Re-running
     before kickoff simply refreshes the row with the latest Elo state.

Inference is a dot product against forecast_model.json (trained locally by
forecast/train_forecast.py) — no sklearn, no numpy, no new deploy dependencies. The
feature vector comes from forecast_features._feature_vector, the exact code
path training used, extended from the replayed post-2016 game state.

Usage:  python3 pipeline/predict_games.py
"""

# This script lives one directory below the repo root; ROOT points back at it so
# .env, the model artifacts and the shared modules resolve the same as before.
import os as _os, sys as _sys
ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if ROOT not in _sys.path:
    _sys.path.insert(0, ROOT)
import json
import math
import os

os.environ.setdefault('POOL_BACKFILL', '1')
import main
from lib.season_util import current_cfb_season
from lib.forecast_features import (build_dataset, _feature_vector, _fcs_feature_vector,
                               _parse_dt, team_values, FEATURE_NAMES, ELO_START, ELO_CARRY,
                               ELO_NEW_TEAM)
from lib.forecast_explain import explain, explain_sheet, reorient_predictions

_HERE = ROOT
MODEL_PATH = os.path.join(_HERE, 'forecast', 'forecast_model.json')
FCS_MODEL_PATH = os.path.join(_HERE, 'forecast', 'fcs_forecast_model.json')


def _predict(mdl, feats):
    """(win prob, expected margin) from a model artifact and a feature vector."""
    z = [(f - m) / s for f, m, s in zip(feats, mdl['scaler_mean'], mdl['scaler_std'])]
    logit = mdl['intercept'] + sum(c * v for c, v in zip(mdl['coef'], z))
    prob = 1.0 / (1.0 + math.exp(-logit))
    margin = mdl['margin_intercept'] + sum(c * v for c, v in zip(mdl['margin_coef'], z))
    # The margin is a separate (Ridge) head, so near 50% it can lean the other
    # way: Arkansas 49.5% "by 1.8", which the game page renders as the OTHER team
    # by 2. ~2.5% of games, all within a couple of points of even. Deriving the
    # margin from the probability instead removes the clash but is less accurate
    # (walk-forward 2021-26 MAE 12.90 vs 12.82), so a clash is called even.
    if (prob >= 0.5) != (margin >= 0):
        margin = 0.0
    return prob, margin


def main_():
    with open(MODEL_PATH) as f:
        model = json.load(f)
    # The dot product zips features against coefficients, so a stale artifact
    # would silently drop the extra features instead of failing.
    if model['feature_names'] != FEATURE_NAMES:
        _sys.exit('forecast_model.json does not match FEATURE_NAMES — retrain it')
    try:
        with open(FCS_MODEL_PATH) as f:
            fcs_model = json.load(f)
    except FileNotFoundError:
        fcs_model = None
    season = current_cfb_season()

    # Replay history through every completed game (2016 -> now) to get current
    # Elo / season-to-date state, including the active season's played games.
    _, _, state = build_dataset(first_season=2016, last_season=season, return_state=True)
    elo, season_of, stats = state['elo'], state['season_of'], state['stats']
    refs = state['refs']

    # If the replay's newest season is older than the active one (offseason:
    # no games played yet), the per-season stats are stale — predictions for
    # the new season start from a fresh 0-0 slate.
    if state['cur_season'] != season:
        stats = {}

    conn = main.get_db()
    try:
        cur = conn.cursor()
        cur.execute('''
            CREATE TABLE IF NOT EXISTS game_predictions (
                game_id          BIGINT PRIMARY KEY,
                season           INTEGER NOT NULL,
                week             INTEGER,
                home_team        TEXT, away_team TEXT,
                home_prob        REAL,      -- P(home team wins)
                predicted_margin REAL,      -- expected home margin (points)
                model_version    INTEGER,
                predicted_at     TIMESTAMPTZ DEFAULT now(),
                scored           INTEGER DEFAULT 0,
                home_won         INTEGER,
                correct          INTEGER
            )
        ''')
        # Per-feature attribution for the "why" breakdown, stored with the
        # prediction rather than recomputed on page load (the site never
        # computes a forecast live). Added separately so existing tables get
        # it too. NULL on FBS-vs-FCS rows: that's the 4-feature FCS model,
        # which the public feature explanation doesn't describe.
        cur.execute('ALTER TABLE game_predictions '
                    'ADD COLUMN IF NOT EXISTS contrib JSONB')

        # A game whose home and away were swapped after it was predicted is
        # graded the wrong way round unless its prediction turns with it.
        print(f"re-oriented {reorient_predictions(cur)} predictions to their game's sides", flush=True)

        # ── pass 1: score completed predictions (then freeze them) ──────────
        cur.execute('''
            UPDATE game_predictions p SET
                scored = 1,
                home_won = CASE WHEN g.home_points > g.away_points THEN 1 ELSE 0 END,
                correct  = CASE WHEN (p.home_prob >= 0.5) =
                                     (g.home_points > g.away_points) THEN 1 ELSE 0 END
            FROM games g
            WHERE g.id = p.game_id AND g.completed = 1
              AND g.home_points IS NOT NULL AND g.away_points IS NOT NULL
              AND g.home_points <> g.away_points AND p.scored = 0
        ''')
        print(f"scored {cur.rowcount} completed predictions", flush=True)

        # ── pass 2: predict upcoming games of the active season ─────────────
        # FBS membership: sp_ratings has no rows for a season that hasn't been
        # played, so the upcoming season uses the teams table (current, which
        # is exactly right for the upcoming year).
        cur.execute('SELECT name FROM teams WHERE conference IS NOT NULL '
                    'AND conference <> ALL(%s)', (list(main.FCS_CONFS),))
        fbs_now = {r[0] for r in cur.fetchall()}

        cur.execute('''
            SELECT id, week, season_type, home_team, away_team,
                   COALESCE(neutral_site, 0), start_date
            FROM games WHERE season = %s AND completed = 0
            ORDER BY week, id
        ''', (season,))
        upcoming = cur.fetchall()

        # Returning production for the upcoming season (site's own definition;
        # reads the precomputed store, computes on miss).
        if not any(k[0] == season for k in refs['retprod']):
            data = main._returning_production_ranks.uncached(season) \
                if hasattr(main._returning_production_ranks, 'uncached') \
                else main._returning_production_ranks(season)
            for team, d in data.get('teams', {}).items():
                if d.get('overall_pct') is not None:
                    refs['retprod'][(season, team)] = d['overall_pct']

        def rest_days(team, kickoff_dt):
            """Days between the team's last completed game and this kickoff —
            the same computation (and ±14 clamp, 7.0 default) training used."""
            s = stats.get(team)
            if kickoff_dt is None or not s or s.get('last') is None:
                return 7.0
            return max(-14.0, min(14.0, (kickoff_dt - s['last']).days))

        def carry(t):
            if t not in elo:
                elo[t] = ELO_NEW_TEAM
            elif season_of.get(t, season) != season:
                elo[t] = ELO_START + ELO_CARRY * (elo[t] - ELO_START)
            season_of[t] = season

        def store(gid, week, home, away, home_prob, margin, version, contrib=None):
            cur.execute('''
                INSERT INTO game_predictions
                    (game_id, season, week, home_team, away_team,
                     home_prob, predicted_margin, model_version, predicted_at, contrib)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, now(), %s)
                ON CONFLICT (game_id) DO UPDATE SET
                    week = EXCLUDED.week, home_team = EXCLUDED.home_team,
                    away_team = EXCLUDED.away_team, home_prob = EXCLUDED.home_prob,
                    predicted_margin = EXCLUDED.predicted_margin,
                    model_version = EXCLUDED.model_version, predicted_at = now(),
                    contrib = EXCLUDED.contrib
                WHERE game_predictions.scored = 0
            ''', (gid, season, week, home, away, round(home_prob, 4), round(margin, 1), version,
                  json.dumps(contrib) if contrib else None))

        n = nf = 0
        for gid, week, stype, home, away, neutral, start_date in upcoming:
            hf, af = home in fbs_now, away in fbs_now
            if not hf and not af:
                continue    # both non-FBS — not shown on the site
            post = 1.0 if 'POST' in (stype or '').upper() else 0.0
            kick = _parse_dt(start_date)

            if hf and af:
                # ── FBS vs FBS: the main model ──
                carry(home); carry(away)
                feats = _feature_vector(season, week, neutral, post, home, away,
                                        elo, stats, refs['sp'], refs['savant'],
                                        refs['recruit'], refs['transfer'], refs['retprod'],
                                        rest_days(home, kick), rest_days(away, kick))
                prob, margin = _predict(model, feats)
                # Decomposes the same dot product _predict just computed, from
                # the same vector — the breakdown can't drift from the number.
                # v2 (side by side, from an even matchup) carries each team's
                # own numbers; explain() is the fallback if it can't close.
                sheet = explain_sheet(model, feats,
                                      team_values(season, home, elo, stats, refs),
                                      team_values(season, away, elo, stats, refs))
                store(gid, week, home, away, prob, margin, model['version'],
                      sheet or explain(model, feats))
                n += 1
            elif fcs_model is not None:
                # ── FBS vs FCS: the FCS model (FBS-strength only) ──
                fbs_t = home if hf else away
                fbs_home = 1.0 if (hf and not neutral) else 0.0
                carry(fbs_t)
                feats = _fcs_feature_vector(elo[fbs_t],
                                            refs['sp'].get((season - 1, fbs_t), 0.0),
                                            refs['savant'].get((season - 1, fbs_t), 0.0),
                                            fbs_home)
                p_fbs, m_fbs = _predict(fcs_model, feats)
                # game_predictions stores things home-perspective.
                home_prob = p_fbs if hf else 1 - p_fbs
                margin = m_fbs if hf else -m_fbs
                store(gid, week, home, away, home_prob, margin, fcs_model['version'])
                nf += 1
        conn.commit()
        print(f"predicted {n} FBS-vs-FBS + {nf} FBS-vs-FCS upcoming {season} games", flush=True)

        # ── pass 3: every pairing the set Playoff bracket can still produce ──
        # The simulator's title odds need a number for matchups that are not
        # scheduled yet (who meets Georgia in the Peach Bowl). Same model, same
        # state as the games above: neutral site, postseason, rest even. Each
        # pair is scored both ways round and averaged, so the order the two
        # teams are listed in cannot move it.
        cur.execute('SELECT team FROM cfp_seeds WHERE season = %s ORDER BY seed', (season,))
        field = [r[0] for r in cur.fetchall()]
        if len(field) == 12 and all(t in fbs_now for t in field):
            cur.execute("""SELECT MIN(week) FROM games WHERE season = %s
                             AND notes ILIKE 'College Football Playoff%%'""", (season,))
            wk = cur.fetchone()[0] or 1
            for t in field:
                carry(t)
            pairs = {}
            for i, a in enumerate(field):
                for b in field[i + 1:]:
                    p_ab = _predict(model, _feature_vector(
                        season, wk, 1, 1.0, a, b, elo, stats, refs['sp'], refs['savant'],
                        refs['recruit'], refs['transfer'], refs['retprod'], 7.0, 7.0))[0]
                    p_ba = _predict(model, _feature_vector(
                        season, wk, 1, 1.0, b, a, elo, stats, refs['sp'], refs['savant'],
                        refs['recruit'], refs['transfer'], refs['retprod'], 7.0, 7.0))[0]
                    pairs[f'{a}|{b}'] = round((p_ab + 1 - p_ba) / 2, 4)
            main._pool_store_put(f'cfp_pairs:{season}', season,
                                 dict(teams=field, p=pairs, model=model['version']))
            print(f"scored all {len(pairs)} Playoff pairings for {season}", flush=True)
    finally:
        main.release_db(conn)


if __name__ == '__main__':
    main_()


# Data changed — tell the live site to drop its in-memory page cache so the
# update is visible immediately instead of after the cache TTL.
try:
    from lib.cache_notify import notify_cache_clear
    notify_cache_clear()
except Exception:
    pass
