# Savant Performance Rating — design

2026-12-10 · status: awaiting approval

## Intent

A single 0–10 number for how well a QB, RB, WR or TE played in one game,
modelled on Real's performance rating: box-score production, weighted by the
moment it happened in (close game, late, tying / go-ahead / game-winning),
so a garbage-time touchdown is worth less than a fourth-quarter go-ahead one.
The point is comparison: a 7.4 means the same thing for any player in any
game, and later in any year.

First surface: a leaderboard page. Real's split is copied: **Top games**
(best single performances) and **Rankings** (a player's ratings summed over a
window).

## Goals

- Rate every 2026 game played by a QB, RB (FB counts as RB), WR or TE.
- Position-specific point values; TDs worth far more than yards; turnovers cost.
- Moment weighting for touchdowns and interceptions from score and clock.
- One frozen points→0–10 curve per position (QB, RB, WR, TE), so ratings never
  shift when new games arrive and later seasons can reuse it.
- Leaderboard page with Top games and Rankings views, filterable by position
  and window (7 days / 30 days / season, as Real does).

## Non-goals (for now)

- Seasons before 2026 (the code takes a season argument; only 2026 is run).
- Ratings on player pages, the last-game card, or game-page box scores.
- Opponent-strength adjustment (Real doesn't have one either).
- Defense, OL, kickers, returners.
- Rating every snap (approach B) and a separate methodology page.

## Anti-goals

- Crediting a touchdown's moment to the wrong player. An unmatched scoring play
  falls back to a neutral weight; it is never guessed.
- Ratings that drift retroactively (the scale is frozen constants, not a live
  percentile).
- A page that's just the yards leaderboard in a new skin. If calibration shows
  the top 20 is simply the top 20 by yards, the moment weights are too weak.

## Approaches considered

- **A. Box score × game factor.** Simplest, never misattributes, but can't tell
  a garbage-time TD from a game-winner — the core of Real's idea.
- **B. Rate every play.** Most faithful, but every snap needs text parsing to a
  player across changing formats; biggest build, silent misattribution risk.
- **C. Box score + scoring plays in context. ← picked.** Box score is the base;
  each TD and INT is reweighted by its moment. Attribution is checkable
  against the box score.

**Change from the pitch:** C was pitched on ESPN's per-play win probability.
Recon showed the stored series is out of play order and jumps (a TD at 30–0 in
the 2nd quarter read as a +28% swing), and ESPN's model changes year to year,
which breaks cross-year comparison. The moment weight is computed from score
and game clock instead — the same inputs Real lists (closeness, time of game,
tying / lead-taking / game-winning) — deterministic and explainable.

## Data (all already stored)

- `player_game_logs` (season 2026): per player, per game — completions,
  passingAttempts, passingYards, passingTouchdowns, interceptions,
  rushingAttempts, rushingYards, rushingTouchdowns, receptions, receivingYards,
  receivingTouchdowns, fumblesLost; plus game_id, team, opponent, result, week.
- `players.position`: QB / RB / FB / WR / TE. Anything else (ATH, None) is skipped.
- `game_summaries` (ESPN summary, gzipped; every completed 2026 game has one):
  - `scoringPlays`: text, period, clock, team, score after. 2026 text mostly
    reads `B. Pribula pass to X. Brown for 45 yds, for a TD (…)` /
    `J. Denman run for 2 yds, for a TD (…)`; some games and all older seasons read
    `Kayden Dixon-Wyatt 9 Yd pass from Jayden Maiava (…)` / `Jayden Maiava 1 Yd Run (…)`.
  - `drives.previous[].plays[]`: interception plays (type text contains
    "Interception"), with period, clock and score.

## Scoring

### Points (starting values — tuned in the calibration step)

| | QB | RB | WR / TE |
|---|---|---|---|
| Pass yard | 0.04 | — | — |
| Pass TD | 4 × m | — | — |
| Incompletion | −0.25 | — | — |
| Interception | −3 × m | — | — |
| Rush yard | 0.1 | 0.1 | 0.1 |
| Carry | — | −0.15 | — |
| Rush TD | 6 × m | 6 × m | 6 × m |
| Reception | — | 0.5 | 0.5 |
| Rec yard | — | 0.1 | 0.1 |
| Rec TD | — | 6 × m | 6 × m |
| Fumble lost | −2 | −2 | −2 |

Incompletions and the per-carry charge are the efficiency terms (Real's
"efficiency of the player"). There's no target data, so receivers have no
efficiency term. A play's distance is already counted by its yards, so there's
no separate long-play bonus.

### Moment weight `m`

Computed from the score just before the play (margin from the player's team's
side) and minutes left in regulation `T` (overtime: `T = 0`):

- **Garbage time — m = 0.5:** |margin| > 8 + 0.75·T (e.g. up 31+ at the half,
  up 20+ entering the 4th, up 12+ with 5 left).
- **Clutch — m = 1.5:** T ≤ 8 and |margin| ≤ 8 (one score, last 8 minutes or OT).
- **Clutch and ties or takes the lead — m = 2.0.**
- **Otherwise — m = 1.0.**

The thresholds are a starting point for calibration.

"Just before": for a touchdown, the previous scoring play's score (0–0 for the
first). For an interception, the score on the play itself, since a non-scoring
INT doesn't change it. A passing TD gives the QB and the receiver the same `m`.

