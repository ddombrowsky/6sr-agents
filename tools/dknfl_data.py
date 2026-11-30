#!/usr/bin/env python3
"""Read layer for the DraftKings NFL Classic (salary-cap fantasy) domain. No login, no key.

Everything the domain knows about the outside world comes through this module. It is the
`dk_odds.py` of domain_dknfl: keyless, cached, never raises out of a public function
except where documented. DKNFL.md has the measurements behind each choice below.

WHAT IS REACHABLE, AND WHAT IS NOT (measured 2026-11-24)
========================================================
  * www.draftkings.com/lobby/getcontests?sport=NFL -- every contest in the lobby plus a
    `DraftGroups` list. A draft group is a SLATE: one player pool, one salary per player,
    one lock time. GameTypeId 1 is Classic (QB, 2 RB, 3 WR, TE, FLEX, DST under $50,000).
  * www.draftkings.com/lineup/getavailableplayerscsv?contestTypeId=21&draftGroupId=<dg>
    -- that slate's salaries. ONLY BEFORE LOCK: after lock the same URL still answers but
    every row is "(LOCKED)" with the salary blank. So the pool has to be snapshotted while
    it is open (dknfl_book's daemon does), and there is no way to fetch a past slate's
    salaries afterwards.
  * api.draftkings.com (draftables, contest detail) -- 403 to automated requests.
  * Contest standings / game center -- 401 / redirect to login. The ONLY way to see the
    real field is a standings CSV the operator downloads by hand from a contest they
    entered (dknfl_settle.py ingests it). See DKNFL.md.
  * site.api.espn.com -- the NFL scoreboard by week (event ids, kickoff times, and
    DraftKings' own spread and total as a named provider) and each game's box score.
    Actual fantasy points are COMPUTED here from ESPN box scores under DraftKings' Classic
    scoring rules (dk_points / dst_points below), because DraftKings will not tell an
    anonymous client what a player scored.
  * rotoguru1.com -- historical DraftKings salaries AND DraftKings points by week, but
    only for 2014-2021 (2022+ returns an empty table). That is the replay set
    (dknfl_backtest.py): real DraftKings pricing, real outcomes, no lookahead.

COMPUTED POINTS ARE AN APPROXIMATION, AND SAY SO
================================================
Box scores carry every scoring stat except three: two-point conversions are parsed out
of scoring-play text, blocked kicks are not counted at all, and DST points-allowed is
the opponent's final score less the touchdowns that opponent's own defense and special
teams scored (DraftKings counts only points allowed while the DST is on the field). A
standings CSV, when there is one, carries DraftKings' own per-player FPTS and
dknfl_settle.py prefers those over anything computed here.
"""
import csv
import datetime
import io
import json
import os
import re
import time
from pathlib import Path

import requests

DATA_DIR = Path(os.environ.get('DKNFL_DATA_DIR', '/opt/dknfl'))
CACHE_DIR = DATA_DIR / 'cache'

LOBBY_URL = 'https://www.draftkings.com/lobby/getcontests'
SALARY_URL = 'https://www.draftkings.com/lineup/getavailableplayerscsv'
ESPN_SITE = 'https://site.api.espn.com/apis/site/v2/sports/football/nfl'
ROTOGURU_URL = 'http://rotoguru1.com/cgi-bin/fyday.pl'

CLASSIC_GAME_TYPE = 1
CLASSIC_CONTEST_TYPE = 21
# Two is the smallest slate a Classic lineup can be legal on (players from at least two
# games). A two-game slate has so few players that most strategies converge on the same
# handful and rank is mostly a coin flip, but DraftKings runs free contests on them (the
# Mon-Thu slate), and the operator wants picks for every slate there is a free contest on.
MIN_GAMES = 2

SALARY_CAP = 50000
ROSTER = ('QB', 'RB', 'RB', 'WR', 'WR', 'WR', 'TE', 'FLEX', 'DST')
POSITIONS = ('QB', 'RB', 'WR', 'TE', 'DST')

