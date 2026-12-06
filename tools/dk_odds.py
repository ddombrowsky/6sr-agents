#!/usr/bin/env python3
"""Keyless reads of DraftKings' own game lines -- the "world" for domain_draftkings.py.

This is kalshi_api.py's role in the Kalshi domain and price_feed.py's in sdex: a thin,
dependency-light wrapper where every function returns None (or an empty list) on any
failure rather than raising, and nothing requires an account or an API key.

WHY THIS DOES NOT TALK TO DRAFTKINGS DIRECTLY -- read before "fixing" the base URL
=================================================================================
The obvious source is DraftKings itself, and it does not work. Measured 2026-08-23 from
this container's network:

  * `api.draftkings.com` (the endpoints documented at github.com/SeanDrum/Draft-Kings-API
    -Documentation) answers 200, but it is the DAILY FANTASY api -- contests, draft
    groups, draftable players, salaries. It carries no game odds of any kind, so it
    cannot answer "what price is the book laying on this team," which is the only
    question this domain asks.
  * `sportsbook.draftkings.com/sites/US-SB/api/v5/eventgroups/<id>` -- the sportsbook
    JSON the odds actually live behind -- answers 403 from AkamaiGHost on every regional
    host (US-SB, US-NJ-SB, US-NH-SB) and the newer /api/sportscontent/ paths, with any
    combination of browser User-Agent, Referer, Origin and Sec-Fetch headers. It is a
    path-level bot rule, not a UA or IP check: the HTML page at
    sportsbook.draftkings.com/leagues/baseball/mlb answers 200 from the same client.
    Scraping that page does not help either -- its `window.__INITIAL_STATE__` ships with
    `"eventGroups":{}` and `"outcomes":[]` and hydrates from the blocked API.

ESPN publishes DraftKings' line as a named odds provider (`provider.id == '100'`,
`provider.name == 'DraftKings'`), keylessly, and that is what this module reads. The
numbers are DraftKings' -- moneyline, run/point spread and total -- not a consensus or a
competitor's. Two endpoints, for two different jobs:

  * site.api.espn.com .../scoreboard?dates=YYYYMMDD -- the day's slate: teams, start
    times, status, live scores, and (for games that have NOT started yet) the current DK
    line. This is what the morning placement pass and the settlement daemon read. `dates` is
    ALWAYS sent and is always an Eastern calendar date -- see _scoreboard() for what
    happens when you let ESPN pick the day instead.
  * sports.core.api.espn.com .../events/<id>/competitions/<id>/odds -- one game's DK
    line including `open` and `close`, AND IT SURVIVES THE GAME. The scoreboard drops the
    odds block the moment a game goes in-progress (verified: every 'post' game on
    2026-06-15 has scores and no odds), so a past slate read from the scoreboard alone
    has outcomes but no prices. This endpoint is what makes dk_backtest.py possible at
    all -- without it the domain would have no offline replay and could not satisfy
    domain.py's criterion 2.

Verified live 2026-08-23: DK lines present for MLB 2026-04-01, NFL 2025-12-14 and NBA
2026-01-15, i.e. all three leagues, months back.

ODDS ARE AMERICAN INTEGERS, PROBABILITIES ARE DEVIGGED
======================================================
`home_ml`/`away_ml` are DraftKings' American odds exactly as published (-198, +162).
`home_prob`/`away_prob` are those two prices converted to implied probabilities and then
NORMALIZED TO SUM TO 1 (see devig()). The raw implied probabilities sum to more than 1 --
that excess is the book's margin -- and a strategy comparing its own belief against the
raw number would "find edge" on every underdog in the league purely by mis-reading the
vig as a mispricing. The devigged pair is the book's actual opinion, and it is what
domain_draftkings scores against as the null.

SEASONS ARE REAL AND A LEAGUE CAN BE EMPTY
==========================================
MLB, NFL and NBA do not overlap cleanly: on 2026-08-23 MLB had a 15-game slate, NFL 16
preseason games and NBA exactly 1. An empty league is a normal answer here, never an
error -- see domain_draftkings.observe()'s note on why "nothing is on today" must not be
allowed to halt a cycle.
"""
import datetime
import json
import os
import time
from pathlib import Path

