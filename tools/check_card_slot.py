"""Self-check: share cards are drawn one at a time; the rest get a fast 503.

A crawl of unique /compare/card-*.png URLs (they skip the page gate and the
rate limit) once had every thread in Pillow and took the site down.
python3 tools/check_card_slot.py (main connects its DB pool on import, so .env
must be present).
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import main  # noqa: E402

c = main.app.test_client()
url = '/compare/card-post.png?type=team&t1=Michigan&y1=2018&t2=UConn&y2=2022'

main._card_slot.acquire()          # a card is being drawn
t = time.time()
r = c.get(url)
assert r.status_code == 503 and r.headers.get('Retry-After'), r.status_code
assert time.time() - t < 0.5, 'a refused card must not wait or touch the DB'
main._card_slot.release()

t = time.time()
r = c.get(url)
assert r.status_code == 200 and r.mimetype == 'image/png', r.status_code
print(f'card slot: ok (busy -> 503, free -> PNG in {time.time() - t:.1f}s)', flush=True)
os._exit(0)   # skip waiting on the boot warmup thread