_TIMEOUT = 20
_MIN_INTERVAL = 0.25
_last_request = [0.0]
_HEADERS = {'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64)'}

# ESPN and DraftKings disagree on exactly one current abbreviation. Everything in this
# domain is keyed by DraftKings' spelling, because the salary CSV is the pool.
_ESPN_TO_DK = {'WSH': 'WAS'}


def dk_team(abbr):
    abbr = (abbr or '').upper()
    return _ESPN_TO_DK.get(abbr, abbr)


def _get(url, params=None, as_json=True, retries=3):
    """GET with a polite floor between requests. Raises on final failure."""
    last = None
    for attempt in range(retries):
        wait = _MIN_INTERVAL - (time.time() - _last_request[0])
        if wait > 0:
            time.sleep(wait)
        _last_request[0] = time.time()
        try:
            r = requests.get(url, params=params, headers=_HEADERS, timeout=_TIMEOUT)
            if r.status_code == 200:
                return r.json() if as_json else r.text
            last = RuntimeError(f'HTTP {r.status_code} from {url}')
            if r.status_code in (401, 403, 404):
                break
        except Exception as e:      # noqa: BLE001 -- network errors of every flavour
            last = e
        time.sleep(1.5 * (attempt + 1))
    raise last


def _cache_path(key):
    return CACHE_DIR / (re.sub(r'[^A-Za-z0-9_.-]', '_', key) + '.json')


def _cache_read(key, ttl):
    path = _cache_path(key)
    try:
        if ttl is not None and time.time() - path.stat().st_mtime > ttl:
            return None
        return json.loads(path.read_text())
    except Exception:
        return None


def _cache_write(key, value):
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path = _cache_path(key)
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(value))
        tmp.replace(path)
    except Exception:
        pass


# --------------------------------------------------------------------------------------
# Time
# --------------------------------------------------------------------------------------

try:
    from zoneinfo import ZoneInfo
    _EASTERN = ZoneInfo('America/New_York')
except Exception:       # no tzdata: fall back to the US rule by hand
    _EASTERN = None


def _eastern_tz(naive_dt):
    if _EASTERN is not None:
        return _EASTERN
    # Second Sunday of March to first Sunday of November, 2am local.
    y = naive_dt.year
    march = datetime.datetime(y, 3, 8)
    dst_start = march + datetime.timedelta(days=(6 - march.weekday()) % 7, hours=2)
    nov = datetime.datetime(y, 11, 1)
    dst_end = nov + datetime.timedelta(days=(6 - nov.weekday()) % 7, hours=2)
    hours = -4 if dst_start <= naive_dt < dst_end else -5
    return datetime.timezone(datetime.timedelta(hours=hours))


def eastern_epoch(naive_dt):
    """Epoch seconds for a naive datetime read as US Eastern wall-clock time."""
    return naive_dt.replace(tzinfo=_eastern_tz(naive_dt)).timestamp()


def _iso_epoch(text):
    """'2026-11-26T18:00:00.0000000Z' / '2026-11-26T18:00Z' -> epoch, or None."""
    if not text:
        return None
    t = text.strip().rstrip('Z')
    t = re.sub(r'(\.\d{1,6})\d*$', r'\1', t)
    for fmt in ('%Y-%m-%dT%H:%M:%S.%f', '%Y-%m-%dT%H:%M:%S', '%Y-%m-%dT%H:%M'):
        try:
            return datetime.datetime.strptime(t, fmt).replace(
                tzinfo=datetime.timezone.utc).timestamp()
        except ValueError:
            continue
    return None


def nfl_season(now=None):
    """The NFL season year a moment belongs to: Jan-Feb belong to the previous year's."""
    d = datetime.datetime.fromtimestamp(now or time.time(), datetime.timezone.utc)
    return d.year if d.month >= 3 else d.year - 1


# --------------------------------------------------------------------------------------
# The DraftKings lobby and salary pool
# --------------------------------------------------------------------------------------

LOBBY_TTL = 300


