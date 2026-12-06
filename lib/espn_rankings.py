"""ESPN's AP Top 25, as a second source for the weeks CFBD hasn't posted.

CFBD is the primary source for `ap_rankings` and is usually first. It is not
always. The AP released its Week 2 poll for 2026 on the morning of 2026-09-08
(week 1 ran through Labor Day, so the first in-season poll landed on a Tuesday
rather than the usual Sunday); CFBD still returned only the preseason poll hours
later, which left the site advertising a week-old top 25.

Two ESPN endpoints disagree about this, which is the trap worth documenting:

    site.api.espn.com/.../college-football/rankings   -> still said "Preseason"
    sports.core.api.espn.com/v2/.../weeks/2/rankings/1 -> had the Week 2 poll

The site API is the one most code reaches for and it is the one that was stale,
so this module uses the core API, where each season/week/poll is addressed
directly. Poll id 1 is the AP Top 25.

Teams arrive as `$ref` URLs carrying an ESPN team id. The site does not store
that id in a column, but `teams.logo` is an ESPN CDN URL with the id in its
filename, so the caller resolves names through that.

This is deliberately NOT a replacement for CFBD: the caller keeps every week
CFBD has an opinion on and fills only the gaps.
"""

import json
import re
import urllib.request

CORE = ('http://sports.core.api.espn.com/v2/sports/football/leagues/'
        'college-football/seasons/{season}/types/{stype}/weeks/{week}/rankings')

AP_POLL_ID = 1          # ESPN's id for the AP Top 25
_TYPE_REGULAR = 2       # ESPN season types: 2 = regular, 3 = postseason
_TYPE_POST = 3

_UA = {'User-Agent': 'Mozilla/5.0'}


def _get(url, timeout):
    req = urllib.request.Request(url, headers=_UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def team_id_from_logo(url):
    """ESPN team id out of a logo URL, or None.

    `https://a.espncdn.com/i/teamlogos/ncaa/500/2032.png` -> '2032'
    """
    if not url:
        return None
    m = re.search(r'/(\d+)\.png', url)
    return m.group(1) if m else None


def _team_id(entry):
    """ESPN team id out of a poll entry's team `$ref`, or None."""
    ref = ((entry.get('team') or {}).get('$ref')) or ''
    m = re.search(r'/teams/(\d+)', ref)
    return m.group(1) if m else None


def _poll(season, stype, week, timeout):
    """One week's AP poll, or None when ESPN has no such poll.

    Returns {'week', 'season_type', 'date', 'ranks': [{'espn_id', 'rank',
    'points', 'first_place_votes'}], 'others': [{'espn_id', 'points',
    'first_place_votes'}]}. `others` is the AP's "others receiving votes" list,
    highest points first; CFBD does not carry it, so ESPN is its only source.
    """
    url = CORE.format(season=season, stype=stype, week=week)
    try:
        d = _get(f'{url}/{AP_POLL_ID}?lang=en&region=us', timeout)
    except Exception:
        return None
    ranks = []
    for r in d.get('ranks') or []:
        tid = _team_id(r)
        if not tid or r.get('current') is None:
            continue
        pts = r.get('points')
        fpv = r.get('firstPlaceVotes')
        ranks.append({
            'espn_id': tid,
            'rank': int(r['current']),
            # ESPN sends these as floats; the column is an integer.
            'points': int(pts) if pts is not None else None,
            'first_place_votes': int(fpv) if fpv is not None else None,
        })
    if not ranks:
        return None
    others = []
    for r in d.get('others') or []:
        tid = _team_id(r)
        pts = r.get('points')
        if not tid or not pts:
            continue
        fpv = r.get('firstPlaceVotes')
        others.append({
            'espn_id': tid,
            'points': int(pts),
            'first_place_votes': int(fpv) if fpv else None,
        })
    return {
        'week': week,
        'season_type': 'postseason' if stype == _TYPE_POST else 'regular',
        'date': d.get('date'),
        'ranks': sorted(ranks, key=lambda x: x['rank']),
        'others': sorted(others, key=lambda x: -x['points']),
    }


def ap_polls(season, max_week=20, timeout=15):
    """Every AP poll ESPN holds for a season, chronological.

    Walks regular-season weeks until two consecutive weeks come back empty (a
    single gap is survivable; the season simply has not reached that week yet),
    then checks the postseason final. Returns [] on any failure, because every
    caller treats this as an optional second opinion.

    Note this does NOT set prev_rank: the caller derives that by walking the
    merged CFBD+ESPN set, so movement stays correct across a mixed-source
    season. ESPN's own `previous` field disagrees with the stored preseason poll
    in places and is not used.
    """
    out = []
    misses = 0
    for wk in range(1, max_week + 1):
        p = _poll(season, _TYPE_REGULAR, wk, timeout)
        if p:
            out.append(p)
            misses = 0
        else:
            misses += 1
            if misses >= 2:
                break
    final = _poll(season, _TYPE_POST, 1, timeout)
    if final:
        out.append(final)
    return out


SCOREBOARD = ('https://site.api.espn.com/apis/site/v2/sports/football/'
              'college-football/scoreboard')


def cfp_bracket(season, timeout=15):
    """The committee's bracket as ESPN lists it once it is announced:
    {espn team id: (seed, quarterfinal bowl or None)} for all twelve teams, or
    {} until ESPN has placed every one of them (or on any failure).

    CFBD carries the committee's ranking but not its seeds, and it adds the
    playoff games days after selection day. ESPN fills its playoff events within
    hours, and a team's `curatedRank` in them is its SEED, not its ranking
    (2025: James Madison, unranked, is 12; Miami, ranked 10, is 10). The bowl is
    the event's note for the four quarterfinals, where the bye seeds wait."""
    try:
        d = _get(f'{SCOREBOARD}?seasontype={_TYPE_POST}&week=1&groups=80'
                 f'&limit=300&dates={season}', timeout)
    except Exception:
        return {}
    out = {}
    for e in d.get('events') or []:
        c = (e.get('competitions') or [{}])[0]
        note = ' '.join(n.get('headline') or '' for n in c.get('notes') or [])
        first, quarter = 'Playoff First Round' in note, 'Playoff Quarterfinal' in note
        for t in c.get('competitors') or []:
            seed = (t.get('curatedRank') or {}).get('current')
            tid = (t.get('team') or {}).get('id')
            if (first or quarter) and tid and seed and 1 <= seed <= 12:
                # a bye seed carries its bowl; a first-round team keeps what it has
                bowl = note if quarter and seed <= 4 else out.get(tid, (0, None))[1]
                out[tid] = (seed, bowl)
    # Only a whole, well-formed bracket: seeds 1-12 once each, a bowl for each bye.
    seeds = sorted(s for s, _ in out.values())
    if seeds != list(range(1, 13)) or any(not b for s, b in out.values() if s <= 4):
        return {}
    return out
