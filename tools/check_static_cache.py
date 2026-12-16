"""Self-check: static URLs carry a content hash and are cached by browsers.

python3 tools/check_static_cache.py (main connects its DB pool on import, so
.env must be present).
"""
import os
import sys
from urllib.parse import urlsplit

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import main  # noqa: E402

with main.app.test_request_context('/'):
    url = main.url_for('static', filename='style.css')
assert '?v=' in url, url
c = main.app.test_client()
cc = c.get(url).headers['Cache-Control']
assert 'max-age=31536000' in cc and 'immutable' in cc and 'no-cache' not in cc, cc
cc = c.get('/static/logo-128.png').headers['Cache-Control']
assert 'max-age=86400' in cc and 'no-cache' not in cc, cc
body = c.get('/teams').get_data(as_text=True)
assert 'style.css?v=' in body, 'pages link the versioned stylesheet'
print('static cache: ok', urlsplit(url).query, flush=True)
os._exit(0)   # skip waiting on the boot warmup thread