def lobby(force=False):
    """The raw NFL lobby payload. Cached LOBBY_TTL on disk so N strategies share one read."""
    if not force:
        cached = _cache_read('lobby_nfl', LOBBY_TTL)
        if cached:
            return cached
    data = _get(LOBBY_URL, params={'sport': 'NFL'})
    # Only the two lists anything reads: the full payload is ~6MB of contests.
    slim = {'DraftGroups': data.get('DraftGroups') or [],
            'Contests': [_slim_contest(c) for c in data.get('Contests') or []]}
    _cache_write('lobby_nfl', slim)
    return slim


def _slim_contest(c):
    return {k: c.get(k) for k in ('id', 'n', 'a', 'po', 'm', 'nt', 'mec', 'sd', 'dg',
                                  'gameType')}


def ping():
    try:
        return bool(lobby().get('DraftGroups') is not None)
    except Exception:
        return False


def classic_slates(data=None):
    """Every NFL Classic draft group with at least MIN_GAMES games, soonest lock first.

    [{'dg', 'label', 'lock_ts', 'game_count'}]. `lock_ts` is the draft group's StartDate,
    which is the first game's kickoff -- DraftKings locks each player at his own game's
    kickoff, but a lineup is a single entry and has to be in before the first.
    """
    data = data if data is not None else lobby()
    out = []
    for g in data.get('DraftGroups') or []:
        if g.get('GameTypeId') != CLASSIC_GAME_TYPE or g.get('Sport') not in (None, 'NFL'):
            continue
        if (g.get('GameCount') or 0) < MIN_GAMES:
            continue
        lock = _iso_epoch(g.get('StartDate'))
        if lock is None:
            continue
        suffix = (g.get('ContestStartTimeSuffix') or '').strip().strip('()') or 'Main'
        out.append({'dg': int(g['DraftGroupId']), 'label': suffix, 'lock_ts': lock,
                    'game_count': int(g.get('GameCount') or 0)})
    out.sort(key=lambda s: s['lock_ts'])
    return out


def free_contests(dg, data=None):
    """Free (entry fee 0) contests on draft group `dg`, richest first."""
    data = data if data is not None else lobby()
    out = []
    for c in data.get('Contests') or []:
        if c.get('dg') != dg or c.get('a') not in (0, 0.0):
            continue
        out.append({'id': c.get('id'), 'name': c.get('n'), 'prize_pool': c.get('po') or 0,
                    'entries': c.get('nt'), 'max_entries': c.get('m'),
                    'per_user': c.get('mec')})
    out.sort(key=lambda c: -(c['prize_pool'] or 0))
    return out


_GAME_INFO_RE = re.compile(r'^\s*([A-Z]{2,4})@([A-Z]{2,4})\s+(\d{2}/\d{2}/\d{4})\s+'
                           r'(\d{1,2}:\d{2}[AP]M)')


def parse_salary_csv(text):
    """The salary CSV -> [player]. Rows without a salary (a LOCKED pool) are dropped.

    player = {'id', 'name', 'pos', 'roster': ['RB', 'FLEX'], 'salary', 'team', 'opp',
              'home', 'game_ts', 'avg_ppg', 'status'}
    """
    text = text.lstrip('﻿')
    players = []
    for row in csv.DictReader(io.StringIO(text)):
        try:
            salary = int(float(row.get('Salary') or ''))
            pid = str(int(row['ID']))
        except (KeyError, TypeError, ValueError):
            continue
        team = (row.get('TeamAbbrev') or '').strip().upper()
        info = row.get('Game Info') or ''
        m = _GAME_INFO_RE.match(info)
        opp = home = game_ts = None
        if m:
            away_t, home_t = m.group(1), m.group(2)
            home = team == home_t
            opp = away_t if home else home_t
            try:
                naive = datetime.datetime.strptime(f'{m.group(3)} {m.group(4)}',
                                                   '%m/%d/%Y %I:%M%p')
                game_ts = eastern_epoch(naive)
            except ValueError:
                game_ts = None
        roster = [s for s in (row.get('Roster Position') or '').split('/') if s]
        try:
            avg = float(row.get('AvgPointsPerGame') or 0.0)
        except ValueError:
            avg = 0.0
        players.append({
            'id': pid, 'name': (row.get('Name') or '').strip(),
            'pos': (row.get('Position') or '').strip().upper(), 'roster': roster,
            'salary': salary, 'team': team, 'opp': opp, 'home': home,
            'game_ts': game_ts, 'avg_ppg': avg,
            'status': (row.get('Status') or '').strip().upper(),
        })
    return players