Tags kept per performance: **Game-winner** (the last go-ahead score of the game,
by the winning team, in the 4th quarter or OT), **Go-ahead**, **Tying**. The
strongest one shows on the leaderboard row.

### Attribution

- Parse each scoring play in both formats into scorer, passer (if any), yards
  and type (run / pass).
- Match names within that game's QB/RB/WR/TE logs for the scoring team. The
  key is first initial + normalized last name, with suffixes (Jr., III) and
  punctuation stripped. Only players whose box score has that TD type are
  candidates.
- A player's box-score TD count caps how many scoring plays can attach to
  him. TDs left over, and plays that match nobody or more than one player,
  get m = 1.0.
- Interceptions are matched the same way against the throwing team's QBs with
  INTs in their box score. If only one QB threw any, he gets all of them.

### Points → 0–10

Per position (QB, RB, WR, TE), piecewise-linear through frozen anchors taken
from 2026 qualifying games:

- raw ≤ 0 → 0.0
- median → 5.0
- 90th percentile → 7.5
- 99th percentile → 9.0
- the season's best game → 10.0, capped (changed from the 99.8th percentile during calibration: that left ~14 WR games tied at 10.0)

Qualifying games: QB ≥ 10 attempts, RB ≥ 6 touches, WR/TE ≥ 1 reception.
Non-qualifying games are still rated on the same curve; they just don't set
it. A `--calibrate` mode prints the anchors, which get pasted into the code as
constants. TEs get their own curve, so a 90-yard TE game outrates a 90-yard
WR game.

## Storage & pipeline

- New table `player_game_ratings`: player_id, season, game_id, game_date,
  week, team, opponent, home_away, result, pos (QB/RB/WR/TE), raw, rating,
  tag, line (short stat-line text). Primary key: (player_id, game_id). Written
  by UPSERT, never by a season-scoped delete.
- `pipeline/compute_performance_ratings.py [season]`, default 2026. It
  decompresses one summary at a time, to fit Render's 512 MB, over a direct
  psycopg2 connection.
- Runs in `run_weekly.sh` right after `fetch_game_summaries.py`, by which point
  game logs and summaries are both fresh. It's a soft failure (`note_fail`), so
  a failed run leaves last week's ratings in place. Saturday's games appear
  Sunday ~08:00 ET.
- One runnable self-check (`__main__` asserts or a small tool script): both
  scoring-play formats parse, name matching handles initials and suffixes, the
  moment-weight tiers, and the scale's anchors and clamp.

## Page

- Route `/performances`, title **Savant Performance Ratings**.
- Controls (query string, cached per combination like /leaderboards):
  - view: Top games | Rankings
  - pos: All | QB | RB | WR | TE
  - window: 7 days | 30 days | Season. Windows end at the latest completed game.
- Top 50 rows, no pagination.
- **Top games row:** rank, rating, headshot, name → player page, pos, team
  logo, "vs/@ OPP" + result → game page, stat line, tag.
- **Rankings row:** rank, summed rating, headshot, name, pos, team, games
  rated, average rating, best game.
- A short "How it's scored" explainer on the page: the point table and the
  moment tiers in a few lines.
- Nav link beside Leaderboards (desktop and mobile). SEO per site conventions:
  canonical URL, description, one h1, sitemap entry.
- Visuals: built in the site's existing leaderboard style, through the
  required design skills. No decorative motion. Team primary colors. Phone
  layout at sports-app density.

## Left to the builder

- Exact weights and thresholds after calibration. Sanity checks: the top games
  should include known big 2026 performances, and garbage-time stat padding
  should visibly drop.
- Stat-line wording per position, and the explainer copy.
- Regex details for the two scoring-play formats and the interception text.
