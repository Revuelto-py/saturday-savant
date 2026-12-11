#!/usr/bin/env bash
#
# Weekly in-season data pipeline for Saturday Savant.
#
# Fetches are NOT otherwise automated — this is the single ordered chain that
# refreshes every table CFBD updates after Saturday's games, then rebuilds the
# derived stores (savant ratings, percentile pools, team-page precomputes) so
# no visitor pays a cold live computation.
#
# Run order matters: derived data depends on the fetched tables, and precompute
# depends on all of it. `set -e` aborts the chain if any step fails, leaving the
# previous week's stores intact rather than half-refreshed.
#
# Cron: Sundays 12:00 UTC (08:00 ET) — see docs/RENDER_CRON.md. Saturday's
# latest kickoff is 23:59 ET, so the last game of a weekend ends around
# 03:30 ET Sunday; this leaves CFBD roughly four hours to post the data and
# still refreshes the site about a day earlier than the old Monday slot.
#
# AP rankings are step 5 here, but they ALSO have their own hourly cron.
# The poll's release day moves (Sunday most weeks, Tuesday when week 1 runs
# through Labor Day, January for the final), so this chain must not be the
# only thing that can pick one up.
#
# Manual fallback:  bash run_weekly.sh
#
# NOTE: roster / transfer / NFL-status / offseason scripts are event-driven, not
# weekly, so they are intentionally NOT in this chain — run them by hand during
# the transfer-portal windows, signing day, and the post-draft NFL update.

set -euo pipefail

# Eleven steps below are deliberately non-fatal: a third-party hiccup must not
# abort the chain and leave the week half-refreshed. The cost of that is that a
# step can fail every week and say so in one line, 19 steps up, while the run
# still ends "weekly pipeline complete" — which is how the headshot refresh
# drifted to 3,379 stale images before anyone noticed. Failures are tallied and
# reprinted at the end, so the last thing the log says is what went wrong.
SOFT_FAILURES=""
note_fail() {
    SOFT_FAILURES="${SOFT_FAILURES}  - $1
"
    echo "  $1"
}
cd "$(dirname "$0")"

PY="${PYTHON:-python3}"

