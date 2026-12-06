"""Self-check: the weekly chain rides only the run that started Sunday 12:00 UTC.

Since 2026-12 pipeline/cron_tick.py is the only Render cron job (each job costs
a $1 monthly minimum), so the weekly chain fires from inside it on one 10-minute
slot. Miss the slot and the week goes stale; widen it and the chain runs twice.
python3 tools/check_cron_riders.py
"""
import datetime
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'pipeline'))
from cron_tick import is_weekly_slot  # noqa: E402

at = lambda *a: datetime.datetime(*a, tzinfo=datetime.timezone.utc)  # noqa: E731

assert is_weekly_slot(at(2026, 12, 6, 12, 0, 0)), 'Sunday 12:00 runs'
assert is_weekly_slot(at(2026, 12, 6, 12, 9, 59)), 'Sunday 12:09 runs'
assert not is_weekly_slot(at(2026, 12, 6, 12, 10, 0)), 'Sunday 12:10 does not'
assert not is_weekly_slot(at(2026, 12, 6, 11, 59, 59)), 'Sunday 11:59 does not'
assert not is_weekly_slot(at(2026, 12, 5, 12, 0, 0)), 'Saturday 12:00 does not'
print('ok')