def salaries(dg):
    """Live salary pool for draft group `dg` (uncached: injury status moves until lock)."""
    text = _get(SALARY_URL, params={'contestTypeId': CLASSIC_CONTEST_TYPE,
                                    'draftGroupId': dg}, as_json=False)
    return parse_salary_csv(text)


# --------------------------------------------------------------------------------------
# ESPN: the schedule, the lines, the box scores
# --------------------------------------------------------------------------------------

def _scoreboard_events(params, ttl):
    key = 'sb_' + '_'.join(f'{k}{v}' for k, v in sorted(params.items()))
    cached = _cache_read(key, ttl)
    if cached is not None:
        return cached
    data = _get(f'{ESPN_SITE}/scoreboard', params=params)
    events = [_normalize_event(e) for e in data.get('events') or []]
    events = [e for e in events if e]
    _cache_write(key, events)
    return events


def _normalize_event(event):
    comp = (event.get('competitions') or [{}])[0]
    home = away = None
    for t in comp.get('competitors') or []:
        side = {'team': dk_team((t.get('team') or {}).get('abbreviation')),
                'score': t.get('score')}
        if t.get('homeAway') == 'home':
            home = side
        elif t.get('homeAway') == 'away':
            away = side
    if not home or not away:
        return None
    odds = (comp.get('odds') or [{}])[0] or {}
    total, spread = odds.get('overUnder'), odds.get('spread')
    home_implied = away_implied = None
    try:
        if total is not None and spread is not None:
            # ESPN's `spread` is the HOME side's line: -10 means home favored by 10.
            home_implied = round((float(total) - float(spread)) / 2, 2)
            away_implied = round((float(total) + float(spread)) / 2, 2)
    except (TypeError, ValueError):
        pass
    status = (comp.get('status') or {}).get('type') or {}
    return {'event_id': str(event.get('id')), 'start_ts': _iso_epoch(event.get('date')),
            'home': home['team'], 'away': away['team'],
            'home_score': _int(home['score']), 'away_score': _int(away['score']),
            'completed': bool(status.get('completed')), 'state': status.get('state'),
            'total': total, 'spread': spread,
            'home_implied': home_implied, 'away_implied': away_implied}


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def week_events(season, week, seasontype=2, ttl=600):
    """ESPN's events for one NFL week. Short TTL: lines and statuses move."""
    return _scoreboard_events({'seasontype': seasontype, 'week': week, 'dates': season}, ttl)


def events_between(start_ts, end_ts):
    """Every ESPN event kicking off in [start_ts, end_ts], by calendar date."""
    out, seen = [], set()
    day = datetime.datetime.fromtimestamp(start_ts - 6 * 3600, datetime.timezone.utc).date()
    last = datetime.datetime.fromtimestamp(end_ts + 6 * 3600, datetime.timezone.utc).date()
    while day <= last:
        for e in _scoreboard_events({'dates': day.strftime('%Y%m%d')}, 600):
            if e['event_id'] in seen or e['start_ts'] is None:
                continue
            if start_ts - 60 <= e['start_ts'] <= end_ts + 60:
                seen.add(e['event_id'])
                out.append(e)
        day += datetime.timedelta(days=1)
    return out


_SUFFIX_RE = re.compile(r'\b(jr|sr|ii|iii|iv|v)\b')


def norm_name(name):
    """'Kenneth Walker III' / 'Walker III, Kenneth' -> 'kenneth walker'."""
    n = (name or '').lower()
    if ',' in n:
        last, first = n.split(',', 1)
        n = f'{first} {last}'
    n = n.replace('.', '').replace("'", '').replace('-', ' ')
    n = _SUFFIX_RE.sub(' ', n)
    return ' '.join(n.split())