echo "── [1/23] player box scores + PPA (fetch_data) ──"
$PY pipeline/fetch_data.py
# Week 0 is derived, not fetched: CFBD returns those games as week 1 and ignores
# a week=0 argument. This runs immediately after the only step that writes
# `games`, so everything derived below (Savant snapshots, precompute, forecasts)
# sees the corrected week. It runs again at the end for the tables written later.
echo "── [2/23] label week 0 (apply_week_zero) ──"
$PY pipeline/apply_week_zero.py || note_fail "week 0 pass failed — weeks unchanged, continuing"
# Player game logs. main.py caches these per player-season and only rebuilds one
# when the cached copy predates the newest completed kickoff — refreshing them
# here in bulk (~17 CFBD calls for the whole player base) keeps that rebuild out
# of the request path, where it is ~13 blocking ESPN calls in a web worker.
# Runs after the week-0 pass because it reads `games.week` for each entry.
echo "── [3/23] player game logs, active season (backfill_game_logs) ──"
$PY backfill/backfill_game_logs.py --current || note_fail "game-log refresh failed — logs rebuild lazily, continuing"
# Every player with FBS stats should now have a log (the 2026-11-28 wipe), and
# every entry should match its games row (the 2026-12-06 title-game flip).
$PY tools/check_game_logs.py || note_fail "game-log check failed (missing logs or entries off their games row) — see the list above"
echo "── [4/23] team stats (fetch_team_stats) ──"
$PY pipeline/fetch_team_stats.py
echo "── [5/23] advanced team stats (fetch_advanced) ──"
$PY pipeline/fetch_advanced.py
echo "── [6/23] SP+ ratings (fetch_sp) ──"
$PY pipeline/fetch_sp.py
echo "── [7/23] AP rankings (fetch_rankings) ──"
$PY pipeline/fetch_rankings.py
echo "── [8/23] head coaches, current season (fetch_coaches) ──"
# Supplementary (team-page hero only) and CFBD publishes the new season late, so
# a failure/empty response must not abort the pipeline — keep going regardless.
$PY pipeline/fetch_coaches.py || note_fail "coach fetch failed — non-critical, continuing"
echo "── [9/23] game weather, active season (fetch_weather) ──"
# Game pages show conditions; the 2016-2025 history was a one-off backfill.
$PY pipeline/fetch_weather.py || note_fail "weather fetch failed — game pages just omit conditions, continuing"
echo "── [10/23] team rosters, current season (fetch_2026_roster) ──"
# Rosters churn all season (injuries, dismissals, mid-year departures), and this
# is what removes a departed player: Trebor Pena sat on Penn State's roster
# after signing with Jacksonville because nothing refreshed it. Runs BEFORE the
# two steps that key off the roster — EA matching happens at ingest, and
# headshots are fetched per active player — so a newcomer picked up here gets a
# rating and a photo in the same run. Non-fatal, and it aborts internally
# rather than writing a partial roster if CFBD drops teams mid-fetch.
$PY pipeline/fetch_2026_roster.py || note_fail "roster fetch failed — keeping last week's roster, continuing"
echo "── [10b/23] player classes, every roster season (derive_player_classes) ──"
# CFBD's class is not usable as-is: it sent '1' for every 2026 player, and on
# history rows it is frozen at the last-seen class. The roster fetch stores it
# in rosters.feed_class only; this turns it into the displayed class + redshirt
# (anchor on the latest real feed class, step forward by season, freshman ≤ 4
# games = redshirt; ESPN's roster class fills FCS/JUCO arrivals CFBD has no
# class for). Right after the roster fetch so a newcomer gets a class in the
# same run. Non-fatal: the worst case is last week's classes.
$PY pipeline/derive_player_classes.py || note_fail "class derivation failed — keeping last week's classes, continuing"
echo "── [11/23] EA ratings, starter-model input (fetch_ea_ratings) ──"
# Internal-only signal for lineup/starter selection, never displayed. EA
# publishes roster updates through the season, so a stale table quietly means
# wrong starters. Non-fatal by design: it scrapes a third-party page, and the
# script refuses to overwrite on a short/blocked fetch (EA_MIN_ROWS), so the
# worst case is last week's ratings — not a broken pipeline.
$PY pipeline/fetch_ea_ratings.py || note_fail "EA ratings fetch failed — keeping previous ratings, continuing"
echo "── [12/23] player headshots, current roster (refresh_headshots) ──"
# Only the current roster: historical images change ~1% a year against ~47% for
# the roster at a season's photo drop, so the weekly pass sweeps 15k players
# rather than 44k. Compares ESPN against what's already in R2 (NOT a local
# mirror — this container has none), so it moves bytes only where a photo
# actually changed. Non-fatal: a CDN hiccup leaves last week's images, which is
# a stale photo, not a broken page.
$PY pipeline/refresh_headshots.py --active-only || note_fail "headshot refresh failed — keeping existing images, continuing"
echo "── [13/23] game summaries / drives (fetch_game_summaries) ──"
$PY pipeline/fetch_game_summaries.py
# Starting QB per game for the career table's GS column, from the summaries
# just fetched. Only games not yet derived, so it reads a week's worth. Non-
# fatal: a failure leaves this week's starts uncounted until the next run.
$PY pipeline/compute_qb_starts.py || note_fail "QB starts failed — career GS misses this week's games, continuing"
# Savant Performance Ratings (/performances): needs this week's game logs
# (step 3) and the summaries just fetched, whose box scores and scoring plays it
# reads. Non-fatal: rows are upserted, so a failure keeps last week's ratings.
echo "── [13b/23] performance ratings (compute_performance_ratings) ──"
$PY pipeline/compute_performance_ratings.py || note_fail "performance ratings failed — keeping last week's ratings, continuing"
# Play-level passing (air yards / pass location / YAC). Sits after the box-score
# fetch because it only carries games already marked complete.
# Non-fatal: these feed additive charts that nothing downstream reads, so a CFBD
# hiccup here must not abort the ratings and precompute below.
# Offensive-line unit stats: sacks, hurries and TFLs each offense allowed, per
# game (the lineman player pages). Non-fatal for the same reason as below.
echo "── [14/23] offensive-line game stats (fetch_line_stats) ──"
$PY pipeline/fetch_line_stats.py || note_fail "line stats fetch failed — lineman pages keep last week's data"
echo "── [15/23] play-level passing: air yards / location / YAC (fetch_passing) ──"
$PY pipeline/fetch_passing.py || note_fail "(passing fetch failed — charts keep last week's data)"
# Enriched rushing: success rate, line/second-level/open-field yards, stuff rate,
# power success, explosiveness, split left/middle/right, for rushers and for
# teams on both sides of the ball. Same placement and same reasoning as the
# passing fetch above — additive, so a CFBD hiccup must not abort the chain.
echo "── [16/23] enriched rushing: directions / line yards / explosiveness (fetch_rushing) ──"
$PY pipeline/fetch_rushing.py || note_fail "(rushing fetch failed — rushing splits keep last week's data)"
echo "── [17/23] Savant ratings (compute_savant_ratings) ──"
$PY pipeline/compute_savant_ratings.py --write   # --write persists; without it the script only dry-runs
echo "── [18/23] percentile peer pools (backfill_pools) ──"
$PY pipeline/backfill_pools.py
echo "── [19/23] team-page + returning-production precompute (precompute) ──"
$PY pipeline/precompute.py
echo "── [20/23] Vegas lines, active season (fetch_betting_lines) ──"
$PY pipeline/fetch_betting_lines.py
echo "── [21/23] Savant Forecast: score last week + predict upcoming (predict_games) ──"
$PY pipeline/predict_games.py
# Second pass. betting_lines, passing plays and predictions keep their own copy
# of the week and are written above from CFBD, which calls a Week 0 game week 1
# — so they need relabelling after those steps, not before.
echo "── [22/23] label week 0 in the tables written since (apply_week_zero) ──"
$PY pipeline/apply_week_zero.py || note_fail "week 0 pass failed — weeks unchanged, continuing"
# Needs this week's predictions (step 21). Soft: a failure keeps last week's
# stored simulation on /simulator rather than aborting the summary below.
echo "── [23/23] Season simulator: play out the rest of the season (simulate_season) ──"
$PY pipeline/simulate_season.py || note_fail "season simulator failed — /simulator keeps last week's run"

if [ -n "$SOFT_FAILURES" ]; then
    echo ""
    echo "================================================================"
    echo "weekly pipeline complete — BUT WITH NON-FATAL FAILURES:"
    printf "%s" "$SOFT_FAILURES"
    echo "================================================================"
else
    echo "weekly pipeline complete — all steps clean"
fi
