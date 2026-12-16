# Read by gunicorn itself from the working directory, so Render's start command
# (plain `gunicorn main:app`) picks it up. Render never reads a Procfile: until
# 2026-12-15 production ran gunicorn's defaults, one sync worker serving one
# request at a time and killed at 30 s. Under crawler load on 0.5 CPU it fell
# into a boot loop (WORKER TIMEOUT every ~35 s) that only a manual restart broke.
# Check: python3 tools/check_gunicorn_conf.py
worker_class = 'gthread'
# Master plus one warm worker is ~270 MB of the 512 MB instance (Render metrics,
# Dec 2026); a second worker does not fit.
workers = 1
# main.py's render gate (RENDER_SLOTS=4) keeps the other threads free for
# /healthz, static files and images.
threads = 8
# gthread heartbeats from its main loop, so this only fires if the whole process
# stalls, never for one slow page.
timeout = 60
graceful_timeout = 30