def _stat_rows(team_block):
    """{category: [(athlete_id, display_name, {key: value_str})]} for one team."""
    out = {}
    for cat in team_block.get('statistics') or []:
        keys = cat.get('keys') or []
        rows = []
        for a in cat.get('athletes') or []:
            ath = a.get('athlete') or {}
            stats = dict(zip(keys, a.get('stats') or []))
            rows.append((str(ath.get('id')), ath.get('displayName') or '', stats))
        out[cat.get('name')] = rows
    return out


def _num(v):
    try:
        return float(str(v).split('/')[0].split('-')[0])
    except (TypeError, ValueError):
        return 0.0


# DraftKings NFL Classic scoring. Kept as data so the prompt and the docs can quote it
# and so a change is one place.
SCORING = {
    'pass_td': 4, 'pass_yd': 0.04, 'pass_300': 3, 'int': -1,
    'rush_td': 6, 'rush_yd': 0.1, 'rush_100': 3,
    'rec_td': 6, 'rec_yd': 0.1, 'rec_100': 3, 'rec': 1,
    'ret_td': 6, 'fum_lost': -1, 'two_pt': 2,
    'dst_sack': 1, 'dst_int': 2, 'dst_fr': 2, 'dst_td': 6, 'dst_safety': 2,
}
# Points allowed -> DST points, as (upper bound inclusive, points).
DST_PA = ((0, 10), (6, 7), (13, 4), (20, 1), (27, 0), (34, -1), (10 ** 6, -4))


def dk_points(s):
    """DraftKings points for one offensive player's stat line (a dict of floats)."""
    S = SCORING
    pts = (s.get('pass_yd', 0) * S['pass_yd'] + s.get('pass_td', 0) * S['pass_td']
           + s.get('int', 0) * S['int']
           + s.get('rush_yd', 0) * S['rush_yd'] + s.get('rush_td', 0) * S['rush_td']
           + s.get('rec_yd', 0) * S['rec_yd'] + s.get('rec_td', 0) * S['rec_td']
           + s.get('rec', 0) * S['rec']
           + s.get('ret_td', 0) * S['ret_td'] + s.get('fum_lost', 0) * S['fum_lost']
           + s.get('two_pt', 0) * S['two_pt'])
    if s.get('pass_yd', 0) >= 300:
        pts += S['pass_300']
    if s.get('rush_yd', 0) >= 100:
        pts += S['rush_100']
    if s.get('rec_yd', 0) >= 100:
        pts += S['rec_100']
    return round(pts, 2)


def dst_points(d):
    """DraftKings points for one DST: {'sacks', 'ints', 'fr', 'tds', 'safeties', 'pa'}."""
    S = SCORING
    pts = (d.get('sacks', 0) * S['dst_sack'] + d.get('ints', 0) * S['dst_int']
           + d.get('fr', 0) * S['dst_fr'] + d.get('tds', 0) * S['dst_td']
           + d.get('safeties', 0) * S['dst_safety'])
    pa = d.get('pa', 0)
    for bound, value in DST_PA:
        if pa <= bound:
            pts += value
            break
    return round(pts, 2)


def _two_point_names(scoring_plays):
    """Normalized names credited with a successful two-point conversion. Best effort:
    ESPN writes these as free text, e.g. '(Joe Burrow Pass to Tee Higgins for Two-Point
    Conversion)'. A pass credits both passer and receiver, as DraftKings does."""
    names = []
    for play in scoring_plays or []:
        text = play.get('text') or ''
        if 'two-point' not in text.lower() or 'failed' in text.lower():
            continue
        m = re.search(r'\(([^()]*two-point[^()]*)\)', text, re.I)
        if not m:
            continue
        inner = m.group(1)
        pm = re.match(r'\s*(.+?)\s+pass to\s+(.+?)\s+for two-point', inner, re.I)
        if pm:
            names += [norm_name(pm.group(1)), norm_name(pm.group(2))]
            continue
        rm = re.match(r'\s*(.+?)\s+(?:run|rush)\s+for two-point', inner, re.I)
        if rm:
            names.append(norm_name(rm.group(1)))
    return names