import requests

_SITE = 'https://site.api.espn.com/apis/site/v2/sports'
_CORE = 'https://sports.core.api.espn.com/v2/sports'
_TIMEOUT = 15

# ESPN's own id for DraftKings in the odds provider list. Everything in this module is
# filtered to it: a game priced only by some other book is treated as unpriced, because
# this domain's entire premise is that the price is DraftKings'.
DK_PROVIDER_ID = '100'
DK_PROVIDER_NAME = 'DraftKings'

# league code -> (espn sport path, espn league path). The keys are what appears in a
# strategy's config and in every log row.
LEAGUES = {
    'MLB': ('baseball', 'mlb'),
    'NFL': ('football', 'nfl'),
    'NBA': ('basketball', 'nba'),
}

# Shared on-disk cache, same shape and same reason as kalshi_api.py's: a population of
# strategies on a tick loop must not each fetch its own copy of the same slate.
import loop_cache

_CACHE_PATH = loop_cache.DIR / '.dk_odds_cache.json'
_SLATE_TTL = 120          # the day's board, while it is still moving
_RESULT_TTL = 60          # in-progress scores
_PAST_TTL = 7 * 24 * 3600  # a settled game's line and score never change again
_TEAMS_TTL = 7 * 24 * 3600 # franchises move on the order of years

# ESPN is not documented and not ours; rate-limit like kalshi_api does rather than
# assume a burst is fine. dk_backtest.py walks a month of slates one game at a time and
# is by far the heaviest caller.
_MIN_INTERVAL = 0.12
_MAX_RETRIES = 3
_last_request_ts = [0.0]


# --------------------------------------------------------------------------------------
# The Eastern clock. A US sports slate belongs to an Eastern calendar date and to nothing
# else -- not to UTC, and above all not to ESPN's own idea of what day it is.
#
# These live HERE, in the lowest layer, rather than beside the rest of the domain's clock
# rules in dk_book (BET_HOUR_ET/BET_MINUTE_ET, in_bet_window): dk_book imports this
# dependency can only run one way, and two copies of a DST rule is a thing that drifts.
# dk_book re-exports eastern_now/slate_date, so its own callers are unchanged. What stayed
# in dk_book is the part that is domain POLICY -- when to bet -- rather than calendar fact.
# --------------------------------------------------------------------------------------

def _eastern_offset(now_utc):
    """Hours to add to UTC for US Eastern at `now_utc`. -4 during EDT, -5 during EST.

    Computed rather than looked up because a container without tzdata makes
    zoneinfo.ZoneInfo('America/New_York') raise, and a slate read that failed on a missing
    timezone database would look exactly like a day with no games on it. zoneinfo is still
    tried first -- it is right about every historical rule change; this is the fallback,
    implementing the post-2007 US rule (EDT from the second Sunday in March to the first
    Sunday in November).
    """
    try:
        from zoneinfo import ZoneInfo
        offset = now_utc.replace(tzinfo=datetime.timezone.utc).astimezone(
            ZoneInfo('America/New_York')).utcoffset()
        if offset is not None:
            return offset.total_seconds() / 3600.0
    except Exception:
        pass
    year = now_utc.year
    march = datetime.datetime(year, 3, 8)
    dst_start = march + datetime.timedelta(days=(6 - march.weekday()) % 7, hours=7)
    november = datetime.datetime(year, 11, 1)
    dst_end = november + datetime.timedelta(days=(6 - november.weekday()) % 7, hours=6)
    return -4.0 if dst_start <= now_utc.replace(tzinfo=None) < dst_end else -5.0


