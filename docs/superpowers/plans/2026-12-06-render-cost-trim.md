# Render Cost Trim Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One Render cron instead of three, and the site behind the Cloudflare proxy, without readers seeing any change.

**Architecture:** `pipeline/fetch_scores.py` (every 10 min) gains two riders run as subprocesses from its `__main__` block, next to the existing disk watchdog: the stats refresh every run, the weekly chain on the Sunday 12:00 UTC run. `main._client_ip` prefers Cloudflare's `CF-Connecting-IP`. DNS, cache rule and cron deletions are dashboard steps the user does.

**Tech Stack:** Python 3 / Flask / gunicorn on Render, Render cron, Cloudflare DNS.

**Spec:** `docs/superpowers/specs/2026-12-06-render-cost-trim-design.md`

## Global Constraints

- Scores cadence stays 10 minutes; the weekly chain still starts Sunday 12:00 UTC.
- A failing stats refresh or weekly chain still fails the cron run (Render emails failures only).
- Riders run even if the scores pass returns early or raises.
- No new dependencies.

## Review Focus

- The Sunday 12:00 run starting late (container spin-up, a slow scores pass, a slow stats rider): the weekly slot is judged by the process start time, not the time the rider is reached.
- Stats rider hanging: bounded by a 600 s timeout so the 10-minute scores cadence survives; a timeout counts as a failure.
- Weekly chain env: `refresh_headshots` needs the R2 variables on the scores cron — a dashboard step, listed in the handover.
- No `CF-Connecting-IP` header (local dev, or Render strips it): `_client_ip` falls back to today's X-Forwarded-For logic.

---

### Task 1: Stats and weekly riders on the scores cron

> Revised after the first deploy OOM-killed at 512 MB: the riders live in `pipeline/cron_tick.py` (stdlib-only parent, one process at a time), not in `fetch_scores.py`. The cron command becomes `python3 pipeline/cron_tick.py`.

**Files:**
- Modify: `pipeline/fetch_scores.py` (module docstring, new riders next to `refresh_rankings`, `__main__` block)
- Modify: `pipeline/refresh_stats.py:95` (`MAX_EMPTY_RETRIES` 8 → 12, comment says 10-minute cadence)
- Create: `tools/check_cron_riders.py`

**Interfaces:**
- Produces: `STARTED: datetime` (UTC, set at import); `is_weekly_slot(t: datetime) -> bool` (Sunday, 12:00 ≤ t < 12:10 UTC); `refresh_stats() -> int` (exit code; 1 on timeout); `run_weekly(started=STARTED) -> int` (0 when not its slot, else `bash run_weekly.sh`'s exit code). Output of both streams straight to the cron log (no capture).

- [ ] **Step 1: Write `tools/check_cron_riders.py`** — asserts on `is_weekly_slot`: Sun 2026-12-06 12:00:00 and 12:09:59 UTC → True; 12:10:00, 11:59:59, Sat 2026-12-05 12:00 → False.
- [ ] **Step 2: Run it** — `/opt/anaconda3/bin/python3 tools/check_cron_riders.py` → ImportError/AttributeError (fails).
- [ ] **Step 3: Implement** the Produces interface; `__main__` becomes: `rc = main()` inside try, finally runs `refresh_stats()`, `run_weekly()`, `db_guard.check()`; exit `rc or stats or weekly or guard`.
- [ ] **Step 4: Run the check** → prints `ok`. Also `python3 -c "import ast,sys; ast.parse(open('pipeline/fetch_scores.py').read())"`.
- [ ] **Step 5: Commit.**

### Task 2: Rate limiter sees the real visitor behind Cloudflare

**Files:**
- Modify: `main.py` `_client_ip` (~line 317)

- [ ] **Step 1:** `_client_ip` returns `CF-Connecting-IP` (stripped) when present, else the existing X-Forwarded-For / remote_addr logic. Trivial; no separate check.
- [ ] **Step 2: Commit.**

### Task 3: Docs and handover

**Files:**
- Modify: `docs/RENDER_CRON.md` (one cron job now; stats and weekly sections say they ride the scores job; dashboard steps)

- [ ] **Step 1:** Update the doc.
- [ ] **Step 2:** Commit, push to main.
- [ ] **Step 3:** Hand the user the dashboard steps: R2 env vars + instance type onto the scores cron, delete the stats and weekly crons after a merged run is seen; Cloudflare `@`/`www` CNAME → `saturday-savant.onrender.com`, Proxied, SSL/TLS Full, no AAAA, Cache Rule for `/img-proxy` and `/img/c/`.
- [ ] **Step 4:** After the user's DNS switch: `curl -sI` a static file and an image twice → `cf-cache-status: HIT` on the second; home page 200.

### Task 4 (conditional): Database bandwidth

Only if Render's bandwidth graph shows the database's external traffic as a large share: point local dev at a local Postgres copy. Decided after the user signs in to Render.