def box_points(event_id, ttl=None):
    """Computed DraftKings points for one game, or None if ESPN has no box score yet.

    {'final': bool, 'players': {'<norm name>|<TEAM>': {'name', 'team', 'pts'}},
     'dst': {'<TEAM>': pts}}

    A final game's result is cached forever; anything else for 10 minutes.
    """
    key = f'box_{event_id}'
    cached = _cache_read(key, None)
    if cached and cached.get('final'):
        return cached
    cached = _cache_read(key, 600 if ttl is None else ttl)
    if cached:
        return cached
    data = _get(f'{ESPN_SITE}/summary', params={'event': event_id})
    result = _box_from_summary(data)
    if result is not None:
        _cache_write(key, result)
    return result


def _box_from_summary(data):
    box = data.get('boxscore') or {}
    teams = box.get('players') or []
    if len(teams) != 2:
        return None
    header = ((data.get('header') or {}).get('competitions') or [{}])[0]
    final = bool(((header.get('status') or {}).get('type') or {}).get('completed'))
    scores = {}
    for c in header.get('competitors') or []:
        scores[dk_team((c.get('team') or {}).get('abbreviation'))] = _int(c.get('score')) or 0

    two_pt = _two_point_names(data.get('scoringPlays'))
    safeties = {}
    for play in data.get('scoringPlays') or []:
        if 'safety' in ((play.get('type') or {}).get('text') or '').lower():
            t = dk_team((play.get('team') or {}).get('abbreviation'))
            safeties[t] = safeties.get(t, 0) + 1

    lines, team_def = {}, {}
    for block in teams:
        team = dk_team((block.get('team') or {}).get('abbreviation'))
        rows = _stat_rows(block)
        d = {'sacks': 0.0, 'ints': 0.0, 'fr': 0.0, 'tds': 0.0}

        def line(aid, name):
            k = f'{norm_name(name)}|{team}'
            return lines.setdefault(k, {'name': name, 'team': team, 'stats': {}})['stats']

        for aid, name, s in rows.get('passing', []):
            st = line(aid, name)
            st['pass_yd'] = st.get('pass_yd', 0) + _num(s.get('passingYards'))
            st['pass_td'] = st.get('pass_td', 0) + _num(s.get('passingTouchdowns'))
            st['int'] = st.get('int', 0) + _num(s.get('interceptions'))
        for aid, name, s in rows.get('rushing', []):
            st = line(aid, name)
            st['rush_yd'] = st.get('rush_yd', 0) + _num(s.get('rushingYards'))
            st['rush_td'] = st.get('rush_td', 0) + _num(s.get('rushingTouchdowns'))
        for aid, name, s in rows.get('receiving', []):
            st = line(aid, name)
            st['rec'] = st.get('rec', 0) + _num(s.get('receptions'))
            st['rec_yd'] = st.get('rec_yd', 0) + _num(s.get('receivingYards'))
            st['rec_td'] = st.get('rec_td', 0) + _num(s.get('receivingTouchdowns'))
        for aid, name, s in rows.get('fumbles', []):
            line(aid, name)['fum_lost'] = _num(s.get('fumblesLost'))
            d['fr'] += _num(s.get('fumblesRecovered'))
        for cat, key in (('kickReturns', 'kickReturnTouchdowns'),
                         ('puntReturns', 'puntReturnTouchdowns')):
            for aid, name, s in rows.get(cat, []):
                tds = _num(s.get(key))
                if tds:
                    st = line(aid, name)
                    st['ret_td'] = st.get('ret_td', 0) + tds
                    d['tds'] += tds
        for aid, name, s in rows.get('defensive', []):
            d['sacks'] += _num(s.get('sacks'))
            d['tds'] += _num(s.get('defensiveTouchdowns'))
        for aid, name, s in rows.get('interceptions', []):
            d['ints'] += _num(s.get('interceptions'))
        team_def[team] = d

    # Fumble recoveries listed under a team's own fumbles block include its own
    # recoveries of its own fumbles; the defensive number is the OPPONENT's lost fumbles.
    lost = {}
    for k, v in lines.items():
        lost[v['team']] = lost.get(v['team'], 0) + v['stats'].get('fum_lost', 0)

    players = {}
    for k, v in lines.items():
        st = dict(v['stats'])
        st['two_pt'] = sum(1 for n in two_pt if f'{n}|{v["team"]}' == k)
        players[k] = {'name': v['name'], 'team': v['team'], 'pts': dk_points(st)}

    dst = {}
    team_list = list(team_def)
    for team in team_list:
        opp = next((t for t in team_list if t != team), None)
        d = dict(team_def[team])
        d['fr'] = lost.get(opp, 0)
        d['safeties'] = safeties.get(team, 0)
        opp_def_tds = team_def.get(opp, {}).get('tds', 0)
        # Approximate "points scored while this DST was on the field": take away the
        # opponent's own defensive/return touchdowns, at 7 apiece.
        d['pa'] = max(0, (scores.get(opp) or 0) - 7 * opp_def_tds)
        dst[team] = dst_points(d)
    return {'final': final, 'players': players, 'dst': dst}


