# Savant Performance Rating Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Rate every 2026 QB/RB/WR/TE game 0–10 (box score × moment weights) and surface it on a `/performances` leaderboard, mocked in a canvas first.

**Architecture:** Pure scoring in `lib/performance.py` (no DB, no `main` import). `pipeline/compute_performance_ratings.py` reads game logs and ESPN summaries, attributes TDs and INTs, and upserts `player_game_ratings`. Flask route + template read the table. A canvas mockup built from real rows gates the page build.

**Tech Stack:** Python 3, psycopg2, Flask/Jinja, Postgres; claude-artifacts canvas for the mockup.

**Spec:** `docs/superpowers/specs/2026-12-10-savant-performance-rating-design.md`

## Global Constraints

- Season 2026 only is run; code takes a season argument.
- Positions: QB, RB (FB → RB), WR, TE from `players.position`; anything else is skipped.
- Point values and moment tiers exactly as in the spec's tables; anchors are frozen constants after calibration.
- Unmatched or ambiguous scoring plays → m = 1.0, never guessed.
- Writes are UPSERT on (player_id, game_id); no season-scoped DELETE.
- Pipeline runs as a soft failure (`note_fail`) after `fetch_game_summaries.py` in `run_weekly.sh`; uses a direct psycopg2 connection; decompress one summary at a time.
- Page: no decorative animation; team primary colors; phone density per site rules; invoke frontend-design, ui-ux-pro-max and impeccable before frontend code.
- Page build waits for the user's review of the canvas mockup.

## Review Focus

1. A TD by a player whose name ESPN spells differently (suffix, hyphen, nickname): expected neutral weight, not a crash or a wrong player. → Task 1 check `name_key` cases + Task 2 ambiguity rule.
2. Two same-team players sharing initial + last name in one game: expected both TDs neutral. → Task 2 `attribute()` check.
3. Overtime plays (period ≥ 5, empty clock): expected T = 0 and the clutch tiers apply. → Task 1 `minutes_left` asserts.
4. A game with a summary missing or lacking `scoringPlays`: expected every TD neutral and the player still rated. → Task 2 `attribute()` with an empty summary.
5. A 7-day window with no games (early season, bye stretch in bowls): expected an empty state on the page, not a 500. → Task 6 browser check.

---

### Task 1: Scoring core

**Files:**
- Create: `lib/performance.py`
- Test: `tools/check_performance_ratings.py` (assert script, prints `performance ratings: ok`)

**Interfaces:**
- Produces:
  - `parse_scoring_play(text: str) -> dict | None`, which returns `{'kind': 'run'|'pass', 'scorer': str, 'passer': str|None, 'yards': int}`. It handles `B. Pribula pass to X. Brown for 45 yds, for a TD (…)`, `J. Denman run for 2 yds, for a TD (…)`, `Kayden Dixon-Wyatt 9 Yd pass from Jayden Maiava (…)` and `Jayden Maiava 1 Yd Run (…)`. Anything else (FG, safety, return TD) returns None.
  - `interception_passer(text: str) -> str | None`. Handles `#15 G.Davis pass intercepted by …` and `Wilton Speight pass intercepted …`.
  - `name_key(name: str) -> tuple[str, str]`: (first initial, normalized last name). Lowercase ASCII; drops Jr/Sr/II/III/IV, periods and `#NN`.
  - `minutes_left(period: int, clock: str) -> float`: regulation minutes left; 0 for period ≥ 5.
  - `moment_weight(margin: int, t: float, ties_or_leads: bool) -> float`: 0.5 / 1.0 / 1.5 / 2.0 per the spec's tiers.
  - `raw_points(pos: str, stats: dict, td_m: dict, int_m: list[float]) -> float`. `td_m` maps `'pass'|'rush'|'rec'` to a list of m values, one per matched TD. Unmatched TDs (box count minus list length) count at 1.0, and so do INTs beyond `len(int_m)`.
  - `ANCHORS: dict[str, list[tuple[float, float]]]`: per pos, (raw, rating) points. Placeholder until Task 3.
  - `to_rating(pos: str, raw: float) -> float`: piecewise-linear through `[(0,0)] + ANCHORS[pos]`, clamped 0–10, rounded to 1 dp.
  - `QUALIFIES: dict[str, callable]`: QB attempts ≥ 10, RB carries + receptions ≥ 6, WR/TE receptions ≥ 1.

- [ ] **Step 1: Write the check script.** Asserts:
  - Each of the four TD formats parses to the right kind, scorer, passer and yards. A FG line returns None.
  - `name_key('C. Kimmons IV') == name_key('Cameron Kimmons') == ('c', 'kimmons')`, and `name_key('#9 W.Shields') == ('w', 'shields')`.
  - `minutes_left(4, '8:00') == 8.0`, `minutes_left(1, '15:00') == 60.0`, `minutes_left(5, '') == 0`.
  - `moment_weight(21, 15, False) == 0.5`, `moment_weight(3, 5, False) == 1.5`, `moment_weight(-3, 5, True) == 2.0` and `moment_weight(7, 40, False) == 1.0`.
  - Hand-computed QB and RB lines through `raw_points`, including an unmatched TD at 1.0.
  - `to_rating` is monotonic, gives 0 for raw ≤ 0 and caps at 10.
- [ ] **Step 2:** Run `python3 tools/check_performance_ratings.py` and expect an ImportError.
- [ ] **Step 3:** Implement `lib/performance.py`.
- [ ] **Step 4:** Run the check again and expect `performance ratings: ok`.
- [ ] **Step 5:** Commit `lib/performance.py tools/check_performance_ratings.py`.

### Task 2: Pipeline + table