def eastern_now(now=None):
    """`now` (a UTC datetime, default: this moment) as naive US Eastern wall-clock."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    now = now.replace(tzinfo=None) if now.tzinfo is None else now.astimezone(
        datetime.timezone.utc).replace(tzinfo=None)
    return now + datetime.timedelta(hours=_eastern_offset(now))


def slate_date(now=None):
    """The 'YYYYMMDD' board key for `now` -- the Eastern calendar date, which is the day
    a US sports slate belongs to."""
    return eastern_now(now).strftime('%Y%m%d')


def _immutable_before(now=None):
    """The newest 'YYYYMMDD' board old enough that, at `now`, everything on it has
    certainly finished.

    A slate may only be cached for _PAST_TTL once nothing on it can still change, and
    "earlier than today" does NOT establish that. A west-coast night game struck on the
    23rd is in the fourth inning at 00:30 Eastern on the 24th; freezing that board for a
    week hands dk_settle.py a permanently non-final payload and the bet never settles.
    (The pre-Eastern version of this check compared against a UTC date, which rolls at 8pm
    Eastern and so froze boards while the evening's first pitches were still being thrown.)

    One day of cushion covers it -- no game runs twenty-four hours -- and costs only that
    yesterday's board is re-fetched on the 120s TTL for one extra day. dk_backtest.py, the
    only caller that walks many past slates, is always further back than that and keeps
    the cheap path.

    `now` IS A PARAMETER BECAUSE THE ANSWER IS ASKED OF THE PAST AS WELL AS OF NOW.
    A cached board is only entitled to the long TTL if it was already immutable AT THE
    MOMENT IT WAS WRITTEN -- see _scoreboard. Evaluating this against the read clock
    instead retroactively promotes a snapshot taken while the board was still moving.
    """
    return (eastern_now(now) - datetime.timedelta(days=1)).strftime('%Y%m%d')


def _cache_entry(key):
    """The raw {'ts', 'value'} row for `key`, or None. Callers whose TTL depends on when
    the row was written (only _scoreboard, so far) need the timestamp, not just the value."""
    try:
        return json.loads(_CACHE_PATH.read_text()).get(key) or None
    except Exception:
        return None


def _cache_read(key, ttl):
    entry = _cache_entry(key)
    try:
        if entry and time.time() - entry['ts'] < ttl:
            return entry['value']
    except Exception:
        pass
    return None


def _cache_write(key, value):
    try:
        data = {}
        if _CACHE_PATH.exists():
            try:
                data = json.loads(_CACHE_PATH.read_text())
            except Exception:
                data = {}
        data[key] = {'ts': time.time(), 'value': value}
        cutoff = time.time() - _PAST_TTL * 2
        data = {k: v for k, v in data.items() if v.get('ts', 0) > cutoff}
        tmp = _CACHE_PATH.with_suffix('.tmp')
        tmp.write_text(json.dumps(data))
        tmp.replace(_CACHE_PATH)   # atomic; strategies read this concurrently
    except Exception:
        pass


def _get(url, params=None):
    for attempt in range(_MAX_RETRIES + 1):
        wait = _MIN_INTERVAL - (time.time() - _last_request_ts[0])
        if wait > 0:
            time.sleep(wait)
        _last_request_ts[0] = time.time()
        resp = requests.get(url, params=params or {}, timeout=_TIMEOUT)
        if resp.status_code in (429, 503) and attempt < _MAX_RETRIES:
            time.sleep(2 ** attempt)
            continue
        resp.raise_for_status()
        return resp.json()


# --------------------------------------------------------------------------------------
# Odds arithmetic. Small, exact, and used by every other module in this domain -- the
# backtest, the book and the template's decide() must all price a bet identically or the
# null baseline stops meaning anything.
# --------------------------------------------------------------------------------------

def implied_prob(american):
    """American odds -> the book's raw implied probability, vig included. None if
    unparseable. -200 -> 0.667, +150 -> 0.4."""
    try:
        a = float(american)
    except (TypeError, ValueError):
        return None
    if a == 0:
        return None
    if a < 0:
        return (-a) / ((-a) + 100.0)
    return 100.0 / (a + 100.0)


def profit_on_win(american, stake):
    """What a winning `stake` returns ON TOP of the stake. -200 with $10 -> $5.00,
    +150 with $10 -> $15.00. None if unparseable."""
    try:
        a = float(american)
        s = float(stake)
    except (TypeError, ValueError):
        return None
    if a == 0:
        return None
    if a < 0:
        return s * 100.0 / (-a)
    return s * a / 100.0


def devig(home_ml, away_ml):
    """(home_prob, away_prob) summing to 1, or (None, None).

    The two raw implied probabilities sum to 1 + margin; this splits that excess
    proportionally (the standard multiplicative method). See the module docstring for why
    the raw numbers must never be handed out as "the book's probability" -- a -110/-110
    pair is 0.524/0.524, and a strategy told the underdog's true chance is 0.524 when the
    book means 0.5 would think it had found a 2.4-point edge on a coin flip.
    """
    ph, pa = implied_prob(home_ml), implied_prob(away_ml)
    if ph is None or pa is None:
        return None, None
    total = ph + pa
    if total <= 0:
        return None, None
    return ph / total, pa / total


def vig(home_ml, away_ml):
    """The book's margin on this game as a fraction, e.g. 0.045 for a 4.5% hold. None if
    either side is unpriced."""
    ph, pa = implied_prob(home_ml), implied_prob(away_ml)
    if ph is None or pa is None:
        return None
    return (ph + pa) - 1.0


# --------------------------------------------------------------------------------------
# Reads.
# --------------------------------------------------------------------------------------

def _epoch(iso_ts):
    """ESPN's 'YYYY-MM-DDTHH:MMZ' (sometimes with seconds) -> unix epoch, or None."""
    if not iso_ts:
        return None
    for fmt in ('%Y-%m-%dT%H:%MZ', '%Y-%m-%dT%H:%M:%SZ', '%Y-%m-%dT%H:%M:%S.%fZ'):
        try:
            return datetime.datetime.strptime(iso_ts, fmt).replace(
                tzinfo=datetime.timezone.utc).timestamp()
        except Exception:
            continue
    return None


def _american(value):
    """ESPN reports a moneyline as an int (-198), a float (-198.0) or a string ('+162'),
    depending on which of the two APIs and which sub-object it came from. One integer, or
    None."""
    if value is None:
        return None
    try:
        return int(round(float(str(value).replace('+', '').strip())))
    except (TypeError, ValueError):
        return None


def _dk_block(odds_list):
    """The DraftKings entry out of a scoreboard `competition.odds` list, or None."""
    for entry in odds_list or []:
        provider = entry.get('provider') or {}
        if str(provider.get('id')) == DK_PROVIDER_ID:
            return entry
    return None


def _moneyline(odds_entry, side):
    """`side`'s American moneyline out of an ESPN odds object, whichever of the two
    shapes it is in. None if this book has not priced that side.

    THE TWO APIS DISAGREE ABOUT WHERE THE PRICE LIVES, and they disagree silently -- both
    return a `homeTeamOdds` object, so reading only one shape yields None for every game
    on the other endpoint rather than an error:

      * core API   -> homeTeamOdds.moneyLine is the number (-198), and
                      homeTeamOdds.close.moneyLine.american is the string form.
      * scoreboard -> homeTeamOdds carries only favorite/underdog/team, and the price is
                      in a sibling `moneyline` block: moneyline.home.close.odds ('+110').

    Preference order is close, then open, then whatever bare number is present: `close`
    is the freshest reading on a board that is still moving, which is what a placement
    pass wants. dk_backtest.py deliberately asks for the OPEN line instead and does so
    explicitly through closing_odds(), rather than by changing this order.
    """
    team_odds = odds_entry.get(f'{side}TeamOdds') or {}
    for path in (('close', 'moneyLine', 'american'), ('current', 'moneyLine', 'american'),
                 ('open', 'moneyLine', 'american')):
        node = team_odds
        for key in path:
            node = (node or {}).get(key) if isinstance(node, dict) else None
        value = _american(node)
        if value is not None:
            return value
    value = _american(team_odds.get('moneyLine'))
    if value is not None:
        return value
    block = (odds_entry.get('moneyline') or {}).get(side) or {}
    for key in ('close', 'current', 'open'):
        value = _american((block.get(key) or {}).get('odds'))
        if value is not None:
            return value
    return None


def _normalize_game(league, event, odds_entry):
    """One ESPN event -> the flat shape every caller in this domain reads.

    `home_ml`/`away_ml` are None whenever DraftKings has not priced the game (or has
    stopped publishing once it starts); everything else is always populated.
    """
    competition = (event.get('competitions') or [{}])[0]
    home = away = None
    for team in competition.get('competitors') or []:
        side = {'abbreviation': (team.get('team') or {}).get('abbreviation'),
                'name': (team.get('team') or {}).get('displayName'),
                'score': team.get('score'),
                'winner': team.get('winner')}
        if team.get('homeAway') == 'home':
            home = side
        elif team.get('homeAway') == 'away':
            away = side
    if not home or not away:
        return None
    status = ((competition.get('status') or {}).get('type') or {})
    home_ml = away_ml = None
    total = spread = None
    if odds_entry:
        home_ml = _moneyline(odds_entry, 'home')
        away_ml = _moneyline(odds_entry, 'away')
        total = odds_entry.get('overUnder')
        spread = odds_entry.get('spread')
    home_prob, away_prob = devig(home_ml, away_ml)
    return {
        'event_id': str(event.get('id')),
        'league': league,
        'name': event.get('shortName'),
        'start_ts': _epoch(event.get('date')),
        'state': status.get('state'),            # 'pre' | 'in' | 'post'
        'completed': bool(status.get('completed')),
        'home': home['abbreviation'], 'home_name': home['name'],
        'away': away['abbreviation'], 'away_name': away['name'],
        'home_score': home['score'], 'away_score': away['score'],
        'home_winner': home['winner'], 'away_winner': away['winner'],
        'home_ml': home_ml, 'away_ml': away_ml,
        'home_prob': home_prob, 'away_prob': away_prob,
        'total': total, 'spread': spread,
    }


def _scoreboard(league, date=None):
    """Raw scoreboard payload for `league` on `date` (a 'YYYYMMDD' string, default: today's
    Eastern board). {} on any failure -- never raises.

    `dates` IS ALWAYS SENT, AND date=None MEANS "TODAY IN EASTERN", NOT "LET ESPN DECIDE".
    Omitting the parameter asks ESPN which day it thinks it is, and ESPN's answer is not
    the Eastern calendar date. Observed live 2026-08-24 at 07:56 Eastern: the undated MLB
    scoreboard still returned `day: {'date': '2026-08-23'}` -- fifteen finished games with
    every moneyline dropped -- while `dates=20260824` returned the ten unstarted,
    DraftKings-priced games that were genuinely on the board. The 4am placement pass had
    run against the empty answer a few hours earlier and the entire population struck
    nothing that day, which reads in the logs exactly like a population that chose not to
    bet. Never restore the undated request as an optimization. (That same day is also
    why the placement pass is no longer at 4am -- see dk_book.BET_HOUR_ET: fixing this
    request exposed that DraftKings had not posted the day's lines at 4am either.)

    The cache key is the resolved date for the same reason: 'sb:MLB:today' names a
    different board depending on when it was written, so a row cached at 23:55 could be
    served against the next morning's request.
    """
    paths = LEAGUES.get(league)
    if not paths:
        return {}
    sport, lg = paths
    date = date or slate_date()
    key = f'sb:{league}:{date}'
    # THE TTL IS A PROPERTY OF THE WRITE, NOT OF THE READ.
    # _PAST_TTL says "nothing on this board can change again", and that is only true of a
    # payload FETCHED after the board went immutable. Choosing the TTL from the read clock
    # alone promotes an in-flight snapshot: a board fetched at 23:10 Eastern on its own
    # slate date, with the west-coast games in the sixth inning, is written under
    # _SLATE_TTL, but two days later `date < _immutable_before()` is suddenly true and the
    # same row is served for a week as if final. dk_settle.py then never sees those games
    # finish and the bets stay open forever. Observed exactly that way when the container
    # was stopped overnight across the boundary: 4 of 12 MLB games on 20260831 frozen at
    # completed=False while ESPN had reported all 12 final for a day and a half.
    entry = _cache_entry(key)
    try:
        written = datetime.datetime.fromtimestamp(entry['ts'], datetime.timezone.utc)
        ttl = _PAST_TTL if date < _immutable_before(written) else _SLATE_TTL
        if time.time() - entry['ts'] < ttl:
            return entry['value']
    except Exception:
        pass                # no row, or a row this version cannot read: fetch it again
    try:
        data = _get(f'{_SITE}/{sport}/{lg}/scoreboard', {'dates': date})
    except Exception as e:
        print(f'[dk_odds] scoreboard {league} {date}: {e}')
        return {}
    _cache_write(key, data)
    return data


def slate(league, date=None):
    """Every game in `league` on `date` ('YYYYMMDD', default: today's Eastern board),
    normalized. [] on failure OR on a genuinely empty day -- see the module docstring's
    note on seasons."""
    data = _scoreboard(league, date)
    out = []
    for event in data.get('events') or []:
        competition = (event.get('competitions') or [{}])[0]
        game = _normalize_game(league, event, _dk_block(competition.get('odds')))
        if game:
            out.append(game)
    return out


def open_slate(league, date=None):
    """The games in `league` that have NOT started and that DraftKings has priced --
    i.e. exactly what a strategy is allowed to bet right now.

    A game already in progress is excluded even if it still carries a line: this domain
    places bets on a morning board and nowhere else, and betting a game whose score is
    already known is not a forecast."""
    return [g for g in slate(league, date)
            if g.get('state') == 'pre'
            and g.get('home_ml') is not None and g.get('away_ml') is not None]


def result(league, event_id, date=None):
    """{'event_id', 'winner': 'home'|'away'|'push', 'home_score', 'away_score'} once the
    game is final, else None.

    'push' is a genuine outcome, not an error: NFL games can end tied, and a tie on a
    moneyline returns the stake. "Not final yet" and "could not be fetched" collapse to
    the same None, the same absence policy kalshi_api.get_resolved uses -- the caller
    just asks again on its next pass.
    """
    for game in slate(league, date):
        if game['event_id'] != str(event_id):
            continue
        if not game.get('completed'):
            return None
        if game.get('home_winner'):
            winner = 'home'
        elif game.get('away_winner'):
            winner = 'away'
        else:
            winner = 'push'
        return {'event_id': game['event_id'], 'winner': winner,
                'home_score': game.get('home_score'), 'away_score': game.get('away_score')}
    return None


def closing_odds(league, event_id):
    """DraftKings' open and close moneyline for one game, from the core API, which keeps
    them after the game is over. {'open_home_ml', 'open_away_ml', 'home_ml', 'away_ml',
    'total', 'spread'} or None.

    This exists because the scoreboard drops the odds block once a game starts, so it is
    the ONLY way to price a past slate -- see the module docstring. `home_ml`/`away_ml`
    are the CLOSING line; the `open_*` pair is the one dk_backtest.py replays against,
    because a morning board is much closer to the open than to the close.
    """
    paths = LEAGUES.get(league)
    if not paths:
        return None
    sport, lg = paths
    key = f'odds:{league}:{event_id}'
    cached = _cache_read(key, _PAST_TTL)
    if cached is not None:
        return cached
    url = f'{_CORE}/{sport}/leagues/{lg}/events/{event_id}/competitions/{event_id}/odds'
    try:
        data = _get(url)
    except Exception as e:
        print(f'[dk_odds] closing_odds {league} {event_id}: {e}')
        return None
    entry = None
    for item in data.get('items') or []:
        if str((item.get('provider') or {}).get('id')) == DK_PROVIDER_ID:
            entry = item
            break
    if entry is None:
        return None
    home, away = entry.get('homeTeamOdds') or {}, entry.get('awayTeamOdds') or {}
    out = {
        'home_ml': _moneyline(entry, 'home'),
        'away_ml': _moneyline(entry, 'away'),
        'open_home_ml': _american(((home.get('open') or {}).get('moneyLine') or {}).get('american')),
        'open_away_ml': _american(((away.get('open') or {}).get('moneyLine') or {}).get('american')),
        'total': entry.get('overUnder'),
        'spread': entry.get('spread'),
    }
    _cache_write(key, out)
    return out


def resolved_slate(league, date):
    """Finished games on `date` with DraftKings' price attached -- the replay set's raw
    material. Each entry is a slate() game whose `home_ml`/`away_ml` have been refilled
    from closing_odds() (the scoreboard has none for a game that has ended) and which
    carries a real winner.

    One core-API request per game, so this is the expensive call in this module; it is
    only ever made by dk_backtest.py while building a cached set, never on a tick loop.
    """
    out = []
    for game in slate(league, date):
        if not game.get('completed'):
            continue
        odds = closing_odds(league, game['event_id'])
        if not odds:
            continue
        game = dict(game)
        game['close_home_ml'] = odds.get('home_ml')
        game['close_away_ml'] = odds.get('away_ml')
        # The open is what a morning board most resembles; fall back to the close when ESPN
        # has no opening line for this game rather than dropping the game entirely.
        game['home_ml'] = odds.get('open_home_ml') or odds.get('home_ml')
        game['away_ml'] = odds.get('open_away_ml') or odds.get('away_ml')
        game['home_prob'], game['away_prob'] = devig(game['home_ml'], game['away_ml'])
        game['total'] = odds.get('total')
        game['spread'] = odds.get('spread')
        if game['home_ml'] is None or game['away_ml'] is None:
            continue
        if game.get('home_winner'):
            game['winner'] = 'home'
        elif game.get('away_winner'):
            game['winner'] = 'away'
        else:
            game['winner'] = 'push'
        out.append(game)
    return out


def teams(league):
    """Every team abbreviation in `league`, sorted. [] on failure.

    Used for the team_bias genome: domain_draftkings validates a bias key against this
    and inject_experiments picks from it. Cached for a week -- a franchise abbreviation
    changes on the order of years, and this must not become a per-cycle request.
    """
    paths = LEAGUES.get(league)
    if not paths:
        return []
    sport, lg = paths
    key = f'teams:{league}'
    cached = _cache_read(key, _TEAMS_TTL)
    if cached is not None:
        return cached
    try:
        data = _get(f'{_SITE}/{sport}/{lg}/teams')
    except Exception as e:
        print(f'[dk_odds] teams {league}: {e}')
        return []
    out = []
    for entry in ((data.get('sports') or [{}])[0].get('leagues') or [{}])[0].get('teams') or []:
        abbr = (entry.get('team') or {}).get('abbreviation')
        if abbr:
            out.append(abbr)
    out = sorted(set(out))
    if out:
        _cache_write(key, out)
    return out


def all_teams():
    """{'MLB:ATL', 'NFL:ATL', ...} -- every team, league-qualified.

    LEAGUE-QUALIFIED ON PURPOSE. 'ATL' is a real abbreviation in all three leagues and
    'CHI', 'LA*', 'NY*' and others collide too, so an unqualified team_bias key would
    silently apply a Braves correction to the Falcons and the Hawks.
    """
    out = set()
    for league in LEAGUES:
        for abbr in teams(league):
            out.add(f'{league}:{abbr}')
    return out


def ping():
    """True if a live request to ESPN succeeds -- the reachability half of
    domain_draftkings.observe(). Goes through the same rate limiter as everything else
    and deliberately bypasses the cache, so it cannot mistake a warm cache for a
    reachable API (kalshi_api.ping()'s reasoning, same trap)."""
    try:
        _get(f'{_SITE}/baseball/mlb/scoreboard', {'limit': 1})
        return True
    except Exception as e:
        print(f'[dk_odds] ping: {e}')
        return False


if __name__ == '__main__':
    import sys
    league = sys.argv[1].upper() if len(sys.argv) > 1 else 'MLB'
    date = sys.argv[2] if len(sys.argv) > 2 else None
    games = slate(league, date)
    print(f'{league} {date or "today"}: {len(games)} game(s), '
          f'{len(open_slate(league, date))} open and priced by DraftKings')
    for g in games:
        held = vig(g['home_ml'], g['away_ml'])
        print(f"  {g['event_id']} {g['away']}@{g['home']} [{g['state']}] "
              f"ml {g['away_ml']}/{g['home_ml']} "
              f"devig {None if g['away_prob'] is None else round(g['away_prob'], 3)}/"
              f"{None if g['home_prob'] is None else round(g['home_prob'], 3)} "
              f"vig={None if held is None else round(held, 4)} "
              f"score {g['away_score']}-{g['home_score']}")