# --------------------------------------------------------------------------------------
# Current-season form: every played regular-season game, scored
# --------------------------------------------------------------------------------------

def season_log(season, max_week=18, progress=None):
    """{'<norm name>|<TEAM>': [[week, pts], ...]} and {'DST|<TEAM>': [...]} for every
    COMPLETED regular-season game of `season`, computed from ESPN box scores.

    Expensive the first time (one request per game, ~270 by season's end) and cheap after
    (a final box score is cached forever). Called by dknfl_settle.py's daemon, never on a
    strategy's tick; strategies read the file it writes (see dknfl_book.player_history).
    """
    log = {}
    for week in range(1, max_week + 1):
        try:
            events = week_events(season, week, ttl=3600)
        except Exception:
            continue
        for e in events:
            if not e['completed']:
                continue
            try:
                box = box_points(e['event_id'])
            except Exception:
                continue
            if not box or not box.get('final'):
                continue
            for k, v in box['players'].items():
                log.setdefault(k, []).append([week, v['pts']])
            for team, pts in box['dst'].items():
                log.setdefault(f'DST|{team}', []).append([week, pts])
        if progress:
            progress(week)
    return log


# --------------------------------------------------------------------------------------
# RotoGuru: the historical replay pool
# --------------------------------------------------------------------------------------

ROTOGURU_YEARS = (2018, 2019, 2020, 2021)
_RG_POS = {'QB': 'QB', 'RB': 'RB', 'WR': 'WR', 'TE': 'TE', 'DEF': 'DST', 'DST': 'DST'}


def rotoguru_week(year, week):
    """[{'name', 'pos', 'team', 'opp', 'home', 'salary', 'pts'}] for one historical week,
    or [] if RotoGuru has nothing for it. Cached forever: history does not change."""
    key = f'rg_{year}_{week}'
    cached = _cache_read(key, None)
    if cached is not None:
        return cached
    text = _get(ROTOGURU_URL, params={'week': week, 'year': year, 'game': 'dk',
                                      'scsv': 1}, as_json=False)
    rows = []
    body = re.sub(r'<[^>]+>', '\n', text)
    for line in body.splitlines():
        parts = line.strip().split(';')
        if len(parts) < 10 or parts[0] != str(week) or parts[1] != str(year):
            continue
        pos = _RG_POS.get(parts[4].upper())
        try:
            salary = int(parts[9])
            pts = float(parts[8])
        except ValueError:
            continue
        if pos is None or salary <= 0:
            continue
        rows.append({'name': parts[3].strip(), 'pos': pos, 'team': parts[5].upper(),
                     'opp': parts[7].upper(), 'home': parts[6].lower() == 'h',
                     'salary': salary, 'pts': pts})
    _cache_write(key, rows)
    return rows
