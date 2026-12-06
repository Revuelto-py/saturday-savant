# Render cost trim (approach A) — 2026-12-06

**Why.** The November Render bill was $23.33 and the goal is a much lower one.
Stay on Render through the bowls and the title game, trim it now, and move to a
single VPS in the offseason (approach B, a separate piece of work).

**Where the money goes.** Postgres $7.50/mo going forward (November's $9.28 also
covered the old 20 GB database while it overlapped the new one), web $7 (Starter,
cheapest always-on), crons $3 (three jobs at Render's $1/month minimum each;
the time they actually ran was worth about $0.50), bandwidth ~$4 ($0.15/GB past
the Hobby allowance of 5 GB).

## Goals, non-goals, anti-goals

- Goals: crons $3 → $1; less billed bandwidth; nothing a reader can see changes.
- Non-goals: changing the web or database plan (both already the cheapest); the
  VPS move.
- Anti-goals: scores going stale on game days; the per-IP rate limiter starting
  to lock out real readers once a second proxy sits in front of the site.

## Approaches

- **A — trim Render (picked, now).** About $16–17/mo, low risk, nothing new to
  maintain.
- **B — one VPS for web + Postgres + crons, Cloudflare in front (picked, after
  the season).** About $5–6/mo; the user takes on updates, backups and deploys.
- As-is: about $21.50/mo.

## Design

1. **One cron instead of three.** The scores job (every 10 minutes) gets the
   command `python3 pipeline/cron_tick.py`, a stdlib-only parent that runs
   each job as its own process, one after another. (Revised 2026-12-06: the
   first cut ran them as children of `fetch_scores.py`, and the first run
   was OOM-killed at 512 MB.)
   - `pipeline/refresh_stats.py` on every run. Its gate exits in about a second
     when nothing finished; `MAX_EMPTY_RETRIES` 8 → 12 keeps its two-hour retry
     window at the faster cadence.
   - `run_weekly.sh` on the Sunday 12:00–12:09 UTC run, blocking. No game
     kicks off between 06:00 and 14:00 UTC. A failed chain still fails the cron
     run, so Render's failure email still arrives.
   - Dashboard (the user does this): give the scores cron the weekly job's extra
     env vars (R2) and its instance type, then delete the stats and weekly crons
     once a merged run has been seen working. Saves $2/mo.
2. **Cloudflare proxy.** The domain's DNS is already on Cloudflare, but the
   proxy is off. DNS (the user does this): `@` and `www` as CNAME →
   `saturday-savant.onrender.com`, Proxied; SSL/TLS mode Full; no AAAA records
   (Render's own instructions). Cloudflare then serves static files and images
   from its edge. One Cache Rule makes `/img-proxy` and `/img/c/` eligible
   (they have no file extension). HTML is not cached at the edge for now.
   Code: `_client_ip` prefers `CF-Connecting-IP`, so the rate limiter keeps
   seeing each visitor's real IP behind the extra proxy.
3. **Database bandwidth: not needed.** Checked 2026-12-06: the workspace's
   month-to-date bandwidth (2.71 GB) matches the web service's HTTP responses
   (2.46 GB) plus its service-initiated traffic (259 MB), and the database
   graph shows nothing, so local dev against the production DB costs nothing measurable.
   December pace is ~14 GB/month (~20 KB per request, 145k requests a week),
   so mostly HTML pages; November's 26.6 GB included a 1 GB hour on 11/30 and
   the share-card crawl before 11/21. Render's per-path breakdown is Pro-only.

## Left to the builder

Rider timeouts and log lines; updating `docs/RENDER_CRON.md`; verifying
`cf-cache-status: HIT` on static files and images after the switch.
