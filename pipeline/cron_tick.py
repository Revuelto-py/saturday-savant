"""The one Render cron job since 2026-12, every 10 minutes: scores, then stats,
then (December and January) the Playoff title odds when a result has landed,
then on Sunday the weekly chain. Render command: `python3 pipeline/cron_tick.py`.

Render bills every cron job a $1 monthly minimum however little it runs, and
the three jobs this replaces ran about $0.50 of compute a month together.

Each job runs as its own process, one after another, from this stdlib-only
parent, so the 512 MB instance holds one of them at a time. The first cut ran
the stats refresh as a child of fetch_scores.py, which already had cfbd
loaded, and the run was OOM-killed (2026-12-06).

Every job runs even if an earlier one failed, and any failure fails the run, so
Render's failure email still arrives.
"""
import datetime
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Judged by when this run STARTED: scores and stats go first and can take
# minutes, and a chain that is late to its own slot would not run that week.
STARTED = datetime.datetime.now(datetime.timezone.utc)


def is_weekly_slot(t):
    """Sunday 12:00-12:09 UTC (08:00 ET), the old weekly job's `0 12 * * 0`.
    Saturday's last game ends ~03:30 ET and nothing kicks off 06:00-14:00 UTC,
    so the scores runs this chain holds up have nothing to do."""
    return t.weekday() == 6 and t.hour == 12 and t.minute < 10


def run(cmd, timeout=None):
    try:
        return subprocess.run(cmd, cwd=ROOT, timeout=timeout).returncode
    except subprocess.TimeoutExpired:
        print(f'{cmd[-1]}: timed out after {timeout}s', flush=True)
        return 1


if __name__ == '__main__':
    py = sys.executable
    # Scores carries its own riders: hourly AP rankings and the disk watchdog.
    rc = run([py, 'pipeline/fetch_scores.py'])
    # Its gate exits in about a second when nothing has finished. The timeout
    # keeps a stuck refresh from holding up the next scores pass; its marker
    # only advances on a write, so the next run simply tries again.
    rc = run([py, 'pipeline/refresh_stats.py'], timeout=600) or rc
    # December and January: /simulator's title odds follow each Playoff result
    # instead of waiting for Sunday. It answers "anything new?" from two small
    # queries before loading the app, so a quiet tick costs about a second.
    if STARTED.month in (12, 1):
        rc = run([py, 'pipeline/simulate_season.py', '--if-stale'], timeout=300) or rc
    if is_weekly_slot(STARTED):
        # No timeout, as when it was its own job: Render ends a run at 12 hours.
        rc = run(['bash', 'run_weekly.sh']) or rc
    sys.exit(rc)
