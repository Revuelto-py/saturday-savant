# === PERFORMANCE NOTES ===
# Cached routes (Flask-Caching, SimpleCache, in-memory):
#   /leaderboards, /leaderboards/<category>        @cache.cached(3600, query_string=True) — pre-existing
#   /leaderboards/teams, /leaderboards/teams/<cat>  @cache.cached(3600, query_string=True) — pre-existing
#   /teams                                          @cache.cached(86400) — pre-existing
#   /team/<team_name>                               @cache.cached(3600) — pre-existing
#   /rankings                                        @cache.cached(3600) — pre-existing
#   /rivalries                                       @cache.cached(86400) — pre-existing
#   /player/<player_id>                              @cache.memoize(3600) — added
#   get_cached_season_leaders() (home page sidebar)  @cache.memoize(3600) — added, keyed
#                                                     independently of week so it's computed
#                                                     once instead of once per distinct week URL
#   /admin/clear-cache clears the whole cache store, which covers both
#   @cache.cached and @cache.memoize since they share the same backend. It also
#   accepts ?scope=scores for the narrow case (a score moved but nothing
#   finished), and records every clear in pool_store so the OTHER gunicorn
#   worker applies it too — SimpleCache is per-process, so a bare clear only
#   ever reached the worker that served the request.
# NOT cached: /api/live (it IS the freshness path; its CFBD read is memoized
#   for LIVE_TTL instead, so the payload is shared without the page being).
#
# Both / and /game/<id> ARE cached, contrary to what this note used to claim —
# / at 6h keyed on the query string, /game/<id> at 1h. The game page's hour is
# why a finished game needs a real cache flush and not just a score write:
# without one it keeps its live layout long after the whistle.
#
# Indexes (see ensure_indexes(), run once at startup, CREATE INDEX IF NOT
# EXISTS so it's a no-op on repeat boots):
#   idx_player_stats_player_id       — pre-existing
#   idx_player_ppa_player_id         — pre-existing
#   idx_players_team                 — pre-existing
#   idx_player_stats_category_stattype (category, stat_type) — pre-existing
#   idx_player_stats_team            — added
#   idx_games_season_week (season, week) — added
#   (player_usage.player_id and games.id are already primary keys, so no
#   separate index was needed for either)
#
# N+1 fixes:
#   get_rivalry_map() — home() and team() used to call get_rivalry() once per
#   game/schedule row (one query each). Now one query loads the whole
#   rivalries table (328 rows) into a dict per request instead.
#
# Already fine, no change needed:
#   /leaderboards pagination already uses LIMIT/OFFSET at the SQL level.
#   /player and /team routes already ran all their DB work through a single
#   get_db()/release_db() block rather than one connection per query.
#   /team's schedule query already selects only the columns it needs, no
#   SELECT *.
#   Player-page percentile ranks already batch-fetch one query per position
#   group/category (see _fetch_stats_pool / _fetch_ppa_pool) and rank/percentile
#   in Python — not one query per stat.
#   /game/<game_id>'s two ESPN calls were already wrapped in try/except with
#   pre-initialized empty defaults, so a slow/failed ESPN response already
#   degraded gracefully instead of crashing the page — timeouts tightened to
#   4s (previously 8s/10s) so a hung ESPN request fails fast instead of
#   stalling page render.
# === END PERFORMANCE NOTES ===

import cfbd
import psycopg2
from lib import landscape
from lib import compare_card as compare_card_mod
from psycopg2 import pool as pg_pool
import gzip
import hashlib
import io
import colorsys
from functools import lru_cache
import json
import math
import os
import re
import bisect
import select
import datetime
import hmac
import unicodedata
from zoneinfo import ZoneInfo
import requests as req
from urllib.parse import urlencode
from dotenv import load_dotenv
from flask import Flask, render_template, request, jsonify, Response, redirect, send_from_directory, url_for, g, abort
from flask_caching import Cache
# Labels/units for the stored Savant Forecast feature breakdown. The DB holds
# only the model's numbers; the wording is applied here at render time.
from lib.forecast_explain import describe as describe_contrib
# Date-derived active season (rolls over in February) — the pipeline's notion of
# which year it is ingesting. Used by forward_season() for pages that should
# follow the new season before it has produced any stats.
from lib.season_util import current_cfb_season
from lib import espn_board
from lib import live_feed
from lib import game_leaders
from lib import rivalry
from lib import team_sheet
from collections import OrderedDict, defaultdict
from itertools import groupby

load_dotenv()

app = Flask(__name__)


# ── Image weight ──────────────────────────────────────────────────────────────
# Team marks are stored as ESPN's 500px originals (the Raiders' is 491KB) and
# headshots as ~275KB 600px PNGs, yet nearly every page draws them at 16-74px:
# /games spent ~5MB on logos, the homepage and a game page ~8MB each on faces.
# Every page rendered in this file passes through shrink_images once, before it
# is cached, which points each <img> at a copy sized for how it is drawn:
#   logos     -> ESPN's own resizer at twice the drawn width — the tag's width
#                attribute, or a data-px hint (already doubled) where CSS sizes
#                it — rounded up to a few shared sizes; 96px when neither says.
#   headshots -> the 200px WebP kept beside the original in R2 (headshot_thumbs.py),
#                falling back to the original if that copy is missing. A tag
#                marked data-full, or wider than 100px, keeps the original.
_IMG_TAG = re.compile(r'<img\b[^>]*>')
_IMG_SRC = re.compile(r'\ssrc="([^"]*)"')
_IMG_WIDTH = re.compile(r'\swidth="(\d+)"')
_IMG_PX = re.compile(r'\sdata-px="(\d+)"')
_R2_SHOT = re.compile(r'^(https://[^/"]+\.r2\.dev/)(\d+)\.png((?:\?v=[0-9a-f]+)?)$')
_LOGO_SIZES = (32, 48, 64, 96, 128, 192, 256, 384)


@app.template_filter('espn_px')
def espn_px(url, px):
    """An ESPN team mark at px square, resized on ESPN's CDN (1-10KB)."""
    if url and url.startswith('https://a.espncdn.com/i/'):
        return f'https://a.espncdn.com/combiner/i?img={url[len("https://a.espncdn.com"):]}&w={px}&h={px}'
    return url


def thumb_url(url):
    """The 200px copy of a mirrored headshot, or the URL unchanged."""
    m = _R2_SHOT.match(url or '')
    return f'{m.group(1)}t/{m.group(2)}.webp{m.group(3)}' if m else url


def _shrink_img(match):
    tag = match.group(0)
    src = _IMG_SRC.search(tag)
    if not src:
        return tag
    url = src.group(1)
    if url.startswith('https://a.espncdn.com/i/teamlogos/'):
        hint, width = _IMG_PX.search(tag), _IMG_WIDTH.search(tag)
        px = int(hint.group(1)) if hint else (2 * int(width.group(1)) if width else 96)
        size = next((s for s in _LOGO_SIZES if s >= px), None)
        if size is None:
            return tag                       # drawn near full size: the original is right
        return tag.replace(src.group(0), ' src="%s"' % espn_px(url, size).replace('&', '&amp;'), 1)
    thumb = thumb_url(url)
    if thumb != url and ' data-full' not in tag:
        width = _IMG_WIDTH.search(tag)
        if width and int(width.group(1)) > 100:
            return tag
        fallback = '' if ' onerror=' in tag else ' onerror="this.onerror=null;this.src=\'%s\'"' % url
        return tag.replace(src.group(0), ' src="%s"%s' % (thumb, fallback), 1)
    return tag


def shrink_images(html):
    return _IMG_TAG.sub(_shrink_img, html) if '<img' in html else html


from flask import render_template as _flask_render_template


def render_template(*args, **kwargs):
    """Flask's render_template, then shrink_images (above)."""
    return shrink_images(_flask_render_template(*args, **kwargs))


cache = Cache(app, config={
    'CACHE_TYPE': 'SimpleCache',       # in-memory, no Redis needed
    'CACHE_DEFAULT_TIMEOUT': 3600,     # 1 hour default TTL
    # Cap entries well below the default 500: entries include fully rendered
    # player pages (~100-400KB each), and an uncapped cache under heavy
    # player-page traffic can push a small instance into swap — which
    # presents as EVERYTHING (even static files) taking seconds.
    'CACHE_THRESHOLD': 250,
})
# Season-wide data (stat pools, games-played maps, standings, leaders) lives in
# its own cache. Sharing the page cache let a crawler sweeping player pages
# evict these maps, so every page recomputed them — seconds each — and the
# workers starved. Keys here are bounded by seasons x functions, so a larger
# threshold is safe.
data_cache = Cache(app, config={
    'CACHE_TYPE': 'SimpleCache',
    'CACHE_DEFAULT_TIMEOUT': 3600,
    'CACHE_THRESHOLD': 1500,
})
# Resized headshots/logos. The boot-time explorer warmup alone writes ~400 of
# these; in the page cache that evicted every warmed page on each worker start.
img_cache = Cache(app, config={
    'CACHE_TYPE': 'SimpleCache',
    'CACHE_DEFAULT_TIMEOUT': 86400,
    'CACHE_THRESHOLD': 1200,
})

configuration = cfbd.Configuration(
    access_token=os.getenv("CFBD_API_KEY")
)

# Connection pool — min 2 connections always open, max 10
connection_pool = None

def init_db_pool():
    global connection_pool
    connection_pool = pg_pool.ThreadedConnectionPool(
        minconn=2,
        # Must be >= the gunicorn thread count (gunicorn.conf.py) so a thread
        # never blocks waiting for a connection under load. Well under the
        # server's max_connections.
        maxconn=16,
        dsn=os.getenv('DATABASE_URL'),
        # TCP keepalives: detect a connection dropped by the network or Postgres
        # promptly, instead of discovering it later as 'SSL SYSCALL error: EOF'.
        keepalives=1, keepalives_idle=30, keepalives_interval=10, keepalives_count=5,
        connect_timeout=10,
        # No page query should run this long; one that does (a lock held by the
        # weekly pipeline, a pathological plan) now fails that request instead
        # of pinning a worker thread until the gunicorn timeout.
        options='-c statement_timeout=25000',
    )
    print("Database connection pool initialized")
    print(f"Pool created: min={connection_pool.minconn}, max={connection_pool.maxconn}")

def get_db():
    """Borrow a live, transaction-clean connection from the pool.

    A gunicorn worker killed mid-request (WORKER TIMEOUT under crawler load)
    leaves the connection it held half-dead or stuck in an aborted transaction.
    Without this guard the next borrower gets 'SSL SYSCALL error: EOF detected'
    or 'current transaction is aborted' and 500s — and because one worker holds
    many pooled connections, a single kill used to cascade across the whole site.
    We roll back to reset leftover transaction state. That is no liveness probe:
    with no transaction open, rollback() sends nothing. A connection the server
    already hung up on (on 2026-12-16 a deploy's first pages 500'd on exactly
    that) is caught by its socket instead: an idle connection has nothing to
    read unless the server sent its goodbye, so only then do we pay for a
    SELECT 1. On any failure we discard the dead connection and take a fresh
    one. Check: python3 tools/check_db_pool.py"""
    last_err = None
    for _ in range(3):
        conn = connection_pool.getconn()
        try:
            if conn.closed:
                raise psycopg2.OperationalError('connection already closed')
            if select.select([conn], [], [], 0)[0]:
                conn.cursor().execute('SELECT 1')
            conn.rollback()
            return conn
        except psycopg2.Error as e:
            last_err = e
            try:
                connection_pool.putconn(conn, close=True)  # drop the dead one, free the slot
            except Exception:
                pass
    # Every attempt handed back a dead connection — the DB is likely down.
    raise last_err if last_err else psycopg2.OperationalError('no usable connection')

def release_db(conn):
    """Return a connection to the pool in a clean state — or discard it if
    broken — so a failed request never poisons the pool for the next one."""
    if conn is None:
        return
    try:
        if conn.closed:
            connection_pool.putconn(conn, close=True)
            return
        conn.rollback()  # clear any open/aborted transaction before reuse
        connection_pool.putconn(conn)
    except Exception:
        try:
            connection_pool.putconn(conn, close=True)
        except Exception:
            pass

init_db_pool()

# ── Abusive-crawler load shedding ────────────────────────────────────────────
# This site runs on a single gunicorn worker, and its heavy team/player/game
# pages (some 600 KB+) can each hold a thread for many seconds. Meta's
# link-preview crawler (meta-externalagent) and a handful of SEO/AI scrapers
# ignore robots.txt and sweep every ?season= variant of every page from many
# IPs at once — enough to saturate the worker and take the site down for real
# users (constant gunicorn WORKER TIMEOUTs). Refuse the worst offenders here,
# before any DB work or rendering: a few microseconds per request instead of
# seconds, so even a non-compliant flood stays harmless. Real search engines
# (Googlebot, Bingbot) are deliberately NOT in this list.
_BLOCKED_UA = (
    'meta-externalagent', 'meta-externalfetcher', 'facebookexternalhit',
    'semrushbot', 'ahrefsbot', 'dotbot', 'dataforseo', 'mj12bot',
    'bytespider', 'gptbot', 'ccbot', 'claudebot', 'anthropic-ai',
    'amazonbot', 'imagesiftbot', 'petalbot',
)

@app.before_request
def _shed_crawler_load():
    ua = (request.headers.get('User-Agent') or '').lower()
    if ua and any(bot in ua for bot in _BLOCKED_UA):
        return Response(
            'Automated crawling is rate-limited on this site. Please slow down '
            'or contact the site owner for bulk access.\n',
            status=429, mimetype='text/plain',
            headers={'Retry-After': '86400'})

# ── Per-IP rate limiting ─────────────────────────────────────────────────────
# Second line of defense after the user-agent blocklist above: a single client
# that spoofs a browser UA still can't hammer the (heavy, single-worker) site.
# A dependency-free in-memory sliding window — fine because we run one worker,
# so this dict is authoritative; it just resets on deploy and, if a second
# worker is ever added, each simply enforces its own share. Tune or disable
# without a code change via RATE_LIMIT_MAX (0 disables) / RATE_LIMIT_WINDOW.
import time as _time
from collections import deque as _deque
from threading import Lock as _Lock

_RL_MAX    = int(os.getenv('RATE_LIMIT_MAX', '100'))    # requests per window per IP
_RL_WINDOW = int(os.getenv('RATE_LIMIT_WINDOW', '60'))  # window length, seconds
_rl_hits = {}            # ip -> deque[monotonic timestamps within the window]
_rl_lock = _Lock()
_rl_last_prune = [0.0]

def _client_ip():
    # Cloudflare sets CF-Connecting-IP to the visitor and overwrites any value a
    # client sends. Render's edge is Cloudflare, and since 2026-12 the domain's
    # own Cloudflare proxy can sit in front of it too; preferring this header
    # keeps the limiter from lumping readers together under a proxy address.
    cf = request.headers.get('CF-Connecting-IP', '').strip()
    if cf:
        return cf
    # Otherwise (local dev): the first hop of X-Forwarded-For.
    xff = request.headers.get('X-Forwarded-For', '')
    if xff:
        return xff.split(',')[0].strip()
    return request.remote_addr or 'unknown'

def _is_asset_path(p):
    """Asset routes, not pages: exempt from the rate limit and the page gate.
    The image proxies are host-allowlisted and memory-cached, and one Stat
    Explorer view asks them for ~150 headshots — through a page budget that
    half-draws the chart and locks the visitor out for a minute."""
    return p == '/healthz' or p.startswith('/static') or p == '/img-proxy' or p.startswith(('/img/c/', '/img/s/', '/img/draft/', '/compare/card-'))


@app.before_request
def _rate_limit():
    if _RL_MAX <= 0:
        return
    path = request.path
    if _is_asset_path(path) or _live_poll_unchanged():
        return
    ip = _client_ip()
    now = _time.monotonic()
    cutoff = now - _RL_WINDOW
    with _rl_lock:
        dq = _rl_hits.get(ip)
        if dq is None:
            dq = _rl_hits[ip] = _deque()
        while dq and dq[0] < cutoff:
            dq.popleft()
        if len(dq) >= _RL_MAX:
            retry = int(dq[0] + _RL_WINDOW - now) + 1
            return Response(
                'Too many requests. Please slow down.\n',
                status=429, mimetype='text/plain',
                headers={'Retry-After': str(max(1, retry))})
        dq.append(now)
        # Bound memory: drop IPs idle for a full window, at most every 5 min.
        if now - _rl_last_prune[0] > 300:
            _rl_last_prune[0] = now
            for k in [k for k, d in _rl_hits.items() if not d or d[-1] < cutoff]:
                _rl_hits.pop(k, None)

# ── Crawlers on query-string URLs ────────────────────────────────────────────
# robots.txt disallows /*? — every ?season= / ?week= variant is a cold,
# multi-second render, and there are tens of thousands of them. Compliant
# engines never ask for these, so any self-declared bot that does is ignoring
# robots; refuse it before any work. Bare URLs stay open to every crawler.
_BOT_UA = re.compile(r'bot|crawl|spider|slurp|scrap|fetch|python-requests|httpx|aiohttp|go-http|java/|okhttp|headless', re.I)

@app.before_request
def _shed_bot_variants():
    # /admin/ authenticates with its key, and the score cron's cache clear is a
    # python-requests call to /admin/clear-cache?scope=scores: shed here, every
    # score-scoped clear came back 429 and home kept its old render until a
    # full clear happened to land (found 2026-11-07).
    if request.path.startswith('/admin/'):
        return
    if request.query_string and _BOT_UA.search(request.headers.get('User-Agent') or ''):
        return Response('Query-string URLs are disallowed by robots.txt.\n', status=429,
                        mimetype='text/plain', headers={'Retry-After': '86400'})

# ── Concurrent render cap ────────────────────────────────────────────────────
# Each worker has 8 threads (gunicorn.conf.py). Uncached player/team/game pages can hold a thread
# for seconds, and when all 6 were busy the worker stopped answering anything —
# /healthz and /static included — so the platform saw a dead site. Page
# requests now need one of _RENDER_SLOTS permits; the rest of the threads stay
# free for static files, images and the health check. A waiting request still
# holds a thread, so the wait is short: past it, a fast 503 instead of queueing
# behind the backlog until the gunicorn timeout.
import threading as _threading
_RENDER_SLOTS = int(os.getenv('RENDER_SLOTS', '4'))
_render_sem = _threading.BoundedSemaphore(_RENDER_SLOTS)
_RENDER_WAIT = float(os.getenv('RENDER_WAIT', '1.5'))

# No template, no DB: this is what a reader sees when every slot is taken, and
# it retries itself.
_BUSY_HTML = ('<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
              '<meta http-equiv="refresh" content="4"><title>One moment · Saturday Savant</title>'
              '<body style="margin:0;min-height:100vh;display:grid;place-items:center;background:#0e1013;'
              'color:#e7e9ea;font:16px/1.5 system-ui,sans-serif;text-align:center">'
              '<p>Lots of readers right now.<br>This page will load in a few seconds.</p>')

def _is_page_request():
    p = request.path
    return not (_is_asset_path(p) or p in ('/robots.txt', '/sitemap.xml', '/favicon.ico'))

# At most two requests wait for a permit; the rest are turned away at once,
# so waiting can never occupy the threads kept free above.
_render_waiters = _threading.BoundedSemaphore(2)

@app.before_request
def _acquire_render_slot():
    # The boot warmup renders through the test client on its own thread, not a
    # gunicorn one; it marks itself with an environ key no client can send.
    if _RENDER_SLOTS <= 0 or not _is_page_request() or request.environ.get('savant.warmup'):
        return
    got = _render_sem.acquire(blocking=False)
    if not got and _render_waiters.acquire(blocking=False):
        try:
            got = _render_sem.acquire(timeout=_RENDER_WAIT)
        finally:
            _render_waiters.release()
    if not got:
        return Response(_BUSY_HTML, status=503, mimetype='text/html', headers={'Retry-After': '5'})
    g._render_slot = True

@app.teardown_request
def _release_render_slot(_exc):
    if g.pop('_render_slot', False):
        _render_sem.release()

# ── Error pages ─────────────────────────────────────────────────────────────
# Until now an unhandled exception returned Flask's stock white error page, and
# the failures this site actually sees are transient — a database round trip
# that timed out mid-request. The reader gets the site's own page, saying what
# happened and that a reload usually clears it. Routes that know a thing is
# missing still render 404.html themselves with a specific message.
@app.errorhandler(404)
def handle_404(e):
    return render_template('404.html'), 404


@app.errorhandler(500)
@app.errorhandler(psycopg2.Error)
def handle_500(e):
    app.logger.exception('Unhandled error serving %s', request.path)
    return render_template('500.html'), 500


@app.route('/healthz')
def healthz():
    """Liveness probe that never touches the DB or renders a template — so it
    stays fast and 200 even when the worker is under heavy load, letting the
    platform health check distinguish 'alive but busy' from 'crashed'."""
    return Response('ok', mimetype='text/plain')

def ensure_indexes():
    """Idempotent — safe to run on every boot. CREATE INDEX IF NOT EXISTS is a
    no-op for anything that already exists, so this just backfills whatever's
    missing (and self-documents the full set this app relies on)."""
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            -- NOTE: standalone idx_player_stats_(player_id), (team) and (season)
            -- were dropped as redundant — the composite indexes below
            -- (player_id, season) / (team, season) / (season, category,
            -- stat_type) serve those single-column lookups via their leftmost
            -- prefix, so the extras just cost ~47 MB of disk. Do NOT re-add them.
            --
            -- The player page looks up every team a player recorded stats under
            -- with `player_id = %s OR player_name = %s`; without this the
            -- player_name arm forced a full scan of ~1.1M rows (~3s per page).
            CREATE INDEX IF NOT EXISTS idx_player_stats_player_name ON player_stats(player_name);
            CREATE INDEX IF NOT EXISTS idx_player_stats_category_stattype ON player_stats(category, stat_type);
            -- player_ppa: (player_id) and (player_id, season) indexes were
            -- dropped as redundant with the uq_player_ppa_pid_season UNIQUE
            -- constraint (same columns), which already serves those lookups.
            CREATE INDEX IF NOT EXISTS idx_players_team ON players(team);
            -- /draft: every class query filtered 58k players by draft_year
            -- with a full scan (~370ms); partial, since few players are drafted.
            CREATE INDEX IF NOT EXISTS idx_players_draft ON players (draft_year, draft_round, draft_pick)
                WHERE draft_year IS NOT NULL;
            CREATE INDEX IF NOT EXISTS idx_games_season_week ON games(season, week);
            -- multi-season perf set (added with the 2016-2025 expansion):
            -- the (id::text) expression index is what lets every
            -- `ps.player_id = p.id::text` join probe players instead of
            -- sorting all 52k rows per query.
            CREATE INDEX IF NOT EXISTS idx_players_id_text ON players ((id::text));
            CREATE INDEX IF NOT EXISTS idx_player_stats_season_cat_type ON player_stats (season, category, stat_type);
            CREATE INDEX IF NOT EXISTS idx_player_stats_team_season ON player_stats (team, season);
            CREATE INDEX IF NOT EXISTS idx_player_stats_pid_season ON player_stats (player_id, season);
            CREATE INDEX IF NOT EXISTS idx_team_stats_team_season ON team_stats (team, season);
            CREATE INDEX IF NOT EXISTS idx_team_stats_season ON team_stats (season);
            CREATE INDEX IF NOT EXISTS idx_team_advanced_team_season ON team_advanced (team, season);
            CREATE INDEX IF NOT EXISTS idx_team_advanced_season ON team_advanced (season);
            CREATE INDEX IF NOT EXISTS idx_sp_ratings_team_season ON sp_ratings (team, season);
            CREATE INDEX IF NOT EXISTS idx_sp_ratings_season ON sp_ratings (season);
            CREATE INDEX IF NOT EXISTS idx_ap_rankings_season ON ap_rankings (season);
            CREATE INDEX IF NOT EXISTS idx_ap_rankings_team_season ON ap_rankings (team, season);
            CREATE INDEX IF NOT EXISTS idx_games_home_season ON games (home_team, season);
            CREATE INDEX IF NOT EXISTS idx_games_away_season ON games (away_team, season);
        ''')
        conn.commit()
    except Exception as e:
        print(f"Index setup skipped/failed (non-fatal): {e}")
        try:
            conn.rollback()
        except Exception:
            pass   # a timed-out statement can leave the connection closed
    finally:
        release_db(conn)

ensure_indexes()


def ensure_search_indexes():
    """Name search: an accent- and punctuation-folding normaliser, and the
    trigram / prefix indexes over it. Separate from ensure_indexes because the
    extensions need privileges a restricted role may lack — search then falls
    back to scanning, slower but correct."""
    conn = get_db()
    try:
        cur = conn.cursor()
        # Already set up: say so from the catalog and touch nothing. The DDL
        # below takes an exclusive lock on players even when every IF NOT
        # EXISTS is a no-op, so on a busy database a worker's startup queued
        # behind live player queries, hit the statement timeout and crashed
        # the import (the rollback then met a closed connection).
        cur.execute("""SELECT
                (SELECT count(*) FROM information_schema.columns
                  WHERE table_name = 'players' AND column_name IN
                        ('search_name', 'search_first', 'search_last', 'search_team')),
                (SELECT count(*) FROM pg_indexes WHERE tablename = 'players' AND indexname IN
                        ('idx_players_search_name_trgm', 'idx_players_search_last', 'idx_players_search_first'))""")
        cols, idx = cur.fetchone()
        if cols == 4 and idx == 3:
            return True
        cur.execute('CREATE EXTENSION IF NOT EXISTS pg_trgm')
        cur.execute('CREATE EXTENSION IF NOT EXISTS unaccent')
        # "D.J." -> "dj", "O'Brien" -> "obrien", "José" -> "jose",
        # "Pola-Gates" -> "pola gates". _snorm() in Python is the mirror image.
        cur.execute(r'''
            CREATE OR REPLACE FUNCTION search_norm(t text) RETURNS text
            LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
                SELECT btrim(regexp_replace(
                         regexp_replace(lower(public.unaccent('public.unaccent'::regdictionary, coalesce(t, ''))),
                                        '[.''’]', '', 'g'),
                         '[^a-z0-9]+', ' ', 'g'))
            $$''')
        # Stored, not computed per query: folding costs ~0.05ms a call, which
        # over the ~2,000 candidates of a three-letter query was the whole
        # 400ms. Postgres recomputes these on every insert and update, and
        # every writer names its columns, so nothing else has to know.
        for col, expr in (('search_name', "first_name || ' ' || last_name"),
                          ('search_first', 'first_name'), ('search_last', 'last_name'),
                          ('search_team', 'team')):
            cur.execute(f'ALTER TABLE players ADD COLUMN IF NOT EXISTS {col} text '
                        f'GENERATED ALWAYS AS (search_norm({expr})) STORED')
        cur.execute('CREATE INDEX IF NOT EXISTS idx_players_search_name_trgm ON players '
                    'USING gin (search_name gin_trgm_ops)')
        cur.execute('CREATE INDEX IF NOT EXISTS idx_players_search_last ON players (search_last text_pattern_ops)')
        cur.execute('CREATE INDEX IF NOT EXISTS idx_players_search_first ON players (search_first text_pattern_ops)')
        cur.execute('DROP INDEX IF EXISTS idx_players_name_trgm')
        cur.execute('DROP INDEX IF EXISTS idx_players_last_norm')
        cur.execute('DROP INDEX IF EXISTS idx_players_first_norm')
        conn.commit()
        return True
    except Exception as e:
        print(f'Search index setup skipped (non-fatal): {e}')
        try:
            conn.rollback()
        except Exception:
            pass   # a timed-out statement can leave the connection closed
        return False
    finally:
        release_db(conn)

SEARCH_INDEXED = ensure_search_indexes()

# ── Seasons ──────────────────────────────────────────────────────────────────
# CURRENT_SEASON is the most recent season that actually has stats loaded — the
# default for leaderboards, team stats, and player pages. It's DERIVED from the
# data, not hardcoded, so it advances to a new season on its own the first time
# that season produces stats; until then the site keeps showing the last
# completed season. UPCOMING_SEASON is the season the site projects forward to
# (next roster / schedule). Historical seasons (2016+) stay reachable via
# ?season=YYYY. The data pipeline's *ingest* season is separate and date-driven
# (season_util.current_cfb_season) — it rolls over before the new season has any
# data, which is exactly why the display default can't just mirror it.
# Non-FBS conferences. Imported (not spelled out here) so the ingest scripts
# filter writes against the same list this file filters reads against — see
# divisions.py. Bound up here rather than beside the other team constants
# because _newest_stats_season() runs at import time, well before them — left
# below, it raised NameError, was swallowed by the except, and the season would
# have silently never advanced.
from lib.divisions import FCS_CONFS

# A season only counts once it has a real week of FBS stats behind it. MAX(season)
# alone is not enough: CFBD publishes lower-division box scores before the FBS
# season starts, and on 2026-08-28 that was 8,162 rows — every one of them from an
# FCS or D2 team, none from an FBS team — which was enough to flip the whole
# site's default season to a year with nothing to show. A single FBS week is
# ~5,600 rows against ~85,000 for a full season, so this floor clears on the
# first real Saturday and ignores the pre-season trickle.
_MIN_FBS_STAT_ROWS = 2000


def _newest_stats_season(default=2025):
    """Newest season with a real week of FBS player stats loaded."""
    try:
        conn = get_db()
        try:
            cur = conn.cursor()
            cur.execute('SELECT DISTINCT season FROM player_stats WHERE season IS NOT NULL '
                        'ORDER BY season DESC LIMIT 3')
            candidates = [r[0] for r in cur.fetchall()]
            for season in candidates:
                cur.execute("""
                    SELECT COUNT(*) FROM player_stats ps
                    JOIN teams t ON t.name = ps.team
                    WHERE ps.season = %s AND t.conference IS NOT NULL
                      AND NOT (t.conference = ANY(%s))
                """, (season, list(FCS_CONFS)))
                if cur.fetchone()[0] >= _MIN_FBS_STAT_ROWS:
                    return season
            return candidates[0] if candidates else default
        finally:
            release_db(conn)
    except Exception:
        return default

CURRENT_SEASON = _newest_stats_season()


def _upcoming_season():
    """The next season the site can actually show — one that has a SCHEDULE.

    This was CURRENT_SEASON + 1 unconditionally, which held only while the
    current season had not yet produced stats. The moment 2026 games were
    played, CURRENT_SEASON advanced to 2026 and this became 2027: a year with
    no schedule, no roster and no games, offered in the team page's season
    picker and — because the Starters tab is gated on it — quietly taking the
    2026 depth chart off the page.

    So it only advances when there is something on the other side. When no
    later season has a schedule, the current one IS the leading edge.
    """
    nxt = CURRENT_SEASON + 1
    try:
        conn = get_db()
        try:
            cur = conn.cursor()
            cur.execute('SELECT 1 FROM games WHERE season = %s LIMIT 1', (nxt,))
            return nxt if cur.fetchone() else CURRENT_SEASON
        finally:
            release_db(conn)
    except Exception:
        return CURRENT_SEASON


UPCOMING_SEASON = _upcoming_season()

@data_cache.memoize(timeout=21600)
def get_available_seasons():
    """Seasons that actually have stats loaded, newest first — drives the
    season selector so it only offers years the backfill has populated."""
    conn = get_db()
    try:
        cursor = conn.cursor()
        # Loose index scan (recursive skip scan): ~one index probe per season
        # instead of walking all 1M+ index entries with DISTINCT.
        cursor.execute('''
            WITH RECURSIVE t AS (
                (SELECT season FROM player_stats WHERE season IS NOT NULL
                 ORDER BY season DESC LIMIT 1)
                UNION ALL
                SELECT (SELECT season FROM player_stats
                        WHERE season < t.season AND season IS NOT NULL
                        ORDER BY season DESC LIMIT 1)
                FROM t WHERE t.season IS NOT NULL
            )
            SELECT season FROM t WHERE season IS NOT NULL ORDER BY season DESC
        ''')
        seasons = [r[0] for r in cursor.fetchall()]
        return seasons or [CURRENT_SEASON]
    finally:
        release_db(conn)

def requested_season():
    """Season from ?season=YYYY, validated against loaded data; defaults to
    (and falls back to) the current season."""
    s = request.args.get('season', type=int)
    if s and s in get_available_seasons():
        return s
    return CURRENT_SEASON

@data_cache.memoize(timeout=21600)
def get_scheduled_seasons():
    """Seasons that have a schedule loaded, newest first."""
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT DISTINCT season FROM games WHERE season IS NOT NULL '
                       'ORDER BY season DESC')
        return [r[0] for r in cursor.fetchall()]
    finally:
        release_db(conn)


def forward_season():
    """The season to default to on forward-looking pages — team, roster,
    starters, standings.

    CURRENT_SEASON is derived from player_stats and so only advances once a
    season has produced results. That is right for leaderboards, which would be
    blank before then, and wrong here: a team page has the new year's schedule,
    roster, coach, projected record and preseason poll long before week 1, and
    showing last season instead is simply stale. So this follows the pipeline's
    own notion of the active season (season_util.current_cfb_season, which rolls
    over in February) as soon as that year actually has a schedule to show,
    falling back to CURRENT_SEASON when it doesn't.

    Once the new season produces stats the two agree, and this becomes a no-op.
    """
    active = current_cfb_season()
    return active if active in get_scheduled_seasons() else CURRENT_SEASON


@data_cache.memoize(timeout=21600)
def get_ranking_seasons():
    """Seasons that have an AP poll loaded, newest first.

    Deliberately NOT get_available_seasons(): that one keys off player_stats, so
    a season only appears once it has produced game stats. The preseason poll
    lands weeks before the first snap, so gating rankings on stats made the new
    season's polls unreachable — the rows were in ap_rankings but the season was
    neither offered in the selector nor accepted via ?season=."""
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT DISTINCT season FROM ap_rankings '
                       'WHERE season IS NOT NULL ORDER BY season DESC')
        return [r[0] for r in cursor.fetchall()] or get_available_seasons()
    except Exception:
        conn.rollback()          # ap_rankings absent on a fresh DB
        return get_available_seasons()
    finally:
        release_db(conn)

def requested_ranking_season():
    """Season for the rankings page: ?season=YYYY when that year has a poll,
    else the newest year that does — so the site follows the current poll
    through the preseason instead of sitting on last season's final."""
    seasons = get_ranking_seasons()
    s = request.args.get('season', type=int)
    if s and s in seasons:
        return s
    return seasons[0] if seasons else CURRENT_SEASON

def get_ap_rankings(cursor, season=CURRENT_SEASON):
    """The FINAL AP poll for a season as {team: rank} — the postseason poll if
    it exists, else the latest regular-season week. ap_rankings now holds every
    weekly poll, so this pins to a single one (used for the home ticker, team
    hero, etc., where a single poll is wanted).

    Cached 10 minutes (the hourly poll rider is the only writer); callers get
    a copy, so the shared dict is never mutated."""
    key = f'ap_final:{season}'
    hit = data_cache.get(key)
    if hit is None:
        cursor.execute('''
            SELECT team, rank FROM ap_rankings WHERE season = %s
              AND (season_type, week) = (
                  SELECT season_type, week FROM ap_rankings WHERE season = %s
                  ORDER BY (season_type = 'postseason') DESC, week DESC LIMIT 1)
        ''', (season, season))
        hit = {t: r for t, r in cursor.fetchall()}
        data_cache.set(key, hit, timeout=600)
    return dict(hit)


def get_committee_rankings(cursor, season):
    """The CFP selection committee's LATEST top 25 for a season as {team: rank},
    or {} before its first release (early November) or on a fresh DB without
    cfp_rankings. Cached 10 minutes, like the AP poll it sits beside."""
    key = f'cfp_latest:{season}'
    hit = data_cache.get(key)
    if hit is None:
        try:
            cursor.execute('''SELECT team, rank FROM cfp_rankings WHERE season = %s
                                AND week = (SELECT MAX(week) FROM cfp_rankings WHERE season = %s)''',
                           (season, season))
            hit = {t: r for t, r in cursor.fetchall()}
        except Exception:
            cursor.connection.rollback()
            hit = {}
        data_cache.set(key, hit, timeout=600)
    return dict(hit)


# ── The rank shown beside a team's name: the committee's over the AP ────────
# Law, set by the user on 2026-12-05: once the CFP committee has ranked a
# season, its ranking is the number beside every team name on the site (team
# page, game page, cards, ticker, search, standings, compare, everywhere). The
# AP poll stands in only before the committee's first release, and for seasons
# with no committee data. Read team ranks through these, never ap_rankings,
# unless the page is about the AP poll itself (/rankings' AP view; the bracket
# keeps its own committee-then-AP rule; the team page's per-season AP history).

def _cfp_week_map(cursor, season):
    """{ranking week: {team: rank}} of every committee ranking for a season,
    {} before the first. Cached 10 minutes like the rankings themselves."""
    key = f'cfp_weeks:{season}'
    hit = data_cache.get(key)
    if hit is None:
        hit = {}
        try:
            cursor.execute('SELECT week, team, rank FROM cfp_rankings WHERE season = %s', (season,))
            for week, team, rank in cursor.fetchall():
                hit.setdefault(week, {})[team] = rank
        except psycopg2.Error:
            cursor.connection.rollback()
        data_cache.set(key, hit, timeout=600)
    return {w: dict(r) for w, r in hit.items()}


def get_team_ranks(cursor, season=CURRENT_SEASON):
    """{team: rank} to show beside team names now: the committee's latest top
    25 once there is one for the season, else the final AP poll."""
    return get_committee_rankings(cursor, season) or get_ap_rankings(cursor, season)


def team_rank_poll(cursor, season=CURRENT_SEASON, week=None, is_post=False):
    """'CFP' or 'AP': which ranking get_team_ranks (week None) or an as-of
    lookup from get_rank_week_map (a game's week) is showing, for labels."""
    cfp = _cfp_week_map(cursor, season)
    if not cfp:
        return 'AP'
    return 'CFP' if week is None or is_post or week >= min(cfp) else 'AP'


def get_rank_week_map(cursor, season):
    """get_ap_week_map with the committee taking over from its first release:
    every ranking week from then on carries the latest committee ranking at or
    before it (between releases too, never falling back to the AP), and
    postseason games carry its final one. Same (regular, final) shape, so
    ap_asof reads it unchanged."""
    regular, final = get_ap_week_map(cursor, season)
    cfp = _cfp_week_map(cursor, season)
    if not cfp:
        return regular, final
    first = min(cfp)
    for w in sorted(set(regular) | set(cfp)):
        if w >= first:
            regular[w] = cfp[max(k for k in cfp if k <= w)]
    return regular, cfp[max(cfp)]


def get_ap_week_map(cursor, season):
    """Every weekly AP poll for a season, for as-of-game-week lookups.
    Returns (regular, final): regular = {ranking_week: {team: rank}},
    final = {team: rank} (the postseason poll). Empty when a season has no
    polls loaded yet (e.g. a season that hasn't started)."""
    regular, final = {}, {}
    try:
        cursor.execute('SELECT season_type, week, team, rank FROM ap_rankings WHERE season = %s',
                       (season,))
        for stype, week, team, rank in cursor.fetchall():
            if stype == 'postseason':
                final[team] = rank
            else:
                regular.setdefault(week, {})[team] = rank
    except psycopg2.Error:
        cursor.connection.rollback()
    return regular, final


@data_cache.memoize(timeout=600)
def _season_last_completed_kickoff(season):
    """Kickoff of the most recent completed game in a season, or None.

    Used to decide whether a cached player game log is still current. Memoized
    because every current-season player page asks the same question, and it only
    changes when a game finishes.
    """
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("SELECT max(start_date::timestamptz) FROM games "
                    "WHERE season = %s AND completed = 1", (season,))
        row = cur.fetchone()
        return row[0] if row else None
    except Exception:
        conn.rollback()
        return None
    finally:
        release_db(conn)


def ap_asof(ap_weekly, week, is_post):
    """The AP poll {team: rank} in effect for a game — the latest regular poll
    whose ranking week ≤ the game's week (poll teams carry INTO that week), or
    the final poll for postseason games. Empty when no poll applies yet."""
    regular, final = ap_weekly
    if is_post:
        return final
    # Poll weeks start at 1 (the preseason poll) while game weeks now start at
    # 0, and no poll is published between Week 0 and Week 1 — the first
    # in-season poll covers both. So a Week 0 game carries the preseason poll,
    # which is what the floor below does.
    weeks = [w for w in regular if w <= max(week or 0, 1)]
    return regular[max(weeks)] if weeks else {}

def get_conference_logos(cursor):
    """{conference_name: logo_url} for the Teams page and team-page standings.
    Populated by tools/fetch_conf_logos.py; empty dict if the table isn't present yet."""
    hit = data_cache.get('conference_logos')
    if hit is not None:
        return dict(hit)
    try:
        cursor.execute('SELECT conference, logo FROM conference_logos')
        hit = {row[0]: row[1] for row in cursor.fetchall()}
    except psycopg2.Error:
        cursor.connection.rollback()
        return {}
    data_cache.set('conference_logos', hit)
    return dict(hit)

# ── Conference standings ─────────────────────────────────────────────────────
# Standings are ordered by CONFERENCE record (games vs same-conference opponents
# only), not overall record. Conference membership is per-season and
# realignment-accurate: a team's conference that season comes from
# player_stats.conference, and the FBS set is the teams that carry an SP+ rating
# that season (the pipeline's FBS definition, which excludes D-II opponents that
# also appear in player_stats). For an upcoming season with nothing played yet,
# both fall back to the current teams table.
def _team_confs_for_season(cursor, season):
    cursor.execute('SELECT team FROM sp_ratings WHERE season = %s', (season,))
    fbs = {r[0] for r in cursor.fetchall()}
    cursor.execute('''SELECT team, MIN(conference) FROM player_stats
                      WHERE season = %s AND conference IS NOT NULL GROUP BY team''', (season,))
    ps_conf = dict(cursor.fetchall())
    cursor.execute('SELECT name, conference FROM teams WHERE conference IS NOT NULL')
    tbl_conf = dict(cursor.fetchall())
    if not fbs:                       # upcoming season: nothing played yet
        fbs = {n for n, c in tbl_conf.items() if c not in FCS_CONFS}
    out = {}
    for t in fbs:
        c = ps_conf.get(t) or tbl_conf.get(t)
        if c and c not in FCS_CONFS:
            out[t] = c
    return out

def _compute_conference_standings(cursor, season):
    """{conference: [team rows]} for a season, each conference sorted by
    conference win pct (then conf wins, then overall win pct, then name).
    Row keys: name, logo, conf, wins, losses, conf_wins, conf_losses, pf, pa,
    conf_pct, overall_pct, ap_rank."""
    team_conf = _team_confs_for_season(cursor, season)
    if not team_conf:
        return {}
    teams = list(team_conf)
    # CFBD labels conference championship games as SeasonType.REGULAR, so the
    # season_type filter alone doesn't exclude them. They must NOT count toward
    # the conference RECORD that seeds the standings (that's the regular-season
    # league record) — but they still count toward overall record.
    cursor.execute('''
        SELECT home_team, home_points, away_team, away_points, notes,
               week, COALESCE(neutral_site, 0)
        FROM games
        WHERE completed = 1 AND season = %s AND season_type = 'SeasonType.REGULAR'
          AND home_points IS NOT NULL AND away_points IS NOT NULL
          AND (home_team = ANY(%s) OR away_team = ANY(%s))
    ''', (season, teams, teams))
    games = cursor.fetchall()

    # Identify the conference-championship week. Title games are neutral-site,
    # same-conference games clustered on one "Championship Saturday" late in the
    # season. From 2022 on they carry an 'X Championship' note, but earlier
    # seasons have no note at all — so fall back to that neutral-site cluster in
    # the final weeks. Using the cluster week (not just "neutral + late") also
    # keeps a neutral late rivalry like Army-Navy — played a week AFTER the
    # cluster — counting as a normal conference game.
    max_wk = max((g[5] for g in games), default=0)
    wk_neutral = {}
    for h, _, a, _, _, wk, ns in games:
        if ns and team_conf.get(h) and team_conf.get(h) == team_conf.get(a) and wk >= max_wk - 2:
            wk_neutral[wk] = wk_neutral.get(wk, 0) + 1
    champ_week = max(wk_neutral, key=wk_neutral.get) \
        if wk_neutral and max(wk_neutral.values()) >= 3 else None

    def _is_title_game(notes, wk, ns, same_conf):
        if not same_conf:
            return False
        if notes and 'championship' in notes.lower():   # 2022+ authoritative label
            return True
        return bool(ns) and wk == champ_week             # pre-2022 fallback

    rec = {t: {'w': 0, 'l': 0, 'cw': 0, 'cl': 0, 'pf': 0, 'pa': 0} for t in teams}
    h2h = {}   # h2h[team][opp] = [wins, losses] in conference play (for tiebreaks)
    champions = {}   # conference -> champion (winner of that conference's title game)
    for h, hp, a, ap, notes, wk, ns in games:
        same = bool(team_conf.get(h)) and team_conf.get(h) == team_conf.get(a)
        is_ccg = _is_title_game(notes, wk, ns, same)
        if is_ccg and hp != ap:
            # The champion is the title-game WINNER, which need not be the team
            # with the best conference record (e.g. 2025 American: Tulane won the
            # title game though Navy finished a game better in the standings).
            champions[team_conf[h]] = h if hp > ap else a
        for t, opp, p, op in ((h, a, hp, ap), (a, h, ap, hp)):
            r = rec.get(t)
            if r is None or p == op:      # skip a non-FBS side and (rare) ties
                continue
            r['pf'] += p; r['pa'] += op
            won = p > op
            r['w' if won else 'l'] += 1
            if not is_ccg and team_conf.get(opp) == team_conf[t]:   # same-conf, not a title game
                r['cw' if won else 'cl'] += 1
                h2h.setdefault(t, {}).setdefault(opp, [0, 0])[0 if won else 1] += 1
    cursor.execute('SELECT name, logo_dark FROM teams')
    logos = dict(cursor.fetchall())
    ap_ranks = get_team_ranks(cursor, season)
    confs = {}
    for t, c in team_conf.items():
        r = rec[t]
        cg, g = r['cw'] + r['cl'], r['w'] + r['l']
        confs.setdefault(c, []).append({
            'name': t, 'logo': logos.get(t), 'conf': c,
            'wins': r['w'], 'losses': r['l'],
            'conf_wins': r['cw'], 'conf_losses': r['cl'],
            'pf': r['pf'], 'pa': r['pa'],
            # No conference game yet is NEUTRAL, not bottom. Scoring it 0.0 put a
            # team that had not played a league game level with one that had lost
            # two, so an 0-2 side could sit above an 0-0 side on overall record
            # alone. 0.5 sorts 1-0 above 0-0 above 0-1, which is what the table
            # claims to show. A 1-1 team also lands on 0.5 and the conf_wins key
            # below breaks that in its favour, as it should.
            'conf_pct': r['cw'] / cg if cg else 0.5,
            'overall_pct': r['w'] / g if g else 0.0,
            'ap_rank': ap_ranks.get(t),
            'is_champion': champions.get(c) == t,
        })
    for c in confs:
        rows = confs[c]
        # Losses ascending is the third key: 0-1 and 0-2 both score 0.0 with zero
        # wins, so without it their order fell to whatever the pre-sort happened
        # to be and an 0-2 side could sit above an 0-1 side.
        rows.sort(key=lambda x: (-x['conf_pct'], -x['conf_wins'], x['conf_losses']))
        # Break ties (same conference record) by head-to-head among the tied
        # teams — the standard first tiebreaker — then overall win pct, then
        # name. (Full multi-team conference procedures are more elaborate; this
        # covers the common cases, e.g. Alabama over Georgia when both finish
        # tied and Alabama won the meeting.)
        ordered, i = [], 0
        while i < len(rows):
            j = i
            while j < len(rows) and (rows[j]['conf_wins'], rows[j]['conf_losses']) == \
                                    (rows[i]['conf_wins'], rows[i]['conf_losses']):
                j += 1
            block = rows[i:j]
            if len(block) > 1:
                names = {b['name'] for b in block}
                def _h2h_key(b):
                    w = l = 0
                    for opp in names:
                        rr = h2h.get(b['name'], {}).get(opp)
                        if rr:
                            w += rr[0]; l += rr[1]
                    pct = w / (w + l) if (w + l) else 0.5   # 0.5 = neutral if none played
                    return (-pct, -b['overall_pct'], b['name'])
                block.sort(key=_h2h_key)
            ordered.extend(block)
            i = j
        confs[c] = ordered
    return confs

@data_cache.memoize(timeout=21600)
def conference_standings(season):
    """Memoized {conference: [rows]} — shared by the team page (one conference)
    and the /standings page (all conferences)."""
    conn = get_db()
    try:
        return _compute_conference_standings(conn.cursor(), season)
    finally:
        release_db(conn)

_VALID_PPA_COLS = {'avg_ppa_all', 'avg_ppa_pass', 'avg_ppa_rush', 'total_ppa'}

def _fetch_stats_pool(cursor, category, positions, season=CURRENT_SEASON):
    """Peer pool for percentiles: all stat_types for all players at these
    positions in one season. The pool is identical for every player in the
    group, so it's memoized — a player page runs ~a dozen of these, and
    without the cache each page paid all of them fresh. Treat the returned
    dict as read-only (it's shared across requests)."""
    return _stats_pool_cached(category, tuple(positions), season)

def _pool_store_get(key):
    """Second cache layer under the memoize: pools persisted in Postgres
    (gzipped JSON), so a cache-pruned/restarted worker pays a ~30ms read
    instead of recomputing a ~400ms 15k-row aggregate."""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('SELECT payload FROM pool_store WHERE key = %s', (key,))
        row = cur.fetchone()
        if row and row[0]:
            return json.loads(gzip.decompress(bytes(row[0])))
    except Exception:
        conn.rollback()
    finally:
        release_db(conn)
    return None

def _pool_store_put(key, season, pool):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('''
            CREATE TABLE IF NOT EXISTS pool_store (
                key        TEXT PRIMARY KEY,
                season     INTEGER,
                payload    BYTEA,
                updated_at TIMESTAMPTZ DEFAULT now()
            )
        ''')
        cur.execute('''
            INSERT INTO pool_store (key, season, payload) VALUES (%s, %s, %s)
            ON CONFLICT (key) DO UPDATE SET payload = EXCLUDED.payload, updated_at = now()
        ''', (key, season, gzip.compress(json.dumps(pool).encode())))
        conn.commit()
    except Exception:
        conn.rollback()
    finally:
        release_db(conn)

def _pool_store_delete(keys):
    """Drop stored pools by exact key so the next compute regenerates them.
    The weekly precompute uses this to force a refresh — otherwise the compute
    functions read the (now stale) value straight back out of pool_store and
    never recompute against the freshly-fetched tables."""
    keys = [k for k in keys if k]
    if not keys:
        return
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('DELETE FROM pool_store WHERE key = ANY(%s)', (list(keys),))
        conn.commit()
    except Exception:
        conn.rollback()
    finally:
        release_db(conn)

def _fbs_pool_join(season, team_col, alias='tf'):
    """JOIN clause that keeps a peer pool to FBS teams.

    Every pool below feeds a rank or percentile the site labels "vs qualified
    FBS <group>s" — but the pools themselves used to be every player at the
    position in `player_stats`, FCS and D-II included. In week 5 of 2026 that
    put Tarleton State (UAC) and Gardner-Webb (Big South-OVC) ahead of the
    national passing-yards leader, so his own player page called him 3rd. The
    leaderboards never had the bug because they filter exactly like this, so
    the two pages disagreed about the same number. Same filter, same answer.

    Interpolates trusted constants only (FCS_CONFS and the promoted-team list).
    """
    fcs_in = "','".join(FCS_CONFS)
    return (f"JOIN teams {alias} ON {alias}.name = {team_col} "
            f"AND {alias}.conference NOT IN ('{fcs_in}') "
            f"{_promoted_fbs_exclusion(season, team_col)}")


def pool_key(kind, positions, season, category=None):
    """The pool_store key for one peer pool.

    Public because the pipeline scripts delete these keys before a rebuild, and
    they used to spell them out themselves — so the `fbs:` marker added here
    would have left their invalidation matching nothing, and every pool would
    have kept serving its pre-filter payload until the row aged out. One
    speller, one spelling.

    The marker is what makes the filter change safe: a pool stored before it
    existed can never be read back as if it were FBS-only. It just misses and
    recomputes.
    """
    cat = f'{category}:' if category else ''
    return f"{kind}:fbs:{cat}{','.join(positions)}:{season}"


@data_cache.memoize(timeout=21600)
def _stats_pool_cached(category, positions_key, season):
    key = pool_key('stats', positions_key, season, category)
    stored = _pool_store_get(key)
    if stored is not None:
        return stored
    conn = get_db()
    try:
        cursor = conn.cursor()
        ph = ','.join(['%s'] * len(positions_key))
        cursor.execute(f'''
            SELECT ps.player_id, ps.stat_type, CAST(ps.stat AS REAL)
            FROM player_stats ps
            JOIN players pl ON ps.player_id = pl.id::text
            {_fbs_pool_join(season, 'ps.team')}
            WHERE ps.category=%s AND ps.season=%s AND pl.position IN ({ph}) AND ps.stat IS NOT NULL
        ''', [category, season] + list(positions_key))
        pool = {}
        for pid, st, val in cursor.fetchall():
            pool.setdefault(pid, {})[st] = val
    finally:
        release_db(conn)
    _pool_store_put(key, season, pool)
    return pool

def _fetch_ppa_pool(cursor, positions, season=CURRENT_SEASON):
    """PPA peer pool (one season) — memoized like _fetch_stats_pool; read-only."""
    return _ppa_pool_cached(tuple(positions), season)

@data_cache.memoize(timeout=21600)
def _ppa_pool_cached(positions_key, season):
    key = pool_key('ppa', positions_key, season)
    stored = _pool_store_get(key)
    if stored is not None:
        return _ppa_drop_tiny(stored)
    conn = get_db()
    try:
        cursor = conn.cursor()
        ph = ','.join(['%s'] * len(positions_key))
        cursor.execute(f'''
            SELECT pp.player_id, pp.avg_ppa_all, pp.avg_ppa_pass, pp.avg_ppa_rush, pp.total_ppa
            FROM player_ppa pp
            JOIN players pl ON pp.player_id = pl.id::text
            {_fbs_pool_join(season, 'pp.team')}
            WHERE pp.season=%s AND pl.position IN ({ph})
        ''', [season] + list(positions_key))
        pool = {}
        for pid, *vals in cursor.fetchall():
            pool[pid] = dict(zip(('avg_ppa_all','avg_ppa_pass','avg_ppa_rush','total_ppa'), vals))
    finally:
        release_db(conn)
    _pool_store_put(key, season, pool)
    return _ppa_drop_tiny(pool)


# player_ppa has no play count, but total / average is one, and some rows are
# a single play: a QB with 900 passing yards carried avg_ppa_all 5.419 = his
# total, which stretched the explorer's EPA axis to 5.5 and would top any EPA
# percentile. Applied on the way OUT of the pool (stored pools included), so
# every caller — explorer, percentiles, compare — drops the same rows.
PPA_MIN_PLAYS = 20


def _ppa_drop_tiny(pool):
    out = {}
    for pid, d in pool.items():
        avg, tot = d.get('avg_ppa_all'), d.get('total_ppa')
        if avg is not None and tot is not None and abs(avg) > 1e-6 and tot / avg < PPA_MIN_PLAYS:
            continue
        out[pid] = d
    return out

def _fetch_usage_pool(cursor, positions, season=CURRENT_SEASON):
    """Usage-rate peer pool (player_usage.overall = share of team plays the
    player was involved in) — the site's own snap-count proxy / target-share
    signal. Memoized + persisted like the other pools; keyed on the canonical
    players.id so it lines up with the stats/PPA pools. Read-only."""
    return _usage_pool_cached(tuple(positions), season)

@data_cache.memoize(timeout=21600)
def _usage_pool_cached(positions_key, season):
    key = pool_key('usage', positions_key, season)
    stored = _pool_store_get(key)
    if stored is not None:
        return stored
    conn = get_db()
    try:
        cursor = conn.cursor()
        ph = ','.join(['%s'] * len(positions_key))
        cursor.execute(f'''
            SELECT pl.id::text, CAST(pu.overall AS REAL)
            FROM player_usage pu
            JOIN players pl ON pu.player_id::text = pl.id::text
            {_fbs_pool_join(season, 'pu.team')}
            WHERE pu.season=%s AND pl.position IN ({ph}) AND pu.overall IS NOT NULL
        ''', [season] + list(positions_key))
        pool = {pid: {'overall': ov} for pid, ov in cursor.fetchall()}
    finally:
        release_db(conn)
    _pool_store_put(key, season, pool)
    return pool

def _rank_pct(player_id, pool, stat_key, higher_better=True):
    """Rank and percentile from pre-fetched pool dict — no DB call."""
    pid_str = str(player_id)
    vals = [(pid, d[stat_key]) for pid, d in pool.items()
            if d.get(stat_key) is not None]
    if not vals:
        return None, None, 0
    my_val = next((v for pid, v in vals if pid == pid_str), None)
    if my_val is None:
        return None, None, len(vals)
    all_vals = [v for _, v in vals]
    n = len(all_vals)
    if higher_better:
        rank  = sum(1 for v in all_vals if v > my_val) + 1
        below = sum(1 for v in all_vals if v < my_val)
    else:
        rank  = sum(1 for v in all_vals if v < my_val) + 1
        below = sum(1 for v in all_vals if v > my_val)
    # Mid-rank ties so a modal value (e.g. a LB with 0 QB hurries, where most
    # peers also have 0) lands mid-pack, not dumped at the 1st-percentile floor
    # the plain "fraction strictly below" would give every zero-holder.
    equal = sum(1 for v in all_vals if v == my_val)
    percentile = max(1, min(99, round((below + 0.5 * equal) / n * 100)))
    return rank, percentile, n

# Minimum qualification thresholds by position group and stat category.
# These filter the peer pool to only "qualified" players before computing
# ranks/percentiles, using counting stats as a proxy for meaningful playing
# time (snap counts aren't in the database). They are FULL-SEASON numbers:
# `_qual_threshold(..., season)` prorates them to the football actually played
# so far, which is what keeps an in-progress season from qualifying nobody.
QUALIFICATIONS = {
    'QB': {
        'passing': {'ATT': 100},   # min 100 pass attempts
        'rushing': {'CAR': 20},    # min 20 carries for QB rush stats — rushing category's counting stat is CAR, not ATT
        'ppa':     {'ATT': 100},   # min 100 attempts for EPA (checked against the passing pool, which uses ATT)
    },
    'RB': {
        'rushing':   {'CAR': 50},  # min 50 carries — rushing category's counting stat is CAR, not ATT
        'receiving': {'REC': 10},  # min 10 receptions for RB receiving
        'ppa':       {'CAR': 50},  # checked against the rushing pool, which uses CAR
    },
    'WR': {
        'receiving': {'REC': 20},  # min 20 receptions
        'ppa':       {'REC': 20},
    },
    'TE': {
        'receiving': {'REC': 10},  # min 10 receptions (TEs get fewer targets)
        'ppa':       {'REC': 10},
    },
    'DL': {
        'defensive': {'TOT': 15},  # min 15 total tackles
        'ppa':       {'TOT': 15},
    },
    'LB': {
        'defensive': {'TOT': 20},  # LBs should have more tackles to qualify
        'ppa':       {'TOT': 20},
    },
    'DB': {
        'defensive': {'TOT': 15},
        'ppa':       {'TOT': 15},
    },
    # Specialists qualify on their own attempt counts. A kicker who has taken
    # ten field goals over a season is a starter; below that is a fill-in whose
    # percentage would swing on a single kick.
    'K': {
        'kicking': {'FGA': 10},
    },
    'P': {
        'punting': {'NO': 20},   # ~1.7 punts a game
    },
}

# Full-season qualification minimums for the player leaderboards, with the
# counting stat each one is measured in. Read them as rates: 100 attempts is
# 8.3 per team game, and that rate is what actually gets applied (see
# `_prorate`), so a leaderboard is populated in September as well as December.
LEADERBOARD_QUALIFIERS = {
    'passing':   ('ATT', 100, 'pass attempts'),
    'rushing':   ('CAR',  50, 'carries'),
    'receiving': ('REC',  20, 'receptions'),
    'defense':   ('TOT',  15, 'tackles'),
    'kicking':   ('FGA',  10, 'field goal attempts'),
    'punting':   ('NO',   20, 'punts'),
}

# Map positions to their group for qualification lookup
POS_GROUP_MAP = {
    'QB': 'QB',
    'RB': 'RB', 'HB': 'RB', 'FB': 'RB',
    'WR': 'WR',
    'TE': 'TE',
    'DE': 'DL', 'DT': 'DL', 'NT': 'DL', 'DL': 'DL', 'EDGE': 'DL',
    'LB': 'LB', 'ILB': 'LB', 'OLB': 'LB', 'MLB': 'LB',
    'CB': 'DB', 'S': 'DB', 'SS': 'DB', 'FS': 'DB', 'SAF': 'DB', 'DB': 'DB',
    'PK': 'K', 'K': 'K', 'P': 'P',
}

# Which stats category holds the qualifying counting stat for 'ppa' lookups
# (EPA pools don't carry ATT/REC/TOT themselves).
QUAL_SOURCE_CATEGORY = {
    'QB': 'passing', 'RB': 'rushing', 'WR': 'receiving', 'TE': 'receiving',
    'DL': 'defensive', 'LB': 'defensive', 'DB': 'defensive',
    'K': 'kicking', 'P': 'punting',
}

FULL_SEASON_GAMES = 12          # team games the minimums above assume


@data_cache.memoize(timeout=3600)
def _team_games_played(season):
    """team name -> completed regular-season games.

    Teams are not level with each other while a season is running: byes and
    Thursday openers mean one programme can have played twice before another
    has played once. A qualification bar therefore has to be measured against
    the games *that team* has played, not against the league's week number.
    """
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT team, count(*) FROM (
                SELECT home_team AS team FROM games
                 WHERE season = %s AND completed = 1 AND season_type ILIKE %s
                UNION ALL
                SELECT away_team FROM games
                 WHERE season = %s AND completed = 1 AND season_type ILIKE %s
            ) g GROUP BY team
        """, (season, '%regular%', season, '%regular%'))
        return {t: int(n) for t, n in cur.fetchall()}
    except Exception:
        conn.rollback()
        return {}
    finally:
        release_db(conn)


@data_cache.memoize(timeout=3600)
def _season_games_played(season):
    """How far the league as a whole has got, in team games.

    Two jobs. It stands in for a team's own count where the team isn't known —
    the percentile pools carry player ids and stats, nothing else — and it sets
    the floor under the per-team counts, because `games` holds FBS matchups
    only: an FCS opponent shows up with the one game it played against this
    division, not the twelve it actually played, and prorating on that would
    hand it a bar of nine attempts. A team is allowed to be one game behind the
    league for a bye; further behind than that is a gap in the data, not a
    shorter season.

    Median, not max, so a single Week 0 game in Ireland doesn't raise the bar
    for the hundred-odd teams that haven't kicked off yet.
    """
    fbs = _fbs_team_names(season)
    games = sorted(n for t, n in _team_games_played(season).items() if t in fbs)
    if not games:
        games = sorted(_team_games_played(season).values())
    return games[len(games) // 2] if games else 0


@data_cache.memoize(timeout=3600)
def _fbs_team_names(season):
    """Team names outside the FCS conferences — the pool the median is taken
    over. Conference membership is current rather than historical, which is
    close enough for a divisor."""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('SELECT name, conference FROM teams WHERE conference IS NOT NULL')
        return {n for n, c in cur.fetchall() if n and c not in FCS_CONFS}
    except Exception:
        conn.rollback()
        return set()
    finally:
        release_db(conn)


def _prorate(minimum, games):
    """MLB's qualification rule, in football terms.

    Baseball does not ask a hitter for 502 plate appearances; it asks for 3.1
    per team game, and 502 is just what that comes to over 162. Applied to the
    games actually played, the rule fills a leaderboard in April as honestly as
    it does in September. `100 pass attempts` is the same number written the
    other way round: 8.3 per team game across a 12-game year.

    Prorating is the whole fix. At or past a full season this returns the
    original minimum exactly, so every completed season ranks as it always did,
    and the bar never climbs above it for a team that played thirteen.
    """
    if games <= 0:
        return minimum
    return min(minimum, max(1, math.ceil(minimum * games / FULL_SEASON_GAMES)))


def _qual_threshold(pos_group, category, season=None):
    """(stat, minimum) qualification threshold for a position group + category.

    The minimums above are FULL-SEASON numbers: 100 pass attempts is most of a
    year's work. Applied unscaled to a season in progress they qualify nobody —
    in week 1 of 2026 the leading passer had 56 attempts, so every QB percentile
    on the site was empty, not because the data was missing but because the bar
    was set for a season that had not happened yet.

    Pass `season` to prorate the bar to how much football has been played (see
    `_prorate`). A completed season is unaffected, so every historical page
    ranks exactly as it did. Callers that do not pass a season keep the raw
    full-season minimum.
    """
    q = QUALIFICATIONS.get(pos_group, {}).get(category, {})
    if not q:
        return (None, 0)
    stat, minimum = next(iter(q.items()))
    if season is None:
        return stat, minimum
    return stat, _prorate(minimum, _season_games_played(season))

def _qualify_pool(pool, qual_source, qual_stat, qual_min):
    """Filter a pool dict down to player_ids meeting a counting-stat minimum,
    looked up from qual_source (may be the same pool, or a different category's
    pool when the qualifying stat isn't part of `pool` itself, e.g. EPA pools)."""
    if not qual_stat or qual_min <= 0:
        return pool
    return {
        pid: d for pid, d in pool.items()
        if (qual_source.get(pid, {}).get(qual_stat) or 0) >= qual_min
    }

def compute_rank_and_percentile(cursor, player_id, stat_type, category, positions, higher_better=True, season=CURRENT_SEASON):
    """Single-stat rank, filtered to the qualified peer pool (kept for any legacy call sites)."""
    pos_group = POS_GROUP_MAP.get(positions[0], positions[0])
    qual_stat, qual_min = _qual_threshold(pos_group, category, season)

    if category == 'ppa':
        pool = _fetch_ppa_pool(cursor, positions, season)
        qual_category = QUAL_SOURCE_CATEGORY.get(pos_group)
        qual_source = _fetch_stats_pool(cursor, qual_category, positions, season) if qual_category else pool
        pool = _qualify_pool(pool, qual_source, qual_stat, qual_min)
        return _rank_pct(player_id, pool, stat_type, higher_better)

    pool = _fetch_stats_pool(cursor, category, positions, season)
    pool = _qualify_pool(pool, pool, qual_stat, qual_min)
    single = {pid: {stat_type: d.get(stat_type)} for pid, d in pool.items()}
    return _rank_pct(player_id, single, stat_type, higher_better)


# ── Player percentile rankings (Baseball-Savant style) ────────────────────────
# Curated, advanced-first metric sets per position group. Each row is
# (label, source, stat_key, higher_better); `source` names a peer pool assembled
# in _build_percentiles. The lead metrics are efficiency / EPA-based (the point
# of the feature); a few raw counting stats trail for context where no better
# efficiency equivalent exists in the data. Every stat_key here was verified to
# be populated for the position — sparse metrics (player-level success rate,
# explosiveness, defensive EPA, exact target share, catch rate) are NOT stored
# per player anywhere in the DB, so they are deliberately absent rather than
# shown on an unreliable pool. See the report accompanying this change.
#
# Which advanced data actually exists per player:
#   • EPA (player_ppa: avg_ppa_all/pass/rush, total_ppa) — OFFENSE ONLY.
#   • Efficiency rates (player_stats: PCT, YPA, YPC, YPR).
#   • Usage rate (player_usage.overall) — involvement / target-share proxy.
#   • Defense has no EPA or rate stats (no snap counts) — only disruption and
#     coverage counting stats, led by the most differentiating ones.
# QB is rates and efficiency only. No raw yards, touchdowns or interceptions: a
# percentile on a counting stat mostly ranks opportunity — the passer who threw
# 500 times outranks the one who threw 300 before either has been better at
# anything — and the season-stat cards above already carry those totals with
# their national rank beside them.
#
# EVERY OTHER GROUP KEEPS ITS COUNTING STATS, and that is a data limit rather
# than a difference of opinion. A quarterback can afford the rule because he has
# nine rate metrics to spend: three EPA splits, completion percentage, yards per
# attempt, and the three air-yard measures. Nobody else does. Stripped to rates
# a running back had five bars and a receiver four, and the defensive groups had
# NONE — every metric available to them is a count, because CFBD publishes no
# defensive EPA and this database holds no snap counts, so there is no
# denominator to build a rate from.
#
# The line to revisit is not this list; it is whether defenders and receivers can
# be given real rate metrics at all. That is a sourcing problem.
#
# Total EPA is a volume metric too, and it stays in all three offensive groups.
PERCENTILE_METRICS = {
    'QB': [
        ('EPA / Play',        'ppa',       'avg_ppa_all',  True),
        ('Pass EPA / Play',   'ppa',       'avg_ppa_pass', True),
        ('Rush EPA / Play',   'ppa',       'avg_ppa_rush', True),
        ('Total EPA',         'ppa',       'total_ppa',    True),
        ('Completion %',      'passing',   'PCT',          True),
        ('Yards / Attempt',   'passing',   'YPA',          True),
        # Where he throws it. These come from passing_plays rather than the
        # season stat line, and each is None until enough of a passer's season
        # is actually measured — _rank_pct drops those, so a passer whose games
        # CFBD did not parse shows the rest of his bars and none of these.
        #
        # YAC/reception is deliberately NOT here. It was on the chart these
        # replace, but for a QB it measures what his receivers did after the
        # catch, and a bar labelled "vs FBS QBs" would read as his.
        ('Avg Depth of Target', 'air',     'adot',         True),
        ('Air Yards Share',     'air',     'air_share',    True),
        ('Deep Attempt Rate',   'air',     'deep_pct',     True),
    ],
    'RB': [
        # Rush EPA / Play, Total EPA, Rush Yards and Rush TDs were all here and
        # all removed: the first two restate EPA / Play, and the last two are
        # volume, which the leaderboard already ranks. What is left says how he
        # ran rather than how much.
        ('EPA / Play',        'ppa',       'avg_ppa_all',  True),
        ('Yards / Carry',     'rushing',   'YPC',          True),
        ('Usage Rate',        'usage',     'overall',      True),
        # How he ran, not just how far. These come from rushing_player_season
        # and are None until 20 of his carries are actually enriched, so a back
        # the source has barely measured shows his other bars and none of these.
        # Stuff rate is the one bar where lower is better.
        ('Success Rate',      'rush',      'sr',           True),
        ('Line Yards',        'rush',      'line_yds',     True),
        ('Second-Level Yards','rush',      'sec_yds',      True),
        ('Open-Field Yards',  'rush',      'open_yds',     True),
        ('Explosiveness',     'rush',      'expl',         True),
        ('Stuffed Rate',      'rush',      'stuff',        False),
        # Kept: the only reading of a back's work in the passing game.
        ('Receiving Yards',   'receiving', 'YDS',          True),
    ],
    'WR': [
        ('EPA / Play',        'ppa',       'avg_ppa_all',  True),
        ('Total EPA',         'ppa',       'total_ppa',    True),
        ('Yards / Reception', 'receiving', 'YPR',          True),
        ('Usage Rate',        'usage',     'overall',      True),
        ('Receiving Yards',   'receiving', 'YDS',          True),
        ('Receptions',        'receiving', 'REC',          True),
        ('Receiving TDs',     'receiving', 'TD',           True),
    ],
    'DL': [
        ('Sacks',             'defensive', 'SACKS',        True),
        ('Tackles for Loss',  'defensive', 'TFL',          True),
        ('QB Hurries',        'defensive', 'QB HUR',       True),
        ('Passes Defended',   'defensive', 'PD',           True),
        ('Tackles',           'defensive', 'TOT',          True),
        ('Solo Tackles',      'defensive', 'SOLO',         True),
    ],
    # Specialists. Both groups are counting stats plus one rate, which is the
    # same data limit the defensive groups have: there is no EPA for a kick in
    # this database, so accuracy and volume are what can honestly be ranked.
    'K': [
        ('Field Goal %',      'kicking',   'PCT',          True),
        ('Field Goals Made',  'kicking',   'FGM',          True),
        ('Attempts',          'kicking',   'FGA',          True),
        ('Longest',           'kicking',   'LONG',         True),
        ('Extra Points',      'kicking',   'XPM',          True),
        ('Kicking Points',    'kicking',   'PTS',          True),
    ],
    'P': [
        ('Yards / Punt',      'punting',   'YPP',          True),
        ('Punts',             'punting',   'NO',           True),
        ('Punt Yards',        'punting',   'YDS',          True),
        ('Inside 20',         'punting',   'In 20',        True),
        ('Longest',           'punting',   'LONG',         True),
        # A touchback gives the ball back at the 25 — the one punting number a
        # punter wants low.
        ('Touchbacks',        'punting',   'TB',           False),
    ],
    'DB': [
        ('Interceptions',     'ints',      'INT',          True),
        ('Passes Defended',   'defensive', 'PD',           True),
        ('Tackles for Loss',  'defensive', 'TFL',          True),
        ('Tackles',           'defensive', 'TOT',          True),
        ('Solo Tackles',      'defensive', 'SOLO',         True),
    ],
}
PERCENTILE_METRICS['TE'] = PERCENTILE_METRICS['WR']   # TEs share the receiver set
PERCENTILE_METRICS['LB'] = PERCENTILE_METRICS['DL']   # LBs share the front-seven set

# National-rank keys still shown on the season-stat header cards (rank only, not
# percentile). Kept in lockstep with the labels player.html maps to each key.
_RANK_SPECS = {
    'QB': [('pass_yds_rank','passing','YDS',True), ('pass_td_rank','passing','TD',True),
           ('pct_rank','passing','PCT',True), ('ypa_rank','passing','YPA',True),
           ('int_rank','passing','INT',False), ('epa_rank','ppa','avg_ppa_all',True)],
    'RB': [('rush_yds_rank','rushing','YDS',True), ('rush_td_rank','rushing','TD',True),
           ('carries_rank','rushing','CAR',True),
           ('ypc_rank','rushing','YPC',True), ('rec_yds_rank','receiving','YDS',True),
           ('epa_rank','ppa','avg_ppa_all',True)],
    'WR': [('rec_yds_rank','receiving','YDS',True), ('rec_td_rank','receiving','TD',True),
           ('rec_rank','receiving','REC',True), ('ypr_rank','receiving','YPR',True),
           ('epa_rank','ppa','avg_ppa_all',True)],
    'DL': [('tackles_rank','defensive','TOT',True), ('sacks_rank','defensive','SACKS',True)],
    'DB': [('tackles_rank','defensive','TOT',True), ('sacks_rank','defensive','SACKS',True),
           ('def_int_rank','ints','INT',True)],
    'K':  [('fgm_rank','kicking','FGM',True), ('fga_rank','kicking','FGA',True),
           ('fgpct_rank','kicking','PCT',True), ('xpm_rank','kicking','XPM',True),
           ('kpts_rank','kicking','PTS',True), ('klong_rank','kicking','LONG',True)],
    'P':  [('punts_rank','punting','NO',True), ('ypp_rank','punting','YPP',True),
           ('pyds_rank','punting','YDS',True), ('in20_rank','punting','In 20',True),
           ('plong_rank','punting','LONG',True)],
}
_RANK_SPECS['TE'] = _RANK_SPECS['WR']
_RANK_SPECS['LB'] = _RANK_SPECS['DL']

# Peer positions pooled for each qualification group (the "vs FBS <group>s" set).
_GROUP_POSITIONS = {
    'QB': ['QB'],
    'RB': ['RB','HB','FB'],
    'WR': ['WR','TE'], 'TE': ['WR','TE'],
    'DL': ['DE','DT','NT','DL','EDGE'],
    'LB': ['LB','ILB','OLB','MLB'],
    'DB': ['CB','S','SS','FS','SAF','DB'],
    'K':  ['PK','K'],
    'P':  ['P'],
}
# Qualification group -> which metric set it uses (TE→WR, LB→DL share sets).
METRIC_GROUP = {'QB':'QB','RB':'RB','WR':'WR','TE':'TE','DL':'DL','LB':'LB','DB':'DB',
                'K':'K','P':'P'}
# The counting-stat category that gates qualification for each group.
_PRIMARY_CATEGORY = {'QB':'passing','RB':'rushing','WR':'receiving','TE':'receiving',
                     'DL':'defensive','LB':'defensive','DB':'defensive',
                     'K':'kicking','P':'punting'}


def _transfer_path(rows):
    """Every school in order, each move carrying its season and star rating.

    rows: (origin, destination, transfer_date, year, stars, rating), oldest
    first. A portal entry with no destination is a stop called "In portal";
    when a later move starts somewhere else, that stop was where he went, so it
    takes that school's name. A path with one school means no transfer."""
    path = []
    for origin, dest, _d, yr, stars, _r in rows:
        if origin and (not path or path[-1]['school'] != origin):
            if path and path[-1]['portal']:
                path[-1].update(school=origin, portal=False)
            elif not path or path[-1]['school'] != origin:
                path.append({'school': origin, 'year': None, 'stars': 0, 'portal': False})
        if dest == origin:
            continue
        path.append({'school': dest or 'In portal', 'year': yr, 'stars': stars or 0, 'portal': not dest})
    return path


# Player-page glossary. Each percentile label maps to the term that explains
# it; several labels share one term. Only terms for what the page shows are
# listed, so a kicker's glossary has no EPA and a lineman's no passing.
PLAYER_GLOSSARY = {
    'Line stats': "Snaps, pressures allowed and pancakes are charted privately (by PFF and the teams themselves) and aren't in any public feed, so a lineman's page shows his offensive line as a unit: what opposing defenses recorded against it, and how the runs it blocked for went. Every lineman on a roster shares these figures.",
    'Sack rate allowed': 'Sacks allowed divided by dropbacks (pass attempts plus sacks). Lower is better. Counted from the opposing defenses\' box scores.',
    'Pressure rate allowed': 'Sacks plus QB hurries allowed, divided by dropbacks. Lower is better. Hurries are only as complete as each stat crew\'s charting, so the rate is left blank for a line whose opponents charted hurries in fewer than half its games.',
    'TFL allowed / game': 'Tackles for loss recorded against the offense per game, runs and passes alike. Lower is better.',
    'Line yards / carry': 'Rushing yards credited to the offensive line: yards 0-4 of each carry count fully, 5-10 at half, and a loss counts 120%, so the line is judged on the part of the run it controls.',
    'Stuff rate allowed': 'Share of carries stopped at or behind the line of scrimmage. Lower is better.',
    'Power success': 'Share of runs on third or fourth down with two yards or fewer to go, or at the goal line, that gained a first down or scored.',
    'Rush success rate': 'Share of carries that were successful: 50% of the yards needed on first down, 70% on second, all of them on third and fourth.',
    'Rush EPA / play': 'Expected points added per carry: how much each run moved the offense toward scoring.',
    'Runs by direction': 'Carries split by where they went: left, middle or right. His side is the lane at his spot on the line: tackles and guards on their side, the center in the middle.',
    'Percentile': 'Where this player ranks among the qualified FBS players at his position on a stat, from 1 to 99. Each one is oriented so higher is better: for stuffed runs or touchbacks, a low raw number earns a high percentile. The bar runs from blue (poor) through grey (average) to red (great).',
    'Qualified': 'The peer pool a percentile is measured against: players at the same position with enough playing time to rank. The count is stated above the bars.',
    'FBS rank': 'Position among all FBS players on the stat, 1st best. Shown under each headline figure in the header; a top-10 figure is printed in blue.',
    'EPA / play': 'Expected Points Added per play: how much each play moved the offense toward scoring, given the down, distance and field position before it. The best single measure of efficiency.',
    'Pass and rush EPA / play': 'EPA / play counted on pass plays or rush plays alone, showing where a player creates value.',
    'Total EPA': 'The sum of EPA across every play: efficiency multiplied by volume.',
    'Completion %': 'Completions divided by pass attempts.',
    'Yards / attempt': 'Passing yards divided by pass attempts.',
    'Avg depth of target': 'Average depth of target (ADOT): mean air yards per pass attempt. Higher means a more vertical passer.',
    'Air yards share': 'Share of passing yards gained before the catch rather than after it: what the quarterback creates versus the receivers.',
    'Deep attempt rate': 'Share of pass attempts the play-by-play marks as thrown deep.',
    'Passer rating': 'The NCAA passer efficiency formula, built from completion rate, yards, touchdowns and interceptions per attempt.',
    'Yards / carry': 'Rushing yards divided by carries.',
    'Yards / reception': 'Receiving yards divided by receptions.',
    'Games played': 'Games he recorded a stat in, from the game logs. Only games against FBS teams are in the data, so a season at an FCS school shows a dash and the career total carries a +.',
    'Games started': 'Games he started at quarterback: the quarterback his team\u2019s play-by-play names first, from 2016 on. Checked against ESPN\u2019s own 2026 starter flags, it agrees in 99.5% of games.',
    'Targets': 'Passes thrown to this player, counted from the play-by-play (2025 on). Interceptions and a few incompletions name no receiver, so the count reads slightly low.',
    'Usage rate': 'Share of the team’s offensive plays that end with this player, split by play type and down. Standard downs are 1st down, 2nd and 7 or fewer, and 3rd or 4th and 4 or fewer; everything else is a passing down.',
    'Success rate': 'Share of plays that count as successful: 50% of the yards needed on 1st down, 70% on 2nd, and all of them on 3rd or 4th. Measures consistency.',
    'Line yards': 'Rushing yards credited to the offensive line, roughly the first 5 yards of each carry.',
    'Second-level yards': 'Rushing yards gained 5 to 10 yards past the line of scrimmage, where linebackers are responsible.',
    'Open-field yards': 'Rushing yards gained more than 10 yards past the line of scrimmage: largely the runner’s speed and elusiveness.',
    'Explosiveness': 'Average EPA on successful plays only: how big the gains are when things go right.',
    'Stuffed rate': 'Share of carries stopped at or behind the line of scrimmage. Lower is better, and the percentile accounts for that.',
    'Sacks and TFL': 'Sacks bring down the quarterback behind the line; tackles for loss (TFL) are any tackle behind the line, sacks included. Half values are shared plays.',
    'QB hurries': 'Pressures that forced the quarterback to throw early or move, without a sack.',
    'Passes defended': 'Passes broken up or intercepted.',
    'Interceptions': 'Passes caught by the defender.',
    'Tackles': 'Total tackles, solo plus assisted. Solo tackles are made without help.',
    'Field goal %': 'Field goals made divided by field goals attempted.',
    'Longest': 'Longest kick of the season.',
    'Extra points': 'Point-after kicks made.',
    'Kicking points': 'Points from field goals (3 each) and extra points (1 each).',
    'Yards / punt': 'Gross punting average: punt yards divided by punts.',
    'Inside 20': 'Punts downed or fair-caught inside the opponent’s 20-yard line.',
    'Touchbacks': 'Punts that reach the end zone and come out to the 25. Fewer is better.',
    'Transfer': 'Each move through the transfer portal, with the season and the player’s star rating as a transfer. “In portal” marks an entry with no destination yet.',
    'Awards': 'National awards won. The Heisman Trophy is shown on its own at the top of the header.',
}
_GLOSS_FOR_LABEL = {
    'EPA / Play': 'EPA / play', 'Pass EPA / Play': 'Pass and rush EPA / play', 'Rush EPA / Play': 'Pass and rush EPA / play',
    'Total EPA': 'Total EPA', 'Completion %': 'Completion %', 'Yards / Attempt': 'Yards / attempt',
    'Avg Depth of Target': 'Avg depth of target', 'Air Yards Share': 'Air yards share', 'Deep Attempt Rate': 'Deep attempt rate',
    'Yards / Carry': 'Yards / carry', 'Usage Rate': 'Usage rate', 'Success Rate': 'Success rate', 'Line Yards': 'Line yards',
    'Second-Level Yards': 'Second-level yards', 'Open-Field Yards': 'Open-field yards', 'Explosiveness': 'Explosiveness',
    'Stuffed Rate': 'Stuffed rate', 'Yards / Reception': 'Yards / reception', 'Sacks': 'Sacks and TFL',
    'Tackles for Loss': 'Sacks and TFL', 'QB Hurries': 'QB hurries', 'Passes Defended': 'Passes defended',
    'Interceptions': 'Interceptions', 'Tackles': 'Tackles', 'Solo Tackles': 'Tackles', 'Field Goal %': 'Field goal %',
    'Longest': 'Longest', 'Extra Points': 'Extra points', 'Kicking Points': 'Kicking points', 'Yards / Punt': 'Yards / punt',
    'Inside 20': 'Inside 20', 'Touchbacks': 'Touchbacks',
}

_LINE_GLOSSARY = ['Line stats', 'Percentile', 'FBS rank', 'Sack rate allowed', 'Pressure rate allowed',
                  'TFL allowed / game', 'Line yards / carry', 'Stuff rate allowed', 'Power success',
                  'Rush success rate', 'Rush EPA / play', 'Runs by direction']


def _player_glossary(percentile_rows, is_qb, has_usage, has_transfer, has_awards, is_line=False, has_targets=False,
                     career_games=False):
    if is_line:
        terms = _LINE_GLOSSARY + [t for f, t in ((has_transfer, 'Transfer'), (has_awards, 'Awards')) if f]
        return [(t, PLAYER_GLOSSARY[t]) for t in terms]
    terms = ['Percentile', 'Qualified', 'FBS rank'] if percentile_rows else ['FBS rank']
    for r in percentile_rows:
        t = _GLOSS_FOR_LABEL.get(r['label'])
        if t and t not in terms:
            terms.append(t)
    for flag, t in ((career_games, 'Games played'), (career_games and is_qb, 'Games started'),
                    (has_targets, 'Targets'), (is_qb, 'Passer rating'), (has_usage, 'Usage rate'), (has_transfer, 'Transfer'), (has_awards, 'Awards')):
        if flag and t not in terms:
            terms.append(t)
    return [(t, PLAYER_GLOSSARY[t]) for t in terms]


def _player_targets(player_id, season, log_game_ids):
    """Targets from passing_plays: per log game (keyed by the log's own
    game_id) and the season total, which matches the receiving leaderboard's
    TGT. A log game with no play rows is left out, so it reads blank, not 0;
    the total is None when the season has no play rows for him at all.

    One query: the season's targets (idx season,target_id) OR'd with every
    log game (idx game_id), so a game he wasn't thrown to still counts as 0.
    """
    ids = {}
    for gid in log_game_ids:
        try:
            ids[int(gid)] = gid
        except (TypeError, ValueError):
            pass
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT game_id, count(*) FILTER (WHERE target_id = %(pid)s)
              FROM passing_plays
             WHERE game_id = ANY(%(gids)s) OR (season = %(s)s AND target_id = %(pid)s)
             GROUP BY game_id
        """, {'pid': int(player_id), 'gids': list(ids), 's': season})
        rows = cur.fetchall()
    except Exception:
        conn.rollback()
        rows = []
    finally:
        release_db(conn)
    games = {ids[gid]: n for gid, n in rows if gid in ids}
    return {'games': games, 'total': sum(n for _g, n in rows) if rows else None}


def _last_game(game_log):
    """The latest decided game in the log, with the score split into this
    player's team and the opponent. result reads "W 42-26" / "L 41-27": the
    winner's score comes first either way."""
    done = [g for g in (game_log or []) if (g.get('result') or '')[:1] in 'WLT' and g.get('result')]
    if not done:
        return None
    g = done[-1]
    try:
        a, b = (int(x) for x in g['result'][2:].split('-'))
    except ValueError:
        return None
    won = g['result'][0] == 'W'
    return dict(g, us=a if won or g['result'][0] == 'T' else b, them=b if won or g['result'][0] == 'T' else a, won=won)


# ── Last game card ───────────────────────────────────────────────────────────
# The card reads like a slice of the game page — both teams, the score, the
# Savant Forecast verdict — then the player's line and a line of his last five
# games in the position's headline stat. Team colour stays in the logo glows
# and name underlines: the header above already carries the player's colours,
# and a second wash under it would fight it.
_LG_STATS = {
    'qb':  [('Pass yds', 'passingYards', 'lead'), ('C/Att', ('completions', 'passingAttempts'), ''),
            ('TD', 'passingTouchdowns', 'td'), ('INT', 'interceptions', 'int'), ('Rating', 'QBRating', '')],
    'rb':  [('Rush yds', 'rushingYards', 'lead'), ('Carries', 'rushingAttempts', ''),
            ('YPC', 'yardsPerRushAttempt', ''), ('TD', 'rushingTouchdowns', 'td'), ('Rec yds', 'receivingYards', '')],
    'rec': [('Rec yds', 'receivingYards', 'lead'), ('Rec', 'receptions', ''), ('Tgt', 'receivingTargets', ''), ('Avg', 'yardsPerReception', ''),
            ('TD', 'receivingTouchdowns', 'td'), ('Long', 'longReception', '')],
    'dl':  [('Tackles', 'totalTackles', 'lead'), ('Sacks', 'sacks', ''), ('TFL', 'tacklesForLoss', ''),
            ('PD', 'passesDefended', ''), ('FF', 'forcedFumbles', '')],
    'db':  [('Tackles', 'totalTackles', 'lead'), ('INT', 'interceptions', 'td'), ('PD', 'passesDefended', ''),
            ('TFL', 'tacklesForLoss', ''), ('FF', 'forcedFumbles', '')],
    'k':   [('Points', 'totalKickingPoints', 'lead'), ('FG', ('fieldGoalsMade', 'fieldGoalAttempts'), ''),
            ('Long', 'longFieldGoal', ''), ('XP', ('extraPointsMade', 'extraPointAttempts'), '')],
    'p':   [('Punts', 'punts', 'lead'), ('Avg', 'grossAvgPuntYards', ''), ('Long', 'longPunt', ''),
            ('Inside 20', 'puntsInsideTwenty', '')],
    'ol':  [('Sacks allowed', 'sacksAllowed', 'int'), ('Hurries', 'hurriesAllowed', ''),
            ('TFL allowed', 'tflAllowed', ''), ('Rush yds', 'rushingYards', 'lead'), ('Rush att', 'rushingAttempts', '')],
}
_LG_TREND = {'qb': ('passingYards', 'pass yds'), 'rb': ('rushingYards', 'rush yds'),
             'rec': ('receivingYards', 'rec yds'), 'dl': ('totalTackles', 'tackles'),
             'db': ('totalTackles', 'tackles'), 'k': ('totalKickingPoints', 'points'),
             'p': ('grossAvgPuntYards', 'punt avg'), 'ol': ('rushingYards', 'team rush yds')}
_LG_DECIMAL = {'YPC', 'Avg', 'Rating', 'punt avg'}


def _pos_group(pos):
    pos = (pos or '').upper()
    if pos == 'QB': return 'qb'
    if pos in ('RB', 'HB', 'FB'): return 'rb'
    if pos in ('WR', 'TE'): return 'rec'
    if pos in ('DE', 'DT', 'NT', 'DL', 'EDGE', 'LB', 'ILB', 'OLB', 'MLB'): return 'dl'
    if pos in ('CB', 'S', 'SS', 'FS', 'SAF', 'DB'): return 'db'
    if pos in ('PK', 'K'): return 'k'
    if pos == 'P': return 'p'
    if pos in OL_POSITIONS: return 'ol'
    return None


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _smooth_path(pts):
    """Catmull-Rom through (x, y) points as cubic Béziers."""
    if len(pts) < 2:
        return ''
    d = f'M{pts[0][0]:.2f} {pts[0][1]:.2f}'
    for i in range(len(pts) - 1):
        p0 = pts[i - 1] if i else pts[i]
        p1, p2 = pts[i], pts[i + 1]
        p3 = pts[i + 2] if i + 2 < len(pts) else p2
        c1 = (p1[0] + (p2[0] - p0[0]) / 6, p1[1] + (p2[1] - p0[1]) / 6)
        c2 = (p2[0] - (p3[0] - p1[0]) / 6, p2[1] - (p3[1] - p1[1]) / 6)
        d += f' C{c1[0]:.2f} {c1[1]:.2f} {c2[0]:.2f} {c2[1]:.2f} {p2[0]:.2f} {p2[1]:.2f}'
    return d


def _last_game_panel(g, game_log, pos, team_abbrevs, team_logo):
    """Everything the last game card draws, or None without a decided game."""
    if not g:
        return None
    grp = _pos_group(pos)
    st = g.get('stats') or {}

    def fmt(label, v):
        return f'{v:.1f}' if label in _LG_DECIMAL else f'{v:.0f}'

    stats = []
    for label, key, kind in _LG_STATS.get(grp, []):
        if isinstance(key, tuple):
            a, b = _num(st.get(key[0])), _num(st.get(key[1]))
            if a is None or b is None:
                continue
            stats.append({'label': label, 'value': f'{a:.0f}/{b:.0f}', 'kind': ''})
            continue
        v = _num(st.get(key))
        if v is None:
            continue
        k = kind if kind == 'lead' or v > 0 else ''
        stats.append({'label': label, 'value': fmt(label, v), 'kind': k})

    # Last five decided games in the headline stat, oldest first, with the
    # player's own average across every game this season as the dashed line.
    trend = None
    key, unit = _LG_TREND.get(grp, (None, None))
    if key:
        played = [x for x in (game_log or []) if (x.get('result') or '')[:1] in 'WLT' and x.get('result')
                  and _num((x.get('stats') or {}).get(key)) is not None]
        last5 = played[-5:]
        if len(last5) >= 2:
            vals = [_num(x['stats'][key]) for x in last5]
            avg = sum(_num(x['stats'][key]) for x in played) / len(played)
            lo, hi = min(vals + [avg]), max(vals + [avg])
            if hi == lo:
                hi = lo + 1
            H, top, bot = 66, 18, 10
            ys = [top + (hi - v) / (hi - lo) * (H - top - bot) for v in vals]
            n = len(vals)
            xs = [50.0] if n == 1 else [4 + i * 92 / (n - 1) for i in range(n)]
            path = _smooth_path(list(zip(xs, ys)))
            trend = {
                'unit': unit, 'height': H,
                'path': path, 'area': f'{path} L{xs[-1]:.2f} {H} L{xs[0]:.2f} {H} Z',
                'avg_y': round(top + (hi - avg) / (hi - lo) * (H - top - bot), 1),
                'avg': f'{avg:.1f}' if unit in _LG_DECIMAL else f'{avg:.0f}',
                'points': [{
                    'x': round(x, 2), 'y': round(y, 1), 'v': fmt(unit, v),
                    'opp': ('@' if gm.get('home_away') == 'away' else '') + (team_abbrevs.get(gm.get('opponent')) or (gm.get('opponent') or '')[:4].upper()),
                    'res': gm['result'][:1], 'current': i == n - 1, 'game_id': gm.get('game_id'),
                } for i, (x, y, v, gm) in enumerate(zip(xs, ys, vals, last5))],
            }

    colors, fc = {}, None
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('SELECT name, color FROM teams WHERE name = ANY(%s)', ([g.get('team'), g.get('opponent')],))
        colors = {n: team_hex(c, '#556070') for n, c in cur.fetchall()}
        if g.get('game_id'):
            fc = get_frozen_forecasts(cur, [g['game_id']]).get(g['game_id'])
    except Exception:
        conn.rollback()
    finally:
        release_db(conn)

    def short(name):
        # A long school name would be clipped beside the score; its
        # abbreviation reads cleaner than "North Dakota S…".
        return (team_abbrevs.get(name) or name) if name and len(name) > 14 else name

    us = {'name': short(g.get('team')), 'logo': team_logo, 'pts': g.get('us'), 'won': g.get('won'),
          'color': colors.get(g.get('team'), '#556070')}
    them = {'name': short(g.get('opponent')), 'logo': g.get('opp_logo'), 'pts': g.get('them'),
            'won': not g.get('won') and (g.get('result') or '')[:1] != 'T',
            'color': colors.get(g.get('opponent'), '#556070')}
    away, home = (us, them) if g.get('home_away') == 'away' else (them, us)
    chip = None
    if fc:
        fav = fc['favorite']
        chip = {'fav': team_abbrevs.get(fav) or fav, 'pct': round(fc['fav_prob'] * 100),
                'hit': fc['correct'], 'upset': fc['is_upset']}
    return {'away': away, 'home': home, 'stats': stats, 'trend': trend, 'forecast': chip,
            'game_id': g.get('game_id'), 'label': g.get('game_label'), 'week': g.get('week')}


# Rates that some pools store as a fraction (0.44) and others as a percent.
_PCT_RATE_KEYS = {'PCT', 'air_share', 'deep_pct', 'overall', 'sr', 'stuff'}

def _fmt_pct_raw(stat_key, v):
    """A percentile row's raw value, formatted for the column beside the bar."""
    try:
        v = float(str(v).rstrip('%'))
    except (TypeError, ValueError):
        return ''
    if stat_key in _PCT_RATE_KEYS:
        return f'{v * 100 if abs(v) <= 1 else v:.1f}%'
    if stat_key.startswith('avg_ppa'):
        return f'{v:+.3f}'.replace('+', '')
    if stat_key in ('total_ppa',):
        return f'{v:.1f}'
    if stat_key in ('expl',):
        return f'{v:.2f}'
    if stat_key in ('YPA', 'YPC', 'YPR', 'YPP', 'adot', 'line_yds', 'sec_yds', 'open_yds'):
        return f'{v:.1f}'
    if v == int(v):
        return f'{int(v):,}'
    return f'{v:.1f}'


def _build_percentiles(cursor, player_id, pos, season=CURRENT_SEASON):
    """Assemble the player-page percentile rankings for one player.

    Returns (national_ranks, percentile_rows, group_name, peer_count):
      • national_ranks — {rank_key: national rank} for the season-stat cards.
      • percentile_rows — ordered [{'label', 'pct'}] for the percentile bars,
        advanced-first, only metrics the player actually qualifies for.
      • group_name — e.g. 'QB', 'WR', 'DL' (for the "vs FBS <group>s" header).
      • peer_count — size of the qualified peer pool.

    Every group is handled (offense and defense). Counting stats are zero-filled
    across the qualified pool so a player with none of a stat (a DL with no
    sacks) ranks at the bottom of qualified peers rather than dropping out of the
    pool — which would overstate everyone who recorded one. EPA and usage are not
    zero-filled: absence there means the player is outside that data, not a zero.
    """
    qgroup = POS_GROUP_MAP.get(pos)
    mgroup = METRIC_GROUP.get(qgroup) if qgroup else None
    if not mgroup:
        return {}, [], None, 0

    gp = _GROUP_POSITIONS[qgroup]
    specs = PERCENTILE_METRICS[mgroup]
    rank_specs = _RANK_SPECS.get(mgroup, [])
    needed = {s for _, s, _, _ in specs} | {s for _, s, _, _ in rank_specs}

    # Qualify against the group's primary counting stat (playing-time proxy).
    primary_cat = _PRIMARY_CATEGORY[qgroup]
    qstat, qmin = _qual_threshold(qgroup, primary_cat, season)
    primary_raw = _fetch_stats_pool(cursor, primary_cat, gp, season)
    qualified = {pid for pid, d in primary_raw.items() if (d.get(qstat) or 0) >= qmin}

    # Build each referenced source, restricted to the qualified peer set.
    # (pool, fill): fill=True zero-fills a missing stat to 0 before ranking.
    sources = {}
    for src in needed:
        if src in ('passing', 'rushing', 'receiving', 'defensive',
                   'kicking', 'punting'):
            raw = primary_raw if src == primary_cat else _fetch_stats_pool(cursor, src, gp, season)
            sources[src] = ({pid: raw.get(pid, {}) for pid in qualified}, True)
        elif src == 'ppa':
            raw = _fetch_ppa_pool(cursor, gp, season)
            sources['ppa'] = ({pid: raw[pid] for pid in qualified if pid in raw}, False)
        elif src == 'usage':
            raw = _fetch_usage_pool(cursor, gp, season)
            sources['usage'] = ({pid: raw[pid] for pid in qualified if pid in raw}, False)
        elif src == 'air':
            # passing_plays.passer_id is an INTEGER; every stat pool here keys on
            # the TEXT player_id. Without str() every lookup misses and the block
            # silently renders nothing — the same shape of bug as the conference
            # string that once let eight FCS teams into the FBS leaders.
            raw = get_season_passer_metrics(season)
            sources['air'] = ({str(pid): d for pid, d in raw.items()
                               if str(pid) in qualified}, False)
        elif src == 'rush':
            # Same INTEGER-vs-TEXT player_id trap as 'air' above: without str()
            # every lookup misses and the rushing bars silently vanish.
            raw = get_season_rusher_metrics(season)
            sources['rush'] = ({str(pid): d for pid, d in raw.items()
                                if str(pid) in qualified}, False)
        elif src == 'ints':
            raw = _fetch_stats_pool(cursor, 'interceptions', gp, season)
            sources['ints'] = ({pid: {'INT': (raw.get(pid, {}).get('INT') or 0)}
                                for pid in qualified}, False)

    def rank_one(src, stat_key, hb):
        entry = sources.get(src)
        if not entry:
            return None, None, 0
        pool, fill = entry
        if fill:
            pool = {pid: {stat_key: (d.get(stat_key) or 0)} for pid, d in pool.items()}
        return _rank_pct(player_id, pool, stat_key, hb)

    national = {}
    for key, src, stat_key, hb in rank_specs:
        entry = sources.get(src)
        pool = None
        r, _, _ = rank_one(src, stat_key, hb)
        if r is not None:
            national[key] = r
            # A shared rank says so: "1st" in interceptions thrown, held by
            # every passer with none, is a tie, not a distinction.
            if pool is None and entry:
                pool = {pid: {stat_key: (d.get(stat_key) or 0) if entry[1] else d.get(stat_key)}
                        for pid, d in entry[0].items()}
            mine = (pool or {}).get(str(player_id), {}).get(stat_key)
            if mine is not None and sum(1 for d in pool.values() if d.get(stat_key) == mine) > 1:
                national.setdefault('_tied', set()).add(key)

    def raw_of(src, stat_key):
        entry = sources.get(src)
        v = (entry[0].get(str(player_id)) or {}).get(stat_key) if entry else None
        return 0 if (v is None and entry and entry[1]) else v

    rows, peer = [], 0
    for label, src, stat_key, hb in specs:
        _, p, n = rank_one(src, stat_key, hb)
        if p is not None:
            # The value being ranked, printed beside its bar: taken from the
            # same pool the percentile came from, so the two always agree.
            raw = _fmt_pct_raw(stat_key, raw_of(src, stat_key))
            # n travels with the row. Rows are NOT all ranked against the same
            # pool: a metric is dropped for any peer whose value is None, so in
            # week 1 of 2026 the counting stats ranked against 40 qualified QBs
            # while the air-yard rows ranked against the 12 whose season is
            # measured enough to have one. The page has to be able to say so.
            rows.append({'label': label, 'pct': p, 'n': n, 'raw': raw})
            peer = max(peer, n)

    return national, rows, qgroup, peer


def get_rivalry(cursor, team1, team2):
    cursor.execute(
        'SELECT rivalry_name FROM rivalries WHERE team1=%s AND team2=%s LIMIT 1',
        (team1, team2)
    )
    row = cursor.fetchone()
    return row[0] if row else None

def get_rivalry_map(cursor):
    """One query for the whole rivalries table, looked up in Python afterward.
    Avoids the N+1 pattern of calling get_rivalry() once per game in a loop
    (used by the home page's game list and a team's full schedule)."""
    hit = data_cache.get('rivalry_map')
    if hit is None:
        cursor.execute('SELECT team1, team2, rivalry_name FROM rivalries')
        hit = {(t1, t2): name for t1, t2, name in cursor.fetchall()}
        data_cache.set('rivalry_map', hit)
    return dict(hit)

def _forecast_track():
    """(favourite's probability, favourite won) for every graded FBS-vs-FBS
    forecast — the record the game page's "How sure is it?" panel reads.
    FBS-vs-FCS rows carry no breakdown (contrib IS NULL) and are left out, as
    on /savant-forecast. Cached an hour; grading only happens weekly."""
    hit = data_cache.get('fc_track')
    if hit is None:
        conn = get_db()
        try:
            cur = conn.cursor()
            cur.execute('SELECT home_prob, home_won FROM game_predictions '
                        'WHERE scored = 1 AND contrib IS NOT NULL AND home_prob IS NOT NULL')
            hit = [(max(p, 1 - p), int((p >= 0.5) == (w == 1))) for p, w in cur.fetchall()]
        except Exception:
            conn.rollback()
            hit = []
        finally:
            release_db(conn)
        data_cache.set('fc_track', hit, timeout=3600)
    return hit


def forecast_trust(fav_prob):
    """How often favourites have won at each confidence level, and within five
    points of this forecast. None until enough forecasts are graded to say."""
    track = _forecast_track()
    if fav_prob is None or len(track) < 100:
        return None
    buckets = []
    for lo in (0.5, 0.6, 0.7, 0.8, 0.9):
        hi = lo + 0.1 if lo < 0.9 else 1.01
        b = [t for t in track if lo <= t[0] < hi]
        if b:
            buckets.append({'label': '90%+' if lo == 0.9 else f'{lo * 100:.0f}–{hi * 100:.0f}%',
                            'pred': sum(t[0] for t in b) / len(b) * 100,
                            'won': sum(t[1] for t in b) / len(b) * 100,
                            'n': len(b), 'here': lo <= fav_prob < hi})
    near = [t for t in track if abs(t[0] - fav_prob) <= 0.05]
    return {'n': len(track), 'buckets': buckets,
            'near_n': len(near), 'near_won': sum(t[1] for t in near)}


# A miss only counts as an upset when the loser was a real favourite. The
# 50-60% calibration bucket is a coin flip (2026: right 52% of the time), so a
# 51% favourite losing is a miss, not an upset badge.
UPSET_MIN_FAV = 0.60


def get_frozen_forecasts(cursor, game_ids):
    """Frozen pre-kickoff Savant Forecast + graded outcome for completed games
    that carry a scored prediction — the SAME rows the upset badge and accuracy
    tracker read (scored=1, never rewritten by pipeline/predict_games.py), so a completed
    game's displayed forecast never changes after the fact.

    Returns {game_id: {home_prob, favorite, fav_prob, margin, correct,
    is_upset}}. Games without a stored prediction (pre-Forecast seasons, FCS
    matchups) are simply absent — callers render nothing for them."""
    if not game_ids:
        return {}
    try:
        cursor.execute('''
            SELECT game_id, home_team, away_team, home_prob, predicted_margin,
                   correct, contrib
            FROM game_predictions WHERE game_id = ANY(%s) AND scored = 1
        ''', (list(game_ids),))
    except Exception:
        cursor.connection.rollback()   # game_predictions absent on a fresh DB
        return {}
    out = {}
    for gid, home, away, prob, margin, correct, contrib in cursor.fetchall():
        if prob is None:
            continue
        home_fav = prob >= 0.5
        out[gid] = {
            'home_prob': prob,
            'favorite': home if home_fav else away,
            'fav_prob': prob if home_fav else 1 - prob,
            'margin': margin,
            'correct': bool(correct),
            'is_upset': not correct and max(prob, 1 - prob) >= UPSET_MIN_FAV,
            # Per-feature breakdown stored with the prediction (JSONB, so it
            # arrives already decoded); labelled here at render time. Absent on
            # FBS-vs-FCS rows and on any row written before the column existed
            # — the page renders no breakdown for those rather than a stub.
            'contrib': describe_contrib(contrib) or None,
        }
    return out


# A postseason game the CFP owns, by its notes — the same test /bracket uses.
# ponytail: 2016's semifinals carry no notes, so they land with the bowls;
# /bracket recovers them from seeds if that ever matters here.
_CFP_SQL = ("(COALESCE(g.notes, '') ILIKE '%%college football playoff%%'"
            " OR COALESCE(g.notes, '') ILIKE '%%cfp%%')")


def get_game_label(notes):
    if not notes: return 'Bowl Games'
    if 'National Championship' in notes: return 'National Championship'
    if 'Semifinal' in notes: return 'Semifinal'
    if 'Quarterfinal' in notes: return 'Quarterfinal'
    if 'First Round' in notes: return 'First Round'
    if 'Conference Championship' in notes: return 'Conference Championships'
    return 'Bowl Games'

# Lineup position groups. OL excludes NT (a defensive nose tackle).
_LINEUP_OL    = {'OL','OT','OG','G','C','LT','LG','RG','RT'}
_LINEUP_SKILL = {'QB','RB','HB','FB','WR','TE','ATH','APB'}

# Production groups for the starter blend: whose snaps compete with whose.
_PROD_GROUP = {
    'QB': 'QB',
    'RB': 'RB', 'HB': 'RB', 'FB': 'RB', 'APB': 'RB',
    'WR': 'WR', 'ATH': 'WR', 'TE': 'TE',
    'DL': 'DL', 'DE': 'DL', 'DT': 'DL', 'NT': 'DL', 'EDGE': 'DL',
    'LB': 'LB', 'ILB': 'LB', 'OLB': 'LB', 'MLB': 'LB',
    'CB': 'DB', 'DB': 'DB', 'S': 'DB', 'SS': 'DB', 'FS': 'DB', 'SAF': 'DB',
}


def _starter_stats(cursor, ids, season):
    """{player_id: {'category.STAT': value}} for one season, keyed on player_id
    so a transfer carries his production with him."""
    out = {}
    if not ids:
        return out
    cursor.execute(
        "SELECT player_id, category, stat_type, MAX(CAST(stat AS REAL)) "
        "FROM player_stats "
        "WHERE player_id = ANY(%s) AND season = %s "
        "  AND category IN ('passing','rushing','receiving','defensive','interceptions') "
        "GROUP BY player_id, category, stat_type",
        (ids, season))
    for pid, cat, st, val in cursor.fetchall():
        out.setdefault(str(pid), {})[f'{cat}.{st}'] = val or 0
    return out


def _production_volume(s, group):
    """How much a player actually played, in his group's own currency."""
    if not s or not group:
        return 0.0
    g = lambda k: float(s.get(k, 0) or 0)
    if group == 'QB':
        return g('passing.ATT')
    if group == 'RB':
        return g('rushing.CAR') + 0.5 * g('receiving.REC')
    if group in ('WR', 'TE'):
        return g('receiving.REC') + g('receiving.YDS') / 15.0
    return (g('defensive.TOT') + 2 * g('defensive.SACKS') + 1.5 * g('defensive.TFL')
            + 1.5 * g('defensive.PD') + 3 * g('interceptions.INT') + 0.5 * g('defensive.QB HUR'))


def compute_starter_scores(cursor, roster, use_ea=True, prod_season=None, weight=0.0, stats=None):
    """Return {player_id(str): score} used to pick lineup starters.

    Two signals, blended:

      • Talent: the EA Sports College Football 27 overall rating
        (pipeline/fetch_ea_ratings.py). Internal-only, never shown in the UI.
      • Who is actually playing: each player's share of his position group's
        production in `prod_season` (pass attempts for quarterbacks, carries
        plus catches for backs, catches and yards for receivers and tight ends,
        weighted tackles and splash plays for defenders), relative to the
        group's leader on the same roster. That share earns up to `weight`
        points on top of the rating.

    project_starters() sets `weight` from games played: in season the share is
    worth up to 30 points once a team has played three games, so the player who
    has taken the snaps starts over a higher-rated backup. In the offseason it
    is last season's share at 8 points, a tiebreak between close ratings rather
    than a verdict.

    Players EA has no rating for are scored from production alone, mapped into
    the rated range so an unrated proven starter still beats a rated backup.
    The offensive line has no individual box score in any source, so linemen
    are ordered by rating, then seniority, and get no production bonus.
    """
    ids = [str(p[4]) for p in roster if p[4] is not None]
    int_ids = [int(p[4]) for p in roster if p[4] is not None]
    if not ids:
        return {}
    if prod_season is None:
        prod_season = CURRENT_SEASON
    if stats is None:
        stats = _starter_stats(cursor, ids, prod_season)

    usage = {}
    cursor.execute('SELECT player_id, overall FROM player_usage WHERE player_id = ANY(%s) AND season=%s',
                   (int_ids, prod_season))
    for pid, overall in cursor.fetchall():
        usage[str(pid)] = float(overall or 0)

    ea = {}
    if use_ea:
        try:
            cursor.execute('SELECT player_id, overall FROM ea_ratings '
                           'WHERE player_id = ANY(%s) AND overall IS NOT NULL', (int_ids,))
            for pid, ovr in cursor.fetchall():
                ea[str(pid)] = float(ovr)
        except Exception:
            cursor.connection.rollback()  # ea_ratings not populated yet

    UNRATED_BASE = 48.0     # OL fallback floor (EA ratings run 47-99)...
    UNRATED_SPREAD = 22.0   # ...OL ordered among themselves by seniority (48-70)
    STARTER_BASE = 50.0     # unrated skill/defense: production maps into the rated range
    STARTER_SLOPE = 48.0
    STARTER_CAP = 88.0
    year_rank = {'4': 4, '3': 3, '2': 2, '1': 1}

    # Each group's production leader on this roster sets that group's scale.
    group_of, volume, group_max = {}, {}, {}
    for p in roster:
        if p[4] is None:
            continue
        pid = str(p[4])
        grp = _PROD_GROUP.get((p[2] or '').upper())
        group_of[pid] = grp
        v = _production_volume(stats.get(pid), grp)
        volume[pid] = v
        if grp:
            group_max[grp] = max(group_max.get(grp, 0.0), v)

    def _quality(p, pid, pos):
        if pos in _LINEUP_OL:
            return min(1.0, year_rank.get(str(p[8]), 0) / 4.0)
        s = stats.get(pid, {})
        if pos in _LINEUP_SKILL:
            yds = sum(float(s.get(k, 0) or 0) for k in ('passing.YDS', 'rushing.YDS', 'receiving.YDS'))
            return min(1.0, usage.get(pid, 0.0) + min(yds, 4000.0) / 4000.0 * 0.15)
        v = _production_volume(s, 'DL')   # the defensive formula, whatever the group
        return v / (v + 35.0)

    scores = {}
    for p in roster:
        if p[4] is None:
            continue
        pid = str(p[4])
        pos = (p[2] or '').upper()
        jersey = int(p[3]) if str(p[3]).isdigit() else 99
        q = max(0.0, min(1.0, _quality(p, pid, pos)))
        ovr = ea.get(pid)
        if ovr is not None:
            base = ovr
            if pos in _LINEUP_OL:
                base += q * 0.5                        # seniority only breaks rating ties
        elif pos in _LINEUP_OL:
            base = UNRATED_BASE + UNRATED_SPREAD * q
        else:
            base = min(STARTER_CAP, STARTER_BASE + STARTER_SLOPE * q)
        grp = group_of.get(pid)
        if grp and pos not in _LINEUP_OL and group_max.get(grp):
            base += weight * (volume[pid] / group_max[grp])
        scores[pid] = base + (99 - min(jersey, 99)) * 1e-4  # deterministic final tiebreak
    return scores


_CLASS_LABEL = {'1': 'Fr', '2': 'So', '3': 'Jr', '4': 'Sr'}


def _starter_line(slot, s):
    """The one stat that says what a starter has done this season, or ''."""
    s = s or {}
    n = lambda k: float(s.get(k, 0) or 0)
    i = lambda k: int(round(n(k)))
    pos = slot.rstrip('123')
    if pos == 'QB' and n('passing.ATT'):
        return f"{i('passing.YDS'):,} yds · {i('passing.TD')} TD"
    if pos == 'RB' and n('rushing.CAR'):
        return f"{i('rushing.CAR')} car · {i('rushing.YDS'):,} yds"
    if pos in ('WR', 'TE') and n('receiving.REC'):
        return f"{i('receiving.REC')} rec · {i('receiving.YDS'):,} yds"
    if pos in ('DE', 'DT', 'LB', 'CB', 'S'):
        tot, sacks = n('defensive.TOT'), n('defensive.SACKS')
        ints, tfl = n('interceptions.INT'), n('defensive.TFL')
        if not (tot or sacks or ints):
            return ''
        if sacks:
            extra = f"{sacks:g} sk"
        elif ints:
            extra = f"{int(ints)} INT"
        elif tfl:
            extra = f"{tfl:g} TFL"
        else:
            extra = ''
        return f"{int(tot)} tkl" + (f" · {extra}" if extra else '')
    return ''


def _starter_cmp(slot, s):
    """Head-to-head stat lines for a starter's position, in a fixed order so two
    players at the same slot line up label for label. Each entry is
    {'k': label, 'v': number or None, 'd': display, 'lower': lower is better}."""
    s = s or {}
    n = lambda k: float(s.get(k, 0) or 0)
    pos = slot.rstrip('123')

    def whole(k, label, lower=False):
        v = n(k)
        return {'k': label, 'v': v, 'd': f"{int(round(v)):,}", 'lower': lower}

    def frac(k, label):
        v = n(k)
        return {'k': label, 'v': v, 'd': f"{v:g}", 'lower': False}

    def ratio(num, den, label, scale=1.0, suffix=''):
        d = n(den)
        if not d:
            return {'k': label, 'v': None, 'd': '—', 'lower': False}
        v = n(num) / d * scale
        return {'k': label, 'v': v, 'd': f"{v:.1f}{suffix}", 'lower': False}

    if pos == 'QB':
        return [whole('passing.YDS', 'Pass yards'), whole('passing.TD', 'Pass TD'),
                whole('passing.INT', 'Interceptions', lower=True),
                ratio('passing.COMPLETIONS', 'passing.ATT', 'Completion %', 100.0, '%')]
    if pos == 'RB':
        return [whole('rushing.CAR', 'Carries'), whole('rushing.YDS', 'Rush yards'),
                ratio('rushing.YDS', 'rushing.CAR', 'Yards / carry'), whole('rushing.TD', 'Rush TD')]
    if pos in ('WR', 'TE'):
        return [whole('receiving.REC', 'Receptions'), whole('receiving.YDS', 'Receiving yards'),
                ratio('receiving.YDS', 'receiving.REC', 'Yards / catch'), whole('receiving.TD', 'Receiving TD')]
    if pos in ('DE', 'DT'):
        return [whole('defensive.TOT', 'Tackles'), frac('defensive.TFL', 'Tackles for loss'),
                frac('defensive.SACKS', 'Sacks'), whole('defensive.QB HUR', 'QB hurries')]
    if pos == 'LB':
        return [whole('defensive.TOT', 'Tackles'), frac('defensive.TFL', 'Tackles for loss'),
                frac('defensive.SACKS', 'Sacks'), whole('defensive.PD', 'Passes defended')]
    if pos in ('CB', 'S'):
        return [whole('defensive.TOT', 'Tackles'), whole('defensive.PD', 'Passes defended'),
                whole('interceptions.INT', 'Interceptions'), frac('defensive.TFL', 'Tackles for loss')]
    return []


def project_starters(cursor, team_name, roster):
    """Projected starting lineup plus what it was based on.

    Returns (lineup, meta) where meta = {'season': production season,
    'games': games the team has completed this season}. Each lineup player
    carries `line` (a season stat line) and `year` (class, e.g. 'RS Jr').
    """
    if not roster:
        return {}, {}
    cursor.execute(
        "SELECT COUNT(*) FROM games "
        "WHERE season = %s AND completed = 1 AND (home_team = %s OR away_team = %s)",
        (UPCOMING_SEASON, team_name, team_name))
    games = cursor.fetchone()[0] or 0
    prod_season = UPCOMING_SEASON if games else UPCOMING_SEASON - 1
    weight = 8.0 + 22.0 * min(1.0, games / 3.0) if games else 8.0

    ids = [str(p[4]) for p in roster if p[4] is not None]
    stats = _starter_stats(cursor, ids, prod_season)
    scores = compute_starter_scores(cursor, roster, prod_season=prod_season, weight=weight, stats=stats)

    ea_pos = {}
    int_ids = [int(p[4]) for p in roster if p[4] is not None]
    if int_ids:
        try:
            cursor.execute('SELECT player_id, position FROM ea_ratings '
                           'WHERE player_id = ANY(%s) AND position IS NOT NULL', (int_ids,))
            ea_pos = {str(pid): pos.upper() for pid, pos in cursor.fetchall()}
        except Exception:
            cursor.connection.rollback()  # ea_ratings not populated yet
    lineup = build_lineup(roster, scores, ea_pos)

    years = {}
    for p in roster:
        if p[4] is None or len(p) < 9:
            continue
        label = _CLASS_LABEL.get(str(p[8]), '')
        if label and len(p) > 9 and p[9]:
            label = 'RS ' + label
        years[str(p[4])] = label
    for slot, pl in lineup.items():
        pl['line'] = _starter_line(slot, stats.get(str(pl['idx'])))
        pl['cmp'] = _starter_cmp(slot, stats.get(str(pl['idx'])))
        pl['year'] = years.get(str(pl['idx']), '')
    return lineup, {'season': prod_season, 'games': games}


@cache.memoize(timeout=21600)
def _game_starters(team, season):
    """Projected starting lineup for one side of an upcoming game.

    Same projection as the team page's Starters tab (project_starters: talent
    grades blended with the season's production), so the game preview and the
    team page never disagree about who starts. {} when the team has no roster
    for the season (e.g. an FCS opponent).
    """
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT p.first_name, p.last_name, r.position, r.jersey, p.id, p.headshot, "
            "       r.height, r.weight, r.class_year, COALESCE(r.redshirt, p.redshirt, 0) "
            "FROM rosters r JOIN players p ON p.id = r.player_id "
            "WHERE r.team = %s AND r.season = %s",
            (team, season))
        roster = cur.fetchall()
        if not roster:
            return {}
        lineup, _meta = project_starters(cur, team, roster)
        return lineup
    except Exception:
        conn.rollback()
        return {}
    finally:
        release_db(conn)


def build_lineup(roster, starter_scores=None, ea_pos=None):
    """Slot the highest-scoring available player into each formation spot.
    `starter_scores` comes from compute_starter_scores(); absent, everyone
    scores 0 and slots fall back to roster order.

    `ea_pos` maps player_id(str) -> the player's specific EA Sports position
    (LT/LG/C/RG/RT, LE/RE/DT, MLB/LOLB/ROLB, CB/FS/SS, HB, …). When present it
    is preferred over the coarser roster position so, e.g., a rated left tackle
    lands at LT rather than being poured into the first open interior slot."""
    if starter_scores is None:
        starter_scores = {}
    ea_pos = ea_pos or {}

    # Each slot has its exact EA position(s) as PRIMARY, then broader fallbacks
    # for rosters/players without a specific EA position. Two-phase fill below
    # means a player only cross-fills another spot once every dedicated player
    # has claimed his own — so a left tackle is never grabbed to play center.
    slot_primary = {
        'QB': ['QB'], 'RB': ['HB','RB','FB','APB','ATH'],
        'WR1': ['WR'], 'WR2': ['WR'], 'WR3': ['WR'], 'TE': ['TE'],
        'LT': ['LT'], 'LG': ['LG'], 'C': ['C'], 'RG': ['RG'], 'RT': ['RT'],
        'DE1': ['LE','DE','EDGE'], 'DE2': ['RE','DE','EDGE'],
        'DT1': ['DT','NT'], 'DT2': ['DT','NT'],
        'LB1': ['MLB','ILB'], 'LB2': ['LOLB','OLB','LB'], 'LB3': ['ROLB','OLB','LB'],
        'CB1': ['CB'], 'CB2': ['CB'],
        'S1': ['FS','S','SAF'], 'S2': ['SS','S','SAF'],
    }
    slot_fallback = {
        'QB': [], 'RB': [], 'WR1': ['ATH'], 'WR2': ['ATH'], 'WR3': ['ATH'], 'TE': [],
        'LT': ['OT','OL','OG','G','RT','LG','RG','C'],
        'LG': ['OG','G','OL','OT','RG','C','LT','RT'],
        'C':  ['OL','OG','G','LG','RG','LT','RT','OT'],
        'RG': ['OG','G','OL','OT','LG','C','RT','LT'],
        'RT': ['OT','OL','OG','G','LT','RG','LG','C'],
        'DE1': ['DL','RE','DT'], 'DE2': ['DL','LE','DT'],
        'DT1': ['DL','DE','EDGE'], 'DT2': ['DL','DE','EDGE'],
        'LB1': ['LB','OLB','LOLB','ROLB'], 'LB2': ['ILB','MLB','ROLB'], 'LB3': ['ILB','MLB','LOLB'],
        'CB1': ['DB','FS','SS','S'], 'CB2': ['DB','SS','FS','S'],
        'S1': ['DB','SS','CB'], 'S2': ['DB','FS','CB'],
    }

    # Pool players by EFFECTIVE position: the specific EA position when known,
    # otherwise the roster position.
    pos_pool = {}
    for player in roster:
        first, last, pos, jersey, pid, headshot = player[0], player[1], player[2], player[3], player[4], player[5]
        if not pos: continue
        eff = (ea_pos.get(str(pid)) or pos).upper()
        pos_pool.setdefault(eff, []).append({
            'idx': pid, 'name': last, 'first': first, 'jersey': jersey or '',
            'pos': pos, 'headshot': headshot, 'score': starter_scores.get(str(pid), 0)})
    for pool in pos_pool.values():
        pool.sort(key=lambda x: x['score'], reverse=True)

    fill_order = ['QB','RB','WR1','WR2','WR3','TE','LT','LG','C','RG','RT',
                  'DE1','DE2','DT1','DT2','LB1','LB2','LB3','CB1','CB2','S1','S2']
    lineup, used = {}, set()

    def _try_fill(slot, pos_types):
        for pos_type in pos_types:
            for player in pos_pool.get(pos_type, []):
                if player['idx'] not in used:
                    lineup[slot] = player
                    used.add(player['idx'])
                    return True
        return False

    # Phase 1: every slot claims a player at its exact position first.
    for slot in fill_order:
        _try_fill(slot, slot_primary[slot])
    # Phase 2: fill anything still open from the broader fallback pools.
    for slot in fill_order:
        if slot not in lineup:
            _try_fill(slot, slot_primary[slot] + slot_fallback[slot])
    return lineup

def pivot_stats(raw_stats):
    result = {}
    for player_name, category, stat_type, stat in raw_stats:
        if category not in result: result[category] = {}
        if player_name not in result[category]: result[category][player_name] = {}
        result[category][player_name][stat_type] = stat
    return result

def compute_percentiles(all_teams_stats, team_name):
    """For each metric, compute what percentile this team falls in across all FBS teams."""
    
    # Metrics where HIGHER = better (offense)
    higher_better = [
        'off_ppa', 'off_success_rate', 'off_explosiveness', 'off_power_success',
        'off_line_yards', 'off_second_level_yards', 'off_open_field_yards',
        'off_rush_ppa', 'off_pass_ppa', 'off_rush_sr', 'off_pass_sr',
        'off_rush_exp', 'off_pass_exp',
    ]
    # Offense where LOWER = better
    lower_better_off = ['off_stuff_rate']

    # Defense where LOWER = better (opponent getting less = good)
    lower_better_def = [
        'def_ppa', 'def_success_rate', 'def_explosiveness', 'def_power_success',
        'def_line_yards', 'def_second_level_yards', 'def_open_field_yards',
        'def_rush_ppa', 'def_pass_ppa', 'def_rush_sr', 'def_pass_sr',
        'def_rush_exp', 'def_pass_exp',
    ]
    # Defense where HIGHER = better
    higher_better_def = ['def_stuff_rate']

    # Column index map matching team_stats table
    col_map = {
        'off_ppa': 3, 'off_success_rate': 5, 'off_explosiveness': 6,
        'off_power_success': 7, 'off_stuff_rate': 8, 'off_line_yards': 9,
        'off_open_field_yards': 10, 'off_second_level_yards': 11,
        'off_rush_ppa': 12, 'off_pass_ppa': 13, 'off_rush_sr': 14,
        'off_pass_sr': 15, 'off_rush_exp': 16, 'off_pass_exp': 17,
        'def_ppa': 20, 'def_success_rate': 22, 'def_explosiveness': 23,
        'def_power_success': 24, 'def_stuff_rate': 25, 'def_line_yards': 26,
        'def_open_field_yards': 27, 'def_second_level_yards': 28,
        'def_rush_ppa': 29, 'def_pass_ppa': 30, 'def_rush_sr': 31,
        'def_pass_sr': 32, 'def_rush_exp': 33, 'def_pass_exp': 34,
    }

    # Find this team's row
    team_row = next((r for r in all_teams_stats if r[0] == team_name), None)
    if not team_row:
        return {}

    percentiles = {}
    all_metrics = higher_better + lower_better_off + lower_better_def + higher_better_def

    for metric in all_metrics:
        idx = col_map[metric]
        team_val = team_row[idx]
        if team_val is None:
            percentiles[metric] = None
            continue

        # Get all non-null values for this metric
        all_vals = [r[idx] for r in all_teams_stats if r[idx] is not None]
        if not all_vals:
            percentiles[metric] = None
            continue

        # Count how many teams this team beats
        if metric in higher_better or metric in higher_better_def:
            rank = sum(1 for v in all_vals if v < team_val)
        else:  # lower is better
            rank = sum(1 for v in all_vals if v > team_val)

        pct = round((rank / len(all_vals)) * 100)
        # Clamp to 1-99
        pct = max(1, min(99, pct))
        percentiles[metric] = pct

    return percentiles

def compute_havoc_field_pos_percentiles(all_teams_advanced, team_name):
    """Percentiles for havoc rate and starting field position, from team_advanced.
    Keyed by dict (column name -> value) rather than positional index, unlike
    compute_percentiles() above, since these rows come from a plain SELECT *.

    field_pos_avg_start is stored as yards-to-go (100 - yard line), not the yard
    line itself — values cluster ~64-75. So for the offense, LOWER is better
    (fewer yards to travel); for the defense (opponent's yards-to-go against
    this team), HIGHER is better (pinning opponents back further)."""
    higher_better = ['def_havoc_total', 'def_havoc_front7', 'def_havoc_db', 'def_field_pos_avg_start']
    lower_better = ['off_field_pos_avg_start']

    team_row = all_teams_advanced.get(team_name)
    if not team_row:
        return {}

    percentiles = {}
    for metric in higher_better + lower_better:
        team_val = team_row.get(metric)
        if team_val is None:
            percentiles[metric] = None
            continue
        all_vals = [row[metric] for row in all_teams_advanced.values() if row.get(metric) is not None]
        if not all_vals:
            percentiles[metric] = None
            continue
        if metric in higher_better:
            rank = sum(1 for v in all_vals if v < team_val)
        else:
            rank = sum(1 for v in all_vals if v > team_val)
        pct = round((rank / len(all_vals)) * 100)
        percentiles[metric] = max(1, min(99, pct))

    return percentiles


@data_cache.memoize(timeout=21600)
def _team_sheet_field(season):
    """Every FBS team's value on every Team Stats row for a season (lib/team_sheet).
    Ranking one team needs the whole field, so it is gathered once per season."""
    conn = get_db()
    try:
        return team_sheet.field(conn.cursor(), season)
    finally:
        release_db(conn)


@data_cache.memoize(timeout=21600)
def _team_percentiles_all(season):
    """Every team's merged advanced-stat percentiles for a season: the
    team_stats-based metrics (compute_percentiles) plus the havoc/field-position
    metrics (compute_havoc_field_pos_percentiles), keyed by team name.

    Ranking one team's metrics requires the whole FBS field, so the two
    all-teams SELECTs are done once here and every team's percentiles derived
    from them — far cheaper than the team route re-fetching the field on each
    request. Precomputed weekly into pool_store (key `teampct:{season}`) by
    pipeline/precompute.py; on a miss it computes live and writes back (self-healing)."""
    key = f"teampct:{season}"
    stored = _pool_store_get(key)
    if stored is not None:
        return stored
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('SELECT * FROM team_stats WHERE season=%s', (season,))
        all_teams_stats = cur.fetchall()
        cur.execute('SELECT * FROM team_advanced WHERE season=%s', (season,))
        adv_cols = [d[0] for d in cur.description]
        all_teams_advanced = {row[0]: dict(zip(adv_cols, row)) for row in cur.fetchall()}
    finally:
        release_db(conn)
    result = {}
    for t in {r[0] for r in all_teams_stats} | set(all_teams_advanced):
        pct = compute_percentiles(all_teams_stats, t)
        pct.update(compute_havoc_field_pos_percentiles(all_teams_advanced, t))
        result[t] = pct
    _pool_store_put(key, season, result)
    return result

def sort_players(cat_dict, sort_key, min_val=0):
    players = []
    for name, stats in cat_dict.items():
        val = float(stats.get(sort_key, 0) or 0)
        if val > min_val:
            players.append({'name': name, **stats})
    return sorted(players, key=lambda x: float(x.get(sort_key, 0) or 0), reverse=True)

# Non-FBS conferences excluded from FBS-only pages. Includes the CFBD labels
# used by the FCS opponents added for logo display in tools/fetch_fcs_logos.py —
# notably 'Southern' (SoCon), 'Big South-OVC' and 'UAC', which must be listed
# here so those teams don't leak onto the Teams grid / Rankings / Leaderboards /
# search. 'SIAC' is Division II (Savannah St, a historical FBS opponent) — not
# FCS by name, but non-FBS and excluded on the same basis.

# Programs promoted from FCS to FBS in the 2026 realignment (football-only:
# Sacramento State -> Mid-American, North Dakota State -> Mountain West). CFBD
# still classifies them FCS for 2025 and earlier, so anything that keys off
# CFBD's historical classification — notably fetch_fcs_logos' correction pass —
# must treat these as FBS and NOT reset them to their old FCS conference (that
# reversion is what silently dropped them from the Teams grid + 404'd their team
# pages). Keep in sync with scripts/migrate_conferences_2026.py's NEW_FBS_TEAMS.
FBS_PROMOTED_FROM_FCS = frozenset({'Sacramento State', 'North Dakota State'})
# First season these programs are FBS. Earlier seasons are FCS: they carry
# FCS-era player_stats but ~no games, so per-game stats there are meaningless.
# Their team page only offers seasons from here on, so it never presents FCS
# numbers as FBS. (A historical fact, not a moving target.)
FBS_PROMOTED_START_SEASON = 2026


def _promoted_fbs_exclusion(season, team_col):
    """SQL fragment that keeps the FCS->FBS promoted programs out of FBS-only
    queries (leaderboards, national-rank maps) for seasons BEFORE their FBS
    start. Those seasons hold FCS-era stats with ~no games, which would rank as
    absurd FBS per-game numbers. Returns '' once they're FBS (season >= start),
    so their real 2026+ stats count normally. `team_col` is the team-name column
    in the query (e.g. 'ps.team', 't.name'). Interpolates trusted constants only.
    """
    if season >= FBS_PROMOTED_START_SEASON or not FBS_PROMOTED_FROM_FCS:
        return ''
    names = "','".join(sorted(FBS_PROMOTED_FROM_FCS))
    return f"AND {team_col} NOT IN ('{names}')"


LEADERBOARD_PER_PAGE = 25
LEADERBOARD_PER_PAGE_CHOICES = (25, 50, 100)

# The leaders strip above each board: the stats a reader most often asks
# "who leads?" about, four per category. Direction comes from the lower-better
# sets, so "Fewest penalties" ranks ascending without a special case.
LEADERBOARD_LEADERS = {
    ('player', 'passing'):   [('yds', 'Passing yards'), ('td', 'Touchdowns'), ('rtg', 'Passer rating'), ('ypa', 'Yards / attempt')],
    ('player', 'rushing'):   [('yds', 'Rushing yards'), ('td', 'Touchdowns'), ('ypc', 'Yards / carry'), ('long', 'Longest run')],
    ('player', 'receiving'): [('yds', 'Receiving yards'), ('rec', 'Receptions'), ('td', 'Touchdowns'), ('ypr', 'Yards / catch')],
    ('player', 'defense'):   [('tot', 'Tackles'), ('sacks', 'Sacks'), ('tfl', 'Tackles for loss'), ('int', 'Interceptions')],
    ('player', 'kicking'):   [('fgm', 'Field goals made'), ('fgpct', 'Field goal %'), ('lng', 'Longest field goal'), ('pts', 'Kicking points')],
    ('player', 'punting'):   [('ypp', 'Yards / punt'), ('in20', 'Inside the 20'), ('punts', 'Punts'), ('lng', 'Longest punt')],
    ('team', 'savant'):      [('net_rating', 'Net rating'), ('off_rating', 'Offense'), ('def_rating', 'Defense'), ('sos', 'Toughest schedule')],
    ('team', 'offense'):     [('pts_pg', 'Points / game'), ('yds_pg', 'Yards / game'), ('pass_pg', 'Passing yards / game'), ('rush_pg', 'Rushing yards / game')],
    ('team', 'defense'):     [('opp_pts_pg', 'Points allowed / game'), ('opp_yds_pg', 'Yards allowed / game'), ('opp_pass_pg', 'Pass yards allowed / game'), ('opp_rush_pg', 'Rush yards allowed / game')],
    # The efficiency and advanced views keep the efficiency leaders.
    ('team', 'offense', 'efficiency'): [('off_ppa', 'EPA / play'), ('off_success_rate', 'Success rate'), ('off_explosiveness', 'Explosiveness'), ('off_line_yards', 'Line yards')],
    ('team', 'defense', 'efficiency'): [('def_ppa', 'EPA / play allowed'), ('def_success_rate', 'Success rate allowed'), ('def_explosiveness', 'Explosiveness allowed'), ('def_stuff_rate', 'Stuff rate')],
    ('team', 'sp'):          [('rating', 'SP+ overall'), ('offense_rating', 'SP+ offense'), ('defense_rating', 'SP+ defense'), ('special_teams_rating', 'SP+ special teams')],
    ('team', 'discipline'):  [('tov_margin', 'Turnover margin'), ('takeaways_pg', 'Takeaways / game'), ('pen_pg', 'Fewest penalties'), ('top_pg', 'Time of possession')],
    ('team', 'betting'):     [('ats_pct', 'Cover rate'), ('cover_margin', 'Cover margin'), ('ats_w', 'Covers'), ('ou_over', 'Overs')],
}

# ── Leaderboard column definitions ──────────────────────────────────────────
# Each entry: (key, label, tooltip, sortable, format).
# format drives both cell rendering and value coercion in the template:
#   int, float1, float2, pct1  — plain numeric formatting
#   epa                        — color-coded pill, positive green / negative red
#   epa_inv                    — same pill, colors flipped (negative is good — defense)
#   na                         — column isn't backed by real data; header renders
#                                 greyed out with a "not available" tooltip and every
#                                 cell renders "—". Not sortable, never selected in SQL.
#
# A handful of stats the spec asks for genuinely don't exist in this dataset
# (targets, air yards, YAC/ADOT, snap counts, forced fumbles, defensive
# pass/rush splits, games-played) — those are marked 'na' rather than faked.
# ── Leaderboard heat: percentile within the qualified pool ──────────────────
# Every stat cell is coloured by where it sits in the pool actually on screen,
# not against some absolute scale — the same idea as a Statcast leaderboard,
# where the number's meaning comes from the company it keeps. Percentiles are
# computed over the WHOLE qualified pool before pagination, so page 4 is heated
# against all 300 qualifiers rather than against its own 25 rows.

# Columns where a low number is the good one. Everything else reads high-is-good.
PLAYER_LOWER_BETTER = {'int', 'fum', 'sack_pct'}

# Columns that get no percentile and no tint. Games played is context for
# reading the rest of the row — a denominator, not an achievement — so ranking
# players by it would say something the column doesn't mean.
NO_HEAT_COLUMNS = {'gp'}


def _percentiles(values, lower_better=False):
    """Percentile rank (0-100) for each value, ties sharing a midrank.

    None stays None: a missing stat has no standing, and colouring it would
    invent one. Returns a list parallel to `values`.
    """
    import bisect
    present = sorted(v for v in values if v is not None)
    n = len(present)
    if n < 2:
        return [None] * len(values)
    out = []
    for v in values:
        if v is None:
            out.append(None)
            continue
        below = bisect.bisect_left(present, v)
        equal = bisect.bisect_right(present, v) - below
        pct = (below + equal / 2) / n * 100
        out.append(round(100 - pct if lower_better else pct))
    return out


def _attach_heat(rows, column_defs, lower_better):
    """Give every row a `pctl` map {column key: percentile} and return the pool
    average for each column.

    Deliberately NOT called `pct` — passing rows already carry a `pct` column
    (completion percentage), and the collision silently overwrote it.

    Runs on the full pool, so it must stay linear-ish: one sort per column.
    """
    averages = {}
    if not rows:
        return averages
    for key, _label, _tip, _sortable, fmt in column_defs:
        if fmt == 'na':
            continue
        vals = [r.get(key) for r in rows]
        present = [v for v in vals if v is not None]
        if present:
            # Round the average to the precision the column's own values carry,
            # so the reference line doesn't print +1.752 under a column of
            # one-decimal margins. Rows are already rounded per column upstream.
            dp = 0
            for v in present[:200]:
                d = str(v)
                if '.' in d and 'e' not in d:
                    dp = max(dp, min(len(d.split('.')[1]), 3))
            averages[key] = round(sum(present) / len(present), dp)
        if key in NO_HEAT_COLUMNS:
            # Still averaged — the reference line is useful — but never ranked.
            for r in rows:
                r.setdefault('pctl', {})[key] = None
            continue
        for r, p in zip(rows, _percentiles(vals, key in lower_better)):
            r.setdefault('pctl', {})[key] = p
    return averages


@data_cache.memoize(timeout=21600)
def _games_played_map(season):
    """{player_id: games played} for one season, from the stored game logs.

    player_stats carries no games-played figure — it is season totals only,
    which is why the leaderboards have advertised "Y/G — not available" since
    they were built. player_game_logs holds one entry per game a player
    recorded anything in, so its length IS games played, and json_array_length
    reads that without expanding the array (~0.7s for a live season, 2.4s for a
    finished one). Memoized because every category and page asks for the same
    map.

    A finished season's logs never change, so its map is also persisted in
    pool_store: a restarted worker reads ~50KB instead of re-parsing every log.
    """
    finished = season < CURRENT_SEASON
    key = f'gp:{season}'
    if finished:
        stored = _pool_store_get(key)
        if stored:
            return {int(k): v for k, v in stored.items()}
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT player_id, json_array_length(log::json)
                         FROM player_game_logs
                        WHERE season = %s AND log IS NOT NULL""", (season,))
        out = {pid: n for pid, n in cur.fetchall() if n}
    except Exception:
        conn.rollback()      # table absent, or a row holding invalid JSON
        return {}
    finally:
        release_db(conn)
    if finished and out:
        _pool_store_put(key, season, out)
    return out


def _player_games_played(player_id, season):
    """One player's entry from _games_played_map, read from his own row.

    The player page used to build the whole season's map for this one number:
    a json_array_length over every log in the season, ~2.4s cold, and cold
    again whenever the map was evicted — which under crawler traffic was
    constantly. Same measure, one indexed row."""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT json_array_length(log::json) FROM player_game_logs
                        WHERE player_id = %s AND season = %s AND log IS NOT NULL""",
                    (str(player_id), season))
        row = cur.fetchone()
        return row[0] if row and row[0] else None
    except Exception:
        conn.rollback()
        return None
    finally:
        release_db(conn)


# ── Offensive line ──────────────────────────────────────────────────────────
# No public feed charts an individual lineman: snaps, pressures allowed and
# pancakes are PFF's and the teams' own. What the data does record is the line
# as a unit — what opposing defenses got (sacks, hurries, tackles for loss; see
# pipeline/fetch_line_stats.py) and how the run game fared, including by
# direction. A lineman's page shows his line, labelled as such, and uses his
# spot on it (from the same internal source the Starters tab slots him with —
# never displayed as a rating) to pick out the runs behind his side.
OL_POSITIONS = {'OL', 'OT', 'OG', 'C', 'G', 'T', 'LT', 'LG', 'RG', 'RT', 'IOL', 'OC'}
_OL_SPOT_NAME = {'LT': 'Left tackle', 'LG': 'Left guard', 'C': 'Center',
                 'RG': 'Right guard', 'RT': 'Right tackle'}
_OL_SPOT_SIDE = {'LT': 'left', 'LG': 'left', 'C': 'middle', 'RG': 'right', 'RT': 'right'}

# (key, label, higher is better, format)
LINE_METRICS = [
    ('sack_rate',     'Sack rate allowed',     False, 'pct'),
    ('pressure_rate', 'Pressure rate allowed', False, 'pct'),
    ('tfl_pg',        'TFL allowed / game',    False, '1'),
    ('line_yards',    'Line yards / carry',    True,  '2'),
    ('stuff_rate',    'Stuff rate allowed',    False, 'pct'),
    ('power_success', 'Power success',         True,  'pct'),
    ('rush_sr',       'Rush success rate',     True,  'pct'),
    ('rush_epa',      'Rush EPA / play',       True,  '3'),
]


def _fmt_line(fmt, v):
    if v is None:
        return '—'
    if fmt == 'pct':
        return f'{v * 100:.1f}%'
    return f'{v:.{fmt}f}'


@data_cache.memoize(timeout=21600)
def _line_unit_pool(season):
    """{team: {metric: value}} for every FBS offensive line in a season."""
    fbs = _fbs_team_names(season)
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT team, count(*), sum(pass_att), sum(sacks_allowed), sum(hurries_allowed),
                   sum(tfl_allowed), count(*) FILTER (WHERE hurries_allowed > 0)
              FROM line_game_stats
             WHERE season = %s AND sacks_allowed IS NOT NULL AND pass_att IS NOT NULL
             GROUP BY team""", (season,))
        box = {r[0]: r[1:] for r in cur.fetchall()}
        cur.execute("""
            SELECT team, off_line_yards, off_stuff_rate, off_power_success,
                   off_rushing_success_rate, off_rushing_plays_ppa
              FROM team_stats WHERE season = %s""", (season,))
        run = {r[0]: r[1:] for r in cur.fetchall()}
    except Exception:
        conn.rollback()
        return {}
    finally:
        release_db(conn)
    pool = {}
    for team in fbs:
        b, r = box.get(team), run.get(team)
        if not b and not r:
            continue
        m = {}
        if b:
            games, att, sacks, hurries, tfl, hurry_games = b
            drop = (att or 0) + (sacks or 0)
            m.update(games=games, sacks=sacks, hurries=hurries, tfl=tfl, pass_att=att,
                     sack_rate=(sacks / drop) if drop else None,
                     tfl_pg=(tfl / games) if games and tfl is not None else None)
            # A crew that charts no hurries at all would make a line look
            # spotless; the rate needs hurries in at least half its games.
            m['pressure_rate'] = ((sacks + (hurries or 0)) / drop) if drop and hurry_games * 2 >= games else None
        if r:
            m.update(line_yards=r[0], stuff_rate=r[1], power_success=r[2], rush_sr=r[3], rush_epa=r[4])
        pool[team] = m
    return pool


def _player_line_context(player_id, team, season):
    """Everything a lineman's page shows about his line, or None without data."""
    pool = _line_unit_pool(season)
    unit = pool.get(team)
    if not unit:
        return None
    teams = list(pool)
    pct_rows, ranks = [], {}
    for key, label, higher, fmt in LINE_METRICS:
        vals = [pool[t].get(key) for t in teams]
        mine = unit.get(key)
        if mine is None:
            continue
        pct = _percentiles(vals, lower_better=not higher)[teams.index(team)]
        present = [v for v in vals if v is not None]
        ranks[key] = 1 + sum(1 for v in present if (v > mine if higher else v < mine))
        pct_rows.append({'label': label, 'pct': pct, 'raw': _fmt_line(fmt, mine), 'n': len(present)})

    conn = get_db()
    try:
        cur = conn.cursor()
        spot = None
        try:
            cur.execute('SELECT position FROM ea_ratings WHERE player_id = %s LIMIT 1', (player_id,))
            row = cur.fetchone()
            spot = row[0] if row and row[0] in _OL_SPOT_NAME else None
        except Exception:
            conn.rollback()
        cur.execute("""SELECT directions, success_rate, ypc, line_yards, stuff_rate
                         FROM rushing_team_season WHERE team = %s AND season = %s AND side = 'offense'""",
                    (team, season))
        rrow = cur.fetchone()
        cur.execute("""
            SELECT l.game_id, l.week, l.season_type, l.opponent, l.sacks_allowed, l.hurries_allowed,
                   l.tfl_allowed, l.rush_att, l.rush_yds, l.pass_att,
                   g.home_team, g.home_points, g.away_points, g.notes, t.logo_dark
              FROM line_game_stats l
              JOIN games g ON g.id = l.game_id
              LEFT JOIN teams t ON t.name = l.opponent
             WHERE l.team = %s AND l.season = %s
             ORDER BY g.start_date, g.id""", (team, season))
        games = cur.fetchall()
    except Exception:
        conn.rollback()
        return None
    finally:
        release_db(conn)

    side = _OL_SPOT_SIDE.get(spot)
    directions = []
    if rrow and rrow[0]:
        for d in ('left', 'middle', 'right'):
            x = (rrow[0] or {}).get(d) or {}
            if x.get('carries'):
                directions.append({'dir': d, 'label': d.capitalize(), 'mine': d == side,
                                   'carries': x.get('carries'), 'ypc': x.get('yardsPerCarry'),
                                   'sr': x.get('successRate'), 'line_yards': x.get('lineYards'),
                                   'stuff': x.get('stuffRate')})

    log = []
    for (gid, wk, stype, opp, sk, hu, tfl, ra, ry, pa, home, hp, ap, notes, ologo) in games:
        is_home = home == team
        us, them = (hp, ap) if is_home else (ap, hp)
        result = ''
        if us is not None and them is not None:
            result = f"{'W' if us > them else 'L' if us < them else 'T'} {max(us, them)}-{min(us, them)}"
        post = stype == 'postseason'
        log.append({
            'game_id': gid, 'week': wk, 'game_label': (event_name(notes) or 'Bowl') if post else str(wk),
            'season_type': 'SeasonType.POSTSEASON' if post else 'SeasonType.REGULAR',
            'opponent': opp, 'opp_logo': ologo, 'home_away': 'home' if is_home else 'away',
            'result': result, 'team': team,
            'stats': {'sacksAllowed': sk, 'hurriesAllowed': hu, 'tflAllowed': tfl,
                      'rushingAttempts': ra, 'rushingYards': ry, 'passingAttempts': pa},
        })

    def tile(key, label):
        fmt = next(f for k, _, _, f in LINE_METRICS if k == key)
        return (label, _fmt_line(fmt, unit.get(key)), ranks.get(key)) if unit.get(key) is not None else None

    tiles = [t for t in (tile('sack_rate', 'Sack rate'), tile('pressure_rate', 'Pressure rate'),
                         tile('line_yards', 'Line yds'), tile('stuff_rate', 'Stuff rate'),
                         tile('rush_sr', 'Rush success')) if t]
    return {'team': team, 'unit': unit, 'n_lines': len(pool), 'pct_rows': pct_rows, 'ranks': ranks,
            'tiles': tiles, 'spot': spot, 'spot_name': _OL_SPOT_NAME.get(spot), 'side': side,
            'directions': directions, 'log': log,
            'fmt': {k: _fmt_line(f, unit.get(k)) for k, _, _, f in LINE_METRICS}}


PLAYER_COLUMNS = {
    # Special teams. Both boards are counting stats plus one rate, because that
    # is all this data supports: there is no EPA for a kick here, so there is no
    # advanced view to offer and both categories ship 'standard' only.
    'kicking': {
        'standard': [
            ('gp',   'GP',   'Games Played — games this player recorded a stat in', True, 'int'),
            ('fgm',  'FGM',  'Field Goals Made', True, 'int'),
            ('fga',  'FGA',  'Field Goals Attempted', True, 'int'),
            ('fgpct','FG%',  'Field Goal Percentage', True, 'pct1'),
            ('lng',  'LONG', 'Longest Field Goal', True, 'int'),
            ('xpm',  'XPM',  'Extra Points Made', True, 'int'),
            ('xpa',  'XPA',  'Extra Points Attempted', True, 'int'),
            ('pts',  'PTS',  'Kicking Points — three a field goal, one an extra point', True, 'int'),
        ],
        'advanced': [],
    },
    'punting': {
        'standard': [
            ('gp',   'GP',   'Games Played — games this player recorded a stat in', True, 'int'),
            ('punts','PUNTS','Punts', True, 'int'),
            ('yds',  'YDS',  'Punt Yards', True, 'int'),
            ('ypp',  'YDS/P','Yards per Punt', True, 'dec'),
            ('in20', 'IN 20','Punts Downed Inside the 20', True, 'int'),
            ('lng',  'LONG', 'Longest Punt', True, 'int'),
            ('tb',   'TB',   'Touchbacks — the ball comes out to the 25, so fewer is better', False, 'int'),
        ],
        # Declared and empty: the route asks every category for its advanced
        # view, and there is no advanced kicking or punting data to show.
        'advanced': [],
    },
    'passing': {
        'standard': [
            ('gp',  'GP',   'Games Played — games this player recorded a stat in', True, 'int'),
            ('cmp', 'CMP',  'Completions', True, 'int'),
            ('att', 'ATT',  'Attempts', True, 'int'),
            ('yds', 'YDS',  'Passing Yards', True, 'int'),
            ('td',  'TD',   'Passing Touchdowns', True, 'int'),
            ('int', 'INT',  'Interceptions — fewer is better, so the heat is inverted', True, 'int'),
            ('pct', 'CMP%', 'Completion Percentage', True, 'pct1'),
            ('ypa', 'YPA',  'Yards Per Attempt', True, 'float1'),
            ('ypg', 'Y/G',  'Passing Yards Per Game', True, 'float1'),
            ('rtg', 'RTG',  'Passer Rating — standard NCAA formula', True, 'float1'),
        ],
        'advanced': [
            ('gp',        'GP',     'Games Played', True, 'int'),
            ('epa_pass',  'EPA/P',  'EPA Per Play (passing)', True, 'epa'),
            ('total_epa', 'PPA',    'Total Predicted Points Added', True, 'float1'),
            ('adj_ypa',   'ADJ YPA','Adjusted Yards Per Attempt — (YDS + 20×TD − 45×INT) / ATT', True, 'float1'),
            ('adot',      'ADOT',   'Average Depth of Target — mean air yards per attempt. Blank when too little of the season carries air-yard data', True, 'float1'),
            ('air_share', 'AIR%',   'Share of passing yards gained before the catch rather than after it — scheme versus receivers', True, 'pct1'),
            ('yac_rec',   'YAC/R',  'Yards After Catch per reception', True, 'float1'),
            ('deep_pct',  'DEEP%',  'Share of attempts thrown deep', True, 'pct1'),
            ('sack_pct',  'SACK%',  'Sack Percentage — not available in current dataset', False, 'na'),
        ],
    },
    'rushing': {
        'standard': [
            ('gp',   'GP',   'Games Played — games this player recorded a stat in', True, 'int'),
            ('att',  'CAR',  'Carries', True, 'int'),
            ('yds',  'YDS',  'Rushing Yards', True, 'int'),
            ('td',   'TD',   'Rushing Touchdowns', True, 'int'),
            ('long', 'LONG', 'Longest Run', True, 'int'),
            ('fum',  'FUM',  'Fumbles — fewer is better, so the heat is inverted', True, 'int'),
            ('ypc',  'YPC',  'Yards Per Carry', True, 'float1'),
            ('ypg',  'Y/G',  'Rushing Yards Per Game', True, 'float1'),
        ],
        'advanced': [
            ('gp',        'GP',    'Games Played', True, 'int'),
            ('epa_rush',  'EPA/R', 'EPA Per Rush', True, 'epa'),
            ('total_epa', 'PPA',   'Total Predicted Points Added', True, 'float1'),
            ('usage',     'USG%',  'Rush Usage Rate — share of team rush plays', True, 'pct1'),
            # From the enriched rushing feed. Every one of these is blank until
            # 20 of a back's carries are measured, and the count they are
            # measured over is the RC column beside them — not his carry total.
            ('rush_att',  'RC',    'Rushes with enriched data behind them — the sample every column to the right is measured over, which can differ from his carry total', True, 'int'),
            ('sr',        'SR%',   'Success Rate — share of his runs that kept the offense on schedule', True, 'pct1'),
            ('line_yds',  'LINE',  'Line Yards per carry — the part of a run credited to the blocking in front of him', True, 'float1'),
            ('sec_yds',   '2ND',   'Second-Level Yards per carry — yards gained 5 to 10 past the line, where the back beats the linebackers', True, 'float1'),
            ('open_yds',  'OPEN',  'Open-Field Yards per carry — everything past 10 yards, which is the back running away from the defense', True, 'float1'),
            ('stuff',     'STF%',  'Stuffed Rate — share of carries stopped at or behind the line. Lower is better, so the heat is inverted', True, 'pct1'),
            ('power',     'POW%',  'Power Success — short-yardage conversions on third or fourth and 2 or less', True, 'pct1'),
            ('expl',      'EXPL',  'Explosiveness — average EPA of his successful runs, so a back who breaks long ones rates above one who grinds', True, 'float1'),
        ],
    },
    'receiving': {
        'standard': [
            ('gp',      'GP',   'Games Played — games this player recorded a stat in', True, 'int'),
            ('rec',     'REC',  'Receptions', True, 'int'),
            ('tgt',     'TGT',  'Targets — passes thrown to this receiver. Counts identified targets only: the source records no receiver on an interception and leaves ~12% of incompletions unattributed, so this reads slightly low', True, 'int'),
            ('yds',     'YDS',  'Receiving Yards', True, 'int'),
            ('td',      'TD',   'Receiving Touchdowns', True, 'int'),
            ('ypr',     'YPR',  'Yards Per Reception', True, 'float1'),
            ('cth_pct', 'CTH%', 'Catch Rate — receptions per identified target. Reads slightly high, since unattributed incompletions and interceptions are missing from the denominator', True, 'pct1'),
            ('ypg',     'Y/G',  'Receiving Yards Per Game', True, 'float1'),
        ],
        'advanced': [
            ('gp',        'GP',    'Games Played', True, 'int'),
            ('epa_play',  'EPA/T', 'EPA Per Target/Play', True, 'epa'),
            ('total_epa', 'PPA',   'Total Predicted Points Added', True, 'float1'),
            ('adot',      'ADOT',  'Average Depth of Target — how far downfield this receiver is used. Separates a possession slot from a vertical threat', True, 'float1'),
            ('yac_rec',   'YAC/R', 'Yards After Catch per reception — production this receiver creates himself', True, 'float1'),
            ('air_share', 'AIR%',  'Share of his receiving yards gained before the catch', True, 'pct1'),
            ('tgt_pct',   'TGT%',  'Target Share — not available in current dataset', False, 'na'),
        ],
    },
    'defense': {
        'standard': [
            ('gp',    'GP',   'Games Played — games this player recorded a stat in', True, 'int'),
            ('tot',   'TOT',  'Total Tackles', True, 'int'),
            ('solo',  'SOLO', 'Solo Tackles', True, 'int'),
            ('ast',   'AST',  'Assisted Tackles (TOT − SOLO)', True, 'int'),
            ('tpg',   'T/G',  'Tackles Per Game', True, 'float1'),
            ('tfl',   'TFL',  'Tackles For Loss', True, 'float1'),
            ('sacks', 'SCK',  'Sacks', True, 'float1'),
            ('pd',    'PBU',  'Pass Breakups', True, 'int'),
            ('int',   'INT',  'Interceptions', True, 'int'),
            ('td',    'TD',   'Defensive Touchdowns', True, 'int'),
            ('ff',    'FF',   'Forced Fumbles — not available in current dataset', False, 'na'),
        ],
        'advanced': [
            ('gp',       'GP',    'Games Played', True, 'int'),
            ('tkl_pct',  'TKL%',  'Share of team total tackles', True, 'pct1'),
            ('epa_play', 'EPA/P', 'Defensive EPA Per Play — not available in current dataset (PPA data only tracks offensive skill positions)', False, 'na'),
            ('prsh',     'PRSH',  'Pass Rush Win Rate — not available in current dataset', False, 'na'),
        ],
    },
}

# Statcast-style header groups: a spanning row above the column labels that says
# what each cluster of numbers is FOR. Keyed (category, view); each entry is
# (group label, number of columns it spans), in column order.
PLAYER_COLUMN_GROUPS = {
    ('passing', 'standard'):   [('', 1), ('Volume', 5), ('Efficiency', 4)],
    ('passing', 'advanced'):   [('', 1), ('Value Added', 3), ('Throw Profile', 4), ('Pressure', 1)],
    ('rushing', 'standard'):   [('', 1), ('Volume', 5), ('Rate', 2)],
    ('rushing', 'advanced'):   [('', 1), ('Value Added', 2), ('Workload', 2)],
    ('receiving', 'standard'): [('', 1), ('Volume', 4), ('Rate', 3)],
    ('receiving', 'advanced'): [('', 1), ('Value Added', 2), ('Route Profile', 4)],
    ('defense', 'standard'):   [('', 1), ('Tackles', 4), ('Behind the Line', 2), ('Ball Skills', 4)],
    ('defense', 'advanced'):   [('', 1), ('Share', 1), ('Value Added', 2)],
}

# Position-group buckets for the filter-bar dropdown (maps a group label to
# the underlying `players.position` values it covers).
POSITION_GROUPS = {
    'QB': ('QB',),
    'RB': ('RB', 'FB'),
    'WR': ('WR',),
    'TE': ('TE',),
    'DL': ('DE', 'DT', 'NT', 'DL', 'EDGE'),
    'LB': ('LB',),
    'DB': ('CB', 'S', 'DB'),
    # CFBD labels a placekicker PK, not K. Every position list on this site
    # spelled it 'K', so a kicker matched nothing anywhere: no hero cards, no
    # season table, no percentile pool — while his kicking rows sat in
    # player_stats the whole time.
    'K':  ('PK', 'K'),
    'P':  ('P',),
}

TEAM_COLUMNS = {
    # Turnovers, penalties and possession — CFBD's season totals (team_season_stats).
    # Margin is the season total, because that is how the
    # number is quoted; the per-game rate sits beside it for comparability across
    # teams that have played a different number of games.
    'discipline': {
        'standard': [
            ('tov_margin',    'TO MGN',  'Turnover margin, season total', True, 'epa'),
            ('tov_margin_pg', 'TO/G',    'Turnover margin per game', True, 'epa'),
            ('tov_pg',        'GIVE',    'Giveaways per game', False, 'float2'),
            ('takeaways_pg',  'TAKE',    'Takeaways per game', True, 'float2'),
            ('pen_pg',        'PEN',     'Penalties per game', False, 'float2'),
            ('pen_yds_pg',    'PEN YDS', 'Penalty yards per game', False, 'float1'),
            ('top_pg',        'TOP',     'Time of possession per game, minutes', True, 'float1'),
        ],
        'advanced': [],
    },
    # Against the spread — from betting_lines. The spread is stored from the home
    # team's perspective and negative means the home side is favoured, so a home
    # cover is (home margin + spread) > 0 and the away side is its mirror.
    'betting': {
        'standard': [
            ('ats_pct',      'ATS%',   'Percentage of games covered, pushes excluded', True, 'pct1'),
            ('ats_w',        'W',      'Games covered', True, 'int'),
            ('ats_l',        'L',      'Games failed to cover', False, 'int'),
            ('ats_p',        'P',      'Pushes', False, 'int'),
            ('cover_margin', 'MGN',    'Average margin against the spread', True, 'epa'),
            ('ou_over',      'OVER',   'Games that went over the total', True, 'int'),
            ('ou_under',     'UNDER',  'Games that stayed under the total', True, 'int'),
        ],
        'advanced': [],
    },
    # Offense and defense open on the box-score numbers a fan quotes (points,
    # yards, touchdowns a game); the efficiency stats are the second view.
    # Points come from the games table, the rest from team_season_stats.
    'offense': {
        'standard': [
            ('pts_pg',    'PTS/G',  'Points per game', True, 'float1'),
            ('yds_pg',    'YDS/G',  'Total yards per game', True, 'float1'),
            ('yds_pl',    'YDS/PL', 'Yards per play', True, 'float1'),
            ('pass_pg',   'PASS/G', 'Passing yards per game', True, 'float1'),
            ('pass_td',   'TD',     'Passing touchdowns', True, 'int'),
            ('cmp_pct',   'CMP%',   'Completion percentage', True, 'pct1'),
            ('rush_pg',   'RUSH/G', 'Rushing yards per game', True, 'float1'),
            ('rush_td',   'TD',     'Rushing touchdowns', True, 'int'),
            ('ypc',       'YPC',    'Yards per carry', True, 'float1'),
            ('third_pct', '3RD%',   'Third-down conversion rate', True, 'pct1'),
        ],
        'efficiency': [
            ('off_ppa', 'PPA', 'Avg Predicted Points Added Per Play', True, 'epa'),
            ('off_success_rate', 'SCR%', 'Offensive Success Rate', True, 'pct1'),
            ('off_explosiveness', 'EXP', 'Explosiveness', True, 'float2'),
            ('off_power_success', 'PWR', 'Power Success Rate', True, 'pct1'),
            ('off_line_yards', 'LINE', 'Line Yards Per Rush', True, 'float2'),
            ('off_second_level_yards', '2ND', 'Second Level Yards', True, 'float2'),
            ('off_open_field_yards', 'OPN', 'Open Field Yards', True, 'float2'),
        ],
        'advanced': [
            ('off_passing_plays_ppa', 'PPAP', 'Pass PPA Per Play', True, 'epa'),
            ('off_passing_success_rate', 'PSCR', 'Pass Success Rate', True, 'pct1'),
            ('off_passing_explosiveness', 'PEXP', 'Pass Explosiveness', True, 'float2'),
            ('off_rushing_plays_ppa', 'RPPA', 'Rush PPA Per Play', True, 'epa'),
            ('off_rushing_success_rate', 'RSCR', 'Rush Success Rate', True, 'pct1'),
            ('off_rushing_explosiveness', 'REXP', 'Rush Explosiveness', True, 'float2'),
            ('off_scoring_opps', 'SCR.OPP', 'Scoring Opportunities', True, 'int'),
            ('off_pts_per_opp', 'PTS/OPP', 'Points Per Scoring Opportunity', True, 'float2'),
            ('off_field_pos_avg_start', 'AVG.ST', 'Avg Starting Field Position (yard line)', True, 'float1'),
        ],
    },
    'defense': {
        'standard': [
            ('opp_pts_pg',    'PTS/G',  'Points allowed per game', True, 'float1'),
            ('opp_yds_pg',    'YDS/G',  'Total yards allowed per game', True, 'float1'),
            ('opp_yds_pl',    'YDS/PL', 'Yards allowed per play', True, 'float1'),
            ('opp_pass_pg',   'PASS/G', 'Passing yards allowed per game', True, 'float1'),
            ('opp_pass_td',   'TD',     'Passing touchdowns allowed', True, 'int'),
            ('sacks',         'SACK',   'Sacks', True, 'int'),
            ('opp_rush_pg',   'RUSH/G', 'Rushing yards allowed per game', True, 'float1'),
            ('opp_rush_td',   'TD',     'Rushing touchdowns allowed', True, 'int'),
            ('opp_ypc',       'YPC',    'Yards per carry allowed', True, 'float1'),
            ('opp_third_pct', '3RD%',   'Third-down conversion rate allowed', True, 'pct1'),
        ],
        'efficiency': [
            ('def_ppa', 'PPA', 'Avg Predicted Points Added Per Play Allowed — lower is better', True, 'epa_inv'),
            ('def_success_rate', 'SCR%', 'Success Rate Allowed — lower is better', True, 'pct1'),
            ('def_explosiveness', 'EXP', 'Explosiveness Allowed — lower is better', True, 'float2'),
            ('def_stuff_rate', 'STF', 'Stuff Rate — higher is better', True, 'pct1'),
            ('def_line_yards', 'LINE', 'Line Yards Allowed Per Rush — lower is better', True, 'float2'),
            ('def_second_level_yards', '2ND', 'Second Level Yards Allowed — lower is better', True, 'float2'),
            ('def_open_field_yards', 'OPN', 'Open Field Yards Allowed — lower is better', True, 'float2'),
        ],
        'advanced': [
            ('def_passing_plays_ppa', 'PPAP', 'Pass PPA Allowed — not available in current dataset', False, 'na'),
            ('def_passing_success_rate', 'PSCR', 'Pass Success Rate Allowed — not available in current dataset', False, 'na'),
            ('def_passing_explosiveness', 'PEXP', 'Pass Explosiveness Allowed — not available in current dataset', False, 'na'),
            ('def_rushing_plays_ppa', 'RPPA', 'Rush PPA Allowed — not available in current dataset', False, 'na'),
            ('def_rushing_success_rate', 'RSCR', 'Rush Success Rate Allowed — not available in current dataset', False, 'na'),
            ('def_rushing_explosiveness', 'REXP', 'Rush Explosiveness Allowed — not available in current dataset', False, 'na'),
            ('def_havoc_total', 'HVC', 'Total Havoc Rate', True, 'pct1'),
            ('def_havoc_front7', 'HVF7', 'Front 7 Havoc Rate', True, 'pct1'),
            ('def_havoc_db', 'HVDB', 'Defensive Back Havoc Rate', True, 'pct1'),
        ],
    },
    'sp': {
        'standard': [
            ('rating', 'SP+', 'Overall SP+ Rating', True, 'float1'),
            ('offense_rating', 'O.SP+', 'Offensive SP+ Rating', True, 'float1'),
            ('defense_rating', 'D.SP+', 'Defensive SP+ Rating', True, 'float1'),
            ('special_teams_rating', 'ST.SP+', 'Special Teams SP+ Rating', True, 'float1'),
            ('ranking', 'SP.RNK', 'SP+ National Ranking', True, 'int'),
        ],
        'advanced': [],  # no additional split for SP+ — Standard is the full picture
    },
    'savant': {
        'standard': [
            ('net_rating', 'NET', 'Savant Net Rating — expected scoring margin per 10 drives vs an average FBS team on a neutral field', True, 'float1'),
            ('off_rating', 'OFF', 'Savant Offensive Rating — opponent-adjusted points scored per 10 drives', True, 'float1'),
            ('def_rating', 'DEF', 'Savant Defensive Rating — opponent-adjusted points allowed per 10 drives. Lower is better', True, 'float1'),
            ('sos', 'SOS', 'Strength of Schedule — drive-weighted average opponent Net Rating', True, 'float1'),
            ('svr_games', 'GP', 'FBS-vs-FBS games in the rating sample', True, 'int'),
        ],
        'advanced': [
            ('raw_off', 'RAW.O', 'Unadjusted points scored per 10 drives (before opponent adjustment)', True, 'float1'),
            ('raw_def', 'RAW.D', 'Unadjusted points allowed per 10 drives — lower is better', True, 'float1'),
            ('drives_off', 'DRV.O', 'Countable offensive drives (garbage time, kneel-outs, and OT excluded)', True, 'int'),
            ('drives_def', 'DRV.D', 'Countable defensive drives', True, 'int'),
            ('net_ranking', 'NET.RK', 'Savant Net Rating national rank', True, 'int'),
        ],
    },
}

# Preferred default sort per (category, view) — falls back to the first
# sortable column if not listed here. Column order is chosen for readability
# (e.g. CMP before YDS, matching a real box score), which doesn't always
# match the stat a leaderboard should default-sort by (e.g. YDS, not CMP).
PLAYER_PREFERRED_SORT = {
    ('passing', 'standard'): 'yds', ('passing', 'advanced'): 'total_epa',
    ('rushing', 'standard'): 'yds', ('rushing', 'advanced'): 'total_epa',
    ('receiving', 'standard'): 'yds', ('receiving', 'advanced'): 'total_epa',
    ('defense', 'standard'): 'tot', ('defense', 'advanced'): 'tkl_pct',
    # Field goals made and punt yards, not games played — GP is the first
    # sortable column on both boards and would otherwise be the default.
    ('kicking', 'standard'): 'fgm',
    ('punting', 'standard'): 'yds',
}

def _default_sort_col(columns, category, view):
    """Fallback sort when the requested `sort` param isn't valid for the
    current view (e.g. switching Standard -> Advanced changes what's sortable)."""
    preferred = PLAYER_PREFERRED_SORT.get((category, view))
    if preferred:
        return preferred
    for key, _, _, sortable, _ in columns[category][view]:
        if sortable:
            return key
    return None

def _sortable_keys(columns, category, view):
    return {key for key, _, _, sortable, _ in columns[category][view] if sortable}

def _sort_and_paginate(rows, sort_col, sort_dir, page_raw, q='', per_page=LEADERBOARD_PER_PAGE):
    """Sort a list of dicts by `sort_col`, always pushing None values to the
    end regardless of direction (mirrors SQL's NULLS LAST) — needed because
    several leaderboard columns (RTG, TKL%, ADJ YPA, ...) are computed in
    Python from multiple joined sources and can't be ORDER BY'd in SQL.

    Every row is ranked on the full sorted pool BEFORE the name search is
    applied, so a player found by search keeps the rank he holds in the table
    rather than becoming #1 of one."""
    reverse = sort_dir != 'asc'
    with_val = [r for r in rows if r.get(sort_col) is not None]
    without_val = [r for r in rows if r.get(sort_col) is None]
    with_val.sort(key=lambda r: r[sort_col], reverse=reverse)
    ordered = with_val + without_val
    for i, r in enumerate(ordered):
        r['rank'] = i + 1
    ordered = _lb_search(ordered, q)
    page, offset, pagination = _pagination_ctx(page_raw, len(ordered), per_page)
    return ordered[offset:offset + per_page], pagination


def _lb_search(rows, q):
    """Rows whose name contains every word of `q`, case-insensitively."""
    words = [w for w in (q or '').lower().split() if w]
    if not words:
        return rows
    return [r for r in rows if all(w in (r.get('name') or '').lower() for w in words)]


def _lb_per_page():
    """Rows per page from ?n=, limited to the choices the page offers."""
    try:
        n = int(request.args.get('n', LEADERBOARD_PER_PAGE))
    except (TypeError, ValueError):
        n = LEADERBOARD_PER_PAGE
    return n if n in LEADERBOARD_PER_PAGE_CHOICES else LEADERBOARD_PER_PAGE


def _lb_leaders(rows, mode, category, lower_better, view='standard'):
    """The leaders strip: for each of a category's headline stats, the top
    three of the pool on screen (every filter applied, search aside). Drawn
    from the whole pool, so it answers "who leads" whatever page is showing.

    Returns [{key, label, fmt, dir, view, top: [row, row, row]}]; `view` is
    the stat view whose table can sort by it (the current one when it can),
    None when neither can. A stat nobody in the pool has a value for is left
    out."""
    table = PLAYER_COLUMNS if mode == 'player' else TEAM_COLUMNS
    fmts = {c[0]: c[4] for v in table[category].values() for c in v}
    sortable_in = {}
    for vname in (view, *table[category]):
        for c in table[category].get(vname) or []:
            if c[3]:
                sortable_in.setdefault(c[0], vname)
    out = []
    leaders = (LEADERBOARD_LEADERS.get((mode, category, 'efficiency' if view == 'advanced' else view))
               or LEADERBOARD_LEADERS.get((mode, category), []))
    for key, label in leaders:
        present = [r for r in rows if r.get(key) is not None]
        if not present:
            continue
        low = key in lower_better
        present.sort(key=lambda r: r[key], reverse=not low)
        out.append({'key': key, 'label': label, 'fmt': fmts.get(key, 'int'),
                    'dir': 'asc' if low else 'desc', 'view': sortable_in.get(key),
                    'top': present[:3]})
    return out

def get_teams_by_conference(cursor):
    cursor.execute("SELECT name, conference FROM teams WHERE conference IS NOT NULL ORDER BY conference, name")
    out = OrderedDict()
    for name, conf in cursor.fetchall():
        if conf in FCS_CONFS:
            continue
        out.setdefault(conf, []).append(name)
    return out

def _pagination_ctx(page_raw, total_count, per_page=LEADERBOARD_PER_PAGE):
    """Clamp the requested page against the real total and compute offset +
    display context. Returns (page, offset, ctx) — use `page`/`offset` for the
    SQL query, pass `ctx` straight to the template."""
    total_pages = max(1, -(-total_count // per_page))  # ceil div
    try:
        page = int(page_raw)
    except (TypeError, ValueError):
        page = 1
    page = max(1, min(page, total_pages))
    offset = (page - 1) * per_page
    start = offset + 1 if total_count > 0 else 0
    end = min(offset + per_page, total_count)
    ctx = {
        'page': page, 'total_pages': total_pages, 'total_count': total_count,
        'per_page': per_page, 'start': start, 'end': end,
    }
    return page, offset, ctx

def leaders_query_all(cursor, season=CURRENT_SEASON):
    """All home-page leader boards in one round trip. Ranks on the nine exact
    (category, stat_type) index ranges first — a few thousand narrow rows —
    and joins players/teams only for the ~45 winners, so no wide sort of the
    whole season ever happens.
    Returns {(category, stat_type): [(name, team, val, headshot, logo, pid)]}"""
    cursor.execute(f'''
        WITH ranked AS (
            SELECT category, stat_type, player_name, team, val, pid FROM (
                SELECT ps.category, ps.stat_type, ps.player_name, ps.team,
                       MAX(CAST(ps.stat AS REAL)) AS val,
                       MAX(ps.player_id) AS pid,
                       ROW_NUMBER() OVER (
                           PARTITION BY ps.category, ps.stat_type
                           ORDER BY MAX(CAST(ps.stat AS REAL)) DESC NULLS LAST) AS rn
                FROM player_stats ps
                -- FBS is decided by the TEAM's conference, not the conference
                -- string stored on the stat row. Those two drift: player_stats
                -- records the CAA as "Coastal Athletic" while FCS_CONFS lists
                -- it as "CAA", so the old `ps.conference NOT IN` test never
                -- matched and eight FCS programs ranked among the FBS leaders.
                -- teams.conference is the same source the leaderboards use, so
                -- the home page and /leaderboards now agree by construction
                -- rather than by two lists happening to stay in sync.
                JOIN teams tf ON tf.name = ps.team
                WHERE ps.season = %s
                  AND ((ps.category = 'passing'       AND ps.stat_type IN ('YDS','TD'))
                    OR (ps.category = 'rushing'       AND ps.stat_type IN ('YDS','TD'))
                    OR (ps.category = 'receiving'     AND ps.stat_type IN ('YDS','TD'))
                    OR (ps.category = 'defensive'     AND ps.stat_type IN ('TOT','SACKS'))
                    OR (ps.category = 'interceptions' AND ps.stat_type = 'INT'))
                  AND tf.conference NOT IN {FCS_CONFS}
                  -- and keep FCS-era stats of newly promoted programs out of
                  -- seasons before their first FBS year, as the leaderboards do
                  {_promoted_fbs_exclusion(season, 'ps.team')}
                GROUP BY ps.category, ps.stat_type, ps.player_name, ps.team
            ) x WHERE rn <= 5
        )
        -- Keep the real value: a CAST to INTEGER turned every half-sack into
        -- a whole one (Postgres rounds 4.5 to 4), so the home page disagreed
        -- with the leaderboards and the player page about the same number.
        SELECT r.category, r.stat_type, r.player_name, r.team,
               r.val, p.headshot, t.logo_dark, p.id
        FROM ranked r
        INNER JOIN teams t ON r.team = t.name
        LEFT JOIN players p ON p.id::text = r.pid
        ORDER BY r.category, r.stat_type, r.val DESC
    ''', (season,))
    out = {}
    for cat, st, name, team, val, headshot, logo, pid in cursor.fetchall():
        # Whole numbers stay whole (1258, not 1258.0); halves keep their half
        # (4.5 sacks), which is how sacks and TFL are actually recorded.
        v = float(val or 0)
        shown = int(v) if v == int(v) else round(v, 1)
        out.setdefault((cat, st), []).append((name, team, shown, headshot, logo, pid))
    return out

@data_cache.memoize(timeout=21600)
def get_cached_season_leaders(season=None):
    """Season-wide leaders are identical no matter which week the home page
    is showing, so this is memoized independently of the /week/<n>/<type>
    route — otherwise the same queries would re-run for every distinct
    week URL instead of being computed once per hour.

    Returns (label, leaderboard href, rows) per category, in the display order
    used by the home page sidebar. Stat values are colored via the --gold
    accent token in the template, so no per-category color is passed."""
    conn = get_db()
    try:
        cursor = conn.cursor()
        boards = leaders_query_all(cursor, season or CURRENT_SEASON)
        return [
            ('Passing Yards',   '/leaderboards/passing',   boards.get(('passing', 'YDS'), [])),
            ('Passing TDs',     '/leaderboards/passing',   boards.get(('passing', 'TD'), [])),
            ('Rushing Yards',   '/leaderboards/rushing',   boards.get(('rushing', 'YDS'), [])),
            ('Rushing TDs',     '/leaderboards/rushing',   boards.get(('rushing', 'TD'), [])),
            ('Receiving Yards', '/leaderboards/receiving', boards.get(('receiving', 'YDS'), [])),
            ('Receiving TDs',   '/leaderboards/receiving', boards.get(('receiving', 'TD'), [])),
            ('Tackles',         '/leaderboards/defense',   boards.get(('defensive', 'TOT'), [])),
            ('Sacks',           '/leaderboards/defense',   boards.get(('defensive', 'SACKS'), [])),
            ('Interceptions',   '/leaderboards/defense',   boards.get(('interceptions', 'INT'), [])),
        ]
    finally:
        release_db(conn)

def _ticker_game_label(notes):
    """Round name for a ticker item — CFP rounds get named; everything else
    (bowls with sponsor-heavy names, regular season) has no round to show and
    falls back to the game's own state (Final / Live / kickoff time)."""
    if notes:
        if 'National Championship' in notes: return 'CFP Championship'
        if 'Semifinal' in notes: return 'CFP Semifinal'
        if 'Quarterfinal' in notes: return 'CFP Quarterfinal'
        if 'First Round' in notes: return 'CFP First Round'
        if 'Conference Championship' in notes: return 'Conf Championship'
    return ''


def current_slate_week(cursor, season):
    """The (week, season_type) a viewer means by "this week" — the week owning
    the game closest in time to now, in either direction.

    Picking the latest COMPLETED week (what the home page and ticker used to
    do) is right in the offseason and wrong in season: on a Saturday it shows
    last week's finals while the current slate is being played. Nearest-kickoff
    handles both — mid-week it rolls forward to the upcoming slate, and during
    a game day it stays on the day being played.

    start_date is stored as text, hence the cast.
    """
    cursor.execute("""
        SELECT week, season_type FROM games
         WHERE season = %s AND start_date IS NOT NULL AND start_date <> ''
         ORDER BY ABS(EXTRACT(EPOCH FROM (start_date::timestamptz - now())))
         LIMIT 1
    """, (season,))
    row = cursor.fetchone()
    return (row[0], row[1]) if row else (1, 'SeasonType.REGULAR')

@data_cache.memoize(timeout=21600)
def get_ticker_data():
    """Sitewide scores ticker under the navbar: the active season's current
    week — the slate being played, not the last one that finished.

    It carries games in every state, because during a week that is what a
    scoreboard is for: live games first (with their running score), then what
    is still to come, then what has finished.
    """
    conn = get_db()
    try:
        cursor = conn.cursor()
        season = forward_season()
        week, stype = current_slate_week(cursor, season)
        # The poll in effect for THIS week of THIS season — the same as-of-week
        # lookup the game cards use. get_ap_rankings() returns a single season's
        # FINAL poll and defaults to CURRENT_SEASON, so once the ticker moved to
        # the active season it was labelling week-1 teams with last January's
        # rankings (Indiana 1, Miami 2 instead of Ohio State 1, Oregon 2).
        ranks = ap_asof(get_rank_week_map(cursor, season), week, 'POSTSEASON' in stype)
        cursor.execute('''
            SELECT g.away_team, g.away_points, g.home_team, g.home_points,
                   ta.abbreviation, th.abbreviation, ta.logo_dark, th.logo_dark,
                   g.id, g.notes, g.completed, g.start_date, g.start_time_tbd,
                   ta.color, th.color
            FROM games g
            LEFT JOIN teams th ON g.home_team = th.name
            LEFT JOIN teams ta ON g.away_team = ta.name
            WHERE g.season = %s AND g.week = %s AND g.season_type = %s
        ''', (season, week, stype))
        games = []
        for (away, apts, home, hpts, a_abbr, h_abbr, a_logo, h_logo,
             gid, notes, completed, start_date, time_tbd,
             a_color, h_color) in cursor.fetchall():
            # Same rule the game cards use: points on a row that is not
            # complete means the game is under way.
            if completed:
                state = 'final'
            elif apts is not None and hpts is not None:
                state = 'live'
            else:
                state = 'pre'
            _, kick_time = format_kickoff(start_date, time_tbd)
            et = kickoff_et(start_date)
            games.append({
                'id': gid,
                'state': state,
                'round': _ticker_game_label(notes),
                'kickoff': kick_time,
                'sort_time': et.isoformat() if et else '',
                # Line colours for the hover win-probability chart: the same
                # team_hex rule and fallbacks the game page's chart uses.
                'away': {'abbr': a_abbr or away, 'pts': apts, 'logo': a_logo,
                         'color': team_hex(a_color, '#7f1d1d'),
                         'rank': ranks.get(away),
                         'won': state == 'final' and (apts or 0) > (hpts or 0)},
                'home': {'abbr': h_abbr or home, 'pts': hpts, 'logo': h_logo,
                         'color': team_hex(h_color, '#1e3a5f'),
                         'rank': ranks.get(home),
                         'won': state == 'final' and (hpts or 0) > (apts or 0)},
            })

        # Cap the ticker so a 99-game week (or ~46 postseason games) doesn't all
        # render at once. Live first, then upcoming, then finished; within a
        # state the highest-ranked matchup leads. Overflow stays reachable via
        # the ticker's existing horizontal scroll.
        TICKER_MAX = 10
        _state_rank = {'live': 0, 'pre': 1, 'final': 2}

        def _relevance(g):
            present = [r for r in (g['away']['rank'], g['home']['rank']) if r]
            return min(present) if present else 999

        if 'POSTSEASON' in stype:
            # Postseason has a meaningful round order (championship first)
            _round_rank = ['CFP Championship', 'CFP Semifinal', 'CFP Quarterfinal',
                           'CFP First Round', 'Conf Championship']
            games.sort(key=lambda g: (_state_rank[g['state']],
                                      _round_rank.index(g['round']) if g['round'] in _round_rank else 9,
                                      g['sort_time']))
        else:
            games.sort(key=lambda g: (_state_rank[g['state']], _relevance(g), g['sort_time']))
        games = games[:TICKER_MAX]
        if not games:
            return None
        label = 'Postseason' if 'POSTSEASON' in stype else f'Week {week}'
        return {'label': label, 'season': season, 'games': games}
    finally:
        release_db(conn)

# Process start time, surfaced as an X-Boot response header. Two jobs:
# (1) externally PROVES that a deploy restarted the process — and since the
# page cache is in-process SimpleCache, a new boot time means a fresh, empty
# cache with zero manual steps; (2) makes deploy state visible when debugging.
BOOT_TIME = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

@lru_cache(maxsize=None)
def _static_version(filename):
    try:
        with open(os.path.join(app.static_folder, filename), 'rb') as f:
            return hashlib.md5(f.read()).hexdigest()[:10]
    except OSError:
        return None

@app.url_defaults
def _version_static_urls(endpoint, values):
    # url_for('static', ...) gets ?v=<content hash>: a changed file gets a new
    # URL, so browsers can keep every version for a year (see add_cache_headers).
    if endpoint == 'static' and 'v' not in values:
        v = _static_version(values.get('filename', ''))
        if v:
            values['v'] = v

@app.after_request
def add_cache_headers(resp):
    resp.headers['X-Boot'] = BOOT_TIME
    # Flask serves /static with no-cache, so every page view re-asked for
    # style.css, the JS and the logos (about 1 request in 10, Dec 2026), each
    # holding a worker thread. Versioned URLs never change content; the few
    # unversioned ones (logos and icons hard-coded in templates) rarely do.
    # Check: python3 tools/check_static_cache.py
    if request.path.startswith('/static/') and resp.status_code in (200, 304):
        resp.cache_control.no_cache = None
        resp.cache_control.public = True
        if request.args.get('v'):
            resp.cache_control.max_age = 31536000
            resp.cache_control.immutable = True
        else:
            resp.cache_control.max_age = 86400
    # Fully public site — let browsers (and hover-prefetch) reuse HTML briefly
    # so back/forward and prefetched clicks render instantly. Data updates are
    # hourly at most, so 3 minutes of staleness is invisible.
    if request.method == 'GET' and resp.status_code == 200 \
            and resp.mimetype == 'text/html' and not request.path.startswith('/admin') \
            and 'X-Live-Version' not in resp.headers:     # a live page is no-store
        resp.cache_control.public = True
        resp.cache_control.max_age = 180
    return resp

# ── Scoring-play text ───────────────────────────────────────────────────────
# CFBD's play text repeats the clock twice — once as a "(08:55)" prefix and
# again as ", clock 08:55" mid-sentence — and the row already shows the clock
# above it. Three copies of the same timestamp is what made these rows read
# badly, not the styling.
_CLOCK_PREFIX = re.compile(r'^\s*\(\d{1,2}:\d{2}\)\s*')
_CLOCK_TAIL   = re.compile(r',?\s*clock \d{1,2}:\d{2}\s*$')
# Two mid-sentence forms, and they need different repairs:
#   ", clock 02:28, 1ST Down #45 ..."  -> the following comma already
#     separates the clauses, so the clock is simply removed
#   ", clock 08:55 #45 C.Chittenden ..." -> nothing separates them, so a
#     full stop goes in its place or the two clauses run together
_CLOCK_MID_C  = re.compile(r',\s*clock \d{1,2}:\d{2}\s*,\s*')
_CLOCK_MID    = re.compile(r',\s*clock \d{1,2}:\d{2}\s+')

# Drive summaries lead with the scoring type — "Touchdown · 13 plays, 77 yds" —
# directly beneath a heading that already says Touchdown.
_SCORE_TYPES = ('touchdown', 'field goal', 'safety', 'two-point', '2pt',
                'extra point', 'kickoff return', 'punt return', 'interception return',
                'fumble return', 'blocked')


def clean_play_text(text):
    """Drop the clock the row already displays, and split the run-on the
    removal would otherwise leave."""
    if not text:
        return text
    t = _CLOCK_PREFIX.sub('', text)
    t = _CLOCK_TAIL.sub('', t)
    # Comma-delimited form first — otherwise the looser pattern eats its comma
    # and turns ", clock 02:28, 1ST Down" into a spurious sentence break.
    t = _CLOCK_MID_C.sub(', ', t)
    t = _CLOCK_MID.sub('. ', t)
    return re.sub(r'\s{2,}', ' ', t).strip()


def drive_detail(summary):
    """The drive line without its leading score type, which the heading above
    already states. Anything that is not a score type is left alone."""
    if not summary or ' · ' not in summary:
        return summary
    head, _, rest = summary.partition(' · ')
    return rest.strip() if head.strip().lower() in _SCORE_TYPES else summary


app.jinja_env.filters['clean_play_text'] = clean_play_text
app.jinja_env.filters['drive_detail'] = drive_detail


@app.context_processor
def inject_seasons():
    return dict(current_season=CURRENT_SEASON, upcoming_season=UPCOMING_SEASON)

@app.context_processor
def inject_ticker():
    # A ticker failure should never take down page rendering
    try:
        # The scores ticker adds no value on the head-to-head compare tool, and
        # its game list distracts from that focused view — hide it there.
        if request.path.startswith('/compare'):
            return dict(ticker=None)
        return dict(ticker=get_ticker_data())
    except Exception:
        return dict(ticker=None)

# ── Shared game-card plumbing ───────────────────────────────────────────────
# Column list used by every route that renders the game_card component (home
# page + /games hub). Keep build_game_card() in sync with this order. t1 is the
# home team, t2 the away team.
GAME_CARD_SELECT = '''
    g.id, g.home_team, g.home_points, g.away_team, g.away_points,
    g.week, g.season_type, g.notes, t1.logo_dark, t2.logo_dark,
    g.completed, g.start_date, COALESCE(g.start_time_tbd, 0),
    t1.color, t2.color
'''

# CFBD's `notes` field mixes two unrelated things: real event titles ("Aflac
# Kickoff", "ACC Championship", "Aer Lingus College Football Classic") and
# broadcast-window placeholders ("FLEX: 3:30 - 4:30pm OR 6 - 8pm ET start").
# For 2026 the placeholders dominate — 62 of 68 — and they are scheduling
# scaffolding, not the name of anything, so they should never surface as a
# game's title.
_BROADCAST_NOTE = re.compile(
    r'^(FLEX|EARLY|LATE|NIGHT|AFTERNOON|MORNING)\b|ET start|^Will be played', re.I)


def event_name(notes):
    """The note when it names an event, '' when it's a broadcast window."""
    n = (notes or '').strip()
    return '' if not n or _BROADCAST_NOTE.search(n) else n


def _iso_kickoff(start_date_raw):
    """Kickoff as an ISO 8601 timestamp for schema.org, or None.

    Separate from format_kickoff, which returns the human strings: structured
    data wants the machine form, and a date Google cannot parse is worse than
    no date at all."""
    if not start_date_raw:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(start_date_raw).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(ZoneInfo('America/New_York')).isoformat()
    except Exception:
        return None


def format_kickoff(start_date_raw, time_tbd):
    """Format a stored (UTC) start_date as an Eastern (date, time) pair for
    scheduled games. time is 'TBD' when CFBD hasn't set a kickoff yet, which is
    true for roughly half the schedule this far out."""
    if not start_date_raw:
        return ('Date TBD', 'TBD')
    try:
        dt = datetime.datetime.fromisoformat(str(start_date_raw).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        et = dt.astimezone(ZoneInfo('America/New_York'))
        date_str = et.strftime('%a, %b %-d')
        time_str = 'TBD' if time_tbd else et.strftime('%-I:%M %p ET')
        return (date_str, time_str)
    except Exception:
        return (str(start_date_raw)[:10], 'TBD')

def kickoff_et(start_date_raw):
    """The stored (UTC) kickoff as an Eastern datetime, or None. Separate from
    format_kickoff so callers can group and sort by the real instant instead of
    parsing the display string back out."""
    if not start_date_raw:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(start_date_raw).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(ZoneInfo('America/New_York'))
    except Exception:
        return None


def build_game_card(row, ap_weekly, rivalry_map):
    """Turn a GAME_CARD_SELECT row into the dict the game_card macro consumes.
    Handles both completed games (scores, winner) and scheduled ones (kickoff
    date/time, no score). `ap_weekly` is the season's (regular, final) poll map
    from get_ap_week_map — each team's rank is the poll in effect for THAT
    game's week (scheduled or final), not a single season-wide poll."""
    (gid, home, home_pts, away, away_pts, week, season_type, notes,
     home_logo, away_logo, completed, start_date, time_tbd,
     home_color, away_color) = row
    date_str, time_str = format_kickoff(start_date, time_tbd)
    et = kickoff_et(start_date)
    is_post = 'POST' in str(season_type or '').upper()
    ap = ap_asof(ap_weekly, week, is_post) if ap_weekly else {}
    return {
        'id': gid,
        'home': home, 'away': away,
        'home_pts': home_pts, 'away_pts': away_pts,
        'home_logo': home_logo, 'away_logo': away_logo,
        'home_color': home_color, 'away_color': away_color,
        'week': week, 'notes': event_name(notes),
        'completed': bool(completed),
        # In progress. /games only fills points once a game is FINAL, so the
        # live pass in pipeline/fetch_scores.py writes a score while leaving completed
        # at 0 — points on an uncompleted game is exactly "under way".
        'live': (not completed) and home_pts is not None and away_pts is not None,
        # Rank each team carried into this game — the weekly poll as-of its
        # week (upcoming games show ranks too once that week's poll is out).
        'home_rank': ap.get(home),
        'away_rank': ap.get(away),
        'rivalry': rivalry_map.get((home, away), '') if rivalry_map else '',
        'kickoff_date': date_str, 'kickoff_time': time_str,
        # Eastern calendar day, for grouping a week's slate by day. A CFB week
        # spans up to ten days, so the day — not the week — is the unit anyone
        # actually plans around.
        'day_key': et.strftime('%Y-%m-%d') if et else None,
        'day_name': et.strftime('%A') if et else 'Date TBD',
        'day_date': et.strftime('%b %-d') if et else '',
        'kickoff_hm': None if (time_tbd or not et) else et,
    }

# ── Which games are worth reading first ──────────────────────────────────
# The home slate is ordered by kickoff and nothing else, so a top-five meeting
# is drawn exactly like a 60-point FCS tune-up and the reader does the triage
# across ~86 identical rectangles. Both jobs the product is for — reading a
# matchup before kickoff, reading into a result after — start with WHICH game,
# and the page never answered that.
#
# Deliberately not a new data source: rank, rivalry and the forecast are all
# already on the card. This only decides what goes on top.
TOP_GAMES_N = 6

@data_cache.memoize(timeout=21600)
def forecast_record(season):
    """The Savant Forecast's season-to-date record, or None before it has one.

    PRODUCT principle 3 asks the site to say what its data does not know next
    to the number. The home page rendered a win probability 86 times and never
    once said how often the model is right; this is the figure that sentence
    needs. Reads only frozen, already-scored predictions, so it can never
    include a game the model is currently forecasting.
    """
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('SELECT COUNT(*), COALESCE(SUM(correct), 0) '
                    'FROM game_predictions WHERE season = %s AND scored = 1', (season,))
        total, correct = cur.fetchone()
    except Exception:
        return None
    finally:
        release_db(conn)
    if not total:
        return None
    return {'total': total, 'correct': int(correct),
            'pct': round(100.0 * int(correct) / total)}


# ── Game score ───────────────────────────────────────────────────────────
# One number per game for "how much does this game matter", used to order the
# home page's Top Games and to mark standouts on /games. Backend only for now:
# the weights are a judgement call, so they stay out of the UI until they have
# been lived with. Everything it reads is already known for every game.
HOME_TOP_N = 10

# Named stakes, checked in order; the first match wins.
_EVENT_POINTS = (
    ('National Championship', 120),
    ('Semifinal', 90),
    ('Quarterfinal', 70),
    ('First Round', 55),
    ('Championship', 50),      # conference title games
)


@data_cache.memoize(timeout=21600)
def game_score_context(season):
    """Team conference and Savant Net Rating maps for game_score.

    Conference comes from the teams table (games carry none). Early in a season
    too few teams have a Savant Rating to mean anything, so the previous
    season's ratings stand in until at least 40 teams are rated.
    """
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('SELECT name, conference FROM teams')
        conf_map = dict(cur.fetchall())
        net_map = {}
        for yr in (season, season - 1):
            cur.execute('SELECT team, net_rating FROM savant_ratings WHERE season = %s', (yr,))
            rows = cur.fetchall()
            if len(rows) >= 40:
                net_map = {t: n for t, n in rows if n is not None}
                break
        return conf_map, net_map
    except Exception:
        conn.rollback()
        return {}, {}
    finally:
        release_db(conn)


def game_score(g, forecast=None, conf_map=None, net_map=None):
    """How much a game matters, as a single comparable number.

    Parts, largest first:
      - AP rankings: ranked vs ranked scores 100 − (sum of ranks), so #1 vs #4
        (95) beats #18 vs #22 (60); one ranked team scores 45 − its rank.
      - Named stakes: playoff rounds and conference championships (55–120).
      - Rivalry: +20 for a game in the curated rivalries table.
      - Team strength: up to +16 from the two teams' average Savant Net Rating,
        which lifts strong unranked matchups early in a season.
      - Conference game: +12 when both teams share a conference (not
        independents); an FCS opponent costs 40 instead.
      - Closeness: a coin-flip forecast before kickoff is worth up to +24; after
        the final, a one-score margin is worth up to +20 and a 28-point
        blowout costs 12.
    """
    score = 0.0
    ar, hr = g.get('away_rank'), g.get('home_rank')
    if ar and hr:
        score += 100 - (ar + hr)
    elif ar or hr:
        score += 45 - (ar or hr)

    notes = g.get('notes') or ''
    for key, pts in _EVENT_POINTS:
        if key in notes:
            score += pts
            break
    else:
        if notes:
            score += 8          # a named showcase (kickoff classic, neutral-site event)

    if g.get('rivalry'):
        score += 20

    if net_map:
        hn, an = net_map.get(g['home']), net_map.get(g['away'])
        if hn is not None and an is not None:
            score += 0.8 * max(0.0, min(20.0, (hn + an) / 2))

    if conf_map:
        hc, ac = conf_map.get(g['home']), conf_map.get(g['away'])
        if hc is None or ac is None or hc in FCS_CONFS or ac in FCS_CONFS:
            score -= 40
        elif hc == ac and 'Independent' not in hc:
            score += 12

    if g.get('completed') and g.get('home_pts') is not None and g.get('away_pts') is not None:
        margin = abs(g['home_pts'] - g['away_pts'])
        # A finished blowout was not worth watching, whoever the favourite was.
        score += 20 if margin <= 3 else 12 if margin <= 8 else 5 if margin <= 14 else -12 if margin >= 28 else 0
    elif forecast is not None:
        score += 24 * max(0.0, 1 - 2 * abs(forecast - 0.5))
    return score


def rank_games(games, forecasts, season):
    """Every game in the slate, most important first (ties by kickoff)."""
    conf_map, net_map = game_score_context(season)
    return sorted(games, key=lambda g: (-game_score(g, forecasts.get(g['id']), conf_map, net_map),
                                        g.get('day_key') or '', g['id']))


def top_games(games, forecasts, limit=TOP_GAMES_N, season=None):
    """The standouts /games marks inside its day grid.

    Unlike the home page's top ten, this only returns games that genuinely
    stand out, so a quiet week marks nothing rather than six arbitrary games.
    """
    conf_map, net_map = game_score_context(season) if season else ({}, {})
    scored = [(game_score(g, forecasts.get(g['id']), conf_map, net_map), g) for g in games]
    scored = [x for x in scored if x[0] >= 30]
    if len(scored) < 3:
        return []
    scored.sort(key=lambda x: (-x[0], x[1].get('day_key') or '', x[1]['id']))
    return [g for _, g in scored[:limit]]

def _stored_quarters(cursor, game_id):
    """{'away': [...], 'home': [...]} points by period from a finished game's
    stored ESPN summary, or None."""
    cursor.execute('SELECT summary_gz FROM game_summaries WHERE game_id = %s', (game_id,))
    row = cursor.fetchone()
    if not row or not row[0]:
        return None
    comp = (json.loads(gzip.decompress(bytes(row[0]))).get('header') or {}).get('competitions') or [{}]
    out = {}
    for c in comp[0].get('competitors') or []:
        pts = []
        for ls in c.get('linescores') or []:
            try:
                pts.append(int(float(ls.get('displayValue', ls.get('value')))))
            except (TypeError, ValueError):
                pts.append(0)
        out[c.get('homeAway')] = pts
    return out if out.get('away') and out.get('home') else None


def _season_records(cursor, season, teams):
    """{team: 'W-L'} from a season's completed games, for the teams asked."""
    cursor.execute("""
        SELECT t, SUM(w), SUM(l) FROM (
            SELECT home_team AS t, (home_points > away_points)::int AS w, (home_points < away_points)::int AS l
              FROM games WHERE season = %(s)s AND completed = 1 AND home_team = ANY(%(t)s)
            UNION ALL
            SELECT away_team, (away_points > home_points)::int, (away_points < home_points)::int
              FROM games WHERE season = %(s)s AND completed = 1 AND away_team = ANY(%(t)s)
        ) x GROUP BY t""", {'s': season, 't': list(teams)})
    return {t: f'{w or 0}-{l or 0}' for t, w, l in cursor.fetchall()}


def _gotw_detail(cursor, season, g):
    """What the game of the week card shows beyond a game card: each side's
    colour as the game page hero paints it (white_knob, hero_pair), records,
    the forecast's margin and, once played, whether it called the winner and the
    score by quarter. A game in progress takes the live board's score, clock and
    field situation (memoized, the same one /api/live serves)."""
    ah, hh = team_hex(g.get('away_color'), '#5a2b2b'), team_hex(g.get('home_color'), '#2b3a55')
    ka, kh = white_knob(ah), white_knob(hh)
    pa, ph = hero_pair(ah, hh)
    out = {'ka': ka, 'ka2': shade(ka, 0.55), 'kh': kh, 'kh2': shade(kh, 0.55), 'pa': pa, 'ph': ph}
    rec = _season_records(cursor, season, (g['away'], g['home']))
    out['away_rec'], out['home_rec'] = rec.get(g['away'], ''), rec.get(g['home'], '')
    cursor.execute('SELECT predicted_margin FROM game_predictions WHERE game_id = %s', (g['id'],))
    row = cursor.fetchone()
    m = row[0] if row else None
    fav = g['home'] if g['home_p'] >= 0.5 else g['away']
    out['fc_line'] = '' if m is None else ('Toss-up' if abs(m) < 1.5 else f'{fav} by {abs(m):.0f}')
    if g['completed'] and g.get('home_pts') is not None and g.get('away_pts') is not None:
        out['called'] = (g['home_p'] >= 0.5) == (g['home_pts'] > g['away_pts'])
        out['quarters'] = _stored_quarters(cursor, g['id'])
    elif not g['completed']:
        b = (_live_board() or {}).get(str(g['id'])) or {}
        if b.get('state') == 'live' or g.get('live'):
            out['live'] = True
            out['clock'] = b.get('status') or 'Live'
            out['sit'] = b.get('sit')
            if b.get('home') is not None and b.get('away') is not None:
                out['home_pts'], out['away_pts'] = b['home'], b['away']
    return out


def _home_briefing(cursor, season, games, forecasts, top, pregame):
    """The home page's "week in one screen" panels. Every panel is optional:
    each is None/empty until its data exists (no ratings before week 1, no
    simulation before the first forecasts), and the template drops what is
    missing.

    The page stays on a finished week until the next slate is nearer (Sunday
    to about Tuesday), so once nothing with a forecast is left to play the game
    of the week and the upsets look back at the finished games, on the forecast
    each had before kickoff (`pregame`), instead of vanishing."""
    done = not any(not g['completed'] and g['id'] in forecasts for g in games)
    probs = pregame if done else forecasts
    cursor.execute('''SELECT s.team, s.net_rating, s.net_ranking, s.off_ranking, s.def_ranking,
                             COALESCE(t.logo_dark, t.logo)
                        FROM savant_ratings s JOIN teams t ON t.name = s.team
                       WHERE s.season = %s AND s.net_ranking IS NOT NULL
                       ORDER BY s.net_ranking''', (season,))
    sv_rows = cursor.fetchall()
    sv = {r[0]: int(r[2]) for r in sv_rows}
    logos = {r[0]: r[5] for r in sv_rows}
    top8 = [dict(team=r[0], net=r[1], rank=r[2], logo=r[5],
                 sub=f'Offense {landscape.ordinal(r[3])}, defense {landscape.ordinal(r[4])}' if r[3] and r[4] else '')
            for r in sv_rows[:8]]

    # Game of the week: the top-ranked game still to be played, with a forecast
    # (or, once the slate is done, the top-ranked finished one).
    gotw = next((g for g in top if bool(g['completed']) == done and g['id'] in probs), None)
    if gotw:
        # The same pair the game card's edge draws, so the two never disagree.
        a, h = forecast_pair(team_hex(gotw.get('away_color'), '#5a2b2b'),
                             team_hex(gotw.get('home_color'), '#2b3a55'))
        hp = probs[gotw['id']]
        gotw = dict(gotw, a_col=a, h_col=h, home_p=hp, away_p=1 - hp)
        try:
            gotw.update(_gotw_detail(cursor, season, gotw))
        except Exception:
            cursor.connection.rollback()
            app.logger.exception('game of the week detail')

    # Upset watch: the best chance to beat a team ranked above you, by the
    # ranking beside names (the committee's once out, else the AP; ranked beats unranked) or, against a Savant top-25 team, by Savant
    # Rating. A game counts once, under whichever ranking gives the underdog
    # the bigger chance, so a favourite by both rankings is never the "upset".
    # Once the slate is done it lists the games the underdog actually won,
    # biggest upset (smallest pre-game chance) first.
    upsets = []
    for g in games:
        p = probs.get(g['id'])
        if p is None or bool(g['completed']) != done:
            continue
        favs = []
        rh, ra = g.get('home_rank'), g.get('away_rank')
        if rh or ra:
            favs.append('home' if rh and (not ra or rh < ra) else 'away')
        sh, sa = sv.get(g['home'], 999), sv.get(g['away'], 999)
        if min(sh, sa) <= 25:
            favs.append('home' if sh < sa else 'away')
        best = None
        for fav in favs:
            dog = 'away' if fav == 'home' else 'home'
            chance = p if dog == 'home' else 1 - p
            if best is None or chance > best['chance'] + 1e-9:
                best = dict(dog=g[dog], fav=g[fav], chance=chance, dog_home=dog == 'home',
                            dog_rank=g.get(dog + '_rank'), fav_rank=g.get(fav + '_rank'),
                            dog_logo=g.get(dog + '_logo'), id=g['id'],
                            sv=(f'Savant {landscape.ordinal(sv[g[dog]])} vs {landscape.ordinal(sv[g[fav]])}, '
                                if g[dog] in sv and g[fav] in sv else ''),
                            when=f"{(g.get('kickoff_date') or '').split(', ')[0]} {g.get('kickoff_time') or ''}".strip(),
                            pts=(g.get(dog + '_pts') or 0, g.get(fav + '_pts') or 0))
        if best and done:
            if best['pts'][0] <= best['pts'][1]:
                continue
            best['when'] = 'won {}–{}'.format(*best['pts'])
        if best:
            upsets.append(best)
    upsets.sort(key=lambda u: u['chance'] if done else -u['chance'])

    # Polls vs. the numbers: ranked teams (CFP once out, else AP) the rating rates
    # lowest relative to their spot, and Savant top-25 teams the poll has well below their rating.
    ap = get_team_ranks(cursor, season)
    over = sorted((dict(team=t, ap=r, svr=sv[t]) for t, r in ap.items() if t in sv and sv[t] > r),
                  key=lambda x: -(x['svr'] - x['ap']))[:3]
    under = [dict(team=r[0], ap=ap.get(r[0]), svr=sv[r[0]]) for r in sv_rows[:25]
             if not ap.get(r[0]) or ap[r[0]] - sv[r[0]] >= 8][:3]
    for x in over + under:
        x['logo'] = logos.get(x['team'])
        x['svr_txt'] = landscape.ordinal(x['svr'])

    sim = _pool_store_get(f'simulator:{season}')
    odds = []
    # Playoff odds until the committee sets the field; then everyone shown is
    # in, so the card turns to the odds of winning it.
    odds_key = 'title' if sim and sim.get('set') else 'cfp'
    if sim:
        top = sorted(sim['teams'], key=lambda t: -t[odds_key])[:8]
        cursor.execute('SELECT name, COALESCE(logo_dark, logo) FROM teams WHERE name = ANY(%s)',
                       ([t['team'] for t in top],))
        lg = dict(cursor.fetchall())
        odds = [dict(team=t['team'], cfp=t[odds_key], logo=lg.get(t['team'])) for t in top]

    movers = _savant_movers(season, n=4)
    if movers:
        for k in ('up', 'down'):
            for m in movers[k]:
                m['move'] = f"{landscape.ordinal(m['prev_rank'])} to {landscape.ordinal(m['rank'])}"
    return dict(top8=top8, n_rated=len(sv_rows), gotw=gotw, upsets=upsets[:5], slate_done=done,
                polls_over=over, polls_under=under if over else [], odds=odds, odds_title=odds_key == 'title',
                movers=movers, record=forecast_record(season))


@app.route('/')
@app.route('/week/<int:week>/<season_type>')
# query_string=True so ?leaders=<year> caches as its own entry — without it the
# first-rendered leaders season would be served for every other choice.
@cache.cached(timeout=21600, query_string=True)
def home(week=None, season_type='regular'):
    conn = get_db()
    try:
        cursor = conn.cursor()
        ap_rankings = get_team_ranks(cursor)                   # CFP once out, else final AP (leaders/ticker)
        # The home page opens on the ACTIVE season's current slate, not on the
        # last season that produced stats. CURRENT_SEASON only advances once a
        # season has results, so in-season it points a year behind: on the
        # opening Saturday it showed last January's playoff instead of the
        # games being played. forward_season() follows the pipeline's own
        # notion of the active year as soon as it has a schedule.
        home_season = forward_season()
        ap_weekly = get_rank_week_map(cursor, home_season)      # per-week (CFP over AP), for game cards
        rank_poll = team_rank_poll(cursor, home_season)

        # Every week with a schedule, not just completed ones — otherwise the
        # picker is empty for a season that has not finished a game yet.
        cursor.execute('''
            SELECT week, season_type FROM (
                SELECT DISTINCT week, season_type,
                    CASE WHEN season_type = 'SeasonType.POSTSEASON' THEN 0 ELSE 1 END as sort_order
                FROM games WHERE season = %s
            ) sub
            ORDER BY sort_order, week DESC
        ''', (home_season,))
        all_weeks = cursor.fetchall()

        if week is None:
            week, _stype = current_slate_week(cursor, home_season)
            season_type = 'postseason' if 'POSTSEASON' in _stype else 'regular'

        db_season_type = 'SeasonType.POSTSEASON' if season_type == 'postseason' else 'SeasonType.REGULAR'

        # No completed filter: a week in progress is mostly unplayed, and the
        # cards already render scheduled, live and final states.
        cursor.execute(f'''
            SELECT {GAME_CARD_SELECT}
            FROM games g
            LEFT JOIN teams t1 ON g.home_team = t1.name
            LEFT JOIN teams t2 ON g.away_team = t2.name
            WHERE g.season = %s AND g.week = %s AND g.season_type = %s
            ORDER BY CASE WHEN g.notes LIKE '%%National Championship%%' THEN 1
                          WHEN g.notes LIKE '%%Semifinal%%' THEN 2
                          WHEN g.notes LIKE '%%Quarterfinal%%' THEN 3
                          WHEN g.notes LIKE '%%First Round%%' THEN 4
                          WHEN g.notes LIKE '%%Conference Championship%%' THEN 5
                          ELSE 6 END,
                     g.start_date, g.id
        ''', (home_season, week, db_season_type))
        raw_games = cursor.fetchall()

        # One query for the whole rivalries table instead of one per game (N+1 fix)
        rivalry_map = get_rivalry_map(cursor)
        games = [build_game_card(row, ap_weekly, rivalry_map) for row in raw_games]

        label_order = ['National Championship','Semifinal','Quarterfinal','First Round','Conference Championships','Bowl Games']
        grouped_games = OrderedDict((label, []) for label in label_order)
        for game in games:
            grouped_games[get_game_label(game['notes'])].append(game)
        grouped_games = {k: v for k, v in grouped_games.items() if v}

        # Leaders are stats-derived, so they run on their own season picker
        # rather than following the games column — the season being played has
        # no stat lines until games are recorded, and forcing them to match
        # would just empty the panel.
        leader_seasons = get_available_seasons()
        _req_leaders = request.args.get('leaders', type=int)
        leaders_season = _req_leaders if _req_leaders in leader_seasons else CURRENT_SEASON
        leaders = get_cached_season_leaders(leaders_season)

        # Savant Forecast for these cards — the same two batched reads /games
        # makes. The card reserves a slot for the forecast in every state, so
        # without this the home grid would render that slot empty on every card
        # and the two pages would disagree about what a game card shows.
        # `pregame` keeps the finished games' forecasts too, graded or not (the
        # Sunday cron grades them hours after the last game ends), for the
        # briefing's look back at a finished slate.
        pregame = {}
        if games:
            try:
                cursor.execute('SELECT game_id, home_prob FROM game_predictions '
                               'WHERE game_id = ANY(%s) AND home_prob IS NOT NULL',
                               ([g['id'] for g in games],))
                pregame = dict(cursor.fetchall())
            except Exception:
                conn.rollback()   # table absent on a fresh DB — no chips
        forecasts = {g['id']: pregame[g['id']] for g in games
                     if not g['completed'] and g['id'] in pregame}
        completed_forecasts = get_frozen_forecasts(cursor, [g['id'] for g in games if g['completed']])

        # The home page shows the week's most important games rather than all
        # ~86, so the games column stays in proportion to the leaders rail.
        # The full slate lives on /games.
        top = rank_games(games, forecasts, home_season)[:HOME_TOP_N]

        # Live count of FBS teams for the hero pill, so it stays accurate
        # through realignment instead of a hardcoded "130+".
        cursor.execute('SELECT COUNT(*) FROM teams WHERE conference NOT IN %s', (FCS_CONFS,))
        fbs_team_count = cursor.fetchone()[0]
        # Drive tracking lives on the game page (Drives tab); point the hero
        # pill at the most prominent recent game rather than an unrelated page.
        featured_game_id = top[0]['id'] if top else None
        briefing = _home_briefing(cursor, home_season, games, forecasts, top, pregame)
        # Regular season only: the postseason view is already grouped by round,
        # which is a stronger ordering than anything this would compute.

    finally:
        release_db(conn)
    return render_template('home.html',
        games=games, top_games=top, all_weeks=all_weeks, rank_poll=rank_poll,
        selected_week=week, season_type=season_type,
        home_season=home_season,
        # "Results" only once the whole slate is in the books; a week still
        # being played is a schedule, not a set of results.
        week_complete=bool(games) and all(g['completed'] for g in games),
        leaders=leaders, ap_rankings=ap_rankings,
        forecasts=forecasts, completed_forecasts=completed_forecasts,
        leaders_season=leaders_season, leader_seasons=leader_seasons,
        fbs_team_count=fbs_team_count, featured_game_id=featured_game_id,
        n_seasons=len(leader_seasons), **briefing)

@app.route('/games')
@cache.cached(timeout=21600, query_string=True)
def games_hub():
    """Full-season games hub: browse every game (completed 2025 + upcoming
    2026) by season and week, with a conference filter and a team filter that
    switches to a team's whole-season schedule. Reuses the home page's
    game_card component so completed and scheduled games look consistent."""
    conn = get_db()
    try:
        cursor = conn.cursor()

        cursor.execute('SELECT DISTINCT season FROM games ORDER BY season DESC')
        seasons = [r[0] for r in cursor.fetchall()]
        if not seasons:
            seasons = [2026]
        # Default to the newest season — this far out that's the upcoming 2026 slate.
        season = request.args.get('season', type=int)
        if season not in seasons:
            season = seasons[0]

        # Weeks available for the chosen season (regular first, then bowls,
        # then the playoff). DISTINCT requires ORDER BY cols to be selected;
        # 'SeasonType.REGULAR' sorts after 'SeasonType.POSTSEASON', so DESC
        # puts regular weeks first. The postseason is one CFBD week, split here
        # into bowls and CFP (false sorts before true).
        cursor.execute(f'''
            SELECT DISTINCT g.week, g.season_type,
                   g.season_type = 'SeasonType.POSTSEASON' AND {_CFP_SQL} AS cfp
            FROM games g WHERE g.season = %s
            ORDER BY g.season_type DESC, g.week, cfp
        ''', (season,))
        week_options = []
        for w, st, cfp in cursor.fetchall():
            if cfp:
                week_options.append({'week': w, 'stype': 'cfp', 'short': 'CFP',
                                     'label': 'College Football Playoff'})
            elif 'POSTSEASON' in (st or ''):
                week_options.append({'week': w, 'stype': 'postseason', 'short': 'Bowls',
                                     'label': 'Bowl Games'})
            else:
                week_options.append({'week': w, 'stype': 'regular', 'short': w,
                                     'label': f'Week {w}'})

        sel_week = request.args.get('week', type=int)
        sel_stype = request.args.get('stype', 'regular')
        match = next((o for o in week_options
                      if o['week'] == sel_week and o['stype'] == sel_stype), None)
        if not match:
            # Open on the slate actually being played, the same week the
            # sitewide ticker shows. These used to disagree: the ticker ran on
            # current_slate_week() while this hardcoded Week 1, so arriving here
            # from the home page mid-season showed last week's finals under a
            # heading that contradicted the ticker 150px above it.
            #
            # Week 0 is a real week and gets its own tab, but it is a handful of
            # August games, so it stays a floor rather than a landing week.
            _cur, _cst = current_slate_week(cursor, season)
            _cur_stype = 'postseason' if 'POSTSEASON' in (_cst or '') else 'regular'
            if _cur_stype == 'regular':
                _cur = max(_cur or 1, 1)
            else:
                # Bowls and CFP share the week; land on whichever owns the
                # nearest kickoff.
                cursor.execute(f'''
                    SELECT {_CFP_SQL} FROM games g
                     WHERE g.season = %s AND g.season_type = 'SeasonType.POSTSEASON'
                       AND g.start_date IS NOT NULL AND g.start_date <> ''
                     ORDER BY ABS(EXTRACT(EPOCH FROM (g.start_date::timestamptz - now())))
                     LIMIT 1
                ''', (season,))
                _row = cursor.fetchone()
                if _row and _row[0]:
                    _cur_stype = 'cfp'
            match = (next((o for o in week_options
                           if o['stype'] == _cur_stype and o['week'] == _cur), None)
                     or next((o for o in week_options
                              if o['stype'] == 'regular' and o['week'] == 1), None)
                     or (week_options[0] if week_options
                         else {'week': 1, 'stype': 'regular', 'label': 'Week 1'}))
        sel_week, sel_stype = match['week'], match['stype']
        db_stype = 'SeasonType.REGULAR' if sel_stype == 'regular' else 'SeasonType.POSTSEASON'

        sel_conf = request.args.get('conf', '')
        sel_team = request.args.get('team', '')

        # Filter dropdown data — FBS conferences and every FBS team.
        cursor.execute('SELECT DISTINCT conference FROM teams WHERE conference NOT IN %s ORDER BY conference', (FCS_CONFS,))
        conferences = [r[0] for r in cursor.fetchall() if r[0]]
        cursor.execute('SELECT name FROM teams WHERE conference NOT IN %s ORDER BY name', (FCS_CONFS,))
        team_names = [r[0] for r in cursor.fetchall()]

        # A team selection shows that team's full-season schedule (weeks stop
        # applying); otherwise browse the selected week, optionally by conference.
        where = ['g.season = %s']
        params = [season]
        if sel_team:
            where.append('(g.home_team = %s OR g.away_team = %s)')
            params += [sel_team, sel_team]
        else:
            where.append('g.week = %s AND g.season_type = %s')
            params += [sel_week, db_stype]
            if sel_stype == 'cfp':
                where.append(_CFP_SQL)
            elif sel_stype == 'postseason':
                where.append(f'NOT {_CFP_SQL}')
            if sel_conf:
                where.append('(t1.conference = %s OR t2.conference = %s)')
                params += [sel_conf, sel_conf]

        cursor.execute(f'''
            SELECT {GAME_CARD_SELECT}
            FROM games g
            LEFT JOIN teams t1 ON g.home_team = t1.name
            LEFT JOIN teams t2 ON g.away_team = t2.name
            WHERE {' AND '.join(where)}
            ORDER BY g.start_date NULLS LAST, g.id
        ''', params)
        raw_games = cursor.fetchall()

        rivalry_map = get_rivalry_map(cursor)
        ap_weekly = get_rank_week_map(cursor, season)   # CFP over AP, as of each game's week
        games = [build_game_card(row, ap_weekly, rivalry_map) for row in raw_games]

        # ── Group the slate by day ──────────────────────────────────────
        # A week spans up to ten days (2026 week 1 runs Aug 29 - Sep 7), so one
        # flat grid makes the reader check each card's corner to see what day
        # it is. Games already arrive ordered by start_date, so a single pass
        # groups them. Skipped for a team view, where the schedule is one game
        # per day and a header per card would be pure overhead.
        day_groups = []
        if not sel_team:
            for key, grp in groupby(games, key=lambda g: g['day_key']):
                grp = list(grp)
                # Kickoff window: the shape of the day at a glance — a Saturday
                # running noon to midnight reads very differently from a
                # three-game Thursday night. Only games with a confirmed time
                # count; roughly half the slate is still TBD this far out.
                times = sorted(g['kickoff_hm'] for g in grp if g['kickoff_hm'])
                window = ''
                if times:
                    first, last = times[0], times[-1]
                    fmt = lambda d: d.strftime('%-I:%M %p')
                    window = fmt(first) if first == last else f'{fmt(first)} – {fmt(last)} ET'
                    if first == last:
                        window += ' ET'
                day_groups.append({
                    'key': key,
                    'name': grp[0]['day_name'],
                    'date': grp[0]['day_date'],
                    'games': grp,
                    'count': len(grp),
                    'window': window,
                    # When every game that day is a named event — bowl season —
                    # the name IS the game's identity and leads the card. It can
                    # only sit on top when they all have one; a single titled
                    # card in a row of unnamed ones would push its matchup out
                    # of line, so mixed days show the name at the foot instead.
                    'titles_lead': all(g['notes'] for g in grp),
                })

        # Savant Forecast chips for upcoming games — one batch read of the
        # precomputed predictions (pipeline/predict_games.py), keyed by game id.
        forecasts = {}
        upcoming_ids = [g['id'] for g in games if not g['completed']]
        if upcoming_ids:
            try:
                cursor.execute('SELECT game_id, home_prob FROM game_predictions '
                               'WHERE game_id = ANY(%s) AND scored = 0', (upcoming_ids,))
                forecasts = {gid: p for gid, p in cursor.fetchall() if p is not None}
            except Exception:
                conn.rollback()   # table absent on a fresh DB — no chips

        # Frozen forecast for every completed card on this view (favorite %,
        # margin, and whether it hit) — the upset chip is derived from it.
        completed_ids = [g['id'] for g in games if g['completed']]
        completed_forecasts = get_frozen_forecasts(cursor, completed_ids)

        # Upsets among EXACTLY the games in the current view — derived from the
        # same cards + forecasts the grid renders, so the section always matches
        # what's listed (respects the week/conference/team filters). Previously
        # this queried MAX(week) independently and could show week 15's upsets
        # over a week-1 grid.
        week_upsets = []
        for g in games:
            f = completed_forecasts.get(g['id'])
            if not (g['completed'] and f and f['is_upset']):
                continue
            home_won = (g['home_pts'] or 0) > (g['away_pts'] or 0)
            week_upsets.append({
                'id': g['id'], 'favorite': f['favorite'], 'fav_prob': f['fav_prob'],
                'winner': g['home'] if home_won else g['away'],
                'winner_logo': g['home_logo'] if home_won else g['away_logo'],
            })
        week_upsets.sort(key=lambda u: u['fav_prob'], reverse=True)   # biggest surprise first

        # Label the section to match the view, so header and contents agree.
        upsets_label = sel_team or match['label']
    finally:
        release_db(conn)

    # Same scorer the home page promotes with. No band here — the day grouping
    # is this page's organising idea and a second one would compete with it —
    # but marking the standouts gives a long Saturday some tiers.
    top_ids = {g['id'] for g in top_games(games, forecasts, season=season)}

    return render_template('games.html',
        games=games, day_groups=day_groups, seasons=seasons, season=season, forecasts=forecasts,
        completed_forecasts=completed_forecasts, top_ids=top_ids,
        forecast_record=forecast_record(season),
        week_upsets=week_upsets, upsets_label=upsets_label,
        week_options=week_options, sel_week=sel_week, sel_stype=sel_stype,
        conferences=conferences, team_names=team_names,
        sel_conf=sel_conf, sel_team=sel_team)

# ── Search ──────────────────────────────────────────────────────────────────
# Fan shorthand no column holds: the database stores "Alabama", people type
# "bama". Only unambiguous shorthands belong here — "osu" is deliberately absent
# because three programs answer to it, and the abbreviation column already
# resolves those.
_SEARCH_ALIASES = {
    'bama': 'Alabama', 'roll tide': 'Alabama', 'uga': 'Georgia',
    'tamu': 'Texas A&M', 'a&m': 'Texas A&M', 'pitt': 'Pittsburgh',
    'unc': 'North Carolina', 'mizzou': 'Missouri', 'cal': 'California',
    'vt': 'Virginia Tech', 'wvu': 'West Virginia', 'psu': 'Penn State',
    'fsu': 'Florida State', 'jmu': 'James Madison', 'nova': 'Villanova',
    'the u': 'Miami', 'nd': 'Notre Dame',
}

# Word-level fixes so "ohio st" reaches "Ohio State".
_SEARCH_WORD_FIXES = {'st': 'state', 'st.': 'state', 'univ': 'university', 'univ.': 'university'}


def _search_terms(q):
    """(as typed, normalised) — both are searched, so normalising never loses a
    literal match."""
    raw = ' '.join(q.split())
    low = raw.lower()
    if low in _SEARCH_ALIASES:
        return raw, _SEARCH_ALIASES[low]
    norm = ' '.join(_SEARCH_WORD_FIXES.get(w, w) for w in low.split())
    return raw, (norm if norm != low else raw)


def _search_params(q, n):
    """ILIKE patterns for both forms of the query, for the ranking CASEs below."""
    return {
        'q': q, 'n': n,
        'qpre': f'{q}%', 'npre': f'{n}%',
        'qword': f'% {q}%', 'nword': f'% {n}%',
        'qsub': f'%{q}%', 'nsub': f'%{n}%',
    }


def _search_teams(cursor, q, n, limit=10):
    """Teams, best match first: exact name/abbreviation/slug, then prefix, then
    a match at a word start, then anywhere."""
    p = _search_params(q, n)
    p['fcs'] = list(FCS_CONFS)
    p['limit'] = limit
    cursor.execute('''
        SELECT name, conference, logo_dark, color,
               CASE WHEN LOWER(name) IN (LOWER(%(q)s), LOWER(%(n)s))
                      OR LOWER(abbreviation) = LOWER(%(q)s)
                      OR LOWER(slug) = LOWER(%(q)s)              THEN 0
                    WHEN name ILIKE %(qpre)s OR name ILIKE %(npre)s
                      OR abbreviation ILIKE %(qpre)s             THEN 1
                    WHEN name ILIKE %(qword)s OR name ILIKE %(nword)s THEN 2
                    ELSE 3 END AS rank
        FROM teams
        WHERE (name ILIKE %(qsub)s OR name ILIKE %(nsub)s
               OR abbreviation ILIKE %(qsub)s OR slug ILIKE %(qsub)s)
          AND conference IS NOT NULL AND conference <> ALL(%(fcs)s)
        ORDER BY rank, name
        LIMIT %(limit)s
    ''', p)
    return [{'name': r[0], 'conference': r[1], 'logo': r[2], 'color': r[3], 'rank': r[4]}
            for r in cursor.fetchall()]


def _snorm(s):
    """Python mirror of the search_norm() SQL function."""
    import unicodedata
    s = unicodedata.normalize('NFKD', s or '').encode('ascii', 'ignore').decode().lower()
    s = re.sub(r"[.'’]", '', s)
    return ' '.join(re.sub(r'[^a-z0-9]+', ' ', s).split())


def _search_players(cursor, q, n=None, limit=50, positions=None):
    """Players, best match first.

    Every word typed must start a word of the player's name or his team, in
    any order — "mendoza fernando" and "smith indiana" both work — except that
    a word of five letters or more may also sit inside a name. Short
    substrings are coincidences: "lsu" must not find two receivers named
    Alsup. Names are compared folded ("jose" finds José, "dj" finds D.J.).
    When nothing matches, a trigram similarity pass catches typos
    ("mendosa"); those rows carry fuzzy=True.

    Ranking: exact full name, last-name prefix, full-name prefix, all words in
    the name, then team-assisted or inside-a-name matches; among equals, a
    trophy winner, then a drafted player, then someone on a current roster.
    """
    toks = _snorm(q).split()
    if not toks:
        return []
    full = ' '.join(toks)
    N = 'p.search_name'
    params = {'full': full, 'fullpre': full + '%', 'limit': limit, 'pos': list(positions or [])}
    longs = [t for t in toks if len(t) >= 3]
    # Candidate filter the indexes can answer: a trigram hit on any 3+ letter
    # word, else a first/last-name prefix for a short query ("dj", "ma").
    if longs:
        cand = ' OR '.join(f'{N} LIKE %(c{i})s' for i in range(len(longs)))
        params.update({f'c{i}': f'%{t}%' for i, t in enumerate(longs)})
    else:
        cand = 'p.search_last LIKE %(p0)s OR p.search_first LIKE %(p0)s'
        params['p0'] = toks[0] + '%'
    checks, in_name = [], []
    for i, t in enumerate(toks):
        params[f'w{i}'] = r'(^| )' + re.escape(t)
        alt = f' OR s.n LIKE %(s{i})s' if len(t) >= 5 else ''
        if alt:
            params[f's{i}'] = f'%{t}%'
        checks.append(f"(s.n ~ %(w{i})s OR s.tn ~ %(w{i})s{alt})")
        in_name.append(f's.n ~ %(w{i})s')
    pos_sql = 'AND p.position = ANY(%(pos)s)' if positions else ''
    select = f"""
        SELECT p.id, p.first_name, p.last_name, p.team, p.position,
               p.jersey, p.headshot, t.conference, t.logo_dark,
               p.active_2026, p.year, {{rank}} AS rank
        FROM players p
        INNER JOIN teams t ON p.team = t.name
        CROSS JOIN LATERAL (SELECT p.search_name AS n, p.search_last AS ln, p.search_team AS tn) s
        LEFT JOIN (SELECT player_id, count(*) AS n FROM awards GROUP BY player_id) aw ON aw.player_id = p.id
        WHERE {{where}} {pos_sql}
        ORDER BY {{order}}
                 aw.n DESC NULLS LAST,
                 (p.nfl_status = 'drafted') DESC,
                 COALESCE(p.active_2026, 0) DESC,
                 (p.headshot IS NOT NULL) DESC,
                 p.last_name, p.first_name
        LIMIT %(limit)s"""
    rank = f"""CASE WHEN s.n = %(full)s THEN 0
                    WHEN s.ln LIKE %(fullpre)s THEN 1
                    WHEN s.n LIKE %(fullpre)s THEN 2
                    WHEN {' AND '.join(in_name)} THEN 3
                    ELSE 4 END"""
    where = f'({cand})' if (len(toks) == 1 and not longs) else f"({cand}) AND {' AND '.join(checks)}"
    cursor.execute(select.format(rank=rank, where=where, order='rank,'), params)
    rows = cursor.fetchall()
    fuzzy = False
    if not rows and len(full) >= 4 and SEARCH_INDEXED:
        # Typos: the closest names by trigram word-similarity.
        cursor.execute(select.format(rank='5', where=f'%(full)s <%% {N}',
                                     order='word_similarity(%(full)s, s.n) DESC,'), params)
        rows, fuzzy = cursor.fetchall(), True
    return [{'id': r[0], 'first': r[1], 'last': r[2], 'team': r[3], 'pos': r[4],
             'jersey': r[5], 'headshot': r[6], 'conference': r[7], 'logo': r[8],
             'active': r[9], 'year': r[10], 'rank': r[11], 'fuzzy': fuzzy} for r in rows]



# The figures a search result leads with, per position group: the first is the
# headline (and the one ranked), the rest fill out the line. Offensive linemen
# have no individual stats, so their cards fall back to height and weight.
SEARCH_LEAD = {
    'QB': [('passing', 'YDS', 'pass yds'), ('passing', 'TD', 'TD'), ('passing', 'INT', 'INT')],
    'RB': [('rushing', 'YDS', 'rush yds'), ('rushing', 'TD', 'TD'), ('rushing', 'YPC', 'YPC')],
    'REC': [('receiving', 'YDS', 'rec yds'), ('receiving', 'REC', 'rec'), ('receiving', 'TD', 'TD')],
    'FRONT': [('defensive', 'TOT', 'tackles'), ('defensive', 'SACKS', 'sacks'), ('defensive', 'TFL', 'TFL')],
    'DB': [('defensive', 'TOT', 'tackles'), ('interceptions', 'INT', 'INT'), ('defensive', 'PD', 'PD')],
    'K': [('kicking', 'FGM', 'FG made'), ('kicking', 'PCT', 'FG %'), ('kicking', 'LONG', 'long')],
    'P': [('punting', 'YPP', 'yds/punt'), ('punting', 'NO', 'punts'), ('punting', 'LONG', 'long')],
}
_SEARCH_POS_GROUP = {'QB': 'QB', 'RB': 'RB', 'FB': 'RB', 'WR': 'REC', 'TE': 'REC', 'K': 'K', 'PK': 'K', 'P': 'P',
                     'CB': 'DB', 'S': 'DB', 'DB': 'DB', 'FS': 'DB', 'SS': 'DB'}
_SEARCH_NO_STATS = {'OL', 'OT', 'OG', 'C', 'G', 'T', 'LS', None, ''}
_SEARCH_CLASS = {'1': 'Freshman', '2': 'Sophomore', '3': 'Junior', '4': 'Senior', '5': 'Senior'}


def _search_fmt(v):
    v = float(v)
    return f'{v:,.0f}' if v == int(v) else f'{v:.1f}'


@data_cache.memoize(timeout=21600)
def _search_rank_pools(season):
    """{(category, stat_type): every FBS player's figure, ascending} for the
    stats SEARCH_LEAD ranks, one query per season, so a result's FBS rank is a
    bisect. Counting live per result cost ~1s for a page of 50 (the defensive
    pools run to ~5,000 players each)."""
    keys = sorted({(c, t) for lead in SEARCH_LEAD.values() for c, t, _ in lead[:1]})
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('''SELECT category, stat_type, MAX(stat) FROM player_stats
                        WHERE season = %s AND (category, stat_type) IN %s
                          AND conference <> ALL(%s) AND stat IS NOT NULL
                        GROUP BY category, stat_type, player_id''',
                    (season, tuple(keys), list(FCS_CONFS)))
        pools = {}
        for c, t, v in cur.fetchall():
            pools.setdefault((c, t), []).append(float(v))
        return {k: sorted(v) for k, v in pools.items()}
    finally:
        release_db(conn)


def _search_enrich_players(cursor, players, ranks=True):
    """Add what a rich result card shows: team colour, height/weight, class or
    the years a former player played, the position's headline figures from the
    player's latest season, and that headline's FBS rank (ranks=True; only
    worth showing inside the top 100, so `rank` is None beyond that).

    Batched: two queries for the whole result list, plus the cached rank
    pools of each season involved (_search_rank_pools)."""
    if not players:
        return players
    ids = [p['id'] for p in players]
    sids = [str(i) for i in ids]
    cursor.execute('''SELECT p.id, p.height, p.weight, t.color FROM players p
                      LEFT JOIN teams t ON t.name = p.team WHERE p.id = ANY(%s)''', (ids,))
    bio = {r[0]: r[1:] for r in cursor.fetchall()}
    cursor.execute('''
        SELECT ps.player_id, m.lo, m.hi, ps.category, ps.stat_type, ps.stat
          FROM (SELECT player_id, MIN(season) lo, MAX(season) hi FROM player_stats
                 WHERE player_id = ANY(%s) GROUP BY player_id) m
          JOIN player_stats ps ON ps.player_id = m.player_id AND ps.season = m.hi
    ''', (sids,))
    span, stats = {}, {}
    for pid, lo, hi, cat, st, v in cursor.fetchall():
        span[pid] = (lo, hi)
        stats[(pid, cat, st)] = v
    want = []
    for p in players:
        h, w, c = bio.get(p['id'], (None, None, None))
        lo, hi = span.get(str(p['id']), (None, None))
        p.update(height=h, weight=w, color=team_hex(c, '#5d6268'), first_season=lo, season=hi,
                 klass=_SEARCH_CLASS.get(str(p.get('year') or '')), lead=[], rank=None)
        group = _SEARCH_POS_GROUP.get(p['pos']) or (None if p['pos'] in _SEARCH_NO_STATS else 'FRONT')
        for cat, st, label in SEARCH_LEAD.get(group, []):
            v = stats.get((str(p['id']), cat, st))
            if v is not None:
                p['lead'].append({'value': _search_fmt(v), 'label': label})
                if len(p['lead']) == 1 and ranks:
                    want.append((hi, cat, st, float(v), p))
    for season, cat, st, v, p in want:
        pool = _search_rank_pools(season).get((cat, st), [])
        r = len(pool) - bisect.bisect_right(pool, v) + 1     # players strictly ahead, plus one
        p['rank'] = r if r <= 100 else None
    return players


def _search_enrich_teams(cursor, teams, season):
    """Record, AP rank and Savant ranks for team results."""
    if not teams:
        return teams
    rows = {r['name']: r for rs in conference_standings(season).values() for r in rs}
    ap = get_team_ranks(cursor, season)
    cursor.execute('SELECT team, net_ranking, off_ranking, def_ranking FROM savant_ratings WHERE season = %s',
                   (season,))
    sv = {r[0]: r[1:] for r in cursor.fetchall()}
    for t in teams:
        r = rows.get(t['name'], {})
        net, off, dfn = sv.get(t['name'], (None, None, None))
        t.update(wins=r.get('wins'), losses=r.get('losses'), conf_wins=r.get('conf_wins'),
                 conf_losses=r.get('conf_losses'), ap=ap.get(t['name']),
                 svr=net, svr_off=off, svr_def=dfn, hex=team_hex(t.get('color'), '#5d6268'))
    return teams

def _search_rivalries(cursor, q, n, teams, limit=6):
    """Named rivalries matching the query, or belonging to a matched team —
    searching "Iron Bowl" should find it, and so should searching "Auburn"."""
    p = _search_params(q, n)
    p['limit'] = limit
    p['names'] = [t['name'] for t in teams[:3]] or ['']
    cursor.execute('''
        SELECT r.rivalry_name, r.team1, r.team2, t1.logo_dark, t2.logo_dark
        FROM rivalries r
        LEFT JOIN teams t1 ON t1.name = r.team1
        LEFT JOIN teams t2 ON t2.name = r.team2
        WHERE r.rivalry_name <> '' AND r.team1 < r.team2
          AND (r.rivalry_name ILIKE %(qsub)s
               OR r.rivalry_name ILIKE %(nsub)s
               OR r.team1 = ANY(%(names)s) OR r.team2 = ANY(%(names)s))
        ORDER BY (r.rivalry_name ILIKE %(qpre)s) DESC, r.rivalry_name
        LIMIT %(limit)s
    ''', p)
    return [{'name': r[0], 'team_a': r[1], 'team_b': r[2], 'logo_a': r[3], 'logo_b': r[4]}
            for r in cursor.fetchall()]


def _search_games(cursor, team, season):
    """The next game and the last result for a matched team — the two questions
    a fan searching a school most often arrives with."""
    if not team:
        return []
    out = []
    cursor.execute('''
        SELECT id, home_team, away_team, home_points, away_points, start_date, week, season
        FROM games
        WHERE completed = 1 AND (home_team = %s OR away_team = %s) AND season = %s
        ORDER BY start_date DESC NULLS LAST LIMIT 1
    ''', (team, team, season))
    row = cursor.fetchone()
    if row:
        out.append({'kind': 'Last game', 'id': row[0], 'home': row[1], 'away': row[2],
                    'hp': row[3], 'ap': row[4], 'date': row[5], 'week': row[6], 'season': row[7]})
    cursor.execute('''
        SELECT id, home_team, away_team, start_date, week, season
        FROM games
        WHERE completed = 0 AND (home_team = %s OR away_team = %s) AND season = %s
        ORDER BY start_date ASC NULLS LAST LIMIT 1
    ''', (team, team, season))
    row = cursor.fetchone()
    if row:
        out.insert(0, {'kind': 'Next game', 'id': row[0], 'home': row[1], 'away': row[2],
                       'hp': None, 'ap': None, 'date': row[3], 'week': row[4], 'season': row[5]})
    return out


@app.route('/search')
def search():
    q = request.args.get('q', '').strip()[:80]
    team_results, player_results, rivalry_results, game_results = [], [], [], []
    rank_poll = 'AP'
    if q:
        raw, norm = _search_terms(q)
        conn = get_db()
        try:
            cursor = conn.cursor()
            team_results = _search_teams(cursor, raw, norm)
            player_results = _search_players(cursor, raw, norm)
            if team_results and team_results[0]['rank'] <= 1:
                player_results = [p for p in player_results if not p['fuzzy']]
            rivalry_results = _search_rivalries(cursor, raw, norm, team_results)
            # Games only when one school clearly answers the query.
            top = team_results[0] if team_results and team_results[0]['rank'] <= 1 else None
            game_results = _search_games(cursor, top['name'] if top else None, CURRENT_SEASON)
            _search_enrich_players(cursor, player_results)
            _search_enrich_teams(cursor, team_results, CURRENT_SEASON)
            rank_poll = team_rank_poll(cursor, CURRENT_SEASON)
        finally:
            release_db(conn)
    # The tab that opens first is the one that answers the query: a school
    # searched by name ("texas", "bama") opens on teams, anything else on players.
    first_tab = 'teams' if team_results and (team_results[0]['rank'] <= 1 or not player_results) else (
        'players' if player_results else 'teams' if team_results else 'rivalries' if rivalry_results else 'players')
    return render_template('search.html', player_results=player_results,
                           team_results=team_results, rivalry_results=rivalry_results,
                           game_results=game_results, query=q, first_tab=first_tab,
                           season=CURRENT_SEASON, rank_poll=rank_poll)


@app.route('/leaderboards')
@app.route('/leaderboards/<category>')
@cache.cached(timeout=21600, query_string=True)  # 1 hour — view/team/qualified are part of the query string, so each combo caches separately
def leaderboards(category='passing'):
    if category not in PLAYER_COLUMNS:
        category = 'passing'

    conn = get_db()
    try:
        cursor = conn.cursor()

        season      = requested_season()
        conf_filter = request.args.get('conf', '')
        team_filter = request.args.get('team', '')
        pos_filter  = request.args.get('pos', '')
        min_filter  = request.args.get('min', '')
        sort_col    = request.args.get('sort', '')
        sort_dir    = request.args.get('dir', 'desc')
        sort_dir    = sort_dir if sort_dir in ('asc', 'desc') else 'desc'
        view        = request.args.get('view', 'standard')
        view        = view if view in ('standard', 'advanced') else 'standard'
        # A category with no advanced columns cannot serve that view; asking for
        # it by hand would otherwise render a table with no columns at all.
        if not PLAYER_COLUMNS[category].get('advanced'):
            view = 'standard'
        qualified   = request.args.get('qualified', '1') != '0'
        page_raw    = request.args.get('page', '1')
        # How each stat cell reads, and whether it is tinted. Both live in the
        # query string so the AJAX nav and the per-combination page cache treat
        # them like every other control.
        heat        = request.args.get('heat', '1') != '0'
        search_q    = request.args.get('q', '').strip()[:40]
        per_page    = _lb_per_page()

        cursor.execute('SELECT DISTINCT conference FROM teams WHERE conference IS NOT NULL ORDER BY conference')
        conferences = [r[0] for r in cursor.fetchall() if r[0] not in FCS_CONFS]
        all_teams = get_teams_by_conference(cursor)

        ap_rankings = get_team_ranks(cursor, season)
        players = []

        fcs_in = "','".join(FCS_CONFS)
        params = []
        conf_sql = ''
        if conf_filter:
            conf_sql = 'AND t.conference = %s'
            params.append(conf_filter)
        team_sql = ''
        if team_filter:
            team_sql = 'AND ps.team = %s'
            params.append(team_filter)
        pos_sql = ''
        if pos_filter in POSITION_GROUPS:
            pos_in = "','".join(POSITION_GROUPS[pos_filter])
            pos_sql = f"AND p.position IN ('{pos_in}')"

        # Qualification is a rate per team game, not a season total, so the bar
        # a row has to clear depends on the games that row's team has played.
        # That varies row to row, which is why it is computed in SQL rather than
        # resolved to one number up front.
        team_games_join = f"""
                LEFT JOIN (
                    SELECT team, count(*) AS gp FROM (
                        SELECT home_team AS team FROM games
                         WHERE season = {season} AND completed = 1
                           AND season_type ILIKE '%%regular%%'
                        UNION ALL
                        SELECT away_team FROM games
                         WHERE season = {season} AND completed = 1
                           AND season_type ILIKE '%%regular%%'
                    ) u GROUP BY team
                ) tg ON tg.team = ps.team"""

        # A bye puts a team one game behind the league; anything further behind
        # is missing data rather than a shorter season (see _season_games_played),
        # so the per-team count is floored there.
        gp_floor = max(_season_games_played(season) - 1, 0)
        gp_sql   = f'GREATEST(COALESCE(MAX(tg.gp), 0), {gp_floor})'

        def qual_bar(full_min):
            """The HAVING right-hand side: this team's share of a full-season
            minimum, the SQL twin of `_prorate`. LEAST pins it at the full-season
            number so a thirteen-game team is never asked for more than a
            twelve-game one, and a season with nothing played falls back to the
            unprorated bar rather than letting everybody through."""
            if not qualified:
                return '0'
            if min_filter.isdigit():        # an explicit ?min= is taken literally
                return min_filter
            return (f"CASE WHEN {gp_sql} <= 0 THEN {full_min} ELSE "
                    f"LEAST({full_min}, GREATEST(1, CEIL({full_min}::numeric "
                    f"* {gp_sql} / {FULL_SEASON_GAMES}))) END")

        column_defs = PLAYER_COLUMNS[category][view]
        _cov_note = (passing_coverage_note(season, category)
                     if category in ('passing', 'receiving') else None)
        # 2016-2024 carry no air-yard data at all, so those columns would render
        # as a wall of dashes on every row. Drop them rather than offer a column
        # that cannot have a value for the season being viewed.
        if not season_has_passing(season):
            _air_keys = {'adot', 'air_share', 'yac_rec', 'deep_pct'}
            column_defs = [c for c in column_defs if c[0] not in _air_keys]
        ALLOWED = _sortable_keys(PLAYER_COLUMNS, category, view)
        if sort_col not in ALLOWED:
            sort_col = _default_sort_col(PLAYER_COLUMNS, category, view)

        if category == 'passing':
            min_att = qual_bar(LEADERBOARD_QUALIFIERS['passing'][1])

            _passer_air = get_season_passer_metrics(season) if view == 'advanced' else {}
            ppa_join   = f'LEFT JOIN player_ppa pp ON pp.player_id = p.id::text AND pp.season = {season}' if view == 'advanced' else ''
            ppa_select = ", pp.avg_ppa_pass as epa_pass, pp.total_ppa as total_epa" if view == 'advanced' else ''
            ppa_group  = ', pp.avg_ppa_pass, pp.total_ppa' if view == 'advanced' else ''

            cursor.execute(f'''
                SELECT
                    p.id, p.first_name, p.last_name, ps.team, p.position, p.jersey, p.headshot,
                    t.logo_dark, t.conference, t.color,
                    MAX(CASE WHEN ps.stat_type='YDS'         THEN CAST(ps.stat AS REAL) END) as yds,
                    MAX(CASE WHEN ps.stat_type='TD'          THEN CAST(ps.stat AS REAL) END) as td,
                    MAX(CASE WHEN ps.stat_type='INT'         THEN CAST(ps.stat AS REAL) END) as int_,
                    MAX(CASE WHEN ps.stat_type='ATT'         THEN CAST(ps.stat AS REAL) END) as att,
                    MAX(CASE WHEN ps.stat_type='COMPLETIONS' THEN CAST(ps.stat AS REAL) END) as cmp,
                    MAX(CASE WHEN ps.stat_type='PCT'         THEN CAST(ps.stat AS REAL) END) as pct,
                    MAX(CASE WHEN ps.stat_type='YPA'         THEN CAST(ps.stat AS REAL) END) as ypa
                    {ppa_select}
                FROM players p
                JOIN player_stats ps ON ps.player_id = p.id::text AND ps.category = 'passing' AND ps.season = {season}
                JOIN teams t ON ps.team = t.name
                {ppa_join}{team_games_join}
                WHERE p.position = 'QB'
                  AND t.conference NOT IN ('{fcs_in}') {_promoted_fbs_exclusion(season, 'ps.team')}
                  {conf_sql} {team_sql} {pos_sql}
                GROUP BY p.id, ps.team, t.logo_dark, t.conference, t.color{ppa_group}
                HAVING MAX(CASE WHEN ps.stat_type='ATT' THEN CAST(ps.stat AS REAL) END) >= {min_att}
            ''', params)
            for r in cursor.fetchall():
                yds, td, int_, att, cmp_ = r[10] or 0, r[11] or 0, r[12] or 0, r[13] or 0, r[14] or 0
                pct = float(r[15] or 0)
                if pct <= 1.0: pct *= 100
                rtg     = ((8.4 * yds) + (330 * td) + (100 * cmp_) - (200 * int_)) / att if att else None
                adj_ypa = (yds + 20 * td - 45 * int_) / att if att else None
                row = {
                    'id': r[0], 'name': f"{r[1]} {r[2]}", 'first': r[1], 'last': r[2],
                    'team': r[3], 'pos': r[4], 'jersey': r[5], 'headshot': r[6],
                    'logo': r[7], 'conf': r[8], 'color': r[9],
                    'yds': int(yds), 'td': int(td), 'int': int(int_),
                    'att': int(att), 'cmp': int(cmp_), 'pct': round(pct, 1),
                    'ypa': round(float(r[16] or 0), 1),
                    'rtg': round(rtg, 1) if rtg is not None else None,
                    'adj_ypa': round(adj_ypa, 1) if adj_ypa is not None else None,
                    'gp': None, 'sack_pct': None,
                }
                if view == 'advanced':
                    row['epa_pass']  = round(float(r[17]), 3) if r[17] is not None else None
                    row['total_epa'] = round(float(r[18]), 1) if r[18] is not None else None
                    # Air-yard metrics share the player id, so this is a dict hit.
                    # A missing player and an under-measured season both blank out.
                    row.update(_passer_air.get(r[0]) or
                               {'adot': None, 'air_share': None, 'yac_rec': None, 'deep_pct': None})
                players.append(row)

        elif category == 'rushing':
            min_att = qual_bar(LEADERBOARD_QUALIFIERS['rushing'][1])

            ppa_join     = f'LEFT JOIN player_ppa pp ON pp.player_id = p.id::text AND pp.season = {season}' if view == 'advanced' else ''
            ppa_select   = ', pp.avg_ppa_rush as epa_rush, pp.total_ppa as total_epa' if view == 'advanced' else ''
            ppa_group    = ', pp.avg_ppa_rush, pp.total_ppa' if view == 'advanced' else ''
            usage_join   = f'LEFT JOIN player_usage pu ON pu.player_id = p.id AND pu.season = {season}' if view == 'advanced' else ''
            usage_select = ', pu.rush as usage_rush' if view == 'advanced' else ''
            usage_group  = ', pu.rush' if view == 'advanced' else ''

            # Enriched rushing for the whole season in one read, the same way the
            # passing board pulls air yards. Keyed on the TEXT player id, so the
            # lookup below stringifies p.id — the passing map keys on INTEGER.
            _rusher = get_season_rusher_metrics(season) if view == 'advanced' else {}

            cursor.execute(f'''
                SELECT
                    p.id, p.first_name, p.last_name, ps.team, p.position, p.jersey, p.headshot,
                    t.logo_dark, t.conference, t.color,
                    MAX(CASE WHEN ps.stat_type='YDS'  THEN CAST(ps.stat AS REAL) END) as yds,
                    MAX(CASE WHEN ps.stat_type='TD'   THEN CAST(ps.stat AS REAL) END) as td,
                    MAX(CASE WHEN ps.stat_type='CAR'  THEN CAST(ps.stat AS REAL) END) as att,
                    MAX(CASE WHEN ps.stat_type='YPC'  THEN CAST(ps.stat AS REAL) END) as ypc,
                    MAX(CASE WHEN ps.stat_type='LONG' THEN CAST(ps.stat AS REAL) END) as long_,
                    MAX(pf.fum) as fum
                    {ppa_select}{usage_select}
                FROM players p
                JOIN player_stats ps ON ps.player_id = p.id::text AND ps.category = 'rushing' AND ps.season = {season}
                JOIN teams t ON ps.team = t.name
                -- Pre-aggregated to one row per player: joining the raw fumbles
                -- rows multiplied every rushing row by each fumbles stat type
                -- (~6k index probes, a disk-spilling sort — 1.7s per board).
                LEFT JOIN (SELECT player_id, MAX(CASE WHEN stat_type='FUM' THEN CAST(stat AS REAL) END) AS fum
                             FROM player_stats WHERE category = 'fumbles' AND season = {season}
                            GROUP BY player_id) pf ON pf.player_id = p.id::text
                {ppa_join}
                {usage_join}{team_games_join}
                WHERE p.position IN ('RB','FB','QB','WR','ATH')
                  AND t.conference NOT IN ('{fcs_in}') {_promoted_fbs_exclusion(season, 'ps.team')}
                  {conf_sql} {team_sql} {pos_sql}
                GROUP BY p.id, ps.team, t.logo_dark, t.conference, t.color{ppa_group}{usage_group}
                HAVING MAX(CASE WHEN ps.stat_type='CAR' THEN CAST(ps.stat AS REAL) END) >= {min_att}
            ''', params)
            for r in cursor.fetchall():
                row = {
                    'id': r[0], 'name': f"{r[1]} {r[2]}", 'first': r[1], 'last': r[2],
                    'team': r[3], 'pos': r[4], 'jersey': r[5], 'headshot': r[6],
                    'logo': r[7], 'conf': r[8], 'color': r[9],
                    'yds': int(r[10] or 0), 'td': int(r[11] or 0), 'att': int(r[12] or 0),
                    'ypc': round(float(r[13] or 0), 1), 'long': int(r[14] or 0),
                    'fum': int(r[15] or 0),
                    'gp': None, 'ypg': None,
                }
                idx = 16
                if view == 'advanced':
                    row['epa_rush']  = round(float(r[idx]), 3) if r[idx] is not None else None; idx += 1
                    row['total_epa'] = round(float(r[idx]), 1) if r[idx] is not None else None; idx += 1
                    usage_val = r[idx]
                    if usage_val is not None:
                        usage_val = float(usage_val)
                        if usage_val <= 1.0: usage_val *= 100
                        usage_val = round(usage_val, 1)
                    row['usage'] = usage_val
                    # A back the feed has not measured, and one under the
                    # 20-carry floor, both blank out rather than showing a rate
                    # drawn from a handful of runs.
                    row.update(_rusher.get(str(r[0])) or {})
                    for _k in ('rush_att', 'sr', 'line_yds', 'sec_yds',
                               'open_yds', 'stuff', 'power', 'expl'):
                        row.setdefault(_k, None)
                players.append(row)

        elif category == 'receiving':
            min_rec = qual_bar(LEADERBOARD_QUALIFIERS['receiving'][1])

            _recv_air = get_season_receiving_metrics(season)
            ppa_join   = f'LEFT JOIN player_ppa pp ON pp.player_id = p.id::text AND pp.season = {season}' if view == 'advanced' else ''
            ppa_select = ', pp.avg_ppa_all as epa_play, pp.total_ppa as total_epa' if view == 'advanced' else ''
            ppa_group  = ', pp.avg_ppa_all, pp.total_ppa' if view == 'advanced' else ''

            cursor.execute(f'''
                SELECT
                    p.id, p.first_name, p.last_name, ps.team, p.position, p.jersey, p.headshot,
                    t.logo_dark, t.conference, t.color,
                    MAX(CASE WHEN ps.stat_type='YDS'  THEN CAST(ps.stat AS REAL) END) as yds,
                    MAX(CASE WHEN ps.stat_type='TD'   THEN CAST(ps.stat AS REAL) END) as td,
                    MAX(CASE WHEN ps.stat_type='REC'  THEN CAST(ps.stat AS REAL) END) as rec,
                    MAX(CASE WHEN ps.stat_type='YPR'  THEN CAST(ps.stat AS REAL) END) as ypr,
                    MAX(CASE WHEN ps.stat_type='LONG' THEN CAST(ps.stat AS REAL) END) as long_
                    {ppa_select}
                FROM players p
                JOIN player_stats ps ON ps.player_id = p.id::text AND ps.category = 'receiving' AND ps.season = {season}
                JOIN teams t ON ps.team = t.name
                {ppa_join}{team_games_join}
                WHERE p.position IN ('WR','TE','RB','ATH')
                  AND t.conference NOT IN ('{fcs_in}') {_promoted_fbs_exclusion(season, 'ps.team')}
                  {conf_sql} {team_sql} {pos_sql}
                GROUP BY p.id, ps.team, t.logo_dark, t.conference, t.color{ppa_group}
                HAVING MAX(CASE WHEN ps.stat_type='REC' THEN CAST(ps.stat AS REAL) END) >= {min_rec}
            ''', params)
            for r in cursor.fetchall():
                row = {
                    'id': r[0], 'name': f"{r[1]} {r[2]}", 'first': r[1], 'last': r[2],
                    'team': r[3], 'pos': r[4], 'jersey': r[5], 'headshot': r[6],
                    'logo': r[7], 'conf': r[8], 'color': r[9],
                    'yds': int(r[10] or 0), 'td': int(r[11] or 0), 'rec': int(r[12] or 0),
                    'ypr': round(float(r[13] or 0), 1), 'long': int(r[14] or 0),
                    'gp': None, 'ypg': None,
                }
                # TGT and CTH% were dead columns until the play-level passing
                # data arrived carrying a target on every attempt. They are NOT
                # gated on air-yard coverage: whether the source parsed a pass's
                # depth is independent of whether it named the receiver, so these
                # work for 2025 even in the weeks where air yards are missing.
                _rv = _recv_air.get(r[0]) or {}
                row['tgt'] = _rv.get('tgt')
                # Rate computed from the REC shown in this row, not from the play
                # data's own completion count — those run ~2% lower because some
                # catches carry no identified receiver, and a reader checking
                # 88/155 against the column beside it should get the same number.
                row['cth_pct'] = (round(row['rec'] / row['tgt'] * 100, 1)
                                  if row['tgt'] else None)
                if view == 'advanced':
                    row['epa_play']  = round(float(r[15]), 3) if r[15] is not None else None
                    row['total_epa'] = round(float(r[16]), 1) if r[16] is not None else None
                    row['tgt_pct']   = None
                    # These DO depend on air-yard parsing, so they blank out
                    # where the receiver's season is mostly unmeasured.
                    row['adot']      = _rv.get('adot')
                    row['yac_rec']   = _rv.get('yac_rec')
                    row['air_share'] = _rv.get('air_share')
                players.append(row)

        elif category == 'defense':
            min_tot = qual_bar(LEADERBOARD_QUALIFIERS['defense'][1])

            cursor.execute(f'''
                SELECT
                    p.id, p.first_name, p.last_name, ps.team, p.position, p.jersey, p.headshot,
                    t.logo_dark, t.conference, t.color,
                    MAX(CASE WHEN ps.stat_type='TOT'   THEN CAST(ps.stat AS REAL) END) as tot,
                    MAX(CASE WHEN ps.stat_type='SOLO'  THEN CAST(ps.stat AS REAL) END) as solo,
                    MAX(CASE WHEN ps.stat_type='SACKS' THEN CAST(ps.stat AS REAL) END) as sacks,
                    MAX(CASE WHEN ps.stat_type='TFL'   THEN CAST(ps.stat AS REAL) END) as tfl,
                    MAX(CASE WHEN ps.stat_type='PD'    THEN CAST(ps.stat AS REAL) END) as pd,
                    MAX(CASE WHEN ps.stat_type='TD'    THEN CAST(ps.stat AS REAL) END) as td,
                    MAX(pi.int_) as int_
                FROM players p
                JOIN player_stats ps ON ps.player_id = p.id::text AND ps.category = 'defensive' AND ps.season = {season}
                JOIN teams t ON ps.team = t.name
                -- One row per player, for the same reason as the fumbles join above.
                LEFT JOIN (SELECT player_id, MAX(CASE WHEN stat_type='INT' THEN CAST(stat AS REAL) END) AS int_
                             FROM player_stats WHERE category = 'interceptions' AND season = {season}
                            GROUP BY player_id) pi ON pi.player_id = p.id::text{team_games_join}
                WHERE p.position IN ('DE','DT','NT','DL','EDGE','LB','CB','S','DB')
                  AND t.conference NOT IN ('{fcs_in}') {_promoted_fbs_exclusion(season, 'ps.team')}
                  {conf_sql} {team_sql} {pos_sql}
                GROUP BY p.id, ps.team, t.logo_dark, t.conference, t.color
                HAVING MAX(CASE WHEN ps.stat_type='TOT' THEN CAST(ps.stat AS REAL) END) >= {min_tot}
            ''', params)
            defense_rows = cursor.fetchall()

            team_tot_map = {}
            if view == 'advanced':
                cursor.execute('''
                    SELECT team, SUM(CAST(stat AS REAL))
                    FROM player_stats WHERE category='defensive' AND stat_type='TOT' AND season=%s
                    GROUP BY team
                ''', (season,))
                team_tot_map = {r[0]: r[1] for r in cursor.fetchall()}

            for r in defense_rows:
                tot, solo = int(r[10] or 0), int(r[11] or 0)
                row = {
                    'id': r[0], 'name': f"{r[1]} {r[2]}", 'first': r[1], 'last': r[2],
                    'team': r[3], 'pos': r[4], 'jersey': r[5], 'headshot': r[6],
                    'logo': r[7], 'conf': r[8], 'color': r[9],
                    'tot': tot, 'solo': solo, 'ast': tot - solo,
                    'sacks': round(float(r[12] or 0), 1),
                    'tfl':   round(float(r[13] or 0), 1),
                    'pd':    int(r[14] or 0),
                    'td':    int(r[15] or 0),
                    'int':   int(r[16] or 0),
                    'gp': None, 'ff': None,
                }
                if view == 'advanced':
                    team_tot = team_tot_map.get(r[3])
                    row['tkl_pct']  = round(tot / team_tot * 100, 1) if team_tot else None
                    row['epa_play'] = None
                    row['prsh']     = None
                players.append(row)

        elif category == 'kicking':
            min_fga = qual_bar(LEADERBOARD_QUALIFIERS['kicking'][1])
            cursor.execute(f'''
                SELECT
                    p.id, p.first_name, p.last_name, ps.team, p.position, p.jersey, p.headshot,
                    t.logo_dark, t.conference, t.color,
                    MAX(CASE WHEN ps.stat_type='FGM'  THEN CAST(ps.stat AS REAL) END) as fgm,
                    MAX(CASE WHEN ps.stat_type='FGA'  THEN CAST(ps.stat AS REAL) END) as fga,
                    MAX(CASE WHEN ps.stat_type='PCT'  THEN CAST(ps.stat AS REAL) END) as pct,
                    MAX(CASE WHEN ps.stat_type='LONG' THEN CAST(ps.stat AS REAL) END) as lng,
                    MAX(CASE WHEN ps.stat_type='XPM'  THEN CAST(ps.stat AS REAL) END) as xpm,
                    MAX(CASE WHEN ps.stat_type='XPA'  THEN CAST(ps.stat AS REAL) END) as xpa,
                    MAX(CASE WHEN ps.stat_type='PTS'  THEN CAST(ps.stat AS REAL) END) as pts
                FROM players p
                JOIN player_stats ps ON ps.player_id = p.id::text AND ps.category = 'kicking' AND ps.season = {season}
                JOIN teams t ON ps.team = t.name{team_games_join}
                WHERE p.position IN ('PK','K')
                  AND t.conference NOT IN ('{fcs_in}') {_promoted_fbs_exclusion(season, 'ps.team')}
                  {conf_sql} {team_sql} {pos_sql}
                GROUP BY p.id, ps.team, t.logo_dark, t.conference, t.color
                HAVING MAX(CASE WHEN ps.stat_type='FGA' THEN CAST(ps.stat AS REAL) END) >= {min_fga}
            ''', params)
            for r in cursor.fetchall():
                # PCT is stored as a fraction in some seasons and as a percentage
                # in others; both end up as a percentage here.
                pct = float(r[12] or 0)
                if pct <= 1.0:
                    pct *= 100
                players.append({
                    'id': r[0], 'name': f"{r[1]} {r[2]}", 'first': r[1], 'last': r[2],
                    'team': r[3], 'pos': r[4], 'jersey': r[5], 'headshot': r[6],
                    'logo': r[7], 'conf': r[8], 'color': r[9],
                    'fgm': int(r[10] or 0), 'fga': int(r[11] or 0),
                    'fgpct': round(pct, 1), 'lng': int(r[13] or 0),
                    'xpm': int(r[14] or 0), 'xpa': int(r[15] or 0),
                    'pts': int(r[16] or 0), 'gp': None,
                })

        elif category == 'punting':
            min_punts = qual_bar(LEADERBOARD_QUALIFIERS['punting'][1])
            cursor.execute(f'''
                SELECT
                    p.id, p.first_name, p.last_name, ps.team, p.position, p.jersey, p.headshot,
                    t.logo_dark, t.conference, t.color,
                    MAX(CASE WHEN ps.stat_type='NO'    THEN CAST(ps.stat AS REAL) END) as punts,
                    MAX(CASE WHEN ps.stat_type='YDS'   THEN CAST(ps.stat AS REAL) END) as yds,
                    MAX(CASE WHEN ps.stat_type='YPP'   THEN CAST(ps.stat AS REAL) END) as ypp,
                    MAX(CASE WHEN ps.stat_type='In 20' THEN CAST(ps.stat AS REAL) END) as in20,
                    MAX(CASE WHEN ps.stat_type='LONG'  THEN CAST(ps.stat AS REAL) END) as lng,
                    MAX(CASE WHEN ps.stat_type='TB'    THEN CAST(ps.stat AS REAL) END) as tb
                FROM players p
                JOIN player_stats ps ON ps.player_id = p.id::text AND ps.category = 'punting' AND ps.season = {season}
                JOIN teams t ON ps.team = t.name{team_games_join}
                WHERE p.position = 'P'
                  AND t.conference NOT IN ('{fcs_in}') {_promoted_fbs_exclusion(season, 'ps.team')}
                  {conf_sql} {team_sql} {pos_sql}
                GROUP BY p.id, ps.team, t.logo_dark, t.conference, t.color
                HAVING MAX(CASE WHEN ps.stat_type='NO' THEN CAST(ps.stat AS REAL) END) >= {min_punts}
            ''', params)
            for r in cursor.fetchall():
                players.append({
                    'id': r[0], 'name': f"{r[1]} {r[2]}", 'first': r[1], 'last': r[2],
                    'team': r[3], 'pos': r[4], 'jersey': r[5], 'headshot': r[6],
                    'logo': r[7], 'conf': r[8], 'color': r[9],
                    'punts': int(r[10] or 0), 'yds': int(r[11] or 0),
                    'ypp': round(float(r[12] or 0), 1), 'in20': int(r[13] or 0),
                    'lng': int(r[14] or 0), 'tb': int(r[15] or 0), 'gp': None,
                })

        # Games played, and the per-game rates it unlocks. Both were columns the
        # page had been rendering as "not available" since it was built, because
        # player_stats holds season totals and nothing else.
        _gp = _games_played_map(season)
        for row in players:
            g = _gp.get(row['id'])
            row['gp'] = g
            # The special-teams boards carry no per-game rate: yards a game says
            # nothing about a kicker, and a punter's average is already per punt.
            if category in ('kicking', 'punting'):
                continue
            if g:
                if category == 'defense':
                    row['tpg'] = round(row['tot'] / g, 1)
                else:
                    row['ypg'] = round(row['yds'] / g, 1)
            else:
                row['tpg' if category == 'defense' else 'ypg'] = None

        # Heat + the pool average line, over the FULL qualified pool — before
        # pagination, so a percentile means the same thing on every page.
        # A defender's interceptions are takeaways, the more the better; only
        # a passer's are a mistake.
        lower = set() if category == 'defense' else PLAYER_LOWER_BETTER
        pool_avg = _attach_heat(players, column_defs, lower)
        pool_size = len(players)
        leaders = _lb_leaders(players, 'player', category, lower, view)

        players, pagination = _sort_and_paginate(players, sort_col, sort_dir, page_raw,
                                                 q=search_q, per_page=per_page)

    finally:
        release_db(conn)

    current_filters = {
        'mode': 'player', 'category': category, 'view': view, 'season': season,
        'conf': conf_filter, 'team': team_filter, 'pos': pos_filter,
        'qualified': '1' if qualified else '0', 'sort': sort_col, 'dir': sort_dir,
        'heat': '1' if heat else '0', 'q': search_q, 'n': per_page,
    }
    has_advanced = len(PLAYER_COLUMNS[category]['advanced']) > 0

    # The bar moves week to week now, so the page has to say what it currently
    # is. Only while the season is short of a full one — in December "100 pass
    # attempts" is the number everybody already expects, and repeating it is noise.
    #
    # Not gated on `qualified`: the note explains what the toggle DOES, which is
    # most worth reading when you are looking at All Players and deciding whether
    # to switch. It hangs off the control, not off the control's current state.
    qual_note = None
    _full_min, _unit = LEADERBOARD_QUALIFIERS[category][1], LEADERBOARD_QUALIFIERS[category][2]
    _games = _season_games_played(season)
    if not min_filter.isdigit() and 0 < _games < FULL_SEASON_GAMES:
        qual_note = {
            'unit':  _unit,
            'full':  _full_min,
            'games': _games,
            'bar':   _prorate(_full_min, _games),
            'rate':  round(_full_min / FULL_SEASON_GAMES, 1),
        }

    return render_template('leaderboards.html',
        mode='player', players=players, category=category, view=view,
        season=season, available_seasons=get_available_seasons(),
        conferences=conferences, all_teams=all_teams,
        conf_filter=conf_filter, team_filter=team_filter, pos_filter=pos_filter,
        min_filter=min_filter, sort_col=sort_col, sort_dir=sort_dir,
        qualified=qualified, column_defs=column_defs, current_filters=current_filters,
        coverage_note=_cov_note, qual_note=qual_note,
        has_advanced=has_advanced, position_groups=list(POSITION_GROUPS.keys()),
        ap_rankings=ap_rankings, pagination=pagination,
        column_groups=PLAYER_COLUMN_GROUPS.get((category, view)),
        pool_avg=pool_avg, pool_size=pool_size,
        heat=heat, leaders=leaders, search_q=search_q, per_page=per_page,
        per_page_choices=LEADERBOARD_PER_PAGE_CHOICES,
        sortable_keys={c[0] for c in column_defs if c[3]},
    )

# ── Team leaderboards ───────────────────────────────────────────────────────
# Categories reconciled to Offense/Defense/SP+ — Havoc and Scoring (formerly
# standalone categories) are now folded into the Defense/Offense Advanced views.
@data_cache.memoize(timeout=86400)
def _category_last_season(category):
    """Newest season the betting board actually covers, so a season with no
    lines yet can say why instead of showing a grid of dashes."""
    sql = ('SELECT max(g.season) FROM games g JOIN betting_lines b ON b.game_id = g.id '
           'AND b.spread IS NOT NULL WHERE g.completed = 1')
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(sql)
        return cur.fetchone()[0]
    except Exception:
        conn.rollback()
        return None
    finally:
        release_db(conn)


# Header groups for the team tables, same idea as PLAYER_COLUMN_GROUPS.
TEAM_COLUMN_GROUPS = {
    ('discipline', 'standard'): [('Turnovers', 4), ('Penalties', 2), ('Possession', 1)],
    ('betting',    'standard'): [('Against the Spread', 5), ('Totals', 2)],
    ('offense',    'standard'): [('Total', 3), ('Passing', 3), ('Rushing', 3), ('Downs', 1)],
    ('offense',  'efficiency'): [('Efficiency', 4), ('Rushing Lanes', 3)],
    ('offense',    'advanced'): [('Passing', 3), ('Rushing', 3), ('Drives', 3)],
    ('defense',    'standard'): [('Total', 3), ('Passing', 3), ('Rushing', 3), ('Downs', 1)],
    ('defense',  'efficiency'): [('Efficiency', 4), ('Rushing Lanes', 3)],
    ('defense',    'advanced'): [('Passing Allowed', 3), ('Rushing Allowed', 3), ('Havoc', 3)],
    ('sp',         'standard'): [('SP+ Ratings', 4), ('Rank', 1)],
    ('savant',     'standard'): [('Savant Rating', 3), ('Context', 2)],
    ('savant',     'advanced'): [('Unadjusted', 2), ('Drives', 2), ('Rank', 1)],
}

TEAM_CATEGORY_DEFAULTS = {
    'offense': ('pts_pg', 'desc'),
    'defense': ('opp_pts_pg', 'asc'),   # lower is better, so ascending = best first
    'sp':      ('rating', 'desc'),
    'savant':  ('net_rating', 'desc'),
    # Both of these come from tables the site collected and never read.
    'discipline': ('tov_margin', 'desc'),
    'betting':    ('ats_pct', 'desc'),
}

# Columns fetched from team_stats — offense is always-higher-better.
# Defense: def_power_success and def_stuff_rate are HIGHER-is-better (more
# stops/stuffs = good defense) despite the def_ prefix; the rest are lower-better.
#  bare column name -> table-qualified SQL reference. off_ppa/def_ppa/etc. exist
#  in BOTH team_stats and team_advanced, so an unqualified ORDER BY is ambiguous
#  once both tables are joined — every sortable column must be qualified.
def _basic_side(sfx, pre):
    """team_season_stats pivoted into per-game and rate columns for one side:
    sfx '' is the team's own figure, 'Opponent' what it allowed."""
    f = lambda stat: f"sum(value) FILTER (WHERE stat = '{stat}{sfx}')"
    games = "NULLIF(sum(value) FILTER (WHERE stat = 'games'), 0)"
    return {
        f'{pre}yds_pg':    f"{f('totalYards')} / {games}",
        f'{pre}yds_pl':    f"{f('totalYards')} / NULLIF({f('passAttempts')} + {f('rushingAttempts')}, 0)",
        f'{pre}pass_pg':   f"{f('netPassingYards')} / {games}",
        f'{pre}pass_td':   f('passingTDs'),
        f'{pre}cmp_pct':   f"{f('passCompletions')} / NULLIF({f('passAttempts')}, 0)",
        f'{pre}rush_pg':   f"{f('rushingYards')} / {games}",
        f'{pre}rush_td':   f('rushingTDs'),
        f'{pre}ypc':       f"{f('rushingYards')} / NULLIF({f('rushingAttempts')}, 0)",
        f'{pre}third_pct': f"{f('thirdDownConversions')} / NULLIF({f('thirdDowns')}, 0)",
    }

# The defense board's one figure of its own: sacks made (no 'Opponent' suffix).
_BASIC_SQL = {**_basic_side('', ''), **_basic_side('Opponent', 'opp_'),
              'sacks': "sum(value) FILTER (WHERE stat = 'sacks')"}

def _basic_val(key, v):
    """A team_season_stats column as the table shows it."""
    if v is None:
        return None
    if key.endswith('_pct'):
        return round(v * 100, 1)
    if key.endswith(('_td', 'sacks')):
        return int(v)
    return round(v, 1)

TEAM_SORTABLE_COLS = {
    **{k: f'bs.{k}' for k in _BASIC_SQL},
    'pts_pg': 'pt.pts_pg', 'opp_pts_pg': 'pt.opp_pts_pg',
    'tov_margin': 'bx.tov_margin', 'tov_margin_pg': 'bx.tov_margin_pg',
    'tov_pg': 'bx.tov_pg', 'takeaways_pg': 'bx.takeaways_pg',
    'pen_pg': 'bx.pen_pg', 'pen_yds_pg': 'bx.pen_yds_pg', 'top_pg': 'bx.top_pg',
    'ats_pct': 'ats.ats_pct', 'ats_w': 'ats.ats_w', 'ats_l': 'ats.ats_l',
    'ats_p': 'ats.ats_p', 'cover_margin': 'ats.cover_margin',
    'ou_over': 'ats.ou_over', 'ou_under': 'ats.ou_under',
    'off_ppa': 'ts.off_ppa', 'off_success_rate': 'ts.off_success_rate',
    'off_explosiveness': 'ts.off_explosiveness', 'off_power_success': 'ts.off_power_success',
    'off_line_yards': 'ts.off_line_yards', 'off_second_level_yards': 'ts.off_second_level_yards',
    'off_open_field_yards': 'ts.off_open_field_yards',
    'off_rushing_plays_ppa': 'ts.off_rushing_plays_ppa', 'off_passing_plays_ppa': 'ts.off_passing_plays_ppa',
    'off_rushing_success_rate': 'ts.off_rushing_success_rate', 'off_passing_success_rate': 'ts.off_passing_success_rate',
    'off_rushing_explosiveness': 'ts.off_rushing_explosiveness', 'off_passing_explosiveness': 'ts.off_passing_explosiveness',
    'def_ppa': 'ts.def_ppa', 'def_success_rate': 'ts.def_success_rate',
    'def_explosiveness': 'ts.def_explosiveness', 'def_power_success': 'ts.def_power_success',
    'def_stuff_rate': 'ts.def_stuff_rate', 'def_line_yards': 'ts.def_line_yards',
    'def_second_level_yards': 'ts.def_second_level_yards', 'def_open_field_yards': 'ts.def_open_field_yards',
    'def_havoc_total': 'adv.def_havoc_total', 'def_havoc_front7': 'adv.def_havoc_front7',
    'def_havoc_db': 'adv.def_havoc_db',
    'off_scoring_opps': 'adv.off_scoring_opps', 'off_pts_per_opp': 'adv.off_pts_per_opp',
    'off_field_pos_avg_start': 'adv.off_field_pos_avg_start',
    'rating': 'sp.rating', 'offense_rating': 'sp.offense_rating',
    'defense_rating': 'sp.defense_rating', 'special_teams_rating': 'sp.special_teams_rating',
    'ranking': 'sp.ranking',
    'net_rating': 'svr.net_rating', 'off_rating': 'svr.off_rating',
    'def_rating': 'svr.def_rating', 'sos': 'svr.sos',
    'svr_games': 'svr.games', 'raw_off': 'svr.raw_off', 'raw_def': 'svr.raw_def',
    'drives_off': 'svr.drives_off', 'drives_def': 'svr.drives_def',
    'net_ranking': 'svr.net_ranking',
}
TEAM_LOWER_BETTER = {
    'def_ppa','def_success_rate','def_explosiveness',
    'def_line_yards','def_open_field_yards','def_second_level_yards',
    'ranking',  # SP+ national rank — #1 is best
    'def_rating','raw_def',  # Savant points allowed per 10 drives — lower is better
    'net_ranking',           # Savant national rank — #1 is best
    # Giving the ball away and being penalised are things you want less of.
    'tov_pg', 'pen_pg', 'pen_yds_pg', 'ats_l',
    # Everything a defense allows, sacks (its own) aside.
    *(k for k in _BASIC_SQL if k.startswith('opp_')), 'opp_pts_pg',
}

# Team brand colours come from CFBD and are not guaranteed usable. A programme
# carried only so its logo can appear on an opponent's schedule — every FCS team
# on this site is one — often has no colour on record, and CFBD answers with
# black or with nothing at all. The templates guarded that with a truthiness
# test, which "#000000" passes: the game hero then painted a black bloom on a
# near-black page, so one half of the matchup had no colour and no visible edge.
#
# Anything that cannot carry the design is replaced by a neutral that can. The
# floor is luminance, not a blocklist, so it catches "#000", "#010101" and the
# malformed values equally.
_TEAM_HEX_RE = re.compile(r'^#?([0-9a-fA-F]{3}|[0-9a-fA-F]{6})$')

def team_hex(value, fallback='#334155'):
    """A brand colour that will actually show on this site's surfaces, else the
    fallback. Accepts 3- or 6-digit hex with or without the leading #."""
    m = _TEAM_HEX_RE.match(str(value).strip()) if value else None
    if not m:
        return fallback
    h = m.group(1)
    if len(h) == 3:
        h = ''.join(c * 2 for c in h)
    r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    # Relative luminance on 0-1. Real dark brand colours clear this easily —
    # Auburn navy #0C2340 is 0.126, Texas A&M maroon #500000 is 0.067 — while
    # black and its near neighbours do not.
    if (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255 < 0.045:
        return fallback
    return f'#{h}'

app.jinja_env.filters['team_hex'] = team_hex


# ── Forecast-bar colours ─────────────────────────────────────────────────
# The split bar draws each team's brand colour, and for most of the slate that
# is fine. It is not always: measured across an 86-game home page, 41 of the
# bars had the two segments under 1.5:1 against each other and five sat at
# 1.00-1.03:1 — Washington's 87% bar carried a 34px underdog segment that was
# literally invisible because two school colours happened to composite to the
# same luminance. Colour was the only thing saying where the split fell, and
# on those cards it said nothing.
#
# team_hex already answers "can this colour be seen at all" (its luminance
# floor catches black and its neighbours). This answers the different question
# the bar actually asks: can these two be told APART. The darker colour keeps
# its exact brand value and the lighter one is lifted toward white until the
# pair clears the ratio, so the team that owns the darker colour is never
# misrepresented and the adjustment is invisible on the ~half of the slate
# that already passes.
# Why 2.0 and not the 3:1 WCAG 2.2 asks of a non-text indicator: 3:1 is a
# LUMINANCE ratio, and two mid-luminance brand colours can only reach it by
# moving one of them a long way up the lightness ramp. Measured on the real
# slate, Texas #c15d26 against Ohio State #ce1141 came back as #eab496 — a pale
# peach that no longer reads as burnt orange, which trades one misrepresentation
# for another.
#
# What actually carries the split is this guaranteed tonal step between the two
# segments. There is also a 2px gap of track drawn between them, but measured
# across the slate that gap is only a reinforcement, not a guarantee: against a
# dark navy it comes in at 1.01:1, because some school colours sit at nearly the
# same luminance as the track itself. It reads as a clean break on the majority
# of bars and never hurts; the ratio below is the part that always holds.
#
# 2.0 is the point where the two sides read as different tones while the colours
# still read as themselves — 2.4 and up starts turning burnt orange peach.
FC_MIN_RATIO = 2.0

def _srgb_lum(rgb):
    def ch(v):
        v /= 255.0
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
    r, g, b = (ch(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _ratio(a, b):
    la, lb = _srgb_lum(a), _srgb_lum(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def _to_rgb(h):
    h = h.lstrip('#')
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def _lift(rgb, amt):
    """Raise HSL lightness, keeping hue and saturation.

    Blending toward white was the obvious version and it was wrong: it washes
    saturation out along with the darkness, so Texas burnt orange came back as
    pale pink — a colour that no longer reads as the team it is standing for.
    Moving lightness alone keeps burnt orange burnt orange, only brighter.
    """
    r, g, b = (c / 255.0 for c in rgb)
    h, l, sat = colorsys.rgb_to_hls(r, g, b)
    l = min(1.0, l + (1.0 - l) * amt)
    return tuple(round(c * 255) for c in colorsys.hls_to_rgb(h, l, sat))


@lru_cache(maxsize=2048)
def forecast_pair(away_hex, home_hex):
    """Two team hexes guaranteed distinguishable from each other.

    Returns (away, home). Cached because a season's worth of pages draws the
    same few hundred colour pairs over and over.
    """
    a, h = _to_rgb(away_hex), _to_rgb(home_hex)
    if _ratio(a, h) >= FC_MIN_RATIO:
        return away_hex, home_hex
    # Lift whichever is already lighter; ties go to the away side so the pair
    # is stable regardless of which team happens to be at home.
    lift_away = _srgb_lum(a) >= _srgb_lum(h)
    for step in range(1, 21):
        amt = step * 0.05
        if lift_away:
            cand = _lift(a, amt)
            if _ratio(cand, h) >= FC_MIN_RATIO:
                return '#%02x%02x%02x' % cand, home_hex
        else:
            cand = _lift(h, amt)
            if _ratio(a, cand) >= FC_MIN_RATIO:
                return away_hex, '#%02x%02x%02x' % cand
    # Both ends of the ramp exhausted (only reachable if one colour is already
    # near-white); fall back to white so the split is at least visible.
    return ('#ffffff', home_hex) if lift_away else (away_hex, '#ffffff')


app.jinja_env.globals['forecast_pair'] = forecast_pair


# Compare page: each entity is drawn in its team's primary. Distance, not
# contrast ratio, decides a clash here — USC cardinal and SMU blue sit at
# nearly the same luminance yet are nothing alike, while Texas burnt orange and
# Ohio State scarlet are a near match. 90 is where those two cases part.
CMP_MIN_DIST = 90

def compare_colors(pairs):
    """[(primary, secondary), ...] -> one visible, mutually distinct hex each.
    A clash falls back to the team's secondary, then to white."""
    out = []
    def clash(h):
        a = _to_rgb(h)
        return any(sum((x - y) ** 2 for x, y in zip(a, _to_rgb(o))) ** 0.5 < CMP_MIN_DIST for o in out)
    for primary, secondary in pairs:
        cands = [team_hex(c, None) for c in (primary, secondary)] + ['#ffffff']
        out.append(next((c for c in cands if c and not clash(c)), '#ffffff'))
    return out


def white_knob(hex_color):
    """hex_color darkened only as far as a white number on it needs to clear
    4.5:1 — the percentile knob's rule, applied to a team colour."""
    c = _to_rgb(hex_color)
    while 1.05 / (_srgb_lum(c) + 0.05) < 4.5:
        c = tuple(round(v * 0.94) for v in c)
    return '#%02x%02x%02x' % c


def ink_on(hex_color):
    """Dark or white text, whichever reads on this fill."""
    return '#0a0b0d' if _srgb_lum(_to_rgb(hex_color)) > 0.3 else '#ffffff'


def hex_rgba(hex_color, alpha):
    r, g, b = _to_rgb(hex_color)
    return f'rgba({r},{g},{b},{alpha})'


def shade(hex_color, t):
    """hex_color darkened toward black by t (0-1)."""
    r, g, b = _to_rgb(team_hex(hex_color, '#334155'))
    return '#%02x%02x%02x' % tuple(round(c * (1 - t)) for c in (r, g, b))


# ── Percentile bars, sitewide ────────────────────────────────────────────
# One continuous scale, the way Baseball Savant draws it: blue at the bottom,
# grey-blue at average, red at the top. The player page, the team page and the
# compare page all read it from here, so a number means one colour everywhere.
_PCT_LO, _PCT_MID, _PCT_HI = (50, 90, 168), (184, 201, 207), (210, 45, 45)

def _pct_rgb(p):
    p = max(0, min(100, p or 0))
    a, b, t = (_PCT_LO, _PCT_MID, p / 50) if p < 50 else (_PCT_MID, _PCT_HI, (p - 50) / 50)
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))

def pct_fill(p):
    return '#%02x%02x%02x' % _pct_rgb(p)

def pct_text(p):
    """The percentile colour as text on a dark card: the bar's colour lifted
    toward white until it clears 4.5:1 on #17181c."""
    c, bg = _pct_rgb(p), _srgb_lum((23, 24, 28))
    while (_srgb_lum(c) + 0.05) / (bg + 0.05) < 4.5:
        c = tuple(round(v + (255 - v) * 0.08) for v in c)
    return '#%02x%02x%02x' % c

def pct_knob(p):
    """The knob prints its number in white on every percentile, so it is the
    bar's colour darkened only as far as white needs to clear 4.5:1."""
    c = _pct_rgb(p)
    while 1.05 / (_srgb_lum(c) + 0.05) < 4.5:
        c = tuple(round(v * 0.94) for v in c)
    return '#%02x%02x%02x' % c

def poster_ink(hex_color, bg):
    """The team's second colour for large type on the poster fill, or white
    when it would not clear 3:1 there (large-text contrast)."""
    c = team_hex(hex_color, None)
    if not c:
        return '#ffffff'
    a, b = sorted((_srgb_lum(_to_rgb(c)), _srgb_lum(_to_rgb(bg))))
    return c if (b + 0.05) / (a + 0.05) >= 3 else '#ffffff'


# The phone poster spells the position out under the jersey number.
POSITION_NAMES = {
    'QB': 'Quarterback', 'RB': 'Running back', 'HB': 'Running back', 'FB': 'Fullback',
    'WR': 'Wide receiver', 'TE': 'Tight end', 'OL': 'Offensive line', 'OT': 'Offensive tackle',
    'OG': 'Offensive guard', 'G': 'Guard', 'C': 'Center', 'DL': 'Defensive line',
    'DE': 'Defensive end', 'DT': 'Defensive tackle', 'NT': 'Nose tackle', 'EDGE': 'Edge rusher',
    'LB': 'Linebacker', 'ILB': 'Linebacker', 'OLB': 'Linebacker', 'MLB': 'Linebacker',
    'CB': 'Cornerback', 'S': 'Safety', 'SS': 'Safety', 'FS': 'Safety', 'SAF': 'Safety',
    'DB': 'Defensive back', 'PK': 'Kicker', 'K': 'Kicker', 'P': 'Punter', 'LS': 'Long snapper',
    'ATH': 'Athlete',
}

def hero_pair(away_hex, home_hex):
    """The game hero's two accent colours: each team's primary lifted until it
    reads on the near-black hero (luminance 0.21, about 4.5:1), then kept apart
    from each other by forecast_pair. Used for the win-probability fills, the
    forecast bar and the leader team tags."""
    def up(h):
        c = _to_rgb(team_hex(h, '#64748b'))
        for _ in range(20):
            if _srgb_lum(c) >= 0.21:   # ~4.5:1 on the dark card, so 11px tags read
                break
            c = _lift(c, 0.05)
        return '#%02x%02x%02x' % c
    return forecast_pair(up(away_hex), up(home_hex))


app.jinja_env.globals.update(shade=shade, pct_fill=pct_fill, pct_knob=pct_knob, pct_text=pct_text, hex_rgba=hex_rgba,
                             white_knob=white_knob, poster_ink=poster_ink, POSITION_NAMES=POSITION_NAMES,
                             hero_pair=hero_pair)


def rail_line(hex_color):
    """A team colour lifted until it reads as a 3px line on the near-black
    bracket board (the bracket's winner connectors)."""
    r, g, b = _to_rgb(team_hex(hex_color, '#64748b'))
    while (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255 < 0.38:
        r, g, b = (c + (255 - c) * 0.12 for c in (r, g, b))
    return '#%02x%02x%02x' % (round(r), round(g), round(b))


def rail_sink(hex_color):
    """A team colour darkened until white type clears 4.5:1 on it."""
    r, g, b = _to_rgb(team_hex(hex_color, '#334155'))
    while (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255 > 0.16:
        r, g, b = (c * 0.9 for c in (r, g, b))
    return '#%02x%02x%02x' % (round(r), round(g), round(b))


app.jinja_env.globals.update(rail_line=rail_line, rail_sink=rail_sink)


def stat_share(away, home, kind='num', lower_better=False):
    """The away side's share (0-100) of a team-stats comparison bar.

    Box-score values arrive as display strings, and joining their digits drew
    penalties "5-50" vs "6-44" as 550:644 and 3rd down "6-12" as 612. Each kind
    is parsed for what it is: 'eff' a made-attempted rate, 'pen' penalty yards,
    'time' a possession clock. lower_better (turnovers, penalties) gives the
    longer bar to the side with fewer, so the bar always favours the better.
    None when there is nothing to compare."""
    def val(v):
        v = str(v or '').strip()
        try:
            if kind == 'eff':
                made, att = v.split('-')
                return float(made) / float(att) if float(att) else 0.0
            if kind == 'pen':
                return float(v.split('-')[-1])
            if kind == 'time':
                m, sec = v.split(':')
                return int(m) * 60 + int(sec)
            return float(v)
        except (ValueError, ZeroDivisionError):
            return None
    a, h = val(away), val(home)
    if a is None or h is None or a + h <= 0:
        return 50.0 if a is not None and h is not None else None
    share = a / (a + h) * 100
    return round(100 - share if lower_better else share, 1)


app.jinja_env.globals['stat_share'] = stat_share


def _hex_to_rgba(hex_color, alpha):
    if not hex_color:
        return None
    h = hex_color.lstrip('#')
    if len(h) != 6:
        return None
    try:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except ValueError:
        return None
    return f'rgba({r},{g},{b},{alpha})'


def slugify_team(name):
    """Deterministic URL slug for a team name: 'North Texas' -> 'north-texas',
    'Miami (OH)' -> 'miami-oh'. Matches the stored teams.slug column and is
    registered as the `team_slug` Jinja filter for building links."""
    s = unicodedata.normalize('NFKD', name or '')
    s = ''.join(c for c in s if not unicodedata.combining(c)).lower().replace("'", '')
    return re.sub(r'[^a-z0-9]+', '-', s).strip('-')


app.jinja_env.filters['team_slug'] = slugify_team

# Slugs of the FCS->FBS promoted programs, for the team route's season gating.
_PROMOTED_SLUGS = frozenset(slugify_team(n) for n in FBS_PROMOTED_FROM_FCS)


def team_url(name, season=None):
    """Build a team-page URL, season-aware. In a historical context (a page
    scoped to a past season), clicking a team should land on that same
    season's team page — so a season other than the current one is carried
    through as ?season=YYYY. The current season is left as a bare URL to keep
    links clean (the team page already defaults to it). Registered as the
    `team_url` Jinja global for use anywhere a team link is rendered."""
    slug = slugify_team(name)
    try:
        s = int(season) if season is not None else None
    except (TypeError, ValueError):
        s = None
    if s and s != CURRENT_SEASON:
        return f'/team/{slug}?season={s}'
    return f'/team/{slug}'


app.jinja_env.globals['team_url'] = team_url


def player_url(player_id, season=None):
    """Build a player-page URL, season-aware. Clicking a player from a page
    scoped to a past season should land on that same season's stats — so a
    season other than the current one is carried through as ?season=YYYY. The
    current season is left as a bare URL (the player page then defaults to the
    player's most recent recorded season, which for a current-season context
    is the current season). A season the player has no data for is handled by
    the route, which falls back to the default season. Registered as the
    `player_url` Jinja global."""
    try:
        s = int(season) if season is not None else None
    except (TypeError, ValueError):
        s = None
    if s and s != CURRENT_SEASON:
        return f'/player/{player_id}?season={s}'
    return f'/player/{player_id}'


app.jinja_env.globals['player_url'] = player_url


def clean_play_text(text):
    """Normalize raw play-by-play descriptions for consistent display.

    Two source feeds mix in this data: ESPN (mixed case, zero-padded yard
    lines like "Miami00"/"IND05") and an NCAA feed (ALL-CAPS with 1-digit
    yard lines like "MIAMI16"). Both render awkwardly, so:
      • split a team token glued to its yard number and drop the pad —
        "Miami00" -> "Miami 0", "IND05" -> "IND 5", "MIAMI16" -> "MIAMI 16";
      • title-case ALL-CAPS words (TOUCHDOWN, JOYCE, MIAMI) so casing matches
        the ESPN feed, leaving short abbreviations (TD, IND, LS, QB) alone.
    """
    if not text:
        return text
    text = re.sub(r'\b([A-Za-z]{2,})(\d{1,2})\b',
                  lambda m: f"{m.group(1)} {int(m.group(2))}", text)
    text = re.sub(r'\b[A-Z]{2,}\b',
                  lambda m: m.group(0)[:1] + m.group(0)[1:].lower()
                  if len(m.group(0)) >= 4 else m.group(0), text)
    return text


@app.route('/leaderboards/teams')
@app.route('/leaderboards/teams/<category>')
@cache.cached(timeout=21600, query_string=True)  # view/team are part of the query string, so each combo caches separately
def leaderboards_teams(category='savant'):
    if category not in TEAM_CATEGORY_DEFAULTS:
        category = 'offense'

    season      = requested_season()
    conf_filter = request.args.get('conf', '')
    team_filter = request.args.get('team', '')
    sort_col    = request.args.get('sort', '')
    sort_dir    = request.args.get('dir', '')
    page_raw    = request.args.get('page', '1')
    view        = request.args.get('view', 'standard')
    view        = view if TEAM_COLUMNS[category].get(view) else 'standard'
    heat        = request.args.get('heat', '1') != '0'
    search_q    = request.args.get('q', '').strip()[:40]
    per_page    = _lb_per_page()

    column_defs = TEAM_COLUMNS[category][view]

    default_sort, default_dir = TEAM_CATEGORY_DEFAULTS[category]
    if default_sort not in {c[0] for c in column_defs}:
        # A view without the category's headline stat opens on its own first column.
        default_sort = next(c[0] for c in column_defs if c[3])
        default_dir = 'asc' if default_sort in TEAM_LOWER_BETTER else 'desc'
    if sort_col not in TEAM_SORTABLE_COLS:
        sort_col = default_sort
        sort_dir = default_dir
    elif not sort_dir:
        sort_dir = 'desc'
    dir_sql   = 'ASC' if sort_dir == 'asc' else 'DESC'
    sort_sql  = TEAM_SORTABLE_COLS[sort_col]  # table-qualified — avoids ambiguous-column errors

    higher_better = sort_col not in TEAM_LOWER_BETTER
    goodness_dir  = 'DESC' if higher_better else 'ASC'

    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT DISTINCT conference FROM teams WHERE conference IS NOT NULL ORDER BY conference')
        conferences = [r[0] for r in cursor.fetchall() if r[0] not in FCS_CONFS]
        all_teams = get_teams_by_conference(cursor)

        fcs_in   = "','".join(FCS_CONFS)
        conf_sql = "AND t.conference = %s" if conf_filter else ""
        team_sql = "AND t.name = %s" if team_filter else ""
        params   = []
        if conf_filter: params.append(conf_filter)
        if team_filter: params.append(team_filter)

        cursor.execute(f'''
            SELECT COUNT(*) FROM teams t
            WHERE t.conference NOT IN ('{fcs_in}') {_promoted_fbs_exclusion(season, 't.name')}
            {conf_sql} {team_sql}
        ''', params)
        page, offset, pagination = _pagination_ctx(page_raw, cursor.fetchone()[0])
        rank_poll = team_rank_poll(cursor, season)

        cursor.execute(f'''
            SELECT
                t.name, t.conference, t.logo_dark, t.color, ar.rank as ap_rank,
                ts.off_ppa, ts.off_success_rate, ts.off_explosiveness, ts.off_power_success,
                ts.off_line_yards, ts.off_second_level_yards, ts.off_open_field_yards,
                ts.off_rushing_plays_ppa, ts.off_passing_plays_ppa,
                ts.off_rushing_success_rate, ts.off_passing_success_rate,
                ts.off_rushing_explosiveness, ts.off_passing_explosiveness,
                ts.def_ppa, ts.def_success_rate, ts.def_explosiveness, ts.def_power_success,
                ts.def_stuff_rate, ts.def_line_yards, ts.def_second_level_yards, ts.def_open_field_yards,
                adv.def_havoc_total, adv.def_havoc_front7, adv.def_havoc_db,
                adv.off_scoring_opps, adv.off_pts_per_opp, adv.off_field_pos_avg_start,
                sp.rating, sp.offense_rating, sp.defense_rating, sp.special_teams_rating, sp.ranking,
                svr.net_rating, svr.off_rating, svr.def_rating, svr.sos,
                svr.games AS svr_games, svr.raw_off, svr.raw_def,
                svr.drives_off, svr.drives_def, svr.net_ranking,
                bx.tov_margin, bx.tov_margin_pg, bx.tov_pg, bx.takeaways_pg,
                bx.pen_pg, bx.pen_yds_pg, bx.top_pg,
                ats.ats_pct, ats.ats_w, ats.ats_l, ats.ats_p,
                ats.cover_margin, ats.ou_over, ats.ou_under,
                pt.pts_pg, pt.opp_pts_pg, {', '.join(f'bs.{k}' for k in _BASIC_SQL)},
                RANK() OVER (ORDER BY {sort_sql} {goodness_dir} NULLS LAST) as goodness_rank
            FROM teams t
            LEFT JOIN team_stats ts ON ts.team = t.name AND ts.season = {season}
            LEFT JOIN team_advanced adv ON adv.team = t.name AND adv.season = {season}
            LEFT JOIN sp_ratings sp ON sp.team = t.name AND sp.season = {season}
            LEFT JOIN savant_ratings svr ON svr.team = t.name AND svr.season = {season}
            -- Turnovers / penalties / possession: CFBD's season totals in
            -- team_season_stats, which every season has (game_boxstats stops at 2025).
            LEFT JOIN (
                SELECT team, take - tov AS tov_margin, (take - tov) / gp AS tov_margin_pg,
                       tov / gp AS tov_pg, take / gp AS takeaways_pg,
                       pen / gp AS pen_pg, pen_yds / gp AS pen_yds_pg,
                       poss / gp / 60.0 AS top_pg
                  FROM (
                    SELECT team,
                           NULLIF(sum(value) FILTER (WHERE stat = 'games'), 0) AS gp,
                           sum(value) FILTER (WHERE stat = 'turnovers') AS tov,
                           sum(value) FILTER (WHERE stat = 'turnoversOpponent') AS take,
                           sum(value) FILTER (WHERE stat = 'penalties') AS pen,
                           sum(value) FILTER (WHERE stat = 'penaltyYards') AS pen_yds,
                           sum(value) FILTER (WHERE stat = 'possessionTime') AS poss
                      FROM team_season_stats WHERE season = {season} GROUP BY team
                  ) s
            ) bx ON bx.team = t.name
            -- Against the spread. betting_lines stores the spread from the home
            -- side's perspective with negative meaning the home team is favoured,
            -- so the home team covers when (home margin + spread) > 0 and the away
            -- team's result is the negation. Checked against a decade: the two
            -- sides come out 8504-8504, which is the shape a spread should have.
            LEFT JOIN (
                SELECT team,
                       sum(CASE WHEN cover > 0 THEN 1 ELSE 0 END)::float
                         / NULLIF(sum(CASE WHEN cover <> 0 THEN 1 ELSE 0 END), 0) AS ats_pct,
                       sum(CASE WHEN cover > 0 THEN 1 ELSE 0 END) AS ats_w,
                       sum(CASE WHEN cover < 0 THEN 1 ELSE 0 END) AS ats_l,
                       sum(CASE WHEN cover = 0 THEN 1 ELSE 0 END) AS ats_p,
                       avg(cover) AS cover_margin,
                       sum(CASE WHEN ou IS NOT NULL AND tot > ou THEN 1 ELSE 0 END) AS ou_over,
                       sum(CASE WHEN ou IS NOT NULL AND tot < ou THEN 1 ELSE 0 END) AS ou_under
                  FROM (
                    SELECT g.home_team AS team,
                           (g.home_points - g.away_points) + b.spread AS cover,
                           b.over_under AS ou, (g.home_points + g.away_points) AS tot
                      FROM games g JOIN betting_lines b ON b.game_id = g.id
                     WHERE g.season = {season} AND g.completed = 1
                       AND g.home_points IS NOT NULL AND b.spread IS NOT NULL
                    UNION ALL
                    SELECT g.away_team,
                           -((g.home_points - g.away_points) + b.spread),
                           b.over_under, (g.home_points + g.away_points)
                      FROM games g JOIN betting_lines b ON b.game_id = g.id
                     WHERE g.season = {season} AND g.completed = 1
                       AND g.home_points IS NOT NULL AND b.spread IS NOT NULL
                  ) bl GROUP BY team
            ) ats ON ats.team = t.name
            -- Box-score totals for both sides (pipeline/fetch_team_stats.py).
            LEFT JOIN (
                SELECT team, {', '.join(f'{e} AS {k}' for k, e in _BASIC_SQL.items())}
                  FROM team_season_stats WHERE season = {season} GROUP BY team
            ) bs ON bs.team = t.name
            -- Points from the scores themselves, every completed game.
            LEFT JOIN (
                SELECT team, avg(pf) AS pts_pg, avg(pa) AS opp_pts_pg FROM (
                    SELECT home_team AS team, home_points AS pf, away_points AS pa
                      FROM games WHERE season = {season} AND completed = 1 AND home_points IS NOT NULL
                    UNION ALL
                    SELECT away_team, away_points, home_points
                      FROM games WHERE season = {season} AND completed = 1 AND home_points IS NOT NULL
                ) sc GROUP BY team
            ) pt ON pt.team = t.name
            -- The rank beside the name: the committee's latest ranking once
            -- there is one, else the FINAL AP poll (get_team_ranks). Each side
            -- is pinned to a single ranking, since both tables hold every week
            -- and an unpinned join multiplies each ranked team's row.
            LEFT JOIN (
                SELECT team, rank FROM cfp_rankings
                WHERE season = {season}
                  AND week = (SELECT MAX(week) FROM cfp_rankings WHERE season = {season})
                UNION ALL
                SELECT team, rank FROM ap_rankings
                WHERE season = {season}
                  AND NOT EXISTS (SELECT 1 FROM cfp_rankings WHERE season = {season})
                  AND (season_type, week) = (
                      SELECT season_type, week FROM ap_rankings WHERE season = {season}
                      ORDER BY (season_type = 'postseason') DESC, week DESC LIMIT 1)
            ) ar ON ar.team = t.name
            WHERE t.conference NOT IN ('{fcs_in}') {_promoted_fbs_exclusion(season, 't.name')}
            {conf_sql} {team_sql}
            ORDER BY {sort_sql} {dir_sql} NULLS LAST
        ''', params)
        cols = [d[0] for d in cursor.description]

        def _r(v, nd=3): return round(v, nd) if v is not None else None
        def _pct(v): return round(v * 100, 1) if v is not None else None

        # The page used to be sliced in SQL. It is fetched whole now — there are
        # ~136 FBS teams, so this is a smaller result than a single page of
        # players — because the heat has to be computed against the entire pool.
        # A percentile taken from 25 visible rows would say something different
        # on every page, which is exactly what it must not do.
        teams_out = []
        for i, row in enumerate(cursor.fetchall()):
            d = dict(zip(cols, row))
            is_good = d['goodness_rank'] is not None and pagination['total_count'] and \
                      d['goodness_rank'] <= max(1, pagination['total_count'] // 2)
            bg = _hex_to_rgba(d['color'], 0.14) if d['color'] else None
            if bg is None:
                bg = 'rgba(52,211,153,0.1)' if is_good else 'rgba(248,113,113,0.1)'
            teams_out.append({
                'rank': i + 1, 'name': d['name'], 'conf': d['conference'],
                'logo': d['logo_dark'], 'color': d['color'], 'ap_rank': d['ap_rank'],
                'sort_bg': bg,
                'off_ppa': _r(d['off_ppa']), 'off_success_rate': _pct(d['off_success_rate']),
                'off_explosiveness': _r(d['off_explosiveness']), 'off_power_success': _pct(d['off_power_success']),
                'off_line_yards': _r(d['off_line_yards'], 2), 'off_second_level_yards': _r(d['off_second_level_yards'], 2),
                'off_open_field_yards': _r(d['off_open_field_yards'], 2),
                'off_rushing_plays_ppa': _r(d['off_rushing_plays_ppa']), 'off_passing_plays_ppa': _r(d['off_passing_plays_ppa']),
                'off_rushing_success_rate': _pct(d['off_rushing_success_rate']), 'off_passing_success_rate': _pct(d['off_passing_success_rate']),
                'off_rushing_explosiveness': _r(d['off_rushing_explosiveness']), 'off_passing_explosiveness': _r(d['off_passing_explosiveness']),
                'def_ppa': _r(d['def_ppa']), 'def_success_rate': _pct(d['def_success_rate']),
                'def_explosiveness': _r(d['def_explosiveness']), 'def_power_success': _pct(d['def_power_success']),
                'def_stuff_rate': _pct(d['def_stuff_rate']), 'def_line_yards': _r(d['def_line_yards'], 2),
                'def_second_level_yards': _r(d['def_second_level_yards'], 2), 'def_open_field_yards': _r(d['def_open_field_yards'], 2),
                'def_havoc_total': _pct(d['def_havoc_total']), 'def_havoc_front7': _pct(d['def_havoc_front7']),
                'def_havoc_db': _pct(d['def_havoc_db']),
                'tov_margin': int(d['tov_margin']) if d['tov_margin'] is not None else None,
                'tov_margin_pg': _r(d['tov_margin_pg'], 2), 'tov_pg': _r(d['tov_pg'], 2),
                'takeaways_pg': _r(d['takeaways_pg'], 2), 'pen_pg': _r(d['pen_pg'], 2),
                'pen_yds_pg': _r(d['pen_yds_pg'], 1), 'top_pg': _r(d['top_pg'], 1),
                'ats_pct': _pct(d['ats_pct']),
                'ats_w': d['ats_w'], 'ats_l': d['ats_l'], 'ats_p': d['ats_p'],
                'cover_margin': _r(d['cover_margin'], 1),
                'ou_over': d['ou_over'], 'ou_under': d['ou_under'],
                'pts_pg': _r(d['pts_pg'], 1), 'opp_pts_pg': _r(d['opp_pts_pg'], 1),
                **{k: _basic_val(k, d[k]) for k in _BASIC_SQL},
                'off_scoring_opps': d['off_scoring_opps'], 'off_pts_per_opp': _r(d['off_pts_per_opp'], 2),
                'off_field_pos_avg_start': _r(d['off_field_pos_avg_start'], 1),
                'rating': _r(d['rating'], 1), 'offense_rating': _r(d['offense_rating'], 1),
                'defense_rating': _r(d['defense_rating'], 1), 'special_teams_rating': _r(d['special_teams_rating'], 1),
                'ranking': d['ranking'],
                'net_rating': _r(d['net_rating'], 1), 'off_rating': _r(d['off_rating'], 1),
                'def_rating': _r(d['def_rating'], 1), 'sos': _r(d['sos'], 1),
                'svr_games': d['svr_games'], 'raw_off': _r(d['raw_off'], 1), 'raw_def': _r(d['raw_def'], 1),
                'drives_off': d['drives_off'], 'drives_def': d['drives_def'],
                'net_ranking': d['net_ranking'],
                # unavailable-in-dataset columns, kept as None so column_defs 'na' entries render consistently
                'def_passing_plays_ppa': None, 'def_passing_success_rate': None, 'def_passing_explosiveness': None,
                'def_rushing_plays_ppa': None, 'def_rushing_success_rate': None, 'def_rushing_explosiveness': None,
            })

        # Heat over the whole pool, then slice the page out of it.
        pool_avg = _attach_heat(teams_out, column_defs, TEAM_LOWER_BETTER)
        pool_size = len(teams_out)
        leaders = _lb_leaders(teams_out, 'team', category, TEAM_LOWER_BETTER, view)
        # The Savant board's profile column plots offense against defense on
        # one scale; the scale spans the pool so every row is comparable.
        profile = None
        if category == 'savant':
            pts = [v for t in teams_out for v in (t.get('off_rating'), t.get('def_rating')) if v is not None]
            if pts:
                profile = {'lo': min(pts), 'hi': max(pts)}
        teams_out = _lb_search(teams_out, search_q)
        page, offset, pagination = _pagination_ctx(page_raw, len(teams_out), per_page)
        teams_out = teams_out[offset:offset + per_page]
    finally:
        release_db(conn)

    current_filters = {
        'mode': 'team', 'category': category, 'view': view, 'season': season,
        'conf': conf_filter, 'team': team_filter,
        'sort': sort_col, 'dir': sort_dir,
        'heat': '1' if heat else '0', 'q': search_q, 'n': per_page,
    }
    # Say why a borrowed-table category is empty rather than leaving a grid of
    # dashes to read as a bug.
    category_note = None
    if category == 'betting' and teams_out and all(t.get('ats_pct') is None for t in teams_out):
        category_note = (f'Betting lines run through {_category_last_season(category)}. '
                         f'Nothing is recorded for {season} yet, so this table is empty '
                         f'for the season selected.')

    views = [(v, v.title()) for v, cols in TEAM_COLUMNS[category].items() if cols]
    return render_template('leaderboards.html',
        mode='team', views=views, teams=teams_out, category=category, view=view, rank_poll=rank_poll,
        category_note=category_note,
        season=season, available_seasons=get_available_seasons(),
        conferences=conferences, all_teams=all_teams,
        conf_filter=conf_filter, team_filter=team_filter,
        sort_col=sort_col, sort_dir=sort_dir,
        column_defs=column_defs, current_filters=current_filters,
        has_advanced=len(views) > 1,
        pagination=pagination,
        column_groups=TEAM_COLUMN_GROUPS.get((category, view)),
        pool_avg=pool_avg, pool_size=pool_size,
        heat=heat, leaders=leaders, search_q=search_q, per_page=per_page,
        per_page_choices=LEADERBOARD_PER_PAGE_CHOICES, profile=profile,
        sortable_keys={c[0] for c in column_defs if c[3]},
    )

@app.route('/teams')
@cache.cached(timeout=86400)  # 24 hours — basically static
def teams():
    conn = get_db()
    try:
        cursor = conn.cursor()
        # The current season's poll (the preseason one before week 1), not last
        # season's final — this grid is the league as it stands now.
        ap_rankings = get_team_ranks(cursor, forward_season())
        conf_logos = get_conference_logos(cursor)
        # Exclude FCS programs (present only for opponent-logo lookups on
        # schedule/game pages) so they never surface on this FBS-only grid.
        cursor.execute('SELECT name, conference, logo_dark, color, alt_color FROM teams '
                       'WHERE conference NOT IN %s ORDER BY conference, name', (FCS_CONFS,))
        rows = cursor.fetchall()
    finally:
        release_db(conn)
    conf_order = ['SEC','Big Ten','Big 12','ACC','Pac-12','American Athletic','Mountain West','Sun Belt','Mid-American','Conference USA','FBS Independents']
    conferences = {}
    for team in rows:
        conf = team[1] or 'Other'
        if conf not in conferences: conferences[conf] = []
        conferences[conf].append(team)
    sorted_confs = OrderedDict()
    for conf in conf_order:
        if conf in conferences: sorted_confs[conf] = conferences[conf]
    for conf in conferences:
        if conf not in sorted_confs: sorted_confs[conf] = conferences[conf]
    return render_template('teams.html', conferences=sorted_confs, ap_rankings=ap_rankings,
                           conf_logos=conf_logos)

# Preferred display order for conferences; anything not listed (e.g. Pac-12 in
# recent years, or historical leagues) sorts alphabetically after these.
STANDINGS_CONF_ORDER = ['SEC', 'Big Ten', 'Big 12', 'ACC', 'Pac-12',
                        'American Athletic', 'Mountain West', 'Sun Belt',
                        'Mid-American', 'Conference USA', 'FBS Independents']

@app.route('/standings')
@cache.cached(timeout=21600, query_string=True)
def standings():
    """Conference standings for every FBS conference in a season, ordered by
    CONFERENCE record (see conference_standings())."""
    # Follows the new season as soon as it has a schedule — an all-0-0 table for
    # the season being played beats last season's final table, and it fills in
    # from week 1. ?season= still reaches any year with results.
    _seasons = sorted(set(get_available_seasons()) | {forward_season()}, reverse=True)
    _req = request.args.get('season', type=int)
    season = _req if _req in _seasons else forward_season()
    all_st = conference_standings(season)
    conn = get_db()
    try:
        conf_logos = get_conference_logos(conn.cursor())
    finally:
        release_db(conn)
    ordered = [c for c in STANDINGS_CONF_ORDER if c in all_st] + \
              sorted(c for c in all_st if c not in STANDINGS_CONF_ORDER)
    standings_by_conf = [
        {'conf': c, 'logo': conf_logos.get(c), 'teams': all_st[c]} for c in ordered
    ]
    return render_template('standings.html', season=season,
                           seasons=_seasons,
                           standings_by_conf=standings_by_conf)

@lru_cache(maxsize=1)
def _svr_constants():
    """The Savant Rating's live calibration constants, read from the pipeline.

    The methodology page shows them as figures, and a copy retyped into main.py
    would drift the first time the model is recalibrated. The pipeline script is
    not importable from the web process (it parses argv and loads .env at import),
    so the four assignments are read from its source instead. Any that fail to
    parse fall back to the value in force when this was written.
    """
    out = {'hfa': 1.09, 'prior_drives': 35, 'regress': 0.80,
           'garbage': {2: 38, 3: 28, 4: 21}}
    try:
        src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                'pipeline', 'compute_savant_ratings.py')).read()
    except OSError:
        return out
    for key, name, cast in (('hfa', 'HFA_RATIO', float),
                            ('prior_drives', 'PRIOR_DRIVES', int),
                            ('regress', 'PRIOR_REGRESS', float)):
        m = re.search(rf'^{name}\s*=\s*([0-9.]+)', src, re.M)
        if m:
            out[key] = cast(m.group(1))
    m = re.search(r'^GARBAGE_MARGIN\s*=\s*\{([^}]*)\}', src, re.M)
    if m:
        pairs = dict(re.findall(r'(\d)\s*:\s*(\d+)', m.group(1)))
        if all(q in pairs for q in ('2', '3', '4')):
            out['garbage'] = {int(q): int(v) for q, v in pairs.items()}
    return out


@app.route('/savant-rating')
@cache.cached(timeout=86400)  # 24 hours — recomputed offline by pipeline/compute_savant_ratings.py
def savant_rating_methodology():
    """Plain-language methodology page for the Savant Rating (SVR) system."""
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('''
            SELECT sr.team, t.logo_dark, t.conference, sr.net_rating, sr.off_rating,
                   sr.def_rating, sr.sos, sr.net_ranking, ar.rank
            FROM savant_ratings sr
            JOIN teams t ON t.name = sr.team
            LEFT JOIN (
                -- The committee's latest ranking once out, else the final AP.
                SELECT team, rank FROM cfp_rankings
                WHERE season = %s AND week = (SELECT MAX(week) FROM cfp_rankings WHERE season = %s)
                UNION ALL
                SELECT team, rank FROM ap_rankings
                WHERE season = %s
                  AND NOT EXISTS (SELECT 1 FROM cfp_rankings WHERE season = %s)
                  AND (season_type, week) = (
                      SELECT season_type, week FROM ap_rankings WHERE season = %s
                      ORDER BY (season_type = 'postseason') DESC, week DESC LIMIT 1)
            ) ar ON ar.team = sr.team
            WHERE sr.season = %s
            ORDER BY sr.net_ranking
            LIMIT 10
        ''', (CURRENT_SEASON,) * 6)
        top10 = [{'team': r[0], 'logo': r[1], 'conf': r[2], 'net': r[3], 'off': r[4],
                  'def': r[5], 'sos': r[6], 'rank': r[7], 'ap': r[8]}
                 for r in cursor.fetchall()]
        rank_poll = team_rank_poll(cursor, CURRENT_SEASON)
        # COALESCE: SUM() over a season with no rows returns NULL, and the
        # template formats these with '{:,}' — which raised a TypeError and 500'd
        # the page the moment CURRENT_SEASON pointed at a season without ratings.
        # The averages replace a hardcoded "about 21.5" that had drifted: this
        # season's national offensive average is measured, not remembered.
        cursor.execute('''SELECT COUNT(*), COALESCE(SUM(drives_off), 0),
                                 COALESCE(SUM(games), 0) / 2,
                                 AVG(off_rating), AVG(def_rating)
                          FROM savant_ratings WHERE season = %s''', (CURRENT_SEASON,))
        n_teams, n_drives, n_games, avg_off, avg_def = cursor.fetchone()
        # The whole field and every completed FBS-vs-FBS game, for the hero's
        # schedule web and the offense/defense scatter.
        cursor.execute('''SELECT sr.team, t.conference, sr.off_rating, sr.def_rating, sr.net_ranking
                          FROM savant_ratings sr JOIN teams t ON t.name = sr.team
                          WHERE sr.season = %s AND sr.net_ranking IS NOT NULL
                          ORDER BY sr.net_ranking''', (CURRENT_SEASON,))
        field = cursor.fetchall()
        cursor.execute('SELECT home_team, away_team FROM games '
                       'WHERE season = %s AND home_points IS NOT NULL', (CURRENT_SEASON,))
        rated = {r[0] for r in field}
        games = [g for g in cursor.fetchall() if g[0] in rated and g[1] in rated]
    finally:
        release_db(conn)
    svr = _svr_constants()
    dpg = n_drives / (2 * n_games) if n_games else 10.0
    return render_template('savant_rating.html', top10=top10, season=CURRENT_SEASON, rank_poll=rank_poll,
                           n_teams=n_teams, n_drives=n_drives, n_games=n_games,
                           avg_off=avg_off, avg_def=avg_def, svr=svr,
                           fig=_svr_figures(field, games, top10, avg_off, svr, dpg))


def _svr_figures(field, games, top10, avg_off, svr, dpg):
    """SVG geometry for the /savant-rating charts, in each chart's own viewBox units.

    field: (team, conference, off, def, rank) for every rated team, best first.
    The template only draws what this returns, so a season with no ratings yet
    gets None for the data charts and the page renders its prose without them.
    """
    out = {'dpg': dpg, 'n_games_drawn': len(games)}
    # Prior share after g games: the anchor is worth PRIOR_DRIVES drives, each
    # game adds about dpg counted drives.
    pd_ = svr['prior_drives']
    share = lambda g: pd_ / (pd_ + dpg * g)
    W, H, L, R, T, B = 560, 260, 40, 16, 18, 38
    px = lambda g: L + g / 12 * (W - L - R)
    py = lambda s: T + (1 - s) * (H - T - B)
    pts = [(px(i / 4), py(share(i / 4))) for i in range(49)]
    out['prior'] = {
        'line': ' '.join(f'{x:.1f},{y:.1f}' for x, y in pts),
        'area': f'M{px(0):.1f},{py(0):.1f} L' + ' L'.join(f'{x:.1f},{y:.1f}' for x, y in pts)
                + f' L{px(12):.1f},{py(0):.1f} Z',
        'grid': [{'y': round(py(s), 1), 'label': f'{int(s * 100)}%'} for s in (0, .25, .5, .75, 1)],
        'xticks': [{'x': round(px(g), 1), 'label': g} for g in range(0, 13, 3)],
        'marks': [{'x': round(px(g), 1), 'y': round(py(share(g)), 1), 'g': g,
                   'pct': round(share(g) * 100)} for g in (3, 8)],
        'after3': round(share(3) * 100), 'after12': round(share(12) * 100),
    }
    if not field:
        out['orbit'] = out['scatter'] = None
        return out
    lead = field[0][0]
    top_names = {t['team'] for t in top10}

    # Scatter: offense across, defense down (fewest allowed at the top).
    W, H, L, R, T, B = 560, 380, 44, 16, 44, 40
    sx = lambda v: L + (v - 5) / 45 * (W - L - R)
    sy = lambda v: T + (v - 5) / 35 * (H - T - B)
    avg = avg_off or 0
    out['scatter'] = {
        'xticks': [{'x': round(sx(v), 1), 'label': v} for v in range(10, 51, 10)],
        'yticks': [{'y': round(sy(v), 1), 'label': v} for v in range(10, 41, 10)],
        'avg_x': round(sx(avg), 1), 'avg_y': round(sy(avg), 1),
        'dots': [{'x': round(sx(o), 1), 'y': round(sy(d), 1), 'top': rk <= 10}
                 for _, _, o, d, rk in reversed(field)],
        'lead': {'x': round(sx(field[0][2]), 1), 'y': round(sy(field[0][3]), 1)},
        'top': T, 'bottom': H - B, 'left': L, 'right': W - R,
    }

    # Orbit: conferences around the circle (largest first, from twelve o'clock),
    # rank outward from the centre on a square-root scale so the top ten get room.
    size = 720
    c, r0, r1 = size / 2, 26, size / 2 - 80
    n = len(field)
    rad = lambda rk: r0 + math.sqrt((rk - 1) / max(n - 1, 1)) * (r1 - r0)
    by = defaultdict(list)
    for row in field:
        by['Independent' if row[1] == 'FBS Independents' else (row[1] or 'Other')].append(row)
    confs = sorted(by, key=lambda k: (-len(by[k]), k))
    gap = 0.07
    span = 2 * math.pi - gap * len(confs)
    pos, labels, a = {}, [], -math.pi / 2
    short = {'American Athletic': 'American', 'Conference USA': 'C-USA',
             'Mid-American': 'MAC', 'Mountain West': 'MWC'}
    for k in confs:
        seg = span * len(by[k]) / n
        for i, row in enumerate(by[k]):
            th = a + seg * (i + .5) / len(by[k])
            pos[row[0]] = (c + rad(row[4]) * math.cos(th), c + rad(row[4]) * math.sin(th), row[4])
        if len(by[k]) >= 4:
            th = a + seg / 2
            cos = math.cos(th)
            labels.append({'x': round(c + (r1 + 34) * cos, 1),
                           'y': round(c + (r1 + 34) * math.sin(th) + 4, 1),
                           'anchor': 'middle' if abs(cos) < .3 else ('start' if cos > 0 else 'end'),
                           'name': short.get(k, k)})
        a += seg + gap
    edges = {'cold': [], 'warm': [], 'hot': []}
    for h, w in games:
        (x1, y1, _), (x2, y2, _) = pos[h], pos[w]
        qx, qy = c + ((x1 + x2) / 2 - c) * .55, c + ((y1 + y2) / 2 - c) * .55
        d = f'M{x1:.1f} {y1:.1f} Q{qx:.1f} {qy:.1f} {x2:.1f} {y2:.1f}'
        kind = 'hot' if lead in (h, w) else 'warm' if (h in top_names or w in top_names) else 'cold'
        edges[kind].append(d)
    th = -math.pi / 2 - gap / 2  # rank labels sit in the empty wedge at twelve o'clock
    lx, ly, _ = pos[lead]
    out['orbit'] = {
        'size': size, 'c': c, 'outer': round(r1 + 14, 1), 'edges': edges,
        'rings': [{'r': round(rad(rk), 1), 'label': 'Top 10' if rk == 10 else rk,
                   'lx': round(c + rad(rk) * math.cos(th), 1),
                   'ly': round(c + rad(rk) * math.sin(th) + 4, 1)}
                  for rk in (10, 25, 50, 100) if rk <= n],
        'dots': [{'x': round(x, 1), 'y': round(y, 1), 'top': rk <= 10}
                 for x, y, rk in sorted(pos.values(), key=lambda p: -p[2])],
        'labels': labels, 'lead': {'team': lead, 'x': round(lx, 1), 'y': round(ly, 1)},
    }
    return out


# ── Savant Forecast methodology ─────────────────────────────────────────────
# Relative influence of each input family, as a share of the summed absolute
# standardized logistic coefficients in forecast_model.json. Hardcoded rather
# than read at request time: main.py never loads the artifact (only
# pipeline/predict_games.py does), and a cosmetic bar chart is not a reason to
# couple the web process to a model file. Recompute after any retrain with
# tools/forecast_family_shares.py and update these four numbers.
FORECAST_FAMILIES = [
    ('In-season form', 61.1,
     'Game-by-game Elo, points scored and allowed per game, record, games played.',
     'var(--accent)'),
    ('Roster & recruiting', 18.4,
     'Four-year recruiting average, returning production, transfer-portal talent.',
     '#34d399'),
    ('Preseason priors', 16.7,
     "Last season's SP+ and Savant Net, and a flag for teams that have neither.",
     '#c084fc'),
    ('Situation', 3.7,
     'Neutral site, postseason, days of rest, week of the season.',
     '#f0a868'),
]

# Every FBS team, per season — realignment-safe, and the same membership test
# the standings use. A game is FBS-vs-FBS only when BOTH sides appear.
_FBS_SET = '(SELECT DISTINCT team AS t, season AS s FROM sp_ratings)'


def _fc_games(cursor, order_sql, limit, where_extra=''):
    """Completed, graded, FBS-vs-FBS forecasts with the result attached."""
    cursor.execute(f'''
        SELECT gp.game_id, gp.season, gp.week, gp.home_team, gp.away_team,
               gp.home_prob, gp.correct, g.home_points, g.away_points,
               g.neutral_site, ht.logo_dark, at.logo_dark, ht.color, at.color
        FROM game_predictions gp
        JOIN games g  ON g.id = gp.game_id
        JOIN {_FBS_SET} hf ON hf.t = gp.home_team AND hf.s = gp.season
        JOIN {_FBS_SET} af ON af.t = gp.away_team AND af.s = gp.season
        LEFT JOIN teams ht ON ht.name = gp.home_team
        LEFT JOIN teams at ON at.name = gp.away_team
        WHERE gp.scored = 1
          AND g.home_points IS NOT NULL AND g.away_points IS NOT NULL
          {where_extra}
        ORDER BY {order_sql}
        LIMIT %s
    ''', (limit,))
    out = []
    for r in cursor.fetchall():
        home_won = r[7] > r[8]
        out.append({
            'id': r[0], 'season': r[1], 'week': r[2],
            'home': r[3], 'away': r[4], 'home_prob': r[5], 'correct': r[6],
            'home_pts': r[7], 'away_pts': r[8], 'neutral': r[9],
            'home_logo': r[10], 'away_logo': r[11],
            'home_color': r[12], 'away_color': r[13],
            'winner': r[3] if home_won else r[4],
            'margin': abs(r[7] - r[8]),
        })
    return out


@app.route('/savant-forecast')
@cache.cached(timeout=21600)  # 6h — refreshed when pipeline/predict_games.py scores a week
def savant_forecast_methodology():
    """Plain-language methodology page for the Savant Forecast win-probability
    model, with its own accuracy, calibration and most interesting calls."""
    conn = get_db()
    try:
        cursor = conn.cursor()

        # Headline accuracy, split by opponent class. Mixing them would be
        # flattering and meaningless: an FBS team beats an FCS team ~93% of the
        # time, so those games inflate straight-up accuracy without the model
        # having said anything difficult.
        cursor.execute(f'''
            SELECT (hf.t IS NOT NULL AND af.t IS NOT NULL) AS both_fbs,
                   COUNT(*), AVG(gp.correct::float),
                   AVG(POWER(gp.home_prob - gp.home_won, 2)), AVG(gp.home_won::float)
            FROM game_predictions gp
            LEFT JOIN {_FBS_SET} hf ON hf.t = gp.home_team AND hf.s = gp.season
            LEFT JOIN {_FBS_SET} af ON af.t = gp.away_team AND af.s = gp.season
            WHERE gp.scored = 1
            GROUP BY 1
        ''')
        fbs = {'n': 0, 'acc': None, 'brier': None, 'home': None}
        fcs = {'n': 0, 'acc': None, 'brier': None, 'home': None}
        for both, n, acc, brier, home in cursor.fetchall():
            (fbs if both else fcs).update(
                n=n, acc=None if acc is None else float(acc) * 100,
                brier=None if brier is None else float(brier),
                home=None if home is None else float(home) * 100)

        # Every graded FBS call, for the hero: the favourite's probability and
        # whether it won. Graded counts per season, for the frozen-record chart.
        cursor.execute(f'''
            SELECT GREATEST(gp.home_prob, 1 - gp.home_prob), gp.correct
            FROM game_predictions gp
            JOIN {_FBS_SET} hf ON hf.t = gp.home_team AND hf.s = gp.season
            JOIN {_FBS_SET} af ON af.t = gp.away_team AND af.s = gp.season
            WHERE gp.scored = 1''')
        swarm = _fc_swarm(cursor.fetchall())
        cursor.execute('''SELECT season, COUNT(*) FROM game_predictions
                          WHERE scored = 1 GROUP BY 1 ORDER BY 1''')
        by_season = cursor.fetchall()

        cursor.execute('''SELECT MIN(season), MAX(season)
                          FROM game_predictions WHERE scored = 1''')
        span = cursor.fetchone()

        # Calibration: does "70%" mean 70%? Bucketed on the FAVOURITE's
        # probability so every bucket runs 50-100% and `correct` is the
        # matching hit rate.
        cursor.execute(f'''
            SELECT width_bucket(GREATEST(gp.home_prob, 1 - gp.home_prob), 0.5, 1.0, 5),
                   COUNT(*), AVG(GREATEST(gp.home_prob, 1 - gp.home_prob)),
                   AVG(gp.correct::float)
            FROM game_predictions gp
            JOIN {_FBS_SET} hf ON hf.t = gp.home_team AND hf.s = gp.season
            JOIN {_FBS_SET} af ON af.t = gp.away_team AND af.s = gp.season
            WHERE gp.scored = 1
            GROUP BY 1 ORDER BY 1
        ''')
        _labels = ['50–60%', '60–70%', '70–80%', '80–90%', '90–100%']
        calib = [{'label': _labels[min(int(b), 5) - 1], 'n': n,
                  'pred': float(p) * 100, 'act': float(a) * 100}
                 for b, n, p, a in cursor.fetchall() if 1 <= int(b) <= 5]

        # Where the model is actually useful. The honest finding on the page:
        # on one-possession games it is barely better than a coin flip.
        cursor.execute(f'''
            SELECT CASE WHEN ABS(g.home_points - g.away_points) <= 8  THEN 0
                        WHEN ABS(g.home_points - g.away_points) <= 16 THEN 1
                        WHEN ABS(g.home_points - g.away_points) <= 24 THEN 2
                        ELSE 3 END AS band,
                   COUNT(*), AVG(gp.correct::float)
            FROM game_predictions gp
            JOIN games g ON g.id = gp.game_id
            JOIN {_FBS_SET} hf ON hf.t = gp.home_team AND hf.s = gp.season
            JOIN {_FBS_SET} af ON af.t = gp.away_team AND af.s = gp.season
            WHERE gp.scored = 1 AND g.home_points IS NOT NULL
            GROUP BY 1 ORDER BY 1
        ''')
        _bands = ['One possession', 'Two scores', 'Three scores', 'Four scores or more']
        _sub = ['8 points or fewer', '9–16', '17–24', '25+']
        bands = [{'label': _bands[b], 'sub': _sub[b], 'n': n, 'acc': float(a) * 100}
                 for b, n, a in cursor.fetchall()]

        # The games the model refused to call, and the ones it called loudest
        # and got wrong.
        coin = _fc_games(cursor, 'ABS(gp.home_prob - 0.5) ASC', 10)
        upsets = _fc_games(cursor, 'ABS(gp.home_prob - 0.5) DESC', 8,
                           'AND gp.correct = 0')
    finally:
        release_db(conn)

    return render_template('savant_forecast.html',
                           fbs=fbs, fcs=fcs, span=span, calib=calib,
                           bands=bands, coin=coin, upsets=upsets,
                           families=FORECAST_FAMILIES, swarm=swarm,
                           by_season=by_season,
                           cal_gap=max(calib, key=lambda c: abs(c['pred'] - c['act']), default=None))


def _fc_swarm(rows):
    """Dot geometry for the /savant-forecast hero: one dot per graded call.

    rows: (favourite's probability, correct) pairs. Calls are binned 2 points
    wide from 50% to 100%; hits stack up from the axis, misses hang below it,
    two dots per row. `expect` is how deep each column's misses would reach
    if every probability in it were exactly right.
    """
    if not rows:
        return None
    bins = [[0, 0, 0.0] for _ in range(25)]          # hits, misses, sum of p
    for p, correct in rows:
        b = bins[min(int((float(p) - 0.5) * 50), 24)]
        b[0 if correct else 1] += 1
        b[2] += float(p)
    pitch, left, width = 11, 44, 760
    cw = (width - left - 16) / 25
    up = max(math.ceil(b[0] / 2) for b in bins)
    down = max(max(math.ceil(b[1] / 2) for b in bins),
               max(math.ceil((b[0] + b[1]) * (1 - b[2] / max(b[0] + b[1], 1)) / 2) for b in bins))
    top = 24
    axis_top = top + up * pitch + 4
    axis_bot = axis_top + 30
    hits, misses, expect = [], [], []
    for i, (h, m, ps) in enumerate(bins):
        cx = left + cw * (i + 0.5)
        for k in range(h):
            hits.append((round(cx + (k % 2 - 0.5) * pitch, 1), round(axis_top - 4 - pitch * (k // 2) - pitch / 2, 1)))
        for k in range(m):
            misses.append((round(cx + (k % 2 - 0.5) * pitch, 1), round(axis_bot + 4 + pitch * (k // 2) + pitch / 2, 1)))
        n = h + m
        if n:
            rows_ = n * (1 - ps / n) / 2
            expect.append({'x1': round(cx - cw / 2 + 2, 1), 'x2': round(cx + cw / 2 - 2, 1),
                           'y': round(axis_bot + 4 + rows_ * pitch, 1)})
    return {'w': width, 'h': round(axis_bot + 4 + down * pitch + 12),
            'hits': hits, 'misses': misses, 'expect': expect,
            'axis_top': axis_top, 'axis_mid': axis_top + 19, 'axis_bot': axis_bot,
            'ticks': [{'x': round(left + cw * (v - 50) / 2, 1), 'label': f'{v}%'} for v in range(50, 101, 10)],
            'left': left, 'right': width - 16, 'n': len(rows)}


# ── Returning Production ────────────────────────────────────────────────────
# Bill Connelly–style metric: what share of a team's PRIOR-season statistical
# production is retained on THIS season's roster (same school only — a player
# who transferred in produced nothing here last year, so he can't be
# "returning"). Split into offense and defense and ranked nationally.
#   Offense weight  = passing + rushing + receiving yards (the passer and the
#                     catcher are both credited, per the standard definition).
#   Defense weight  = tackles + 2·TFL + 3·sacks + 3·INT + passes-defended,
#                     a volume base with impact-play bonuses (no defensive
#                     "yards" exist to weight by).
def _rp_def_value(tot, tfl, sacks, ints, pd):
    return (tot or 0) + 2 * (tfl or 0) + 3 * (sacks or 0) + 3 * (ints or 0) + (pd or 0)


@data_cache.memoize(timeout=21600)
def _returning_production_ranks(season):
    """Every FBS team's offense/defense/overall returning-production percentage
    for `season` (vs season-1), plus national ranks.

    Precomputed weekly into pool_store (key `returning:{season}`) by
    pipeline/precompute.py; on a miss (e.g. a brand-new season, or right after a store
    reset) it computes live and writes back, the same self-healing pattern the
    percentile pools use. The @cache.memoize adds an in-process layer on top."""
    key = f"returning:{season}"
    stored = _pool_store_get(key)
    if stored is not None:
        return stored
    prior = season - 1
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('''
            SELECT ps.team, ps.player_id,
              SUM(CASE WHEN ps.category IN ('passing','rushing','receiving') AND ps.stat_type='YDS' THEN CAST(ps.stat AS REAL) ELSE 0 END) AS off_yds,
              SUM(CASE WHEN ps.category='defensive'     AND ps.stat_type='TOT'   THEN CAST(ps.stat AS REAL) ELSE 0 END) AS tot,
              SUM(CASE WHEN ps.category='defensive'     AND ps.stat_type='TFL'   THEN CAST(ps.stat AS REAL) ELSE 0 END) AS tfl,
              SUM(CASE WHEN ps.category='defensive'     AND ps.stat_type='SACKS' THEN CAST(ps.stat AS REAL) ELSE 0 END) AS sacks,
              SUM(CASE WHEN ps.category='defensive'     AND ps.stat_type='PD'    THEN CAST(ps.stat AS REAL) ELSE 0 END) AS pd,
              SUM(CASE WHEN ps.category='interceptions' AND ps.stat_type='INT'   THEN CAST(ps.stat AS REAL) ELSE 0 END) AS ints
            FROM player_stats ps
            WHERE ps.season = %s
            GROUP BY ps.team, ps.player_id
        ''', (prior,))
        prod = cur.fetchall()
        cur.execute('SELECT team, player_id FROM rosters WHERE season = %s', (season,))
        ret_set = {(t, str(pid)) for t, pid in cur.fetchall()}
        cur.execute('SELECT name FROM teams WHERE conference IS NOT NULL AND conference <> ALL(%s)',
                    (list(FCS_CONFS),))
        fbs = {r[0] for r in cur.fetchall()}
    finally:
        release_db(conn)

    teams = {}
    for team_name, pid, off_yds, tot, tfl, sacks, pd, ints in prod:
        d = teams.setdefault(team_name, {'off_tot': 0.0, 'off_ret': 0.0, 'def_tot': 0.0, 'def_ret': 0.0})
        ov = off_yds or 0.0
        dv = _rp_def_value(tot, tfl, sacks, ints, pd)
        d['off_tot'] += ov
        d['def_tot'] += dv
        if (team_name, str(pid)) in ret_set:
            d['off_ret'] += ov
            d['def_ret'] += dv

    for d in teams.values():
        d['off_pct'] = round(d['off_ret'] / d['off_tot'] * 100, 1) if d['off_tot'] > 0 else None
        d['def_pct'] = round(d['def_ret'] / d['def_tot'] * 100, 1) if d['def_tot'] > 0 else None
        tot_pool = d['off_tot'] + d['def_tot']
        d['overall_pct'] = round((d['off_ret'] + d['def_ret']) / tot_pool * 100, 1) if tot_pool > 0 else None

    fbs_teams = [t for t in teams if t in fbs]
    counts = {}
    for pct_key, rank_key in (('off_pct', 'off_rank'), ('def_pct', 'def_rank'), ('overall_pct', 'overall_rank')):
        ranked = sorted((t for t in fbs_teams if teams[t][pct_key] is not None),
                        key=lambda t: teams[t][pct_key], reverse=True)
        for i, t in enumerate(ranked, 1):
            teams[t][rank_key] = i
        counts[rank_key] = len(ranked)
    result = {'teams': teams, 'counts': counts}
    _pool_store_put(key, season, result)
    return result


def _returning_breakdown(cursor, team, prior, season, limit=4):
    """Top returning and departed prior-season contributors for one team,
    ranked by their share of the team's total production (offense + defense)."""
    cursor.execute('''
        SELECT ps.player_id, p.first_name, p.last_name, p.position,
          SUM(CASE WHEN ps.category IN ('passing','rushing','receiving') AND ps.stat_type='YDS' THEN CAST(ps.stat AS REAL) ELSE 0 END) AS off_yds,
          SUM(CASE WHEN ps.category='defensive'     AND ps.stat_type='TOT'   THEN CAST(ps.stat AS REAL) ELSE 0 END) AS tot,
          SUM(CASE WHEN ps.category='defensive'     AND ps.stat_type='TFL'   THEN CAST(ps.stat AS REAL) ELSE 0 END) AS tfl,
          SUM(CASE WHEN ps.category='defensive'     AND ps.stat_type='SACKS' THEN CAST(ps.stat AS REAL) ELSE 0 END) AS sacks,
          SUM(CASE WHEN ps.category='defensive'     AND ps.stat_type='PD'    THEN CAST(ps.stat AS REAL) ELSE 0 END) AS pd,
          SUM(CASE WHEN ps.category='interceptions' AND ps.stat_type='INT'   THEN CAST(ps.stat AS REAL) ELSE 0 END) AS ints
        FROM player_stats ps
        LEFT JOIN players p ON p.id = ps.player_id::int
        WHERE ps.team = %s AND ps.season = %s
        GROUP BY ps.player_id, p.first_name, p.last_name, p.position
    ''', (team, prior))
    rows = cursor.fetchall()
    if not rows:
        return [], []
    off_tot = sum((r[4] or 0) for r in rows) or 1
    def_tot = sum(_rp_def_value(r[5], r[6], r[7], r[9], r[8]) for r in rows) or 1

    cursor.execute('SELECT player_id FROM rosters WHERE season = %s AND team = %s', (season, team))
    returning_ids = {str(r[0]) for r in cursor.fetchall()}

    players = []
    for pid, fn, ln, pos, off_yds, tot, tfl, sacks, pd, ints in rows:
        dv = _rp_def_value(tot, tfl, sacks, ints, pd)
        share = (off_yds or 0) / off_tot + dv / def_tot
        if share <= 0:
            continue
        # Show whichever side the player mostly contributed on.
        if (off_yds or 0) / off_tot >= dv / def_tot:
            stat = f"{int(off_yds):,} yds"
        else:
            stat = f"{int(tot or 0)} tkl" + (f", {sacks:g} sk" if sacks else '')
        players.append({
            'id': int(pid) if str(pid).isdigit() else None,
            'name': f"{fn or ''} {ln or ''}".strip() or 'Unknown',
            'pos': pos or '', 'stat': stat, 'share': share,
            'returning': str(pid) in returning_ids,
        })
    players.sort(key=lambda p: p['share'], reverse=True)
    returning = [p for p in players if p['returning']][:limit]
    departed = [p for p in players if not p['returning']][:limit]
    return returning, departed


# ── Situational splits: discipline and the spread ───────────────────────────
@cache.memoize(timeout=3600)
def _team_situational(team_name, season):
    """One season of a team's discipline (turnovers, penalties, possession)
    and its record against the spread. Returns {'box': ... or None, 'ats': ... or None}.

    Discipline comes from CFBD's season totals in team_season_stats, the same
    source as the Turnovers leaderboard, so every season 2016 on has it.
    """
    out = {'box': None, 'ats': None}
    conn = get_db()
    try:
        cur = conn.cursor()
        try:
            cur.execute("""
                SELECT max(value) FILTER (WHERE stat = 'games'),
                       max(value) FILTER (WHERE stat = 'turnovers'),
                       max(value) FILTER (WHERE stat = 'turnoversOpponent'),
                       max(value) FILTER (WHERE stat = 'penalties'),
                       max(value) FILTER (WHERE stat = 'penaltyYards'),
                       max(value) FILTER (WHERE stat = 'possessionTime')
                  FROM team_season_stats WHERE season = %s AND team = %s""", (season, team_name))
            gp, tov, take, pen, pen_yds, poss = cur.fetchone()
            if gp:
                per = lambda v, nd: round(v / gp, nd) if v is not None else None
                mgn = take - tov if take is not None and tov is not None else None
                top = poss / gp if poss else None
                out['box'] = {
                    'n': int(gp),
                    'tov_margin': int(mgn) if mgn is not None else None,
                    'tov_margin_pg': per(mgn, 2),
                    'giveaways_pg': per(tov, 2),
                    'takeaways_pg': per(take, 2),
                    'pen_pg': per(pen, 1),
                    'pen_yds_pg': per(pen_yds, 1),
                    'top': f'{int(top) // 60}:{int(top) % 60:02d}' if top else None,
                }
        except Exception:
            conn.rollback()

        try:
            # spread is home-perspective and negative when the home side is
            # favoured, so the home team's margin over the number is
            # (home_points - away_points) + spread, and the away team's is its
            # negation. Positive = covered.
            cur.execute("""
                SELECT count(*),
                       count(*) FILTER (WHERE m > 0), count(*) FILTER (WHERE m < 0),
                       count(*) FILTER (WHERE m = 0), avg(m),
                       count(*) FILTER (WHERE tot IS NOT NULL AND pts > tot),
                       count(*) FILTER (WHERE tot IS NOT NULL AND pts < tot)
                  FROM (
                    SELECT (g.home_points - g.away_points) + b.spread AS m,
                           b.over_under AS tot, (g.home_points + g.away_points) AS pts
                      FROM games g JOIN betting_lines b ON b.game_id = g.id
                     WHERE g.season = %s AND g.completed = 1 AND b.spread IS NOT NULL
                       AND g.home_points IS NOT NULL AND g.home_team = %s
                    UNION ALL
                    SELECT -((g.home_points - g.away_points) + b.spread),
                           b.over_under, (g.home_points + g.away_points)
                      FROM games g JOIN betting_lines b ON b.game_id = g.id
                     WHERE g.season = %s AND g.completed = 1 AND b.spread IS NOT NULL
                       AND g.home_points IS NOT NULL AND g.away_team = %s
                  ) a""", (season, team_name, season, team_name))
            r = cur.fetchone()
            if r and r[0]:
                decided = r[1] + r[2]
                out['ats'] = {
                    'n': r[0], 'w': r[1], 'l': r[2], 'p': r[3],
                    'pct': round(r[1] / decided * 100, 1) if decided else None,
                    'cover_margin': round(float(r[4]), 1) if r[4] is not None else None,
                    'over': r[5], 'under': r[6],
                }
        except Exception:
            conn.rollback()
    finally:
        release_db(conn)
    return out


# ── Transfers ───────────────────────────────────────────────────────────────
@cache.memoize(timeout=21600)
def _team_transfers(team, season):
    """Every player who moved into or out of `team` for `season`.

    A transfers row's `year` is the season the move feeds, so the 2026 class is
    the January 2026 portal ahead of the 2026 season. Rows split three ways:

      • arrivals: destination is this team and the player didn't come from it
      • departures: origin is this team and he isn't coming back; no
        destination yet reads as uncommitted
      • returned: he entered from this team, then withdrew or re-committed to
        it, so he never left

    Before 2021 there was no portal: those rows are derived from roster changes
    and carry no ratings, stars or dates (`derived`).
    """
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT t.first_name, t.last_name, t.position, t.origin, t.destination, "
            "       t.transfer_date, t.rating, t.stars, t.eligibility, t.player_id, "
            "       p.headshot, o.logo_dark, d.logo_dark, t.source "
            "FROM transfers t "
            "LEFT JOIN players p ON p.id = t.player_id "
            "LEFT JOIN teams o ON o.name = t.origin "
            "LEFT JOIN teams d ON d.name = t.destination "
            "WHERE t.year = %s AND (t.origin = %s OR t.destination = %s) "
            "ORDER BY t.rating DESC NULLS LAST, t.stars DESC NULLS LAST, t.last_name",
            (season, team, team))
        rows = cur.fetchall()
    finally:
        release_db(conn)

    def _date(iso):
        try:
            return datetime.datetime.strptime(iso[:10], '%Y-%m-%d').strftime('%b %-d')
        except (TypeError, ValueError):
            return None

    arrivals, departures, returned = [], [], []
    derived = season < 2021
    for (first, last, pos, origin, dest, date, rating, stars, elig, pid,
         headshot, o_logo, d_logo, source) in rows:
        if source == 'roster':
            derived = True
        item = {
            'name': f"{first or ''} {last or ''}".strip(),
            'initials': f"{(first or '?')[0]}{(last or ' ')[0]}".strip(),
            'pos': pos if pos and pos != '?' else None,
            'player_id': pid, 'headshot': headshot,
            'rating': rating, 'stars': stars, 'date': _date(date),
        }
        withdrew = elig == 'Withdrawn'
        if origin == team and (withdrew or dest == team):
            item.update(other=None, other_logo=None,
                        status='Withdrew' if withdrew else 'Re-committed')
            returned.append(item)
        elif dest == team:
            item.update(other=origin, other_logo=o_logo, status=None)
            arrivals.append(item)
        elif origin == team:
            item.update(other=dest or None, other_logo=d_logo if dest else None,
                        status=None if dest else 'Uncommitted')
            departures.append(item)

    return {
        'year': season, 'derived': derived,
        'arrivals': arrivals, 'departures': departures, 'returned': returned,
        'net': len(arrivals) - len(departures),
    }


# ── NFL Talent ──────────────────────────────────────────────────────────────
@cache.memoize(timeout=86400)
def _team_nfl_talent(team):
    """Every player who finished their college career at this program and went
    on to the NFL (drafted or UDFA). All-time — not season-scoped. A player is
    attributed to his LAST college team (the program he was drafted from), so a
    transfer counts only for the school he left for the NFL, not every school he
    passed through. Drafted players are grouped into draft classes (newest
    first, earliest picks first within a class); UDFAs (which carry no draft
    year) are listed separately.

    Precomputed weekly into pool_store (key `nfltalent:{team}`) by pipeline/precompute.py;
    on a miss it computes live and writes back (self-healing, like the pools)."""
    key = f"nfltalent:{team}"
    stored = _pool_store_get(key)
    if stored is not None:
        return stored
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('''
            SELECT p.id, p.first_name, p.last_name, p.position,
                   p.nfl_status, p.nfl_team, p.nfl_team_logo,
                   p.draft_year, p.draft_round, p.draft_pick, p.headshot
            FROM players p
            JOIN (
                SELECT DISTINCT ON (player_id) player_id, team
                FROM rosters
                ORDER BY player_id, season DESC
            ) last ON last.player_id = p.id
            -- A player on the CURRENT roster is playing college football, so
            -- he is not NFL talent, whatever an older NFL record says. The
            -- roster is refetched from all 138 teams weekly and is the fresher
            -- signal; the stale side here was ESPN NFL athlete pages that now
            -- 404 and CFBD draft rows that disagree with CFBD's own roster.
            WHERE last.team = %s AND p.nfl_status IN ('drafted', 'udfa')
              AND COALESCE(p.active_2026, 0) = 0
        ''', (team,))
        rows = cur.fetchall()
    finally:
        release_db(conn)

    drafted, udfa = [], []
    for pid, fn, ln, pos, status, nfl_team, logo, yr, rnd, pick, headshot in rows:
        rec = {'id': pid, 'name': f"{fn or ''} {ln or ''}".strip(), 'pos': pos or '',
               'nfl_team': nfl_team, 'logo': logo, 'year': yr, 'round': rnd,
               'pick': pick, 'headshot': headshot}
        (drafted if status == 'drafted' else udfa).append(rec)

    drafted.sort(key=lambda d: (-(d['year'] or 0), d['round'] or 99, d['pick'] or 999))
    classes = []
    for yr, grp in groupby(drafted, key=lambda d: d['year']):
        classes.append({'year': yr, 'players': list(grp)})
    udfa.sort(key=lambda d: d['name'])

    result = {
        'classes': classes, 'udfa': udfa,
        'summary': {
            'draft_picks': len(drafted),
            'first_round': sum(1 for d in drafted if d['round'] == 1),
            'udfa': len(udfa),
            'total': len(drafted) + len(udfa),
        },
    }
    _pool_store_put(key, None, result)
    return result


def _projected_record(cursor, team, season, actual_wins, actual_losses):
    """Projected final regular-season record: the actual record so far plus the
    expected outcome of the team's remaining games, summing the CURRENT Savant
    Forecast win probability for each remaining regular-season game (from the
    team's perspective — home_prob if home, else 1 - home_prob).

    Read LIVE from game_predictions on every call, never persisted or frozen:
    pipeline/predict_games.py rewrites each upcoming game's forecast weekly (rows freeze
    only at kickoff), and its notify_cache_clear() drops the team-page cache, so
    the next render recomputes this from the current week's numbers. This is the
    deliberate difference from an individual prediction — the projection for a
    game that hasn't kicked off must keep moving as the model updates.

    Missing forecasts (e.g. a not-yet-forecasted matchup) are skipped via the
    INNER JOIN rather than breaking the sum. Returns None when the team has no
    remaining forecasted games (season complete, or not yet started) — the
    caller then shows nothing extra and the actual record stands on its own.
    """
    cursor.execute('''
        SELECT CASE WHEN gp.home_team = %s THEN gp.home_prob ELSE 1 - gp.home_prob END
        FROM games g
        JOIN game_predictions gp ON gp.game_id = g.id
        WHERE g.season = %s AND g.season_type = 'SeasonType.REGULAR'
          AND g.completed = 0
          AND (g.home_team = %s OR g.away_team = %s)
          AND gp.home_prob IS NOT NULL
    ''', (team, season, team, team))
    probs = [float(r[0]) for r in cursor.fetchall()]
    if not probs:
        return None
    exp_wins  = sum(probs)
    remaining = len(probs)
    total     = actual_wins + actual_losses + remaining
    proj_wins = actual_wins + exp_wins
    disp_w    = int(round(proj_wins))
    disp_l    = total - disp_w
    return {
        'display':      f"{disp_w}-{disp_l}",   # rounded to a whole record
        'exp_wins':     round(exp_wins, 2),      # expected wins from remaining (decimal)
        'proj_wins':    round(proj_wins, 2),     # precise projected win total
        'proj_losses':  round(total - proj_wins, 2),
        'remaining':    remaining,
    }


@data_cache.memoize(timeout=21600)
def _team_trend_rows(team_name):
    """Raw per-season rows behind the team page's Trends tab, every season at
    once. Keyed on the team alone: a reader stepping through ?season= views of
    one program used to pay these seven queries on every view."""
    queries = {
        'savant': ('SELECT season, off_rating, def_rating, net_rating, net_ranking '
                   'FROM savant_ratings WHERE team=%s', (team_name,)),
        'sp': ('SELECT season, rating, offense_rating, defense_rating, ranking '
               'FROM sp_ratings WHERE team=%s', (team_name,)),
        'recruiting': ('SELECT year, rank, points FROM team_recruiting WHERE team=%s', (team_name,)),
        # One rank per season = that season's FINAL poll (ap_rankings now
        # holds every weekly poll, so an unpinned read yields many per year).
        'ap': ('SELECT DISTINCT ON (season) season, rank FROM ap_rankings WHERE team=%s '
               "ORDER BY season, (season_type='postseason') DESC, week DESC", (team_name,)),
        'epa': ('SELECT season, off_ppa, def_ppa FROM team_stats WHERE team=%s', (team_name,)),
        'record': ('''
            SELECT season,
                SUM(CASE WHEN (home_team=%s AND home_points>away_points)
                          OR (away_team=%s AND away_points>home_points) THEN 1 ELSE 0 END),
                SUM(CASE WHEN (home_team=%s AND home_points<away_points)
                          OR (away_team=%s AND away_points<home_points) THEN 1 ELSE 0 END)
            FROM games WHERE (home_team=%s OR away_team=%s) AND completed=1
            GROUP BY season''', (team_name,)*6),
        'conf': ('SELECT season, MIN(conference) FROM player_stats '
                 'WHERE team=%s AND conference IS NOT NULL GROUP BY season', (team_name,)),
    }
    conn = get_db()
    try:
        cur = conn.cursor()
        out = {}
        for key, (q, params) in queries.items():
            cur.execute(q, params)
            out[key] = cur.fetchall()
        return out
    finally:
        release_db(conn)


@data_cache.memoize(timeout=86400)
def _hero_rank_maps(season):
    """National per-game maps (PF/PA, pass/rush yards) across the FBS field for a
    season — the inputs to the team-hero rank ordinals. Identical for every team,
    so it's memoized once per season instead of re-scanning all games +
    player_stats on each team page (the weekly cache.clear() refreshes it)."""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(f'''
            SELECT s.team, COUNT(*) gp, SUM(s.pf) pf, SUM(s.pa) pa
            FROM (
                SELECT home_team AS team, home_points AS pf, away_points AS pa
                  FROM games WHERE completed=1 AND season=%s AND season_type='SeasonType.REGULAR'
                UNION ALL
                SELECT away_team AS team, away_points AS pf, home_points AS pa
                  FROM games WHERE completed=1 AND season=%s AND season_type='SeasonType.REGULAR'
            ) s
            JOIN teams t ON t.name = s.team AND t.conference NOT IN %s {_promoted_fbs_exclusion(season, 't.name')}
            GROUP BY s.team
        ''', (season, season, FCS_CONFS))
        pf_pg, pa_pg, gp_map = {}, {}, {}
        for tm, gp, pf, pa in cur.fetchall():
            if gp:
                pf_pg[tm], pa_pg[tm], gp_map[tm] = (pf or 0) / gp, (pa or 0) / gp, gp
        cur.execute(f'''
            SELECT ps.team, ps.category, SUM(ps.stat)
            FROM player_stats ps
            JOIN teams t ON t.name = ps.team AND t.conference NOT IN %s {_promoted_fbs_exclusion(season, 'ps.team')}
            WHERE ps.category IN ('passing','rushing') AND ps.stat_type='YDS' AND ps.season=%s
            GROUP BY ps.team, ps.category
        ''', (FCS_CONFS, season))
        yd = {}
        for tm, cat, yds in cur.fetchall():
            yd.setdefault(tm, {})[cat] = yds or 0
        pass_pg = {tm: yd.get(tm, {}).get('passing', 0) / gp for tm, gp in gp_map.items()}
        rush_pg = {tm: yd.get(tm, {}).get('rushing', 0) / gp for tm, gp in gp_map.items()}
        return pf_pg, pa_pg, pass_pg, rush_pg
    finally:
        release_db(conn)


# Tabs of the team page that are fetched on demand rather than shipped with
# it. The full page was 773KB because every tab rendered whether or not it was
# opened; these six were ~658KB of that. `?pane=<id>` returns one tab's markup
# with no layout around it, and `?tab=<id>` renders it inline for readers
# without JavaScript.
TEAM_PANES = {
    'team-stats':   '_team_pane_team_stats.html',
    'player-stats': '_team_pane_player_stats.html',
    'roster':       '_team_pane_roster.html',
    'starters':     '_team_pane_starters.html',
    'transfers':    '_team_pane_transfers.html',
    'nfl-talent':   '_team_pane_nfl_talent.html',
}


@app.route('/team/<path:team_ref>')
@cache.cached(timeout=21600, query_string=True)  # 1 hour; season is in the query string
def team(team_ref):
    # The team page can view the UPCOMING season (schedule/roster/projections
    # already ingested even before any game is played) in addition to every
    # season with stats — it's a first-class ?season= view, not the old
    # "next season toggled onto the current view". It DEFAULTS to that season
    # once it has a schedule (forward_season): the page has the new year's
    # schedule, roster, coach, projected record and preseason poll well before
    # week 1, so waiting for stats would show a stale season all preseason.
    # dict.fromkeys de-dupes while keeping order: once the upcoming season has
    # produced stats it is already in get_available_seasons(), and prepending
    # it blindly listed that year twice in the picker.
    _team_seasons = list(dict.fromkeys([UPCOMING_SEASON] + get_available_seasons()))
    _default_season = forward_season()
    # Programs newly promoted from FCS have no FBS data before their first FBS
    # season (they carry FCS-era player_stats that would render as garbage
    # per-game FBS numbers). Offer only their FBS-era seasons and default to the
    # newest one that has begun, so their page never shows a pre-FBS view.
    if team_ref in _PROMOTED_SLUGS:
        _team_seasons = [s for s in _team_seasons if s >= FBS_PROMOTED_START_SEASON]
        _default_season = (_default_season if _default_season >= FBS_PROMOTED_START_SEASON
                           else UPCOMING_SEASON)
    _req = request.args.get('season', type=int)
    season = _req if _req in _team_seasons else _default_season
    is_current  = season == CURRENT_SEASON
    is_upcoming = season == UPCOMING_SEASON     # the pre-season projection view
    conn = get_db()
    try:
        cursor = conn.cursor()
        # Canonical URLs use the slug (e.g. /team/north-texas). Old links that
        # passed the raw name (/team/North Texas) still resolve — they
        # 301-redirect to the slug so shared/bookmarked links don't break.
        cursor.execute('SELECT name, conference, abbreviation, logo, color, alt_color, logo_dark '
                       'FROM teams WHERE slug = %s', (team_ref,))
        team_info = cursor.fetchone()
        if team_info:
            team_name = team_info[0]
        else:
            cursor.execute('SELECT slug FROM teams WHERE name = %s', (team_ref,))
            _old = cursor.fetchone()
            if _old:
                return redirect('/team/' + _old[0], code=301)
            return render_template('404.html', message=f'Team "{team_ref}" not found.'), 404

        ap_rankings = get_team_ranks(cursor, season)
        rank_poll = team_rank_poll(cursor, season)
        team_rank = ap_rankings.get(team_name)

        # Championships won in the viewed season. The awards table is a one-off
        # 2016-2025 backfill, so a title won since then is read off the games:
        # the national title here, the conference title from the standings below.
        cursor.execute('''
            SELECT award FROM awards
            WHERE team = %s AND season = %s AND kind = 'team'
            UNION
            SELECT 'National Champions' FROM games
            WHERE season = %s AND completed = 1 AND notes ILIKE '%%national championship%%'
              AND CASE WHEN home_points > away_points THEN home_team ELSE away_team END = %s
        ''', (team_name, season, season, team_name))
        team_awards = [r[0] for r in cursor.fetchall()]

        # FCS teams live in the teams table only so their logo/name can render
        # when an FBS team plays them — they have no team page of their own.
        if team_info[1] in FCS_CONFS:
            return render_template('404.html',
                message=f'{team_name} is an FCS team — no team page is available.'), 404

        # Head coach for the VIEWED season. The coaches table holds one row per
        # team per season (2016-2025), so per-season changes are reflected
        # exactly (e.g. a mid-year or offseason hire shows the right coach for
        # that year). The upcoming season isn't ingested yet, so for the current
        # or upcoming view fall back to the most recent known coach — but never
        # invent one for a historical gap (an older season a team lacks): that
        # just omits the line. Tenure ("Nth season") is derived from hire_date.
        head_coach = None
        cursor.execute('SELECT coach, hire_date FROM coaches WHERE team=%s AND season=%s',
                       (team_name, season))
        _coach_row = cursor.fetchone()
        if not _coach_row and season >= CURRENT_SEASON:
            cursor.execute('SELECT coach, hire_date FROM coaches WHERE team=%s AND season <= %s '
                           'AND coach IS NOT NULL ORDER BY season DESC LIMIT 1', (team_name, season))
            _prev = cursor.fetchone()
            # Only carry the prior coach forward if he hasn't taken a job elsewhere
            # for this season — otherwise a coach who left (e.g. Whittingham: Utah
            # -> Michigan) would wrongly stay listed at BOTH his old and new team.
            if _prev:
                cursor.execute('SELECT 1 FROM coaches WHERE season=%s AND coach=%s '
                               'AND team<>%s LIMIT 1', (season, _prev[0], team_name))
                if not cursor.fetchone():
                    _coach_row = _prev
        if _coach_row and _coach_row[0]:
            _tenure = None
            try:
                # hire month <= Aug -> that year's team; Sep+ -> next season
                # (offseason hire), clamped so a mid-season interim reads 1st yr.
                _hy, _hm = int(_coach_row[1][:4]), int(_coach_row[1][5:7])
                _first = min(_hy if _hm <= 8 else _hy + 1, season)
                if season - _first + 1 >= 1:
                    _tenure = season - _first + 1
            except (TypeError, ValueError, IndexError):
                pass  # empty/unparseable hire_date -> show name only
            head_coach = {'name': _coach_row[0], 'tenure': _tenure}

        # Record (every game) and regular-season scoring in one pass.
        cursor.execute('''
            SELECT
                SUM(CASE WHEN (home_team=%s AND home_points>away_points) OR (away_team=%s AND away_points>home_points) THEN 1 ELSE 0 END),
                SUM(CASE WHEN (home_team=%s AND home_points<away_points) OR (away_team=%s AND away_points<home_points) THEN 1 ELSE 0 END),
                COUNT(*) FILTER (WHERE season_type='SeasonType.REGULAR'),
                SUM(CASE WHEN home_team=%s THEN home_points ELSE away_points END) FILTER (WHERE season_type='SeasonType.REGULAR'),
                SUM(CASE WHEN home_team=%s THEN away_points ELSE home_points END) FILTER (WHERE season_type='SeasonType.REGULAR')
            FROM games WHERE (home_team=%s OR away_team=%s) AND completed=1 AND season=%s
        ''', (team_name,)*8 + (season,))
        _rec_row = cursor.fetchone()
        record = _rec_row[:2] if _rec_row else None
        # Postseason INCLUDED. It was filtered to SeasonType.REGULAR, so the
        # hero called Alabama 2021 12-1 when they were 13-2 — the bowl and the
        # national-championship game were dropped. Every convention including
        # the NCAA's counts them, and the Trends chart on this same page
        # already plots "wins and losses per season, postseason included", so
        # the page contradicted itself one tab apart.
        #
        # A not-yet-played season (the upcoming view) has no completed games, so
        # the SUMs come back NULL — mark that and normalize to 0-0 so the hero
        # never renders "None-None".
        has_games = bool(record) and record[0] is not None
        record = (record[0] or 0, record[1] or 0) if record else (0, 0)

        # Projected final record — for the current AND upcoming seasons while
        # games remain (summing live Savant Forecast probs); a finished or past
        # season returns None and shows nothing. This is the headline number on
        # the upcoming (pre-season) view, where every game is still ahead.
        projected_record = None
        if season >= CURRENT_SEASON:
            projected_record = _projected_record(
                cursor, team_name, season, record[0], record[1])

        g = _rec_row[2:] if _rec_row else (0, 0, 0)
        games_played = g[0] or 1
        pts_for = g[1] or 0
        pts_against = g[2] or 0

        # Every stat row for this team-season, read once: it feeds the yardage
        # totals here and the stat tables, headshots and player links below.
        cursor.execute('''
            SELECT ps.player_name, ps.category, ps.stat_type, ps.stat, ps.player_id, p.headshot
            FROM player_stats ps
            LEFT JOIN players p ON p.id::text = ps.player_id
            WHERE ps.team = %s AND ps.season = %s
        ''', (team_name, season))
        _team_stat_rows = cursor.fetchall()
        pass_yds = sum(r[3] or 0 for r in _team_stat_rows if r[1] == 'passing' and r[2] == 'YDS')
        rush_yds = sum(r[3] or 0 for r in _team_stat_rows if r[1] == 'rushing' and r[2] == 'YDS')

        season_stats = {
            'games': games_played,
            'pass_yds_pg': round(pass_yds / games_played, 1),
            'rush_yds_pg': round(rush_yds / games_played, 1),
            'pts_for_pg':  round(pts_for / games_played, 1),
            'pts_against_pg': round(pts_against / games_played, 1),
        }

        # National ranks (FBS only) for the hero per-game stat cards — mirrors
        # the per-player hero's rank ordinals. Uses the same per-game
        # definitions as season_stats above; #1 = best (fewest for pts allowed).
        def _rank_of(values, higher_better=True):
            if team_name not in values:
                return None
            ordered = sorted(values.values(), reverse=higher_better)
            return ordered.index(values[team_name]) + 1

        # National per-game maps (same for every team in the season) — memoized.
        pf_pg, pa_pg, pass_pg, rush_pg = _hero_rank_maps(season)

        hero_ranks = {
            'pts_for_pg':     _rank_of(pf_pg, higher_better=True),
            'pts_against_pg': _rank_of(pa_pg, higher_better=False),
            'pass_yds_pg':    _rank_of(pass_pg, higher_better=True),
            'rush_yds_pg':    _rank_of(rush_pg, higher_better=True),
        }

        # Conference standings — ordered by CONFERENCE record, using the team's
        # per-season conference (realignment-accurate). Shared helper also backs
        # the /standings page.
        _all_standings = conference_standings(season)
        team_season_conf = next(
            (c for c, rows in _all_standings.items()
             if any(r['name'] == team_name for r in rows)),
            team_info[1])                       # fall back to current conference
        standings = _all_standings.get(team_season_conf, [])
        team_conf_record = next((r for r in standings if r['name'] == team_name), None)
        if team_conf_record and team_conf_record['is_champion']:
            # Same label the awards backfill uses ('MAC', not 'Mid-American')
            team_awards.append(('MAC' if team_season_conf == 'Mid-American' else team_season_conf)
                               + ' Champions')
        team_awards = sorted(set(team_awards), key=lambda a: (a != 'National Champions', a))

        # One query for the whole rivalries table instead of one per
        # schedule row (N+1 fix)
        rivalry_map = get_rivalry_map(cursor)

        def _team_schedule(season):
            # Opponent-centric schedule rows for one season. Trailing fields
            # (completed, kickoff_date, kickoff_time) let the template render
            # 2025 results and upcoming 2026 kickoffs from the same markup.
            cursor.execute('''
                SELECT g.id,
                    CASE WHEN g.home_team=%s THEN 'home' ELSE 'away' END,
                    CASE WHEN g.home_team=%s THEN g.away_team ELSE g.home_team END,
                    CASE WHEN g.home_team=%s THEN t2.logo ELSE t1.logo END,
                    CASE WHEN g.home_team=%s THEN g.home_points ELSE g.away_points END,
                    CASE WHEN g.home_team=%s THEN g.away_points ELSE g.home_points END,
                    g.week, g.season_type, g.notes,
                    CASE WHEN g.home_team=%s THEN t2.logo_dark ELSE t1.logo_dark END,
                    g.completed, g.start_date, COALESCE(g.start_time_tbd, 0),
                    -- Savant Forecast win probability from this team's side; used
                    -- to flag not-yet-played games as projected W/L (the same
                    -- probabilities the projected record sums).
                    CASE WHEN g.home_team=%s THEN gp.home_prob ELSE 1 - gp.home_prob END,
                    COALESCE(g.neutral_site, 0)
                FROM games g
                LEFT JOIN teams t1 ON g.home_team=t1.name
                LEFT JOIN teams t2 ON g.away_team=t2.name
                LEFT JOIN game_predictions gp ON gp.game_id = g.id
                WHERE (g.home_team=%s OR g.away_team=%s) AND g.season=%s
                ORDER BY CASE WHEN g.season_type='SeasonType.REGULAR' THEN 0 ELSE 1 END, g.week
            ''', (team_name,)*9 + (season,))
            out = []
            for r in cursor.fetchall():
                kd, kt = format_kickoff(r[11], r[12])
                rivalry = rivalry_map.get((team_name, r[2]), '')
                win_prob = float(r[13]) if r[13] is not None else None
                # notes (index 8) carries broadcast windows as often as real
                # event names for an upcoming season — "FLEX: 3:30 - 4:30pm OR
                # 6 - 8pm ET start" beside an opponent is scheduling scaffolding,
                # not a title. Positions are preserved for the template.
                out.append(r[:8] + (event_name(r[8]), r[9], r[10],
                                    kd, kt, rivalry, win_prob, bool(r[14])))
            return out

        # Each season view shows only its own schedule now (the upcoming season
        # is its own ?season= view, not a toggle bolted onto the current one).
        schedule = _team_schedule(season)
        schedule_next = []
        # Any not-yet-played game with a forecast → the schedule shows projected
        # W/L badges (drives the schedule legend).
        schedule_has_projections = any(g[10] == 0 and g[14] is not None for g in schedule)

        # Résumé (vs Savant top-10/25/50) and, for the season in progress, how
        # hard the rest of the schedule is — both keyed on current Savant ranks.
        _paths = _savant_paths(season)
        resume = _team_resume(schedule, _paths['ranks'], _paths['net'])
        played_path = _paths['played'].get(team_name)
        remaining_path = _paths['remaining'].get(team_name) if is_current else None

        # Every view shows the roster for the season being viewed — 2016-2025
        # from that year's rosters table, 2026 from the current active roster.
        roster_season = season
        cursor.execute('''
            SELECT p.first_name, p.last_name, r.position, r.jersey, p.id, p.headshot,
                   r.height, r.weight, r.class_year, COALESCE(r.redshirt, p.redshirt, 0)
            FROM rosters r
            JOIN players p ON p.id = r.player_id
            WHERE r.team=%s AND r.season=%s
            ORDER BY
                CASE r.position
                    WHEN 'QB' THEN 1 WHEN 'RB' THEN 2 WHEN 'HB' THEN 2 WHEN 'FB' THEN 2
                    WHEN 'WR' THEN 3 WHEN 'TE' THEN 4
                    WHEN 'OL' THEN 5 WHEN 'OT' THEN 5 WHEN 'OG' THEN 5
                    WHEN 'LT' THEN 5 WHEN 'LG' THEN 5 WHEN 'C' THEN 5
                    WHEN 'RG' THEN 5 WHEN 'RT' THEN 5
                    WHEN 'DE' THEN 6 WHEN 'EDGE' THEN 6
                    WHEN 'DT' THEN 7 WHEN 'NT' THEN 7 WHEN 'DL' THEN 7
                    WHEN 'LB' THEN 8 WHEN 'ILB' THEN 8 WHEN 'OLB' THEN 8 WHEN 'MLB' THEN 8
                    WHEN 'CB' THEN 9 WHEN 'DB' THEN 10
                    WHEN 'S' THEN 10 WHEN 'SS' THEN 10 WHEN 'FS' THEN 10 WHEN 'SAF' THEN 10
                    WHEN 'K' THEN 11 WHEN 'P' THEN 12 WHEN 'LS' THEN 13
                    ELSE 14 END, p.last_name
        ''', (team_name, roster_season))
        roster = cursor.fetchall()

        # Projected starters — a forward-looking depth chart (EA talent grades +
        # last season's production), so it renders ONLY on the upcoming-season
        # view. Completed/historical seasons get the roster table with no
        # projection. Starters are keyed on player_id (transfer-aware, see
        # compute_starter_scores), not roster order; full roster tuples are
        # passed so OL seniority (the year column) is available to the slotter.
        lineup, starter_meta = project_starters(cursor, team_name, roster) if is_upcoming else ({}, {})

        all_stats = pivot_stats([r[:4] for r in _team_stat_rows])

        passing_stats     = sort_players(all_stats.get('passing', {}),    'YDS')
        rushing_stats     = sort_players(all_stats.get('rushing', {}),    'YDS')
        receiving_stats   = sort_players(all_stats.get('receiving', {}),  'YDS')
        defensive_stats   = sort_players(all_stats.get('defensive', {}),  'TOT')
        kicking_stats     = sort_players(all_stats.get('kicking', {}),    'FGM')
        punting_stats     = sort_players(all_stats.get('punting', {}),    'YDS')
        kick_return_stats = sort_players(all_stats.get('kickReturns', {}), 'YDS')
        punt_return_stats = sort_players(all_stats.get('puntReturns', {}), 'YDS')

        # The defensive feed doesn't carry assisted tackles or interceptions
        # directly: AST is derived (TOT = SOLO + AST), and INT lives in the
        # separate 'interceptions' category. A defender who played but had no
        # pick has a real INT of 0 (not missing), so default to 0 here.
        # AST is derived (TOT = SOLO + AST); INT comes from the separate
        # 'interceptions' category. NOTE: player_ppa (EPA/play) is offense-only
        # in CFBD — defenders have no PPA row — so there is no defensive EPA/
        # rating column to add here; we don't fabricate one.
        _ints = all_stats.get('interceptions', {})
        for _p in defensive_stats:
            _tot, _solo = _p.get('TOT'), _p.get('SOLO')
            if _tot is not None and _solo is not None:
                _p['AST'] = _tot - _solo
            _p['INT'] = (_ints.get(_p['name']) or {}).get('INT', 0)

        # Add headshots and player IDs to stat tables.
        # Key off player_stats' own stable player_id (which every stat row
        # carries) rather than the current players.team, so players who
        # transferred OUT — whose stats still belong to this team but whose
        # players row now lists their new team — still resolve to a headshot
        # and a clickable /player/<id> link instead of a broken entry.
        _player_rows = {(r[0], r[4], r[5]) for r in _team_stat_rows}
        headshot_map   = {row[0]: row[2] for row in _player_rows}
        player_id_map  = {row[0]: row[1] for row in _player_rows}

        # Position, number and class for the player stats tab's name line, from
        # this season's roster (a player who has since left keeps his stats
        # and simply shows no line).
        roster_meta = {str(r[4]): (r[2], r[3], r[8]) for r in roster}

        def add_headshots(players):
            for p in players:
                p['headshot']   = headshot_map.get(p['name'])
                p['player_id']  = player_id_map.get(p['name'])
                p['pos'], p['jersey'], p['cls'] = roster_meta.get(str(p['player_id']), (None, None, None))
            return players

        passing_stats     = add_headshots(passing_stats)
        rushing_stats     = add_headshots(rushing_stats)
        receiving_stats   = add_headshots(receiving_stats)
        defensive_stats   = add_headshots(defensive_stats)
        kicking_stats     = add_headshots(kicking_stats)
        punting_stats     = add_headshots(punting_stats)
        kick_return_stats = add_headshots(kick_return_stats)
        punt_return_stats = add_headshots(punt_return_stats)

        # Normalize PCT from decimal to percentage (DB stores 0.648, display needs 64.8)
        for p in passing_stats:
            if p.get('PCT') is not None and float(p.get('PCT', 0)) <= 1.0:
                p['PCT'] = round(float(p['PCT']) * 100, 1)
            if not p.get('YPA'):
                yds = float(p.get('YDS', 0) or 0)
                att = float(p.get('ATT', 0) or 0)
                if att > 0:
                    p['YPA'] = round(yds / att, 1)
        for p in kicking_stats:
            if p.get('PCT') is not None and float(p.get('PCT', 0)) <= 1.0:
                p['PCT'] = round(float(p['PCT']) * 100, 1)

        # NOTE: the block below used to be nested inside `if ts:`, which meant
        # brand-new FBS programs with no team_stats row yet (e.g. teams just
        # joining from FCS) fell through with no return statement at all —
        # a 500 error. sp/recruiting are independent lookups that each
        # already null-check their own row, so they run unconditionally now.
        cursor.execute('SELECT rating, ranking, offense_rating, offense_ranking, defense_rating, defense_ranking, special_teams_rating FROM sp_ratings WHERE team=%s AND season=%s', (team_name, season))
        sp_row = cursor.fetchone()
        sp = None
        if sp_row:
            sp = {
                'rating':           round(sp_row[0], 1) if sp_row[0] else None,
                'ranking':          sp_row[1],
                'off_rating':       round(sp_row[2], 1) if sp_row[2] else None,
                'off_ranking':      sp_row[3],
                'def_rating':       round(sp_row[4], 1) if sp_row[4] else None,
                'def_ranking':      sp_row[5],
                'st_rating':        round(sp_row[6], 1) if sp_row[6] else None,
            }

        # Savant Rating (SVR) — the site's proprietary opponent-adjusted
        # points-per-10-drives model (computed by pipeline/compute_savant_ratings.py)
        cursor.execute('''
            SELECT off_rating, off_ranking, def_rating, def_ranking,
                   net_rating, net_ranking, sos, games
            FROM savant_ratings WHERE team=%s AND season=%s
        ''', (team_name, season))
        svr_row = cursor.fetchone()
        svr = None
        if svr_row:
            svr = {
                'off_rating':  round(svr_row[0], 1) if svr_row[0] is not None else None,
                'off_ranking': svr_row[1],
                'def_rating':  round(svr_row[2], 1) if svr_row[2] is not None else None,
                'def_ranking': svr_row[3],
                'net_rating':  round(svr_row[4], 1) if svr_row[4] is not None else None,
                'net_ranking': svr_row[5],
                'sos':         round(svr_row[6], 1) if svr_row[6] is not None else None,
                'games':       svr_row[7],
            }

        # Weekly Savant snapshots (compute_savant_ratings writes one per cron
        # run in-season): the latest week labels the displayed rating as
        # "Through Week N", and the full series drives the within-season
        # progression chart on the Trends tab. Every season from 2016 has a
        # full series now (backfill/backfill_savant_history.py), so the guard
        # below is for a fresh database rather than for older seasons.
        # Week 20 is the postseason sentinel: the season is complete, so no
        # "through week" label applies.
        svr_week = None
        svr_weekly = None
        try:
            cursor.execute('''
                SELECT week, off_rating, def_rating, net_rating, net_ranking
                FROM savant_weekly WHERE team=%s AND season=%s ORDER BY week
            ''', (team_name, season))
            wrows = cursor.fetchall()
            if wrows:
                last_wk = wrows[-1][0]
                svr_week = last_wk if last_wk < 20 else None
                if len(wrows) >= 2:
                    svr_weekly = {
                        'weeks': [('Post' if w == 20 else w) for w, *_ in wrows],
                        'off':  [r[1] for r in wrows],
                        'def':  [r[2] for r in wrows],
                        'net':  [r[3] for r in wrows],
                        'rank': [r[4] for r in wrows],
                    }
        except Exception:
            conn.rollback()   # savant_weekly absent on a fresh DB

        # Recruiting rankings trend
        # Scoped to the viewed season. It used to take the four most recent
        # classes regardless, so Alabama's 2019 page showed the 2026 class —
        # a 2026 module inside a pane whose every other block said 2019, with
        # nothing to tell the reader it was not season-scoped. Principle 5 is
        # "season-aware by default" and this was the one module that wasn't.
        cursor.execute('''
            SELECT year, rank, points FROM team_recruiting
            WHERE team=%s AND year <= %s ORDER BY year DESC LIMIT 4
        ''', (team_name, season))
        recruiting = [{'year': r[0], 'rank': r[1], 'points': round(r[2], 1) if r[2] else None}
                      for r in cursor.fetchall()]

        # Use the per-season conference (realignment) for the standings header/logo.
        conf_logo = get_conference_logos(cursor).get(team_season_conf)

        # ── Trends tab: this program's full multi-season history ──────────
        # One row per loaded season per metric; missing seasons stay None so
        # the charts render honest gaps instead of misleading zeros.
        all_seasons = sorted(get_available_seasons())

        # The history is the same for every ?season= view of this team, so the
        # seven queries behind it run once per team (data_cache), not per view.
        _hist = _team_trend_rows(team_name)

        def _series(key, cols):
            by = {r[0]: r[1:] for r in _hist[key]}
            return [[(by[s][i] if s in by and by[s][i] is not None else None)
                     for s in all_seasons] for i in range(cols)]

        sv_off, sv_def, sv_net, sv_rank = _series('savant', 4)
        sp_rt, sp_off, sp_def, sp_rank = _series('sp', 4)
        rec_rank, rec_pts = _series('recruiting', 2)
        ap_rank, = _series('ap', 1)
        epa_off, epa_def = _series('epa', 2)
        t_wins, t_losses = _series('record', 2)
        # Conference per season (from that season's stat rows) — realignment
        # context for hover tooltips and the header note.
        confs, = _series('conf', 1)

        trends = {
            'seasons': all_seasons,
            'weekly': svr_weekly,   # within-season progression (None pre-2025)
            'savant': {'off': sv_off, 'def': sv_def, 'net': sv_net, 'rank': sv_rank},
            'sp': {'rating': sp_rt, 'off': sp_off, 'def': sp_def, 'rank': sp_rank},
            'recruiting': {'rank': rec_rank, 'points': rec_pts},
            'ap': ap_rank,
            'epa': {'off': epa_off, 'def': epa_def},
            'record': {'wins': t_wins, 'losses': t_losses},
            'conference': confs,
        }

        # The Trends tab's charts and copy (landscape.team_trends): coach eras,
        # Playoff runs, and whether the newest season is still being played.
        cursor.execute('SELECT season, coach FROM coaches WHERE team = %s', (team_name,))
        _coaches = dict(cursor.fetchall())
        cursor.execute('''
            SELECT season, notes, CASE WHEN home_team = %s THEN home_points ELSE away_points END,
                   CASE WHEN home_team = %s THEN away_points ELSE home_points END
              FROM games WHERE (home_team = %s OR away_team = %s) AND season_type ILIKE '%%post%%'
             ORDER BY start_date''', (team_name,) * 4)
        _post = cursor.fetchall()
        cursor.execute('''SELECT EXISTS (SELECT 1 FROM games WHERE season = %s AND COALESCE(completed, 0) = 0
                                           AND (home_team = %s OR away_team = %s))''',
                       (all_seasons[-1], team_name, team_name))
        _in_progress = bool(cursor.fetchone()[0])
        _tc = team_hex(team_info[4], '#1c9cf0') if team_info and team_info[4] else '#1c9cf0'
        # Charts draw in the team's own primary (landscape haloes a dark one so
        # it still reads); the second series takes the team's alternate colour.
        _alt = team_hex(team_info[5], None) if team_info and team_info[5] else None
        trend_view = landscape.team_trends(trends, _coaches, _post, team_name, season, _in_progress,
                                           _tc, _tc, landscape.second_series(_tc, _alt))

        # Returning production — only when the prior season's data exists
        # (e.g. not computable for 2016, the earliest loaded year).
        returning = None
        if (season - 1) in get_available_seasons():
            rp = _returning_production_ranks(season)
            td = rp['teams'].get(team_name)
            if td and (td.get('off_pct') is not None or td.get('def_pct') is not None):
                ret_list, dep_list = _returning_breakdown(cursor, team_name, season - 1, season)
                returning = {
                    'prior': season - 1, 'n': rp['counts'].get('off_rank'),
                    'off_pct': td.get('off_pct'), 'def_pct': td.get('def_pct'),
                    'overall_pct': td.get('overall_pct'),
                    'off_rank': td.get('off_rank'), 'def_rank': td.get('def_rank'),
                    'overall_rank': td.get('overall_rank'),
                    'returning_list': ret_list, 'departed_list': dep_list,
                }

        # NFL Talent — all-time draft/UDFA alumni (not season-scoped)
        nfl_talent = _team_nfl_talent(team_name)

        # Transfers in and out for the viewed season (portal class feeding it).
        transfers = _team_transfers(team_name, season)

        # Top arrivals for the Overview, each with this season's line for this
        # team. Matched on player_id: the portal row and the stat feed spell
        # names differently often enough ("D'Antre" / "D'Ante") to miss.
        _name_by_pid = {str(r[1]): r[0] for r in _player_rows}
        def _season_line(pid, pos):
            nm = _name_by_pid.get(str(pid))
            if not nm:
                return None
            g = lambda cat, k: (all_stats.get(cat, {}).get(nm) or {}).get(k)
            n = lambda v: int(float(v or 0))
            if pos == 'QB' and g('passing', 'YDS') is not None:
                return f"{n(g('passing', 'YDS')):,} yds · {n(g('passing', 'TD'))} TD"
            if pos in ('RB', 'HB', 'FB') and g('rushing', 'YDS') is not None:
                return f"{n(g('rushing', 'YDS')):,} yds · {n(g('rushing', 'TD'))} TD"
            if g('receiving', 'YDS') is not None:
                return f"{n(g('receiving', 'REC'))} rec · {n(g('receiving', 'YDS')):,} yds"
            if g('rushing', 'YDS') is not None:
                return f"{n(g('rushing', 'YDS')):,} rush yds"
            if g('defensive', 'TOT') is not None:
                extra = (f" · {n(g('interceptions', 'INT'))} INT" if n(g('interceptions', 'INT'))
                         else f" · {g('defensive', 'SACKS'):g} sacks" if float(g('defensive', 'SACKS') or 0)
                         else f" · {g('defensive', 'TFL'):g} TFL" if float(g('defensive', 'TFL') or 0) else '')
                return f"{n(g('defensive', 'TOT'))} tkl{extra}"
            return None
        top_transfers = [dict(a, line=_season_line(a['player_id'], a['pos']))
                         for a in transfers['arrivals'][:4]]

        # The next game on the schedule, for the Overview's matchup card: the
        # opponent's record and colour, and this team's record at that site.
        next_game = None
        _ng = next((g for g in schedule if not g[10]), None) if is_current else None
        if _ng:
            cursor.execute('''
                SELECT t.color,
                    COUNT(*) FILTER (WHERE (g.home_team = t.name AND g.home_points > g.away_points)
                                        OR (g.away_team = t.name AND g.away_points > g.home_points)),
                    COUNT(*) FILTER (WHERE (g.home_team = t.name AND g.home_points < g.away_points)
                                        OR (g.away_team = t.name AND g.away_points < g.home_points))
                FROM teams t
                LEFT JOIN games g ON (g.home_team = t.name OR g.away_team = t.name)
                                 AND g.season = %s AND g.completed = 1
                WHERE t.name = %s GROUP BY t.color''', (season, _ng[2]))
            _o = cursor.fetchone()
            _site = 'neutral' if _ng[15] else _ng[1]
            _at = [g for g in schedule if g[10] and g[4] is not None
                   and ('neutral' if g[15] else g[1]) == _site]
            next_game = {
                'id': _ng[0], 'site': _site, 'opp': _ng[2], 'opp_logo': _ng[9] or _ng[3],
                'opp_color': team_hex(_o[0] if _o else None, '#3a3f47'),
                'opp_rank': ap_rankings.get(_ng[2]),
                'opp_record': (_o[1], _o[2]) if _o and (_o[1] or _o[2]) else None,
                'site_record': (sum(1 for g in _at if g[4] > g[5]), sum(1 for g in _at if g[4] < g[5])),
                'week': _ng[6], 'post': 'POSTSEASON' in (_ng[7] or ''),
                'date': _ng[11], 'time': _ng[12], 'prob': _ng[14],
            }

        # Discipline (turnovers, penalties, possession) and the season's record
        # against the closing spread. Both are season-scoped; the box-score half
        # is empty for the current season because the table stops at 2025.
        situational = _team_situational(team_name, season)

        # The Team Stats tab (lib/team_sheet), built only when that tab renders:
        # the game log reads every completed game's stored ESPN summary.
        stat_sheet = None
        if request.args.get('pane') == 'team-stats' or request.args.get('tab') == 'team-stats':
            fld = _team_sheet_field(season)
            _prim = team_hex(team_info[4], '#1e3a5f') if team_info[4] else '#1e3a5f'
            stat_sheet = dict(
                n=fld['n'] if fld else None,
                sections=team_sheet.sheet(fld, team_name) if fld else [],
                sos_rank=team_sheet.rank_of(fld['sos'], team_name) if fld else None,
                st_rank=team_sheet.rank_of(fld['sp_st'], team_name) if fld else None,
                ladder_svr=team_sheet.ladder(fld['order_svr'], team_name) if fld else [],
                ladder_sp=team_sheet.ladder(fld['order_sp'], team_name) if fld else [],
                games=team_sheet.games(cursor, team_name, season, team_info[6] or team_info[3],
                                       fld['svr_rank'] if fld else {}),
                primary=_prim,
                accent=landscape.second_series(_prim, team_hex(team_info[5], None) if team_info[5] else None),
                on_primary='#ffffff' if (landscape._lum(_prim) or 0) < .35 else '#0b0c0e',
            )

        ctx = dict(
                team=team_info, record=record, projected_record=projected_record,
                season_stats=season_stats,
                returning=returning, nfl_talent=nfl_talent, transfers=transfers,
                top_transfers=top_transfers, next_game=next_game,
                situational=situational, stat_sheet=stat_sheet,
                hero_ranks=hero_ranks,
                season=season, is_current_season=is_current,
                is_upcoming_season=is_upcoming, has_games=has_games,
                roster_season=roster_season, next_season=UPCOMING_SEASON,
                # Pass profile, both sides of the ball. The defensive half is the one
        # the site had no answer for: the advanced metrics are offense-only.
        passing_profile=get_team_passing_profile(team_name, season),
        available_seasons=_team_seasons,
                trends=trends, trend_view=trend_view,
                standings=standings, team_conf_record=team_conf_record,
                team_season_conf=team_season_conf,
                schedule=schedule, schedule_next=schedule_next,
                roster=roster, lineup=lineup, starter_meta=starter_meta,
                schedule_has_projections=schedule_has_projections,
                resume=resume, played_path=played_path, remaining_path=remaining_path,
                passing_stats=passing_stats, rushing_stats=rushing_stats,
                receiving_stats=receiving_stats, defensive_stats=defensive_stats,
                kicking_stats=kicking_stats, punting_stats=punting_stats,
                kick_return_stats=kick_return_stats, punt_return_stats=punt_return_stats,
                sp=sp, svr=svr,
                svr_week=svr_week,
                ap_rankings=ap_rankings, team_rank=team_rank, rank_poll=rank_poll,
                team_awards=team_awards, head_coach=head_coach,
                recruiting=recruiting, conf_logo=conf_logo,
                team_slug=team_ref,
                tab=request.args.get('tab', ''))

        # One tab's markup, no layout — what the page fetches when a reader
        # first opens that tab.
        pane = request.args.get('pane', '')
        if pane in TEAM_PANES:
            return render_template(TEAM_PANES[pane], **ctx)
        return render_template('team.html', **ctx)
    finally:
        release_db(conn)


@app.route('/team/<path:team_ref>/starters')
@cache.cached(timeout=21600)
def team_starters(team_ref):
    """Standalone projected depth chart. The lineup is a forward projection
    (talent grades + last season's production), so this page always shows the
    UPCOMING_SEASON starting eleven — the same slotting the team page's roster
    tab used to embed, given its own full-page real estate so the whole
    formation fits without scrolling. Linked from the upcoming-season roster."""
    season = UPCOMING_SEASON
    conn = get_db()
    try:
        cursor = conn.cursor()
        # Same slug resolution as the team page: canonical slug URLs, old raw-name
        # links 301-redirect to the slug.
        cursor.execute('SELECT name FROM teams WHERE slug = %s', (team_ref,))
        _row = cursor.fetchone()
        if _row:
            team_name = _row[0]
        else:
            cursor.execute('SELECT slug FROM teams WHERE name = %s', (team_ref,))
            _old = cursor.fetchone()
            if _old:
                return redirect(f'/team/{_old[0]}/starters', code=301)
            return render_template('404.html', message=f'Team "{team_ref}" not found.'), 404

        cursor.execute('SELECT name, conference, abbreviation, logo, color, alt_color, logo_dark FROM teams WHERE name = %s', (team_name,))
        team_info = cursor.fetchone()
        if not team_info:
            return render_template('404.html', message=f'Team "{team_name}" not found.'), 404
        if team_info[1] in FCS_CONFS:
            return render_template('404.html',
                message=f'{team_name} is an FCS team — no depth chart is available.'), 404

        # Roster for the upcoming season → projected starters (same builder the
        # team route uses; see build_lineup / compute_starter_scores).
        cursor.execute('''
            SELECT p.first_name, p.last_name, r.position, r.jersey, p.id, p.headshot,
                   r.height, r.weight, r.class_year, COALESCE(r.redshirt, p.redshirt, 0)
            FROM rosters r
            JOIN players p ON p.id = r.player_id
            WHERE r.team=%s AND r.season=%s
        ''', (team_name, season))
        roster = cursor.fetchall()

        lineup, starter_meta = project_starters(cursor, team_name, roster)

        team_rank = get_team_ranks(cursor, CURRENT_SEASON).get(team_name)
        rank_poll = team_rank_poll(cursor, CURRENT_SEASON)
        return render_template('starters.html',
                team=team_info, lineup=lineup, season=season, starter_meta=starter_meta,
                team_slug=team_ref, team_rank=team_rank, rank_poll=rank_poll)
    finally:
        release_db(conn)


@app.route('/api/players')
def api_players():
    q = request.args.get('q', '').strip()[:60]
    if len(q) < 2:
        return jsonify([])
    # Optional position filter (the compare page's position tabs); the navbar
    # sends none and gets teams as well as players.
    pos = request.args.get('pos', '').strip().upper()
    pos_cols = POSITION_GROUPS.get(pos)
    # Every visitor typing "ma" asks the same question; answers are cached for
    # ten minutes per worker and for five in the browser.
    key = f'apiq2:{pos if pos_cols else ""}:{_snorm(q)}'
    results = data_cache.get(key)
    if results is None:
        conn = get_db()
        try:
            cursor = conn.cursor()
            raw, norm = _search_terms(q)
            player_dicts = _search_players(cursor, raw, norm, limit=6, positions=pos_cols)
            _search_enrich_players(cursor, player_dicts, ranks=False)
            # The same team ranking the /search page uses, so the dropdown and
            # the results page agree about what "lsu" means.
            team_dicts = [] if pos_cols else _search_teams(cursor, raw, norm, limit=4)
            # A school that answers the query outright ("bama") makes near-miss
            # player names noise, not suggestions.
            if team_dicts and team_dicts[0]['rank'] <= 1:
                player_dicts = [p for p in player_dicts if not p['fuzzy']]
        finally:
            release_db(conn)
        results = []
        for t in team_dicts:
            results.append({'type': 'team', 'name': t['name'], 'conference': t['conference'],
                            'logo': t['logo'], 'logo_sm': espn_px(t['logo'], 64), 'color': t['color'],
                            'url': f"/team/{slugify_team(t['name'])}"})
        for pl in player_dicts:
            results.append({'type': 'player', 'id': pl['id'], 'first': pl['first'], 'last': pl['last'],
                            'team': pl['team'], 'pos': pl['pos'], 'jersey': pl['jersey'],
                            'headshot': pl['headshot'], 'logo': pl['logo'], 'fuzzy': pl['fuzzy'],
                            'face': thumb_url(pl['headshot']), 'logo_sm': espn_px(pl['logo'], 64),
                            'stat': (f"{pl['lead'][0]['value']} {pl['lead'][0]['label']}" if pl['lead'] else None),
                            'season': pl['season'], 'active': pl['active'],
                            'url': f"/player/{pl['id']}"})
        data_cache.set(key, results, timeout=600)
    resp = jsonify(results)
    resp.headers['Cache-Control'] = 'public, max-age=300'
    return resp

@app.route('/rankings')
@cache.cached(timeout=21600, query_string=True)  # 1 hour; season is in the query string
def rankings():
    season = requested_ranking_season()

    def poll_label(wk, st):
        if st == 'postseason':
            return 'Final'
        return 'Preseason' if wk == 1 else f'Week {wk}'

    conn = get_db()
    teams, others, dropped = [], [], []
    prev_poll, other_rows, river, sched = {}, [], None, []
    sel_week = sel_type = None
    is_post = False
    ap_cmp, cfp_cmp, strip = {}, {}, None
    field_seeds, first_out, is_latest = {}, set(), False
    try:
        cursor = conn.cursor()
        # Every poll this season has, chronological (regular weeks, then final).
        cursor.execute('SELECT DISTINCT week, season_type FROM ap_rankings WHERE season = %s', (season,))
        ap_polls = sorted(cursor.fetchall(), key=lambda r: (0 if r[1] == 'regular' else 1, r[0]))
        # The selection committee's weekly top 25, from early November. It has
        # no points or votes, and its week numbers follow the AP's: ranking
        # week W is the one teams carry into game week W.
        try:
            cursor.execute('SELECT DISTINCT week FROM cfp_rankings WHERE season = %s', (season,))
            cfp_polls = sorted((r[0], 'regular') for r in cursor.fetchall())
        except Exception:
            conn.rollback()
            cfp_polls = []
        # ?poll=cfp|ap. Unasked, the committee's ranking leads while it is the
        # live one: from its first release until the AP's final poll after the
        # bowls. An old ?w= link with no poll is an AP link.
        poll = request.args.get('poll')
        if poll not in ('cfp', 'ap') or (poll == 'cfp' and not cfp_polls):
            poll = ('cfp' if cfp_polls and not request.args.get('w')
                    and not any(st == 'postseason' for _, st in ap_polls) else 'ap')
        polls = cfp_polls if poll == 'cfp' else ap_polls
        # The committee's table, shaped like ap_rankings for the queries below.
        src = ('''(SELECT season, week, 'regular' AS season_type, team, rank,
                          NULL::int AS points, NULL::int AS first_place_votes,
                          NULL::int AS prev_rank FROM cfp_rankings)''' if poll == 'cfp' else 'ap_rankings')

        rows = []
        if polls:
            # Selected poll from ?w=<season_type>-<week>; default to the final.
            want = request.args.get('w', '')
            chosen = next(((wk, st) for wk, st in polls if f'{st}-{wk}' == want), polls[-1])
            sel_week, sel_type = chosen
            is_post = sel_type == 'postseason'

            # Win/loss record AS OF this poll: the poll for ranking week W
            # reflects results through week W-1, so count regular games with
            # week < W; the final poll counts the whole season (bowls included).
            cursor.execute(f'''
                SELECT a.rank, a.team, a.points, a.first_place_votes, a.week,
                       t.logo, t.conference, t.color,
                       sp.rating, sp.ranking as sp_rank,
                       SUM(CASE WHEN (g.home_team=a.team AND g.home_points>g.away_points) OR (g.away_team=a.team AND g.away_points>g.home_points) THEN 1 ELSE 0 END) as wins,
                       SUM(CASE WHEN (g.home_team=a.team AND g.home_points<g.away_points) OR (g.away_team=a.team AND g.away_points<g.home_points) THEN 1 ELSE 0 END) as losses,
                       a.prev_rank, t.logo_dark, t.alt_color
                FROM {src} a
                LEFT JOIN teams t ON a.team = t.name
                LEFT JOIN sp_ratings sp ON a.team = sp.team AND sp.season = a.season
                LEFT JOIN games g ON (g.home_team=a.team OR g.away_team=a.team)
                    AND g.completed=1 AND g.season = a.season
                    AND (%(post)s OR (g.season_type='SeasonType.REGULAR'
                         -- The preseason poll (ranking week 1) is published before
                         -- anyone has played, and Week 0 games are week 0, so a bare
                         -- `week < 1` would start crediting them to it.
                         AND %(wk)s > 1 AND g.week < %(wk)s))
                WHERE a.season = %(season)s AND a.week = %(wk)s AND a.season_type = %(stype)s
                GROUP BY a.rank, a.team, a.points, a.first_place_votes, a.week, a.prev_rank,
                         t.logo, t.conference, t.color, t.logo_dark, t.alt_color,
                         sp.rating, sp.ranking
                ORDER BY a.rank
            ''', {'season': season, 'wk': sel_week, 'stype': sel_type, 'post': is_post})
            rows = cursor.fetchall()
            is_latest = chosen == polls[-1]

            # Rank in every poll up to this one, for the season river, and the
            # poll before this one for "dropped out".
            upto = polls[:polls.index(chosen) + 1]
            cursor.execute(f'''SELECT team, week, season_type, rank FROM {src} s
                              WHERE season = %s''', (season,))
            by_poll = {}
            for team, wk, st, rk in cursor.fetchall():
                by_poll.setdefault((wk, st), {})[team] = rk
            prev_poll = by_poll.get(upto[-2], {}) if len(upto) > 1 else {}
            river = landscape.rank_river(
                upto, by_poll, [poll_label(wk, st) for wk, st in upto],
                [(r[1], r[0], r[7] if (r[7] or '').startswith('#') else None, r[13] or r[5]) for r in rows])

            # Savant Net rank AS OF this poll. savant_weekly week N holds ratings
            # through week N's games, and poll week W reflects games through
            # W-1, so the snapshot wanted is the latest at or before W-1. The
            # final poll uses the season's closing rating. The preseason poll
            # has none, and the comparison is left out.
            svr = {}
            try:
                if is_post:
                    cursor.execute('SELECT team, net_ranking FROM savant_ratings WHERE season = %s', (season,))
                else:
                    cursor.execute('''SELECT team, net_ranking FROM savant_weekly
                                      WHERE season = %(s)s AND week = (
                                          SELECT MAX(week) FROM savant_weekly
                                          WHERE season = %(s)s AND week <= %(w)s - 1)''',
                                   {'s': season, 'w': sel_week})
                svr = {t: rk for t, rk in cursor.fetchall() if rk}
            except Exception:
                conn.rollback()

            # Every ranked team's schedule, for its last result before this
            # poll and its game in the week the poll covers.
            names = [r[1] for r in rows]
            cursor.execute('''SELECT home_team, away_team, home_points, away_points, completed, week,
                                     season_type, start_date, COALESCE(start_time_tbd, 0), neutral_site
                              FROM games WHERE season = %s AND (home_team = ANY(%s) OR away_team = ANY(%s))
                              ORDER BY start_date''', (season, names, names))
            sched = cursor.fetchall()

            # Both views carry the same columns: every row shows its CFP, AP and
            # Savant rank, so the other ranking for the same week comes along.
            # The AP poll beside the committee's ranking is the latest at or
            # before its week; the committee's beside the AP's is the same week
            # (its last one beside the AP's final poll).
            ap_wk = (sel_week, sel_type) if poll == 'ap' else next(
                ((wk, st) for wk, st in reversed(ap_polls) if st == 'regular' and wk <= sel_week), None)
            if poll == 'cfp' and ap_wk:
                cursor.execute('''SELECT a.team, a.rank, a.points, a.first_place_votes, COALESCE(t.logo_dark, t.logo)
                                  FROM ap_rankings a LEFT JOIN teams t ON t.name = a.team
                                  WHERE a.season = %s AND a.week = %s AND a.season_type = %s''',
                               (season, *ap_wk))
                ap_cmp = {r[0]: r[1:] for r in cursor.fetchall()}
            cfp_wk = max((wk for wk, _ in cfp_polls if is_post or wk <= sel_week), default=None)
            if poll == 'ap' and cfp_wk:
                cursor.execute('''SELECT c.team, c.rank, COALESCE(t.logo_dark, t.logo)
                                  FROM cfp_rankings c LEFT JOIN teams t ON t.name = c.team
                                  WHERE c.season = %s AND c.week = %s''', (season, cfp_wk))
                cfp_cmp = {r[0]: r[1:] for r in cursor.fetchall()}

            # Others receiving AP votes that week (ESPN only; empty until the fetch has run).
            if ap_wk:
                try:
                    cursor.execute('''
                        SELECT o.team, o.points, t.logo, t.logo_dark, t.conference, t.color, t.alt_color
                        FROM ap_others o LEFT JOIN teams t ON o.team = t.name
                        WHERE o.season = %s AND o.week = %s AND o.season_type = %s
                        ORDER BY o.points DESC, o.team
                    ''', (season, *ap_wk))
                    other_rows = cursor.fetchall()
                except Exception:
                    conn.rollback()
                    other_rows = []

        # The playoff, the strip that leads to the bracket, while this season's
        # is still to be played: the projection the latest ranking would make,
        # then the committee's own bracket once it is set (the same rule as
        # /bracket: a season in cfp_seeds is seeded).
        # Each team's place in the field, for the seed beside its record: the
        # stored seeds once a season is seeded, the projection while it is not.
        try:
            cursor.execute('SELECT team, seed FROM cfp_seeds WHERE season = %s', (season,))
            field_seeds = dict(cursor.fetchall())
        except Exception:
            conn.rollback()
        if season == CURRENT_SEASON and not is_post:
            seeds, entries = field_seeds, []
            if not seeds:
                try:
                    # A strip, not the page: a projection that fails just leaves it out.
                    seeds, entries, board = _project_cfp_field(cursor, season)
                except Exception:
                    conn.rollback()
                    seeds, entries, board = {}, [], []
                # The projection follows the latest ranking, so an older week's rows don't wear it.
                if is_latest:
                    field_seeds = seeds
                    first_out = {b['team'] for b in board if b['first_out']}
            if len(seeds) == CFP_FIELD_SIZE:
                by_seed = {s: tm for tm, s in seeds.items()}
                cursor.execute('SELECT name, COALESCE(logo_dark, logo) FROM teams WHERE name = ANY(%s)',
                               (list(seeds),))
                lg = dict(cursor.fetchall())
                tok = lambda s: {'seed': s, 'team': by_seed[s], 'logo': lg.get(by_seed[s])}
                strip = {'byes': [tok(s) for s in (1, 2, 3, 4)],
                         'games': [(tok(h), tok(a)) for h, a in ((5, 12), (6, 11), (7, 10), (8, 9))],
                         'set': not entries,
                         'basis': ("Set by the committee with its final ranking" if not entries
                                   else f"Seeded from the committee's {poll_label(cfp_polls[-1][0], 'regular')} ranking"
                                   if entries[0]['poll'] == 'CFP'
                                   else 'Seeded from the AP poll until the committee ranks')}
    finally:
        release_db(conn)

    ranks = {r[1]: r[0] for r in rows}
    now_et = datetime.datetime.now(ZoneInfo('America/New_York'))

    def counted(g):
        """Whether the voters had seen this game: the same rule as the record."""
        return is_post or (g[6] == 'SeasonType.REGULAR' and sel_week > 1 and g[5] < sel_week)

    def game(g, team):
        home = g[0] == team
        opp = g[1] if home else g[0]
        out = {'ha': 'vs' if home or g[9] else 'at', 'opp': opp, 'ork': ranks.get(opp), 'done': False}
        us, them = (g[2], g[3]) if home else (g[3], g[2])
        if g[4] and us is not None and them is not None:
            out.update(done=True, win=us > them, score=f'{us}–{them}')
        else:
            et = kickoff_et(g[7])
            # A kickoff inside the coming week reads as a day and a time; one
            # further out (after a bye, or a bowl) as a date.
            if not et:
                out['when'] = 'Date TBA'
            elif et - now_et > datetime.timedelta(days=6):
                out['when'] = et.strftime('%b %-d')
            else:
                out['when'] = et.strftime('%a, time TBA' if g[8] else '%a %-I:%M %p')
        return out

    def schedule(team):
        """(last result the voters saw, this week's game, a bye before it)."""
        games = [g for g in sched if team in (g[0], g[1])]
        last = next((g for g in reversed(games) if g[4] and counted(g)), None)
        nxt = None if is_post else next(
            (g for g in games if not counted(g)
             and (g[6] != 'SeasonType.REGULAR' or g[5] >= (sel_week if sel_week > 1 else 0))), None)
        bye = bool(nxt and nxt[6] == 'SeasonType.REGULAR'
                   and nxt[5] > (sel_week if sel_week > 1 else 1))
        return (game(last, team) if last else None, game(nxt, team) if nxt else None, bye)

    votes = {o[0]: o[1] for o in other_rows}
    for r in rows:
        last, nxt, bye = schedule(r[1])
        # The AP stores each team's previous rank; the committee's table does
        # not, so its movement is read off the ranking before this one.
        prev = r[12] if poll == 'ap' else prev_poll.get(r[1])
        if poll == 'cfp':
            cmp = ap_cmp.get(r[1])
            cfp_rk, ap_rk, pts = r[0], cmp and cmp[0], cmp[1] if cmp else votes.get(r[1])
        else:
            cfp_rk, ap_rk, pts = (cfp_cmp.get(r[1]) or (None,))[0], r[0], r[2]
        teams.append({
            'rank': r[0], 'team': r[1], 'points': r[2], 'fpv': r[3],
            'logo': r[13] or r[5], 'conf': r[6],
            'c1': r[7] or '#1e3a5f', 'c2': r[14] or '#0f1e3a',
            'sp_rank': r[9], 'wins': r[10], 'losses': r[11],
            'move': (prev - r[0]) if prev is not None else None,
            'svr': svr.get(r[1]), 'cfp': cfp_rk, 'ap': ap_rk, 'pts': pts,
            # Seeds only on the latest ranking: an older week's rows don't wear the final field.
            'seed': field_seeds.get(r[1]) if is_latest else None, 'first_out': r[1] in first_out,
            'last': last, 'next': nxt, 'bye': bye,
            # Each row keeps one name across the CFP and AP views (and across
            # weeks), so the page change can carry it to its new place.
            'vt': 'rk-' + re.sub(r'[^a-z0-9]+', '-', r[1].lower()).strip('-'),
        })

    # Teams in the previous poll that are not in this one: noted on their
    # "others" card when they still drew votes, listed on their own otherwise.
    current = {t['team'] for t in teams}
    fell = {t: rk for t, rk in prev_poll.items() if t not in current} if teams else {}
    for o in other_rows:
        others.append({'team': o[0], 'points': o[1], 'logo': o[3] or o[2], 'conf': o[4],
                       'c1': o[5] or '#1e3a5f', 'c2': o[6] or '#0f1e3a',
                       'was': fell.get(o[0])})
    listed = {o['team'] for o in others}
    dropped = sorted(((t, rk) for t, rk in fell.items() if t not in listed), key=lambda x: x[1])

    # Just outside the top 25, the same list in both views: teams the other
    # ranking has and this one does not, then the rest of the AP's votes.
    other_rank, other_name = (ap_cmp, 'AP') if poll == 'cfp' else (cfp_cmp, 'CFP')
    outside = [{'team': tm, 'logo': v[-1], 'tag': f'{other_name} No. {v[0]}', 'note': ''}
               for tm, v in sorted(other_rank.items(), key=lambda kv: kv[1][0]) if tm not in current]
    seen = {o['team']: o for o in outside}
    for o in others:
        if o['team'] in current:
            continue
        note = f"{o['points']:,} AP vote{'' if o['points'] == 1 else 's'}"
        if o['was'] and poll == 'ap':
            note += f", was No. {o['was']}"
        if o['team'] in seen:
            seen[o['team']]['note'] = note
        else:
            outside.append({'team': o['team'], 'logo': o['logo'], 'tag': '', 'note': note})

    poll_options = [{'value': f'{st}-{wk}', 'label': poll_label(wk, st),
                     'selected': (wk == sel_week and st == sel_type)} for wk, st in polls]
    idx = next((i for i, p in enumerate(poll_options) if p['selected']), None)
    prev_opt = poll_options[idx - 1] if idx else None
    next_opt = poll_options[idx + 1] if idx is not None and idx + 1 < len(poll_options) else None
    # Every voter's ballot gives 25 points to its No. 1, and every ballot has
    # one, so first-place votes count the voters and voters x 25 is the most
    # points a team can get.
    voters = (sum(t['fpv'] or 0 for t in teams) if poll == 'ap'
              else sum(v[2] or 0 for v in ap_cmp.values()))
    max_pts = voters * 25
    return render_template('rankings.html', teams=teams, river=river,
                           voters=voters, max_pts=max_pts,
                           others=others, dropped=dropped, outside=outside, strip=strip,
                           show_cfp=poll == 'cfp' or bool(cfp_cmp),
                           four_team_season=season < FIRST_12_TEAM_SEASON,
                           poll_options=poll_options, prev_opt=prev_opt, next_opt=next_opt,
                           sel_label=poll_label(sel_week, sel_type) if sel_week else None,
                           sel_is_final=(sel_type == 'postseason'),
                           poll=poll, has_cfp=bool(cfp_polls), has_ap=bool(ap_polls),
                           season=season, available_seasons=get_ranking_seasons())


# ── Drives tab classification helpers ──────────────────────────────────────
# ESPN's play type.text values surveyed across several games (regular season
# and bowls): Kickoff, Kickoff Return (Offense), Timeout, End Period, End of
# Half, End of Game, Rush, Rushing Touchdown, Pass Reception, Passing
# Touchdown, Pass Incompletion, Pass Interception Return, Interception, Sack,
# Fumble, Fumble Recovery (Own/Opponent), Fumble Return Touchdown, Penalty,
# Punt, Punt Return, Blocked Punt Touchdown, Field Goal Good, Field Goal
# Missed, Blocked Field Goal, Safety.
_NON_SCRIMMAGE_TYPES = ('kickoff', 'timeout', 'end period', 'end of half', 'end of game', 'end of quarter')

def _classify_play(play_type_text):
    """(label, color, is_turnover, kind) for one play, or None to skip it
    entirely (kickoffs/timeouts/period markers aren't scrimmage snaps).

    `kind` is what the drive chart draws an icon for, so it answers "how was
    this snap run", not "how did it end": a sack, an incompletion and an
    interception are all pass plays. Anything that is not a snap of either type
    — a kick, a penalty, a loose-ball recovery — is 'other' and gets no icon
    rather than a guessed one.
    """
    t = (play_type_text or '').lower()
    if any(s in t for s in _NON_SCRIMMAGE_TYPES):
        return None
    if 'interception' in t:
        return ('INT', '#dc2626', True, 'pass')
    if 'fumble' in t:
        if 'recovery (own)' in t:
            return ('Fumble', '#6b7280', False, 'other')
        return ('FUM', '#dc2626', True, 'other')
    if 'sack' in t:
        return ('Sack', '#ef4444', False, 'pass')
    if 'safety' in t:
        return ('Safety', '#dc2626', False, 'other')
    if 'penalty' in t:
        return ('Penalty', '#eab308', False, 'other')
    if 'field goal' in t:
        if 'missed' in t or 'blocked' in t:
            return ('FG Miss', '#6b7280', False, 'other')
        return ('FG', '#f97316', False, 'other')
    if 'punt' in t:
        return ('Punt', '#a855f7', False, 'other')
    if 'incompletion' in t:
        return ('Inc', '#6b7280', False, 'pass')
    if 'reception' in t or 'pass' in t:
        return ('Pass', '#3b82f6', False, 'pass')
    if 'rush' in t or 'run' in t or 'kneel' in t:
        return ('Rush', '#22c55e', False, 'rush')
    return ('Play', '#6b7280', False, 'other')

def _classify_drive_result(display_result):
    """(badge_label, bg_color, text_color) for a drive's header badge.

    The two bright fills carry near-black text, not white. White on this orange
    measures 3.3:1 and on this green 3.1:1 — both under the 4.5:1 the site holds
    itself to — while #1a1200 lifts them to roughly 7:1. Red keeps white because
    it is dark enough that the inverse would be worse.
    """
    r = (display_result or '').lower()
    if 'fumble' in r or 'interception' in r or 'pick' in r:
        return ('TURNOVER', '#dc2626', '#fff')
    if 'safety' in r:
        return ('SAFETY', '#dc2626', '#fff')
    if 'touchdown' in r:
        return ('TOUCHDOWN', '#16a34a', '#1a1200')
    if 'missed' in r and 'field goal' in r or r == 'missed fg':
        return ('MISSED FG', 'rgba(255,255,255,0.08)', 'rgba(255,255,255,0.5)')
    if 'field goal' in r:
        return ('FIELD GOAL', '#f97316', '#1a1200')
    if 'punt' in r:
        return ('PUNT', 'rgba(255,255,255,0.1)', 'rgba(255,255,255,0.6)')
    if 'downs' in r:
        return ('DOWNS', 'rgba(255,255,255,0.08)', 'rgba(255,255,255,0.5)')
    if display_result:
        return (display_result.upper(), 'rgba(255,255,255,0.08)', 'rgba(255,255,255,0.5)')
    return ('—', 'rgba(255,255,255,0.08)', 'rgba(255,255,255,0.5)')


@lru_cache(maxsize=1024)
def _team_abbrs(away, home):
    """Short forms for a matchup, from teams.abbreviation with a sane fallback.

    Deriving these in the template produced "OS" for Ohio State and "TEXA" for
    Texas — initials for multi-word names, a truncation for single-word ones.
    The column the score ticker reads is already correct and consistent.
    """
    out = {}
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('SELECT name, abbreviation FROM teams WHERE name = ANY(%s)', ([away, home],))
        got = {n: (a or '').strip() for n, a in cur.fetchall()}
    except Exception:
        got = {}
    finally:
        release_db(conn)
    for key, name in (('away', away), ('home', home)):
        a = got.get(name) or ''
        out[key] = (a or name)[:4].upper()
    return out


def _game_market(game_id):
    """Consensus betting line for one game, or None.

    `spread` is stored from the home team's perspective — negative means the
    home side was favoured — so the margin Vegas implies for the home team is
    `-spread`. That flip is done once, here, rather than at each call site.
    """
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT spread, over_under FROM betting_lines
                        WHERE game_id = %s AND spread IS NOT NULL
                        ORDER BY updated_at DESC NULLS LAST LIMIT 1""", (game_id,))
        row = cur.fetchone()
    except Exception:
        conn.rollback()          # table absent on a fresh DB
        row = None
    finally:
        release_db(conn)
    if not row or row[0] is None:
        return None
    return {'spread': float(row[0]),
            'home_margin': -float(row[0]),
            'total': float(row[1]) if row[1] is not None else None}



def _wp_minutes(wp_raw, play_lookup):
    """Game minute (0-60, overtime past 60) for each win-probability sample:
    ESPN's secondsLeft when it sends one, else the sample's play's quarter and
    clock. Samples with neither take their neighbours' minute; the result never
    runs backwards. tools/check_wp_minutes.py checks it."""
    xs = []
    for wp in wp_raw:
        x = None
        if wp.get('secondsLeft') is not None:
            x = (3600 - float(wp['secondsLeft'])) / 60
        else:
            pl = play_lookup.get(str(wp.get('playId') or ''), {})
            per = pl.get('period') or 0
            try:
                m, sec = (pl.get('clock') or '').split(':')
                left = min(int(m) + int(sec) / 60, 15)
            except ValueError:
                left = None
            if 1 <= per <= 4 and left is not None:
                x = (per - 1) * 15 + 15 - left
            elif per >= 5:
                x = 'ot'
        xs.append(x)
    out, prev, ot = [], 0.0, 60.0
    for i, x in enumerate(xs):
        if x == 'ot':
            ot += 1.5
            x = ot
        elif x is None:      # no clock: the next placed sample's minute (or the last one's)
            x = next((v for v in xs[i + 1:] if isinstance(v, float)), prev)
        x = max(prev, x)
        out.append(round(x, 3))
        prev = x
    return out


def _game_weather(game_id):
    """Conditions for one game from game_weather (CFBD), or None.

    Rows exist for every season from 2016; for a game not yet played CFBD's row
    is a forecast, refreshed by the weekly chain, so the caller labels it as
    one. Returns {'parts': [...], 'indoors': bool}; parts are display strings
    in reading order (temperature, wind, condition, precipitation)."""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT temperature, wind_speed, precipitation, snowfall,
                              weather_condition, game_indoors
                         FROM game_weather WHERE game_id = %s""", (game_id,))
        row = cur.fetchone()
    except Exception:
        conn.rollback()          # table absent on a fresh DB
        row = None
    finally:
        release_db(conn)
    if not row or row[0] is None:
        return None
    temp, wind, precip, snow, cond, indoors = row
    if indoors:
        return {'parts': ['Indoors'], 'indoors': True}
    parts = [f'{temp:.0f}°F']
    if wind is not None:
        parts.append(f'Wind {wind:.0f} mph')
    if cond:
        parts.append(cond)
    if snow and snow >= 0.1:
        parts.append(f'{snow:.1f} in snow')
    elif precip and precip >= 0.01:     # hourly inches; a trace reads 0.00
        parts.append(f'{precip:.2f} in rain')
    return {'parts': parts, 'indoors': False}


@data_cache.memoize(timeout=21600)
def _savant_movers(season, n=5):
    """Biggest week-over-week Net Savant Rating changes for `season`: the two
    latest regular-season snapshots in savant_weekly (week 20 is the postseason
    sentinel, not a week). None until two weeks exist."""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT DISTINCT week FROM savant_weekly
                        WHERE season = %s AND week < 20 ORDER BY week DESC LIMIT 2""", (season,))
        weeks = [r[0] for r in cur.fetchall()]
        if len(weeks) < 2:
            return None
        cur.execute("""SELECT c.team, c.net_rating, c.net_ranking,
                              c.net_rating - p.net_rating, p.net_ranking, t.logo_dark, t.logo
                         FROM savant_weekly c
                         JOIN savant_weekly p ON p.team = c.team AND p.season = c.season AND p.week = %s
                         JOIN teams t ON t.name = c.team
                        WHERE c.season = %s AND c.week = %s
                          AND c.net_rating IS NOT NULL AND p.net_rating IS NOT NULL""",
                    (weeks[1], season, weeks[0]))
        rows = [{'team': r[0], 'net': r[1], 'rank': r[2], 'delta': r[3],
                 'prev_rank': r[4], 'logo': r[5] or r[6]} for r in cur.fetchall()]
    except Exception:
        conn.rollback()          # savant_weekly absent on a fresh DB
        return None
    finally:
        release_db(conn)
    rows.sort(key=lambda r: r['delta'])
    return {'week': weeks[0], 'prev_week': weeks[1],
            'up': [r for r in reversed(rows[-n:]) if r['delta'] > 0],
            'down': [r for r in rows[:n] if r['delta'] < 0]}


@data_cache.memoize(timeout=21600)
def _savant_paths(season):
    """Savant ranks/ratings plus schedule strength for every rated team in
    `season`: {'ranks', 'net', 'played', 'remaining'}. `played` and `remaining`
    map team -> {'avg', 'n', 'unrated', 'rank', 'of'}: the mean Net Savant
    Rating of the opponents faced / still to face that HAVE a rating (FCS
    opponents are counted separately, not guessed), ranked 1 = hardest. Both
    ignore home/away — a deliberate simplification the page states."""
    conn = get_db()
    try:
        cur = conn.cursor()
        # FBS only, per season (the standings' test). Seasons before the
        # 2026-09 FCS-list fix still carry a few FCS rows in savant_ratings;
        # ranks are re-derived here so those never count as opponents or
        # inflate "of N". Falls back to every row when SP+ is missing.
        cur.execute(f"""SELECT r.team, r.net_rating FROM savant_ratings r
                         WHERE r.season = %s AND r.net_rating IS NOT NULL
                           AND (r.team IN (SELECT t FROM {_FBS_SET} f WHERE f.s = %s)
                                OR NOT EXISTS (SELECT 1 FROM sp_ratings WHERE season = %s))""",
                    (season, season, season))
        net = dict(cur.fetchall())
        ranks = {t: i for i, t in enumerate(sorted(net, key=lambda t: -net[t]), 1)}
        cur.execute("""SELECT home_team, away_team, completed FROM games
                        WHERE season = %s""", (season,))
        opps = {'played': {}, 'remaining': {}}
        for h, a, done in cur.fetchall():
            bucket = opps['played' if done else 'remaining']
            for team, opp in ((h, a), (a, h)):
                if team in net:
                    bucket.setdefault(team, []).append(opp)
    except Exception:
        conn.rollback()
        return {'ranks': {}, 'net': {}, 'played': {}, 'remaining': {}}
    finally:
        release_db(conn)
    out = {'ranks': ranks, 'net': net}
    for key, by_team in opps.items():
        agg = {}
        for team, opp_list in by_team.items():
            rated = [net[o] for o in opp_list if o in net]
            if rated:
                agg[team] = {'avg': sum(rated) / len(rated), 'n': len(rated),
                             'unrated': len(opp_list) - len(rated)}
        for i, t in enumerate(sorted(agg, key=lambda t: -agg[t]['avg']), 1):
            agg[t]['rank'] = i
            agg[t]['of'] = len(agg)
        out[key] = agg
    return out


def _team_resume(schedule, ranks, net):
    """A season's résumé from _team_schedule rows, keyed on opponents' CURRENT
    Savant rank: W-L against the top 10/25/50 (cumulative tiers), the best win
    and worst loss, and every completed game ordered by opponent strength and
    grouped into exclusive rank bands (unrated FCS opponents last), plus the
    same games in week order. None before any game is played."""
    games = []
    for g in schedule:
        if not g[10] or g[4] is None or g[5] is None:
            continue
        n = net.get(g[2])
        # Opp Net as a bar diverging from zero, as percentages of its track:
        # ±25 fills a half, which covers all but the very top of FBS.
        half = min(abs(n) / 25, 1) * 50 if n is not None else 0
        games.append({'game_id': g[0], 'opp': g[2], 'logo': g[9], 'week': g[6],
                      'post': 'POSTSEASON' in (g[7] or ''),
                      'site': 'N' if g[15] else ('vs' if g[1] == 'home' else '@'),
                      'pf': g[4], 'pa': g[5], 'won': g[4] > g[5],
                      'rank': ranks.get(g[2]), 'net': n,
                      'bar_left': round(50 - half if n is not None and n < 0 else 50, 2),
                      'bar_w': round(half, 2)})
    if not games:
        return None
    by_week = sorted(games, key=lambda x: (x['post'], x['week'] or 0))
    games.sort(key=lambda x: (x['rank'] is None, x['rank'] or 0))
    rated = [x for x in games if x['rank'] is not None]

    def wl(xs):
        return sum(1 for x in xs if x['won']), sum(1 for x in xs if not x['won'])

    tiers = []
    for cut in (10, 25, 50):
        xs = [x for x in rated if x['rank'] <= cut]
        tiers.append((cut,) + wl(xs) + (xs,))
    bands = []
    for label, lo, hi in (('Top 10', 1, 10), ('11–25', 11, 25),
                          ('26–50', 26, 50), ('51 and below', 51, None)):
        xs = [x for x in rated if x['rank'] >= lo and (hi is None or x['rank'] <= hi)]
        if xs:
            bands.append((label,) + wl(xs) + (xs,))
    fcs = [x for x in games if x['rank'] is None]
    if fcs:
        bands.append(('FCS · unrated',) + wl(fcs) + (fcs,))
    wins = [x for x in games if x['won']]
    losses = [x for x in games if not x['won']]
    w, l = wl(games)
    return {'tiers': tiers, 'bands': bands, 'games': games, 'by_week': by_week,
            'w': w, 'l': l,
            'best_win': wins[0] if wins else None,
            # worst: the lowest-ranked opponent, and FCS below all of them
            'worst_loss': losses[-1] if losses else None}


def _team_adv_from_row(ts):
    """A `SELECT * FROM team_stats` row as the advanced-metric dict the site
    displays: rates scaled to percentages, everything else rounded the way each
    metric is read. Keys line up 1:1 with the percentile keys from
    `_team_percentiles_all`, which is what lets a value and its standing be
    shown together. Returns None for a team with no row yet.

    Shared by the team page and the matchup preview — the column indices are
    positional, so having two copies of this was one schema change away from
    the two surfaces disagreeing about which number is which.
    """
    if not ts:
        return None
    def r3(v): return round(v, 3) if v else None
    def r2(v): return round(v, 2) if v else None
    def pc(v): return round(v * 100, 1) if v else None
    return {
        'off_plays':                ts[1],
        'def_plays':                ts[18],
        'off_ppa':                  r3(ts[3]),
        'off_success_rate':         pc(ts[5]),
        'off_explosiveness':        r3(ts[6]),
        'off_power_success':        pc(ts[7]),
        'off_stuff_rate':           pc(ts[8]),
        'off_line_yards':           r2(ts[9]),
        'off_second_level_yards':   r2(ts[11]),
        'off_open_field_yards':     r2(ts[10]),
        'off_rush_ppa':             r3(ts[12]),
        'off_pass_ppa':             r3(ts[13]),
        'off_rush_sr':              pc(ts[14]),
        'off_pass_sr':              pc(ts[15]),
        'off_rush_exp':             r3(ts[16]),
        'off_pass_exp':             r3(ts[17]),
        'def_ppa':                  r3(ts[20]),
        'def_success_rate':         pc(ts[22]),
        'def_explosiveness':        r3(ts[23]),
        'def_power_success':        pc(ts[24]),
        'def_stuff_rate':           pc(ts[25]),
        'def_line_yards':           r2(ts[26]),
        'def_second_level_yards':   r2(ts[28]),
        'def_open_field_yards':     r2(ts[27]),
        'def_rush_ppa':             r3(ts[29]),
        'def_pass_ppa':             r3(ts[30]),
        'def_rush_sr':              pc(ts[31]),
        'def_pass_sr':              pc(ts[32]),
        'def_rush_exp':             r3(ts[33]),
        'def_pass_exp':             r3(ts[34]),
    }


@cache.memoize(timeout=3600)
def _preview_team(team, season):
    """The season-to-date form line for one team, for a matchup preview.

    Deliberately short. A preview is read in a few seconds before kickoff, so
    this is the handful of numbers that actually separate two teams — what they
    score, what they allow, how efficient they are per play, and how they have
    done against the number — not the whole team page in miniature.

    Every field is independently optional: a week-one team has a record and
    little else, and each row is dropped rather than shown as a zero.
    """
    # Every key is always present, set to None when the source has no row for
    # this team. A missing KEY and a missing VALUE are different things in a
    # template: `preview.away.net is none` is False for an absent key, and the
    # formatting downstream then raises. Only 120 of 137 FBS teams have a
    # savant_ratings row in a young season, so this is the normal case, not an
    # edge one.
    out = {'team': team, 'games': None, 'wins': None, 'losses': None,
           'ppg': None, 'papg': None, 'net': None, 'net_rank': None,
           'svr_off': None, 'svr_def': None, 'ats': None, 'adv': {}, 'pct': {}}
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT count(*), sum(w), avg(pf), avg(pa) FROM (
              SELECT CASE WHEN home_points > away_points THEN 1 ELSE 0 END AS w,
                     home_points AS pf, away_points AS pa
                FROM games WHERE season = %s AND completed = 1 AND home_team = %s
                  AND home_points IS NOT NULL
              UNION ALL
              SELECT CASE WHEN away_points > home_points THEN 1 ELSE 0 END,
                     away_points, home_points
                FROM games WHERE season = %s AND completed = 1 AND away_team = %s
                  AND home_points IS NOT NULL
            ) g""", (season, team, season, team))
        r = cur.fetchone()
        if r and r[0]:
            out['games'] = r[0]
            out['wins'] = int(r[1] or 0)
            out['losses'] = r[0] - int(r[1] or 0)
            out['ppg'] = round(float(r[2]), 1)
            out['papg'] = round(float(r[3]), 1)

        cur.execute("""SELECT net_rating, net_ranking, off_rating, def_rating
                         FROM savant_ratings WHERE team = %s AND season = %s""", (team, season))
        r = cur.fetchone()
        if r and r[0] is not None:
            out['net'] = round(float(r[0]), 1)
            out['net_rank'] = r[1]
            out['svr_off'] = round(float(r[2]), 1) if r[2] is not None else None
            out['svr_def'] = round(float(r[3]), 1) if r[3] is not None else None

        # The same advanced-metric set the team page shows, built by the same
        # function — so a preview and a team page can never disagree.
        cur.execute('SELECT * FROM team_stats WHERE team = %s AND season = %s', (team, season))
        out['adv'] = _team_adv_from_row(cur.fetchone()) or {}

        # Havoc and field position live in team_advanced, not team_stats.
        cur.execute("""SELECT def_havoc_total, def_havoc_front7, def_havoc_db,
                              off_field_pos_avg_start, def_field_pos_avg_start,
                              off_pts_per_opp, def_pts_per_opp
                         FROM team_advanced WHERE team = %s AND season = %s""", (team, season))
        r = cur.fetchone()
        if r:
            out['adv'].update({
                'def_havoc_total':          round(float(r[0]) * 100, 1) if r[0] is not None else None,
                'def_havoc_front7':         round(float(r[1]) * 100, 1) if r[1] is not None else None,
                'def_havoc_db':             round(float(r[2]) * 100, 1) if r[2] is not None else None,
                'off_field_pos_avg_start':  round(float(r[3]), 1) if r[3] is not None else None,
                'def_field_pos_avg_start':  round(float(r[4]), 1) if r[4] is not None else None,
                'off_pts_per_opp':          round(float(r[5]), 2) if r[5] is not None else None,
                'def_pts_per_opp':          round(float(r[6]), 2) if r[6] is not None else None,
            })
    except Exception:
        conn.rollback()
    finally:
        release_db(conn)

    # Against the spread, from the same helper the team page and the Vs Spread
    # leaderboard use — one definition of a cover across the site.
    sit = _team_situational(team, season) or {}
    out['ats'] = sit.get('ats')

    # Percentiles against the whole FBS field, from the same precomputed store
    # the team page reads. Already direction-corrected — a stingy defence scores
    # high on def_ppa — so every one of these reads "higher is better". Keys
    # match `adv` above, so a value and its standing are looked up together.
    out['pct'] = _team_percentiles_all(season).get(team) or {}
    return out


# ── Upcoming game, below the hero (canvas "Upcoming game page redesign", A) ──
# Each possession is one offense against the defense it meets: the same seven
# measures on both sides, as FBS percentiles (direction-corrected, so higher is
# always better). (label, key suffix, how to show the raw value, how a
# sentence names it)
_POSS_ROWS = [('EPA per play', 'ppa', 'epa', 'EPA per play'),
              ('Success rate', 'success_rate', 'pct', 'success rate'),
              ('Explosiveness', 'explosiveness', 'num', 'explosiveness'),
              ('Pass EPA', 'pass_ppa', 'epa', 'pass EPA'),
              ('Rush EPA', 'rush_ppa', 'epa', 'rush EPA'),
              ('Pass success', 'pass_sr', 'pct', 'pass success'),
              ('Rush success', 'rush_sr', 'pct', 'rush success')]


def _ordinal(n):
    n = int(n)
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _a_pct(n):
    """'a 26th-percentile' but 'an 88th-percentile', 'an 11th-percentile'."""
    n = int(n)
    return f"{'an' if str(n).startswith('8') or n in (11, 18) else 'a'} {_ordinal(n)}-percentile"


def _adv_txt(v, kind):
    if v is None:
        return '—'
    if kind == 'epa':
        return ('+' if v > 0 else '−' if v < 0 else '') + f'{abs(v):.3f}'
    return f'{v:.1f}%' if kind == 'pct' else f'{v:.3f}'


def _possession(off_name, def_name, off, dfn):
    """One possession: rows of offense vs defense percentiles, and the two
    sentences above them (who leads how many, then the exception)."""
    rows = []
    for label, key, kind, say in _POSS_ROWS:
        o, d = off['pct'].get('off_' + key), dfn['pct'].get('def_' + key)
        if o is None or d is None:
            continue
        rows.append({'label': label, 'say': say, 'o': o, 'd': d, 'diff': abs(o - d),
                     'ov': _adv_txt(off['adv'].get('off_' + key), kind),
                     'dv': _adv_txt(dfn['adv'].get('def_' + key), kind),
                     'edge': 'o' if o > d else ('d' if d > o else '')})
    out = {'rows': rows, 'lead': '', 'rest': ''}
    if not rows:
        return out
    n = len(rows)
    od = sum(r['edge'] == 'o' for r in rows)
    dd = sum(r['edge'] == 'd' for r in rows)
    o_s, d_s = f'{off_name}’s', f'{def_name}’s'
    if dd == n:
        b = max(rows, key=lambda r: r['o'])
        out['lead'] = f'{d_s} defense rates higher on all {n}.'
        out['rest'] = f"{o_s} best measure, {b['say']} ({_ordinal(b['o'])}), meets {_a_pct(b['d'])} defense."
    elif od == n:
        b = max(rows, key=lambda r: r['d'])
        out['lead'] = f'{o_s} offense rates higher on all {n}.'
        out['rest'] = f"{d_s} best measure, {b['say']} ({_ordinal(b['d'])}), meets {_a_pct(b['o'])} offense."
    elif dd >= od:
        out['lead'] = f'{d_s} defense leads {dd} of {n}.'
        if od:
            b = max(rows, key=lambda r: r['o'] - r['d'])
            out['rest'] = (f"The exception is {b['say']}: {off_name} is {_ordinal(b['o'])}, against {_a_pct(b['d'])} defense."
                           if od == 1 else f"{o_s} biggest edge is {b['say']}: {_ordinal(b['o'])} against {_ordinal(b['d'])}.")
    else:
        out['lead'] = f'{o_s} offense leads {od} of {n}.'
        if dd:
            b = max(rows, key=lambda r: r['d'] - r['o'])
            out['rest'] = (f"The exception is {b['say']}: {def_name}’s defense is {_ordinal(b['d'])}, against {_a_pct(b['o'])} offense."
                           if dd == 1 else f"{d_s} biggest edge is {b['say']}: {_ordinal(b['d'])} against {_ordinal(b['o'])}.")
    return out


def _starter_full(slot, cmp):
    """A starter's season in one line for the personnel lists, from the same
    comparison numbers the starters block uses."""
    v = {c['k']: c for c in cmp or []}
    if not any(c.get('v') for c in v.values()):
        return 'No stats this season'
    d = lambda k: v[k]['d'] if k in v else '0'
    pos = slot.rstrip('123')
    if pos == 'QB':
        return f"{d('Pass yards')} yds · {d('Pass TD')} TD · {d('Interceptions')} INT"
    if pos == 'RB':
        return f"{d('Rush yards')} yds · {d('Yards / carry')} a carry · {d('Rush TD')} TD"
    if pos in ('WR', 'TE'):
        return f"{d('Receptions')} rec · {d('Receiving yards')} yds · {d('Receiving TD')} TD"
    if pos in ('CB', 'S'):
        return f"{d('Tackles')} tkl · {d('Interceptions')} INT · {d('Passes defended')} PD"
    sacks = d('Sacks')
    return f"{d('Tackles')} tkl · {d('Tackles for loss')} TFL · {sacks} sack{'' if sacks == '1' else 's'}"


def _forecast_case(fc):
    """The forecast as a tug of war: every push toward each side, biggest at the
    centre, on one scale so the longer side is the favourite. None without a v2
    breakdown."""
    s = (fc or {}).get('contrib')
    if not isinstance(s, dict) or not s.get('rows'):
        return None
    side = lambda t: sorted((r for r in s['rows'] if r['toward'] == t and r['pts'] > 0), key=lambda r: -r['pts'])
    a, h = side('away'), side('home')
    ap, hp = round(sum(r['pts'] for r in a), 1), round(sum(r['pts'] for r in h), 1)
    scale = max(ap, hp, 1.0) * 1.04
    seg = lambda r: {'label': r['label'], 'pts': r['pts'], 'w': round(r['pts'] / scale * 100, 2)}
    return {'a_pull': ap, 'h_pull': hp, 'net': round(abs(ap - hp), 1),
            'a_segs': [seg(r) for r in reversed(a)], 'h_segs': [seg(r) for r in h],
            'big_a': seg(a[0]) if a else None, 'big_h': seg(h[0]) if h else None}


_IN_WORDS = {1: 'one', 2: 'two', 3: 'three', 4: 'four', 5: 'five', 6: 'six', 9: 'nine', 10: 'ten', 20: '20', 19: '19'}


def _forecast_sure(t):
    """"How sure is 66%?": the forecasts nearest this one and how often their
    favourite won, as a count, a share of 100 squares and a plain fraction."""
    if not t:
        return None
    won, n = t.get('near_won'), t.get('near_n')
    if not n:
        here = next((b for b in t['buckets'] if b['here']), None)
        if not here:
            return None
        won, n = round(here['won'] * here['n'] / 100), here['n']
    p = won / n
    num, den = min(((1, 2), (3, 5), (2, 3), (3, 4), (4, 5), (5, 6), (9, 10), (19, 20)),
                   key=lambda f: abs(f[0] / f[1] - p))
    return {'won': won, 'n': n, 'squares': round(p * 100), 'near': bool(t.get('near_n')),
            'phrase': f'About {_IN_WORDS[num]} in {_IN_WORDS[den]}.'}


# One line under each forecast input in the upcoming game's ledger, saying what
# the number is. describe_sheet keeps its own notes (neutral site, everything
# else), which win over these; the final page's sheet is left as it was.
_PREGAME_NOTES = {'home': 'The home team’s edge', 'elo': 'This season’s games, as an Elo rating',
                  'ret_prod': 'Share of last year’s output back', 'papg': 'Per game against FBS teams',
                  'ppg': 'Per game against FBS teams', 'recruit': 'Four-year class average',
                  'last': 'SP+, with Savant beside it'}


def _pregame_detail(away, home, season, forecast, fc_trust, preview, starters):
    """Everything the upcoming-game page shows below the hero that the template
    can't read straight off the forecast, the previews and the starters: the
    tug-of-war numbers, the calibration count, both possessions, both seasons'
    results, common opponents and the last meetings."""
    out = {'case': _forecast_case(forecast), 'sure': _forecast_sure(fc_trust),
           'results': {'away': [], 'home': []}, 'common': [], 'meetings': [], 'series': '',
           'rivalry_url': None, 'dark': {}, 'notes': _PREGAME_NOTES}
    if preview and preview.get('away') and preview.get('home'):
        out['poss'] = [dict(_possession(away, home, preview['away'], preview['home']), off='away'),
                       dict(_possession(home, away, preview['home'], preview['away']), off='home')]
    for unit in (starters or {}).values():
        for slot, p in unit.items():
            p['full'] = _starter_full(slot, p.get('cmp'))
    conn = get_db()
    try:
        cur = conn.cursor()
        for key, team in (('away', away), ('home', home)):
            cur.execute("""
                SELECT g.id, g.home_team = %s, CASE WHEN g.home_team = %s THEN g.away_team ELSE g.home_team END,
                       CASE WHEN g.home_team = %s THEN g.home_points ELSE g.away_points END,
                       CASE WHEN g.home_team = %s THEN g.away_points ELSE g.home_points END,
                       COALESCE(g.neutral_site, 0), o.abbreviation, o.logo_dark
                  FROM games g
                  LEFT JOIN teams o ON o.name = CASE WHEN g.home_team = %s THEN g.away_team ELSE g.home_team END
                 WHERE g.season = %s AND g.completed = 1 AND (g.home_team = %s OR g.away_team = %s)
                   AND g.home_points IS NOT NULL AND g.away_points IS NOT NULL
                 ORDER BY g.start_date, g.id""", (team, team, team, team, team, season, team, team))
            out['results'][key] = [{
                'id': gid, 'opp': opp, 'ab': (ab or '').strip() or opp[:4].upper(), 'logo': logo,
                'where': 'vs' if (is_home or neutral) else 'at', 'us': us, 'them': them, 'won': us > them}
                for gid, is_home, opp, us, them, neutral, ab, logo in cur.fetchall()]
        cur.execute("""SELECT g.season, g.home_team, g.home_points, g.away_points, COALESCE(g.neutral_site, 0), g.id
                         FROM games g
                        WHERE ((g.home_team = %s AND g.away_team = %s) OR (g.home_team = %s AND g.away_team = %s))
                          AND g.completed = 1 AND g.home_points IS NOT NULL
                        ORDER BY g.start_date DESC NULLS LAST LIMIT 3""", (away, home, home, away))
        for yr, h, hp, ap, neutral, gid in cur.fetchall():
            a_pts, h_pts = (ap, hp) if h == home else (hp, ap)
            out['meetings'].append({'id': gid, 'season': yr, 'a': a_pts, 'h': h_pts,
                                    'where': 'Neutral site' if neutral else f'at {h}'})
        cur.execute('SELECT name, slug, color FROM teams WHERE name = ANY(%s)', ([away, home],))
        info = {n: (s, c) for n, s, c in cur.fetchall()}
        if all(info.get(t, (None,))[0] for t in (away, home)):
            out['rivalry_url'] = f'/rivalry/{info[away][0]}/{info[home][0]}'
        # Dark primaries (navy, crimson) keep their colour and get a faint light
        # edge so the bar still reads on the black card. Same fallbacks as game.html.
        for k, t, fb in (('away', away, '#7f1d1d'), ('home', home, '#1e3a5f')):
            out['dark'][k] = _srgb_lum(_to_rgb(team_hex((info.get(t) or (None, None))[1], fb))) < 0.12
    except Exception:
        conn.rollback()
    finally:
        release_db(conn)

    # Teams both sides have played, in the order the away team met them.
    by = {k: {} for k in out['results']}
    for k, games in out['results'].items():
        for g in games:
            by[k].setdefault(g['opp'], []).append(g)
    for opp, games in by['away'].items():
        if opp in by['home'] and opp not in (away, home):
            out['common'].append({'opp': opp, 'logo': games[0]['logo'], 'away': games, 'home': by['home'][opp]})
    for k in ('away', 'home'):
        gs = [g for c in out['common'] for g in c[k]]
        out['common_rec_' + k] = (sum(g['won'] for g in gs), sum(not g['won'] for g in gs))
    common = {c['opp'] for c in out['common']}
    for games in out['results'].values():
        for g in games:
            g['common'] = g['opp'] in common

    m = out['meetings']
    if len(m) >= 2:
        a_won = [g['a'] > g['h'] for g in m]
        if all(a_won) or not any(a_won):
            who = away if a_won[0] else home
            w = sum(max(g['a'], g['h']) for g in m)
            l = sum(min(g['a'], g['h']) for g in m)
            out['series'] = f"{who} has won the last {len(m)} meetings, by a combined {w}–{l}."
    return out


def _game_boxstats(game_id):
    """Stored team box stats for one game, keyed 'home'/'away'.

    game_boxstats is the durable copy of the numbers the game page otherwise
    scrapes from ESPN at render time. It is only read as a fallback, so an
    older game whose ESPN summary no longer resolves still shows a team-stats
    card instead of nothing. Ends at 2025 — there are no 2026 rows yet.
    """
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT is_home, turnovers, penalties, penalty_yards,
                              poss_seconds, total_yards
                         FROM game_boxstats WHERE game_id = %s""", (game_id,))
        rows = cur.fetchall()
    except Exception:
        conn.rollback()
        rows = []
    finally:
        release_db(conn)
    out = {}
    for is_home, tov, pen, pen_yds, poss, yds in rows:
        d = {}
        if yds is not None:
            d['totalYards'] = f'{int(yds)}'
        if tov is not None:
            d['turnovers'] = f'{int(tov)}'
        if pen is not None and pen_yds is not None:
            d['totalPenaltiesYards'] = f'{int(pen)}-{int(pen_yds)}'
        if poss:
            d['possessionTime'] = f'{int(poss) // 60}:{int(poss) % 60:02d}'
        if d:
            out['home' if is_home else 'away'] = d
    return out


# A game between kickoff and its final is rebuilt from ESPN's live summary on a
# short, in-process cache instead of the hour-long page cache. Nothing from a live
# game is written to Postgres: game_summaries only ever stores a completed game's
# summary, once it carries drives and scoring plays.
#
# The open page asks for itself every 5 seconds, carrying the version it shows.
# Each worker re-reads ESPN at most every LIVE_FETCH_TTL seconds (ESPN's own CDN
# holds the summary for 5, so asking sooner gets the same bytes) and re-renders
# only when the version changes, about once a play. Every other poll is an empty
# 204.
LIVE_PAGE_TTL = 30      # in-window page with no ESPN data on it (before the first score)
LIVE_FETCH_TTL = 5
LIVE_HTML_TTL = 120     # a rendered live page, reused while its version holds
LIVE_ASOF = '__LIVE_AS_OF__'   # the as-of clock, filled in per response
_LIVE_PATH = re.compile(r'^/game/(\d+)$')
_live_espn = {}         # game_id -> (fetched at, raw JSON, version, as-of); this worker's memory only


def _live_version(d):
    """Fingerprint of what the page draws from ESPN's live summary: the clock and
    status, both scores, who has the ball, and every play (its id and ESPN's
    'modified' stamp, so a corrected play counts as a change). Odds, news and the
    rest of the payload stay out, so they can't trigger a re-send."""
    comp = ((d.get('header') or {}).get('competitions') or [{}])[0]
    st = comp.get('status') or {}
    dr = d.get('drives') or {}
    drives = (dr.get('previous') or []) + ([dr['current']] if dr.get('current') else [])
    key = [st.get('displayClock'), st.get('period'), (st.get('type') or {}).get('detail'),
           [(c.get('score'), c.get('possession')) for c in comp.get('competitors') or []],
           [(p.get('id'), p.get('modified')) for x in drives for p in x.get('plays') or []],
           len(d.get('winprobability') or [])]
    return hashlib.md5(json.dumps(key).encode()).hexdigest()[:12]


def _live_summary(game_id):
    """ESPN's live summary for one game as (raw JSON, version, as-of clock), read at
    most every LIVE_FETCH_TTL seconds per worker and never stored. A failed fetch
    keeps the last good copy and its as-of time, so an ESPN blip doesn't blank the
    page; (None, None, None) until the first success."""
    now = _time.monotonic()
    got = _live_espn.get(game_id)
    if got and now - got[0] < LIVE_FETCH_TTL:
        return got[1:]
    # ponytail: no per-game lock, so threads arriving as the copy expires may each
    # fetch once; a lock per game if ESPN ever objects.
    entry = (now,) + (got[1:] if got else (None, None, None))
    try:
        s = req.get('https://site.api.espn.com/apis/site/v2/sports/football/college-football/summary',
                    params={'event': game_id}, timeout=4)
        data = s.json() if s.ok else None
        if data and (data.get('header') or {}).get('competitions'):
            entry = (now, s.content, _live_version(data),
                     datetime.datetime.now(ZoneInfo('America/New_York')).strftime('%-I:%M:%S %p'))
    except (req.RequestException, ValueError):
        pass
    _live_espn[game_id] = entry
    for k, v in list(_live_espn.items()):     # games nobody is watching any more
        if now - v[0] > 600:
            _live_espn.pop(k, None)
    return entry[1:]


def _live_page(html, version, as_of):
    """A live game page, or an empty 204 when the asking page already shows this
    version. Never cached: the page polls for itself."""
    if request.headers.get('X-Live-Version') == version:
        resp = Response(status=204)
    else:
        resp = Response(html.replace(LIVE_ASOF, as_of), mimetype='text/html')
    resp.headers['X-Live-Version'] = version
    resp.headers['X-Live-As-Of'] = as_of
    resp.headers['Cache-Control'] = 'no-store'
    return resp


def _live_poll_unchanged():
    """A live page asking "anything new?" when nothing is: a 204 from memory, so it
    skips the per-IP limit (a stadium's phones share one address). Checked against
    the live window first, so the header can't lift the limit anywhere else."""
    v = request.headers.get('X-Live-Version')
    m = v and _LIVE_PATH.match(request.path)
    if not m:
        return False
    gid = int(m.group(1))
    return gid in _live_window_ids() and _live_summary(gid)[1] == v


@data_cache.memoize(timeout=45)     # LIVE_TTL, defined with /api/live below
def _live_window_ids():
    """Ids of games past kickoff (within 8 hours) and not yet final.

    Read from the games table alone, never the CFBD board: crawlers request
    thousands of game pages, and an external call behind each would spend the
    API quota. The score cron marks a game final within minutes of the end.

    A kickoff without a set time (TBD, or the midnight-ET placeholder a
    schedule carries until a network picks the slot) could be any time that
    day, so it stays in the window until the next day ends. The score cron
    now copies CFBD's real times in; this covers a game it has not reached."""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT id FROM games
             WHERE completed = 0 AND start_date IS NOT NULL AND start_date <> ''
               AND start_date::timestamptz <= now()
               AND (start_date::timestamptz > now() - interval '8 hours'
                    OR ((COALESCE(start_time_tbd, 0) = 1
                         OR (start_date::timestamptz AT TIME ZONE 'America/New_York')::time = '00:00')
                        AND start_date::timestamptz > now() - interval '32 hours'))
        """)
        return frozenset(r[0] for r in cur.fetchall())
    except Exception:
        conn.rollback()
        return frozenset()
    finally:
        release_db(conn)


def _game_in_live_window(f=None, game_id=None, **_):
    """cache.cached `unless` hook: True keeps a live game out of the page cache,
    so a page rendered before kickoff can't be served for an hour into it."""
    return game_id in _live_window_ids()


def _pregame_forecast(game_id, home_team, away_team):
    """The forecast as it stood before kickoff, from the unscored prediction row
    (it is graded and frozen only once the game is final). None when the game
    has no prediction (e.g. an FCS opponent)."""
    conn = get_db()
    try:
        c = conn.cursor()
        c.execute('SELECT home_prob, predicted_margin, contrib FROM game_predictions '
                  'WHERE game_id = %s AND scored = 0', (game_id,))
        fr = c.fetchone()
    except Exception:
        conn.rollback()   # table absent on a fresh DB — degrade to no block
        fr = None
    finally:
        release_db(conn)
    if not fr or fr[0] is None:
        return None
    # favorite/fav_prob match the completed-game shape; the live verdict line
    # ("had X at N% before kickoff") reads them.
    home_fav = fr[0] >= 0.5
    return {'home_prob': fr[0], 'margin': fr[1],
            'favorite': home_team if home_fav else away_team,
            'fav_prob': fr[0] if home_fav else 1 - fr[0],
            'contrib': describe_contrib(fr[2]) or None}


@app.route('/game/<int:game_id>')
@cache.cached(timeout=3600, unless=_game_in_live_window)
def game_detail(game_id):
    in_window = game_id in _live_window_ids()
    live_key = f'live-game/{game_id}'
    if in_window:
        hit = cache.get(live_key)       # (version, html); no version = nothing from ESPN on it
        if hit is not None:
            version, html = hit
            if version is None:
                return html
            _, now_version, as_of = _live_summary(game_id)
            if now_version == version:
                return _live_page(html, version, as_of)
    conn = get_db()
    try:
        cursor = conn.cursor()

        cursor.execute('''
            SELECT g.id, g.home_team, g.away_team, g.home_points, g.away_points,
                   g.week, g.season_type, g.notes, g.start_date,
                   t1.logo_dark, t2.logo_dark, t1.color, t2.color,
                   t1.alt_color, t2.alt_color,
                   g.completed, COALESCE(g.start_time_tbd, 0), g.season,
                   t1.conference, t2.conference
            FROM games g
            LEFT JOIN teams t1 ON g.home_team = t1.name
            LEFT JOIN teams t2 ON g.away_team = t2.name
            WHERE g.id = %s
        ''', (game_id,))
        game_info = cursor.fetchone()
        if not game_info:
            return render_template('404.html', message='Game not found.'), 404

        home_team = game_info[1]
        away_team = game_info[2]
        game_season = game_info[17] or CURRENT_SEASON
        # FCS opponents have no team page — only link the ones we know are FBS.
        home_is_fbs = bool(game_info[18]) and game_info[18] not in FCS_CONFS
        away_is_fbs = bool(game_info[19]) and game_info[19] not in FCS_CONFS
        # AP ranks each team carried INTO this game — the weekly poll as-of the
        # game's week (final poll for postseason), empty until that poll exists.
        _is_post = 'POST' in str(game_info[6] or '').upper()
        ap_rankings = ap_asof(get_rank_week_map(cursor, game_season), game_info[5], _is_post)
        rank_poll = team_rank_poll(cursor, game_season, game_info[5], _is_post)
        rivalry_name = get_rivalry(cursor, home_team, away_team)

        # Scheduled-but-unplayed game (e.g. the 2026 season): there's no box
        # score, drives, win probability, or ESPN summary yet. Render a compact
        # "upcoming" page with the kickoff instead of doing the (fruitless,
        # multi-second) ESPN fetches the completed-game path relies on.
        is_scheduled = not game_info[15]
        # Under way: CFBD /games only fills points once a game is FINAL, so
        # points on a not-completed row means the live pass in pipeline/fetch_scores.py
        # wrote them. The page keeps the compact pre-kickoff body (there is no
        # box score yet) but shows the running score instead of a kickoff time.
        is_live = is_scheduled and game_info[3] is not None and game_info[4] is not None
        # A live game renders like a finished one (box score, drives, win
        # probability) from ESPN's live summary, held only in memory.
        is_scheduled = is_scheduled and not is_live

        records = {}
        name_to_player_id = {}
        name_to_position = {}
        summary_row = None
        if not is_scheduled:
            def _record(team):
                # Record through this game (inclusive), ordered CHRONOLOGICALLY.
                # Game ids are NOT time-ordered (a week-1 game can have a higher
                # id than a week-10 one), so compare by (start_date, id) against
                # this game's — an `id <= game_id` filter counted later games and
                # produced records like Army 2-1 on a week-1 loss.
                cursor.execute('''
                    SELECT
                        SUM(CASE WHEN (home_team=%s AND home_points>away_points) OR (away_team=%s AND away_points>home_points) THEN 1 ELSE 0 END),
                        SUM(CASE WHEN (home_team=%s AND home_points<away_points) OR (away_team=%s AND away_points<home_points) THEN 1 ELSE 0 END)
                    FROM games
                    WHERE (home_team=%s OR away_team=%s) AND home_points IS NOT NULL AND away_points IS NOT NULL
                      AND completed = 1 AND season = %s
                      AND (start_date, id) <= (SELECT start_date, id FROM games WHERE id = %s)
                ''', (team, team, team, team, team, team, game_season, game_id))
                row = cursor.fetchone()
                return (row[0] or 0, row[1] or 0) if row else (0, 0)

            records = {'home': _record(home_team), 'away': _record(away_team)}

            # Position rides along on the same query: ESPN's box-score athletes
            # carry only a name, jersey and headshot, so the leaders panel has
            # no other source for the "QB" / "LB" tag beside each name.
            cursor.execute('''
                SELECT (first_name || ' ' || last_name), id, position
                FROM players WHERE team IN (%s, %s)
            ''', (home_team, away_team))
            for _pn, _pid, _ppos in cursor.fetchall():
                _pk = _pn.lower()
                name_to_player_id[_pk] = _pid
                if _ppos:
                    name_to_position[_pk] = _ppos

            # Stored ESPN summary (pipeline/fetch_game_summaries.py) — completed games are
            # immutable, so pages render from Postgres with no ESPN call. A live
            # game always asks ESPN.
            try:
                if not is_live:
                    cursor.execute('SELECT summary_gz FROM game_summaries WHERE game_id = %s', (game_id,))
                    summary_row = cursor.fetchone()
            except Exception:
                conn.rollback()  # table not created yet — fall back to live fetch
    finally:
        release_db(conn)

    if is_scheduled:
        # Kickoff in Eastern; time is 'TBD' when CFBD hasn't set one yet.
        kick_date, kick_time = format_kickoff(game_info[8], game_info[16])
        kick_iso = _iso_kickoff(game_info[8])
        season_type_raw = game_info[6] or ''
        # Savant Forecast — precomputed weekly by pipeline/predict_games.py; a game
        # without a row (e.g. FCS opponent) simply shows no forecast block.
        forecast = _pregame_forecast(game_id, home_team, away_team)
        fc_trust = forecast_trust(forecast['fav_prob']) if forecast else None
        preview = {'away': _preview_team(away_team, game_season),
                   'home': _preview_team(home_team, game_season)}
        # Projected starters for both sides. Only FBS teams have a projection;
        # an FCS opponent leaves its side out.
        starters = {'away': _game_starters(away_team, game_season) if away_is_fbs else {},
                    'home': _game_starters(home_team, game_season) if home_is_fbs else {}}
        html = render_template('game.html',
            game=game_info, home_team=home_team, away_team=away_team,
            forecast=forecast, fc_trust=fc_trust,
            home_is_fbs=home_is_fbs, away_is_fbs=away_is_fbs,
            # As-of-week ranks (per-season now) — empty until that week's poll
            # exists, so upcoming games show ranks once the poll is out.
            ap_rankings=ap_rankings, rank_poll=rank_poll, rivalry_name=rivalry_name,
            is_scheduled=True, is_live=is_live, game_passing=None, hero_date=kick_date,
            live_state=None, live_cards=[], live_version=None,
            kickoff_date=kick_date, kickoff_time=kick_time,
            season_type_display='Postseason' if 'POST' in str(season_type_raw).upper() else 'Regular Season',
            season_year=game_info[17], game_season=game_season,
            week_num=game_info[5], notes=event_name(game_info[7]),
            game_date=kick_date, game_time=kick_time, game_iso_date=kick_iso,
            records={}, espn_game_id=None,
            # Empty defaults so the shared template never references missing data
            quarters={'home': [], 'away': []}, venue={}, attendance=None,
            venue_name='', venue_location='', attendance_fmt='', tv_broadcast='',
            stored_stats=False,
            # Matchup preview: each side's season form, plus the market's
            # read on the game. Only assembled for games not yet played.
            market=_game_market(game_id),
            weather=_game_weather(game_id),
            preview=preview, starters=starters,
            pre=_pregame_detail(away_team, home_team, game_season, forecast, fc_trust, preview, starters),
            # The stacked mobile comparison loses the left/right mapping the
            # mirrored desktop rows carry, so each row states its own side.
            # teams.abbreviation is what the ticker already uses.
            team_abbr=_team_abbrs(away_team, home_team),
            plays=[], team_stats=[], home_stats={}, away_stats={},
            player_stats=[], drives=[], box_score={'home': {}, 'away': {}},
            gl_rows=[], win_prob=[], top_wpa=[])
        if in_window:
            cache.set(live_key, (None, html), timeout=LIVE_PAGE_TTL)
        return html

    espn_game_id = None
    quarters = {'home': [], 'away': []}
    venue = {}
    attendance = None
    venue_name = ''
    venue_location = ''
    attendance_fmt = ''
    tv_broadcast = ''
    plays = []
    team_stats = []
    player_stats = []
    win_prob = []
    drives = []
    box_score = {'home': {}, 'away': {}}
    home_stats = {}
    away_stats = {}
    game_player_ids = {}   # name(lower) -> validated player id, for leader linking
    live_version = live_asof = live_status = None
    mirror_by_aid = {}     # ESPN athlete id -> our mirrored headshot (filled with the box score)

    try:
        data = {}
        if summary_row:
            data = json.loads(gzip.decompress(bytes(summary_row[0])))
        # Size is the wrong question. A summary ESPN serves minutes after the
        # whistle can carry boxscore, leaders and winprobability — comfortably
        # over any byte threshold — while `drives` is still empty, and the
        # scoring plays on this page are built by walking drives. Colorado-
        # Georgia Tech was stored exactly like that: big enough to look fine,
        # with nothing the page renders. Ask what the page actually needs.
        if not (data.get('scoringPlays') or (data.get('drives') or {}).get('previous')):
            data = {}
            summary_row = None
        if not summary_row and is_live and in_window:
            # Live: this worker's 5-second copy of ESPN's summary, parsed afresh
            # so nothing below can alter the shared copy.
            raw, live_version, live_asof = _live_summary(game_id)
            data = json.loads(raw) if raw else {}
            if live_version:
                # The hero and the line score follow the same feed as the plays;
                # the games row only learns the score from the 10-minute cron.
                comp = data['header']['competitions'][0]
                sc = {c.get('homeAway'): str(c.get('score', '')) for c in comp.get('competitors') or []}
                if sc.get('home', '').isdigit() and sc.get('away', '').isdigit():
                    game_info = game_info[:3] + (int(sc['home']), int(sc['away'])) + game_info[5:]
                live_status = ((comp.get('status') or {}).get('type') or {}).get('shortDetail')
        elif not summary_row:
            # Not stored yet (e.g. game just completed) — fetch live. CFBD
            # game ids are ESPN event ids, so ask the summary endpoint
            # directly rather than scanning the scoreboard by date, which
            # silently missed every prime-time game (kickoffs after 00:00
            # UTC land on the next day's slate).
            s = req.get(
                'https://site.api.espn.com/apis/site/v2/sports/football/college-football/summary',
                params={'event': game_id},
                timeout=4
            )
            if s.ok:
                data = s.json()
                # Store it (completed games are immutable) so no future
                # request ever repeats this fetch — the live ESPN call was
                # the game page's thread-blocking cost under crawler load.
                # Store only a summary that actually CARRIES the detail. ESPN
                # answers with a valid header the moment a game ends, minutes
                # before the drives and scoring plays land — and this row was
                # written with ON CONFLICT DO NOTHING, so a thin blob stored in
                # that window became permanent: every later request read it back
                # and never re-fetched, and the weekly job could not replace it
                # either. Colorado-Georgia Tech sat like that with 21 drives and
                # 5 scoring plays sitting in ESPN's response.
                _has_detail = bool(data.get('scoringPlays')
                                   or (data.get('drives') or {}).get('previous'))
                # completed (game_info[15]) is the guard that keeps every live
                # summary out of the table: a live game is never written.
                if game_info[15] and not is_live and data.get('header', {}).get('competitions') and _has_detail:
                    connS = get_db()
                    try:
                        curS = connS.cursor()
                        curS.execute('''
                            INSERT INTO game_summaries (game_id, summary_gz)
                            VALUES (%s, %s)
                            ON CONFLICT (game_id) DO UPDATE
                               SET summary_gz = EXCLUDED.summary_gz
                             WHERE length(EXCLUDED.summary_gz)
                                 > length(game_summaries.summary_gz)
                        ''', (game_id, gzip.compress(json.dumps(data).encode())))
                        connS.commit()
                    except Exception:
                        connS.rollback()
                    finally:
                        release_db(connS)
        if data.get('header', {}).get('competitions'):
            espn_game_id = str(game_id)
        elif not is_live:
            # Fallback for ids ESPN doesn't recognize: scan the scoreboard
            # across the game's UTC date and the day before (to cover the
            # UTC-midnight boundary), matching by team name.
            data = {}
            date_str = str(game_info[8])[:10].replace('-', '') if game_info[8] else None
            if date_str:
                day = datetime.datetime.strptime(date_str, '%Y%m%d')
                prev_day = (day - datetime.timedelta(days=1)).strftime('%Y%m%d')
                r = req.get(
                    'https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard',
                    params={'dates': f'{prev_day}-{date_str}', 'limit': 400},
                    timeout=4
                )
                for ev in r.json().get('events', []):
                    comp = (ev.get('competitions') or [{}])[0]
                    all_names = set()
                    for c in comp.get('competitors', []):
                        t = c.get('team', {})
                        all_names.update(n.lower() for n in [
                            t.get('displayName', ''), t.get('shortDisplayName', ''),
                            t.get('name', ''), t.get('abbreviation', '')
                        ])
                    if home_team.lower() in all_names or away_team.lower() in all_names:
                        espn_game_id = ev.get('id')
                        break
            if espn_game_id:
                s = req.get(
                    'https://site.api.espn.com/apis/site/v2/sports/football/college-football/summary',
                    params={'event': espn_game_id},
                    timeout=4
                )
                if s.ok:
                    data = s.json()

        if espn_game_id:

            # ── Quarters (use displayValue — value field is always 0 in ESPN) ──
            def _score(ls):
                dv = ls.get('displayValue')
                if dv is not None:
                    try:
                        return int(float(dv))
                    except (ValueError, TypeError):
                        pass
                try:
                    return int(float(ls.get('value') or 0))
                except (ValueError, TypeError):
                    return 0

            comp = {}
            try:
                comp = data.get('header', {}).get('competitions', [{}])[0] or {}
                for competitor in comp.get('competitors', []):
                    side = competitor.get('homeAway', 'home')
                    quarters[side] = [_score(ls) for ls in competitor.get('linescores', [])]
            except Exception as e:
                print(f"Quarters error: {e}")

            # Venue and attendance live in `gameInfo`, not on the header
            # competition. This read the header for a long time and so the
            # stadium row never rendered on any game page: across a sample of
            # 120 stored summaries, header.competitions[0].venue was present 0
            # times and gameInfo.venue 120. The header is kept as a fallback in
            # case ESPN ever populates it, and this is its own try block —
            # folded in with the quarters above, one linescore glitch took the
            # stadium down with it.
            try:
                gi = data.get('gameInfo') or {}
                venue = gi.get('venue') or comp.get('venue') or {}
                attendance = gi.get('attendance') or comp.get('attendance')
                venue_name = venue.get('fullName', '') or ''
                venue_address = venue.get('address') or {}
                venue_city = venue_address.get('city', '')
                venue_state = venue_address.get('state', '')
                if venue_city and venue_state:
                    venue_location = f"{venue_city}, {venue_state}"
                elif venue_city:
                    venue_location = venue_city
                att = attendance or 0
                attendance_fmt = f"{att:,}" if att else ''
            except Exception as e:
                print(f"Venue error: {e}")

            try:
                for broadcast in data.get('broadcasts', []):
                    for media in broadcast.get('media', []):
                        tv_broadcast = media.get('shortName', '')
                        break
                    if tv_broadcast:
                        break
            except Exception:
                pass

            # First pass: build play ID lookup for win_prob enrichment
            play_lookup = {}
            for _drv in ((data.get('drives') or {}).get('previous') or []):
                for _pl in (_drv.get('plays') or []):
                    pid = _pl.get('id')
                    if pid:
                        _start = _pl.get('start') or {}
                        play_lookup[str(pid)] = {
                            'text':       clean_play_text(_pl.get('text', '')),
                            'type':       (_pl.get('type') or {}).get('text', ''),
                            'clock':      (_pl.get('clock') or {}).get('displayValue', ''),
                            'period':     (_pl.get('period') or {}).get('number', 0),
                            'home_score': _pl.get('homeScore', 0),
                            'away_score': _pl.get('awayScore', 0),
                            'is_scoring': bool(_pl.get('scoringPlay', False)),
                            'down_dist':  (_start.get('shortDownDistanceText') or
                                           _start.get('downDistanceText', '')),
                        }

            # Win probability. ESPN's college series carries only a play id per
            # sample, no clock, so each sample is placed at its play's game
            # minute (quarter and clock). Spreading the samples evenly over the
            # 60 minutes drew a live game as if it were over, and a finished one
            # by play count instead of time. Overtime is untimed: its plays
            # follow regulation a minute and a half apart.
            wp_raw = data.get('winprobability') or []
            wp_x = _wp_minutes(wp_raw, play_lookup)
            for i, wp in enumerate(wp_raw):
                home_pct = float(wp.get('homeWinPercentage', 0.5))
                play_id = str(wp.get('playId', '') or '')
                matched = play_lookup.get(play_id, {})
                win_prob.append({
                    'x':          wp_x[i],
                    'home':       round(home_pct, 4),
                    'away':       round(1 - home_pct, 4),
                    'play_id':    play_id,
                    'play_text':  matched.get('text', ''),
                    'play_type':  matched.get('type', ''),
                    'clock':      matched.get('clock', ''),
                    'period':     matched.get('period', 0),
                    'home_score': matched.get('home_score', 0),
                    'away_score': matched.get('away_score', 0),
                    'down_dist':  matched.get('down_dist', ''),
                    'is_scoring': matched.get('is_scoring', False),
                })

            # Build team-side map from competitors for play attribution
            team_side_map = {}      # team displayName -> 'home'/'away'
            team_side_by_id = {}    # team id -> 'home'/'away' (exact; avoids name collisions)
            try:
                comp2 = (data.get('header', {}).get('competitions') or [{}])[0]
                for c in comp2.get('competitors', []):
                    ha = c.get('homeAway', 'home')
                    tobj = c.get('team', {}) or {}
                    dn = tobj.get('displayName', '')
                    tid = str(tobj.get('id', ''))
                    if dn:
                        team_side_map[dn] = ha
                    if tid:
                        team_side_by_id[tid] = ha
            except Exception:
                pass

            # Play by play + drives.
            # Running score, used to attribute each scoring play to the team
            # that ACTUALLY scored rather than the team that had possession for
            # the drive — otherwise defensive/special-teams scores (blocked-punt
            # TD, pick-six, fumble return, safety) get credited to the offense.
            prev_home_score = prev_away_score = 0
            for drive in ((data.get('drives') or {}).get('previous') or []):
                team_name = (drive.get('team') or {}).get('displayName', '')
                drive_result = drive.get('displayResult', '')
                drive_yards = drive.get('yards', 0) or 0
                drive_plays_n = drive.get('offensivePlays', 0)
                drive_summary = (f"{drive_result} · {drive_plays_n} plays, {drive_yards} yds"
                                 if drive_result else '')
                play_side = team_side_map.get(team_name, 'home')

                # Drive metadata
                start_data = drive.get('start') or {}
                start_period = start_data.get('period') or {}
                if isinstance(start_period, dict):
                    quarter = start_period.get('number', 1)
                else:
                    try: quarter = int(start_period)
                    except: quarter = 1
                start_clock_raw = start_data.get('clock') or {}
                start_clock = start_clock_raw.get('displayValue', '') if isinstance(start_clock_raw, dict) else ''
                start_yl = int(start_data.get('yardLine') or 25)
                time_el_raw = drive.get('timeElapsed') or {}
                time_el = time_el_raw.get('displayValue', '') if isinstance(time_el_raw, dict) else ''

                # displayResult is the long form ("Touchdown"/"Field Goal"),
                # so classify it the same way the header badge does; a drive is
                # "scoring" when it ends in the possessing team's own points.
                badge_label, badge_bg, badge_color = _classify_drive_result(drive_result)
                is_scoring_drive = badge_label in ('TOUCHDOWN', 'FIELD GOAL', 'SAFETY')
                yl = min(max(start_yl, 1), 99)

                for play in (drive.get('plays') or []):
                    play_type = (play.get('type') or {}).get('text', '')
                    is_scoring = bool(play.get('scoringPlay', False))
                    # Attribute the play to the team that actually scored. Every
                    # play carries the running homeScore/awayScore; the side
                    # whose score rose on a scoring play is the scorer (defense/
                    # ST included). Non-scoring plays stay with the offense.
                    try: ph = int(play.get('homeScore'))
                    except (TypeError, ValueError): ph = prev_home_score
                    try: pa = int(play.get('awayScore'))
                    except (TypeError, ValueError): pa = prev_away_score
                    scored_side = play_side
                    if is_scoring:
                        if ph - prev_home_score > pa - prev_away_score:
                            scored_side = 'home'
                        elif pa - prev_away_score > ph - prev_home_score:
                            scored_side = 'away'
                    prev_home_score, prev_away_score = ph, pa
                    plays.append({
                        'team': team_name,
                        'side': scored_side,
                        'text': clean_play_text(play.get('text', '')),
                        'type': play_type,
                        'period': (play.get('period') or {}).get('number', 0),
                        'clock': (play.get('clock') or {}).get('displayValue', ''),
                        'scoring': is_scoring,
                        'is_scoring': is_scoring,
                        'score_value': play.get('scoreValue', 0),
                        'home_score': play.get('homeScore', ''),
                        'away_score': play.get('awayScore', ''),
                        'drive_summary': drive_summary,
                    })

                # ── Drives tab: per-play stacked-bar data ───────────────────────
                # Position every play by its OWN scrimmage spot, taken straight
                # from ESPN's per-play start.yardLine (= yards from the HOME
                # team's goal), mapped onto the display scale where 0 = the away
                # team's own goal (left) and 100 = the home team's own goal
                # (right):   abs = 100 - yardLine.
                #   away (drives left→right): abs increases as yardLine falls
                #   home (drives right→left): abs decreases as yardLine rises
                # Each bar spans from this play's spot to the NEXT scrimmage
                # play's spot — its true net field movement. This replaces an
                # earlier statYardage accumulator that started from a
                # mis-mapped position and ran off the goal line after a few
                # plays, collapsing the rest of the drive into zero-width
                # slivers stacked at one yard line.
                direction = 1 if play_side == 'away' else -1
                start_yl_abs = max(0.0, min(100.0, 100.0 - yl))

                def _abs_from_yl(v):
                    try:
                        return max(0.0, min(100.0, 100.0 - int(v)))
                    except (TypeError, ValueError):
                        return None

                # Scrimmage snaps only (drop kickoff/timeout/period markers),
                # keeping each play's classification + its start yardLine.
                scrimmage = []
                for p in (drive.get('plays') or []):
                    classified = _classify_play((p.get('type') or {}).get('text', ''))
                    if classified is None:
                        continue
                    scrimmage.append((p, classified, _abs_from_yl((p.get('start') or {}).get('yardLine'))))

                down_map = {1: '1st', 2: '2nd', 3: '3rd', 4: '4th'}
                drive_play_list = []
                prev_abs = start_yl_abs
                for idx, (p, classified, a0) in enumerate(scrimmage):
                    label, color, is_turnover, kind = classified
                    ptype = (p.get('type') or {}).get('text', '')
                    stat_yards = int(p.get('statYardage', 0) or 0)
                    if a0 is None:
                        a0 = prev_abs
                    prev_abs = a0

                    # End position = where the next scrimmage play began (the
                    # spot this play left the ball). For the last play, a
                    # rush/pass touchdown ends in the end zone; a field goal or
                    # anything else is a marker at the spot (a FG's statYardage
                    # is the kick distance, not field advancement).
                    a1 = None
                    if idx + 1 < len(scrimmage):
                        a1 = scrimmage[idx + 1][2]
                    if a1 is None:
                        if bool(p.get('scoringPlay')) and 'field goal' not in ptype.lower():
                            a1 = 100.0 if direction == 1 else 0.0
                        elif 'field goal' in ptype.lower():
                            a1 = a0
                        else:
                            a1 = max(0.0, min(100.0, a0 + direction * stat_yards))

                    start_pct = min(a0, a1)
                    end_pct = max(a0, a1)
                    net_yards = int(round((a1 - a0) * direction))

                    p_start = p.get('start') or {}
                    down, distance = p_start.get('down'), p_start.get('distance')
                    down_dist = f"{down_map.get(down, '')} & {distance}" if down and distance is not None else ''
                    play_clock = (p.get('clock') or {}).get('displayValue', '')
                    play_period = (p.get('period') or {}).get('number') or quarter
                    tooltip_bits = [b for b in [
                        down_dist,
                        f"{label} — {net_yards:+d} yds" if net_yards else f"{label} — 0 yds",
                        f"Q{play_period} · {play_clock}" if play_clock else f"Q{play_period}",
                    ] if b]

                    # Colour bucket for the chart. Coarser than `label` on
                    # purpose: five colours a reader can hold in their head beat
                    # thirteen they have to keep looking up, and the legend is
                    # only worth reading if it is short.
                    if is_turnover:
                        bucket = 'turnover'
                    elif label == 'Penalty':
                        bucket = 'penalty'
                    elif label in ('FG', 'FG Miss', 'Punt'):
                        bucket = 'kick'
                    elif kind in ('rush', 'pass'):
                        bucket = kind
                    else:
                        bucket = 'kick'
                    is_score = bool(p.get('scoringPlay', False))
                    width = round(end_pct - start_pct, 2)
                    # ESPN prefixes every description with the game clock, which
                    # the popup already shows in its own column.
                    text = re.sub(r'^\(\d{1,2}:\d{2}\)\s*', '', (p.get('text') or '').strip())
                    drive_play_list.append({
                        'label':       label,
                        'color':       color,
                        'kind':        kind,
                        'bucket':      bucket,
                        'start_pct':   round(start_pct, 2),
                        'width_pct':   width,
                        'yards':       net_yards,
                        'is_turnover': is_turnover,
                        'is_scoring':  is_score,
                        # The chart draws field position, so a snap that moved
                        # the ball nowhere has nothing to draw — an incompletion
                        # was rendering as a minimum-width bar and reading as
                        # eight yards of gain. It still belongs in the drive's
                        # play list, which is why this is a flag and not a
                        # filter.
                        'advances':    bool(width >= 0.2 or is_score),
                        'down_dist':   down_dist,
                        'clock':       play_clock,
                        'period':      play_period,
                        'text':        text,
                        'tooltip':     ' | '.join(tooltip_bits),
                    })

                # Fallback for the rare drive where ESPN gives no usable
                # per-play data at all: one summary bar spanning the drive's
                # net distance, labeled with the drive result, instead of an
                # empty field.
                if not drive_play_list and drive_yards:
                    fallback_end = max(0.0, min(100.0, start_yl_abs + direction * drive_yards))
                    drive_play_list.append({
                        'label':       (drive_result or 'Drive')[:10],
                        'color':       '#6b7280',
                        'kind':        'other',
                        'bucket':      'kick',
                        'start_pct':   round(min(start_yl_abs, fallback_end), 2),
                        'width_pct':   round(abs(fallback_end - start_yl_abs), 2),
                        'yards':       drive_yards,
                        'is_turnover': False,
                        'is_scoring':  is_scoring_drive,
                        'advances':    True,
                        'down_dist':   '',
                        'clock':       '',
                        'period':      quarter,
                        'text':        f"{drive_result} · {drive_yards} yards. Play-by-play "
                                       f"detail was not available for this drive.",
                        'tooltip':     f"{drive_result} · {drive_yards} yds",
                    })

                drives.append({
                    'team': team_name,
                    # "4 rush, 6 pass" — counted by how the snap was run, so
                    # sacks and incompletions land on the passing side.
                    'rush_count': sum(1 for q in drive_play_list if q['kind'] == 'rush'),
                    'pass_count': sum(1 for q in drive_play_list if q['kind'] == 'pass'),
                    'is_home': play_side == 'home',
                    'result': drive_result,
                    'plays_count': drive_plays_n,
                    'yards': drive_yards,
                    'time_elapsed': time_el,
                    'quarter': quarter,
                    'start_clock': start_clock,
                    'is_scoring': is_scoring_drive,
                    'badge_label': badge_label,
                    'badge_bg': badge_bg,
                    'badge_color': badge_color,
                    'plays': drive_play_list,
                    'start_yardline': start_yl_abs,
                })

            # Drives tab shows scoring drives only (TD / FG / safety), matching
            # the Play-by-Play section that was likewise narrowed to scoring
            # plays — punts, turnovers, and end-of-half drives are dropped.
            drives = [d for d in drives if d['is_scoring']]

            # Team stats — build normalized dicts + normalize sacks
            for tb in ((data.get('boxscore') or {}).get('teams') or []):
                side = tb.get('homeAway', 'home')
                t_display = (tb.get('team') or {}).get('displayName', side)
                d = {}
                for st in (tb.get('statistics') or []):
                    d[st.get('name', '')] = st.get('displayValue', '')
                # Normalize sacks — ESPN uses several key names
                if 'sacks' not in d:
                    for k in ('Sacks', 'sacksYardsLost', 'sackYardsLost', 'defensiveSacks'):
                        if k in d:
                            raw_val = d[k]
                            d['sacks'] = raw_val.split('-')[0].strip() if '-' in raw_val else raw_val
                            break
                team_stats.append({'side': side, 'stats': [{'name': k, 'value': v} for k, v in d.items()]})
                if side == 'home':
                    home_stats = d
                else:
                    away_stats = d

            # Player stats + build athlete/team lookup for $ref resolution
            boxscore_players = (data.get('boxscore') or {}).get('players') or []
            athlete_lookup = {}   # athlete_id -> {name, headshot, team}
            team_id_lookup = {}   # team_id    -> display_name

            # ESPN athlete ids ARE our player ids, so link box-score/leader rows
            # by id — transfer-proof. name_to_player_id only held players still on
            # these two teams, so anyone who transferred out since the game became
            # unclickable. Validate ids so a link never points at a missing page.
            _aid_name = {}
            for _pb in boxscore_players:
                for _cat in (_pb.get('statistics') or []):
                    for _ae in (_cat.get('athletes') or []):
                        _ad = _ae.get('athlete') or {}
                        _aid = str(_ad.get('id') or '')
                        if _aid:
                            _aid_name[_aid] = _ad.get('displayName', '')
            valid_player_ids, game_player_ids = set(), {}
            # ESPN athlete id -> OUR mirrored headshot. The box score ships
            # ESPN's own CDN URL for each athlete, and using it directly is why
            # this page showed a different photo from the rest of the site for
            # the same player: everywhere else reads players.headshot, which is
            # the R2 mirror. Prefer the mirror here too so a player looks the
            # same on every page; ESPN's URL stays as the fallback for anyone we
            # have no row for.
            mirror_by_aid = {}
            if _aid_name:
                _vc = get_db()
                try:
                    _vcur = _vc.cursor()
                    _il = [int(a) for a in _aid_name if a.isdigit()]
                    if _il:
                        _vcur.execute('SELECT id, headshot FROM players WHERE id = ANY(%s)', (_il,))
                        for _r in _vcur.fetchall():
                            valid_player_ids.add(str(_r[0]))
                            if _r[1]:
                                mirror_by_aid[str(_r[0])] = _r[1]
                    _vcur.execute('SELECT DISTINCT player_id FROM player_stats WHERE player_id = ANY(%s)',
                                  (list(_aid_name),))
                    valid_player_ids |= {r[0] for r in _vcur.fetchall()}
                finally:
                    release_db(_vc)
                game_player_ids = {name.lower(): aid for aid, name in _aid_name.items()
                                   if aid in valid_player_ids and name}

            for pb in boxscore_players:
                t_obj  = pb.get('team', {}) or {}
                t_id   = str(t_obj.get('id', ''))
                t_name = t_obj.get('displayName', '')
                # Assign each team's box to home/away by ESPN's own homeAway flag
                # (keyed on team id, then displayName). The old fuzzy name match
                # put BOTH teams on the same side when they shared a word — e.g.
                # "Penn State" (away) vs "Boise State" (home) both matched "state",
                # so PSU's box overwrote Boise's and the home box came up empty.
                side = team_side_by_id.get(t_id) or team_side_map.get(t_name)
                if side is None:
                    tn_l, at_l = t_name.lower(), away_team.lower()
                    side = 'away' if (at_l and (tn_l == at_l or tn_l.startswith(at_l)
                                                or at_l.startswith(tn_l))) else 'home'
                if t_id and t_name:
                    team_id_lookup[t_id] = t_name
                cats = []
                for cat in (pb.get('statistics') or []):
                    labels = cat.get('labels', [])
                    athletes = []
                    for ae in (cat.get('athletes') or []):
                        ad = ae.get('athlete', {})
                        hs = ad.get('headshot')
                        aid = str(ad.get('id', ''))
                        espn_hs = hs.get('href', '') if isinstance(hs, dict) else (hs or '')
                        shot = mirror_by_aid.get(aid) or espn_hs
                        if aid and aid not in athlete_lookup:
                            athlete_lookup[aid] = {
                                'name':     ad.get('displayName', ''),
                                'headshot': shot,
                                'team':     t_name,
                            }
                        ath_name = ad.get('displayName', '')
                        athletes.append({
                            'name':      ath_name,
                            'headshot':  shot,
                            'stats':     dict(zip(labels, ae.get('stats', []))),
                            'player_id': (aid if aid in valid_player_ids
                                          else name_to_player_id.get(ath_name.lower())),
                        })
                    cats.append({'name': cat.get('name', ''), 'labels': labels, 'athletes': athletes})
                player_stats.append({'side': side, 'categories': cats})

            # Build structured box_score
            for team_data in player_stats:
                p_side = team_data['side']
                for cat in team_data['categories']:
                    box_score[p_side][cat['name'].lower()] = {
                        'labels': cat['labels'],
                        'athletes': cat['athletes'],
                    }

    except Exception as e:
        print(f"ESPN fetch error: {e}")
        import traceback; traceback.print_exc()

    # Top plays by win probability added — derived from the same WP series
    # that feeds the chart. Each sample carries the post-play win %, so the
    # swing a play produced is the change from the previous sample. No extra
    # data source: if win_prob is empty/unmatched, top_wpa is simply empty.
    top_wpa = []
    for i in range(1, len(win_prob)):
        cur = win_prob[i]
        if not cur.get('play_text'):
            continue
        delta = cur['home'] - win_prob[i - 1]['home']   # change in home win %
        top_wpa.append({
            'swing_pct':  round(abs(delta) * 100),
            'toward':     'home' if delta > 0 else 'away',
            'play_text':  cur.get('play_text', ''),
            'clock':      cur.get('clock', ''),
            'period':     cur.get('period', 0),
            'home_score': cur.get('home_score', 0),
            'away_score': cur.get('away_score', 0),
        })
    top_wpa.sort(key=lambda p: p['swing_pct'], reverse=True)
    top_wpa = [p for p in top_wpa if p['swing_pct'] >= 1][:5]

    # Live: the hero's situation line and the phone's key-play feed, from the same
    # in-memory ESPN copy as the rest of the page. A parsing surprise in ESPN's
    # live payload costs those two pieces, never the page.
    abbrs = _team_abbrs(away_team, home_team)
    live_state, live_cards = None, []
    if live_version:
        try:
            live_state = live_feed.situation(data, abbrs)
            live_cards = live_feed.key_plays(data, abbrs, mirror_by_aid)
        except Exception:
            app.logger.exception('live feed for game %s', game_id)

    # Date + season type formatting
    # start_date is stored in UTC; convert to Eastern before formatting the
    # date and kickoff time. Previously the tz was stripped and the raw UTC
    # time was labeled "ET", so e.g. a 00:30 UTC kickoff showed "12:30 AM ET"
    # (and on the wrong calendar day) instead of the correct 7:30 PM ET.
    start_date_raw = str(game_info[8]) if game_info[8] else ''
    try:
        dt = datetime.datetime.fromisoformat(start_date_raw.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        et = dt.astimezone(ZoneInfo('America/New_York'))
        game_date = et.strftime('%A, %B %-d, %Y')
        game_time = et.strftime('%-I:%M %p ET')
        game_iso_date = et.isoformat()   # schema.org SportsEvent.startDate
        # The hero's short date; the year only when it isn't this season.
        hero_date = et.strftime('%a, %b %-d') + (et.strftime(', %Y') if game_season != CURRENT_SEASON else '')
    except Exception:
        game_date = start_date_raw[:10] if start_date_raw else 'TBD'
        game_time = ''
        game_iso_date = None
        hero_date = game_date

    season_type_raw = game_info[6] or ''
    season_type_display = 'Postseason' if 'POST' in str(season_type_raw).upper() else 'Regular Season'
    week_num = game_info[5]
    notes = event_name(game_info[7])

    # Frozen pre-kickoff Savant Forecast for this completed game (drives both
    # the recap line and, when it was a miss, the upset badge). None when the
    # game predates Forecast or was never predicted.
    if is_live:
        forecast = _pregame_forecast(game_id, home_team, away_team)
    else:
        conn_u = get_db()
        try:
            forecast = get_frozen_forecasts(conn_u.cursor(), [game_id]).get(game_id)
        finally:
            release_db(conn_u)

    # The team-stats card above is filled from the ESPN summary. When that came
    # back without a boxscore — common for older seasons — game_boxstats holds
    # the durable version of the same numbers, so the card shows those instead
    # of disappearing. Flagged so the page can say where they came from.
    stored_stats = False
    if not home_stats and not away_stats:
        _bx = _game_boxstats(game_id)
        if _bx:
            home_stats = _bx.get('home', {})
            away_stats = _bx.get('away', {})
            stored_stats = True

    html = render_template('game.html',
        game=game_info,
        forecast=forecast,
        fc_trust=forecast_trust(forecast['fav_prob']) if forecast else None,
        is_scheduled=False, is_live=is_live,
        live_updated=((LIVE_ASOF if live_version else
                       datetime.datetime.now(ZoneInfo('America/New_York')).strftime('%-I:%M %p'))
                      if is_live else None),
        live_version=live_version, live_status=live_status,
        live_state=live_state, live_cards=live_cards, hero_date=hero_date,
        game_passing=get_game_passing_profile(game_id),
        home_team=home_team,
        away_team=away_team,
        home_is_fbs=home_is_fbs,
        away_is_fbs=away_is_fbs,
        ap_rankings=ap_rankings, rank_poll=rank_poll,
        espn_game_id=espn_game_id,
        quarters=quarters,
        venue=venue,
        attendance=attendance,
        venue_name=venue_name,
        venue_location=venue_location,
        attendance_fmt=attendance_fmt,
        tv_broadcast=tv_broadcast,
        weather=_game_weather(game_id),
        plays=plays,
        team_stats=team_stats,
        home_stats=home_stats,
        away_stats=away_stats,
        stored_stats=stored_stats,
        market=None, preview=None,
        player_stats=player_stats,
        drives=drives,
        box_score=box_score,
        gl_rows=game_leaders.rows(box_score),
        # Only the upcoming-game branch passed these, so a played game fell back
        # to full team names where the layout wants WIS / ALA.
        team_abbr=abbrs,
        win_prob=win_prob,
        top_wpa=top_wpa,
        records=records,
        game_date=game_date, game_iso_date=game_iso_date,
        game_time=game_time,
        season_type_display=season_type_display,
        week_num=week_num,
        notes=notes,
        rivalry_name=rivalry_name,
        game_season=game_season,
    )
    if live_version:
        cache.set(live_key, (live_version, html), timeout=LIVE_HTML_TTL)
        return _live_page(html, live_version, live_asof)
    if in_window:
        cache.set(live_key, (None, html), timeout=LIVE_PAGE_TTL)
    return html


# Conference championship games are tagged 'SeasonType.REGULAR' in this
# dataset (they land on the last "week" of the regular season, not
# 'SeasonType.POSTSEASON'), so they're matched on notes text regardless of
# season_type rather than being folded into the postseason-only branch.
_CCG_RE = re.compile(
    r'^(SEC|Big Ten|Big 12|ACC|Pac-12|Mountain West|American|Sun Belt|MAC|Conference USA)'
    r'\s+Championship(?:\s+Game)?$'
)
_CCG_ABBR = {'Conference USA': 'CUSA', 'Mountain West': 'MW', 'American': 'AAC'}


def shorten_game_label(season_type, week, notes):
    """Compact game-log label. Regular-season games keep the bare week
    number (matching the pre-existing display) so this only changes rows
    that were actually showing a wrong/misleading week number before."""
    notes = (notes or '').strip()

    m = _CCG_RE.match(notes)
    if m:
        conf = m.group(1)
        return f"{_CCG_ABBR.get(conf, conf)} CCG"

    if season_type != 'SeasonType.POSTSEASON':
        return str(week)

    if not notes:
        return 'Postseason'

    label = notes
    # This dataset phrases CFP rounds as "... at the <Bowl Name>" rather
    # than with a " - " separator, so match on the round name itself and
    # drop the specific bowl/sponsor name — the round is what matters here.
    if 'College Football Playoff Semifinal' in label:
        label = 'CFP Semifinal'
    elif 'College Football Playoff Quarterfinal' in label:
        label = 'CFP Quarterfinal'
    elif 'College Football Playoff First Round' in label:
        label = 'CFP R1'
    elif 'College Football Playoff National Championship' in label:
        label = 'CFP Championship'
    elif 'College Football Playoff' in label:
        label = 'CFP'

    if len(label) > 28:
        label = label[:26] + '…'

    return label


def game_abbr(label):
    """Week-column label for the player game log: the week number, or a short
    tag for a postseason game (the full name goes in a tooltip). Works on the
    stored label, since cached logs keep whatever shorten_game_label produced."""
    label = str(label or '').strip()
    if label.isdigit():
        return label
    if label.endswith(' CCG'):
        return 'CCG'
    if label == 'CFP Championship':
        return 'NCG'
    for full, short in (('CFP Semifinal', 'CFP SF'), ('CFP Quarterfinal', 'CFP QF'), ('CFP R1', 'CFP R1')):
        if label == full:
            return short
    if label.startswith('CFP'):
        return 'CFP'
    if label == 'Postseason':
        return 'Post'
    return 'Bowl' if label else '—'

app.jinja_env.filters['game_abbr'] = game_abbr


# ── Passing profiles (air yards / location / YAC) ───────────────────────────
# Built from passing_plays, which pipeline/fetch_passing.py fills from CFBD's play-level
# passing endpoints. One aggregator serves every surface — a quarterback, a
# receiver, a team's offense, a team's defense, a single game — because they
# differ only in the WHERE clause, not in what is computed.
#
# The attempt counts are not decoration. Air-yard coverage is uneven (2025 week
# 5 carried one attempt out of 3,175), so every caller can see how much of a
# total is actually backed by data instead of assuming a row's presence means
# the row is complete.
PASS_ZONES = ['short left', 'short middle', 'short right',
              'deep left', 'deep middle', 'deep right']

# Below this a season profile is noise — a chart drawn on eight attempts implies
# a tendency that isn't there. Game views pass 0, where every attempt counts.
MIN_PASS_ATTEMPTS = 20

# ...and below this share of a subject's attempts carrying air-yard data, a
# SEASON profile describes only the part of the season that happened to be
# measured. 2025 is the live case: week 5 carried one measured attempt out of
# 3,175 while weeks 10 and 14 ran at 98%, so a player who threw all year would
# produce an ADOT drawn almost entirely from his November games and label it as
# his season. Gating per subject rather than per season is self-correcting — it
# suppresses exactly the profiles that are mostly guesswork and keeps the ones
# that aren't. Single-game views pass 0: one game is either measured or absent.
MIN_PASS_COVERAGE = 60


def _passing_profile(cursor, where, params, min_attempts=MIN_PASS_ATTEMPTS,
                     min_coverage=MIN_PASS_COVERAGE):
    """Aggregate passing_plays into totals + a six-zone grid, or None when the
    sample is too thin — or too sparsely measured — to mean anything."""
    try:
        cursor.execute(f"""
            SELECT pass_depth, pass_direction,
                   count(*)                                                   AS att,
                   count(*) FILTER (WHERE outcome = 'completion')             AS comp,
                   COALESCE(sum(total_yards) FILTER (WHERE outcome = 'completion'), 0) AS yds,
                   count(air_yards)                                           AS air_att,
                   COALESCE(sum(air_yards), 0)                                AS air,
                   COALESCE(sum(air_yards) FILTER (WHERE outcome = 'completion'), 0) AS air_comp,
                   count(yards_after_catch)                                   AS yac_att,
                   COALESCE(sum(yards_after_catch), 0)                        AS yac,
                   count(*) FILTER (WHERE outcome = 'interception')           AS ints
              FROM passing_plays
             WHERE {where}
             GROUP BY pass_depth, pass_direction
        """, params)
        rows = cursor.fetchall()
    except Exception:
        cursor.connection.rollback()   # table absent on a fresh DB — no chart
        return None
    if not rows:
        return None

    zones, tot = {}, dict(att=0, comp=0, yds=0, air_att=0, air=0,
                          air_comp=0, yac_att=0, yac=0, ints=0)
    for depth, direction, att, comp, yds, air_att, air, air_comp, yac_att, yac, ints in rows:
        for k, v in (('att', att), ('comp', comp), ('yds', yds), ('air_att', air_att),
                     ('air', air), ('air_comp', air_comp), ('yac_att', yac_att),
                     ('yac', yac), ('ints', ints)):
            tot[k] += v or 0
        if not depth or not direction:
            continue           # unparsed location; counts toward totals, not the grid
        zones[f'{depth} {direction}'] = {
            'att': att, 'comp': comp, 'yds': yds,
            'comp_pct': round(comp / att * 100, 1) if att else None,
            'ypa': round(yds / att, 2) if att else None,
        }
    if tot['att'] < min_attempts:
        return None
    coverage = (tot['air_att'] / tot['att'] * 100) if tot['att'] else 0
    if coverage < min_coverage:
        return None      # mostly unmeasured; a chart here would invent a tendency

    # Air share answers "is this offense scheme or playmaking?" — of the yards
    # gained, how many came before the catch rather than after it.
    air_plus_yac = (tot['air_comp'] or 0) + (tot['yac'] or 0)
    return {
        'attempts': tot['att'],
        'completions': tot['comp'],
        'interceptions': tot['ints'],
        'comp_pct': round(tot['comp'] / tot['att'] * 100, 1) if tot['att'] else None,
        'yards': tot['yds'],
        # ADOT is per ATTEMPT with air-yard data, matching CFBD's own definition
        'adot': round(tot['air'] / tot['air_att'], 1) if tot['air_att'] else None,
        'air_yards': tot['air'],
        'air_att': tot['air_att'],
        'yac_total': tot['yac'],
        'yac_avg': round(tot['yac'] / tot['yac_att'], 1) if tot['yac_att'] else None,
        'yac_att': tot['yac_att'],
        'air_share': round(tot['air_comp'] / air_plus_yac * 100) if air_plus_yac else None,
        'deep_rate': round(sum(z['att'] for k, z in zones.items() if k.startswith('deep'))
                           / tot['att'] * 100, 1) if tot['att'] else None,
        'zones': zones,
        # Coverage, so a caller can say "42 of 51 attempts" rather than implying
        # the whole sample is measured.
        'coverage_pct': round(tot['air_att'] / tot['att'] * 100) if tot['att'] else 0,
    }


# ── Passing heatmap ─────────────────────────────────────────────────────────
# The six-zone grid this replaces threw away the one continuous measurement in
# the data: air yards are exact per attempt, so depth deserves a real axis
# rather than a short/deep switch. Direction genuinely is three buckets, so the
# horizontal stays three bands — the chart does not invent lateral precision the
# source does not carry.
#
# Cells hold the difference between this subject's share of attempts and the
# FBS average share at the same depth and direction. Raw volume would just draw
# the same short-middle blob for everyone; the difference is what says where a
# passer actually goes that others do not.
HEAT_MIN, HEAT_MAX, HEAT_BINS = -10, 40, 25      # 2-yard bins
HEAT_DIRS = ['left', 'middle', 'right']


def _heat_counts(cursor, where, params):
    """{(direction, bin): count} over air-yard bins. Attempts outside the range
    clamp into the end bins rather than vanish."""
    cursor.execute(f"""
        SELECT pass_direction,
               LEAST(GREATEST(width_bucket(air_yards, {HEAT_MIN}, {HEAT_MAX}, {HEAT_BINS}), 1), {HEAT_BINS}),
               count(*)
          FROM passing_plays
         WHERE {where} AND air_yards IS NOT NULL AND pass_direction IS NOT NULL
         GROUP BY 1, 2
    """, params)
    return {(d, b): n for d, b, n in cursor.fetchall()}


@data_cache.memoize(timeout=21600)
def _league_heat(season):
    """FBS-wide baseline for a season, as shares. Memoized — every heatmap on
    the site subtracts this same grid."""
    conn = get_db()
    try:
        counts = _heat_counts(conn.cursor(), 'season = %s', (season,))
    except Exception:
        conn.rollback()
        return None
    finally:
        release_db(conn)
    total = sum(counts.values())
    if not total:
        return None
    return {k: v / total for k, v in counts.items()}


def _smooth(col):
    """Gaussian-ish blur down the depth axis. Without it a 300-attempt season
    spread over 75 cells is four attempts a cell and the chart reads as noise
    rather than tendency."""
    k = [1, 3, 5, 3, 1]
    out = []
    for i in range(len(col)):
        acc = wt = 0.0
        for j, w in enumerate(k):
            idx = i + j - 2
            if 0 <= idx < len(col):
                acc += col[idx] * w
                wt += w
        out.append(acc / wt if wt else 0.0)
    return out


def _passing_heatmap(cursor, where, params, season):
    """Grid of (share − league share) in percentage points, deepest row first."""
    league = _league_heat(season)
    if not league:
        return None
    try:
        counts = _heat_counts(cursor, where, params)
    except Exception:
        cursor.connection.rollback()
        return None
    total = sum(counts.values())
    if not total:
        return None

    cols = {}
    for d in HEAT_DIRS:
        raw = [(counts.get((d, b), 0) / total) - league.get((d, b), 0.0)
               for b in range(1, HEAT_BINS + 1)]
        cols[d] = _smooth(raw)

    peak = max((abs(v) for c in cols.values() for v in c), default=0) or 1e-9
    rows = []
    for b in range(HEAT_BINS, 0, -1):                     # deepest first
        i = b - 1
        lo = HEAT_MIN + (b - 1) * (HEAT_MAX - HEAT_MIN) / HEAT_BINS
        rows.append({
            'depth': int(lo),
            'cells': [{
                'dir': d,
                # -1..1, so the template maps intensity without knowing the scale
                'v': round(cols[d][i] / peak, 3),
                'n': counts.get((d, b), 0),
            } for d in HEAT_DIRS],
        })
    return {
        'rows': rows,
        'total': total,
        'bin': (HEAT_MAX - HEAT_MIN) // HEAT_BINS,
        # Ticks the axis actually labels, so the template does not hardcode them
        'ticks': [40, 30, 20, 10, 0, -10],
    }


@cache.memoize(timeout=21600)
def get_team_passing_profile(team, season):
    """Offense and defense. The defensive half is the one the site could not
    answer at all before — the advanced metrics are offense-only, with no
    defensive EPA, so 'how does this team defend the pass' had no home."""
    conn = get_db()
    try:
        cur = conn.cursor()
        out = {}
        for side, col in (('offense', 'offense'), ('defense', 'defense')):
            prof = _passing_profile(cur, f'season = %s AND {col} = %s', (season, team))
            if prof:
                prof['heat'] = _passing_heatmap(cur, f'season = %s AND {col} = %s',
                                                (season, team), season)
            out[side] = prof
        return out
    finally:
        release_db(conn)


@data_cache.memoize(timeout=21600)
def get_season_passer_metrics(season):
    """Every quarterback's air-yard metrics for a season, in one pass, keyed by
    player id — the leaderboard needs 100+ of these and a per-player query would
    be 100 round trips.

    Air-derived values are None when too little of a passer's season is measured;
    the leaderboard then shows a blank rather than an ADOT drawn from whichever
    games happened to parse.
    """
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT passer_id,
                   count(*)                                                          AS att,
                   count(air_yards)                                                  AS air_att,
                   COALESCE(sum(air_yards), 0)                                       AS air,
                   COALESCE(sum(air_yards) FILTER (WHERE outcome = 'completion'), 0)  AS air_comp,
                   count(yards_after_catch)                                          AS yac_att,
                   COALESCE(sum(yards_after_catch), 0)                               AS yac,
                   count(*) FILTER (WHERE pass_depth = 'deep')                       AS deep
              FROM passing_plays
             WHERE season = %s AND passer_id IS NOT NULL
             GROUP BY passer_id
        """, (season,))
        out = {}
        for pid, att, air_att, air, air_comp, yac_att, yac, deep in cur.fetchall():
            measured = (air_att / att * 100) if att else 0
            ok = measured >= MIN_PASS_COVERAGE
            denom = (air_comp or 0) + (yac or 0)
            out[pid] = {
                'adot': round(air / air_att, 1) if (ok and air_att) else None,
                'air_share': round(air_comp / denom * 100, 1) if (ok and denom) else None,
                'yac_rec': round(yac / yac_att, 1) if (ok and yac_att) else None,
                'deep_pct': round(deep / att * 100, 1) if (ok and att) else None,
            }
        return out
    except Exception:
        conn.rollback()      # table absent on a fresh DB — leaderboard just omits the columns
        return {}
    finally:
        release_db(conn)


# ── Enriched rushing (pipeline/fetch_rushing.py) ────────────────────────────
# Success rate, line / second-level / open-field yards, stuff rate, power
# success and explosiveness, split left / middle / right.
#
# `attempts` on these rows counts ENRICHED attempts, not carries: it is the
# denominator for every rate beside it, it can differ from a player's carry
# total, and coverage varies by game. So everything below gates on it, and the
# UI prints it next to the numbers rather than implying a full season.
MIN_RUSH_ATTEMPTS = 20

@data_cache.memoize(timeout=21600)
def get_season_rusher_metrics(season):
    """Every rusher's enriched metrics for a season, keyed by player id — the
    leaderboard needs hundreds of these and a per-player query would be hundreds
    of round trips.

    Values are None below MIN_RUSH_ATTEMPTS enriched attempts: a stuff rate off
    six carries is noise wearing a season label.
    """
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT player_id, attempts, ypc, success_rate, ppa,
                   line_yards, second_level_yards, open_field_yards,
                   stuff_rate, power_success, explosiveness
              FROM rushing_player_season
             WHERE season = %s
        """, (season,))
        out = {}
        for (pid, att, ypc, sr, ppa, line, second, openf, stuff, power, expl) in cur.fetchall():
            ok = (att or 0) >= MIN_RUSH_ATTEMPTS
            out[str(pid)] = {
                'rush_att': int(att or 0),
                'rush_ypc': round(ypc, 1) if (ok and ypc is not None) else None,
                'sr': round(sr * 100, 1) if (ok and sr is not None) else None,
                'rush_ppa': round(ppa, 3) if (ok and ppa is not None) else None,
                'line_yds': round(line, 1) if (ok and line is not None) else None,
                'sec_yds': round(second, 1) if (ok and second is not None) else None,
                'open_yds': round(openf, 1) if (ok and openf is not None) else None,
                'stuff': round(stuff * 100, 1) if (ok and stuff is not None) else None,
                'power': round(power * 100, 1) if (ok and power is not None) else None,
                'expl': round(expl, 2) if (ok and expl is not None) else None,
            }
        return out
    except Exception:
        conn.rollback()   # table absent on a fresh DB — the columns just stay empty
        return {}
    finally:
        release_db(conn)


@data_cache.memoize(timeout=21600)
def get_season_receiving_metrics(season):
    """Every receiver's target metrics for a season, keyed by player id.

    Targets and catch rate are deliberately NOT gated on air-yard coverage:
    whether CFBD parsed a pass's depth is independent of whether it identified
    the receiver, so 2025 has usable targets (98% on completions) even in the
    weeks where air yards are missing entirely. The depth metrics beneath them
    are gated, because those do depend on it.

    Targets undercount by construction — an interception never carries a target
    in the source and ~12% of incompletions are unattributed — so this is
    receptions per IDENTIFIED target. The column tooltips say so.
    """
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT target_id,
                   count(*)                                                          AS tgt,
                   count(*) FILTER (WHERE outcome = 'completion')                    AS rec,
                   count(air_yards)                                                  AS air_att,
                   COALESCE(sum(air_yards), 0)                                       AS air,
                   COALESCE(sum(air_yards) FILTER (WHERE outcome = 'completion'), 0)  AS air_comp,
                   count(yards_after_catch)                                          AS yac_att,
                   COALESCE(sum(yards_after_catch), 0)                               AS yac
              FROM passing_plays
             WHERE season = %s AND target_id IS NOT NULL
             GROUP BY target_id
        """, (season,))
        out = {}
        for pid, tgt, rec, air_att, air, air_comp, yac_att, yac in cur.fetchall():
            measured = (air_att / tgt * 100) if tgt else 0
            ok = measured >= MIN_PASS_COVERAGE
            denom = (air_comp or 0) + (yac or 0)
            out[pid] = {
                'tgt': tgt,
                'cth_pct': round(rec / tgt * 100, 1) if tgt else None,
                'adot': round(air / air_att, 1) if (ok and air_att) else None,
                'air_share': round(air_comp / denom * 100, 1) if (ok and denom) else None,
                'yac_rec': round(yac / yac_att, 1) if (ok and yac_att) else None,
            }
        return out
    except Exception:
        conn.rollback()
        return {}
    finally:
        release_db(conn)


@data_cache.memoize(timeout=21600)
def passing_coverage_note(season, category):
    """How many qualifying players actually have enough measured attempts for
    the air-yard columns, so the leaderboard can explain its own blanks.

    Without this a 2025 board shows ADOT populated for 25 passers and dashed
    for 137, which reads as a broken column rather than as the honest answer to
    a source that only parsed part of the season.
    """
    id_col = 'passer_id' if category == 'passing' else 'target_id'
    floor = 100 if category == 'passing' else 25
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute(f"""
            SELECT count(*) FILTER (WHERE measured >= {MIN_PASS_COVERAGE}), count(*)
              FROM (SELECT count(air_yards)::numeric / count(*) * 100 AS measured
                      FROM passing_plays
                     WHERE season = %s AND {id_col} IS NOT NULL
                     GROUP BY {id_col}
                    HAVING count(*) >= {floor}) x
        """, (season,))
        covered, total = cur.fetchone()
        if not total or covered >= total:
            return None            # fully covered — nothing to explain
        return {'covered': covered, 'total': total}
    except Exception:
        conn.rollback()
        return None
    finally:
        release_db(conn)


@data_cache.memoize(timeout=21600)
def season_has_passing(season):
    """Whether a season carries enough air-yard data to be worth showing columns
    for. 2016-2024 have none at all, so the columns are dropped rather than
    rendered as a wall of dashes."""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('SELECT count(air_yards) FROM passing_plays WHERE season = %s', (season,))
        return (cur.fetchone()[0] or 0) > 0
    except Exception:
        conn.rollback()
        return False
    finally:
        release_db(conn)


@cache.memoize(timeout=21600)
def get_game_passing_profile(game_id):
    """Per-team passing for one game. No minimum — in a single game every
    attempt is worth showing."""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('SELECT DISTINCT offense, season FROM passing_plays WHERE game_id = %s',
                    (game_id,))
        rows = cur.fetchall()
        out = {}
        for t, ssn in rows:
            prof = _passing_profile(cur, 'game_id = %s AND offense = %s', (game_id, t),
                                    min_attempts=0, min_coverage=0)
            if prof:
                prof['heat'] = _passing_heatmap(cur, 'game_id = %s AND offense = %s',
                                                (game_id, t), ssn)
                out[t] = prof
        return out or None
    except Exception:
        conn.rollback()
        return None
    finally:
        release_db(conn)


class _SkipGameLog(Exception):
    """Control-flow: game log already loaded from the Postgres store."""

@app.route('/player/<int:player_id>')
# The heaviest uncached page on the site: measured 3.2s cold and 3.8s on an
# identical repeat, because only its helpers were memoized, never the render.
# Same 6-hour page cache the team page uses; the season rides in the query
# string, so each season caches separately.
@cache.cached(timeout=21600, query_string=True)
def player_detail(player_id):
    # Which season a bare /player/<id> opens on — this is what search results,
    # the dropdown and every unqualified link land on.
    #
    #   still playing  -> the season he is playing NOW, even before it has
    #                     produced a stat line. Keying off MAX(player_stats)
    #                     alone sent every current player to last season, and
    #                     sent a true freshman to an empty page.
    #   left the game  -> his final season, so a 2016-19 career lands on 2019
    #                     rather than a current season he was never part of.
    s = request.args.get('season', type=int)
    # get_available_seasons() is derived from player_stats, so the season now
    # being played is absent from it until someone records a stat line. Accept
    # it explicitly, or ?season=<current year> silently falls through to the
    # default branch instead of being honoured.
    if s and (s in get_available_seasons() or s == forward_season()):
        return _player_detail_cached(player_id, s)
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('''
            SELECT COALESCE(p.active_2026, 0),
                   (SELECT MAX(season) FROM player_stats WHERE player_id = %s)
            FROM players p WHERE p.id = %s
        ''', (str(player_id), player_id))
        row = cur.fetchone()
    finally:
        release_db(conn)
    if row and row[0]:
        season = forward_season()
    else:
        season = row[1] if row and row[1] else CURRENT_SEASON
    return _player_detail_cached(player_id, season)

@cache.memoize(timeout=21600)  # memoize keys on (player_id, season)
def _player_detail_cached(player_id, season):
    conn = get_db()
    try:
        cursor = conn.cursor()

        cursor.execute('''
            SELECT p.id, p.first_name, p.last_name, p.team, p.position, p.jersey,
                   p.headshot, p.height, p.weight, p.year,
                   t.logo_dark, t.color, t.alt_color, t.conference,
                   p.active_2026, p.draft_status,
                   p.nfl_status, p.nfl_team, p.nfl_team_logo,
                   p.draft_year, p.draft_round, p.draft_pick,
                   COALESCE(p.redshirt, 0)
            FROM players p
            LEFT JOIN teams t ON p.team = t.name
            WHERE p.id = %s
        ''', (player_id,))
        row = cursor.fetchone()
        if not row:
            # ~1/3 of stat lines come from players never ingested into the bio
            # `players` table (box-score-only names). Their /player pages were
            # hard-404ing even though their stats exist AND the team page's stat
            # tables link to them. Synthesize a minimal identity from player_stats
            # so the page still renders (name + team + stat tables, just no
            # headshot/measurables) instead of a dead 404.
            cursor.execute('''SELECT ps.player_name, ps.team FROM player_stats ps
                              WHERE ps.player_id = %s AND ps.team IS NOT NULL
                              ORDER BY ps.season DESC LIMIT 1''', (str(player_id),))
            stub = cursor.fetchone()
            if not stub:
                return render_template('404.html', message='Player not found.'), 404
            _nm = (stub[0] or '').split(' ', 1)
            cursor.execute('SELECT logo_dark, color, alt_color, conference FROM teams WHERE name=%s',
                           (stub[1],))
            _t = cursor.fetchone() or (None, None, None, None)
            # Column order mirrors the SELECT above (23 columns).
            row = [player_id, _nm[0] if _nm else '', _nm[1] if len(_nm) > 1 else '',
                   stub[1], None, None, None, None, None, None,
                   _t[0], _t[1], _t[2], _t[3], 1, None, None, None, None, None, None, None, 0]

        # The players row is only the CURRENT snapshot — a departed player
        # keeps his first-seen team there (e.g. Burrow's identity row says
        # Ohio State). For a historical view, the hero must show the team,
        # jersey, and measurables AS OF the viewed season, resolved from the
        # rosters table (player_stats' per-season team as fallback). The
        # current-season view keeps players.team so present-day transfer
        # moves still display the player's new team.
        # players.team is whatever the LATEST roster says, so for a player who
        # transferred it is his NEXT team — TJ Dottery's row reads LSU while his
        # 2025 season was played at Ole Miss. That row is only right for the
        # season it describes, which is forward_season() (the year the roster
        # fetch wrote). Every other season resolves the team he actually played
        # for. This used to compare against CURRENT_SEASON, which broke the
        # moment the two diverged: viewing 2025 (== CURRENT_SEASON) skipped the
        # lookup entirely and the hero wore LSU's colours over Ole Miss stats.
        if season != forward_season():
            cursor.execute('''
                SELECT r.team, r.position, r.jersey, r.height, r.weight, r.class_year,
                       t.logo_dark, t.color, t.alt_color, t.conference, r.redshirt
                FROM rosters r LEFT JOIN teams t ON t.name = r.team
                WHERE r.player_id = %s AND r.season = %s
            ''', (player_id, season))
            season_row = cursor.fetchone()
            # Redshirt as of THAT season (derive_player_classes), not today's.
            season_rs = season_row[10] if season_row else None

            # The team he actually PLAYED for that year, which outranks the
            # roster row: CFBD's historical roster endpoint hands back a
            # transfer's current school, so Dottery's 2025 roster row also says
            # LSU. Stats are recorded under the team he suited up for, so they
            # are the authority on the team, logo and colours; the roster row
            # still supplies jersey and measurables.
            cursor.execute('''
                SELECT ps.team, t.logo_dark, t.color, t.alt_color, t.conference
                FROM player_stats ps LEFT JOIN teams t ON t.name = ps.team
                WHERE ps.player_id = %s AND ps.season = %s AND ps.team IS NOT NULL
                LIMIT 1
            ''', (str(player_id), season))
            stat_row = cursor.fetchone()
            if stat_row and stat_row[0]:
                if season_row:
                    season_row = (stat_row[0],) + tuple(season_row[1:6]) + tuple(stat_row[1:5])
                else:
                    # No roster row that year (pre-2019 gaps) — keep the
                    # identity row's position/jersey/measurables.
                    season_row = (stat_row[0], None, None, None, None, None) + tuple(stat_row[1:5])
            if season_row and season_row[0]:
                row = list(row)
                row[3] = season_row[0]                              # team
                if season_row[1]: row[4] = season_row[1]            # position
                if season_row[2] is not None: row[5] = season_row[2]  # jersey
                if season_row[3] is not None: row[7] = season_row[3]  # height
                if season_row[4] is not None: row[8] = season_row[4]  # weight
                if season_row[5]: row[9] = season_row[5]            # class year
                if season_rs is not None: row[22] = season_rs       # redshirt
                row[10] = season_row[6]                             # logo_dark
                row[11] = season_row[7]                             # color
                row[12] = season_row[8]                             # alt_color
                row[13] = season_row[9]                             # conference

        is_active_2026 = row[14] if row[14] is not None else 1
        draft_status   = row[15]

        c1 = row[11] or '#1a2a4a'
        c2 = row[12] or '#0a1220'
        h = int(row[7]) if row[7] else None
        year_raw = str(row[9]).strip() if row[9] is not None else ''
        year_map = {
            '1': 'Freshman',  '2': 'Sophomore', '3': 'Junior', '4': 'Senior', '5': 'Graduate',
            'Fr': 'Freshman', 'So': 'Sophomore', 'Jr': 'Junior', 'Sr': 'Senior', 'Gr': 'Graduate',
        }
        # Redshirt = a held year before this season (derive_player_classes) —
        # prefix the class label when set.
        is_redshirt = bool(row[22])
        _year_base = year_map.get(year_raw, '')
        year_display = f'Redshirt {_year_base}' if (is_redshirt and _year_base) else _year_base
        player = {
            'id':         row[0],
            'first_name': row[1],
            'last_name':  row[2],
            'name':       f"{row[1]} {row[2]}",
            'team':       row[3],
            'position':   row[4],
            'jersey':     row[5],
            'headshot':   row[6],
            'height':     row[7],
            'weight':     row[8],
            'year':       row[9],
            'logo_dark':  row[10],
            'conference': row[13],
            'height_fmt': f"{h // 12}'{h % 12}\"" if h else '',
            'year_fmt':   year_display,
            'redshirt':   is_redshirt,
            # Same rule as the team NFL Talent tab: someone on the current
            # roster is a college player, so no NFL badge — an out-of-date NFL
            # record shouldn't outrank a roster fetched this week.
            'nfl_status':    None if row[14] else row[16],
            'nfl_team':      row[17],
            'nfl_team_logo': row[18],
            'draft_year':    row[19],
            'draft_round':   row[20],
            'draft_pick':    row[21],
        }

        # ── Transfer history + stats/current-team mismatch detection ──────────
        # player_id resolved at ingest; name match kept for unresolved rows,
        # but only when one of its schools is a team this player (by id) has
        # been on. A bare name match put a 2023 Georgia Tech safety's portal
        # entry on Ohio State's Jeremiah Smith, and ~570 pages like it.
        cursor.execute('''
            SELECT origin, destination, transfer_date, year, stars, rating,
                   player_id IS NOT NULL
            FROM transfers
            WHERE player_id = %s
               OR (player_id IS NULL AND LOWER(first_name) = LOWER(%s)
                                     AND LOWER(last_name) = LOWER(%s))
            ORDER BY year ASC, transfer_date ASC
        ''', (player_id, player['first_name'], player['last_name']))
        transfer_rows = cursor.fetchall()
        if not all(r[6] for r in transfer_rows):
            cursor.execute('''
                SELECT team FROM rosters WHERE player_id = %s
                UNION SELECT team FROM player_stats WHERE player_id = %s
                UNION SELECT team FROM players WHERE id = %s
            ''', (player_id, str(player_id), player_id))
            own_teams = {r[0] for r in cursor.fetchall() if r[0]}
            transfer_rows = [r for r in transfer_rows
                             if r[6] or r[0] in own_teams or r[1] in own_teams]
        transfer_rows = [r[:6] for r in transfer_rows]
        transfers_history = []
        for origin, destination, transfer_date, t_year, stars, rating in transfer_rows:
            if not origin or not destination:
                continue  # still in the portal / no completed move to show
            transfers_history.append({
                'origin': origin,
                'destination': destination,
                'year': t_year,
                'stars': stars or 0,
            })
        transfer_path = _transfer_path(transfer_rows)

        # ── Career hardware (Heisman, Biletnikoff, …) for the hero band ──────
        cursor.execute('''
            SELECT award, season FROM awards
            WHERE player_id = %s AND kind = 'player'
            ORDER BY season, award
        ''', (player_id,))
        player_awards = [{'award': a, 'season': s} for a, s in cursor.fetchall()]

        # Every team this player has recorded player_stats under — may differ
        # from players.team (their current/latest team) if they transferred.
        cursor.execute('''
            SELECT DISTINCT team FROM player_stats
            WHERE (player_id = %s OR player_name = %s) AND team IS NOT NULL
        ''', (str(player_id), player['name']))
        all_stat_teams = [r[0] for r in cursor.fetchall()]
        previous_stat_teams = [t for t in all_stat_teams if t != player['team']]

        # One batched lookup (not one query per team) covering every team name
        # that could show up in the transfer badge or the game log Team column.
        teams_needed = set(all_stat_teams)
        for t in transfers_history:
            teams_needed.add(t['origin'])
            teams_needed.add(t['destination'])
        teams_needed.update(t['school'] for t in transfer_path if not t['portal'])
        transfer_team_logos = {}
        team_abbrevs = {}
        if teams_needed:
            cursor.execute(
                'SELECT name, logo_dark, abbreviation FROM teams WHERE name = ANY(%s)',
                (list(teams_needed),)
            )
            for t_name, logo_dark, abbr in cursor.fetchall():
                transfer_team_logos[t_name] = logo_dark
                team_abbrevs[t_name] = abbr

        cursor.execute('SELECT category, stat_type, stat FROM player_stats WHERE player_id = %s AND season = %s',
                       (str(player_id), season))
        stats = {}
        for cat, st, val in cursor.fetchall():
            if cat not in stats: stats[cat] = {}
            stats[cat][st] = val

        # Normalize season stats — clean types for display
        def _i(v):
            try: return int(round(float(v))) if v is not None else None
            except: return v
        def _f(v, d=1):
            try: return round(float(v), d) if v is not None else None
            except: return v

        if 'passing' in stats:
            p = stats['passing']
            pct = p.get('PCT')
            if pct is not None:
                pct_f = float(pct)
                p['PCT'] = f"{pct_f * 100:.1f}%" if pct_f <= 1.0 else f"{pct_f:.1f}%"
            p['YDS'] = _i(p.get('YDS')); p['TD'] = _i(p.get('TD'))
            p['INT'] = _i(p.get('INT')); p['ATT'] = _i(p.get('ATT'))
            p['COMPLETIONS'] = _i(p.get('COMPLETIONS'))
            p['YPA'] = _f(p.get('YPA'))
        if 'rushing' in stats:
            r = stats['rushing']
            r['YDS'] = _i(r.get('YDS')); r['TD'] = _i(r.get('TD'))
            r['ATT'] = _i(r.get('ATT')); r['LONG'] = _i(r.get('LONG'))
            r['YPC'] = _f(r.get('YPC'))
        if 'receiving' in stats:
            rc = stats['receiving']
            rc['YDS'] = _i(rc.get('YDS')); rc['TD'] = _i(rc.get('TD'))
            rc['REC'] = _i(rc.get('REC')); rc['LONG'] = _i(rc.get('LONG'))
            rc['AVG'] = _f(rc.get('AVG'))
        if 'defensive' in stats:
            d = stats['defensive']
            d['TOT'] = _i(d.get('TOT')); d['SOLO'] = _i(d.get('SOLO'))
            d['PD'] = _i(d.get('PD'))
            d['TFL'] = _f(d.get('TFL')); d['SACKS'] = _f(d.get('SACKS'))
        if 'kicking' in stats:
            k = stats['kicking']
            pct = k.get('PCT')
            if pct is not None:
                pct_f = float(pct)
                k['PCT'] = f"{pct_f * 100:.1f}%" if pct_f <= 1.0 else f"{pct_f:.1f}%"
            k['FGM'] = _i(k.get('FGM')); k['FGA'] = _i(k.get('FGA'))
            k['LONG'] = _i(k.get('LONG'))
            # Extra points and kicking points were left as raw floats, so a
            # hero card read "15.0" where every other figure on the row is a
            # whole number.
            k['XPM'] = _i(k.get('XPM')); k['XPA'] = _i(k.get('XPA'))
            k['PTS'] = _i(k.get('PTS'))
        if 'punting' in stats:
            pt = stats['punting']
            pt['NO'] = _i(pt.get('NO')); pt['YDS'] = _i(pt.get('YDS'))
            pt['LONG'] = _i(pt.get('LONG'))
            # Yards per punt is stored as YPP. AVG does not exist in these rows,
            # so the old line set it to None and every punting average on the
            # site read as a dash.
            pt['YPP'] = _f(pt.get('YPP'))
            pt['In 20'] = _i(pt.get('In 20')); pt['TB'] = _i(pt.get('TB'))

        cursor.execute('''
            SELECT avg_ppa_all, avg_ppa_pass, avg_ppa_rush, total_ppa
            FROM player_ppa WHERE player_id = %s AND season = %s
        ''', (str(player_id), season))
        ppa_row = cursor.fetchone()
        ppa = None
        if ppa_row:
            ppa = {
                'avg_all':  round(ppa_row[0], 3) if ppa_row[0] is not None else None,
                'avg_pass': round(ppa_row[1], 3) if ppa_row[1] is not None else None,
                'avg_rush': round(ppa_row[2], 3) if ppa_row[2] is not None else None,
                'total':    round(ppa_row[3], 1)  if ppa_row[3] is not None else None,
            }

        ap_rank = get_team_ranks(cursor, season).get(player['team'])   # CFP once out, else AP

        # ── NATIONAL RANKS + PERCENTILES ─────────────────────────────────────────
        # One place builds both the season-stat national ranks and the ordered,
        # advanced-first percentile bars for every position group (see
        # _build_percentiles / PERCENTILE_METRICS).
        national_ranks     = {}
        player_percentiles = {}
        percentile_rows    = []
        try:
            national_ranks, percentile_rows, _pgroup, _peer = _build_percentiles(
                cursor, player_id, player.get('position') or '', season)
            if _pgroup:
                player_percentiles = {'group': _pgroup, 'peer_count': _peer}
        except Exception as e:
            print(f"Rank/percentile error: {e}")
            import traceback; traceback.print_exc()
            national_ranks, player_percentiles, percentile_rows = {}, {}, []


        # Player usage
        cursor.execute('''
            SELECT overall, pass, rush, first_down, second_down, third_down,
                   standard_downs, passing_downs
            FROM player_usage WHERE player_id=%s AND season=%s
        ''', (player_id, season))
        usage_row = cursor.fetchone()
        usage = None
        if usage_row:
            def _pct(v):
                return round(v * 100, 1) if v is not None else None
            usage = {
                'overall':       _pct(usage_row[0]),
                'pass':          _pct(usage_row[1]),
                'rush':          _pct(usage_row[2]),
                'first_down':    _pct(usage_row[3]),
                'second_down':   _pct(usage_row[4]),
                'third_down':    _pct(usage_row[5]),
                'standard':      _pct(usage_row[6]),
                'passing_downs': _pct(usage_row[7]),
            }

    finally:
        release_db(conn)

    game_log = []
    # Persisted game logs: the ESPN scan below is the single most expensive
    # part of a cold player page (~a dozen HTTP calls). Completed seasons are
    # immutable, so the result is stored in Postgres and reused forever —
    # surviving restarts, unlike the in-memory page cache.
    _log_cached = None
    _log_written = None
    connG = get_db()
    try:
        curG = connG.cursor()
        curG.execute('''
            CREATE TABLE IF NOT EXISTS player_game_logs (
                player_id INTEGER NOT NULL,
                season    INTEGER NOT NULL,
                log       TEXT,
                updated_at TIMESTAMPTZ DEFAULT now(),
                PRIMARY KEY (player_id, season)
            )
        ''')
        connG.commit()
        curG.execute('SELECT log, updated_at FROM player_game_logs '
                     'WHERE player_id=%s AND season=%s', (player_id, season))
        rowG = curG.fetchone()
        if rowG and rowG[0]:
            _log_cached = json.loads(rowG[0])
            _log_written = rowG[1]
    except Exception:
        connG.rollback()
    finally:
        release_db(connG)

    # A COMPLETED season is immutable and its log can be reused forever. The
    # CURRENT one is not, and treating it the same way froze a player's game log
    # at whatever it held the first time anyone opened the page: a USC player
    # viewed between Week 0 and Week 1 kept a one-game log all season while his
    # season totals — which come from player_stats, refreshed weekly — kept
    # climbing. So a current-season log written before the most recent completed
    # kickoff is stale, and gets rebuilt.
    #
    # The stale log is kept, not dropped: it is what the page shows if the
    # rescan fails, and every game in it survives the rescan (see the merge
    # below). Dropping it let a failed rescan wipe a full log.
    _stale_log = []
    if (_log_cached is not None and season == CURRENT_SEASON):
        _last_kick = _season_last_completed_kickoff(season)
        if _last_kick is not None and (_log_written is None or _log_written < _last_kick):
            _stale_log, _log_cached = _log_cached, None

    game_log = _log_cached if _log_cached is not None else list(_stale_log)

    try:
        if _log_cached is not None:
            raise _SkipGameLog()   # already loaded from Postgres
        # The live ESPN scan (~13 blocking HTTP calls) is the only long
        # socket-wait in the app — under crawler traffic it can occupy every
        # worker thread and stall the whole site. Historical seasons are
        # fully covered by backfill/backfill_game_logs.py (empty rows included), so
        # live scanning is reserved for the current season, and only for
        # players who actually recorded stats that season.
        if season != CURRENT_SEASON or not stats:
            raise _SkipGameLog()
        # Get completed games for this team from DB (includes opponent/result info)
        conn2 = get_db()
        try:
            cur2 = conn2.cursor()
            # A player may have transferred — player_stats.team reflects whatever
            # team they actually recorded stats for, which can differ from
            # players.team (their current/latest team). Pull every team on
            # record so the game log isn't filtered down to just the current
            # school and missing games played elsewhere.
            cur2.execute(
                "SELECT DISTINCT team FROM player_stats WHERE player_id = %s AND team IS NOT NULL",
                (str(player_id),)
            )
            player_teams = [row[0] for row in cur2.fetchall() if row[0]]
            if not player_teams:
                player_teams = [player['team']]

            cur2.execute('''
                SELECT g.id, g.week,
                       CASE WHEN g.home_team = ANY(%s) THEN g.away_team ELSE g.home_team END,
                       CASE WHEN g.home_team = ANY(%s) THEN g.home_points ELSE g.away_points END,
                       CASE WHEN g.home_team = ANY(%s) THEN g.away_points ELSE g.home_points END,
                       CASE WHEN g.home_team = ANY(%s) THEN 'home' ELSE 'away' END,
                       CASE WHEN g.home_team = ANY(%s) THEN t2.logo_dark ELSE t1.logo_dark END,
                       CASE WHEN g.home_team = ANY(%s) THEN g.home_team ELSE g.away_team END,
                       g.season_type, g.notes
                FROM games g
                LEFT JOIN teams t1 ON g.home_team = t1.name
                LEFT JOIN teams t2 ON g.away_team = t2.name
                WHERE (g.home_team = ANY(%s) OR g.away_team = ANY(%s)) AND g.completed=1 AND g.season=%s
                ORDER BY g.start_date ASC
            ''', (player_teams,) * 8 + (season,))
            games_list = cur2.fetchall()
        finally:
            release_db(conn2)

        # Find ESPN team ID (one per school — a transfer means two different
        # ESPN team IDs across the season) + athlete ID by scanning boxscores
        search_name = f"{player['first_name']} {player['last_name']}"
        remaining_teams = set(player_teams)
        espn_team_id_by_team = {}
        espn_athlete_id = None

        for game_row in games_list:
            if not remaining_teams and espn_athlete_id:
                break
            game_id, _, _, _, _, _, _, my_team, _, _ = game_row
            if my_team not in remaining_teams and espn_athlete_id:
                continue
            try:
                r = req.get(
                    'https://site.api.espn.com/apis/site/v2/sports/football/college-football/summary',
                    params={'event': game_id}, timeout=6
                )
                data = r.json()
                for bp in (data.get('boxscore') or {}).get('players', []):
                    t_obj = bp.get('team', {}) or {}
                    t_name = t_obj.get('displayName', '')
                    tn_l, at_l = t_name.lower(), my_team.lower()
                    if not (tn_l == at_l or at_l in tn_l or tn_l in at_l
                            or any(w in tn_l for w in at_l.split() if len(w) >= 4)):
                        continue
                    espn_team_id_by_team[my_team] = str(t_obj.get('id', ''))
                    remaining_teams.discard(my_team)
                    if not espn_athlete_id:
                        for stat_cat in (bp.get('statistics') or []):
                            for ae in (stat_cat.get('athletes') or []):
                                ath = ae.get('athlete', {}) or {}
                                # By id first: CFBD's player id is usually
                                # ESPN's athlete id, and names drift (ESPN has
                                # "Thomas Castellanos", we have "Tommy").
                                if (str(ath.get('id', '')) == str(player_id)
                                        or ath.get('displayName', '').lower() == search_name.lower()):
                                    espn_athlete_id = str(ath.get('id', ''))
                                    break
                            if espn_athlete_id:
                                break
                    break
            except Exception:
                pass

        fresh = []
        if espn_athlete_id and espn_team_id_by_team:
            # One ESPN request per game — fetched in parallel. Sequentially
            # this was ~a dozen round trips and the single slowest part of a
            # cold player-page load.
            def _fetch_game_stats(game_row):
                game_id, week, opp, my_pts, opp_pts, ha, opp_logo, my_team, season_type, notes = game_row
                team_id = espn_team_id_by_team.get(my_team)
                if not team_id:
                    return None
                try:
                    r = req.get(
                        f'https://sports.core.api.espn.com/v2/sports/football/leagues/'
                        f'college-football/events/{game_id}/competitions/{game_id}'
                        f'/competitors/{team_id}/roster/{espn_athlete_id}/statistics/0',
                        timeout=5
                    )
                    if r.status_code != 200:
                        return None
                    gdata = r.json()
                    gstats = {}
                    for cat in gdata.get('splits', {}).get('categories', []):
                        for s in cat.get('stats', []):
                            gstats[s['name']] = s.get('value')

                    if my_pts is not None and opp_pts is not None:
                        if my_pts > opp_pts:   result = f"W {int(my_pts)}-{int(opp_pts)}"
                        elif my_pts < opp_pts: result = f"L {int(opp_pts)}-{int(my_pts)}"
                        else:                  result = f"T {int(my_pts)}-{int(opp_pts)}"
                    else:
                        result = ''

                    return {
                        'week':         week,
                        'game_id':      game_id,
                        'opponent':     opp or '',
                        'opp_logo':     opp_logo or '',
                        'home_away':    ha,
                        'result':       result,
                        'team':         my_team,
                        'season_type':  season_type,
                        'game_label':   shorten_game_label(season_type, week, notes),
                        'stats':        gstats,
                    }
                except Exception:
                    return None

            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=8) as ex:
                for entry in ex.map(_fetch_game_stats, games_list):
                    if entry:
                        fresh.append(entry)

        # A rescan only ever adds games. ESPN can miss a player (a name it
        # spells differently, a timeout on some games), and storing that short
        # result used to overwrite the full log the weekly CFBD backfill had
        # written: on 2026-11-28, 922 current-season logs were empty, Tommy
        # Castellanos's among them. A game the rescan lacks keeps its stored
        # entry; one it found replaces it.
        merged = {e['game_id']: e for e in _stale_log if e.get('game_id')}
        merged.update({e['game_id']: e for e in fresh})
        _order = {g[0]: i for i, g in enumerate(games_list)}
        game_log = sorted(merged.values(), key=lambda e: _order.get(e['game_id'], len(_order)))

        # Store for next time — completed seasons never change. An empty log
        # is stored too (ESPN has nothing for this player/season), so we don't
        # re-scan on every view. Never over a longer one: the weekly backfill
        # may have written a fuller log while this request was scanning.
        connG = get_db()
        try:
            curG = connG.cursor()
            curG.execute('''
                INSERT INTO player_game_logs (player_id, season, log)
                VALUES (%s, %s, %s)
                ON CONFLICT (player_id, season) DO UPDATE SET
                    log = EXCLUDED.log, updated_at = now()
                WHERE COALESCE(json_array_length(player_game_logs.log::json), 0)
                      <= json_array_length(EXCLUDED.log::json)
            ''', (player_id, season, json.dumps(game_log)))
            connG.commit()
        except Exception:
            connG.rollback()
        finally:
            release_db(connG)

    except _SkipGameLog:
        pass
    except Exception as e:
        print(f"ESPN game log error: {e}")
        import traceback; traceback.print_exc()

    # ── Career log + season selector ─────────────────────────────────────
    # One row per season the player recorded stats, newest first, attributed to
    # the team those stats were recorded under (player_stats.team) — the row
    # SHOWS that season's stats, so it must credit the team that earned them.
    # The rosters table is only a fallback for a season with no stat-team,
    # because roster membership can run ahead of play: a transfer is often listed
    # on the new team's roster before ever playing there (e.g. James Peoples was
    # on Penn State's 2025 roster while his 2025 stats were still at Ohio State).
    conn2b = get_db()
    try:
        cursor2 = conn2b.cursor()
        cursor2.execute('''
            SELECT season, category, stat_type, CAST(stat AS REAL), team
            FROM player_stats WHERE player_id = %s AND season IS NOT NULL
        ''', (str(player_id),))
        career_by_season = {}
        stat_team_by_season = {}
        for ssn, cat, st, val, tm in cursor2.fetchall():
            career_by_season.setdefault(ssn, {}).setdefault(cat, {})[st] = val
            if tm and ssn not in stat_team_by_season:
                stat_team_by_season[ssn] = tm
        player_seasons = sorted(career_by_season, reverse=True) or [season]

        cursor2.execute('SELECT season, team FROM rosters WHERE player_id = %s', (player_id,))
        roster_team_by_season = dict(cursor2.fetchall())
        cursor2.execute('SELECT season, avg_ppa_all, total_ppa FROM player_ppa WHERE player_id = %s', (str(player_id),))
        ppa_by_season = {s: (a, t) for s, a, t in cursor2.fetchall()}
        # Games played per season: the stored log, the same measure the hero
        # and the leaderboards use. An empty log (a season at an FCS school,
        # whose games we don't hold) is unknown, not zero.
        cursor2.execute('SELECT season, json_array_length(log::json) FROM player_game_logs '
                        'WHERE player_id = %s AND log IS NOT NULL', (player_id,))
        gp_by_season = {s: n for s, n in cursor2.fetchall() if n}
        gs_by_season = {}
        if POS_GROUP_MAP.get((player.get('position') or '').upper()) == 'QB':
            try:
                cursor2.execute('SELECT season, count(*) FROM qb_starts WHERE player_id = %s GROUP BY season',
                                (player_id,))
                gs_by_season = dict(cursor2.fetchall())
            except Exception:
                conn2b.rollback()

        career_teams = ({stat_team_by_season.get(s) for s in career_by_season} |
                        {roster_team_by_season.get(s) for s in career_by_season}) - {None}
        team_meta = {}
        if career_teams:
            cursor2.execute('SELECT name, logo_dark, slug, conference, abbreviation FROM teams WHERE name = ANY(%s)',
                            (list(career_teams),))
            team_meta = {r[0]: {'logo': r[1], 'slug': r[2], 'conf': r[3], 'abbr': r[4]} for r in cursor2.fetchall()}
    finally:
        release_db(conn2b)
    if season not in player_seasons:
        player_seasons = sorted(set(player_seasons) | {season}, reverse=True)
    # The season a current player is playing NOW has no stat rows until he
    # records one, so a list built from player_stats omits it. That left the
    # picker one-way: opening on 2026 and choosing an earlier year dropped 2026
    # from the options, with no way back to it.
    if is_active_2026 and forward_season() not in player_seasons:
        player_seasons = sorted(set(player_seasons) | {forward_season()}, reverse=True)

    # Significant stats per position group — mirrors the leaderboards'
    # standard column sets rather than inventing a new selection.
    pos_group = POS_GROUP_MAP.get((player.get('position') or '').upper(), 'WR')
    CAREER_COLS = {
        'QB': [('PCT', 'Completion %', 'passing', 'PCT', 'pct'),
               ('YDS', 'Passing yards', 'passing', 'YDS', 'int'),
               ('TD', 'Passing touchdowns', 'passing', 'TD', 'int'),
               ('INT', 'Interceptions thrown', 'passing', 'INT', 'int'),
               ('YPA', 'Yards per attempt', 'passing', 'YPA', 'dec'),
               ('RUSH YDS', 'Rushing yards', 'rushing', 'YDS', 'int'),
               ('RUSH TD', 'Rushing touchdowns', 'rushing', 'TD', 'int'),
               ('EPA', 'EPA per play', None, None, 'epa')],
        'RB': [('CAR', 'Carries', 'rushing', 'CAR', 'int'),
               ('YDS', 'Rushing yards', 'rushing', 'YDS', 'int'),
               ('YPC', 'Yards per carry', 'rushing', 'YPC', 'dec'),
               ('TD', 'Rushing touchdowns', 'rushing', 'TD', 'int'),
               ('REC', 'Receptions', 'receiving', 'REC', 'int'),
               ('REC YDS', 'Receiving yards', 'receiving', 'YDS', 'int'),
               ('EPA', 'EPA per play', None, None, 'epa')],
        'WR': [('REC', 'Receptions', 'receiving', 'REC', 'int'),
               ('YDS', 'Receiving yards', 'receiving', 'YDS', 'int'),
               ('YPR', 'Yards per reception', 'receiving', 'YPR', 'dec'),
               ('TD', 'Receiving touchdowns', 'receiving', 'TD', 'int'),
               ('LONG', 'Longest reception', 'receiving', 'LONG', 'int'),
               ('EPA', 'EPA per play', None, None, 'epa')],
        'DL': [('TOT', 'Total tackles', 'defensive', 'TOT', 'int'),
               ('SOLO', 'Solo tackles', 'defensive', 'SOLO', 'int'),
               ('TFL', 'Tackles for loss', 'defensive', 'TFL', 'dec'),
               ('SACKS', 'Sacks', 'defensive', 'SACKS', 'dec'),
               ('PD', 'Passes defended', 'defensive', 'PD', 'int'),
               ('INT', 'Interceptions', 'interceptions', 'INT', 'int')],
        'K':  [('FGM', 'Field goals made', 'kicking', 'FGM', 'int'),
               ('FGA', 'Field goals attempted', 'kicking', 'FGA', 'int'),
               ('PCT', 'Field goal %', 'kicking', 'PCT', 'pct'),
               ('LONG', 'Longest field goal', 'kicking', 'LONG', 'int'),
               ('PTS', 'Kicking points', 'kicking', 'PTS', 'int')],
        'P':  [('NO', 'Punts', 'punting', 'NO', 'int'),
               ('YDS', 'Punting yards', 'punting', 'YDS', 'int'),
               ('YPP', 'Yards per punt', 'punting', 'YPP', 'dec'),
               ('LONG', 'Longest punt', 'punting', 'LONG', 'int'),
               ('IN 20', 'Punts inside the 20', 'punting', 'In 20', 'int')],
    }
    CAREER_COLS['TE'] = CAREER_COLS['WR']
    CAREER_COLS['LB'] = CAREER_COLS['DL']
    CAREER_COLS['DB'] = CAREER_COLS['DL']
    cols = CAREER_COLS.get(pos_group, CAREER_COLS['WR'])
    # Games lead every career table: played for everyone, started for
    # quarterbacks, where the starting job is the story. Starts come from
    # pipeline/compute_qb_starts.py (the QB named first in his team's plays).
    cols = ([('GP', 'Games played: games he recorded a stat in', None, None, 'gp')]
            + ([('GS', 'Games started at quarterback', None, None, 'gs')] if pos_group == 'QB' else [])
            + cols)
    # The phone keeps five: games, the position's volume and scoring figures,
    # and EPA where the position has it.
    _CAREER_PHONE = {'QB': ('GP', 'GS', 'YDS', 'TD', 'EPA'), 'RB': ('GP', 'CAR', 'YDS', 'TD', 'EPA'),
                     'WR': ('GP', 'REC', 'YDS', 'TD', 'EPA'), 'DL': ('GP', 'TOT', 'TFL', 'SACKS', 'INT'),
                     'K': ('GP', 'FGM', 'FGA', 'PCT', 'PTS'), 'P': ('GP', 'NO', 'YDS', 'YPP', 'IN 20')}
    _phone = _CAREER_PHONE.get({'TE': 'WR', 'LB': 'DL', 'DB': 'DL'}.get(pos_group, pos_group), _CAREER_PHONE['WR'])
    # A rate's career figure is recomputed from the summed counts it divides,
    # never averaged across seasons: a 40-attempt freshman year must not
    # weigh like a 400-attempt senior one.
    _RATIO = {('passing', 'PCT'): ('COMPLETIONS', 'ATT'), ('passing', 'YPA'): ('YDS', 'ATT'),
              ('rushing', 'YPC'): ('YDS', 'CAR'), ('receiving', 'YPR'): ('YDS', 'REC'),
              ('kicking', 'PCT'): ('FGM', 'FGA'), ('punting', 'YPP'): ('YDS', 'NO')}
    _career_seasons = sorted(career_by_season)

    def _career_fmt(kind, v):
        if v is None:
            return '—'
        if kind == 'epa':
            return f"{v:+.3f}"
        if kind == 'pct':
            return f"{v * 100:.1f}%" if v <= 1.0 else f"{v:.1f}%"
        if kind == 'dec':
            return f"{v:.1f}"
        return f"{int(round(v)):,}"

    def _fbs_season(seas):
        # The game logs hold only games in `games`, i.e. against FBS teams, so
        # a season at an FCS school logs its one or two FBS games and would
        # read "GP 1" beside a full season's stats.
        meta = team_meta.get(stat_team_by_season.get(seas) or roster_team_by_season.get(seas))
        return bool(meta) and meta.get('conf') not in FCS_CONFS

    def _career_raw(seas, cat, st, kind):
        if kind == 'epa':
            return ppa_by_season.get(seas, (None, None))[0]
        if kind == 'gp':
            return gp_by_season.get(seas) if _fbs_season(seas) else None
        if kind == 'gs':
            return gs_by_season.get(seas, 0) if seas in gp_by_season and _fbs_season(seas) else None
        return career_by_season.get(seas, {}).get(cat, {}).get(st)

    def _career_total(cat, st, kind):
        if kind == 'epa':
            # EPA per play, weighted by each season's plays (total / per play).
            num = den = 0.0
            for seas in _career_seasons:
                a, t = ppa_by_season.get(seas, (None, None))
                if a and t is not None and t / a > 0:
                    num += t
                    den += t / a
            return num / den if den else None
        if kind in ('gp', 'gs'):
            # Seasons we hold no games for are left out; the cell then reads
            # "41+" and a note under the table says why.
            known = [v for v in (_career_raw(seas, cat, st, kind) for seas in _career_seasons) if v is not None]
            return sum(known) if known else None
        if (cat, st) in _RATIO:
            n_key, d_key = _RATIO[(cat, st)]
            num = den = 0.0
            for seas in _career_seasons:
                c = career_by_season.get(seas, {}).get(cat, {})
                if c.get(n_key) is not None and c.get(d_key):
                    num += c[n_key]
                    den += c[d_key]
            return num / den if den else None
        vals = [v for v in (_career_raw(seas, cat, st, kind) for seas in _career_seasons) if v is not None]
        if not vals:
            return None
        return max(vals) if st == 'LONG' else sum(vals)

    career_log = []
    for s in sorted(career_by_season, reverse=True):
        team_name = stat_team_by_season.get(s) or roster_team_by_season.get(s)
        meta = team_meta.get(team_name, {})
        career_log.append({
            'season': s,
            'team': team_name,
            'logo': meta.get('logo'),
            'abbr': meta.get('abbr'),
            # FCS teams have no team page; unknown teams degrade to plain text
            'team_slug': meta.get('slug') if meta.get('conf') not in FCS_CONFS else None,
            'stat_values': [_career_fmt(kind, _career_raw(s, cat, st, kind)) for _lbl, _tt, cat, st, kind in cols],
        })
    career_cols = [{'label': lbl, 'tip': tt, 'm': lbl in _phone} for lbl, tt, _c, _s, _k in cols]
    # Every school he played for, in the order he played there.
    _career_teams = []
    for r in reversed(career_log):
        if r['team'] and r['team'] not in [t['name'] for t in _career_teams]:
            _career_teams.append({'name': r['team'], 'logo': r['logo']})
    _games_partial = any(_career_raw(seas, None, None, 'gp') is None for seas in _career_seasons)
    career_total = {
        'cells': [_career_fmt(kind, _career_total(cat, st, kind))
                  + ('+' if kind in ('gp', 'gs') and _games_partial and _career_total(cat, st, kind) is not None else '')
                  for _lbl, _tt, cat, st, kind in cols],
        'teams': _career_teams,
        'games_partial': _games_partial,
    }
    career_team_count = len(_career_teams)

    # Re-scope the transfer chip to the viewed season (see hero note above):
    # only meaningful when this season's stats were recorded for a team other
    # than the one in the hero (e.g. new-team roster, last season's stats).
    _season_stat_team = stat_team_by_season.get(season)
    if _season_stat_team and _season_stat_team != player['team']:
        previous_stat_teams = [_season_stat_team]
    else:
        previous_stat_teams = []

    # Games played, from the same stored-log measure the leaderboards use, so
    # the hero and the boards can never disagree about it.
    games_played = _player_games_played(player_id, season)

    # A lineman has no stat line of his own; his page shows his line's, and
    # its game-by-game line replaces the personal game log, which for a
    # lineman is a row of blanks.
    line = None
    if (player.get('position') or '').upper() in OL_POSITIONS:
        line = _player_line_context(player_id, player.get('team'), season)
        if line:
            game_log = line['log']
            games_played = line['unit'].get('games') or games_played

    # Targets come from the play-by-play, never the stored log: CFBD's box
    # score has no targets and ESPN's per-game feed reports receivingTargets
    # as 0 in every game. A log game the play-by-play covers gets its count
    # (0 when he wasn't thrown to); one it lacks stays blank, so pre-2025
    # seasons (no play rows) show no column rather than a row of zeros.
    if not line and game_log:
        _tgt = _player_targets(player_id, season, [g.get('game_id') for g in game_log])
        game_log = [{**g, 'stats': {**(g.get('stats') or {}),
                                    'receivingTargets': _tgt['games'].get(g.get('game_id'))}}
                    for g in game_log]
        if _tgt['total'] is not None and 'receiving' in stats:
            stats['receiving']['TGT'] = _tgt['total']

    # The phone game log prints opponents by abbreviation; the lookup above
    # only covered the player's own teams.
    _opps = sorted({g.get('opponent') for g in game_log if g.get('opponent')} - set(team_abbrevs))
    if _opps:
        _conn = get_db()
        try:
            _cur = _conn.cursor()
            _cur.execute('SELECT name, abbreviation FROM teams WHERE name = ANY(%s)', (_opps,))
            team_abbrevs.update({n: a for n, a in _cur.fetchall() if a})
        except Exception:
            pass
        finally:
            release_db(_conn)

    last_game = _last_game(game_log)
    lg_panel = _last_game_panel(
        last_game, game_log, player.get('position'), team_abbrevs,
        (transfer_team_logos.get(last_game.get('team')) or (player.get('logo_dark') if last_game.get('team') == player.get('team') else None))
        if last_game else None)
    glossary = _player_glossary(percentile_rows, (player.get('position') or '').upper() == 'QB',
                                bool(usage) and (player.get('position') or '').upper() != 'QB',
                                len(transfer_path) > 1, bool(player_awards), is_line=bool(line),
                                has_targets=stats.get('receiving', {}).get('TGT') is not None,
                                career_games=len(career_log) > 1)

    return render_template('player.html',
        last_game=last_game, lgc=lg_panel, glossary=glossary, transfer_path=transfer_path,
        player=player, stats=stats, ppa=ppa, games_played=games_played,
        season=season, is_current_season=(season == CURRENT_SEASON),
        available_seasons=player_seasons,
        career_log=career_log, career_cols=career_cols, career_total=career_total,
        career_team_count=career_team_count,
        ap_rank=ap_rank, c1=c1, c2=c2,
        game_log=game_log, line=line,
        player_percentiles=player_percentiles,
        percentile_rows=percentile_rows,
        national_ranks=national_ranks,
        usage=usage,
        is_active_2026=is_active_2026,
        draft_status=draft_status,
        transfers_history=transfers_history,
        player_awards=player_awards,
        previous_stat_teams=previous_stat_teams,
        transfer_team_logos=transfer_team_logos,
        team_abbrevs=team_abbrevs,
    )


# ?status= on /transfers. Withdrawn players carry no destination, so "landed"
# and "uncommitted" both have to rule them out explicitly.
TRANSFER_STATUS = {
    'landed':   "COALESCE(t.destination, '') <> '' AND COALESCE(t.eligibility, '') <> 'Withdrawn'",
    'open':     "COALESCE(t.destination, '') = '' AND COALESCE(t.eligibility, '') <> 'Withdrawn'",
    'withdrew': "t.eligibility = 'Withdrawn'",
}

TRANSFER_SORTS = {
    'rating': 't.rating DESC NULLS LAST, t.stars DESC NULLS LAST, t.last_name, t.first_name',
    'date':   't.transfer_date DESC NULLS LAST, t.last_name, t.first_name',
    'name':   't.last_name, t.first_name',
    'team':   't.destination NULLS LAST, t.last_name, t.first_name',
}


@data_cache.memoize(timeout=604800)
def _draft_years():
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute('SELECT DISTINCT draft_year FROM players '
                       'WHERE draft_year IS NOT NULL ORDER BY draft_year DESC')
        return [r[0] for r in cursor.fetchall()]
    finally:
        release_db(conn)


# A class never changes once it is ingested, so it is held for a week in the
# data cache — which the pipeline's purge clears — rather than only in the page
# cache, where player-page traffic evicts it within the hour.
@data_cache.memoize(timeout=604800)
def _draft_class(year):
    """Every pick of one class, in order, with the programmes that produced it.

    draft_pick is the pick WITHIN its round, not the overall selection, so the
    overall number is derived: each round's size is taken from its highest pick
    rather than its row count, because a class occasionally misses a row and a
    count would then shift every later pick by one.
    """
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            WITH sizes AS (
                SELECT draft_round, MAX(draft_pick) AS n
                  FROM players WHERE draft_year = %s AND draft_round IS NOT NULL
                 GROUP BY draft_round
            ), offsets AS (
                SELECT draft_round,
                       COALESCE(SUM(n) OVER (ORDER BY draft_round
                                             ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0) AS base
                  FROM sizes
            )
            -- One row per slot. The players table carries duplicate records for
            -- a handful of picks — the same person under a name variant
            -- ("CJ Williams" / "C.J. Williams") or simply entered twice — which
            -- would otherwise print the pick twice and double-count that
            -- program. The most complete record wins, deterministically.
            SELECT DISTINCT ON (p.draft_round, p.draft_pick)
                   p.id, p.first_name, p.last_name, p.position, p.headshot,
                   p.team, t.logo_dark, t.color, t.slug,
                   p.nfl_team, p.nfl_team_logo,
                   p.draft_round, p.draft_pick, o.base + p.draft_pick AS overall
              FROM players p
              JOIN offsets o ON o.draft_round = p.draft_round
              LEFT JOIN teams t ON t.name = p.team
             WHERE p.draft_year = %s AND p.draft_round IS NOT NULL AND p.draft_pick IS NOT NULL
             ORDER BY p.draft_round, p.draft_pick,
                      (p.headshot IS NOT NULL) DESC, (t.logo_dark IS NOT NULL) DESC, p.id
        """, (year, year))
        rows = cursor.fetchall()
    finally:
        release_db(conn)

    rounds, by_school = [], {}
    for (pid, fn, ln, pos, shot, college, clogo, ccolor, cslug,
         nfl, nfl_logo, rnd, pick, overall) in rows:
        # Guard the inline colour the photo tiles use — a malformed value
        # would otherwise emit broken CSS on every affected pick.
        color = ccolor if (ccolor and ccolor[0] == '#' and len(ccolor) == 7) else '#2b3a55'
        row = {
            'id': pid, 'name': f'{fn or ""} {ln or ""}'.strip(), 'pos': pos,
            'headshot': shot,   # the source; pages draw it from the round's sprite
            'college': college, 'college_logo': clogo, 'college_slug': cslug,
            'college_color': color, 'dark': landscape._dark(color),
            # ESPN's light-ground NFL marks (navy Giants, Titans) vanish on
            # this black; the 500-dark set carries a light outline. ESPN's edge
            # now and then 404s one, so the templates fall back to the light mark.
            'nfl': nfl, 'nfl_logo': (nfl_logo or '').replace('/nfl/500/', '/nfl/500-dark/') or None,
            'round': rnd, 'pick': pick, 'overall': overall,
        }
        if not rounds or rounds[-1]['round'] != rnd:
            rounds.append({'round': rnd, 'picks': []})
        rounds[-1]['picks'].append(row)
        if college:
            sch = by_school.setdefault(college, {'name': college, 'logo': clogo, 'slug': cslug,
                                                 'color': color, 'dark': row['dark'], 'n': 0, 'r1': 0})
            sch['n'] += 1
            sch['r1'] += rnd == 1
    for rd in rounds:
        rd['sprite'] = _draft_sprite_url(year, rd)

    # The college angle is the point of this page — an NFL draft board
    # anywhere else leads with the teams doing the picking.
    schools = sorted(by_school.values(), key=lambda s: (-s['n'], s['name']))
    return {'rounds': rounds, 'schools': schools[:12], 'school_count': len(by_school),
            'total': sum(len(r['picks']) for r in rounds)}


# ── Draft headshot sprites ───────────────────────────────────────────────────
# A round is 32-40 faces. As separate images each one was an R2 fetch plus a
# resize on a cold worker — the last face of a 2023 page arrived after ~5.6s —
# and 32-40 requests even when warm. Instead every round's faces are one WebP
# strip, one request, built once ever: the bytes are kept in Postgres
# (img_store), so a fresh worker reads ~150KB rather than rebuilding. The hash
# in the URL is of the source photo URLs, which carry a content hash, so a
# changed photo means a new strip rather than a stale one.
_SPRITE_CELL = (168, 122)   # 2x the largest tile (84x61); all tiles share the cutouts' ~1.37 aspect
_sprite_guard = _threading.Lock()
_sprite_locks = {}


def _draft_sprite_hash(rd):
    import hashlib
    return hashlib.sha1('|'.join(p['headshot'] or '' for p in rd['picks']).encode()).hexdigest()[:12]


def _draft_sprite_url(year, rd):
    if not any(p['headshot'] for p in rd['picks']):
        return None
    return f"/img/draft/{year}-{rd['round']}-{_draft_sprite_hash(rd)}.webp"


def _img_store_get(key):
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('SELECT body FROM img_store WHERE key = %s', (key,))
        row = cur.fetchone()
        return bytes(row[0]) if row else None
    except Exception:
        conn.rollback()     # no table yet, or a dropped connection: build instead
        return None
    finally:
        release_db(conn)


# img_store holds only the draft strips (~70 rows, ~9 MB). Share cards used to
# be kept here too, one per distinct comparison drawn: 60,586 of them reached
# 14 GB, filled the database's 15 GB disk and took the site down (2026-11-21).
# The cap makes any future misuse fail closed: past it, nothing more is
# stored and the image is simply rebuilt on its next request.
IMG_STORE_CAP = 64 * 1024 * 1024


def _img_store_put(key, body):
    # ponytail: superseded strips (a re-shot photo) are never deleted; ~150KB a
    # round, and the cap above bounds the table regardless.
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('CREATE TABLE IF NOT EXISTS img_store ('
                    'key TEXT PRIMARY KEY, body BYTEA NOT NULL, created_at TIMESTAMPTZ DEFAULT now())')
        cur.execute("SELECT pg_total_relation_size('img_store')")
        if cur.fetchone()[0] + len(body) > IMG_STORE_CAP:
            print(f'img_store is at its {IMG_STORE_CAP >> 20} MB cap; not storing {key}', flush=True)
            return
        cur.execute('INSERT INTO img_store (key, body) VALUES (%s, %s) '
                    'ON CONFLICT (key) DO UPDATE SET body = EXCLUDED.body, created_at = now()', (key, body))
        conn.commit()
    except Exception:
        conn.rollback()
    finally:
        release_db(conn)


def _build_draft_sprite(rd):
    """(webp bytes, complete) — one cell per pick, transparent where a pick
    has no photo. Cells are filled top-anchored, as every tile shows them."""
    from PIL import Image, ImageOps
    from concurrent.futures import ThreadPoolExecutor
    w, h = _SPRITE_CELL
    picks = rd['picks']

    def fetch(url):
        if not url:
            return b''
        for _ in range(2):   # R2 throttles bursts; one retry clears most misses
            try:
                r = req.get(url, timeout=8)
                if r.status_code == 200:
                    return r.content
            except Exception:
                pass
        return None

    with ThreadPoolExecutor(max_workers=16) as ex:
        blobs = list(ex.map(fetch, [p['headshot'] for p in picks]))
    strip = Image.new('RGBA', (w * len(picks), h), (0, 0, 0, 0))
    complete = True
    for i, blob in enumerate(blobs):
        if blob is None:
            complete = False     # a failed fetch: blank for now, don't keep the strip
            continue
        if blob == b'':
            continue
        try:
            im = Image.open(io.BytesIO(blob)).convert('RGBA')
            strip.paste(ImageOps.fit(im, (w, h), Image.LANCZOS, centering=(0.5, 0)), (i * w, 0))
        except Exception:
            pass                 # an undecodable file (one 2017 PNG in R2 is) stays blank for good
    buf = io.BytesIO()
    strip.save(buf, 'WEBP', quality=80, method=4)
    return buf.getvalue(), complete


def _draft_sprite_bytes(year, rd):
    key = f"draft-sprite/{year}/{rd['round']}/{_draft_sprite_hash(rd)}"
    body = img_cache.get(key)
    if body:
        return body
    # One build per strip, however many requests arrive while it runs.
    with _sprite_guard:
        lock = _sprite_locks.setdefault(key, _threading.Lock())
    with lock:
        body = img_cache.get(key)
        if body:
            return body
        body = _img_store_get(key)
        timeout = 604800
        if not body:
            body, complete = _build_draft_sprite(rd)
            if complete:
                _img_store_put(key, body)
            else:
                timeout = 600    # try the missing faces again soon
        img_cache.set(key, body, timeout=timeout)
    return body


@app.route('/img/draft/<int:year>-<int:rnd>-<h>.webp')
def draft_sprite(year, rnd, h):
    rd = None
    if year in _draft_years():
        rd = next((r for r in _draft_class(year)['rounds'] if r['round'] == rnd), None)
    if rd is None or not rd['sprite']:
        return '', 404
    if h != _draft_sprite_hash(rd):
        return redirect(rd['sprite'])    # a page cached before a photo changed
    return Response(_draft_sprite_bytes(year, rd), content_type='image/webp', headers={
        'Cache-Control': 'public, max-age=31536000, immutable'})


@app.route('/draft')
@app.route('/draft/<int:year>')
@cache.cached(timeout=21600, query_string=True)
def draft(year=None):
    """Every pick of a draft class, in order (see _draft_class)."""
    years = _draft_years()
    if not years:
        return render_template('draft.html', years=[], year=None, rounds=[],
                               r1=[], r1_sprite=None, later=[], active=None,
                               schools=[], total=0, school_count=0)
    year = year if year in years else years[0]
    cls = _draft_class(year)
    rounds = cls['rounds']

    # ?round=<n> returns one round's markup for the page to fetch; ?open=<n>
    # renders that round inline instead, which is where the tab's link goes
    # when there is no JavaScript.
    want = request.args.get('round', type=int)
    if want is not None:
        rd = next((r for r in rounds if r['round'] == want), None)
        if rd is not None:
            return render_template('_draft_round.html', rd=rd)

    # Round 1 is a grid of cards; the rest are a tabbed list with one round
    # rendered and the others fetched when asked for.
    first = rounds[0] if rounds and rounds[0]['round'] == 1 else None
    later = rounds[1:] if first else rounds
    opened = request.args.get('open', type=int)
    active = next((r for r in later if r['round'] == opened), later[0] if later else None)

    return render_template('draft.html', years=years, year=year, rounds=rounds,
                           r1=first['picks'] if first else [], r1_sprite=first and first['sprite'],
                           later=later, active=active, schools=cls['schools'],
                           total=cls['total'], school_count=cls['school_count'])


@app.route('/transfers')
@cache.cached(timeout=21600, query_string=True)
def transfers():
    conn = get_db()
    try:
        cursor = conn.cursor()

        cursor.execute('SELECT DISTINCT year FROM transfers ORDER BY year DESC')
        years = [r[0] for r in cursor.fetchall()] or [CURRENT_SEASON]
        try:
            year = int(request.args.get('year', years[0]))
        except (TypeError, ValueError):
            year = years[0]
        if year not in years:
            year = years[0]
        derived = year < 2021   # pre-portal era rows come from roster diffs

        pos_filter  = request.args.get('pos', '')
        conf_filter = request.args.get('conf', '')
        status      = request.args.get('status', '')
        if status not in TRANSFER_STATUS:
            status = ''
        q           = request.args.get('q', '').strip()
        sort        = request.args.get('sort', '')
        if sort not in TRANSFER_SORTS:
            sort = 'name' if derived else 'rating'
        elif derived and sort in ('rating', 'date'):
            sort = 'name'
        try:
            page = max(1, int(request.args.get('page', 1)))
        except (TypeError, ValueError):
            page = 1
        per_page = 50

        where, params = ['t.year = %s'], [year]
        if pos_filter:
            where.append('t.position = %s')
            params.append(pos_filter)
        if conf_filter:
            where.append('t_dest.conference = %s')
            params.append(conf_filter)
        if q:
            where.append("(t.first_name || ' ' || t.last_name) ILIKE %s")
            params.append(f'%{q}%')
        if status:
            where.append(TRANSFER_STATUS[status])
        where_sql = 'WHERE ' + ' AND '.join(where)

        cursor.execute(f'''
            SELECT COUNT(*) FROM transfers t
            LEFT JOIN teams t_dest ON t_dest.name = t.destination
            {where_sql}
        ''', params)
        total_count = cursor.fetchone()[0]
        total_pages = max(1, (total_count + per_page - 1) // per_page)
        page = min(page, total_pages)

        cursor.execute(f'''
            SELECT t.first_name, t.last_name, t.position, t.origin, t.destination,
                   t.transfer_date, t.rating, t.stars, t.eligibility,
                   t.player_id, p.headshot,
                   t_dest.logo_dark, t_orig.logo_dark
            FROM transfers t
            LEFT JOIN players p ON p.id = t.player_id
            LEFT JOIN teams t_dest ON t_dest.name = t.destination
            LEFT JOIN teams t_orig ON t_orig.name = t.origin
            {where_sql}
            ORDER BY {TRANSFER_SORTS[sort]}
            LIMIT %s OFFSET %s
        ''', params + [per_page, (page - 1) * per_page])
        def _fmt_date(iso):
            try:
                return datetime.datetime.strptime(iso[:10], '%Y-%m-%d').strftime('%b %d').replace(' 0', ' ')
            except (TypeError, ValueError):
                return None
        portal = [{
            'name': f"{r[0] or ''} {r[1] or ''}".strip(), 'pos': r[2],
            'origin': r[3], 'destination': r[4], 'date': _fmt_date(r[5]), 'rating': r[6],
            'stars': r[7], 'eligibility': r[8], 'player_id': r[9],
            # The original; shrink_images swaps in the 200px R2 copy (a page of
            # 50 rows once pulled ~14MB of headshots to paint 36px circles).
            'headshot': r[10],
            'dest_logo': r[11], 'orig_logo': r[12],
            'initials': f"{(r[0] or '?')[0]}{(r[1] or ' ')[0]}".strip(),
        } for r in cursor.fetchall()]

        cursor.execute('''
            SELECT COUNT(*),
                   COUNT(*) FILTER (WHERE destination IS NOT NULL AND destination != ''),
                   COUNT(*) FILTER (WHERE rating IS NOT NULL),
                   COUNT(*) FILTER (WHERE eligibility = 'Withdrawn')
            FROM transfers WHERE year = %s
        ''', (year,))
        year_total, committed_count, rated_count, withdrawn_count = cursor.fetchone()

        # Every class's size, for the year rail's bars.
        cursor.execute('SELECT year, COUNT(*) FROM transfers GROUP BY 1 ORDER BY 1')
        year_sizes = dict(cursor.fetchall())

        # When the class moved: entries per week. Portal-era classes only —
        # the reconstructed pre-2021 rows carry no entry date.
        cursor.execute('''
            SELECT date_trunc('week', transfer_date::timestamp)::date, COUNT(*)
            FROM transfers WHERE year = %s AND transfer_date IS NOT NULL
            GROUP BY 1 ORDER BY 1
        ''', (year,))
        window = landscape.portal_weeks(cursor.fetchall(), year, year_total)

        # The biggest moves: the highest-rated players in the class.
        cursor.execute('''
            SELECT t.first_name, t.last_name, t.position, t.origin, t.destination,
                   t.transfer_date, t.rating, t.stars, t.eligibility, t.player_id,
                   p.headshot, td.logo_dark, tor.logo_dark, td.color
            FROM transfers t
            LEFT JOIN players p ON p.id = t.player_id
            LEFT JOIN teams td ON td.name = t.destination
            LEFT JOIN teams tor ON tor.name = t.origin
            WHERE t.year = %s AND t.rating IS NOT NULL
            ORDER BY t.rating DESC, t.stars DESC NULLS LAST, t.last_name LIMIT 8
        ''', (year,))
        moves = [{
            'name': f"{r[0] or ''} {r[1] or ''}".strip(), 'pos': r[2], 'origin': r[3],
            'destination': r[4], 'date': _fmt_date(r[5]), 'rating': r[6], 'stars': r[7] or 0,
            'withdrew': r[8] == 'Withdrawn', 'player_id': r[9],
            'headshot': r[10],
            'dest_logo': r[11], 'orig_logo': r[12], 'color': r[13] or '#1c9cf0',
            'initials': f"{(r[0] or '?')[0]}{(r[1] or ' ')[0]}".strip(),
        } for r in cursor.fetchall()]

        # Who reloaded: 4-star+ transfers added and lost per team. Counting
        # every transfer would rank volume, not quality; classes without star
        # data (pre-portal) fall back to plain counts and say so.
        by_stars = bool(rated_count)
        hit = "COALESCE(stars, 0) >= 4" if by_stars else "TRUE"
        cursor.execute(f'''
            WITH i AS (SELECT destination AS team, COUNT(*) FILTER (WHERE {hit}) AS n
                       FROM transfers WHERE year = %s AND destination IS NOT NULL GROUP BY 1),
                 o AS (SELECT origin AS team, COUNT(*) FILTER (WHERE {hit}) AS n
                       FROM transfers WHERE year = %s AND origin IS NOT NULL GROUP BY 1)
            SELECT tm.name, tm.logo_dark, COALESCE(i.n, 0), COALESCE(o.n, 0)
            FROM i FULL JOIN o ON o.team = i.team
            JOIN teams tm ON tm.name = COALESCE(i.team, o.team)
            ORDER BY COALESCE(i.n, 0) DESC, COALESCE(i.n, 0) - COALESCE(o.n, 0) DESC, tm.name
            LIMIT 12
        ''', (year, year))
        ledger = [{'team': r[0], 'logo': r[1], 'in': r[2], 'out': r[3], 'net': r[2] - r[3]}
                  for r in cursor.fetchall() if r[2] or r[3]]

        cursor.execute('''SELECT position, COUNT(*) FROM transfers
                          WHERE year = %s AND position IS NOT NULL
                          GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 12''', (year,))
        pos_mix = cursor.fetchall()

        cursor.execute('SELECT DISTINCT conference FROM teams WHERE conference IS NOT NULL ORDER BY conference')
        conferences = [r[0] for r in cursor.fetchall()]
        cursor.execute('SELECT DISTINCT position FROM transfers WHERE year = %s AND position IS NOT NULL ORDER BY position', (year,))
        positions = [r[0] for r in cursor.fetchall()]
    finally:
        release_db(conn)

    return render_template('transfers.html', portal=portal, year=year, years=years,
                           derived=derived, conferences=conferences, positions=positions,
                           pos_filter=pos_filter, conf_filter=conf_filter, q=q, sort=sort,
                           year_total=year_total,
                           committed_count=committed_count, rated_count=rated_count,
                           withdrawn_count=withdrawn_count, year_sizes=year_sizes,
                           window=window, moves=moves, ledger=ledger, by_stars=by_stars,
                           pos_mix=pos_mix, status=status,
                           page=page, total_pages=total_pages, total_count=total_count,
                           per_page=per_page)


# ── Rivalries ───────────────────────────────────────────────────────────────
# Every number on these two pages is derived from the `games` table, which
# starts at 2016. The `rivalries` table is a hand-curated list of
# (team1, team2, name) and carries no historical record of its own, so there is
# no all-time series here to show — the pages used to claim one anyway
# ("All-Time Series", "Full historical record"), which turned a 130-year series
# into a handful of games under a label that said otherwise. Everything is now
# scoped and labelled to the window the data actually covers.

def _rivalry_series(games, ta, tb):
    """Head-to-head summary for one pair, from its meetings ordered newest first.

    Ties are counted rather than assumed away: college football has not had one
    since overtime arrived in 1996, but a row with NULL points would otherwise
    land silently in somebody's win column."""
    def winner_of(g):
        hp, ap = g['home_pts'], g['away_pts']
        if hp is None or ap is None or hp == ap:
            return None
        return g['home_team'] if hp > ap else g['away_team']

    a_wins = sum(1 for g in games if winner_of(g) == ta)
    b_wins = sum(1 for g in games if winner_of(g) == tb)
    ties = sum(1 for g in games if winner_of(g) is None
               and g['home_pts'] is not None and g['away_pts'] is not None)
    played = a_wins + b_wins + ties

    # Current streak: how far the same winner runs from the most recent meeting
    # before it changes. Anything under two in a row is not a streak.
    streak_team, streak = None, 0
    for g in games:
        w = winner_of(g)
        if w is None or (streak_team is not None and w != streak_team):
            break
        streak_team, streak = w, streak + 1

    return {
        'meetings': played,
        'a_wins': a_wins,
        'b_wins': b_wins,
        'ties': ties,
        # Share of the bar team A owns. A pair with no completed meeting in the
        # window gets 50/50, and the template renders that bar as neutral.
        'a_share': round(100 * a_wins / played, 1) if played else 50.0,
        'leader': ta if a_wins > b_wins else (tb if b_wins > a_wins else None),
        'streak_team': streak_team if streak >= 2 else None,
        'streak': streak if streak >= 2 else 0,
    }


@app.route('/rivalries')
@cache.cached(timeout=3600)  # the pairings are static; this week's games and forecasts are not
def rivalries_page():
    conn = get_db()
    try:
        cursor = conn.cursor()

        cursor.execute('''
            SELECT DISTINCT
                CASE WHEN r.team1 < r.team2 THEN r.team1 ELSE r.team2 END as ta,
                CASE WHEN r.team1 < r.team2 THEN r.team2 ELSE r.team1 END as tb,
                r.rivalry_name,
                CASE WHEN r.team1 < r.team2 THEN t1.logo_dark ELSE t2.logo_dark END,
                CASE WHEN r.team1 < r.team2 THEN t2.logo_dark ELSE t1.logo_dark END,
                CASE WHEN r.team1 < r.team2 THEN t1.color ELSE t2.color END,
                CASE WHEN r.team1 < r.team2 THEN t2.color ELSE t1.color END,
                CASE WHEN r.team1 < r.team2 THEN t1.conference ELSE t2.conference END,
                CASE WHEN r.team1 < r.team2 THEN t2.conference ELSE t1.conference END
            FROM rivalries r
            LEFT JOIN teams t1 ON t1.name = r.team1
            LEFT JOIN teams t2 ON t2.name = r.team2
            WHERE r.team1 < r.team2 AND r.rivalry_name != ''
            ORDER BY r.rivalry_name
        ''')
        rivalry_list = cursor.fetchall()

        # EVERY meeting for every pair in one query, aggregated in Python. This
        # used to be a DISTINCT ON that fetched only the most recent game; the
        # series record needs the whole set anyway, and ~130 pairs x a handful
        # of meetings is a couple of thousand rows — one round trip either way.
        pairs = tuple((r[0], r[1]) for r in rivalry_list)
        by_pair = defaultdict(list)
        if pairs:
            cursor.execute('''
                SELECT g.id, g.home_team, g.away_team, g.home_points, g.away_points,
                       g.week, g.season, g.season_type, g.notes, g.start_date,
                       t1.logo_dark, t2.logo_dark
                FROM games g
                LEFT JOIN teams t1 ON t1.name = g.home_team
                LEFT JOIN teams t2 ON t2.name = g.away_team
                WHERE g.completed = 1
                  AND (LEAST(g.home_team, g.away_team), GREATEST(g.home_team, g.away_team)) IN %s
                ORDER BY g.start_date DESC NULLS LAST
            ''', (pairs,))
            for row in cursor.fetchall():
                by_pair[(min(row[1], row[2]), max(row[1], row[2]))].append({
                    'id': row[0], 'home_team': row[1], 'away_team': row[2],
                    'home_pts': row[3], 'away_pts': row[4], 'week': row[5],
                    'season': row[6], 'season_type': row[7], 'notes': row[8],
                    'date': row[9][:10] if row[9] else '',
                    'home_logo': row[10], 'away_logo': row[11],
                })

        rivalry_data = []
        for r in rivalry_list:
            ta, tb = r[0], r[1]
            games = by_pair.get((ta, tb), [])
            series = _rivalry_series(games, ta, tb)
            ca, cb = team_hex(r[5], '#1c9cf0'), team_hex(r[6], '#8a8f98')
            la, lb = hero_pair(ca, cb)
            rivalry_data.append({
                'ta': ta, 'tb': tb, 'name': r[2],
                'logo_a': r[3], 'logo_b': r[4],
                'color_a': ca, 'color_b': cb, 'lift_a': la, 'lift_b': lb,
                'conf_a': r[7], 'conf_b': r[8],
                'series': series,
                'last_game': games[0] if games else None,
                'next': None, 'next_ts': None,
            })

        # Conferences present, for the filter. Both sides count: a cross-league
        # rivalry (Notre Dame, the service academies) should surface under
        # either program's conference rather than only the alphabetically-first.
        confs = sorted({c for r in rivalry_data for c in (r['conf_a'], r['conf_b'])
                        if c and c not in FCS_CONFS})

        # This season's rivalry games still to play, plus all of the current
        # slate week, finished ones included, so a Tuesday game stays on the
        # strip after it ends. A game left uncompleted days after its kickoff
        # (cancelled, never scored) is not "still to play".
        season = forward_season()
        week, stype = current_slate_week(cursor, season)
        sched = []
        if pairs:
            cursor.execute('''
                SELECT g.id, g.home_team, g.away_team, g.home_points, g.away_points, g.completed,
                       g.week, g.season_type, g.start_date, g.start_time_tbd, g.neutral_site, p.home_prob
                FROM games g LEFT JOIN game_predictions p ON p.game_id = g.id
                WHERE g.season = %s
                  AND (LEAST(g.home_team, g.away_team), GREATEST(g.home_team, g.away_team)) IN %s
                  AND ((g.completed = 0 AND g.start_date >= to_char(now() - interval '2 days', 'YYYY-MM-DD'))
                       OR (g.week = %s AND g.season_type = %s))
                ORDER BY g.start_date NULLS LAST
            ''', (season, pairs, week, stype))
            sched = cursor.fetchall()
        teams = list({t for row in sched for t in (row[1], row[2])})
        rec, abbr = {}, {}
        if teams:
            rec = _season_records(cursor, season, teams)
            cursor.execute('SELECT name, abbreviation FROM teams WHERE name = ANY(%s)', (teams,))
            abbr = dict(cursor.fetchall())
        is_post = 'POST' in str(stype).upper()
        ap = ap_asof(get_rank_week_map(cursor, season), week, is_post)
    finally:
        release_db(conn)

    seasons = get_available_seasons()
    window_start = min(seasons)
    info = {(r['ta'], r['tb']): r for r in rivalry_data}
    upcoming, this_week = 0, []
    for gid, home, away, hp, apts, done, wk, st, sd, tbd, neutral, prob in sched:
        r = info.get((min(home, away), max(home, away)))
        if not r:
            continue
        if not done:
            upcoming += 1
            if not r['next']:
                et = kickoff_et(sd)
                r['next'], r['next_ts'] = format_kickoff(sd, tbd)[0], int(et.timestamp()) if et else 0
        if wk == week and st == stype:
            date_str, time_str = format_kickoff(sd, tbd)
            state = 'final' if done else 'live' if hp is not None and apts is not None else 'pre'
            pct = round(prob * 100) if prob is not None and state == 'pre' else None
            side = {r['ta']: 'a', r['tb']: 'b'}
            sides = []
            for t, pts, p in ((away, apts, None if pct is None else 100 - pct), (home, hp, pct)):
                other = hp if t == away else apts
                val = (f'{p}%' if p is not None else '') if state == 'pre' else pts
                dim = (p is not None and p < 50) if state == 'pre' else (pts is not None and other is not None and pts < other)
                sides.append({'team': t, 'logo': r['logo_' + side[t]], 'rank': ap.get(t), 'rec': rec.get(t, ''),
                              'val': val, 'dim': dim, 'pct': p})
            when = f"{date_str} · {time_str.replace(' ET', '')}"
            this_week.append({
                'id': gid, 'name': r['name'], 'sides': sides, 'state': state, 'when': when,
                'away_color': r['lift_' + side[away]], 'home_color': r['lift_' + side[home]],
                'where': 'Neutral site' if neutral else f"at {abbr.get(home) or home}",
                'series': rivalry.series_line(r['series'], r['ta'], r['tb'], window_start),
                'aria': f"{r['name']}: {away} at {home}, " + (
                    f'{when} ET.' + (f" Savant Forecast {away if pct < 50 else home} {max(pct, 100 - pct)} percent."
                                     if pct is not None else '') if state == 'pre'
                    else f"{'final' if done else 'live'}, {away} {apts}, {home} {hp}."),
            })

    return render_template('rivalries.html', rivalries=rivalry_data, conferences=confs,
                           this_week=this_week, upcoming=upcoming, season=season,
                           week_label='Postseason' if is_post else f'Week {week}',
                           window_start=window_start, window_end=max(seasons))


@app.route('/rivalry/<team_a>/<team_b>')
@cache.cached(timeout=3600)
def rivalry_history(team_a, team_b):
    conn = get_db()
    try:
        cursor = conn.cursor()

        # Canonical URLs use slugs (/rivalry/michigan/ohio-state), like /team.
        # A segment that is a team's name 301s to its slug, and one that is
        # neither is a 404: matching raw segments against games.home_team used
        # to turn every slug link into a confident "0-0, haven't met since 2016".
        refs = []
        for ref in (team_a, team_b):
            cursor.execute('SELECT name, slug FROM teams WHERE slug = %s OR name = %s '
                           'ORDER BY (slug = %s) DESC LIMIT 1', (ref, ref, ref))
            refs.append(cursor.fetchone())
        if not all(refs):
            missing = team_a if not refs[0] else team_b
            return render_template('404.html', message=f'Team "{missing}" not found.'), 404
        (team_a, slug_a), (team_b, slug_b) = refs
        if request.view_args['team_a'] != slug_a or request.view_args['team_b'] != slug_b:
            return redirect(f'/rivalry/{slug_a}/{slug_b}', code=301)

        cursor.execute('SELECT rivalry_name FROM rivalries WHERE (team1=%s AND team2=%s) '
                       'OR (team1=%s AND team2=%s) LIMIT 1', (team_a, team_b, team_b, team_a))
        row = cursor.fetchone()
        rivalry_name = row[0] if row else f"{team_a} vs {team_b}"

        cursor.execute('''
            SELECT g.id, g.home_team, g.away_team, g.home_points, g.away_points,
                   g.week, g.season, g.season_type, g.notes, g.start_date, g.neutral_site,
                   p.home_prob, p.correct
            FROM games g LEFT JOIN game_predictions p ON p.game_id = g.id
            WHERE ((g.home_team=%s AND g.away_team=%s) OR (g.home_team=%s AND g.away_team=%s))
              AND g.completed=1
            ORDER BY g.start_date DESC NULLS LAST
        ''', (team_a, team_b, team_b, team_a))
        games = [{
            'id': r[0], 'home_team': r[1], 'away_team': r[2],
            'home_pts': r[3], 'away_pts': r[4], 'week': r[5], 'season': r[6],
            'season_type': r[7], 'notes': r[8], 'date': r[9][:10] if r[9] else '',
            'neutral': bool(r[10]), 'home_prob': r[11], 'correct': r[12],
        } for r in cursor.fetchall()]

        cursor.execute('SELECT name, logo_dark, color, conference, abbreviation FROM teams '
                       'WHERE name IN (%s, %s)', (team_a, team_b))
        tinfo = {r[0]: r[1:] for r in cursor.fetchall()}

        # The next meeting, if this season still has one, with its forecast.
        season = forward_season()
        cursor.execute('''
            SELECT g.id, g.home_team, g.away_team, g.week, g.season_type, g.notes, g.start_date,
                   g.start_time_tbd, g.neutral_site, p.home_prob, p.predicted_margin
            FROM games g LEFT JOIN game_predictions p ON p.game_id = g.id
            WHERE g.season = %s AND g.completed = 0
              AND g.start_date >= to_char(now() - interval '2 days', 'YYYY-MM-DD')
              AND ((g.home_team=%s AND g.away_team=%s) OR (g.home_team=%s AND g.away_team=%s))
            ORDER BY g.start_date LIMIT 1
        ''', (season, team_a, team_b, team_b, team_a))
        nrow = cursor.fetchone()

        # This season, side by side: record, polls, Savant.
        rec = _season_records(cursor, season, (team_a, team_b))
        cursor.execute('SELECT team, net_rating, net_ranking, off_ranking, def_ranking FROM savant_ratings '
                       'WHERE season = %s AND team IN (%s, %s)', (season, team_a, team_b))
        sav = {r[0]: r[1:] for r in cursor.fetchall()}
        regular, final = get_ap_week_map(cursor, season)
        ap = final or (regular[max(regular)] if regular else {})
        cursor.execute('SELECT team, rank FROM cfp_rankings WHERE season = %s AND team IN (%s, %s) '
                       'AND week = (SELECT MAX(week) FROM cfp_rankings WHERE season = %s)',
                       (season, team_a, team_b, season))
        cfp = dict(cursor.fetchall())
        rank_poll = team_rank_poll(cursor, season)   # the committee's once it has ranked
    finally:
        release_db(conn)

    series = _rivalry_series(games, team_a, team_b)
    seasons = get_available_seasons()
    window_start = min(seasons)
    ta_info, tb_info = tinfo.get(team_a) or (None,) * 4, tinfo.get(team_b) or (None,) * 4
    abbr = {team_a: ta_info[3] or team_a, team_b: tb_info[3] or team_b}

    for g in games:
        hp, ap_pts = g['home_pts'], g['away_pts']
        g['winner'] = (g['home_team'] if hp > ap_pts else g['away_team']) if (
            hp is not None and ap_pts is not None and hp != ap_pts) else None
        g['margin'] = abs(hp - ap_pts) if hp is not None and ap_pts is not None else None
        g['a_pts'] = hp if g['home_team'] == team_a else ap_pts
        g['b_pts'] = ap_pts if g['home_team'] == team_a else hp
        g['where'] = 'Neutral site' if g['neutral'] else f"at {g['home_team']}"
        g['label'] = (event_name(g['notes'])
                      or ('Postseason' if 'POST' in str(g['season_type']).upper() else f"Week {g['week']}"))
        # The pre-kickoff Savant pick, where one was frozen for this game.
        g['pick'] = None
        if g['home_prob'] is not None:
            fav = g['home_team'] if g['home_prob'] >= 0.5 else g['away_team']
            g['pick'] = {'text': f"Savant had {abbr[fav]} {round(max(g['home_prob'], 1 - g['home_prob']) * 100)}%",
                         'ok': None if g['correct'] is None else bool(g['correct'])}

    nxt = None
    if nrow:
        gid, h, aw, wk, st, notes, sd, tbd, neu, p, m = nrow
        date_str, time_str = format_kickoff(sd, tbd)
        pa = None if p is None else (p if h == team_a else 1 - p)
        nxt = {'id': gid, 'season': season, 'home_team': h, 'away_team': aw, 'neutral': bool(neu),
               'date': date_str, 'time': time_str, 'short': date_str.split(', ')[-1],
               'label': event_name(notes) or ('Postseason' if 'POST' in str(st).upper() else f'Week {wk}'),
               'a_pct': None if pa is None else round(pa * 100),
               'fav': None if pa is None else (team_a if pa >= 0.5 else team_b),
               'margin': None if m is None else abs(m)}
        if nxt['fav']:
            nxt['fav_abbr'] = abbr[nxt['fav']]
            nxt['fav_pct'] = max(nxt['a_pct'], 100 - nxt['a_pct'])

    cols = rivalry.columns(games, team_a, team_b, nxt)
    det = rivalry.detail(games, team_a, team_b, window_start, cols)
    decided = [g for g in games if g['margin'] is not None]
    avg_margin = round(sum(g['margin'] for g in decided) / len(decided), 1) if decided else None
    avg_total = round(sum((g['home_pts'] + g['away_pts']) for g in decided) / len(decided), 1) if decided else None
    biggest = max(decided, key=lambda g: g['margin']) if decided else None
    closest = min(decided, key=lambda g: g['margin']) if decided else None

    # "This season" rows; the better side of each is lit. Rank-like rows are
    # better low, and a missing rank loses to any rank.
    def better(a, b, low=False):
        if a is None and b is None or a == b:
            return None
        if a is None or b is None:
            return 'b' if a is None else 'a'
        return ('a' if a < b else 'b') if low else ('a' if a > b else 'b')

    def wl(r):
        w, _, l = (r or '').partition('-')
        return int(w) / (int(w) + int(l)) if w.isdigit() and l.isdigit() and int(w) + int(l) else None

    season_rows = []
    sa, sb = sav.get(team_a), sav.get(team_b)
    if wl(rec.get(team_a)) is not None or wl(rec.get(team_b)) is not None or sa or sb:
        season_rows.append(('Record', rec.get(team_a) or '—', rec.get(team_b) or '—',
                            better(wl(rec.get(team_a)), wl(rec.get(team_b)))))
        for k, poll in (('CFP ranking', cfp), ('AP poll', ap)):
            if poll.get(team_a) or poll.get(team_b):
                season_rows.append((k, f'No. {poll[team_a]}' if poll.get(team_a) else '—',
                                    f'No. {poll[team_b]}' if poll.get(team_b) else '—',
                                    better(poll.get(team_a), poll.get(team_b), low=True)))
        if sa or sb:
            sa, sb = sa or (None,) * 4, sb or (None,) * 4
            season_rows.append(('Savant Rating', f'{sa[0]:+.1f}' if sa[0] is not None else '—',
                                f'{sb[0]:+.1f}' if sb[0] is not None else '—', better(sa[0], sb[0])))
            for k, i in (('Savant rank', 1), ('Offense', 2), ('Defense', 3)):
                season_rows.append((k, landscape.ordinal(sa[i]) if sa[i] else '—',
                                    landscape.ordinal(sb[i]) if sb[i] else '—', better(sa[i], sb[i], low=True)))

    def side_sub(t):
        # (text, tail): the tail drops on phones, where "5-4 this season"
        # would wrap under one team and not the other.
        r = rec.get(t)
        rk = (cfp if rank_poll == 'CFP' else ap).get(t)
        if rk:
            return (f'No. {rk} {rank_poll} · {r}' if r else f'No. {rk} {rank_poll}', '')
        return (r, ' this season') if r else ((tinfo.get(t) or (None, None, ''))[2] or '', '')

    ca, cb = team_hex(ta_info[1], '#1c9cf0'), team_hex(tb_info[1], '#8a8f98')
    la, lb = hero_pair(ca, cb)
    conf_a, conf_b = ta_info[2], tb_info[2]
    return render_template('rivalry_history.html',
        team_a=team_a, team_b=team_b, slug_a=slug_a, slug_b=slug_b,
        rivalry_name=rivalry_name, games=games, series=series,
        series_line=rivalry.series_line(series, team_a, team_b, window_start),
        biggest=biggest, closest=closest, avg_margin=avg_margin, avg_total=avg_total,
        cols=cols, det=det, nxt=nxt, abbr=abbr, season=season, season_rows=season_rows,
        conf_label=f'{conf_a} rivalry' if conf_a and conf_a == conf_b else 'Non-conference rivalry',
        sub_a=side_sub(team_a), sub_b=side_sub(team_b),
        ta_logo=ta_info[0], tb_logo=tb_info[0],
        ta_color=ca, tb_color=cb, ta_lift=la, tb_lift=lb,
        window_start=window_start, window_end=max(seasons),
    )


# ───────────────────────────── /compare page ─────────────────────────────
# Reuses _fetch_stats_pool / _fetch_ppa_pool / _qualify_pool / _qual_threshold /
# _rank_pct / QUALIFICATIONS exactly as player_detail() does, so percentiles here
# match the player page's numbers.

COMPARE_PEER_POSITIONS = {
    'QB': ['QB'],
    'RB': ['RB', 'HB', 'FB'],
    'WR': ['WR', 'TE'],
    'TE': ['WR', 'TE'],
    'DL': ['DE', 'DT', 'NT', 'DL', 'EDGE'],
    'LB': ['LB', 'ILB', 'OLB', 'MLB'],
    'DB': ['CB', 'S', 'SS', 'FS', 'SAF', 'DB'],
    'K':  ['PK', 'K'],
    'P':  ['P'],
}
COMPARE_WIDE_DEF_POSITIONS = ['DE', 'DT', 'NT', 'DL', 'EDGE', 'LB', 'ILB', 'OLB', 'MLB']

def _cmp_games_played(cursor, team, cache, season=CURRENT_SEASON):
    """Completed team games in a slot's own season, used as a per-game divisor.
    player_stats has season totals only (no week/game_id column), so an
    individual player's games-played can't be counted directly — team games
    completed is the closest available proxy. Cached by (team, season) so the
    same team in two different seasons stays distinct."""
    key = (team, season)
    if key not in cache:
        cursor.execute('''
            SELECT COUNT(*) FROM games
            WHERE completed=1 AND season=%s AND season_type='SeasonType.REGULAR'
            AND (home_team=%s OR away_team=%s)
        ''', (season, team, team))
        cache[key] = max(cursor.fetchone()[0] or 0, 1)
    return cache[key]

# Each compare slot carries its own season, so values and percentiles come from
# that slot's season pool — a 2021 player is ranked against 2021 peers even when
# compared against a 2023 player. `slots` is an ordered list of dicts with keys
# 'id'/'team'/'season' (players) or 'name'/'season' (teams); pools are dicts
# keyed by season.
def _cmp_row(label, slots, full_pools, qual_pools, stat_key, games_by_slot,
             higher_better=True, per_game=False, decimals=1, suffix='', scale=1):
    values = []
    for idx, s in enumerate(slots):
        pid, yr = s['id'], s['season']
        raw = full_pools.get(yr, {}).get(str(pid), {}).get(stat_key)
        if raw is None:
            values.append({'raw': None, 'display': '—', 'percentile': None})
            continue
        shown = (raw / games_by_slot[idx] if per_game else raw) * scale
        _, pct, _ = _rank_pct(pid, qual_pools.get(yr, {}), stat_key, higher_better)
        # The value carried forward is the one the column PRINTS, not the season
        # total behind it. _cmp_finish_row marks the leader and sizes the bars
        # from this, and on a per-game row the two disagree: a passer with 1,173
        # yards over four games leads on the total while showing 293 a game
        # against someone showing 374. The row said one thing and highlighted
        # the other.
        values.append({'raw': shown, 'display': f'{shown:.{decimals}f}{suffix}',
                       'percentile': pct})
    return {'label': label, 'higher_better': higher_better, 'values': values}

def _cmp_team_proxy_row(cursor, label, slots, column, pct=False):
    """Row sourced from team_stats as a proxy for a player-level stat that
    isn't tracked individually. No percentile — the existing qualification
    system only covers player_stats/player_ppa pools. Each slot reads its own
    (team, season)."""
    valmap = {}
    for team, yr in {(s['team'], s['season']) for s in slots if s.get('team')}:
        cursor.execute(f'SELECT {column} FROM team_stats WHERE season=%s AND team=%s', (yr, team))
        r = cursor.fetchone()
        valmap[(team, yr)] = r[0] if r else None
    values = []
    for s in slots:
        v = valmap.get((s.get('team'), s['season']))
        if v is None:
            values.append({'raw': None, 'display': '—', 'percentile': None})
        else:
            shown = v * 100 if pct else v
            values.append({'raw': v, 'display': f'{shown:.1f}{"%" if pct else ""}', 'percentile': None})
    return {'label': label, 'higher_better': True, 'values': values}

def _cmp_usage_row(cursor, label, slots, column, pct=True):
    valmap = {}
    for s in slots:
        cursor.execute(f'SELECT {column} FROM player_usage WHERE season=%s AND player_id=%s', (s['season'], s['id']))
        r = cursor.fetchone()
        valmap[(s['id'], s['season'])] = r[0] if r else None
    values = []
    for s in slots:
        v = valmap.get((s['id'], s['season']))
        if v is None:
            values.append({'raw': None, 'display': '—', 'percentile': None})
        else:
            shown = v * 100 if pct else v
            values.append({'raw': v, 'display': f'{shown:.1f}{"%" if pct else ""}', 'percentile': None})
    return {'label': label, 'higher_better': True, 'values': values}

def _cmp_finish_row(row):
    """Mark the leader and give every cell a relative bar length.

    Red/blue now belong to the percentile scale (poor -> great), which the
    player and team pages already speak, so the Stats view can no longer use
    those two hues to mean best/worst without a number meaning two things on
    one screen. The leader is marked by weight and an explicit flag instead.

    `share` is the cell's bar length in the Stats view, normalised across the
    entities actually being compared rather than against the FBS field — the
    Percentiles view is the one that carries the field. It floors at 34 so the
    trailing bar is still a bar; the printed number is what carries the value."""
    raws = [v['raw'] for v in row['values'] if v['raw'] is not None]
    if not raws:
        for v in row['values']:
            v['lead'] = False
            v['share'] = None
        return row
    best = max(raws) if row['higher_better'] else min(raws)
    lo, hi = min(raws), max(raws)
    for v in row['values']:
        if v['raw'] is None:
            v['lead'] = False
            v['share'] = None
            continue
        v['lead'] = len(raws) > 1 and v['raw'] == best and lo != hi
        if lo == hi:
            t = 1.0
        else:
            t = (v['raw'] - lo) / (hi - lo)
            if not row['higher_better']:
                t = 1.0 - t
        v['share'] = round(34 + 66 * t)
    return row

def _build_compare_group_rows(cursor, group_name, slots):
    """slots: ordered list of {'id','team','season'} — each carries its own
    season, so pools are fetched per distinct season and every value/percentile
    is drawn from that slot's season."""
    games_cache = {}
    games_by_slot = [_cmp_games_played(cursor, s.get('team', ''), games_cache, s['season']) for s in slots]
    peer = COMPARE_PEER_POSITIONS[group_name]
    seasons = {s['season'] for s in slots}
    rows = []

    # Rows are grouped under a heading the way the reference card groups its
    # metrics — a flat list of fourteen bars reads as one undifferentiated
    # block. `section` travels on the row; the template starts a new heading
    # whenever it changes, so order here is the order on the page.
    def add(section, *built):
        for r in built:
            r['section'] = section
            rows.append(r)

    def full_pools(cat, positions):
        return {yr: _fetch_stats_pool(cursor, cat, positions, yr) for yr in seasons}

    def ppa_pools(positions):
        return {yr: _fetch_ppa_pool(cursor, positions, yr) for yr in seasons}

    def qual_pools(full_by_yr, source_by_yr, qstat, qmin):
        # qmin arrives as a full-season number. Each slot carries its own season,
        # so each gets its own prorated bar — a 2026 slot is not held to a bar
        # that December has not arrived at yet, and a 2021 slot is unaffected.
        return {yr: _qualify_pool(full_by_yr[yr], source_by_yr[yr], qstat,
                                  _prorate(qmin, _season_games_played(yr)))
                for yr in seasons}

    if group_name == 'QB':
        sp = full_pools('passing', peer)
        pass_stat, pass_min = _qual_threshold('QB', 'passing')
        sp_q = qual_pools(sp, sp, pass_stat, pass_min)
        # Where he throws it — the three air-yard bars the player page carries.
        # These come back keyed by an INTEGER passer id (passing_plays.passer_id)
        # while _cmp_row looks up str(pid), so without the cast every lookup
        # misses and all three render as dashes. Values arrive already in
        # percent, so they take a suffix rather than a scale.
        air = {yr: {str(pid): d for pid, d in get_season_passer_metrics(yr).items()}
               for yr in seasons}
        air_q = qual_pools(air, sp, pass_stat, pass_min)
        add('Passing',
            _cmp_row('Comp %',     slots, sp, sp_q, 'PCT', games_by_slot, suffix='%', scale=100),
            _cmp_row('Pass Yds/G', slots, sp, sp_q, 'YDS', games_by_slot, per_game=True),
            _cmp_row('Pass TD/G',  slots, sp, sp_q, 'TD',  games_by_slot, per_game=True),
            _cmp_row('INT/G',      slots, sp, sp_q, 'INT', games_by_slot, per_game=True, higher_better=False),
            _cmp_row('Yds/Att',    slots, sp, sp_q, 'YPA', games_by_slot),
            _cmp_row('Avg Depth of Target', slots, air, air_q, 'adot', games_by_slot),
            _cmp_row('Air Yards Share',     slots, air, air_q, 'air_share', games_by_slot, suffix='%'),
            _cmp_row('Deep Attempt Rate',   slots, air, air_q, 'deep_pct', games_by_slot, suffix='%'))

        rush_sp = full_pools('rushing', ['QB'])
        rush_stat, rush_min = _qual_threshold('QB', 'rushing')
        rush_sp_q = qual_pools(rush_sp, rush_sp, rush_stat, rush_min)
        add('Rushing',
            _cmp_row('Rush Yds/G', slots, rush_sp, rush_sp_q, 'YDS', games_by_slot, per_game=True))

        pp = ppa_pools(peer)
        ppa_stat, ppa_min = _qual_threshold('QB', 'ppa')
        pp_q = qual_pools(pp, sp_q, ppa_stat, ppa_min)
        # All four EPA readings the player page ranks, not just the passing one.
        add('Efficiency',
            _cmp_row('EPA / Play',      slots, pp, pp_q, 'avg_ppa_all',  games_by_slot, decimals=3),
            _cmp_row('EPA / Pass Play', slots, pp, pp_q, 'avg_ppa_pass', games_by_slot, decimals=3),
            _cmp_row('EPA / Rush Play', slots, pp, pp_q, 'avg_ppa_rush', games_by_slot, decimals=3),
            _cmp_row('Total EPA',       slots, pp, pp_q, 'total_ppa',    games_by_slot, decimals=1))

    elif group_name == 'RB':
        sp = full_pools('rushing', peer)
        rush_stat, rush_min = _qual_threshold('RB', 'rushing')
        sp_q = qual_pools(sp, sp, rush_stat, rush_min)
        # Enriched rushing, the same bars the player page shows. Keyed on the
        # TEXT player id, which is the shape _cmp_row reads. A back under the
        # measured-carry floor has None for each and drops out of the bar
        # rather than ranking on a handful of runs.
        rush_adv = {yr: get_season_rusher_metrics(yr) for yr in seasons}
        rush_adv_q = {yr: {pid: d for pid, d in rush_adv[yr].items()
                           if (d.get('rush_att') or 0) >= MIN_RUSH_ATTEMPTS}
                      for yr in seasons}
        add('Rushing',
            _cmp_row('Yds/Carry',      slots, sp, sp_q, 'YPC', games_by_slot),
            _cmp_row('Success Rate',   slots, rush_adv, rush_adv_q, 'sr', games_by_slot, suffix='%'),
            _cmp_row('Line Yards',     slots, rush_adv, rush_adv_q, 'line_yds', games_by_slot),
            _cmp_row('Second-Level',   slots, rush_adv, rush_adv_q, 'sec_yds', games_by_slot),
            _cmp_row('Open-Field',     slots, rush_adv, rush_adv_q, 'open_yds', games_by_slot),
            _cmp_row('Explosiveness',  slots, rush_adv, rush_adv_q, 'expl', games_by_slot, decimals=2),
            _cmp_row('Stuffed Rate',   slots, rush_adv, rush_adv_q, 'stuff', games_by_slot,
                     suffix='%', higher_better=False))

        pp = ppa_pools(peer)
        ppa_stat, ppa_min = _qual_threshold('RB', 'ppa')
        pp_q = qual_pools(pp, sp_q, ppa_stat, ppa_min)
        # EPA / Play rather than EPA / Rush, matching the player page: one EPA
        # reading, not two. The team success-rate proxy is gone — it stood in
        # for a player-level number that now exists above.
        add('Efficiency',
            _cmp_row('EPA / Play', slots, pp, pp_q, 'avg_ppa_all', games_by_slot, decimals=3))

        # The one reading of a back's work in the passing game, which is why the
        # player page keeps it. Gated on the rushing qualification like every
        # other RB bar, so the pool is the same set of backs throughout.
        rec_sp = full_pools('receiving', peer)
        rec_q = qual_pools(rec_sp, sp, rush_stat, rush_min)
        add('Receiving',
            _cmp_row('Rec Yds', slots, rec_sp, rec_q, 'YDS', games_by_slot, decimals=0))

        add('Usage',
            _cmp_usage_row(cursor, 'Usage Rate', slots, 'overall', pct=True),
            _cmp_usage_row(cursor, 'Rush Usage', slots, 'rush', pct=True))

    elif group_name in ('WR', 'TE'):
        sp = full_pools('receiving', peer)
        rec_stat, rec_min = _qual_threshold(group_name, 'receiving')
        sp_q = qual_pools(sp, sp, rec_stat, rec_min)
        add('Receiving',
            _cmp_row('Rec/G',     slots, sp, sp_q, 'REC', games_by_slot, per_game=True),
            _cmp_row('Rec Yds/G', slots, sp, sp_q, 'YDS', games_by_slot, per_game=True),
            _cmp_row('Rec TD/G',  slots, sp, sp_q, 'TD',  games_by_slot, per_game=True),
            _cmp_row('Yds/Rec',   slots, sp, sp_q, 'YPR', games_by_slot))

        pp = ppa_pools(peer)
        ppa_stat, ppa_min = _qual_threshold(group_name, 'ppa')
        pp_q = qual_pools(pp, sp_q, ppa_stat, ppa_min)
        add('Efficiency',
            _cmp_row('EPA / Play', slots, pp, pp_q, 'avg_ppa_all', games_by_slot, decimals=3))

    elif group_name in ('DL', 'LB'):
        sp_wide = full_pools('defensive', COMPARE_WIDE_DEF_POSITIONS)
        sp_narrow = full_pools('defensive', peer)
        def_stat, def_min = _qual_threshold(group_name, 'defensive')
        sp_wide_q = qual_pools(sp_wide, sp_wide, def_stat, def_min)
        sp_narrow_q = qual_pools(sp_narrow, sp_narrow, def_stat, def_min)
        add('Defense',
            _cmp_row('Tackles/G', slots, sp_wide, sp_wide_q, 'TOT',   games_by_slot, per_game=True),
            _cmp_row('Sacks/G',   slots, sp_wide, sp_wide_q, 'SACKS', games_by_slot, per_game=True),
            _cmp_row('TFL/G',     slots, sp_narrow, sp_narrow_q, 'TFL', games_by_slot, per_game=True),
            _cmp_row('PBU/G',     slots, sp_narrow, sp_narrow_q, 'PD',  games_by_slot, per_game=True),
            _cmp_row('QB Hurries/G', slots, sp_wide, sp_wide_q, 'QB HUR', games_by_slot, per_game=True))
        # No EPA/Play row here — player_ppa only covers offensive skill positions
        # (QB/RB/FB/TE/WR) in this dataset, so it would always be empty for DL/LB.

    elif group_name == 'DB':
        sp = full_pools('defensive', peer)
        def_stat, def_min = _qual_threshold('DB', 'defensive')
        sp_q = qual_pools(sp, sp, def_stat, def_min)
        add('Defense',
            _cmp_row('Tackles/G', slots, sp, sp_q, 'TOT',   games_by_slot, per_game=True),
            _cmp_row('Sacks/G',   slots, sp, sp_q, 'SACKS', games_by_slot, per_game=True),
            _cmp_row('TFL/G',     slots, sp, sp_q, 'TFL',   games_by_slot, per_game=True),
            _cmp_row('PBU/G',     slots, sp, sp_q, 'PD',    games_by_slot, per_game=True))
        # No EPA/Play row — player_ppa has no DB rows in this dataset either.

    for row in rows:
        _cmp_finish_row(row)
    return rows

# The team page ranks a team on every one of these; this page used to show
# seven of them. Same metrics, same direction, so a percentile means the same
# thing whichever page you read it on. Defence is "lower is better" throughout
# except stuff rate, which is the one defensive number a team wants high.
COMPARE_TEAM_STAT_DEFS = [
    ('Offense', 'Off. EPA / Play',      'off_ppa',                     True,  3, ''),
    ('Offense', 'Rush EPA / Play',      'off_rushing_plays_ppa',       True,  3, ''),
    ('Offense', 'Pass EPA / Play',      'off_passing_plays_ppa',       True,  3, ''),
    ('Offense', 'Off. Success Rate',    'off_success_rate',            True,  1, '%'),
    ('Offense', 'Rush Success Rate',    'off_rushing_success_rate',    True,  1, '%'),
    ('Offense', 'Pass Success Rate',    'off_passing_success_rate',    True,  1, '%'),
    ('Offense', 'Off. Explosiveness',   'off_explosiveness',           True,  2, ''),
    ('Offense', 'Rush Explosiveness',   'off_rushing_explosiveness',   True,  2, ''),
    ('Offense', 'Pass Explosiveness',   'off_passing_explosiveness',   True,  2, ''),
    ('Offense', 'Power Success',        'off_power_success',           True,  1, '%'),
    ('Offense', 'Stuffed Rate',         'off_stuff_rate',              False, 1, '%'),
    ('Offense', 'Line Yards',           'off_line_yards',              True,  2, ''),
    ('Offense', 'Second-Level Yards',   'off_second_level_yards',      True,  2, ''),
    ('Offense', 'Open-Field Yards',     'off_open_field_yards',        True,  2, ''),
    ('Defense', 'Def. EPA / Play',      'def_ppa',                     False, 3, ''),
    ('Defense', 'Rush EPA Allowed',     'def_rushing_plays_ppa',       False, 3, ''),
    ('Defense', 'Pass EPA Allowed',     'def_passing_plays_ppa',       False, 3, ''),
    ('Defense', 'Def. Success Rate',    'def_success_rate',            False, 1, '%'),
    ('Defense', 'Rush Success Allowed', 'def_rushing_success_rate',    False, 1, '%'),
    ('Defense', 'Pass Success Allowed', 'def_passing_success_rate',    False, 1, '%'),
    ('Defense', 'Def. Explosiveness',   'def_explosiveness',           False, 2, ''),
    ('Defense', 'Rush Expl. Allowed',   'def_rushing_explosiveness',   False, 2, ''),
    ('Defense', 'Pass Expl. Allowed',   'def_passing_explosiveness',   False, 2, ''),
    ('Defense', 'Power Success Allowed','def_power_success',           False, 1, '%'),
    ('Defense', 'Stuff Rate',           'def_stuff_rate',              True,  1, '%'),
    ('Defense', 'Line Yards Allowed',   'def_line_yards',              False, 2, ''),
    ('Defense', 'Second-Level Allowed', 'def_second_level_yards',      False, 2, ''),
    ('Defense', 'Open-Field Allowed',   'def_open_field_yards',        False, 2, ''),
]

# Havoc and field position live in team_advanced, not team_stats, which is why
# this page carried none of them. Field position is stored as YARDS TO GO
# (100 - yard line), so for a team's own offence lower is better — fewer yards
# to travel — and for the defence higher is better, meaning opponents start
# further back. Same reading the team page gives them.
COMPARE_TEAM_ADV_DEFS = [
    ('Havoc & Field Position', 'Havoc Rate',        'def_havoc_total',        True,  1, '%'),
    ('Havoc & Field Position', 'Havoc (Front 7)',   'def_havoc_front7',       True,  1, '%'),
    ('Havoc & Field Position', 'Havoc (DBs)',       'def_havoc_db',           True,  1, '%'),
    ('Havoc & Field Position', 'Off. Field Position','off_field_pos_avg_start', False, 1, ''),
    ('Havoc & Field Position', 'Def. Field Position','def_field_pos_avg_start', True,  1, ''),
]


def _pool_pct(values, my_val, higher_better=True):
    """Percentile of `my_val` inside `values`, mid-ranking ties and clamped to
    1-99 — the same arithmetic _rank_pct applies to a player pool, so a
    percentile printed on the team side of this page means what it means on the
    player side. Teams have no qualification bar: every team that played the
    season is in its own season's pool."""
    vals = [v for v in values if v is not None]
    if my_val is None or not vals:
        return None
    n = len(vals)
    if higher_better:
        below = sum(1 for v in vals if v < my_val)
    else:
        below = sum(1 for v in vals if v > my_val)
    equal = sum(1 for v in vals if v == my_val)
    return max(1, min(99, round((below + 0.5 * equal) / n * 100)))

def _build_compare_team_rows(cursor, slots):
    """slots: ordered list of {'name','season'} — each column reads its own
    (team, season), so the same program in two years compares cleanly."""
    pairs = {(s['name'], s['season']) for s in slots}
    ts_by_key, sp_by_key, svr_by_key, ta_by_key = {}, {}, {}, {}
    for team, yr in pairs:
        cursor.execute('SELECT * FROM team_stats WHERE season=%s AND team=%s', (yr, team))
        r = cursor.fetchone()
        if r:
            ts_by_key[(team, yr)] = dict(zip([d[0] for d in cursor.description], r))
        cursor.execute('SELECT * FROM team_advanced WHERE season=%s AND team=%s', (yr, team))
        r = cursor.fetchone()
        if r:
            ta_by_key[(team, yr)] = dict(zip([d[0] for d in cursor.description], r))
        cursor.execute('SELECT rating, ranking FROM sp_ratings WHERE season=%s AND team=%s', (yr, team))
        r = cursor.fetchone()
        if r:
            sp_by_key[(team, yr)] = {'rating': r[0], 'ranking': r[1]}
        cursor.execute('''SELECT net_rating, net_ranking, off_rating, off_ranking, def_rating, def_ranking
                          FROM savant_ratings WHERE season=%s AND team=%s''', (yr, team))
        r = cursor.fetchone()
        if r:
            svr_by_key[(team, yr)] = {'net': r[0], 'net_rk': r[1], 'off': r[2], 'off_rk': r[3],
                                      'def': r[4], 'def_rk': r[5]}

    # Season-wide pools so a team number carries its standing in the field, the
    # way every player number on this page already does. Three small queries per
    # distinct season (~140 rows each), and the route is cached for six hours.
    ts_pool, svr_pool, sp_pool, ta_pool = {}, {}, {}, {}
    for yr in {s['season'] for s in slots}:
        cursor.execute('SELECT * FROM team_stats WHERE season=%s', (yr,))
        cols = [d[0] for d in cursor.description]
        fetched = cursor.fetchall()
        ts_pool[yr] = {c: [r[i] for r in fetched] for i, c in enumerate(cols)}
        cursor.execute('SELECT * FROM team_advanced WHERE season=%s', (yr,))
        cols = [d[0] for d in cursor.description]
        fetched = cursor.fetchall()
        ta_pool[yr] = {c: [r[i] for r in fetched] for i, c in enumerate(cols)}
        cursor.execute('SELECT net_rating, off_rating, def_rating FROM savant_ratings WHERE season=%s', (yr,))
        fetched = cursor.fetchall()
        svr_pool[yr] = {'net': [r[0] for r in fetched],
                        'off': [r[1] for r in fetched],
                        'def': [r[2] for r in fetched]}
        cursor.execute('SELECT rating FROM sp_ratings WHERE season=%s', (yr,))
        sp_pool[yr] = [r[0] for r in cursor.fetchall()]

    def _key(s):
        return (s['name'], s['season'])

    def _svr_row(section, label, key, rk_key, higher_better, signed=False):
        values = []
        for s in slots:
            sv = svr_by_key.get(_key(s))
            if sv and sv.get(key) is not None:
                num = f'{sv[key]:+.1f}' if signed else f'{sv[key]:.1f}'
                values.append({'raw': sv[key], 'display': f'{num} (#{sv[rk_key]})',
                               'percentile': _pool_pct(svr_pool[s['season']][key], sv[key], higher_better)})
            else:
                values.append({'raw': None, 'display': '—', 'percentile': None})
        return {'section': section, 'label': label, 'higher_better': higher_better, 'values': values}

    rows = [
        _svr_row('Ratings', 'Net Rating',       'net', 'net_rk', True, signed=True),
        _svr_row('Ratings', 'Offensive Rating', 'off', 'off_rk', True),
        _svr_row('Ratings', 'Defensive Rating', 'def', 'def_rk', False),
    ]

    sp_values = []
    for s in slots:
        sp = sp_by_key.get(_key(s))
        if sp and sp.get('rating') is not None:
            sp_values.append({'raw': sp['rating'], 'display': f"{sp['rating']:.1f} (#{sp['ranking']})",
                              'percentile': _pool_pct(sp_pool[s['season']], sp['rating'], True)})
        else:
            sp_values.append({'raw': None, 'display': '—', 'percentile': None})
    rows.append({'section': 'Ratings', 'label': 'SP+ Rating', 'higher_better': True, 'values': sp_values})

    for defs, by_key, pool in ((COMPARE_TEAM_STAT_DEFS, ts_by_key, ts_pool),
                               (COMPARE_TEAM_ADV_DEFS,  ta_by_key, ta_pool)):
        for section, label, col, higher_better, decimals, suffix in defs:
            values = []
            for s in slots:
                v = by_key.get(_key(s), {}).get(col)
                season_pool = pool.get(s['season'], {}).get(col)
                if v is None or season_pool is None:
                    values.append({'raw': None, 'display': '—', 'percentile': None})
                else:
                    shown = v * 100 if suffix == '%' else v
                    values.append({'raw': v, 'display': f'{shown:.{decimals}f}{suffix}',
                                   'percentile': _pool_pct(season_pool, v, higher_better)})
            rows.append({'section': section, 'label': label,
                         'higher_better': higher_better, 'values': values})

    for row in rows:
        _cmp_finish_row(row)
    return rows


def _img_get(url):
    """(bytes, content-type) for an allowlisted image URL, or None. Not memoized:
    a stored headshot is a ~275KB 600px PNG, and resizing keeps only the small
    copy (_img_variant, in img_cache). Memoizing the originals too — 600 per
    worker, ~165MB — is what pushed two workers past the 512MB instance."""
    try:
        r = req.get(url, timeout=6)
        ctype = r.headers.get('Content-Type', 'image/png')
        if r.status_code != 200 or not ctype.startswith('image/'):
            return None
        return (r.content, ctype)
    except Exception:
        return None


# Full-size passthrough (/img-proxy without ?w=): headshot URLs carry a ?v=
# content hash, so they are safe to hold, but few callers want the original.
@lru_cache(maxsize=32)
def _img_fetch(url):
    return _img_get(url)


# A stored headshot is a ~275KB 600px PNG. The Stat Explorer draws 150 of them
# at about 30 CSS pixels each, so it was pulling ~34MB through this process to
# paint thumbnails — the chart had data in 0.6s and then spent six seconds
# fetching faces. Downscaling here rather than in the bucket keeps one copy of
# each image in R2 and costs one resize per (url, width), because the result is
# memoized: without that this route re-fetched every image from R2 on every
# single page load.
IMG_MAX_WIDTH = 512          # refuse to be used as a general-purpose resizer


def _circle_crop(im, size):
    """A square, circular-masked copy of a portrait headshot.

    Plotly's layout images are rectangles; the scatter marker under them is a
    circle. Drawing a 600x436 photo over a 26px ring therefore spilled the
    shoulders out past the ring on every marker. Masking here rather than in
    the browser means the image that arrives IS a circle, so there is nothing
    left that can overshoot — and there is no SVG clip-path to keep in sync
    with Plotly's internals.

    The square crop is anchored at the TOP, not the centre: these are portraits
    with the head near the top, and a centre crop cuts foreheads off.
    """
    from PIL import Image, ImageDraw
    im = im.convert('RGBA')
    w, h = im.size
    side = min(w, h)
    left = (w - side) // 2
    im = im.crop((left, 0, left + side, side))
    im = im.resize((size, size), Image.LANCZOS)

    # 4x supersampled mask, then downscaled — a mask drawn at final size has
    # visibly stair-stepped edges at 128px.
    mask = Image.new('L', (size * 4, size * 4), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size * 4 - 1, size * 4 - 1), fill=255)
    im.putalpha(mask.resize((size, size), Image.LANCZOS))
    return im


@img_cache.memoize(timeout=604800)
def _img_variant(url, width, webp, circle=False):
    """Downscaled (bytes, content-type) for an allowlisted image, or None.

    WebP when the caller's Accept header advertises it (about a quarter the
    bytes of PNG at this size), PNG otherwise — the response carries
    `Vary: Accept` so a shared cache cannot hand one to a client that asked
    for the other. Both formats carry alpha, which the circular mask needs.
    """
    hit = _img_get(url)
    if hit is None:
        return None
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(hit[0]))
        if circle:
            im = _circle_crop(im, width)
        else:
            im.thumbnail((width, width), Image.LANCZOS)
        buf = io.BytesIO()
        if webp:
            im.convert('RGBA').save(buf, 'WEBP', quality=82, method=4)
            return (buf.getvalue(), 'image/webp')
        im.convert('RGBA').save(buf, 'PNG', optimize=True)
        return (buf.getvalue(), 'image/png')
    except Exception:
        # A format Pillow cannot read is served through untouched rather than
        # dropped — a full-size face beats no face.
        return hit


@app.route('/img-proxy')
def img_proxy():
    """Same-origin passthrough for headshots/logos drawn into canvases (the
    explorer chart). The R2 headshot bucket sends no CORS headers, so those
    images taint a canvas loaded cross-origin. Routing them through our own
    origin fixes that. Host-allowlisted to image CDNs to avoid an open proxy."""
    from urllib.parse import urlparse
    url = request.args.get('url', '')
    netloc = urlparse(url).netloc.lower()
    if not (netloc.endswith('.r2.dev') or netloc.endswith('espncdn.com')):
        return 'Forbidden', 403
    # ?w= asks for a downscaled copy. Callers that need the original omit it.
    try:
        width = int(request.args.get('w', 0))
    except (TypeError, ValueError):
        width = 0
    width = min(width, IMG_MAX_WIDTH) if width > 0 else 0

    if width:
        webp = 'image/webp' in (request.headers.get('Accept') or '')
        hit = _img_variant(url, width, webp, request.args.get('mask') == 'circle')
    else:
        hit = _img_fetch(url)
    if hit is None:
        return '', 502
    body, ctype = hit
    # `immutable` matters as much as the max-age here: a headshot URL carries a
    # ?v= content hash, so it can never change under a given URL, and without it
    # the browser still fires a revalidation request per image on every repeat
    # visit — 150 round trips to be told nothing changed.
    headers = {'Cache-Control': 'public, max-age=31536000, immutable',
               'Access-Control-Allow-Origin': '*'}
    if width:
        headers['Vary'] = 'Accept'
    return Response(body, content_type=ctype, headers=headers)


def explorer_face_url(src, width=128):
    """Cacheable URL for a circular, downscaled headshot (see explorer_face)."""
    from base64 import urlsafe_b64encode
    key = urlsafe_b64encode(src.encode()).decode().rstrip('=')
    return f'/img/c/{width}/{key}.webp'


def headshot_url(src, width=400):
    """The same, uncropped (headshot_img): a 2x copy where the 200px R2 thumb
    would be stretched, as on the /performances cards."""
    return explorer_face_url(src, width).replace('/img/c/', '/img/s/', 1)


@app.route('/img/c/<int:width>/<key>.webp')
def explorer_face(width, key, circle=True):
    """The Stat Explorer's headshots, at a URL Cloudflare will cache.

    /img-proxy?url=... is extensionless, and Cloudflare only edge-caches paths
    that look like static files, so every one of a chart's ~150 faces went to
    origin (cf-cache-status: DYNAMIC). Each worker's own memo starts empty after
    a deploy, so a cold face cost an R2 fetch plus a resize — 1-2s apiece, 150 of
    them through 12 threads. Here the source URL rides in the path and the
    format is fixed (WebP, which carries the alpha the mask needs), so there is
    no Accept negotiation for a shared cache to get wrong and the edge serves
    every repeat. The source is a ?v= hashed URL, so the response never changes.
    """
    from base64 import urlsafe_b64decode
    from urllib.parse import urlparse
    try:
        url = urlsafe_b64decode(key + '=' * (-len(key) % 4)).decode()
    except Exception:
        return 'Bad key', 400
    netloc = urlparse(url).netloc.lower()
    if not (netloc.endswith('.r2.dev') or netloc.endswith('espncdn.com')):
        return 'Forbidden', 403
    hit = _img_variant(url, min(max(width, 16), IMG_MAX_WIDTH), True, circle)
    if hit is None:
        return '', 502
    body, ctype = hit
    return Response(body, content_type=ctype, headers={
        'Cache-Control': 'public, max-age=31536000, immutable',
        'Access-Control-Allow-Origin': '*'})


@app.route('/img/s/<int:width>/<key>.webp')
def headshot_img(width, key):
    """explorer_face without the circle: a downscaled headshot, edge-cacheable."""
    return explorer_face(width, key, circle=False)


# ── Compare ──────────────────────────────────────────────────────────────────
# Two players or two teams, face to face. The first pick sets the position
# group and the second search is scoped to it, so there are no position tabs.
# _compare_data builds everything once for the page, its in-place updates
# (?partial=1) and its share images; a finished pair has its own address,
# /compare/<a>-vs-<b>, and the earlier picking states use the query form.

# The page used to print the row builders' abbreviations ("INT/G", "Off. EPA /
# Play"); a share image is read by people who never saw the legend.
COMPARE_LABELS = {
    'Comp %': 'Completion %', 'Pass Yds/G': 'Pass yards per game', 'Pass TD/G': 'Pass TDs per game',
    'INT/G': 'Interceptions per game', 'Yds/Att': 'Yards per attempt',
    'Avg Depth of Target': 'Average depth of target', 'Air Yards Share': 'Air yards share',
    'Deep Attempt Rate': 'Deep attempt rate', 'Rush Yds/G': 'Rush yards per game',
    'EPA / Play': 'EPA per play', 'EPA / Pass Play': 'EPA per pass play', 'EPA / Rush Play': 'EPA per rush play',
    'Yds/Carry': 'Yards per carry', 'Success Rate': 'Success rate', 'Line Yards': 'Line yards',
    'Second-Level': 'Second-level yards', 'Open-Field': 'Open-field yards', 'Stuffed Rate': 'Stuffed rate',
    'Rec Yds': 'Receiving yards', 'Usage Rate': 'Usage rate', 'Rush Usage': 'Rush usage',
    'Rec/G': 'Receptions per game', 'Rec Yds/G': 'Receiving yards per game', 'Rec TD/G': 'Receiving TDs per game',
    'Yds/Rec': 'Yards per reception', 'Tackles/G': 'Tackles per game', 'Sacks/G': 'Sacks per game',
    'TFL/G': 'Tackles for loss per game', 'PBU/G': 'Pass breakups per game', 'QB Hurries/G': 'QB hurries per game',
    'Net Rating': 'Savant Rating', 'Offensive Rating': 'Offensive rating', 'Defensive Rating': 'Defensive rating',
    'SP+ Rating': 'SP+', 'Off. EPA / Play': 'EPA per play', 'Rush EPA / Play': 'Rush EPA per play',
    'Pass EPA / Play': 'Pass EPA per play', 'Off. Success Rate': 'Success rate',
    'Rush Success Rate': 'Rush success rate', 'Pass Success Rate': 'Pass success rate',
    'Off. Explosiveness': 'Explosiveness', 'Rush Explosiveness': 'Rush explosiveness',
    'Pass Explosiveness': 'Pass explosiveness', 'Power Success': 'Power success',
    'Second-Level Yards': 'Second-level yards', 'Open-Field Yards': 'Open-field yards',
    'Def. EPA / Play': 'EPA per play allowed', 'Rush EPA Allowed': 'Rush EPA allowed',
    'Pass EPA Allowed': 'Pass EPA allowed', 'Def. Success Rate': 'Success rate allowed',
    'Rush Success Allowed': 'Rush success allowed', 'Pass Success Allowed': 'Pass success allowed',
    'Def. Explosiveness': 'Explosiveness allowed', 'Rush Expl. Allowed': 'Rush explosiveness allowed',
    'Pass Expl. Allowed': 'Pass explosiveness allowed', 'Power Success Allowed': 'Power success allowed',
    'Stuff Rate': 'Stuff rate', 'Line Yards Allowed': 'Line yards allowed',
    'Second-Level Allowed': 'Second-level yards allowed', 'Open-Field Allowed': 'Open-field yards allowed',
    'Havoc Rate': 'Havoc rate', 'Havoc (Front 7)': 'Front-seven havoc', 'Havoc (DBs)': 'Defensive back havoc',
    'Off. Field Position': 'Offensive field position', 'Def. Field Position': 'Defensive field position',
    'Havoc & Field Position': 'Havoc and field position',
}

# group -> (singular, heading, (category, stat) that names the position, its words, pool noun)
COMPARE_GROUPS = {
    'QB': ('quarterback', 'Quarterbacks', ('passing', 'YDS'), 'pass yards', 'QBs'),
    'RB': ('running back', 'Running backs', ('rushing', 'YDS'), 'rushing yards', 'running backs'),
    'WR': ('wide receiver', 'Wide receivers', ('receiving', 'YDS'), 'receiving yards', 'receivers and tight ends'),
    'TE': ('tight end', 'Tight ends', ('receiving', 'YDS'), 'receiving yards', 'receivers and tight ends'),
    'DL': ('defensive lineman', 'Defensive linemen', ('defensive', 'SACKS'), 'sacks', 'front-seven defenders'),
    'LB': ('linebacker', 'Linebackers', ('defensive', 'TOT'), 'tackles', 'front-seven defenders'),
    'DB': ('defensive back', 'Defensive backs', ('defensive', 'TOT'), 'tackles', 'defensive backs'),
}
# The starting pairs use exact positions: the WR/TE percentile pool is shared,
# and suggesting from it put two wide receivers on the tight-end tab.
COMPARE_EXACT_POSITIONS = dict(COMPARE_PEER_POSITIONS, WR=['WR'], TE=['TE'])
COMPARE_START_GROUPS = ('QB', 'RB', 'WR', 'TE')


@data_cache.memoize(timeout=21600)
def _compare_leaders(season, group):
    """This season's top four at a position by its headline stat, or the top
    four teams by Savant Rating: the empty page's starting pairs and the
    'compare with' suggestions."""
    conn = get_db()
    try:
        cur = conn.cursor()
        if group == 'TEAMS':
            cur.execute('''SELECT s.team, t.logo_dark FROM savant_ratings s LEFT JOIN teams t ON t.name = s.team
                            WHERE s.season = %s AND s.net_rating IS NOT NULL
                            ORDER BY s.net_rating DESC LIMIT 4''', (season,))
            return [{'name': r[0], 'logo': r[1]} for r in cur.fetchall()]
        (cat, stat) = COMPARE_GROUPS[group][2]
        cur.execute(f'''
            SELECT p.id, p.first_name, p.last_name, ps.team, p.headshot, MAX(CAST(ps.stat AS REAL)) AS val
              FROM player_stats ps
              JOIN teams tf  ON tf.name = ps.team
              JOIN players p ON p.id::text = ps.player_id
             WHERE ps.season = %s AND ps.category = %s AND ps.stat_type = %s
               AND p.position = ANY(%s)
               AND tf.conference NOT IN {FCS_CONFS}
               {_promoted_fbs_exclusion(season, 'ps.team')}
             GROUP BY p.id, p.first_name, p.last_name, ps.team, p.headshot
             ORDER BY val DESC NULLS LAST
             LIMIT 4''', (season, cat, stat, COMPARE_EXACT_POSITIONS[group]))
        return [{'id': r[0], 'first': r[1] or '', 'last': r[2] or '', 'team': r[3], 'headshot': r[4], 'value': r[5]}
                for r in cur.fetchall()]
    except Exception:
        conn.rollback()
        return []
    finally:
        release_db(conn)


def _cmp_ord(n):
    return f"{n}{'th' if n % 100 in (11, 12, 13) else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def _cmp_lower(label):
    """A row label inside a sentence: 'Tackles per game' -> 'tackles per game',
    but 'EPA per play' and 'SP+' keep their capitals."""
    return label if label[:2].isupper() else label[:1].lower() + label[1:]


def _cmp_query(mode, ents, season=None):
    """The query-form address for a picking state (one entity, or none)."""
    q = {'type': mode}
    for i, e in enumerate(ents, 1):
        q[f'p{i}' if mode == 'player' else f't{i}'] = e['id'] if mode == 'player' else e['name']
        if e['season'] != CURRENT_SEASON:
            q[f'y{i}'] = e['season']
    if season and season != CURRENT_SEASON and not ents:
        q['season'] = season
    return '/compare?' + urlencode(q)


def compare_path(mode, ents):
    """A finished pair's own address: /compare/jayden-maiava-4685454-vs-darian-
    mensah-5121169 or /compare/ohio-state-vs-notre-dame. The ids keep two
    players who share a name apart; a season rides along only when it is not
    the current one."""
    if mode == 'team':
        parts = [slugify_team(e['name']) for e in ents]
    else:
        parts = [f"{slugify_team(e['first_name'] + ' ' + e['last_name'])}-{e['id']}" for e in ents]
    q = {f'y{i}': e['season'] for i, e in enumerate(ents, 1) if e['season'] != CURRENT_SEASON}
    return '/compare/' + '-vs-'.join(parts) + ('?' + urlencode(q) if q else '')


def _cmp_value(v):
    """(number, line under it) for one cell. Team ratings arrive as
    '+31.4 (#1)'; their rank reads better than a percentile."""
    disp = v.get('display') or '—'
    m = re.match(r'^(.*) \(#(\d+)\)$', disp)
    if m:
        return m.group(1), f'#{m.group(2)} in FBS'
    if v.get('raw') is None:
        return '—', ''
    disp = disp.replace('-', '−') if disp.startswith('-') else disp
    return disp, (_cmp_ord(v['percentile']) if v.get('percentile') is not None else 'no FBS rank')


def _compare_data(args):
    """Everything the page, its partial updates and its share images need."""
    def arg(k, typ=str):
        v = args.get(k)
        try:
            return typ(v) if v not in (None, '') else None
        except (TypeError, ValueError):
            return None

    avail = get_available_seasons()
    season = arg('season', int)
    season = season if season in avail else CURRENT_SEASON
    mode = 'team' if args.get('type') == 'team' else 'player'
    slot_seasons = [(arg(f'y{i}', int) if arg(f'y{i}', int) in avail else season) for i in (1, 2)]

    conn = get_db()
    try:
        cursor = conn.cursor()

        def ap_rank(team, yr):
            # The season's committee ranking once there is one, else its final
            # AP poll (get_team_ranks); ap_poll says which, for the label.
            return get_team_ranks(cursor, yr).get(team)

        ents = []
        if mode == 'team':
            names = [arg(f't{i}') for i in (1, 2)]
            info = {}
            if any(names):
                cursor.execute('SELECT name, conference, logo_dark, color, alt_color FROM teams WHERE name = ANY(%s)',
                               ([n for n in names if n],))
                info = {r[0]: r for r in cursor.fetchall()}
            for i, n in enumerate(names):
                r = info.get(n)
                if r:
                    ents.append({'name': r[0], 'first': '', 'last': r[0], 'full': r[0], 'conference': r[1],
                                 'img': r[2], 'logo': r[2], 'color': r[3], 'alt_color': r[4],
                                 'season': slot_seasons[i], 'years': avail, 'is_team': True,
                                 'ap': ap_rank(r[0], slot_seasons[i]), 'ap_poll': team_rank_poll(cursor, slot_seasons[i]), 'url': team_url(r[0], slot_seasons[i])})
        else:
            ids = [arg(f'p{i}', int) for i in (1, 2)]
            info, years = {}, {}
            if any(ids):
                want = [i for i in ids if i]
                cursor.execute('''SELECT p.id, p.first_name, p.last_name, p.team, p.position, p.jersey,
                                         p.headshot, t.logo_dark, t.color, t.alt_color, t.conference
                                    FROM players p LEFT JOIN teams t ON p.team = t.name
                                   WHERE p.id = ANY(%s)''', (want,))
                info = {r[0]: r for r in cursor.fetchall()}
                # Seasons each player actually recorded stats: the only years
                # worth offering for that side.
                cursor.execute('''SELECT player_id, season FROM player_stats
                                   WHERE player_id = ANY(%s) AND season IS NOT NULL
                                   GROUP BY player_id, season''', ([str(i) for i in want],))
                for pid_s, ssn in cursor.fetchall():
                    years.setdefault(int(pid_s), []).append(ssn)
            for i, pid in enumerate(ids):
                r = info.get(pid)
                if not r:
                    continue
                ys = sorted(years.get(pid, []), reverse=True)
                eff = slot_seasons[i] if slot_seasons[i] in ys else (ys[0] if ys else slot_seasons[i])
                ents.append({'id': r[0], 'first_name': r[1] or '', 'last_name': r[2] or '',
                             'first': r[1] or '', 'last': r[2] or '', 'full': f'{r[1] or ""} {r[2] or ""}'.strip(),
                             'team': r[3], 'pos': r[4], 'img': r[6], 'logo': r[7], 'color': r[8], 'alt_color': r[9],
                             'conference': r[10], 'season': eff, 'years': ys or [eff], 'is_team': False,
                             'ap': ap_rank(r[3], eff), 'ap_poll': team_rank_poll(cursor, eff), 'url': player_url(r[0], eff)})

        group = None
        if mode == 'player' and ents:
            group = POS_GROUP_MAP.get((ents[0]['pos'] or '').upper())
            group = group if group in COMPARE_GROUPS else 'QB'
        rows = []
        if len(ents) == 2:
            rows = (_build_compare_team_rows(cursor, ents) if mode == 'team'
                    else _build_compare_group_rows(cursor, group, ents))
    finally:
        release_db(conn)

    # Each side keeps its team colour through the hero, the bars and the share
    # image; a clash falls back to the second team's alternate, then white.
    for e, hue in zip(ents, compare_colors([(e.get('color'), e.get('alt_color')) for e in ents])):
        # A light colour (Oklahoma's white) is washed thinner: a tint, not a fog.
        e.update(hue=hue, glow=hex_rgba(hue, 0.2 if (landscape._lum(hue) or 0) > .5 else 0.6),
                 dark=landscape._dark(hue))
    if len(ents) == 2 and ents[0]['last'] == ents[1]['last']:
        for e in ents:                                    # Maiava 2025 vs Maiava 2026
            e['last_label'] = f"{e['last']} {e['season']}" if ents[0]['season'] != ents[1]['season'] else e['full']
    for e in ents:
        e.setdefault('last_label', e['last'])
        bits = [e['name'] if mode == 'team' else (e['team'] or '')]
        if mode == 'team' and e.get('conference'):
            bits = [e['conference']]
        if e.get('ap'):
            bits.append(f"{e.get('ap_poll') or 'AP'} {e['ap']}")
        e['meta'] = ', '.join(b for b in bits if b)

    ctx = {'mode': mode, 'season': season, 'ents': ents, 'group': group, 'current_season': CURRENT_SEASON,
           'self_url': _cmp_query(mode, ents, season) if (ents or mode == 'team' or season != CURRENT_SEASON) else '/compare',
           'group_plural': (COMPARE_GROUPS[group][1] if group else ('Teams' if mode == 'team' else 'Players')),
           'group_one': (COMPARE_GROUPS[group][0] if group else 'team'), 'search_scope': ''}
    seasons = sorted({e['season'] for e in ents})
    season_words = (f'{seasons[0]} season' if len(seasons) == 1 else f'{seasons[0]} and {seasons[1]} seasons') if seasons else ''

    if len(ents) < 2:
        ctx['title'] = 'Compare players and teams'
        ctx['desc'] = ('Put any two college football players or teams side by side: every stat, '
                       'its FBS percentile, and an image ready to post.')
        if not ents:
            ctx['starts'] = []
            for g in COMPARE_START_GROUPS:
                lead = _compare_leaders(season, g)[:2]
                if len(lead) == 2:
                    ctx['starts'].append({
                        'title': f"{lead[0]['last']} vs {lead[1]['last']}", 'pos': g,
                        'sub': f'Top two in {COMPARE_GROUPS[g][3]}',
                        'faces': [thumb_url(p['headshot']) if p['headshot'] else None for p in lead],
                        'url': compare_path('player', [dict(p, first_name=p['first'], last_name=p['last'],
                                                            season=season) for p in lead])})
            lead = _compare_leaders(season, 'TEAMS')[:2]
            if len(lead) == 2:
                ctx['starts'].append({'title': f"{lead[0]['name']} vs {lead[1]['name']}", 'pos': 'Teams',
                                      'sub': 'Top two in Savant Rating', 'logos': [t['logo'] for t in lead],
                                      'url': compare_path('team', [dict(t, season=season) for t in lead])})
            ctx['player_base'] = _cmp_query('player', [], season) + '&p1='
            ctx['team_base'] = _cmp_query('team', [], season) + '&t1='
        else:
            a = ents[0]
            ctx['remove_url'] = _cmp_query(mode, [], season)
            if mode == 'team':
                ctx['search_scope'] = 'TEAMS'
                ctx['team_base'] = _cmp_query('team', [a]) + '&t2='
                picks = [t for t in _compare_leaders(a['season'], 'TEAMS') if t['name'] != a['name']][:2]
                ctx['quick'] = [{'label': t['name'], 'sub': 'Top four in Savant Rating', 'img': t['logo'], 'logo': True,
                                 'url': compare_path('team', [a, dict(t, season=a['season'])])} for t in picks]
            else:
                ctx['search_scope'] = group
                ctx['player_base'] = _cmp_query('player', [a]) + '&p2='
                picks = [p for p in _compare_leaders(a['season'], group) if p['id'] != a['id']][:2]
                ctx['quick'] = [{'label': f"{p['first']} {p['last']}".strip(),
                                 'sub': f"{p['team']}, top four in {COMPARE_GROUPS[group][3]}",
                                 'img': thumb_url(p['headshot']) if p['headshot'] else None,
                                 'url': compare_path('player', [a, dict(p, first_name=p['first'], last_name=p['last'],
                                                                        season=a['season'])])} for p in picks]
                prev = [y for y in a['years'] if y < a['season']]
                if prev:
                    ctx['quick'].append({'label': f"{a['last']} in {prev[0]}", 'sub': 'This season against an earlier one',
                                         'img': thumb_url(a['img']) if a['img'] else None,
                                         'url': compare_path('player', [a, dict(a, season=prev[0])])})
        return ctx

    a, b = ents
    secs, totals = [], [0, 0, 0]
    for r in rows:
        v0, v1 = r['values']
        lead = 0 if v0.get('lead') else (1 if v1.get('lead') else None)
        tie = lead is None and v0.get('raw') is not None and v1.get('raw') is not None
        label = COMPARE_LABELS.get(r['label'], r['label'])
        cells = []
        for side, v in enumerate((v0, v1)):
            val, sub = _cmp_value(v)
            cells.append({'value': val, 'sub': sub, 'pct': v.get('percentile'),
                          'cls': 'is-tie' if tie else ('is-win' if lead == side else '')})
        name = COMPARE_LABELS.get(r['section'], r['section'])
        if not secs or secs[-1]['name'] != name:
            secs.append({'name': name, 'a': 0, 'b': 0, 'rows': []})
        s = secs[-1]
        if lead is not None:
            s['ab'[lead]] += 1
            totals[lead] += 1
        elif tie:
            totals[2] += 1
        gap = abs(v0['percentile'] - v1['percentile']) if (v0.get('percentile') is not None and
                                                           v1.get('percentile') is not None) else -1
        s['rows'].append({'label': label, 'lead': lead, 'tie': tie, 'cells': cells, 'gap': gap})
    n = len(rows)
    for i, s in enumerate(secs):
        s['n'] = len(s['rows'])
        # Teams have 37 rows; their long sections start folded to their score.
        s['open'] = mode == 'player' or i < 2
        s['fold_phone'] = mode == 'team' and i >= 1

    A, B, T = totals
    an, bn = a['last_label'], b['last_label']
    flat = [r for s in secs for r in s['rows']]

    def best(side):
        mine = [r for r in flat if r['lead'] == side]
        return max(mine, key=lambda r: r['gap']) if mine else None

    def say(r, side):
        other = 1 - side
        return f"{_cmp_lower(r['label'])}, {r['cells'][side]['value']} to {r['cells'][other]['value']}"

    if A == B:
        verdict = f"Dead even: {A} each" + (f", {T} tied." if T else '.')
        ba, bb = best(0), best(1)
        verdict2 = (f"{an} wins {_cmp_lower(ba['label'])}; {bn} wins {_cmp_lower(bb['label'])}."
                    if ba and bb else '')
    else:
        w = 0 if A > B else 1
        wn, ln = (an, bn) if w == 0 else (bn, an)
        wc = max(A, B)
        if wc == n:
            verdict = f"{wn} wins all {n}."
        else:
            verdict = f"{wn} leads {wc} of {n}."
        edge = best(1 - w)
        if edge:
            verdict2 = f"{ln}'s best edge: {say(edge, 1 - w)}."
        else:
            widest = best(w)
            verdict2 = f"Widest gap: {say(widest, w)}." if widest else ''

    title_names = f"{an} vs {bn}"
    kind = ('team' if mode == 'team' else group) + ' comparison'
    ctx.update({
        'secs': secs, 'totals': {'a': A, 'b': B, 't': T, 'n': n}, 'verdict': verdict, 'verdict2': verdict2,
        'title': f"{title_names}: {season_words.replace(' season', '').replace(' seasons', '')} {kind}",
        'h1': title_names,
        'sub': f"{ctx['group_plural']}, {season_words}",
        'desc': f"{verdict} {verdict2}".strip(),
        'pool_note': ('Bar: percentile among FBS teams' if mode == 'team'
                      else f'Bar: percentile among qualified FBS {COMPARE_GROUPS[group][4]}'),
        'pair_url': compare_path(mode, ents),
        'swap_url': compare_path(mode, [b, a]),
    })
    for i, e in enumerate(ents):
        other = ents[1 - i]
        e['remove_url'] = _cmp_query(mode, [other])
        e['season_links'] = [{'year': y, 'url': compare_path(mode, [dict(e, season=y), other][::1 if i == 0 else -1]),
                              'on': y == e['season']} for y in e['years'][:12]]

    q = {'type': mode}
    for i, e in enumerate(ents, 1):
        q[f'p{i}' if mode == 'player' else f't{i}'] = e['id'] if mode == 'player' else e['name']
        q[f'y{i}'] = e['season']
    ctx['card_urls'] = {f: f'/compare/card-{f}.png?' + urlencode(q) for f in compare_card_mod.SIZES}
    ctx['og_image'] = site_origin() + ctx['card_urls']['wide']

    # Keep comparing: the leader against the next name on the board, and the
    # leader against his own previous season.
    w = a if A >= B else b
    keep = []
    if mode == 'team':
        nxt = next((t for t in _compare_leaders(w['season'], 'TEAMS') if t['name'] not in (a['name'], b['name'])), None)
        if nxt:
            keep.append({'label': f"{w['name']} vs {nxt['name']}", 'img': nxt['logo'], 'logo': True,
                         'url': compare_path('team', [w, dict(nxt, season=w['season'])])})
    else:
        nxt = next((p for p in _compare_leaders(w['season'], group) if p['id'] not in (a['id'], b['id'])), None)
        if nxt:
            keep.append({'label': f"{w['last']} vs {nxt['first']} {nxt['last']}",
                         'img': thumb_url(nxt['headshot']) if nxt['headshot'] else None,
                         'url': compare_path('player', [w, dict(nxt, first_name=nxt['first'], last_name=nxt['last'],
                                                                season=w['season'])])})
        prev = [y for y in w['years'] if y < w['season']]
        if prev and not (a.get('id') == b.get('id')):
            keep.append({'label': f"{w['last']}'s {prev[0]} season", 'img': None,
                         'url': compare_path('player', [w, dict(w, season=prev[0])])})
    ctx['keep'] = keep

    # The share images' rows: where the two sit furthest apart on the
    # percentile scale, then anything unranked to fill a short list.
    ranked = sorted([r for r in flat if r['gap'] >= 0], key=lambda r: -r['gap'])
    rest = [r for r in flat if r['gap'] < 0]
    ctx['card'] = {
        'kind': f"{group or 'Team'} comparison, {season_words.replace(' seasons', '').replace(' season', '')}",
        'note': ctx['pool_note'].replace('Bar:', 'Bars:'),
        'ents': [{'first': e['first'], 'last': e['last_label'] if e['last_label'] != e['full'] else e['last'],
                  'meta': e['meta'], 'color': e['hue'], 'img': e['img'], 'team': e['is_team']} for e in ents],
        'rows': [{'label': r['label'], 'av': r['cells'][0]['value'], 'bv': r['cells'][1]['value'],
                  'ap': r['cells'][0]['pct'], 'bp': r['cells'][1]['pct'], 'lead': r['lead']}
                 for r in (ranked + rest)[:8]],
    }
    return ctx


def _compare_render(args):
    ctx = _compare_data(args)
    if args.get('partial'):
        return render_template('_compare_body.html', **ctx)
    return render_template('compare.html', **ctx)


@app.route('/compare')
@cache.cached(timeout=21600, query_string=True)
def compare():
    # A finished pair asked for by query (an old link, or a pick made without
    # JavaScript) moves to its own address, which is the one worth sharing.
    if not request.args.get('partial') and (request.args.get('p2') or request.args.get('t2')):
        ctx = _compare_data(request.args)
        if len(ctx['ents']) == 2:
            return redirect(ctx['pair_url'])
    return _compare_render(request.args)


@app.route('/compare/<path:pair>')
@cache.cached(timeout=21600, query_string=True)
def compare_pair(pair):
    sides = pair.split('-vs-')
    if len(sides) != 2:
        abort(404)
    ids = [re.search(r'-(\d+)$', s) for s in sides]
    args = dict(request.args)
    if all(ids):
        args.update(type='player', p1=ids[0].group(1), p2=ids[1].group(1))
    else:
        conn = get_db()
        try:
            cur = conn.cursor()
            cur.execute('SELECT slug, name FROM teams WHERE slug = ANY(%s)', (sides,))
            by_slug = dict(cur.fetchall())
        finally:
            release_db(conn)
        if not all(s in by_slug for s in sides):
            abort(404)
        args.update(type='team', t1=by_slug[sides[0]], t2=by_slug[sides[1]])
    return _compare_render(args)


# One card drawn at a time. Cards skip the page gate and the rate limit (they
# are assets), so on 2026-12-24/25 a scraper with rotating browser UAs asking
# for thousands of unique cards had all 8 threads in Pillow on half a CPU: the
# worker stopped accepting connections and the site was down for hours at a
# time. Past one, a card is a fast 503 that crawlers back off from.
_card_slot = _threading.BoundedSemaphore(1)

@app.route('/compare/card-<fmt>.png')
def compare_card_image(fmt):
    """The share image for one comparison, drawn on request; browsers and
    link unfurlers keep it a day. Not in the page cache: every pair, season and
    format is a new URL, so a crawl of cards evicted every cached page.

    Never persist these. Every pair, season, format and week's stats is a new
    image (~200 KB), and storing each one in Postgres grew to 60,586 cards and
    14 GB, which filled the database disk and took the site down (2026-11-21).
    Nor in img_cache: its 1,200 entries of cards would be ~250 MB per worker."""
    if fmt not in compare_card_mod.SIZES:
        abort(404)
    if not _card_slot.acquire(blocking=False):
        return Response(status=503, headers={'Retry-After': '60'})
    try:
        ctx = _compare_data(request.args)
        if len(ctx['ents']) != 2:
            abort(404)
        body = compare_card_mod.render(ctx['card'], fmt)
    finally:
        _card_slot.release()
    return Response(body, content_type='image/png', headers={'Cache-Control': 'public, max-age=86400'})


# ── CFP Bracket ──────────────────────────────────────────────────────────

_CFP_BOWL_SITES = OrderedDict([
    ('Rose Bowl', 'Pasadena, CA'),
    ('Sugar Bowl', 'New Orleans, LA'),
    ('Orange Bowl', 'Miami Gardens, FL'),
    ('Cotton Bowl', 'Arlington, TX'),
    ('Peach Bowl', 'Atlanta, GA'),
    ('Fiesta Bowl', 'Glendale, AZ'),
])

# In the 12-team format, the bye seed hosting each quarterfinal determines
# which first-round pairing feeds it: #1 gets the 8/9 winner, #4 the 5/12
# winner, #2 the 7/10 winner, #3 the 6/11 winner.
_CFP_FEED_BY_BYE = {1: (8, 9), 4: (5, 12), 2: (7, 10), 3: (6, 11)}


def _cfp_bowl_label(notes):
    low = (notes or '').lower()
    for bowl, site in _CFP_BOWL_SITES.items():
        if bowl.split()[0].lower() in low:
            return f'{bowl} · {site}'
    # The title game moves every year and its site is not stored, so it gets no
    # venue line. This used to return 'Miami Gardens, FL' for every season's
    # championship — which printed a wrong city under the 2018 final (Santa
    # Clara) and the 2024 one (Atlanta). A blank line beats a confident error.
    return None


def _cfp_game_winner(g):
    if not g or not g['completed']:
        return None
    if g['home_points'] is None or g['away_points'] is None:
        return None
    if g['home_points'] == g['away_points']:
        return None
    return g['home_team'] if g['home_points'] > g['away_points'] else g['away_team']


def _cfp_game_is_live(g):
    if not g or g['completed']:
        return False
    try:
        return g['start_date'][:10] == datetime.date.today().isoformat()
    except (TypeError, IndexError):
        return False


def _cfp_find_game(pool, *names):
    """Game in pool whose participants include every given (non-None) name."""
    wanted = {n for n in names if n}
    if not wanted:
        return None
    for g in pool:
        if wanted <= {g['home_team'], g['away_team']}:
            return g
    return None


def _cfp_seed_teams(poll, fr_games, qf_games):
    """team -> seed (1-12). Reconstructed from the playoff games themselves:
    first-round hosts are seeds 5-8 and the four bye teams are 1-4, with
    exact numbers pinned down by which first-round winner each bye met in
    the quarterfinals. The AP poll only breaks the tie of ordering the four
    byes 1-4 — the final poll can't be used directly as seeds because it
    re-ranks teams after the playoff ran."""
    ap_rank = {t: r for t, r in poll}

    fr_teams = {t for g in fr_games for t in (g['home_team'], g['away_team'])}
    qf_ready = len(fr_games) == 4 and len(qf_games) == 4

    if qf_ready:
        seeds = {}
        pairs = []  # (bye_team, feeder_fr_game)
        for g in qf_games:
            bye = next((t for t in (g['home_team'], g['away_team'])
                        if t not in fr_teams), None)
            other = g['away_team'] if bye == g['home_team'] else g['home_team']
            feeder = next((f for f in fr_games if _cfp_game_winner(f) == other), None)
            if bye is None or feeder is None:
                qf_ready = False
                break
            pairs.append((bye, feeder))
        if qf_ready:
            for i, (bye, _) in enumerate(
                    sorted(pairs, key=lambda p: ap_rank.get(p[0], 99))):
                seeds[bye] = i + 1
            for bye, feeder in pairs:
                hi, lo = _CFP_FEED_BY_BYE[seeds[bye]]
                seeds[feeder['home_team']] = hi
                seeds[feeder['away_team']] = lo
            return seeds

    # Fallback (playoff not yet played / partial data): straight AP top 12.
    return {t: r for t, r in poll[:12]}


FIRST_12_TEAM_SEASON = 2024  # the CFP expanded to 12 teams in 2024

# ── Projected bracket ────────────────────────────────────────────────────────
# The CFP's 2026 rules, which is what a projection has to encode:
#   * 12 teams, and STRAIGHT SEEDING — the four first-round byes go to the four
#     highest-ranked teams outright. They are no longer reserved for conference
#     champions, which is how the 2024 bracket ended up seeding a 12th-ranked
#     champion 4th.
#   * Five automatic bids: the champion of each of the four power conferences,
#     plus the highest-ranked Group of Six team. That last one changed for 2026
#     — it no longer has to be a conference champion — and the relaunched Pac-12
#     sits in the Group of Six pool, not with the power conferences.
#   * Notre Dame takes an automatic bid as an independent if it finishes in the
#     top twelve.
#   * Everything left is at-large, by ranking.
CFP_POWER_CONFS = ('ACC', 'Big 12', 'Big Ten', 'SEC')
CFP_GROUP_OF_SIX = ('American Athletic', 'Conference USA', 'Mid-American',
                    'Mountain West', 'Pac-12', 'Sun Belt')
CFP_FIELD_SIZE = 12


def _project_cfp_field(cursor, season):
    """The field this season's AP poll and results would produce under the
    committee's 2026 protocol, and how each team got there.

    A projection, not a forecast: nothing is simulated. It applies the
    protocol's selection and seeding rules to the poll and the standings:

      • Automatic bids: the champions of the ACC, Big Ten, Big 12 and SEC,
        however low they are ranked, plus the single highest-ranked team from
        the American, C-USA, MAC, Mountain West, Pac-12 and Sun Belt (it does
        not have to be a champion).
      • Notre Dame is in if it is ranked in the top 12.
      • The rest are the next highest-ranked teams, up to twelve.
      • Seeding follows the ranking, so the top four ranked teams get the
        byes; an automatic qualifier ranked outside the top 12 drops to the
        bottom of the seeds in rank order.
      • A conference's projected champion is its actual title-game winner once
        there is one; before that, the best-ranked team among those with the
        fewest conference losses. "Highest-ranked team" alone handed the
        Big 12 to a team that had already lost two league games.

    The ranking is the committee's latest top 25 once it has published one
    (from early November); before that the AP poll stands in. Unranked teams
    are ordered by resume: fewer losses first, then SP+, then the site's
    Savant rating.

    Returns (seeds, entries): seeds is {team: seed} in the shape the bracket
    builder consumes; entries carries the reasoning per team.
    """
    ap, poll = get_committee_rankings(cursor, season), 'CFP'
    if not ap:
        ap, poll = get_ap_rankings(cursor, season), 'AP'
    if not ap:
        return {}, [], []

    standings = _compute_conference_standings(cursor, season)
    # every FBS team's record, independents included (Notre Dame's resume
    # counts like anyone's even though it can't be a conference champion)
    rows = {r['name']: r for c, rs in standings.items() if c not in FCS_CONFS for r in rs}

    sp = {}
    try:
        cursor.execute('SELECT team, rating FROM sp_ratings WHERE season = %s', (season,))
        sp = {t: r for t, r in cursor.fetchall() if r is not None}
    except Exception:
        cursor.connection.rollback()
    savant = {}
    try:
        cursor.execute('SELECT team, net_rating FROM savant_ratings WHERE season = %s',
                       (season,))
        savant = {t: r for t, r in cursor.fetchall() if r is not None}
    except Exception:
        cursor.connection.rollback()

    def rank_of(team):
        """Ranked teams by poll position; unranked after them, by resume."""
        if team in ap:
            return (0, ap[team], 0, 0)
        r = rows.get(team, {})
        return (1, r.get('losses', 99), -sp.get(team, -99), -savant.get(team, -99))

    def projected_champion(conf):
        rs = standings.get(conf) or []
        if not rs:
            return None, None
        actual = next((r for r in rs if r.get('is_champion')), None)
        if actual:
            return actual['name'], 'won the title game'
        fewest = min(r['conf_losses'] for r in rs)
        leaders = [r for r in rs if r['conf_losses'] == fewest]
        best = min(leaders, key=lambda r: rank_of(r['name']))
        return best['name'], f"{best['conf_wins']}-{best['conf_losses']} in conference"

    # The stand-in committee ranking: every FBS team, best first.
    order = sorted(rows, key=rank_of)
    pos = {t: i for i, t in enumerate(order, start=1)}
    entries, taken = [], set()

    def claim(team, basis, auto):
        if not team or team in taken:
            return
        taken.add(team)
        r = rows.get(team, {})
        entries.append({'team': team, 'conference': r.get('conf'),
                        'rank': ap.get(team), 'poll': poll, 'basis': basis, 'auto': auto,
                        'ranked': team in ap,
                        'record': f"{r.get('wins', 0)}-{r.get('losses', 0)}"})

    for conf in CFP_POWER_CONFS:
        team, why = projected_champion(conf)
        claim(team, f'Projected {conf} champion · {why}', True)
    g6 = next((t for t in order if rows[t].get('conf') in CFP_GROUP_OF_SIX), None)
    if g6:
        claim(g6, f"Highest-ranked Group of Six team ({rows[g6]['conf']})", True)
    if pos.get('Notre Dame', 99) <= CFP_FIELD_SIZE:
        claim('Notre Dame', 'Notre Dame, ranked in the top 12', True)
    for team in order:
        if len(entries) >= CFP_FIELD_SIZE:
            break
        claim(team, 'At-large', False)

    # Seeds follow the ranking; an automatic qualifier ranked outside the top
    # 12 goes to the bottom of the seeds, still in rank order.
    entries.sort(key=lambda e: (pos[e['team']] > CFP_FIELD_SIZE and e['auto'], pos[e['team']]))
    for i, e in enumerate(entries, start=1):
        e['seed'] = i

    # The committee's own top 25 beside the field it makes: who is in and at
    # which seed, the last four at-large teams in, and the first four out.
    board = []
    if poll == 'CFP':
        field = {e['team']: e for e in entries}
        at_large = sorted((e for e in entries if not e['auto']), key=lambda e: pos[e['team']])
        last_in = {e['team'] for e in at_large[-4:]}
        out = [t for t in sorted(ap, key=ap.get) if t not in field]
        first_out = set(out[:4])
        for t in sorted(ap, key=ap.get):
            e, r = field.get(t), rows.get(t, {})
            board.append({'rank': ap[t], 'team': t, 'record': f"{r.get('wins', 0)}-{r.get('losses', 0)}",
                          'seed': e['seed'] if e else None,
                          # an automatic bid that the ranking alone would not have earned
                          'auto': bool(e and e['auto'] and ap[t] > CFP_FIELD_SIZE),
                          'last_in': t in last_in, 'first_out': t in first_out})
    return {e['team']: e['seed'] for e in entries}, entries, board


def _bracket_field(cursor, season, seeds, four_team, projection, cfp_board):
    """How a season's field was built, grouped the way its rules picked it: the
    bracket page's "How the field was built" and the strip that says where the
    field comes from.

    The ranking behind it is the committee's latest while the field is a
    projection, else its final (selection-day) one; a season without committee
    rows still gets its seeds, just no ranks and no first four out. The rules by
    era: 2014-23 the top four, 1 v 4 and 2 v 3; 2024 the five highest-ranked
    conference champions plus seven at-large, byes to the four best champions;
    2025 on, the same field with byes to the four highest-ranked teams; the
    2026 protocol is _project_cfp_field's.
    """
    if not seeds:
        return None
    nth = lambda n: f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"
    rk, rk_week = {}, None
    try:
        cursor.execute('''SELECT team, rank, week FROM cfp_rankings WHERE season = %s
                          AND week = (SELECT MAX(week) FROM cfp_rankings WHERE season = %s)''', (season, season))
        rows = cursor.fetchall()
        rk = {t: r for t, r, _ in rows}
        rk_week = rows[0][2] if rows else None
    except Exception:
        cursor.connection.rollback()
    if projection:
        rk = {b['team']: b['rank'] for b in cfp_board} or {e['team']: e['rank'] for e in projection if e['rank']}
    field = sorted(seeds, key=seeds.get)
    out = ([b['team'] for b in cfp_board if b['first_out']] if projection
           else [t for t in sorted(rk, key=rk.get) if t not in seeds][:4])
    names = field + out
    # Records at selection: the regular season, conference title games included.
    cursor.execute('''SELECT t, SUM(w), SUM(l) FROM (
                        SELECT home_team AS t, (home_points > away_points)::int AS w, (home_points < away_points)::int AS l
                          FROM games WHERE season = %(s)s AND season_type = 'SeasonType.REGULAR' AND completed = 1 AND home_team = ANY(%(n)s)
                        UNION ALL
                        SELECT away_team, (away_points > home_points)::int, (away_points < home_points)::int
                          FROM games WHERE season = %(s)s AND season_type = 'SeasonType.REGULAR' AND completed = 1 AND away_team = ANY(%(n)s)
                      ) g GROUP BY t''', {'s': season, 'n': names})
    rec = {t: f'{w}-{l}' for t, w, l in cursor.fetchall()}
    cursor.execute('SELECT name, COALESCE(logo_dark, logo) FROM teams WHERE name = ANY(%s)', (names,))
    logos = dict(cursor.fetchall())
    standings = _compute_conference_standings(cursor, season)
    conf_full = {r['name']: r['conf'] for rs in standings.values() for r in rs}
    conf = {t: SIM_CONF_SHORT.get(c, c) for t, c in conf_full.items()}
    champ = {r['name'] for rs in standings.values() for r in rs if r.get('is_champion')}
    basis = {e['team']: e['basis'] for e in projection}

    def why(t):
        if t in basis and basis[t] != 'At-large':
            return basis[t]
        if t in champ:
            return f"{conf.get(t, '')} champion · {rec.get(t, '')}"
        return f"{rec.get(t, '')}, {conf.get(t, '')}".strip(', ')

    def row(t, pill='', note=None):
        return {'team': t, 'seed': seeds.get(t), 'rank': rk.get(t), 'logo': logos.get(t), 'pill': pill,
                'why': note or why(t), 'slug': re.sub(r'[^a-z0-9]+', '-', t.lower()).strip('-')}

    outs = {'t': 'First four out', 'sub': 'Next in line', 'note': '',
            'rows': [row(t, note=f"{nth(i + 1)} in line · {rec.get(t, '')}, {conf.get(t, '')}") for i, t in enumerate(out)]}
    if four_team:
        groups = [{'t': 'The top four', 'sub': 'Seeded by rank', 'note': '', 'rows': [row(t) for t in field]}, outs]
        lede = 'The committee’s top four make the playoff and are seeded in order.'
    else:
        protocol26 = season >= 2026
        if projection:
            autos = [t for t in field if basis.get(t, 'At-large') != 'At-large']
        elif protocol26:
            # The 2026 protocol, read off the committee's actual field: the
            # power-conference champions, the best-seeded Group of Six team,
            # and Notre Dame (only ever in when ranked in the top 12).
            g6 = next((t for t in field if conf_full.get(t) in CFP_GROUP_OF_SIX), None)
            autos = [t for t in field if t == g6 or t == 'Notre Dame'
                     or (t in champ and conf_full.get(t) in CFP_POWER_CONFS)]
        else:
            autos = sorted((t for t in field if t in champ), key=lambda t: rk.get(t, 99))[:5]
        at = [t for t in field if t not in autos]
        last_in = set(sorted(at, key=lambda t: rk.get(t, 99))[-4:]) if rk else set()
        notes = []
        byes = [t for t in field if seeds[t] <= 4]
        if projection or protocol26:
            pushed = ([b['team'] for b in cfp_board if b['auto']] if projection
                      else [t for t in autos if rk.get(t, 99) > 12])
            if pushed and out:
                a, d = pushed[0], out[0]
                notes.append(f"{d} is ranked {nth(rk[d])} but misses out: {a}, "
                             f"{f'ranked {nth(rk[a])}' if a in rk else 'unranked'}, "
                             f"takes the last spot with an automatic bid.")
        elif season < 2025 and rk:
            low = [t for t in byes if rk.get(t, 0) > 4]
            above = [t for t in at if rk.get(t, 99) <= 4]
            if low and above:
                notes.append('Byes went to the four highest-ranked conference champions: '
                             + ' and '.join(f'{t} ({nth(rk[t])})' for t in low) + ' got them ahead of '
                             + ' and '.join(f'{t} ({nth(rk[t])})' for t in above) + '.')
        else:
            plain = [t for t in byes if t not in champ]
            if plain:
                notes.append('From 2025 the byes go to the four highest-ranked teams, champions or not: '
                             + ' and '.join(plain) + (' got one' if len(plain) == 1 else ' got them') + ' without a title.')
        low_champs = [t for t in autos if rk.get(t, 0) > 12 and not projection and not protocol26]
        if low_champs:
            notes.append(' and '.join(f'{t} ({nth(rk[t])})' for t in low_champs)
                         + (' is in as one' if len(low_champs) == 1 else ' are in as two' if len(low_champs) == 2 else ' are in as some')
                         + ' of the five highest-ranked conference champions.')
        groups = [{'t': 'Automatic bids', 'sub': f'{len(autos)} teams' if projection or protocol26 else 'Five highest-ranked conference champions',
                   'note': ' '.join(n for n in notes if 'misses out' not in n), 'rows': [row(t) for t in autos]},
                  {'t': 'At-large', 'sub': f'{len(at)} teams', 'note': '',
                   'rows': [row(t, 'Last four in' if t in last_in else '') for t in at]}]
        outs['note'] = ' '.join(n for n in notes if 'misses out' in n)
        groups.append(outs)
        lede = ('Conference champions and Notre Dame earn automatic bids, the next highest-ranked teams fill the field, and seeding follows the ranking.'
                if projection or protocol26 else 'The five highest-ranked conference champions earn automatic bids and the next seven highest-ranked teams are at-large.')
    groups = [g for g in groups if g['rows']]
    if rk:
        lede += (' Each team’s committee rank links to its row in the CFP rankings.' if projection
                 else ' Each team’s committee rank links to its row in that season’s CFP rankings.')
    if projection:
        src_h = (f"Seeded from the committee’s Week {rk_week} ranking" if projection[0]['poll'] == 'CFP' and rk_week
                 else 'Seeded from the AP poll until the committee ranks')
        src_s = ('Nobody has been seeded yet. This is the field that ranking would make under the 2026 protocol; '
                 'the first round is set and every round after it stays open.')
    elif four_team:
        src_h = f"Picked by the committee’s final {season} ranking"
        src_s = ('The four-team playoff, 2014 to 2023: the top four ranked teams met in the semifinals, '
                 '1 v 4 and 2 v 3, and the winners played for the title.')
    elif season >= 2026:
        src_h = f"Seeded by the committee’s final {season} ranking"
        src_s = ('Twelve teams: the four power-conference champions, the highest-ranked Group of Six team and '
                 'Notre Dame if it ranks in the top 12 get automatic bids, and the next highest-ranked teams '
                 'fill the field. Seeding follows the ranking, so the four highest-ranked teams took the byes.')
    else:
        src_h = f"Seeded by the committee’s final {season} ranking"
        src_s = ('Twelve teams: the five highest-ranked conference champions and the next seven highest-ranked teams. '
                 + ('The four highest-ranked champions took the byes.' if season < 2025 else 'The four highest-ranked teams took the byes.'))
    return {'groups': groups, 'lede': lede, 'ranked': bool(rk), 'src_h': src_h, 'src_s': src_s,
            'go': (('Open the CFP rankings' if projection else f'Open the {season} CFP rankings') if rk
                   else f'Open the {season} rankings'),
            'go_href': f'/rankings?season={season}' + ('&poll=cfp' if rk else '')}


@app.route('/bracket')
@cache.cached(timeout=21600, query_string=True)
def bracket_page():
    season = requested_season()
    conn = get_db()
    try:
        cursor = conn.cursor()

        # Seasons with stored committee seeds (backfill/backfill_cfp.py) drive the
        # selector — the CFP itself predates our data, which starts 2016.
        try:
            cursor.execute('SELECT DISTINCT season FROM cfp_seeds ORDER BY season DESC')
            bracket_seasons = [r[0] for r in cursor.fetchall()]
        except Exception:
            conn.rollback()
            bracket_seasons = [s for s in get_available_seasons() if s >= FIRST_12_TEAM_SEASON]
        # A season the committee hasn't seeded yet gets a projection rather than
        # a dead end. Which season that is has to be decided independently of
        # the one being viewed: adding it only while you were already on it put
        # 2026 in the dropdown on the 2026 page and nowhere else, so switching
        # to 2025 dropped the option and stranded you on a past season.
        proj_season = None
        if CURRENT_SEASON not in bracket_seasons and CURRENT_SEASON >= FIRST_12_TEAM_SEASON:
            cursor.execute('SELECT 1 FROM ap_rankings WHERE season = %s LIMIT 1',
                           (CURRENT_SEASON,))
            if cursor.fetchone():
                proj_season = CURRENT_SEASON
                bracket_seasons = sorted(set(bracket_seasons) | {proj_season},
                                         reverse=True)

        projection, proj_seeds, cfp_board = [], {}, []
        if season == proj_season:
            proj_seeds, projection, cfp_board = _project_cfp_field(cursor, season)
            if cfp_board:
                cursor.execute('SELECT name, COALESCE(logo_dark, logo) FROM teams WHERE name = ANY(%s)',
                               ([b['team'] for b in cfp_board],))
                logos = dict(cursor.fetchall())
                for b in cfp_board:
                    b['logo'] = logos.get(b['team'])

        if bracket_seasons and season not in bracket_seasons:
            return render_template('bracket.html', unsupported_season=season,
                                   season=season, bracket_seasons=bracket_seasons,
                                   four_team=False, bracket=None, champion=None, field=None, projection=[])

        four_team = season < FIRST_12_TEAM_SEASON

        # Seeds come from the stored selection-day committee ranking — the
        # final AP poll can't seed a bracket (it re-ranks after the playoff,
        # which is exactly how the 2024 bracket ended up scrambled).
        seeds, bowls = {}, {}
        if projection:
            seeds = proj_seeds
        else:
            try:
                cursor.execute('SELECT team, seed FROM cfp_seeds WHERE season = %s', (season,))
                seeds = {r[0]: r[1] for r in cursor.fetchall()}
            except Exception:
                conn.rollback()
            # The quarterfinal bowl each bye seed was sent to on selection day,
            # for the weeks before the playoff games themselves are stored.
            try:
                cursor.execute('SELECT team, bowl FROM cfp_seeds WHERE season = %s AND bowl IS NOT NULL', (season,))
                bowls = dict(cursor.fetchall())
            except Exception:
                conn.rollback()

        cursor.execute('''
            SELECT id, home_team, away_team, home_points, away_points,
                   completed, notes, start_date
            FROM games
            WHERE season = %s
              AND UPPER(season_type) LIKE '%%POSTSEASON%%'
            ORDER BY start_date ASC
        ''', (season,))
        post_games = [{
            'id': r[0], 'home_team': r[1], 'away_team': r[2],
            'home_points': r[3], 'away_points': r[4], 'completed': r[5],
            'notes': r[6] or '', 'start_date': r[7] or '',
        } for r in cursor.fetchall()]
        cfp_games = [g for g in post_games
                     if 'college football playoff' in g['notes'].lower()
                     or 'cfp' in g['notes'].lower()]

        fr_games = [g for g in cfp_games if 'first round' in g['notes'].lower()]
        qf_games = [g for g in cfp_games if 'quarterfinal' in g['notes'].lower()]
        sf_games = [g for g in cfp_games if 'semifinal' in g['notes'].lower()]
        nc_games = [g for g in cfp_games if 'national championship' in g['notes'].lower()]

        # Some early seasons (2016) carry no notes on the semifinal games —
        # recover them structurally: a postseason game between two seeded
        # teams that isn't the championship is a semifinal.
        if four_team and len(sf_games) < 2 and seeds:
            nc_ids = {g['id'] for g in nc_games}
            for g in post_games:
                if g['id'] in nc_ids or g in sf_games:
                    continue
                if g['home_team'] in seeds and g['away_team'] in seeds:
                    sf_games.append(g)

        if not seeds:
            # Fallback: derive from the playoff structure + final AP poll
            cursor.execute('''
                SELECT team, rank FROM ap_rankings
                WHERE season = %s
                ORDER BY (season_type = 'postseason') DESC, week DESC, rank ASC
                LIMIT 25
            ''', (season,))
            poll = cursor.fetchall()
            seeds = _cfp_seed_teams(poll, fr_games, qf_games)
        team_by_seed = {s: t for t, s in seeds.items()}
        field = _bracket_field(cursor, season, seeds, four_team, projection, cfp_board)

        cursor.execute('''
            SELECT name, logo_dark, logo, color, alt_color, abbreviation, conference
            FROM teams WHERE name = ANY(%s)
        ''', (list(seeds.keys()) or [''],))
        teams_map = {r[0]: {
            'name': r[0], 'logo': r[1] or r[2], 'color': r[3] or '#1c9cf0',
            'alt_color': r[4], 'abbreviation': r[5], 'conference': r[6],
        } for r in cursor.fetchall()}
    finally:
        release_db(conn)

    def team_side(name, seed, game, bye=False):
        if name is None:
            return None
        info = teams_map.get(name, {})
        pts = opp_pts = None
        if game:
            if game['home_team'] == name:
                pts, opp_pts = game['home_points'], game['away_points']
            elif game['away_team'] == name:
                pts, opp_pts = game['away_points'], game['home_points']
        decided = bool(game and game['completed'] and pts is not None
                       and opp_pts is not None and pts != opp_pts)
        return {
            'name': name,
            'seed': seed,
            'logo': info.get('logo'),
            'color': info.get('color', '#1c9cf0'),
            'conference': info.get('conference'),
            'abbreviation': info.get('abbreviation'),
            'points': pts,
            'is_winner': decided and pts > opp_pts,
            'is_loser': decided and pts < opp_pts,
            'is_bye': bye,
        }

    def matchup(slot, top_name, top_seed, bottom_name, bottom_seed, game,
                top_bye=False, feed=None, bowl=None):
        winner = _cfp_game_winner(game)
        score = None
        if winner and game:
            hi, lo = sorted((game['home_points'], game['away_points']), reverse=True)
            score = f'{hi}-{lo}'
        return {
            'slot': slot,
            'top': team_side(top_name, top_seed, game, bye=top_bye),
            'bottom': team_side(bottom_name, bottom_seed, game),
            'winner': winner,
            'score': score,
            'game_id': game['id'] if game else None,
            'completed': bool(game and game['completed']),
            'live': _cfp_game_is_live(game),
            'venue': _cfp_bowl_label(game['notes'] if game else bowl),
            # What an undecided bottom slot is waiting for, where the bracket
            # knows it: a quarterfinal's opponent comes from one named
            # first-round pairing, so the card can say "Winner of 8/9" instead
            # of printing a ninth identical TBD.
            'feed': feed,
        }

    if four_team:
        # 4-team era (2016-23): two semifinals (1v4, 2v3) and the championship.
        semifinals = []
        for slot, hi, lo in (('SF1', 1, 4), ('SF2', 2, 3)):
            t_hi, t_lo = team_by_seed.get(hi), team_by_seed.get(lo)
            game = _cfp_find_game(sf_games, t_hi, t_lo) or _cfp_find_game(sf_games, t_hi)
            semifinals.append(matchup(slot, t_hi, hi, t_lo, lo, game))
        t_left = semifinals[0]['winner']
        t_right = semifinals[1]['winner']
        nc_game = _cfp_find_game(nc_games, t_left, t_right) or \
            (nc_games[0] if nc_games else None)
        championship = matchup('NC', t_left, seeds.get(t_left),
                               t_right, seeds.get(t_right), nc_game)
        champion = None
        if championship['winner']:
            champion = team_side(championship['winner'],
                                 seeds.get(championship['winner']), nc_game)
        bracket = {'round1': [], 'quarterfinals': [],
                   'semifinals': semifinals, 'championship': championship}
        return render_template('bracket.html', bracket=bracket,
                               season=season, bracket_seasons=bracket_seasons,
                               four_team=True, projection=projection, field=field, champion=champion)

    # First round — slot letter, high seed, low seed
    round1 = []
    for slot, hi, lo in (('A', 8, 9), ('B', 5, 12), ('C', 6, 11), ('D', 7, 10)):
        t_hi, t_lo = team_by_seed.get(hi), team_by_seed.get(lo)
        round1.append(matchup(slot, t_hi, hi, t_lo, lo,
                              _cfp_find_game(fr_games, t_hi, t_lo)))
    r1_by_slot = {m['slot']: m for m in round1}

    # Quarterfinals — bye seed on top, first-round winner below
    quarterfinals = []
    for slot, bye_seed, feed_slot in (('QF1', 1, 'A'), ('QF2', 4, 'B'),
                                      ('QF3', 2, 'D'), ('QF4', 3, 'C')):
        bye_team = team_by_seed.get(bye_seed)
        adv = r1_by_slot[feed_slot]['winner']
        game = _cfp_find_game(qf_games, bye_team, adv) or \
            _cfp_find_game(qf_games, bye_team)
        feed_hi, feed_lo = _CFP_FEED_BY_BYE[bye_seed]
        quarterfinals.append(matchup(slot, bye_team, bye_seed, adv,
                                     seeds.get(adv), game, top_bye=True,
                                     feed=f'Winner of {feed_hi}/{feed_lo}', bowl=bowls.get(bye_team)))
    qf_by_slot = {m['slot']: m for m in quarterfinals}

    # Semifinals — winners of the paired quarterfinals
    semifinals = []
    for slot, top_feed, bottom_feed in (('SF1', 'QF1', 'QF2'),
                                        ('SF2', 'QF3', 'QF4')):
        t_top = qf_by_slot[top_feed]['winner']
        t_bot = qf_by_slot[bottom_feed]['winner']
        game = _cfp_find_game(sf_games, t_top, t_bot)
        semifinals.append(matchup(slot, t_top, seeds.get(t_top),
                                  t_bot, seeds.get(t_bot), game))

    # Championship
    t_left = semifinals[0]['winner']
    t_right = semifinals[1]['winner']
    nc_game = _cfp_find_game(nc_games, t_left, t_right)
    championship = matchup('NC', t_left, seeds.get(t_left),
                           t_right, seeds.get(t_right), nc_game)

    champion = None
    if championship['winner']:
        champion = team_side(championship['winner'],
                             seeds.get(championship['winner']), nc_game)

    bracket = {
        'round1': round1,
        'quarterfinals': quarterfinals,
        'semifinals': semifinals,
        'championship': championship,
    }
    return render_template('bracket.html', bracket=bracket,
                           season=season, bracket_seasons=bracket_seasons,
                           four_team=False, projection=projection, field=field, champion=champion)



# ── Season simulator ─────────────────────────────────────────────────────────
# The numbers come from pipeline/simulate_season.py (weekly, after the Savant
# Forecast refresh), stored in pool_store; the page only reads them.
SIM_CONF_SHORT = {'FBS Independents': 'Independent', 'American Athletic': 'American',
                  'Conference USA': 'C-USA', 'Mid-American': 'MAC'}


@app.route('/simulator')
@cache.cached(timeout=3600)
def simulator():
    season = current_cfb_season()
    sim = _pool_store_get(f'simulator:{season}')
    teams, field, bids = [], [], []
    if sim:
        conn = get_db()
        try:
            cur = conn.cursor()
            cur.execute('SELECT name, COALESCE(logo_dark, logo), color FROM teams')
            meta = {n: (lg, c) for n, lg, c in cur.fetchall()}
        finally:
            release_db(conn)
        for r in sim['teams']:
            lg, c = meta.get(r['team'], (None, None))
            teams.append(dict(r, logo=lg, color=team_hex(c, '#5d6268'),
                              conf_short=SIM_CONF_SHORT.get(r['conf'], r['conf']),
                              independent=r['conf'] == 'FBS Independents'))
        # The most likely field: the twelve likeliest teams, in their average seed.
        field = sorted(teams[:12], key=lambda t: t['mean_seed'] or 99)
        totals = {}
        for t in teams:
            totals[t['conf']] = totals.get(t['conf'], 0) + t['cfp']
        top = max(totals.values()) or 1
        bids = [dict(conf=SIM_CONF_SHORT.get(c, c), bids=v, pct=v / top * 100)
                for c, v in sorted(totals.items(), key=lambda kv: -kv[1]) if v >= .05]
    ran = None
    if sim and sim.get('ran_at'):
        d = datetime.datetime.fromisoformat(sim['ran_at'])
        ran = f"{d:%B} {d.day}"
    return render_template('simulator.html', season=season, sim=sim, teams=teams,
                           field=field, bids=bids, ran=ran,
                           locks=sum(1 for t in teams if t['cfp'] >= .95),
                           bubble=sum(1 for t in teams if .25 <= t['cfp'] < .95))

# Player Explorer — per position-group scatter axes. Values are raw stats
# read from the same pools used for percentiles; categories match the hero
# cards. (key, label, category, stat_type, invert, decimals, unit)
EXPLORER_PLAYER_SPEC = {
    'QB': {'label': 'Quarterbacks', 'peer': ['QB'], 'axes': [
        ('pass_yds', 'Passing Yards',   'passing',  'YDS', False, 0, ''),
        ('pass_td',  'Passing TDs',     'passing',  'TD',  False, 0, ''),
        ('comp_pct', 'Completion %',    'passing',  'PCT', False, 1, '%'),
        ('ypa',      'Yards / Attempt', 'passing',  'YPA', False, 1, ''),
        ('interceptions', 'Interceptions', 'passing', 'INT', True, 0, ''),
        ('rush_yds', 'Rushing Yards',   'rushing',  'YDS', False, 0, ''),
        ('epa',      'EPA / Play',      'ppa', 'avg_ppa_all', False, 3, ''),
    ]},
    'RB': {'label': 'Running Backs', 'peer': ['RB', 'HB', 'FB'], 'axes': [
        ('rush_yds', 'Rushing Yards',   'rushing',  'YDS', False, 0, ''),
        ('rush_td',  'Rushing TDs',     'rushing',  'TD',  False, 0, ''),
        ('carries',  'Carries',         'rushing',  'CAR', False, 0, ''),
        ('ypc',      'Yards / Carry',   'rushing',  'YPC', False, 1, ''),
        ('rec_yds',  'Receiving Yards', 'receiving','YDS', False, 0, ''),
        ('receptions','Receptions',     'receiving','REC', False, 0, ''),
        ('epa',      'EPA / Play',      'ppa', 'avg_ppa_all', False, 3, ''),
    ]},
    'WR': {'label': 'Receivers (WR)', 'peer': ['WR'], 'axes': [
        ('rec_yds',  'Receiving Yards', 'receiving','YDS', False, 0, ''),
        ('rec_td',   'Receiving TDs',   'receiving','TD',  False, 0, ''),
        ('receptions','Receptions',     'receiving','REC', False, 0, ''),
        ('ypr',      'Yards / Reception','receiving','AVG',False, 1, ''),
        ('epa',      'EPA / Play',      'ppa', 'avg_ppa_all', False, 3, ''),
    ]},
    'TE': {'label': 'Tight Ends', 'peer': ['TE'], 'axes': [
        ('rec_yds',  'Receiving Yards', 'receiving','YDS', False, 0, ''),
        ('rec_td',   'Receiving TDs',   'receiving','TD',  False, 0, ''),
        ('receptions','Receptions',     'receiving','REC', False, 0, ''),
        ('ypr',      'Yards / Reception','receiving','AVG',False, 1, ''),
        ('epa',      'EPA / Play',      'ppa', 'avg_ppa_all', False, 3, ''),
    ]},
    # No EPA/Play axis for defensive groups — player_ppa only covers offensive
    # skill positions, so it would be an always-empty axis (and a blank default).
    'DL': {'label': 'Defensive Line', 'peer': ['DE','DT','NT','DL','EDGE'], 'axes': [
        ('tackles',  'Total Tackles',   'defensive','TOT', False, 0, ''),
        ('tfl',      'Tackles for Loss','defensive','TFL', False, 1, ''),
        ('sacks',    'Sacks',           'defensive','SACKS',False,1, ''),
    ]},
    'LB': {'label': 'Linebackers', 'peer': ['LB','ILB','OLB','MLB'], 'axes': [
        ('tackles',  'Total Tackles',   'defensive','TOT', False, 0, ''),
        ('tfl',      'Tackles for Loss','defensive','TFL', False, 1, ''),
        ('sacks',    'Sacks',           'defensive','SACKS',False,1, ''),
    ]},
    'DB': {'label': 'Defensive Backs', 'peer': ['CB','S','SS','FS','SAF','DB'], 'axes': [
        ('tackles',  'Total Tackles',   'defensive','TOT', False, 0, ''),
        ('interceptions','Interceptions','defensive','INT',False, 0, ''),
        ('pd',       'Passes Defended', 'defensive','PD',  False, 0, ''),
        ('tfl',      'Tackles for Loss','defensive','TFL', False, 1, ''),
    ]},
}

_DEF_WIDE = ['DE','DT','NT','DL','EDGE','LB','ILB','OLB','MLB']
_RB_REC_WIDE = ['WR','TE','RB','HB','FB']


EXPLORER_TOP_N = (100, 150, 200, 300)

# What the top slice is ranked on, said the way a reader would say it.
EXPLORER_RANK_LABEL = {
    'ATT': 'pass attempts', 'CAR': 'carries', 'REC': 'receptions', 'TOT': 'tackles',
}


def _explorer_player_scope(cursor, group, season, qualified_only=True, top_n=150):
    """The national top `top_n` of a position group, with their raw values for
    the group's scatter axes.

    It used to be scoped to one conference, because an entire FBS position group
    is too dense to read and too heavy to ship. Ranking nationally by the
    group's own counting stat — pass attempts for quarterbacks, carries for
    backs, receptions for receivers — gets both: the players anyone opens this
    chart to look at, and a payload that is smaller than a conference's worth of
    everybody. Reuses the persisted percentile pools, so this stays cheap."""
    spec = EXPLORER_PLAYER_SPEC[group]
    peer = spec['peer']
    cat_pools, need_ppa = {}, False
    for _k, _l, cat, _st, _inv, _dp, _u in spec['axes']:
        if cat == 'ppa':
            need_ppa = True
        elif cat not in cat_pools:
            cat_pools[cat] = _fetch_stats_pool(cursor, cat, peer, season)
    ppa_pool = _fetch_ppa_pool(cursor, peer, season) if need_ppa else {}

    qcat = QUAL_SOURCE_CATEGORY[group]
    qstat, qmin = _qual_threshold(group, qcat, season)
    qpool = cat_pools.get(qcat) or _fetch_stats_pool(cursor, qcat, peer, season)
    qualified = {pid for pid, d in qpool.items() if (d.get(qstat) or 0) >= qmin}

    pids = set(ppa_pool)
    for cp in cat_pools.values():
        pids |= set(cp)
    if qualified_only:
        pids &= qualified
    if not pids:
        return []

    # National, but not everybody: rank on the group's counting stat and keep
    # the top slice. This is the one filter that decides both what is worth
    # plotting and how much has to be sent, so it happens before anything else
    # is looked up — the metadata query below then only touches the survivors.
    ranked = sorted(pids, key=lambda pid: (qpool.get(pid, {}).get(qstat) or 0), reverse=True)
    if top_n:
        ranked = ranked[:top_n]
    pids = set(ranked)

    int_pids = [int(p) for p in pids if str(p).lstrip('-').isdigit()]
    cursor.execute('''
        SELECT p.id, p.first_name, p.last_name, p.team, p.headshot,
               t.logo_dark, t.color, t.conference
        FROM players p LEFT JOIN teams t ON t.name = p.team
        WHERE p.id = ANY(%s)
    ''', (int_pids,))
    meta = {str(r[0]): r for r in cursor.fetchall()}

    out = []
    for pid in ranked:
        m = meta.get(str(pid))
        if not m or not (m[1] or m[2]):
            continue
        stats = {}
        for key, _l, cat, st, _inv, dp, _u in spec['axes']:
            src = ppa_pool if cat == 'ppa' else cat_pools[cat]
            v = src.get(pid, {}).get(st)
            stats[key] = round(v, dp) if v is not None else None
        # Through the same-origin proxy, and it has to be. Plotly requests
        # everything in `layout.images` with crossOrigin set — it prepares them
        # for canvas export whether or not the page ever exports — and the R2
        # bucket sends no CORS headers, so loading them directly fails outright
        # with ERR_FAILED and the chart draws with no faces at all. Tried it;
        # that is what happens. It goes through explorer_face (/img/c/...webp),
        # not /img-proxy, so Cloudflare caches it at the edge.
        # 128px: the markers draw at ~30 CSS px and the hover copy at roughly
        # double that, so this still has headroom on a 2x display while cutting
        # a 275KB source to about 3KB as WebP.
        headshot = explorer_face_url(m[4]) if m[4] else None
        out.append({
            'id': int(pid), 'name': f'{m[1] or ""} {m[2] or ""}'.strip(),
            'team': m[3] or '', 'headshot': headshot, 'logo': m[5],
            'color': m[6] or '#888', 'conf': m[7] or '',
            'qualified': pid in qualified,
            'url': player_url(int(pid), season), 'stats': stats,
        })
    return out




# ── Head-to-head matchup lookup (Explorer scope=matchup) ────────────────────
# The series data and a detail page (/rivalry/<a>/<b>) already existed and work
# for ANY pair, not just curated rivalries — there was simply no way to reach
# one unless the pair was in the `rivalries` table. This is the missing search.
MATCHUP_WINDOW_YEARS = 10


def _matchup_teams(cursor):
    """Every team that has actually appeared in a game, for the pickers.

    Sourced from `games` rather than `teams` so the list can't offer a matchup
    that returns nothing: `teams` carries FCS and defunct programs we hold no
    schedule for."""
    cursor.execute('''
        SELECT t.name, t.logo_dark, t.conference
        FROM teams t
        WHERE EXISTS (SELECT 1 FROM games g
                      WHERE g.home_team = t.name OR g.away_team = t.name)
        ORDER BY t.name
    ''')
    return [{'name': r[0], 'logo': r[1], 'conference': r[2] or ''}
            for r in cursor.fetchall()]


def _matchup_date(raw):
    """games.start_date is stored as TEXT, not a timestamp, so it arrives as a
    string like '2016-10-08 16:00:00+00:00'. Take the date part and format it;
    anything unparseable degrades to the raw date rather than blanking out."""
    if not raw:
        return ''
    head = str(raw)[:10]
    try:
        return datetime.datetime.strptime(head, '%Y-%m-%d').strftime('%b %-d, %Y')
    except ValueError:
        return head


def _matchup_meetings(cursor, team_a, team_b, min_season=None):
    """Completed meetings between two teams, NEWEST FIRST.

    Newest-first is what _rivalry_series() needs to walk the current streak; the
    template reverses it for the chronological list."""
    sql = '''
        SELECT g.id, g.home_team, g.away_team, g.home_points, g.away_points,
               g.week, g.season, g.season_type, g.notes, g.start_date
        FROM games g
        WHERE ((g.home_team = %s AND g.away_team = %s)
            OR (g.home_team = %s AND g.away_team = %s))
          AND g.completed = 1
          AND g.home_points IS NOT NULL AND g.away_points IS NOT NULL
    '''
    params = [team_a, team_b, team_b, team_a]
    if min_season is not None:
        sql += ' AND g.season >= %s'
        params.append(min_season)
    sql += ' ORDER BY g.start_date DESC NULLS LAST, g.season DESC'
    cursor.execute(sql, params)

    out = []
    for r in cursor.fetchall():
        hp, ap = r[3], r[4]
        g = {
            'id': r[0], 'home_team': r[1], 'away_team': r[2],
            'home_pts': hp, 'away_pts': ap, 'week': r[5], 'season': r[6],
            'season_type': r[7], 'notes': r[8],
            'date': _matchup_date(r[9]),
            'winner': (r[1] if hp > ap else r[2]) if hp != ap else None,
            'margin': abs(hp - ap),
        }
        # Rendered from A's point of view throughout, so the list reads as one
        # team's story rather than flipping every time the venue changes.
        g['a_pts'] = hp if r[1] == team_a else ap
        g['b_pts'] = ap if r[1] == team_a else hp
        g['a_home'] = r[1] == team_a
        out.append(g)
    return out


def _explorer_matchup(cursor, season):
    """Resolve the ?a=/?b=/?win= matchup query into template context."""
    teams = _matchup_teams(cursor)
    names = {t['name'] for t in teams}

    a = (request.args.get('a') or '').strip()
    b = (request.args.get('b') or '').strip()
    win = request.args.get('win', str(MATCHUP_WINDOW_YEARS))
    if win != 'all':
        win = str(MATCHUP_WINDOW_YEARS)

    ctx = {'mu_teams': teams, 'mu_a': None, 'mu_b': None, 'mu_win': win,
           'mu_error': None, 'mu_games': [], 'mu_series': None,
           'mu_window_label': None, 'mu_older': 0, 'mu_stats': None,
           # The first season we hold games for, which is NOT the window start —
           # the empty state has to name the real limit of the data.
           'mu_earliest': _matchup_earliest_season(cursor)}

    if not a and not b:
        return ctx
    # A half-filled form is the normal state between the two picks, not an
    # error — say nothing and let them finish.
    if not a or not b:
        ctx['mu_a'], ctx['mu_b'] = (a or None), (b or None)
        return ctx
    if a == b:
        ctx['mu_error'] = "Pick two different teams."
        return ctx
    for name in (a, b):
        if name not in names:
            ctx['mu_error'] = f"No team called “{name}”. Try the search above."
            return ctx

    earliest = ctx['mu_earliest']
    min_season = None
    if win != 'all':
        min_season = season - MATCHUP_WINDOW_YEARS + 1
        # Never advertise a window wider than the data behind it.
        ctx['mu_window_label'] = f"{max(min_season, earliest)}–{season}"
    else:
        ctx['mu_window_label'] = f"{earliest}–{season}"

    games = _matchup_meetings(cursor, a, b, min_season)
    if min_season is not None:
        older = _matchup_meetings(cursor, a, b)
        ctx['mu_older'] = len(older) - len(games)

    ctx.update(mu_a=a, mu_b=b, mu_games=games,
               mu_series=_rivalry_series(games, a, b),
               mu_stats=_matchup_stats(games, a))

    cursor.execute('SELECT name, logo_dark, color FROM teams WHERE name IN (%s, %s)', (a, b))
    info = {r[0]: {'logo': r[1], 'color': r[2]} for r in cursor.fetchall()}
    ctx['mu_a_logo'] = info.get(a, {}).get('logo')
    ctx['mu_b_logo'] = info.get(b, {}).get('logo')
    ctx['mu_a_color'] = info.get(a, {}).get('color') or '#1c9cf0'
    ctx['mu_b_color'] = info.get(b, {}).get('color') or '#9aa0a6'
    return ctx


def _matchup_earliest_season(cursor):
    cursor.execute('SELECT MIN(season) FROM games WHERE completed = 1')
    row = cursor.fetchone()
    return row[0] if row and row[0] else CURRENT_SEASON


def _matchup_stats(games, team_a):
    """Summary figures for the meetings in view, from A's perspective."""
    if not games:
        return None
    margins = [g['margin'] for g in games]
    return {
        'avg_margin': round(sum(margins) / len(margins), 1),
        'avg_total': round(sum(g['home_pts'] + g['away_pts'] for g in games) / len(games), 1),
        'biggest': max(games, key=lambda g: g['margin']),
        'closest': min(games, key=lambda g: g['margin']),
        # games is newest-first, so the first row is the most recent meeting.
        'last': games[0],
        'a_home_wins': sum(1 for g in games if g['a_home'] and g['winner'] == team_a),
        'a_away_wins': sum(1 for g in games if not g['a_home'] and g['winner'] == team_a),
    }


@app.route('/explorer')
@cache.cached(timeout=21600, query_string=True)
def explorer():
    """Stat Explorer: teams or players plotted by two selectable stats, with
    each team logo / player headshot as the marker. Team mode adds an optional
    bubble-size dimension. All values ship
    with the page so axis switching is instant; season/scope/position reload."""
    season = requested_season()
    scope = request.args.get('scope', 'team')
    if scope not in ('team', 'player', 'matchup'):
        scope = 'team'

    if scope == 'matchup':
        conn = get_db()
        try:
            ctx = _explorer_matchup(conn.cursor(), season)
        finally:
            release_db(conn)
        return render_template('explorer.html', scope='matchup', season=season,
                               available_seasons=get_available_seasons(),
                               land=_explorer_landscape(season),
                               window_years=MATCHUP_WINDOW_YEARS, **ctx)

    if scope == 'player':
        group = request.args.get('pos', 'QB').upper()
        if group not in EXPLORER_PLAYER_SPEC:
            group = 'QB'
        qualified_only = request.args.get('qual', '1') != '0'
        # National now, ranked by the group's counting stat and cut to a top
        # slice — the conference filter it replaces existed only because a whole
        # FBS position group was too dense to plot and too heavy to ship.
        try:
            top_n = int(request.args.get('top', 150))
        except (TypeError, ValueError):
            top_n = 150
        if top_n not in EXPLORER_TOP_N:
            top_n = 150
        conn = get_db()
        try:
            cursor = conn.cursor()
            players_data = _explorer_player_scope(cursor, group, season,
                                                  qualified_only, top_n)
            qcat = QUAL_SOURCE_CATEGORY[group]
            rank_stat, _ = _qual_threshold(group, qcat, season)
        finally:
            release_db(conn)
        axes_meta = [{'key': k, 'label': l, 'invert': inv, 'dp': dp, 'unit': u}
                     for k, l, _c, _s, inv, dp, u in EXPLORER_PLAYER_SPEC[group]['axes']]
        groups_meta = [{'key': g, 'label': EXPLORER_PLAYER_SPEC[g]['label']}
                       for g in EXPLORER_PLAYER_SPEC]
        return render_template('explorer.html', scope='player',
                               players_data=players_data, player_axes=axes_meta,
                               player_group=group, player_groups=groups_meta,
                               player_top=top_n, player_top_opts=list(EXPLORER_TOP_N),
                               player_rank_stat=EXPLORER_RANK_LABEL.get(rank_stat, rank_stat),
                               qualified_only=qualified_only, land=_explorer_landscape(season),
                               season=season, available_seasons=get_available_seasons())

    conn = get_db()
    try:
        cursor = conn.cursor()
        # savant_ratings is the FBS roll call for a season (computed for every
        # team, every loaded year), so it anchors the join.
        cursor.execute('''
            SELECT sv.team, t.logo_dark, t.conference,
                   sv.net_rating, sv.off_rating, sv.def_rating,
                   sp.rating, sp.offense_rating, sp.defense_rating, sp.special_teams_rating,
                   ta.off_ppa, ta.def_ppa, ta.off_success_rate, ta.def_success_rate,
                   ta.off_explosiveness, ta.def_havoc_total,
                   pg.ppg_for, pg.ppg_against,
                   sv.sos, ta.off_scoring_opps, tst.off_plays,
                   -- Run/pass splits for the identity chart. team_advanced has
                   -- no play-type breakdown; team_stats is the only table that
                   -- carries one, on both sides of the ball.
                   tst.off_rushing_plays_ppa, tst.off_passing_plays_ppa,
                   tst.off_rushing_success_rate, tst.off_passing_success_rate,
                   tst.off_rushing_explosiveness, tst.off_passing_explosiveness,
                   tst.def_rushing_plays_ppa, tst.def_passing_plays_ppa,
                   tst.def_rushing_success_rate, tst.def_passing_success_rate,
                   tst.def_rushing_explosiveness, tst.def_passing_explosiveness,
                   -- Roster talent lags a season behind ratings (the composite
                   -- publishes once a year), so take the latest at or before.
                   tal.talent
            FROM savant_ratings sv
            JOIN teams t ON t.name = sv.team
            LEFT JOIN sp_ratings sp ON sp.team = sv.team AND sp.season = sv.season
            LEFT JOIN team_advanced ta ON ta.team = sv.team AND ta.season = sv.season
            LEFT JOIN team_stats tst ON tst.team = sv.team AND tst.season = sv.season
            LEFT JOIN team_talent tal ON tal.team = sv.team
                 AND tal.season = (SELECT MAX(season) FROM team_talent WHERE season <= sv.season)
            LEFT JOIN (
                SELECT tm, AVG(pf)::float AS ppg_for, AVG(pa)::float AS ppg_against
                FROM (
                    SELECT home_team AS tm, home_points AS pf, away_points AS pa
                    FROM games WHERE season = %s AND completed = 1
                    UNION ALL
                    SELECT away_team, away_points, home_points
                    FROM games WHERE season = %s AND completed = 1
                ) g GROUP BY tm
            ) pg ON pg.tm = sv.team
            WHERE sv.season = %s
              -- savant covers FCS opponents that show up in drives data;
              -- SP+ is FBS-only per season, so it is the realignment-correct
              -- FBS filter (an FCS-era Sam Houston stays out of 2019)
              AND sp.rating IS NOT NULL
        ''', (season, season, season))

        def _r(v, nd=2):
            return round(v, nd) if v is not None else None

        teams_data = []
        for (name, logo, conf, net_sv, off_sv, def_sv,
             sp_all, sp_off, sp_def, sp_st,
             off_ppa, def_ppa, off_sr, def_sr, off_expl, havoc,
             ppg_for, ppg_against, sos, scoring_opps, plays,
             o_rush_ppa, o_pass_ppa, o_rush_sr, o_pass_sr, o_rush_ex, o_pass_ex,
             d_rush_ppa, d_pass_ppa, d_rush_sr, d_pass_sr, d_rush_ex, d_pass_ex,
             talent) in cursor.fetchall():
            teams_data.append({
                'name': name, 'slug': slugify_team(name),
                'url': team_url(name, season),
                'logo': logo, 'conf': conf,
                'stats': {
                    'net_savant': _r(net_sv), 'off_savant': _r(off_sv), 'def_savant': _r(def_sv),
                    'sp_overall': _r(sp_all), 'sp_off': _r(sp_off),
                    'sp_def': _r(sp_def), 'sp_st': _r(sp_st),
                    'off_ppa': _r(off_ppa, 3), 'def_ppa': _r(def_ppa, 3),
                    'off_sr': _r(off_sr * 100, 1) if off_sr is not None else None,
                    'def_sr': _r(def_sr * 100, 1) if def_sr is not None else None,
                    'off_expl': _r(off_expl, 3),
                    'def_havoc': _r(havoc * 100, 1) if havoc is not None else None,
                    'ppg_for': _r(ppg_for, 1), 'ppg_against': _r(ppg_against, 1),
                    'talent': _r(talent, 0),
                },
                # Run/pass identity: [rush, pass] per side per metric, so the
                # chart can switch lens without another request. Rates are
                # scaled to percentages to match the other success-rate axes.
                'split': {
                    'off_ppa':  [_r(o_rush_ppa, 3), _r(o_pass_ppa, 3)],
                    'def_ppa':  [_r(d_rush_ppa, 3), _r(d_pass_ppa, 3)],
                    'off_sr':   [_r(o_rush_sr * 100, 1) if o_rush_sr is not None else None,
                                 _r(o_pass_sr * 100, 1) if o_pass_sr is not None else None],
                    'def_sr':   [_r(d_rush_sr * 100, 1) if d_rush_sr is not None else None,
                                 _r(d_pass_sr * 100, 1) if d_pass_sr is not None else None],
                    'off_expl': [_r(o_rush_ex, 3), _r(o_pass_ex, 3)],
                    'def_expl': [_r(d_rush_ex, 3), _r(d_pass_ex, 3)],
                },
                # Bubble-size dimensions (optional third axis)
                'size': {
                    'sos': _r(sos, 2), 'scoring_opps': _r(scoring_opps, 1),
                    'plays': _r(plays, 0),
                },
            })
        cursor.execute('SELECT MAX(season) FROM team_talent WHERE season <= %s', (season,))
        talent_season = cursor.fetchone()[0]
    finally:
        release_db(conn)
    return render_template('explorer.html', scope='team', teams_data=teams_data, season=season,
                           talent_season=talent_season, land=_explorer_landscape(season),
                           available_seasons=get_available_seasons())


@data_cache.memoize(timeout=21600)
def _explorer_landscape(season):
    """The landscape charts under every explorer mode (landscape.py). Cached on
    its own: three modes and every axis choice share one copy per season."""
    conn = get_db()
    try:
        cursor = conn.cursor()
        return landscape.build(cursor, season, _team_confs_for_season(cursor, season))
    finally:
        release_db(conn)


# ── Canonical URLs ───────────────────────────────────────────────────────────
# Every filter this site offers is a query string — ?season=, ?conf=, ?sort=,
# ?view=, ?page= — so a single leaderboard is reachable at hundreds of URLs
# carrying near-identical content. robots.txt already keeps crawlers out of that
# space, but robots is about crawling, not indexing: a disallowed URL that
# someone links to can still surface. A canonical is the part that consolidates
# the signals onto one address, which is what the query-string variants of a
# page should all resolve to.
#
# The host is pinned as well as the path. A Render service answers on its own
# onrender.com hostname alongside the real domain, and left alone that is the
# same site indexed twice.
CANONICAL_HOST = os.environ.get('CANONICAL_HOST', 'saturdaysavant.com')


@app.template_global()
def site_origin():
    """scheme://host for the canonical version of this site."""
    host = request.host
    if host.startswith(('localhost', '127.0.0.1')):
        return f"http://{host}"
    return f"https://{CANONICAL_HOST}"


@app.template_global()
def canonical_url():
    """This page's one address: canonical host, path only, no query string."""
    return f"{site_origin()}{request.path}"


# ── /performances: Savant Player Performance Ratings ─────────────────────
# One QB, RB, WR or TE game on a 0-10 scale (lib/performance.py), from
# player_game_ratings, which the weekly pipeline fills. The scale's anchors were
# calibrated on 2026 and the ratings exist for 2026 only.
PERF_SEASON = 2026
PERF_POS = ('all', 'QB', 'RB', 'WR', 'TE')
PERF_WINDOWS = {'7': 7, '30': 30, 'season': None}
PERF_DEFAULTS = {'view': 'games', 'pos': 'all', 'window': 'season'}
PERF_LIMIT = 50


def _perf_deep(hex_color, t, cap):
    """shade(hex_color, t), taken deeper only until its luminance is <= cap,
    so the card's text keeps 4.5:1 on every team's colours."""
    while _srgb_lum(_to_rgb(shade(hex_color, t))) > cap and t < 0.97:
        t += 0.01
    return shade(hex_color, t)


def perf_grad(c1, c2):
    """The player page's header gradient (primary left, second colour right),
    capped for text: #c4c8cc clears 4.5:1 at <= .0889, the W/L line at the
    30% stop needs .03, and the 0% stop .06."""
    c1, c2 = team_hex(c1, '#334155'), team_hex(c2, '#0f1e3a')
    return (f'linear-gradient(100deg, {_perf_deep(c1, .45, .06)} 0%, {_perf_deep(c1, .72, .03)} 30%, #121013 55%, '
            f'{_perf_deep(c2, .78, .0889)} 85%, {_perf_deep(c2, .62, .0889)} 100%)')


def perf_bar(rating, color):
    """A 0-10 bar in the team's primary; a dark primary glows in its own colour."""
    c = team_hex(color, '#9aa0a6')
    glow = f'; box-shadow: 0 0 8px {c}' if _srgb_lum(_to_rgb(c)) < .03 else ''
    return f'width: {float(rating) * 10:.0f}%; background: {c}{glow}'


def _perf_span(a, b):
    if a == b:
        return f'{b:%b} {b.day}'
    if (a.year, a.month) == (b.year, b.month):
        return f'{a:%b} {a.day}–{b.day}'
    return f'{a:%b} {a.day} – {b:%b} {b.day}'


def _perf_score(result):
    """'W 42-35' (the higher score first) -> ('W', mine, theirs)."""
    wl, (hi, lo) = result[0], result[2:].split('-')
    return (wl, hi, lo) if wl in 'WT' else (wl, lo, hi)


_PERF_DAY = "(r.game_date::timestamptz AT TIME ZONE 'America/New_York')::date"
_PERF_COLS = f'''r.player_id, p.first_name, p.last_name, p.headshot, r.team, t.color, t.alt_color, t.logo_dark,
                 r.pos, r.game_id, r.opponent, r.home_away, COALESCE(g.neutral_site, 0), r.result, r.week,
                 {_PERF_DAY}, r.rating, r.raw, r.tag, r.line'''
_PERF_JOIN = '''JOIN players p ON p.id = r.player_id
                LEFT JOIN teams t ON t.name = r.team
                LEFT JOIN games g ON g.id = r.game_id'''


def _perf_game(rec):
    (pid, fn, ln, shot, team, c1, c2, logo, pos, gid, opp, side, neutral, result, week, d,
     rating, raw, tag, line) = rec[:20]
    wl, mine, theirs = _perf_score(result)
    return {'pid': pid, 'name': f'{fn} {ln}', 'ini': (fn[:1] + ln[:1]).upper(),
            'shot': thumb_url(shot) if shot else None, 'shot_full': shot,
            'shot_2x': headshot_url(shot) if shot else None,
            'team': team, 'logo': logo, 'color': c1, 'grad': perf_grad(c1, c2), 'pos': pos,
            'gid': gid, 'opp': ('vs ' if side == 'home' or neutral else '@ ') + opp,
            'wl': wl, 'score': result[2:].replace('-', '–'),
            'when': f'Week {week}, {d:%b} {d.day}', 'date': f'{d:%b} {d.day}',
            'go': f'{team} {mine}, {opp} {theirs}', 'rating': rating, 'raw': raw, 'tag': tag, 'line': line}


@app.route('/performances')
@cache.cached(timeout=21600, query_string=True)  # view/pos/window are the query string, so each combo caches separately
def performances():
    from lib.performance import explain, tier
    view = request.args.get('view', 'games')
    view = view if view in ('games', 'rankings') else 'games'
    pos = request.args.get('pos', 'all')
    pos = pos if pos in PERF_POS else 'all'
    win = request.args.get('window', 'season')
    win = win if win in PERF_WINDOWS else 'season'

    rows, meta = [], ''
    conn = get_db()
    try:
        cur = conn.cursor()
        # Windows count Eastern calendar days back from the last game's date:
        # the season's final Saturday kicks off past midnight UTC.
        cur.execute(f'''SELECT min({_PERF_DAY}), max({_PERF_DAY}), count(DISTINCT r.game_id),
                               count(DISTINCT r.game_id) FILTER (WHERE r.breakdown->>'reconciled' = 'false')
                        FROM player_game_ratings r WHERE r.season = %s''', (PERF_SEASON,))
        first, last, n_season, n_unreconciled = cur.fetchone()
        if last:
            days = PERF_WINDOWS[win]
            q = {'s': PERF_SEASON, 'start': first if days is None else last - datetime.timedelta(days=days - 1), 'pos': pos}
            where = f'r.season = %(s)s AND {_PERF_DAY} >= %(start)s' + ('' if pos == 'all' else ' AND r.pos = %(pos)s')
            cur.execute(f'SELECT min({_PERF_DAY}), count(DISTINCT r.game_id) FROM player_game_ratings r WHERE {where}', q)
            w_first, n_games = cur.fetchone()
            if w_first:
                who = {'all': '', 'QB': 'quarterback ', 'RB': 'running back ', 'WR': 'receiver ', 'TE': 'tight end '}[pos]
                rated = f"{n_games} game{'' if n_games == 1 else 's'} rated"
                meta = (f"{'Best single' if view == 'games' else 'Every rated'} {who}game"
                        f"{'s' if view == 'games' else ' added up'}, {_perf_span(w_first, last)}. {rated}.")
            if view == 'games':
                cur.execute('SELECT pos, max(raw) FROM player_game_ratings WHERE season = %s GROUP BY pos', (PERF_SEASON,))
                best_raw = dict(cur.fetchall())
                cur.execute(f'''SELECT {_PERF_COLS}, r.breakdown FROM player_game_ratings r {_PERF_JOIN}
                                WHERE {where}
                                ORDER BY r.rating DESC, r.raw DESC, r.game_date DESC, r.player_id
                                LIMIT {PERF_LIMIT}''', q)
                for rec in cur.fetchall():
                    g = _perf_game(rec)
                    g.update(tier=tier(g['pos'], g['raw']), bar=perf_bar(g['rating'], g['color']),
                             bd=explain(g['pos'], g['raw'], g['rating'], rec[20], best_raw[g['pos']]))
                    rows.append(g)
            else:
                # Ratings are REAL; summed as numeric, 8.8 + 9.1 stays 17.9.
                cur.execute(f'''SELECT r.player_id, SUM(r.rating::numeric), COUNT(*)
                                FROM player_game_ratings r WHERE {where}
                                GROUP BY r.player_id
                                ORDER BY ROUND(SUM(r.rating::numeric), 1) DESC,
                                         SUM(r.rating::numeric) / COUNT(*) DESC, r.player_id
                                LIMIT {PERF_LIMIT}''', q)
                top = cur.fetchall()
                games = {}
                if top:
                    cur.execute(f'''SELECT {_PERF_COLS} FROM player_game_ratings r {_PERF_JOIN}
                                    WHERE {where} AND r.player_id = ANY(%(ids)s)
                                    ORDER BY r.game_date''', dict(q, ids=[t[0] for t in top]))
                    for rec in cur.fetchall():
                        games.setdefault(rec[0], []).append(_perf_game(rec))
                for pid, total, n in top:
                    gl = games[pid]
                    latest, avg = gl[-1], float(total) / n      # the latest game carries the current team
                    for g in gl:
                        g['bar'] = perf_bar(g['rating'], g['color'])
                    rows.append(dict(latest, total=f'{total:.1f}', n=n, avg=f'{avg:.1f}', bar=perf_bar(avg, latest['color']),
                                     games=f"{n} game{'' if n == 1 else 's'}", gl=gl,
                                     best=max(gl, key=lambda x: (x['rating'], x['raw']))))
    finally:
        release_db(conn)

    def q_for(**kw):
        st = {'view': view, 'pos': pos, 'window': win, **kw}
        qs = '&'.join(f'{k}={v}' for k, v in st.items() if v != PERF_DEFAULTS[k])
        return f'{request.path}?{qs}' if qs else request.path

    return render_template('performances.html', view=view, pos=pos, win=win, rows=rows, meta=meta, q_for=q_for,
                           n_season=n_season, n_unreconciled=n_unreconciled, season=PERF_SEASON)


@app.route('/sitemap.xml')
@cache.cached(timeout=86400)  # regenerated daily
def sitemap():
    """XML sitemap of every indexable page, for search-engine discovery."""
    base = site_origin()
    paths = ['/', '/teams', '/rankings', '/standings', '/games',
             '/leaderboards', '/leaderboards/teams',
             '/bracket', '/compare', '/transfers', '/draft', '/rivalries',
             '/savant-rating', '/savant-forecast', '/explorer', '/simulator', '/performances']
    for cat in ('passing', 'rushing', 'receiving', 'defense'):
        paths.append(f'/leaderboards/{cat}')
    lastmod = {}
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('SELECT slug FROM teams WHERE slug IS NOT NULL ORDER BY slug')
        paths += [f'/team/{r[0]}' for r in cur.fetchall()]
        # Named rivalries — a bounded set of pages reachable only through
        # internal links otherwise. Ordered pair, matching the page's own URLs.
        cur.execute('''SELECT DISTINCT
                         CASE WHEN team1 < team2 THEN team1 ELSE team2 END,
                         CASE WHEN team1 < team2 THEN team2 ELSE team1 END
                       FROM rivalries WHERE team1 IS NOT NULL AND team2 IS NOT NULL''')
        paths += [f"/rivalry/{slugify_team(a)}/{slugify_team(b)}" for a, b in cur.fetchall()]
        # Current season's games and current-roster players only. The
        # historical expansion made every past player/game a real page, but
        # advertising all ~60k of them sent crawlers into a sustained frenzy
        # that saturated the instance — historical pages stay reachable
        # through internal links; the sitemap sticks to the fresh content.
        # A game page stops changing once the game is over, and its own date is
        # the honest lastmod. Nothing else here gets one: a made-up timestamp on
        # every URL is a signal Google learns to ignore.
        cur.execute('SELECT id, start_date FROM games WHERE completed = 1 AND season = %s',
                    (CURRENT_SEASON,))
        for gid, sd in cur.fetchall():
            paths.append(f'/game/{gid}')
            if sd:
                lastmod[f'/game/{gid}'] = str(sd)[:10]
        cur.execute('SELECT id FROM players WHERE active_2026 = 1 ORDER BY id')
        paths += [f'/player/{r[0]}' for r in cur.fetchall()]
    finally:
        release_db(conn)
    from xml.sax.saxutils import escape
    body = ['<?xml version="1.0" encoding="UTF-8"?>',
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for p in paths:
        lm = lastmod.get(p)
        body.append(f'<url><loc>{escape(base + p)}</loc>'
                    + (f'<lastmod>{lm}</lastmod>' if lm else '')
                    + '</url>')
    body.append('</urlset>')
    return Response('\n'.join(body), mimetype='application/xml')


@app.route('/robots.txt')
def robots():
    # Disallow: /*? keeps crawlers off the query-string URL space (season
    # variants, leaderboard sorts/filters multiply every page ~10-50x) —
    # canonical paths stay fully crawlable.
    base = f"https://{request.host}"
    return Response(
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /admin/\n"
        "Disallow: /*?\n"
        "Disallow: /img-proxy\n"
        "Disallow: /img/\n"
        "Disallow: /api/\n"
        "Disallow: /search\n"
        "Crawl-delay: 5\n"
        f"Sitemap: {base}/sitemap.xml\n",
        mimetype='text/plain')


@app.route('/favicon.ico')
def favicon_ico():
    # Serve the multi-resolution .ico at the canonical root path crawlers probe
    # (Google, bots, older browsers), even though the <head> also links the
    # higher-res favicon-*.png. Same transparent brand mark, cached hard.
    return send_from_directory(
        os.path.join(app.root_path, 'static'), 'favicon.ico',
        mimetype='image/x-icon', max_age=60 * 60 * 24 * 30)


# ── Live scores API ─────────────────────────────────────────────────────────
# Freshness moved OFF the cron and ONTO the web service, deliberately: a Render
# Cron Job is metered per run, while the web service is a fixed-price instance
# whose CPU is already paid for. Polling here therefore costs nothing extra,
# and it lets the score cron drop to a durability-only cadence.
#
# One CFBD scoreboard call covers every live game at once and is shared by every
# viewer for LIVE_TTL seconds, so cost is bounded by the clock rather than by
# traffic — a thousand viewers cost the same as one. Nobody watching costs zero,
# because nothing runs unless a page asks.
#
# This is also why period/clock need no database columns: they are read live and
# never stored.
LIVE_TTL = 45


def _live_status_text(state, period, clock):
    """Short scoreboard status: Q2 8:21, Half, OT, Final."""
    if state == 'final':
        return 'Final'
    if state != 'live':
        return ''
    if not period:
        return 'Live'
    if period > 4:
        return 'OT' if period == 5 else f'{period - 4}OT'
    # CFBD reports the break between halves as period 2 with an expired clock
    if period == 2 and clock in ('00:00', '0:00'):
        return 'Half'
    q = f'Q{period}'
    return f'{q} {clock.lstrip("0") or "0:00"}' if clock else q


def _persist_finals(board):
    """Write the board's scores through to `games`, and flush the caches a
    finished game invalidates.

    Live scores are written as well as finals, which they were not before, and
    that gap is what made a game in progress invisible in more places than it
    should have been. `/api/live` overlays the board on every poll, so the
    ticker was fine — but `games` is what the SERVER renders from, so a game
    card, the /games grid and the game page itself all had a scoreless row
    until the whistle. With CFBD's own scoreboard now behind a Patreon tier
    (it answers 401), the only other writer is the score cron, so anything the
    cron missed stayed blank on a rendered page for as long as the game ran.

    Writing the live score too costs nothing extra: this already runs at most
    once per LIVE_TTL per worker, and the UPDATE is skipped when the score has
    not moved.

    The score cron does this too, but only every ten minutes or so. Someone
    watching a game end should not wait for the next run to see the page turn
    into a played game — and the game's own page is cached for an hour, so
    without this flush it could keep its live layout long after the whistle.

    Guarded on completed = 0, so it is idempotent and can never touch a settled
    row: with two workers both may try, and the second is simply a no-op.
    """
    scored = {gid: g for gid, g in board.items()
              if g['state'] in ('live', 'final')
              and g['home'] is not None and g['away'] is not None}
    if not scored:
        return 0
    finals = scores = 0
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('SELECT id, home_points, away_points FROM games '
                    'WHERE completed = 0 AND id = ANY(%s)',
                    ([int(g) for g in scored],))
        for gid, hp, ap in cur.fetchall():
            g = scored[str(gid)]
            if g['state'] == 'final':
                cur.execute("""UPDATE games SET home_points = %s, away_points = %s, completed = 1
                                WHERE id = %s AND completed = 0""", (g['home'], g['away'], gid))
                finals += cur.rowcount
            elif hp != g['home'] or ap != g['away']:
                # Score only. `completed` is untouched, which is what marks the
                # row as in progress for every reader — /games alone stays the
                # authority on whether a game is actually over.
                cur.execute("""UPDATE games SET home_points = %s, away_points = %s
                                WHERE id = %s AND completed = 0""", (g['home'], g['away'], gid))
                scores += cur.rowcount
        conn.commit()
    except Exception as exc:
        conn.rollback()
        print(f'live finals persist failed: {exc}', flush=True)
        return 0
    finally:
        release_db(conn)
    n = finals + scores
    if finals or scores:
        # A finished game moves records, standings and its own page's shape, so
        # it gets the full clear. A score that merely moved changes only the
        # pages that print it (home, /games); counting those as finished games,
        # as this once did, cleared every page on both workers whenever a live
        # score changed, all Saturday long, and the full clear also dropped
        # this memoized board, so the next poll came straight back here.
        scope = None if finals else 'scores'
        if finals:
            print(f'{finals} game(s) finished — clearing caches', flush=True)
        try:
            _purge_local(scope)
            global _epoch_seen
            e = _epoch_bump(scope)
            if e is not None:
                _epoch_seen = e
        except Exception as exc:
            print(f'post-final purge failed: {exc}', flush=True)
    return n


@data_cache.memoize(timeout=LIVE_TTL)
def _live_board():
    """The live scoreboard, keyed by game id: CFBD first, ESPN for its gaps.
    Memoized so at most one call to each is made per LIVE_TTL regardless of how
    many people are watching.

    Returns {} only when BOTH sources come back empty — the caller then falls
    back to what the score cron has written to Postgres, so the endpoint still
    works on a web service with no CFBD credentials.
    """
    board = []
    key = os.getenv('CFBD_API_KEY')
    if key:
        try:
            with cfbd.ApiClient(cfbd.Configuration(access_token=key)) as api:
                # (connect, read) seconds. With no timeout a stalled CFBD held its
                # thread and render slot for good: gthread never kills a thread.
                board = cfbd.GamesApi(api).get_scoreboard(_request_timeout=(5, 10))
        except Exception as exc:
            print(f'live board unavailable: {type(exc).__name__} {exc}', flush=True)
    out = {}
    for g in board:
        status = getattr(getattr(g, 'status', None), 'value', getattr(g, 'status', None))
        state = {'in_progress': 'live', 'completed': 'final'}.get(status, 'pre')
        home = getattr(g, 'home_team', None)
        away = getattr(g, 'away_team', None)
        out[str(g.id)] = {
            'state': state,
            'home': getattr(home, 'points', None),
            'away': getattr(away, 'points', None),
            'status': _live_status_text(state, getattr(g, 'period', None),
                                        getattr(g, 'clock', None)),
        }
    # ESPN fills CFBD's gaps, and only its gaps. A game that kicks off late
    # keeps `scheduled` on CFBD's board for the whole delay — SMU at Florida
    # State on 2026-09-07 was two hours late and sat there with no score while
    # ESPN had it in the first quarter — and a state of neither live nor final
    # is dropped by the caller, so the game simply never appeared. Applying
    # this only where CFBD says nothing, or still says upcoming, leaves the
    # primary source in charge everywhere it actually has an opinion.
    #
    # This runs whether or not CFBD answered, which is the whole point: the
    # first cut of it sat below an early `return {}` on the missing-key and
    # request-failure paths, so the fallback was dead in exactly the two cases
    # that need a fallback. `board` stays an empty list instead.
    for gid, g in (espn_board.fetch(timeout=4) or {}).items():
        if g['state'] in ('live', 'final') and out.get(gid, {}).get('state', 'pre') == 'pre':
            out[gid] = g
        elif g.get('sit') and out.get(gid, {}).get('state') == 'live':
            out[gid]['sit'] = g['sit']      # CFBD has no field position; ESPN's rides along

    # Inside the memoized call on purpose: this reconciles at most once per
    # LIVE_TTL per worker, instead of once per request.
    _persist_finals(out)
    return out


@data_cache.memoize(timeout=LIVE_TTL)
def _slate_state():
    """Every game of the current slate that has a score, straight from the rows
    the score cron writes. Memoized on the same TTL as the board so a page full
    of viewers polling every 45s still costs one query."""
    out = {}
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT id, away_points, home_points, completed
              FROM games
             WHERE season = %s AND home_points IS NOT NULL
               AND start_date::timestamptz > now() - interval '18 hours'
               AND start_date::timestamptz < now() + interval '1 hour'
        """, (forward_season(),))
        for gid, apts, hpts, done in cur.fetchall():
            out[str(gid)] = {
                'state': 'final' if done else 'live',
                'away': apts, 'home': hpts,
                'status': 'Final' if done else 'Live',
            }
    except Exception:
        conn.rollback()
    finally:
        release_db(conn)
    return out


# ── Ticker win-probability sparklines ───────────────────────────────────────
WP_SPARK_POINTS = 48        # enough to show the shape, small enough to send many


@cache.memoize(timeout=1800)
def _winprob_series(game_id):
    """Home win probability across a game, as ints 0-100, downsampled.

    Read out of the stored ESPN summary, which is where the game page's own win
    probability chart already comes from — so this adds a reader, not a source.
    A game with no stored summary (nothing scraped yet) returns [], and the
    caller simply shows no sparkline for it.
    """
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('SELECT summary_gz FROM game_summaries WHERE game_id = %s', (game_id,))
        row = cur.fetchone()
    except Exception:
        conn.rollback()
        return []
    finally:
        release_db(conn)
    if not row or not row[0]:
        return []
    try:
        data = json.loads(gzip.decompress(bytes(row[0])))
        raw = data.get('winprobability') or []
    except Exception:
        return []
    pts = []
    for wp in raw:
        v = wp.get('homeWinPercentage')
        if v is not None:
            pts.append(round(float(v) * 100))
    if len(pts) < 3:
        return []
    if len(pts) <= WP_SPARK_POINTS:
        return pts
    # Even sample that always keeps the first and last point — the opening and
    # the finish are the two the shape has to get right.
    step = (len(pts) - 1) / (WP_SPARK_POINTS - 1)
    return [pts[round(i * step)] for i in range(WP_SPARK_POINTS)]


@app.route('/api/winprob')
def api_winprob():
    """Win-probability sparklines for the ticker, by game id.

    Batched: the ticker asks once for every game it is showing, on the first
    hover, and every hover after that is served from memory in the page. Ids are
    capped so the endpoint can't be used to pull the season a request at a time.
    """
    raw = (request.args.get('ids') or '').split(',')
    ids = []
    for r in raw[:40]:
        r = r.strip()
        if r.isdigit():
            ids.append(int(r))
    return jsonify({str(g): _winprob_series(g) for g in ids})


@app.route('/api/live')
def api_live():
    """Scores for games currently in play, for in-page patching.

    The page HTML stays cached for hours; only this tiny payload moves. That is
    the point — it keeps a score change from invalidating the whole page cache.
    """
    # Database FIRST, CFBD's board over the top of it.
    #
    # It used to be board-only whenever the board had anything at all, with the
    # database as a fallback for no-CFBD-access. But CFBD drops a finished game
    # off its scoreboard a while after the whistle, and the client skips any
    # data-gid it gets no entry for — so a game that ended while others were
    # still being played kept its is-live styling in the ticker until the
    # six-hour ticker cache expired. Starting from the slate means every ticker
    # item gets a definitive state on every poll, and the board is left to do
    # what only it can: the running score and the clock.
    games = dict(_slate_state())
    for gid, g in (_live_board() or {}).items():
        if g['state'] in ('live', 'final'):
            games[gid] = g
    resp = jsonify({'ttl': LIVE_TTL, 'games': games})
    # Let the browser reuse it briefly, but never a shared proxy — this is the
    # one response on the site that must not go stale behind a CDN.
    #
    # Half the poll interval, not the whole of it. At max-age == LIVE_TTL the
    # window and the poll are the same length, so a tick landing a moment before
    # the entry expires is answered from the browser's cache and the score sits
    # still for another 45 seconds. Anything strictly shorter than the interval
    # guarantees every poll reaches the server — which costs nothing, because
    # _live_board and _slate_state are themselves memoized for LIVE_TTL, so an
    # early request is served from the same computed payload.
    resp.headers['Cache-Control'] = f'private, max-age={LIVE_TTL // 2}'
    return resp


# ── Cross-worker cache invalidation ─────────────────────────────────────────
# Flask-Caching's SimpleCache lives in the worker PROCESS and gunicorn runs
# --workers 2, so an /admin/clear-cache request only ever clears the worker that
# happens to serve it. The other kept serving stale pages until its TTL expired
# or --max-requests recycled it, which meant the weekly chain's "HTTP 200 cache
# cleared" was landing on roughly half the site.
#
# Rather than take on Redis for one counter, the clear is RECORDED in Postgres
# and every worker picks it up on its next request. One small read per worker
# per _EPOCH_POLL_SECONDS is far cheaper than serving a stale page for hours.
_EPOCH_KEY = 'cache_epoch'
_EPOCH_POLL_SECONDS = 15
_epoch_seen = None        # epoch this worker has already applied
_epoch_checked_at = 0.0   # monotonic clock of the last look


def _purge_local(scope=None):
    """Drop this worker's cached pages, then rebuild the warm ones in the
    background. scope='scores' keeps everything a score cannot affect
    (leaderboards, team precompute, player pages)."""
    try:
        _purge_pages(scope)
    finally:
        _rewarm()


def _purge_pages(scope=None):
    if scope != 'scores':
        cache.clear()
        data_cache.clear()
        return
    try:
        # Home and /games are cached with query_string=True, whose key is the
        # path plus a hash of the arguments, not 'view/<path>'. Deleting
        # 'view/<path>' (as this used to) matched nothing, so a score-only clear
        # left both pages as they were until a game finished. Ask Flask-Caching
        # for each page's own key instead.
        conn = get_db()
        try:
            cur = conn.cursor()
            cur.execute('SELECT DISTINCT week, season_type FROM games WHERE season = %s',
                        (forward_season(),))
            weeks = cur.fetchall()
        finally:
            release_db(conn)
        with app.test_request_context('/'):
            paths = [('/', home), ('/games', games_hub)] + [
                (url_for('home', week=wk, season_type='postseason' if 'POSTSEASON' in (st or '') else 'regular'), home)
                for wk, st in weeks]
        keys = []
        for path, view in paths:
            with app.test_request_context(path):
                keys.append(view.make_cache_key())
        cache.delete_many(*keys)
    except Exception as exc:
        # Never leave a worker serving stale pages because the narrow path
        # failed — fall back to the blunt clear.
        print(f'scoped purge failed ({exc}) — clearing everything', flush=True)
        cache.clear()
        data_cache.clear()


def _epoch_read():
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('SELECT payload FROM pool_store WHERE key = %s', (_EPOCH_KEY,))
        row = cur.fetchone()
        if not row or not row[0]:
            return None
        return json.loads(bytes(row[0]).decode())
    except Exception:
        # No rollback here: on a dropped connection it raised again and 500'd
        # whatever page this ran ahead of. release_db rolls back or discards.
        return None
    finally:
        release_db(conn)


def _epoch_bump(scope):
    """Record a clear so the OTHER workers apply it too."""
    conn = get_db()
    try:
        cur = conn.cursor()
        cur.execute('SELECT payload FROM pool_store WHERE key = %s FOR UPDATE', (_EPOCH_KEY,))
        row = cur.fetchone()
        n = 0
        if row and row[0]:
            try:
                n = int(json.loads(bytes(row[0]).decode()).get('n', 0))
            except Exception:
                n = 0
        payload = json.dumps({'n': n + 1, 'scope': scope}).encode()
        cur.execute("""
            INSERT INTO pool_store (key, season, payload, updated_at)
                 VALUES (%s, 0, %s, now())
            ON CONFLICT (key) DO UPDATE
                    SET payload = EXCLUDED.payload, updated_at = now()
        """, (_EPOCH_KEY, psycopg2.Binary(payload)))
        conn.commit()
        return n + 1
    except Exception as exc:
        conn.rollback()
        print(f'cache epoch bump failed: {exc}', flush=True)
        return None
    finally:
        release_db(conn)


@app.before_request
def _apply_remote_cache_clear():
    global _epoch_seen, _epoch_checked_at
    # Static files and the admin endpoint itself never need this. /healthz
    # stays free of the database so it answers whenever the process can.
    if request.path.startswith(('/static', '/admin')) or request.path == '/healthz':
        return
    now = _time.monotonic()
    if now - _epoch_checked_at < _EPOCH_POLL_SECONDS:
        return
    _epoch_checked_at = now
    ep = _epoch_read()
    if not ep:
        return
    n = ep.get('n')
    if _epoch_seen is None:
        _epoch_seen = n      # first sight after boot: adopt it, don't purge
        return
    if n != _epoch_seen:
        _epoch_seen = n
        _purge_local(ep.get('scope'))


@app.route('/admin/clear-cache')
def clear_cache():
    # Fail CLOSED: if ADMIN_KEY isn't configured, reject every request rather
    # than falling back to a guessable default (the old 'changeme' default
    # silently left the endpoint open to anyone who guessed that string).
    admin_key = os.getenv('ADMIN_KEY')
    # Accept the key via the X-Admin-Key header (preferred — stays out of
    # server/proxy access logs) or the ?key= query param (kept for
    # compatibility). Constant-time compare avoids leaking it via timing.
    supplied = request.headers.get('X-Admin-Key') or request.args.get('key', '')
    if not admin_key or not hmac.compare_digest(supplied, admin_key):
        return 'Unauthorized', 401
    # ?scope=scores drops ONLY the pages whose content changes when a score
    # does. A score update has no bearing on leaderboards, team precompute or
    # player pages, and flushing those made every score change cost a full
    # site-wide recompute — the reason a tighter score cadence used to be
    # expensive. The weekly chain still calls this with no scope and clears
    # everything, which is correct: it rewrites nearly every table.
    scope = 'scores' if request.args.get('scope') == 'scores' else None
    # Clear THIS worker now, and record it so the others follow within
    # _EPOCH_POLL_SECONDS — a single request only ever reaches one worker.
    _purge_local(scope)
    global _epoch_seen
    n = _epoch_bump(scope)
    if n is not None:
        _epoch_seen = n      # we have already applied it; don't purge again
    return ('Score caches cleared' if scope else 'Cache cleared'), 200


def _warm_explorer_headshots():
    """Pre-build the downscaled headshots the Stat Explorer draws.

    Warming the PAGE is not enough: the page is HTML, and the 150 faces on it
    are fetched by the browser afterwards. Cold, each one is an R2 round trip
    plus a resize, and the first visitor after a deploy waits seconds watching
    an empty chart. Nothing in front of the app caches them either (the site's
    edge passes every response through, /static included), so this per-worker
    memo is the only cache they have.

    It warms exactly what the explorer serves — each offensive group's default
    view, asked of the explorer's own selection function — quarterbacks first,
    because that is the view /explorer?scope=player opens on. It used to take
    "SELECT DISTINCT headshot ... LIMIT 200" with no ORDER BY: 200 arbitrary
    players, few of them on any chart, so the faces stayed cold after every
    deploy. Runs in the warmup thread, so a slow bucket delays nothing.
    """
    from base64 import urlsafe_b64decode
    srcs, seen = [], set()
    try:
        conn = get_db()
    except Exception:
        return
    try:
        cur = conn.cursor()
        for group in ('QB', 'RB', 'WR', 'TE'):
            for p in _explorer_player_scope(cur, group, CURRENT_SEASON, True, 150):
                face = p.get('headshot') or ''
                if face.startswith('/img/c/') and face not in seen:
                    seen.add(face)
                    key = face.rsplit('/', 1)[1][:-len('.webp')]
                    srcs.append(urlsafe_b64decode(key + '=' * (-len(key) % 4)).decode())
    except Exception as exc:
        # Loud, not silent: a warmup that quietly finds nothing looks exactly
        # like a warmup that worked, and the pages stay cold either way.
        conn.rollback()
        print(f'headshot warmup query failed: {exc.__class__.__name__}: {exc}', flush=True)
    finally:
        release_db(conn)

    done = 0
    for url in srcs:
        try:
            if _img_variant(url, 128, True, True):   # the explorer's /img/c/ faces are always WebP
                done += 1
        except Exception:
            pass
    print(f'headshot warmup: {done} of {len(srcs)} explorer faces ready', flush=True)


# The pages that cost most to build cold, rendered ahead of visitors at boot and
# again after every cache clear. A page still cached comes straight back, so one
# list serves a score-scoped clear (home, /games) and a full one alike.
WARM_PATHS = ['/', '/games', '/leaderboards/passing', '/leaderboards/rushing',
              '/leaderboards/receiving', '/leaderboards/defense',
              '/leaderboards/kicking', '/leaderboards/punting',
              '/leaderboards/teams', '/rankings', '/teams', '/savant-rating', '/bracket',
              '/draft']


def _render_pages(paths):
    try:
        with app.test_client() as c:
            for p in paths:
                try:
                    c.get(p, environ_base={'savant.warmup': True})
                except Exception:
                    pass
    except Exception as e:
        print(f'cache warmup skipped: {e}', flush=True)


_rewarm_lock = _threading.Lock()
_rewarm_again = False


def _rewarm():
    """Rebuild the warm pages a cache clear just dropped, on a background thread.

    On a Saturday the score cron clears every ten minutes, and each clear left
    the first visitor per worker paying for the render (home 1.6s, /bracket
    4.4s measured 2026-11-07) and, with renders queued, risked the busy page.
    One pass at a time per worker; a clear landing mid-pass sends it round once
    more, so nothing cached is older than the latest clear."""
    global _rewarm_again
    if not _rewarm_lock.acquire(blocking=False):
        _rewarm_again = True
        return

    def run():
        global _rewarm_again
        try:
            while True:
                _rewarm_again = False
                _render_pages(WARM_PATHS)
                if not _rewarm_again:
                    break
        finally:
            _rewarm_lock.release()
    _threading.Thread(target=run, daemon=True).start()


def _warm_cache():
    import threading, time as _t
    def run():
        _t.sleep(3)   # let the worker finish booting
        _render_pages(WARM_PATHS)
        print('cache warmup complete', flush=True)
        # Search results rank each player's headline figure against his season;
        # building those pools on the first search would cost that visitor ~0.5s
        # per season involved.
        for yr in get_available_seasons():
            try:
                _search_rank_pools(yr)
            except Exception:
                pass
        # The newest class's face strips: a Postgres read each, or a one-time
        # build the first boot after a class is ingested, so no visitor waits
        # on R2 for it (R2 throttles parallel fetches: ~4s for one round).
        try:
            year = _draft_years()[0]
            for rd in _draft_class(year)['rounds']:
                if rd['sprite']:
                    _draft_sprite_bytes(year, rd)
        except Exception as exc:
            print(f'draft sprite warmup skipped: {exc}', flush=True)
        _warm_explorer_headshots()
    threading.Thread(target=run, daemon=True).start()

_warm_cache()

if __name__ == '__main__':
    import os
    port = int(os.environ.get('PORT', 5001))
    app.run(debug=True, host='0.0.0.0', port=port)