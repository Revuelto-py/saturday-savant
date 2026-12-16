"""Self-check: Render's start command, `gunicorn main:app` with no flags, gets
the threaded worker.

Render never reads a Procfile. Until 2026-12-15 the flags lived only there, so
production ran gunicorn's defaults: one sync worker, one request at a time,
killed at 30 s, a boot loop under load that only a manual restart broke.
Run from anywhere: python3 tools/check_gunicorn_conf.py (no DB, no app import).
"""
import os
import sys

root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(root)  # gunicorn looks for ./gunicorn.conf.py, as Render runs it from the repo root
sys.argv = ['gunicorn', 'main:app']

from gunicorn.app.wsgiapp import WSGIApplication  # noqa: E402

cfg = WSGIApplication('%(prog)s [OPTIONS] [APP_MODULE]').cfg
assert cfg.worker_class_str == 'gthread', f'worker is {cfg.worker_class_str}, not gthread'
assert cfg.threads >= 8, f'{cfg.threads} threads'
assert cfg.workers == 1, f'{cfg.workers} workers: two do not fit in 512 MB'
assert cfg.timeout >= 60, f'timeout {cfg.timeout}s'
print(f'gunicorn conf: ok ({cfg.workers} x {cfg.threads} {cfg.worker_class_str}, timeout {cfg.timeout}s)')