**Files:**
- Create: `pipeline/compute_performance_ratings.py`
- Modify: `tools/check_performance_ratings.py` (add `attribute()` cases)

**Interfaces:**
- Consumes: everything from Task 1.
- Produces:
  - The table `player_game_ratings(player_id INT, season INT, game_id BIGINT, game_date TEXT, week INT, season_type TEXT, team TEXT, opponent TEXT, home_away TEXT, result TEXT, pos TEXT, raw REAL, rating REAL, tag TEXT, line TEXT, PRIMARY KEY (player_id, game_id))`, created with `IF NOT EXISTS`. Add an index on `(season, pos, rating DESC)`.
  - `attribute(summary: dict, players: list[dict], home_team: str) -> dict[int, dict]` (pure). `players` is that game's rated logs, as `{'pid', 'team', 'name', 'stats'}`. The result maps pid to `{'td_m': {...}, 'int_m': [...], 'tag': str|None}`.
  - The rules:
    - "Score before" a scoring play is the previous scoring play's score.
    - The scoring team is whichever score rose.
    - Candidates must be on the scoring team, match on `name_key`, and have remaining box TDs of that kind. A pass TD credits both the receiver and the passer.
    - More than one candidate means skip.
    - Tag precedence: Game-winner, then Go-ahead, then Tying. A Game-winner is the winning team's last go-ahead score, in period ≥ 4.
  - CLI: `python3 pipeline/compute_performance_ratings.py [season] [--calibrate] [--dry-run]`.
    - `--calibrate` prints the median, p90, p99 and p99.8 raw per pos over qualifying games.
    - `--dry-run` prints the top 20 by rating and writes nothing.
  - `line` is a short stat line, e.g. `24/31 · 342 yds · 4 TD · 1 INT`, `18 car · 156 yds · 2 TD`, `9 rec · 141 yds · 1 TD`.

- [ ] **Step 1:** Add `attribute()` asserts using small synthetic summaries:
  - A go-ahead pass TD in the 4th credits the QB and the receiver at m = 2.0 with tag `Game-winner`.
  - Two same-key candidates leave the TD unattributed.
  - An empty `{}` summary returns no moments.
  - An INT credits the team's only QB with INTs.
- [ ] **Step 2:** Run the check and expect failures.
- [ ] **Step 3:** Implement the script.
  - Load the 2026 logs joined to players on pos.
  - Group by game_id, fetch each game's summary row, `attribute`, then score.
  - UPSERT with `execute_values`.
- [ ] **Step 4:** Run the check and expect ok. Then run `python3 pipeline/compute_performance_ratings.py --dry-run` and expect a top-20 printout with no traceback. Also print the attribution rate: matched TD plays over box TDs.
- [ ] **Step 5:** Commit.

### Task 3: Calibrate

**Files:** Modify `lib/performance.py` (`ANCHORS`, weights or tiers if needed)

- [ ] **Step 1:** Run `--calibrate` and paste the anchors into `ANCHORS`:
  - median → 5.0
  - p90 → 7.5
  - p99 → 9.0
  - p99.8 → 10.0
- [ ] **Step 2:** Run `--dry-run` for each position. Check:
  - The top 20 per position look like real big games.
  - At least a few top-20 rows aren't the top by yards.
  - Garbage-time padding drops.

  Tune weights or tiers only if a check fails, and say what changed and why.
- [ ] **Step 3:** Rerun the check script (update any asserts the tuning changed). Write for real with no flag. Commit.

### Task 4: Weekly wiring

**Files:** Modify `run_weekly.sh` (right after `fetch_game_summaries.py`)

- [ ] **Step 1:** Add `$PY pipeline/compute_performance_ratings.py || note_fail "performance ratings failed — keeping last week's ratings, continuing"` with a one-line comment on why it sits here.
- [ ] **Step 2:** Run `bash -n run_weekly.sh` and expect no output. Commit.

### Task 5: Canvas mockup (gate)

- [ ] **Step 1:** Invoke the frontend-design, ui-ux-pro-max and impeccable skills. Call the `guide` tool with intent `design`, then its pages and design topics. Read the site's leaderboards template and DESIGN.md for the visual language.
- [ ] **Step 2:** Build the `/performances` mockup from real `player_game_ratings` rows.
  - Show the Top games and Rankings views, with position and window controls, the tag and the explainer.
  - Show desktop and phone.
  - Include 2–3 options where the layout is a genuine choice.
- [ ] **Step 3:** Publish it, link it to the user, and stop until they choose.

### Task 6: Page (after the user picks a mockup)

**Files:** Modify `main.py` (route `/performances`, sitemap entry), `templates/base.html` (nav, desktop + mobile). Create `templates/performances.html`.

**Interfaces:** Consumes the `player_game_ratings` table.

- [ ] **Step 1:** Write the route.
  - Query args: `view=games|rankings`, `pos=all|QB|RB|WR|TE`, `window=7|30|season`. Clamp them to those values.
  - Windows end at `max(game_date)` for the season.
  - Return the top 50.
  - Rankings: `SUM(rating)`, `COUNT(*)`, `AVG(rating)` and the best game per player.
  - Cache it with `@cache.cached(timeout=21600, query_string=True)`.
  - Join headshot/name/team logo the way /leaderboards does.
  - Add canonical, description and h1 per site conventions, plus a sitemap entry.
- [ ] **Step 2:** Template per the chosen mockup.
- [ ] **Step 3:** Verify in the browser (`node serve.mjs` is the static server; this page needs the Flask app via the launch config).
  - Check both views, each position and window, and the phone width.
  - The empty 7-day window shows an empty state.
  - No console errors.
- [ ] **Step 4:** Republish the canvas to match the shipped page. Commit and push to main.
