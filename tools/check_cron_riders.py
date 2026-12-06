"""Self-check: the weekly chain rides only the Sunday 12:00 UTC scores run.

Since 2026-12 the scores cron is the only Render cron job (each job costs a $1
monthly minimum), so the weekly chain fires from inside it on one 10-minute
slot. Miss the slot and the week goes stale; widen it and the chain runs twice.
python3 tools/check_cron_riders.py
"""
import datetime
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, 'pipeline')]
import fetch_scores  # noqa: E402

utc = datetime.timezone.utc
at = lambda *a: datetime.datetime(*a, tzinfo=utc)  # noqa: E731

assert fetch_scores.is_weekly_slot(at(2026, 12, 6, 12, 0, 0)), 'Sunday 12:00 runs'
assert fetch_scores.is_weekly_slot(at(2026, 12, 6, 12, 9, 59)), 'Sunday 12:09 runs'
assert not fetch_scores.is_weekly_slot(at(2026, 12, 6, 12, 10, 0)), 'Sunday 12:10 does not'
assert not fetch_scores.is_weekly_slot(at(2026, 12, 6, 11, 59, 59)), 'Sunday 11:59 does not'
assert not fetch_scores.is_weekly_slot(at(2026, 12, 5, 12, 0, 0)), 'Saturday 12:00 does not'
assert fetch_scores.run_weekly(at(2026, 12, 5, 12, 0)) == 0, 'off-slot is a no-op'
print('ok')
