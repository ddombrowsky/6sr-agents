#!/usr/bin/env python3
"""The DraftKings domain: $10 paper moneyline bets on a morning board, scored against the vig.

See DRAFTKINGS.md for the engineering plan this implements. Shape follows domain_kalshi.py
closely -- real external state on its own clock, outcomes that arrive hours later in a
separate process, paper-only throughout -- and differs from it wherever a sportsbook is
not a prediction market.

THE GAME
========
tools/dk_odds.py is the keyless read layer (Horizon's role in domain_sdex.py, kalshi_api's
in domain_kalshi.py). tools/dk_book.py is a supervised single-writer daemon that caches
the day's board so N strategies do not become N times the requests, and it is also the
ledger: place_bet() freezes DraftKings' price into a strategy's own /opt/trades/<name>.log
the moment a bet is struck. tools/dk_settle.py is a second supervised daemon that finds
bets whose game is final and appends the result. tools/dk_backtest.py is the offline
replay over slates that have already been played.

A strategy strikes its whole board once a day, on the first tick at or after 8:30am Eastern,
and then ticks every 5 minutes reading back whatever has settled. The clock lives in
dk_book.in_bet_window(), not in the strategy -- see that function for why a revision must
not own its own bet time.

WHY THE ODDS COME FROM ESPN AND NOT FROM DRAFTKINGS -- read before "fixing" the source
======================================================================================
Because DraftKings' sportsbook API refuses this network and its DFS API has no odds in it.
The full measurement is in tools/dk_odds.py's module docstring. The prices this domain
scores against ARE DraftKings' own -- ESPN publishes them as a named provider -- but they
arrive through ESPN's endpoints, and one consequence matters here: the historical odds
that make dk_backtest.py possible exist only on ESPN's core API. Without that, this domain
could not satisfy domain.py's criterion 2 at all.

WHAT IS BEING SEARCHED FOR, AND WHY THE NULL IS NOT ZERO
========================================================
No strategy beats a sportsbook on average; the margin guarantees it. Scoring here says so
out loud rather than pretending otherwise. Every bet is compared against what that same
bet was worth at DraftKings' own DEVIGGED price, frozen at the moment it was struck:

    expected = p_fair * profit_on_win - (1 - p_fair) * stake

which is negative for essentially every real bet -- it is the vig. That is this domain's
answer to domain.py criterion 3's "a null strategy to measure against", and it is the
strict analogue of domain_kalshi's frozen p_market: a strategy that picks at random earns
exactly this, so score above STARTING_SCORE means finding games the book priced wrong,
not merely backing favorites (which "wins" most bets and still loses money) or backing
longshots (which loses most bets and can look brilliant for a week).

The specific hypothesis the population explores is that the book misprices some TEAMS
persistently. `team_bias` is where that lives in the genome, inject_experiments is the
mechanical channel that introduces one, and dk_book.team_record() is the instrument that
makes the answer visible. It may well be false -- that is what running it finds out.

WHY DEVIGGED, EVERYWHERE
========================
The raw implied probabilities of a two-sided market sum to more than 1, and the excess is
the book's margin. A strategy comparing its belief against the RAW number would find
"edge" on every underdog in the league by mis-reading the margin as a mispricing, and the
population would converge on longshots for a reason that has nothing to do with skill.
dk_odds.devig() normalizes the pair, and both the price a bet is struck at and the null it
is scored against use the normalized number. Do not "simplify" that away.

ONE BET PER GAME, ENFORCED WHERE IT HAPPENS
===========================================
dk_book.place_bet() refuses a second bet on a game this strategy has already bet.
domain_kalshi had to fix the same problem after the fact -- a tick loop re-forecasting one
open market produced hundreds of rows resolving against a single outcome, and everything
that counted rows read one lucky market as hundreds of independent wins. A bet is a
discrete act rather than a free opinion, so here the duplicate is refused at the write and
`count` is a count of real games. That is why CONFIDENCE_PRIOR_N below is much smaller
than domain_kalshi's: it is denominated in games, not in bucket-hours.

STILL NO MONEY, BY CONSTRUCTION
===============================
`caps()` is None and `can_execute_live()` is a constant False, the honest-always-false
pattern of domain_null.py, domain_forecast.py and domain_kalshi.py. There is no order
path, no account and no credentials anywhere in this domain. Real sports betting would be
a separate, later, deliberate decision and is not sketched here.

Select it with DOMAIN=draftkings.
"""
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import domain

NAME = 'draftkings'

# Overridable for the same reason domain_kalshi.TEMPLATE_REPO is: exercised from a scratch
# directory by selftest_domain.py, and from a fresh container's own local template repo by
# whatever runs it for real.
TEMPLATE_REPO = os.environ.get('DK_TEMPLATE_REPO', 'file:///opt/template_repo_draftkings')

STARTING_SCORE = 1000.0

# A strategy spawned at noon does not place a bet until 8:30 the next morning, and those
# games are not final until that evening -- so roughly 36 hours pass before its score is
# anything but bare STARTING_SCORE, and a couple of days more before it is a record rather
# than one slate. domain_kalshi's comment describes the identical trap (an hourly
# rank-cull scored on feedback that has not arrived stops strategies on a trade-count
# tiebreak, not on evidence) and settled on 24h for markets resolving in hours. This
# domain's feedback is slower and lumpier: bets arrive in one daily batch rather than
# continuously, so a 24h grace can still cover a strategy that has bet exactly once. 72h
# is three boards. Not tuned against a long run yet -- revisit once one has happened.
RANK_GRACE_S = 72 * 3600

# The one domain that needs this longer than monitor.py's historical 3h, and the reason
# IDLE_GRACE_S became a domain member at all.
#
# A strategy here strikes ONE board a day, and declining to bet is a valid answer --
# check_smoke_state says so explicitly, because with no team opinion nothing clears
# edge_threshold and refusing to pay the vig for no reason is correct. A selective
# strategy's opinions cover a handful of teams, so it legitimately passes on every game
# for days until one of them plays: measured on this population, a 3-team genome bets
# about 0.75 times a day.
#
# Under the old flat 3h such a strategy was marked idle before its first opportunity,
# which is not a cosmetic ranking detail. Idle is the FIRST key in monitor's rank sort, so
# it lands below every strategy that has acted whatever its score; and monitor's
# rank-cull exemption reads `age < YOUNG_GRACE_S and name not in idle_names`, so being
# idle VOIDS this domain's 72h RANK_GRACE_S entirely and the strategy is stopped at three
# hours old -- before a single one of its teams has played.
#
# 48h is two full boards: long enough that a strategy has genuinely been offered chances
# and turned them down, short enough that a genome which can never fire is still reaped.
IDLE_GRACE_S = 48 * 3600

# Each point of shrunk, recency-weighted mean per-bet edge over the book's own devigged
# price is worth this many score points: a 5%-per-bet edge (very large for this game) on
# a well-evidenced record scores about +50, and a strategy with no edge sits at
# STARTING_SCORE. Ranking is what the loop actually consumes, so the absolute spread only
# has to be readable.
#
# Score is deliberately NOT multiplied by the bet count any more. Until 2026-10-08 it was
# SCORE_SCALE(100) * min(count, CONFIDENCE_CAP=200) * shrunk_edge, and since the cap was
# never reached (the oldest strategy had 114 settled bets) score grew with every bet a
# strategy lived long enough to make: a 16-bet record at +0.45/bet ranked 8th, behind
# 88-bet records at +0.08/bet. Volume already enters once, through the shrinkage prior --
# that is the honest small-sample penalty, and a second factor of count only measured age.
SCORE_SCALE = 1000.0

# Denominated in SETTLED GAMES (effective games once recency-weighted), not in forecasts
# or bucket-hours -- see the module docstring's ONE BET PER GAME section. A strategy
# betting its default cap of 5 games a day reaches the prior in three days. The prior is
# what stops a strategy that went 3-0 on its first evening from outranking a month-old
# record.
CONFIDENCE_PRIOR_N = 15.0

# Each settled bet's weight in the score halves every EDGE_HALF_LIFE_S, measured from when
# it was struck (dk_book.decayed_edge). Without it a bet from the first week counted as
# much as yesterday's, so a long-lived strategy's rank was mostly set by results its
# current genome may not produce. 21 days keeps roughly 150 effective bets for a strategy
# betting 5 a day -- ten times the prior, so a steady strategy is still well evidenced --
# while a hot or cold streak from a month ago has faded to a quarter of its weight.
EDGE_HALF_LIFE_S = 21 * 86400

# No money exists in this domain. An empty dict is the honest answer (see domain.py's
# contract): unlike sdex, there is no execution path a smoke run could reach even if it
# tried, so there is no PAPER_ONLY to set.
SMOKE_ENV = {}

OBSERVE_FAILURE_NOTE = 'Could not reach the odds API'

REPLAY_WINDOW = 'a fixed set of already-played slates (see dk_backtest.MAX_DAYS/N_GAMES)'
REPLAY_DAYS = 45

# The genome's hard bounds. Enforced by repair_config/config_is_sane, so a revision cannot
# reach past them -- not because money is at stake (none is) but because each of these has
# a value beyond which the config stops describing a strategy:
#   * edge_threshold above MAX_EDGE_THRESHOLD can never be met by any bias inside
#     MAX_BIAS, so the strategy is a permanent no-op that never places a bet and never
#     earns a score.
#   * a bias beyond MAX_BIAS is no longer a correction to the book's price, it is an
#     assertion that the book is wrong by more than the entire margin plus most of the
#     probability mass -- always saturating, never selective.
#   * MAX_BETS_PER_DAY caps how much of one day's board a single strategy can take, so a
#     strategy cannot buy `count` (and with it score weight) by betting everything.
#   * MAX_TEAM_BIAS_ENTRIES keeps team_bias a hypothesis about a few teams rather than a
#     lookup table over the whole league, which is where it would start fitting noise.
#   * FLAT_BIAS_MARGIN is the width of the gate itself. `home_bias` and `underdog_bias`
#     are UNCONDITIONAL: every underdog gets underdog_bias, every home side gets
#     home_bias, in every game, before anything about the particular matchup is
#     consulted. So if edge_threshold is not strictly greater than what those two can
#     contribute together, the threshold is not a gate at all -- every dog (or every home
#     side) clears it by existing, and `edge >= threshold` is satisfied before any real
#     hypothesis (team_bias, or whatever signal a revision has invented) has said
#     anything. A strategy in that state is not testing a view; it is betting the whole
#     board, and whatever selects the bets it actually strikes is then max_bets_per_day
#     resolving against slate order -- i.e. game start time, which prices nothing. This
#     was live: 33 of 71 strategies had underdog_bias >= edge_threshold, including four of
#     the top five by score, and the population-wide fix is _enforce_flat_bias_gate below.
#     The margin is FLAT_BIAS_MARGIN and not zero because a gate a conditional signal
#     clears by 0.0 is still not a gate; 0.005 is tweak_config's own jitter width, the
#     smallest difference this genome can express.
MAX_BETS_PER_DAY = 15
MIN_EDGE_THRESHOLD = 0.0
MAX_EDGE_THRESHOLD = 0.25
MAX_BIAS = 0.20
MAX_TEAM_BIAS_ENTRIES = 20
FLAT_BIAS_MARGIN = 0.005

TRADES_DIR = domain.TRADES_DIR


def _strategy_python():
    """See domain_sdex.py's identical function: one definition of "which python runs a
    strategy", imported at CALL time so this module stays importable outside the container
    (strat_manager.py mkdirs /opt/strategies as an import side effect)."""
    from strat_manager import _strategy_python as resolve
    return resolve()


@dataclass
class Observation:
    """When this cycle's direct odds check ran, and what the board looks like -- a live
    proof of reachability plus the size of the opportunity, not a cache reading. As thin
    as domain_kalshi.Observation, with one field more because "how many games are
    bettable" is per-league here and a league can be out of season."""
    ts: float = 0.0
    open_games: int = 0
    by_league: dict = field(default_factory=dict)


# --------------------------------------------------------------------------------------
# Lazy handles on /opt/tools, mirroring domain_kalshi.py's _kalshi_api() pattern: appended
# to sys.path inside each function that needs it, never at module import time, so this
# module stays importable (for domain.check(), for selftest_domain.py outside a container)
# where /opt/tools does not exist or lacks `requests`.
# --------------------------------------------------------------------------------------

def _tool(module_name):
    try:
        if '/opt/tools' not in sys.path:
            sys.path.append('/opt/tools')
        return __import__(module_name)
    except Exception as e:
        print(f'{module_name} unavailable ({e})')
        return None


def _dk_odds():
    return _tool('dk_odds')


def _dk_book():
    return _tool('dk_book')


def _dk_backtest():
    return _tool('dk_backtest')


def _known_leagues():
    """The league codes dk_odds supports, or None when it cannot be imported.

    None means "cannot verify" and every caller below fails OPEN on it -- accepting
    whatever is in the config rather than rejecting every config because a tooling outage
    made verification unavailable. Same policy domain.py's contract requires of criterion
    2, and the same one domain_kalshi._known_categories uses.
    """
    api = _dk_odds()
    return list(api.LEAGUES) if api is not None else None


def _known_teams():
    """{'MLB:ATL', ...}, or None when it cannot be read. Fails open like _known_leagues."""
    api = _dk_odds()
    if api is None:
        return None
    try:
        teams = api.all_teams()
    except Exception as e:
        print(f'could not list teams ({e})')
        return None
    return teams or None


def _dk_team_report():
    return _tool('dk_team_report')


# A team_bias entry is a number (a correction at every price) or a dict limiting it to a
# range of that team's own American moneyline: {'bias': 0.04, 'max_ml': 125} is "the
# book underrates them by 4 points whenever they are +125 or shorter". See
# template_repo_draftkings/main.py::team_adjustment for how decide() reads it. The
# conditional form exists because a price-blind bias cannot say the thing this domain is
# looking for -- a flat +0.04 on the Giants bets them at -300 and at +250 alike.
_BIAS_KEYS = ('bias', 'min_ml', 'max_ml')


def _bias_value(entry):
    """The correction an entry carries, either form. Raises TypeError/ValueError."""
    if isinstance(entry, dict):
        return float(entry['bias'])
    if isinstance(entry, bool):
        raise TypeError('a bool is not a bias')
    return float(entry)


def _bias_entry_ok(entry):
    """Is `entry` a legal team_bias value? No clamping, no network: config_is_sane's
    question."""
    try:
        if not -MAX_BIAS <= _bias_value(entry) <= MAX_BIAS:
            return False
    except (KeyError, TypeError, ValueError):
        return False
    if not isinstance(entry, dict):
        return True
    if set(entry) - set(_BIAS_KEYS):
        return False
    try:
        low = None if entry.get('min_ml') is None else float(entry['min_ml'])
        high = None if entry.get('max_ml') is None else float(entry['max_ml'])
    except (TypeError, ValueError):
        return False
    return low is None or high is None or low <= high


def _repair_bias_entry(entry):
    """(fixed_entry, note) -- note is None when nothing changed, and fixed_entry is None
    when the entry cannot be salvaged."""
    if not isinstance(entry, dict):
        try:
            value = _bias_value(entry)
        except (TypeError, ValueError):
            return None, 'dropped (not a number)'
        fixed = _clamp(value, -MAX_BIAS, MAX_BIAS)
        return fixed, (None if fixed == entry else 'clamped')
    try:
        value = _clamp(_bias_value(entry), -MAX_BIAS, MAX_BIAS)
    except (KeyError, TypeError, ValueError):
        return None, 'dropped (no numeric bias)'
    fixed = {'bias': value}
    for key in ('min_ml', 'max_ml'):
        if entry.get(key) is None:
            continue
        try:
            fixed[key] = int(round(float(entry[key])))
        except (TypeError, ValueError):
            return None, f'dropped ({key} is not a number)'
    if 'min_ml' in fixed and 'max_ml' in fixed and fixed['min_ml'] > fixed['max_ml']:
        return None, 'dropped (min_ml above max_ml matches no price)'
    return fixed, (None if fixed == entry else 'normalized')


def _bias_signature(entry):
    if isinstance(entry, dict):
        return (round(float(entry.get('bias', 0.0)), 4), entry.get('min_ml'),
                entry.get('max_ml'))
    return round(float(entry), 4)


def _supports_conditional_bias(cfg_path):
    """Does the main.py beside this config read the dict form? The domain only seeds that
    form where it will be understood: an older main.py does float(entry), which raises
    on a dict, so a conditional entry there is a silently dead hypothesis (or, in a
    revision that does not catch the error, a strategy that skips every game)."""
    try:
        return 'max_ml' in (Path(cfg_path).parent / 'main.py').read_text()
    except Exception:
        return False


# How often a new team opinion is drawn from dk_team_report's measured findings rather
# than at random. Not 1.0: the findings are a few months of one book's lines and will
# contain noise, and the random draw is what lets the loop find something the report's
# fixed rule grid cannot express.
MEASURED_SHARE = 0.7


def _measured_entry(leagues, exclude, conditional_ok):
    """(team, entry) drawn from the report's findings, or None. Weighted by evidence
    strength, skipping findings that failed their own holdout and conditional findings a
    strategy could not express. The bias is the shrunk residual with jitter, so the
    population explores how strongly to hold a measured view, not only whether to."""
    import random
    report = _dk_team_report()
    if report is None:
        return None
    pool = []
    for f in report.load_findings()[:40]:
        team = f.get('team') or ''
        if team in exclude or team.split(':', 1)[0] not in leagues:
            continue
        if (f.get('holdout') or {}).get('held') is False:
            continue
        conditional = f.get('min_ml') is not None or f.get('max_ml') is not None
        if conditional and not conditional_ok:
            continue
        try:
            shrunk = float(f['shrunk'])
        except (KeyError, TypeError, ValueError):
            continue
        if abs(shrunk) < 0.005:
            continue
        pool.append((f, conditional, abs(shrunk)))
    if not pool:
        return None
    f, conditional, _ = random.choices(pool, weights=[w for _, _, w in pool])[0]
    value = round(_clamp(float(f['shrunk']) * random.uniform(0.8, 1.5),
                         -MAX_BIAS, MAX_BIAS), 4)
    if not conditional:
        return f['team'], value
    entry = {'bias': value}
    for key in ('min_ml', 'max_ml'):
        if f.get(key) is not None:
            entry[key] = int(f[key])
    return f['team'], entry


# --------------------------------------------------------------------------------------
# Criterion 1: fitness resolvable inside a cycle.
# --------------------------------------------------------------------------------------

def observe():
    """A direct, cheap odds read -- deliberately NOT dk_book's cached log, which
    ensure_background_jobs() may have just spawned this same cycle. Same reasoning as
    domain_kalshi.observe(): gating the cycle on a daemon's first snapshot would make
    every first cycle after a restart fail with 'no observation'.

    REACHABILITY AND AN EMPTY BOARD ARE DIFFERENT FACTS. Returning None halts the whole
    cycle, so it means exactly one thing: the API could not be reached and nothing this
    cycle computes can be trusted. It must NOT mean "no games today". This domain is
    seasonal by construction -- on 2026-08-23 the NBA board had one game on it and in
    February it has none at all -- and scoring, ranking, culling and revision are all
    perfectly computable from settled bets on a day with no board. An empty slate yields a
    real Observation with open_games == 0 and the loop runs normally.
    """
    api = _dk_odds()
    if api is None:
        return None
    if not api.ping():
        return None
    by_league = {}
    for league in api.LEAGUES:
        try:
            by_league[league] = len(api.open_slate(league))
        except Exception:
            by_league[league] = 0
    return Observation(ts=time.time(), open_games=sum(by_league.values()),
                       by_league=by_league)


def observe_population(obs, state):
    """Nothing to enrich -- each strategy reads dk_book itself, the same way each
    domain_kalshi strategy reads kalshi_recorder."""
    return obs


def encode_observation(obs):
    return json.dumps({'ts': obs.ts, 'open_games': obs.open_games,
                       'by_league': obs.by_league})


def decode_observation(text):
    if not text:
        return None
    try:
        data = json.loads(text)
        return Observation(ts=float(data['ts']), open_games=int(data['open_games']),
                           by_league=dict(data.get('by_league') or {}))
    except Exception:
        return None


def observation_line(obs):
    if obs is None:
        return 'No observation for this cycle (the odds API was unreachable).\n'
    if not obs.open_games:
        return ('Odds API reachable: NO games are currently open and priced in any '
                'league (out of season, or today\'s board has already started).\n')
    detail = ', '.join(f'{league} {count}'
                       for league, count in sorted(obs.by_league.items()) if count)
    return (f'Odds API reachable: {obs.open_games} game(s) open and priced by DraftKings '
            f'right now ({detail}).\n')


def _shrunk_edge(count, mean_edge):
    """Blend a strategy's observed mean per-bet edge toward ZERO -- the null, i.e. no edge
    over the book -- weighted down for a small settled sample (CONFIDENCE_PRIOR_N).
    `count` may be fractional: score_path passes dk_book.decayed_edge's effective count.

    Structurally domain_kalshi._shrunk_edge with two differences. There the prior is the
    market's own Brier, because a forecast can be compared against a price directly; here
    `mean_edge` is ALREADY a difference from the book's price, so the honest prior mean is
    0 -- "this strategy has no edge" -- and shrinking toward it is what stops three lucky
    Tuesday-night underdogs from outranking a month of work. And there is no second
    multiplication by count (kalshi's CONFIDENCE_CAP weight): see SCORE_SCALE for why that
    ranked records by length rather than quality here.
    """
    if mean_edge is None:
        return 0.0
    return (count * mean_edge) / (CONFIDENCE_PRIOR_N + count)


def score(state_dict, obs):
    """STARTING_SCORE. score_path() is the real judge -- see domain_kalshi.score() for the
    identical reasoning: a bet's outcome is not known when the bet is made, it becomes
    known later in a separate process (dk_settle.py) that the strategy's own main() never
    talks to. main.py does copy its settled book into state.json, but that is a convenience
    for reading a strategy's own log, not evidence: it is a number the strategy wrote about
    itself, and ranking on it would reward whoever writes the biggest one."""
    return STARTING_SCORE, []


def score_path(strategy_path, obs):
    """The authoritative score, computed from the ledger by dk_book.decayed_edge() and
    never from anything main.py claims about itself. Recency-weighted with
    EDGE_HALF_LIFE_S, so it ranks what a strategy is doing now rather than its lifetime.

    None if the ledger cannot be read at all. Nothing settled yet is NOT the same thing --
    that returns STARTING_SCORE, the same distinction domain_kalshi.score_path draws,
    because a strategy whose bets are still in play has no evidence rather than bad
    evidence.
    """
    book = _dk_book()
    if book is None:
        return None
    name = Path(strategy_path).name
    try:
        count, mean_edge = book.decayed_edge(name, EDGE_HALF_LIFE_S)
    except Exception as e:
        print(f'  could not read the ledger for {name} ({e})')
        return None
    if mean_edge is None:
        return STARTING_SCORE
    return STARTING_SCORE + SCORE_SCALE * _shrunk_edge(count, mean_edge)


def activity_log_path(name):
    return TRADES_DIR / f'{name}.log'


def activity(name):
    """(count, first_ts, last_ts) of bets STRUCK (settled or not) -- volume and recency,
    the same shape every other domain's activity() returns. Counts 'bet' rows only, never
    the 'settlement' rows dk_settle.py appends to the same file: those are another
    process's activity, and counting them would make a strategy look busy on a day it did
    nothing but wait."""
    log_path = activity_log_path(name)
    if not log_path.exists():
        return 0, 0.0, 0.0
    count = 0
    first = last = 0.0
    try:
        with log_path.open() as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if row.get('type') != 'bet':
                    continue
                count += 1
                ts = row.get('timestamp', 0.0)
                if not first:
                    first = ts
                last = ts
    except Exception:
        pass
    return count, first, last


def config_signature(state_entry):
    """"These two strategies are the same strategy" for clone deduplication.

    team_bias is part of the signature and has to be: it is the whole hypothesis. Two
    strategies with identical thresholds but different team biases are two different
    theories about which teams the book underprices, and collapsing them would spend both
    revision slots on one of them.
    """
    try:
        cfg = json.load(open(Path(state_entry['path']) / 'config.json'))
    except Exception:
        return None
    bias = cfg.get('team_bias')
    try:
        bias_sig = tuple(sorted((k, _bias_signature(v)) for k, v in bias.items())) \
            if isinstance(bias, dict) else None
    except (TypeError, ValueError):
        bias_sig = repr(bias)
    leagues = cfg.get('leagues')
    return (cfg.get('edge_threshold'),
            tuple(sorted(leagues)) if isinstance(leagues, list) else None,
            cfg.get('max_bets_per_day'), cfg.get('home_bias'), cfg.get('underdog_bias'),
            bias_sig)


# --------------------------------------------------------------------------------------
# Criterion 2: a cheap offline replay.
# --------------------------------------------------------------------------------------

def replay(strategy_dir):
    """Replay over dk_backtest.py's fixed set of played slates, or None if unmeasurable.

    None (not False) on failure, per domain.py's contract: this guards a fitness signal,
    not money, and failing closed on a network or tooling outage would revert every
    revision in the population at once.
    """
    bt = _dk_backtest()
    if bt is None:
        return None
    try:
        result = bt.replay(str(strategy_dir))
        return {'trades': int(result.get('trades', 0)),
                'beats_null': result.get('beats_null'),
                'null_pct': result.get('null_pct'),
                'raw': result}
    except Exception as e:
        print(f'  draftkings replay unavailable ({e}); not gating on it')
        return None


def importability(source_or_path):
    bt = _dk_backtest()
    if bt is None:
        return None
    try:
        return bt.importability_report(source_or_path)
    except Exception as e:
        print(f'importability check unavailable ({e}); not gating on it')
        return None


# --------------------------------------------------------------------------------------
# Criterion 4: caps enforced outside the agent's reach. There is no money here at all.
# --------------------------------------------------------------------------------------

_NO_MONEY = 'the draftkings domain is paper-only: no order path, no account, no credentials'


def live_enabled():
    """(enabled, reason). Constant False.

    Still a real member rather than an inherited default, for domain_kalshi's reason: the
    loop asks every cycle, and a domain answering "enabled" here while refusing every
    strategy below would put a "live trading is on" line in the cycle log of a system with
    no money in it. If a real-stakes path ever existed this should start by deferring to
    domain.live_switch() the way domain_sdex does.
    """
    return False, _NO_MONEY


def caps():
    """No money, no caps. None is the contract's "cannot be consulted" value.

    Note this is NOT where the $10 stake lives -- caps() answers a question about real
    money, and there is none. The paper stake is dk_book.STAKE, fixed there so that bet
    size cannot become part of the genome; see that module's docstring.
    """
    return None


def can_execute_live(name):
    """Fails closed, like every implementation of this member. For a domain with no
    execution path the honest answer is that nothing can be promoted to real money."""
    return False, _NO_MONEY


def promotion_sizing(name):
    return None


def prepare_live(name):
    return {}


def retire_live(old_name):
    return True, []


# --------------------------------------------------------------------------------------
# Criterion 6: synthesize and reject genomes.
#
# Five knobs. `leagues` and `max_bets_per_day` decide what and how much to look at;
# `edge_threshold` decides how convinced to be before staking; `home_bias`/`underdog_bias`
# are two cheap structural hypotheses that are famous enough to be worth testing directly
# and famous enough to already be in the price; `team_bias` is the real search space and
# the one this domain exists for.
# --------------------------------------------------------------------------------------

DEFAULTS = {
    'leagues': ['MLB', 'NFL', 'NBA'],
    'edge_threshold': 0.03,
    'max_bets_per_day': 5,
    'home_bias': 0.0,
    'underdog_bias': 0.0,
    'team_bias': {},
}


def normalize_config(cfg_path, name):
    try:
        cfg = json.load(open(cfg_path))
    except Exception:
        return False
    if not isinstance(cfg, dict):
        return False
    filled = {}
    if 'name' not in cfg:
        filled['name'] = name
    for key, default in DEFAULTS.items():
        if key not in cfg:
            filled[key] = json.loads(json.dumps(default))   # never share a mutable default
    if not filled:
        return False
    cfg.update(filled)
    json.dump(cfg, open(cfg_path, 'w'), indent=2)
    print(f'  filled missing config keys for {name}: '
          f'{", ".join(f"{k}={v!r}" for k, v in filled.items())}')
    return True


def sanitize_config(cfg_path, obs=None):
    """Re-verify against the live venue and DELETE what fails, returning what was removed.

    Two things can go stale or be planted here in a way repair_config should not merely
    clamp:

      * a team_bias key naming a team that does not exist -- a franchise that moved or
        rebranded, an unqualified abbreviation, or a name a revision invented. It would
        never match a real game, so it is silent dead weight inside the
        MAX_TEAM_BIAS_ENTRIES budget that a real hypothesis could be using.
      * `force_slate`, which DOMAIN.prepare_smoke_config sets for a 120-second smoke run
        so it does not have to wait for 8:30. In a live config it means "ignore the
        schedule", and the schedule is the one thing every strategy in the population has
        to share for their records to be comparable. It is removed here rather than
        clamped because there is no correct live value for it.

    Fails OPEN on an unreadable team list: unverifiable is not the same as wrong.
    """
    try:
        cfg = json.load(open(cfg_path))
    except Exception:
        return []
    if not isinstance(cfg, dict):
        return []
    removed = []
    if 'force_slate' in cfg:
        cfg.pop('force_slate')
        removed.append('force_slate (a smoke-test-only override; the 8:30 schedule is '
                       'shared by the whole population)')
    known = _known_teams()
    bias = cfg.get('team_bias')
    if known is not None and isinstance(bias, dict):
        unknown = [k for k in bias if k not in known]
        for key in unknown:
            bias.pop(key)
            removed.append(f'team_bias[{key!r}] (not a team in any supported league)')
        if unknown:
            cfg['team_bias'] = bias
    if not removed:
        return []
    json.dump(cfg, open(cfg_path, 'w'), indent=2)
    for line in removed:
        print(f'  removed from config: {line}')
    return removed


def _clamp(value, low, high):
    return min(high, max(low, value))


def _flat_bias_floor(cfg):
    """How much edge the unconditional biases hand every qualifying side for free.

    home_bias applies to one side of every game and underdog_bias to whichever side is
    priced under 0.5, so a single side can collect both. Absolute values: a negative
    home_bias is worth just as much to the away side.
    """
    total = 0.0
    for key in ('home_bias', 'underdog_bias'):
        try:
            total += abs(float(cfg.get(key, 0.0)))
        except (TypeError, ValueError):
            continue
    return total


def _enforce_flat_bias_gate(cfg):
    """Make edge_threshold strictly exceed the flat biases. Returns repair strings.

    Raising the threshold is preferred to shrinking the biases: the biases are the
    genome's hypothesis and the threshold is only how convinced it wants to be, so this
    keeps what the strategy believes and changes what it demands before acting on it.
    Only when no legal threshold could gate the biases (they sum past
    MAX_EDGE_THRESHOLD, reachable since MAX_BIAS is 0.20 apiece) do the biases give way,
    scaled down together so their ratio -- the actual shape of the view -- survives.

    Deliberately does NOT try to make the gate selective, only real: how far above the
    floor a strategy sits is its own genome's business and the loop's to search. Picking a
    cutoff here would impose one hyperparameter on the whole population, which is the
    error this function exists to undo.

    Note the limit of a config-level invariant: a main.py that derives its own per-game
    threshold from this knob (several do -- see _vig_adaptive_threshold in the population)
    can still dip under the floor on an individual game. This guarantees the genome, not
    every line of every strategy's arithmetic.
    """
    repairs = []
    floor = _flat_bias_floor(cfg)
    try:
        threshold = float(cfg.get('edge_threshold'))
    except (TypeError, ValueError):
        threshold = DEFAULTS['edge_threshold']
    if threshold > floor:
        return repairs

    wanted = round(floor + FLAT_BIAS_MARGIN, 4)
    if wanted <= MAX_EDGE_THRESHOLD:
        old = cfg.get('edge_threshold')
        cfg['edge_threshold'] = wanted
        repairs.append(f'edge_threshold {old!r} -> {wanted} (did not exceed the flat '
                       f'home_bias+underdog_bias floor of {round(floor, 4)}, so every '
                       f'biased side cleared it unconditionally)')
        return repairs

    budget = MAX_EDGE_THRESHOLD - FLAT_BIAS_MARGIN
    scale = budget / floor if floor else 0.0
    for key in ('home_bias', 'underdog_bias'):
        try:
            value = float(cfg.get(key, 0.0))
        except (TypeError, ValueError):
            continue
        if value:
            cfg[key] = round(value * scale, 4)
            repairs.append(f'{key} {value!r} -> {cfg[key]} (flat biases summed past '
                           f'MAX_EDGE_THRESHOLD, so no legal gate could hold them)')
    old = cfg.get('edge_threshold')
    cfg['edge_threshold'] = MAX_EDGE_THRESHOLD
    repairs.append(f'edge_threshold {old!r} -> {MAX_EDGE_THRESHOLD} (raised to the '
                   f'maximum alongside the bias scale-down above)')
    return repairs


def repair_config(cfg_path, name, obs):
    """Fix what the domain can derive. Everything here is a clamp or a substitution back
    to a default -- a config that cannot be repaired into a legal one is caught by
    config_is_sane instead."""
    try:
        cfg = json.load(open(cfg_path))
    except Exception:
        return []
    if not isinstance(cfg, dict):
        return []
    repairs = []

    known = _known_leagues()
    leagues = cfg.get('leagues')
    if isinstance(leagues, str):
        leagues = [leagues]
    if not isinstance(leagues, list) or not leagues:
        cfg['leagues'] = list(DEFAULTS['leagues'])
        repairs.append(f'leagues {cfg.get("leagues")!r} -> {DEFAULTS["leagues"]!r} (empty '
                       f'or not a list)')
    else:
        valid = [lg for lg in leagues if known is None or lg in known]
        if not valid:
            cfg['leagues'] = list(DEFAULTS['leagues'])
            repairs.append(f'leagues {leagues!r} -> {DEFAULTS["leagues"]!r} '
                           f'(no supported league in it)')
        elif valid != leagues:
            cfg['leagues'] = valid
            repairs.append(f'leagues {leagues!r} -> {valid!r} (dropped unsupported)')

    try:
        threshold = float(cfg.get('edge_threshold'))
    except (TypeError, ValueError):
        threshold = None
    if threshold is None or not MIN_EDGE_THRESHOLD <= threshold <= MAX_EDGE_THRESHOLD:
        old = cfg.get('edge_threshold')
        cfg['edge_threshold'] = DEFAULTS['edge_threshold']
        repairs.append(f'edge_threshold {old!r} -> {DEFAULTS["edge_threshold"]} '
                       f'(outside [{MIN_EDGE_THRESHOLD}, {MAX_EDGE_THRESHOLD}])')

    try:
        per_day = int(cfg.get('max_bets_per_day'))
    except (TypeError, ValueError):
        per_day = None
    if per_day is None or not 1 <= per_day <= MAX_BETS_PER_DAY:
        old = cfg.get('max_bets_per_day')
        cfg['max_bets_per_day'] = DEFAULTS['max_bets_per_day']
        repairs.append(f'max_bets_per_day {old!r} -> {DEFAULTS["max_bets_per_day"]} '
                       f'(outside [1, {MAX_BETS_PER_DAY}])')

    for key in ('home_bias', 'underdog_bias'):
        try:
            value = float(cfg.get(key))
        except (TypeError, ValueError):
            value = None
        if value is None or not -MAX_BIAS <= value <= MAX_BIAS:
            old = cfg.get(key)
            cfg[key] = 0.0
            repairs.append(f'{key} {old!r} -> 0.0 (outside [-{MAX_BIAS}, {MAX_BIAS}])')

    # After the individual clamps, never before: this reads home_bias/underdog_bias and
    # edge_threshold and needs all three already inside their own legal ranges.
    repairs.extend(_enforce_flat_bias_gate(cfg))

    bias = cfg.get('team_bias')
    if not isinstance(bias, dict):
        old = bias
        cfg['team_bias'] = {}
        repairs.append(f'team_bias {old!r} -> {{}} (not an object)')
    else:
        fixed = {}
        for key, value in bias.items():
            # A key that is not 'LEAGUE:TEAM' can never match a game, and config_is_sane
            # rejects it -- so it has to be repaired HERE, where no network is needed,
            # not left to sanitize_config. sanitize_config fails open when the team list
            # is unreachable, and if this were its job a tooling outage would leave every
            # such config permanently insane: the exact fail-closed-on-an-outage trap
            # domain.py's contract warns about.
            if not isinstance(key, str) or ':' not in key:
                repairs.append(f'team_bias[{key!r}] dropped '
                               f"(not a 'LEAGUE:TEAM' key)")
                continue
            entry, note = _repair_bias_entry(value)
            if entry is None:
                repairs.append(f'team_bias[{key!r}] {value!r} {note}')
                continue
            fixed[key] = entry
        if len(fixed) > MAX_TEAM_BIAS_ENTRIES:
            # Keep the strongest opinions: a bias near zero is not a hypothesis, and
            # truncating in dict order would drop by insertion accident instead.
            kept = dict(sorted(fixed.items(), key=lambda kv: -abs(_bias_value(kv[1])))
                        [:MAX_TEAM_BIAS_ENTRIES])
            repairs.append(f'team_bias trimmed from {len(fixed)} to '
                           f'{MAX_TEAM_BIAS_ENTRIES} entries (kept the largest)')
            fixed = kept
        if fixed != bias:
            if not any(r.startswith('team_bias') for r in repairs):
                repairs.append('team_bias values clamped to '
                               f'[-{MAX_BIAS}, {MAX_BIAS}] or normalized')
            cfg['team_bias'] = fixed

    if not repairs:
        return []
    json.dump(cfg, open(cfg_path, 'w'), indent=2)
    for line in repairs:
        print(f'  repaired config for {name}: {line}')
    return repairs


def config_is_sane(cfg, name, obs):
    """The all-or-nothing verdict. Deliberately does not consult the network: it runs on
    every strategy every cycle, and a config's legality must not depend on whether a
    league listing happened to be reachable this minute."""
    if not isinstance(cfg.get('name'), str) or cfg['name'] != name:
        return False
    try:
        leagues = cfg['leagues']
        if not isinstance(leagues, list) or not leagues:
            return False
        if not all(isinstance(lg, str) and lg for lg in leagues):
            return False
        if not MIN_EDGE_THRESHOLD <= float(cfg['edge_threshold']) <= MAX_EDGE_THRESHOLD:
            return False
        if not 1 <= int(cfg['max_bets_per_day']) <= MAX_BETS_PER_DAY:
            return False
        for key in ('home_bias', 'underdog_bias'):
            if not -MAX_BIAS <= float(cfg[key]) <= MAX_BIAS:
                return False
        bias = cfg['team_bias']
        if not isinstance(bias, dict) or len(bias) > MAX_TEAM_BIAS_ENTRIES:
            return False
        for key, value in bias.items():
            if not isinstance(key, str) or ':' not in key:
                return False
            if not _bias_entry_ok(value):
                return False
        return True
    except (KeyError, TypeError, ValueError):
        return False


def inject_experiments(cfg_path, obs):
    """The mechanical novelty channel: a coin flip at forming a new opinion about one team.

    This is the domain's "genuinely new direction" lever, the counterpart to
    domain_kalshi's category switch. A magnitude tweak to edge_threshold explores how
    convinced to be; a new team_bias entry is a different hypothesis about WHO is
    mispriced, which is the thing this domain is actually searching for and which no
    amount of jitter on the existing knobs would ever reach.
    """
    import random
    try:
        cfg = json.load(open(cfg_path))
    except Exception:
        return False
    if random.random() >= 0.5:
        return False
    known = _known_teams()
    if not known:
        return False
    leagues = cfg.get('leagues') or DEFAULTS['leagues']
    candidates = [t for t in known if t.split(':', 1)[0] in leagues]
    if not candidates:
        return False
    bias = cfg.get('team_bias') if isinstance(cfg.get('team_bias'), dict) else {}
    # Replace an existing opinion once the budget is full rather than refuse to explore:
    # a strategy that filled team_bias early would otherwise be frozen forever.
    if len(bias) >= MAX_TEAM_BIAS_ENTRIES:
        bias.pop(random.choice(sorted(bias)))
    drawn = None
    if random.random() < MEASURED_SHARE:
        drawn = _measured_entry(leagues, set(bias), _supports_conditional_bias(cfg_path))
    source = 'measured'
    if drawn is None:
        drawn = (random.choice(sorted(candidates)),
                 round(random.uniform(-MAX_BIAS, MAX_BIAS), 4))
        source = 'random'
    team, value = drawn
    bias[team] = value
    cfg['team_bias'] = bias
    json.dump(cfg, open(cfg_path, 'w'), indent=2)
    print(f'  seeded team_bias[{team!r}]={value} ({source})')
    return True


def seed_config(cfg_path, name, obs):
    """Build a genome from nothing, for a template spawn.

    Seeds a couple of random team opinions rather than none. An all-default config never
    clears its own edge_threshold, so it places no bets, settles nothing and sits at
    STARTING_SCORE forever -- a whole explore slot spent on a strategy the loop can learn
    nothing from. Starting with an opinion means the population starts with something
    falsifiable.
    """
    import random
    existing = {}
    if Path(cfg_path).exists():
        try:
            loaded = json.load(open(cfg_path))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            pass
    known = _known_leagues() or list(DEFAULTS['leagues'])
    leagues = existing.get('leagues')
    if not isinstance(leagues, list) or not leagues:
        leagues = random.sample(known, k=random.randint(1, len(known)))
    teams = _known_teams()
    bias = {}
    conditional_ok = _supports_conditional_bias(cfg_path)
    for _ in range(3):
        if random.random() < MEASURED_SHARE:
            drawn = _measured_entry(leagues, set(bias), conditional_ok)
            if drawn:
                bias[drawn[0]] = drawn[1]
    if teams and len(bias) < 3:
        candidates = sorted(t for t in teams
                            if t.split(':', 1)[0] in leagues and t not in bias)
        for team in random.sample(candidates, k=min(3 - len(bias), len(candidates))):
            bias[team] = round(random.uniform(-MAX_BIAS, MAX_BIAS), 4)
    # The two flat biases are drawn FIRST so edge_threshold can be drawn above them.
    # Drawing all three independently -- which this did -- puts a large slice of the
    # distribution in the state where underdog_bias alone clears edge_threshold and the
    # gate stops gating; see FLAT_BIAS_MARGIN's note for what that did to the population.
    home_bias = round(random.uniform(-0.03, 0.03), 4)
    underdog_bias = round(random.uniform(-0.03, 0.03), 4)
    floor = abs(home_bias) + abs(underdog_bias)
    low = max(0.01, round(floor + FLAT_BIAS_MARGIN, 4))
    high = max(0.08, round(low + 0.07, 4))
    new_cfg = dict(existing)
    new_cfg.update({
        'name': name,
        'leagues': sorted(leagues),
        'edge_threshold': round(random.uniform(low, high), 4),
        'max_bets_per_day': existing.get('max_bets_per_day',
                                         DEFAULTS['max_bets_per_day']),
        'home_bias': home_bias,
        'underdog_bias': underdog_bias,
        'team_bias': bias or existing.get('team_bias') or {},
    })
    _enforce_flat_bias_gate(new_cfg)
    new_cfg.pop('force_slate', None)
    json.dump(new_cfg, open(cfg_path, 'w'), indent=2)


def tweak_config(parent_cfg_path, new_cfg_path, new_name):
    """Mutate a parent's genome for an unrevised clone: jitter how convinced to be, and
    jitter every opinion it already holds. Deliberately does NOT invent a new team
    opinion -- that is inject_experiments' job, and keeping the two channels separate is
    what makes it possible to tell a magnitude mutation from a new hypothesis when reading
    a lineage."""
    import random
    try:
        parent = json.load(open(parent_cfg_path))
    except Exception as e:
        print(f'  could not read parent config {parent_cfg_path}: {e}')
        return False
    if not isinstance(parent, dict):
        return False
    try:
        threshold = float(parent['edge_threshold'])
    except (KeyError, TypeError, ValueError) as e:
        print(f'  parent config {parent_cfg_path} has no usable edge_threshold: {e}')
        return False
    new_cfg = dict(parent)
    new_cfg['name'] = new_name
    new_cfg['edge_threshold'] = round(
        _clamp(threshold * random.uniform(0.9, 1.1), MIN_EDGE_THRESHOLD,
               MAX_EDGE_THRESHOLD), 4)
    for key in ('home_bias', 'underdog_bias'):
        try:
            value = float(parent.get(key, 0.0))
        except (TypeError, ValueError):
            value = 0.0
        new_cfg[key] = round(_clamp(value * random.uniform(0.9, 1.1) +
                                    random.uniform(-0.005, 0.005),
                                    -MAX_BIAS, MAX_BIAS), 4)
    # Both knobs were just jittered independently, so a parent that satisfied the
    # invariant can have a child that does not -- which is how a lineage random-walks
    # into a dead gate and then stays there, because betting the whole board looks like
    # activity to the ranker.
    _enforce_flat_bias_gate(new_cfg)

    bias = parent.get('team_bias')
    if isinstance(bias, dict):
        jittered = {}
        for team, value in bias.items():
            try:
                scaled = round(_clamp(_bias_value(value) * random.uniform(0.9, 1.1),
                                      -MAX_BIAS, MAX_BIAS), 4)
            except (KeyError, TypeError, ValueError):
                continue
            if not isinstance(value, dict):
                jittered[team] = scaled
                continue
            # Nudge the price bounds too, a step of 10 in American odds at a time: the
            # band edge is as much a part of the hypothesis as the size.
            entry = {'bias': scaled}
            for key in ('min_ml', 'max_ml'):
                if value.get(key) is not None:
                    entry[key] = int(value[key]) + random.choice((-10, 0, 0, 10))
            if entry.get('min_ml', -10**6) > entry.get('max_ml', 10**6):
                entry = dict(value, bias=scaled)
            jittered[team] = entry
        new_cfg['team_bias'] = jittered
    new_cfg.pop('force_slate', None)
    json.dump(new_cfg, open(new_cfg_path, 'w'), indent=2)
    return True


def check_replayable(source, baseline_source, name):
    """Would dk_backtest still be able to see this main.py? (ok, reason), or None.
    Structural copy of domain_kalshi.check_replayable -- see domain_forecast's version for
    the None-means-carry-on / only-gate-on-a-regression policy."""
    verdict = importability(source)
    if verdict is None or verdict[0]:
        return None
    why = verdict[1]
    baseline_ok = None
    if baseline_source is not None:
        baseline_verdict = importability(baseline_source)
        baseline_ok = baseline_verdict[0] if baseline_verdict else None
    if baseline_ok:
        return False, (f'dk_backtest cannot import decide() from main.py ({why}), so '
                       f'beats_null would describe the fallback rule rather than this '
                       f'code -- and the main.py it replaces was importable')
    print(f'NOTE: {name} is backtest-blind ({why}); the main.py it replaces was too, '
          f'so this is not treated as a regression')
    return None


def prepare_smoke_config(cfg, obs):
    """Make the config runnable inside a 120-second smoke test.

    A smoke run happens whenever monitor decides to test a candidate, which is essentially
    never 8:30am Eastern -- so without this the strategy would tick, correctly decline to
    place anything, and prove only that its loop does not crash. `force_slate` makes it
    strike the board immediately. sanitize_config removes the key from any live config for
    the same reason it is set here: the schedule is shared by the whole population, and a
    strategy that could opt out of it would not be comparable to the rest.
    """
    cfg = dict(cfg)
    cfg['force_slate'] = True
    return cfg


def check_smoke_state(raw, cfg, obs):
    """Is the state.json a smoke run wrote a legal one? (ok, detail).

    Requires proof that the tick loop RAN -- a numeric `last_tick` and a readable book --
    and deliberately does NOT require that a bet was placed, which is where this differs
    from domain_kalshi.check_smoke_state and domain_forecast's.

    Two reasons, and both would otherwise revert good revisions wholesale. First, a board
    can legitimately be empty: two of the three leagues are out of season for months at a
    time, and late in the evening every game has already started. Second, DECLINING TO BET
    IS A VALID STRATEGY in this domain and is in fact the default one -- with no team
    opinion, nothing clears edge_threshold, and demanding a bet would fail exactly the
    strategies that correctly refuse to pay the vig for no reason. What a smoke test can
    honestly prove here is that main.py starts, reads the board, and books its ledger.
    """
    try:
        last_tick = float(raw.get('last_tick', 0) or 0)
    except (TypeError, ValueError):
        return False, 'main.py wrote a non-numeric last_tick value'
    if last_tick <= 0:
        return False, 'main.py ran but never completed a tick'
    try:
        settled = int(raw.get('settled', 0) or 0)
        placed = int(raw.get('bets_placed', 0) or 0)
        open_bets = int(raw.get('open_bets', 0) or 0)
    except (TypeError, ValueError):
        return False, 'main.py wrote a non-numeric book'
    return True, (f'{placed} bet(s) in this ledger, {open_bets} open, '
                  f'{settled} settled')


def cleanup_scratch(scratch_name):
    activity_log_path(scratch_name).unlink(missing_ok=True)


# --------------------------------------------------------------------------------------
# Criterion 5's instruments, and the two background writers they depend on.
# --------------------------------------------------------------------------------------

BOOK_SCRIPT = Path('/opt/tools/dk_book.py')
SETTLE_SCRIPT = Path('/opt/tools/dk_settle.py')
BOOK_INTERVAL = 300
SETTLE_INTERVAL = 300
BOOK_PID_FILE = TRADES_DIR / '.dk_book.pid'
SETTLE_PID_FILE = TRADES_DIR / '.dk_settle.pid'
BOOK_LOG = TRADES_DIR / 'dk_book.log'
SETTLE_LOG = TRADES_DIR / 'dk_settle.log'

# The team report's history is refreshed about once a day, as a one-shot job rather than a
# daemon: yesterday's games are the only new data, and the first run (a full crawl since
# DraftKings appeared on ESPN) takes tens of minutes, which must not block a cycle.
REPORT_SCRIPT = Path('/opt/tools/dk_team_report.py')
REPORT_PID_FILE = TRADES_DIR / '.dk_team_report.pid'
REPORT_LOG = TRADES_DIR / 'dk_team_report.log'
REPORT_REFRESH_S = 20 * 3600


def _pid_alive(pid_file, name_fragment):
    """Pid file plus two confirmations, same reasoning as domain_kalshi._pid_alive: a
    stale pid file surviving a container restart can name a live, unrelated process."""
    try:
        pid = int(pid_file.read_text().strip())
    except Exception:
        return False
    try:
        os.kill(pid, 0)
    except Exception:
        return False
    try:
        cmdline = Path(f'/proc/{pid}/cmdline').read_bytes().decode('utf-8', 'replace')
    except Exception:
        return False        # cannot confirm -> assume not ours and respawn
    return name_fragment in cmdline


def background_jobs_alive():
    """Both daemons must be up. A live recorder with a dead settler lets bets pile up
    unsettled forever, so every score freezes at STARTING_SCORE while the population looks
    busy; a live settler with no recorder has a stale board to bet into."""
    return (_pid_alive(BOOK_PID_FILE, 'dk_book')
            and _pid_alive(SETTLE_PID_FILE, 'dk_settle'))


def _spawn(script, pid_file, log_file, interval):
    TRADES_DIR.mkdir(parents=True, exist_ok=True)
    log = open(log_file, 'a')
    proc = subprocess.Popen(
        [_strategy_python(), '-u', str(script), '--daemon', '--interval', str(interval)],
        stdout=log, stderr=subprocess.STDOUT,
        preexec_fn=os.setsid,       # survives a TERM to monitor's process group
    )
    pid_file.write_text(str(proc.pid))
    return proc.pid


def _refresh_team_report():
    """Start a background `dk_team_report.py --update --quiet` when the stored history is
    more than REPORT_REFRESH_S old and none is already running. Never raises: the report
    feeds seeding, and a stale seed bank is a weaker search, not a broken cycle."""
    report = _dk_team_report()
    if report is None or not REPORT_SCRIPT.exists():
        return
    try:
        if time.time() - report.updated_at() < REPORT_REFRESH_S:
            return
        if _pid_alive(REPORT_PID_FILE, 'dk_team_report'):
            return
        TRADES_DIR.mkdir(parents=True, exist_ok=True)
        log = open(REPORT_LOG, 'a')
        proc = subprocess.Popen(
            [_strategy_python(), '-u', str(REPORT_SCRIPT), '--update', '--quiet'],
            stdout=log, stderr=subprocess.STDOUT, cwd=str(REPORT_SCRIPT.parent),
            preexec_fn=os.setsid,
        )
        REPORT_PID_FILE.write_text(str(proc.pid))
        print(f'Started dk_team_report --update (pid {proc.pid}) -> {REPORT_LOG}')
    except Exception as e:
        print(f'could not refresh the team report ({e})')


def ensure_background_jobs():
    """Start whichever daemon is not already running, then report on freshness.
    Idempotent and called once per cycle; the common path is two liveness checks and a
    status line."""
    if not _pid_alive(BOOK_PID_FILE, 'dk_book'):
        pid = _spawn(BOOK_SCRIPT, BOOK_PID_FILE, BOOK_LOG, BOOK_INTERVAL)
        print(f'Started dk_book (pid {pid}, every {BOOK_INTERVAL}s) -> {BOOK_LOG}')
    if not _pid_alive(SETTLE_PID_FILE, 'dk_settle'):
        pid = _spawn(SETTLE_SCRIPT, SETTLE_PID_FILE, SETTLE_LOG, SETTLE_INTERVAL)
        print(f'Started dk_settle (pid {pid}, every {SETTLE_INTERVAL}s) -> {SETTLE_LOG}')

    _refresh_team_report()

    book = _dk_book()
    if book is None:
        return
    try:
        span = book.span()
        rows = book.tail(1)
    except Exception as e:
        print(f'could not read the slate history ({e})')
        return
    last = rows[0] if rows else {}
    age = round(time.time() - last['ts']) if last.get('ts') else None
    print(f"DraftKings slate history: {span['rows']} rows over {span['hours']}h; "
          f"last row {age}s ago")
    if age is not None and age > BOOK_INTERVAL * 5:
        print(f'WARNING: the slate history is {age}s stale. Check {BOOK_LOG}')


def report_activity(performances, limit=None):
    """Turnover versus edge: is this an edge or a habit? (domain.py criterion 5.)

    Prints the dollars alongside the null, because in this domain the dollars alone are
    misleading in a specific way: a strategy backing heavy favorites wins most of its bets
    and still loses money, and one backing longshots loses most and can be up for weeks.
    The column that matters is pnl against expected.
    """
    book = _dk_book()
    if book is None:
        return
    rows = []
    for name, _score in performances[:limit]:
        try:
            made = book.bets_made(name)
        except Exception:
            continue
        if not made:
            continue
        count, pnl, staked, expected, mean_edge = book.cumulative_pnl(name)
        rows.append((name, made, count, pnl, staked, expected, mean_edge))
    if not rows:
        return
    print('DraftKings paper book (pnl vs. what the book\'s own devigged price implied):')
    for name, made, count, pnl, staked, expected, mean_edge in rows:
        if count:
            print(f'  {name}: {made} bet(s), {count} settled, '
                  f'${pnl:+.2f} on ${staked:.0f} staked '
                  f'(null ${expected:+.2f}, edge {mean_edge * 100:+.2f}%/bet)')
        else:
            print(f'  {name}: {made} bet(s), none settled yet')


def _team_lines(name, limit=5):
    """The teams this strategy has done best and worst on, as printable lines."""
    book = _dk_book()
    if book is None:
        return []
    try:
        record = book.team_record(name)
    except Exception:
        return []
    ranked = sorted(record.items(), key=lambda kv: -kv[1]['edge'])
    out = []
    for team, acc in ranked[:limit]:
        out.append(f'    {team}: {acc["wins"]}/{acc["bets"]} '
                   f'${acc["pnl"]:+.2f} edge {acc["edge"] / acc["bets"] * 100:+.1f}%/bet')
    return out


def report_experiments():
    """Which team opinions the population is actually holding, and how they are doing.

    This is the report the domain exists for -- score is one number per strategy and
    cannot show WHICH team a strategy thinks is mispriced, which is the entire hypothesis.
    """
    book = _dk_book()
    if book is None:
        return
    try:
        state = json.loads(domain.STATE_FILE.read_text())
    except Exception:
        return
    printed = False
    for entry in (state or {}).values():
        path = entry.get('path') if isinstance(entry, dict) else None
        if not path:
            continue
        name = Path(path).name
        lines = _team_lines(name)
        if not lines:
            continue
        if not printed:
            print('Team-level record (best first; this is the hypothesis under test):')
            printed = True
        print(f'  {name}:')
        for line in lines:
            print(line)


def stuck_report(performances, state, obs):
    """A str when the population is not doing the thing it exists to do, else None.

    Silence on an empty board is expected and is NOT stuck -- there is nothing to bet. The
    reportable condition is a live board that nobody is betting into, which in this domain
    has one likely cause worth naming: thresholds that no configured bias can clear, so
    every strategy declines every game forever and no evidence is ever generated.
    """
    if obs is None or not getattr(obs, 'open_games', 0):
        return None
    book = _dk_book()
    if book is None:
        return None
    names = [name for name, _score in performances]
    if not names:
        return None
    idle = []
    for name in names:
        try:
            if book.bets_made(name) == 0:
                idle.append(name)
        except Exception:
            continue
    if len(idle) < len(names):
        return None
    return (f'STUCK: {obs.open_games} game(s) are open and priced, and not one of the '
            f'{len(names)} live strategies has ever placed a bet. Every config\'s '
            f'edge_threshold is above anything its biases can produce, so the population '
            f'is generating no evidence at all. Lower edge_threshold, or give team_bias '
            f'a real opinion -- see {domain.first_few(idle)}.')


def report_regime(obs):
    """What is on the board, per league -- the seasonal context a score cannot show."""
    if obs is None:
        return
    if not obs.open_games:
        print('Board: nothing open and priced right now (out of season, or the day\'s '
              'games have started).')
        return
    detail = ', '.join(f'{league}={count}' for league, count in sorted(obs.by_league.items()))
    print(f'Board: {obs.open_games} game(s) open and priced ({detail}).')


def report_live(live_name):
    """Nothing to report: this domain has no live strategy, by construction."""
    pass


def prompt_facts():
    """Every number the revision prompt states about this domain, read live.

    domain.py's group 7 exists because the sdex prompt quoted a score haircut that
    score.py had not used for weeks, so the model was optimizing an objective it was not
    ranked on. Adding a number to a prompt means adding it here.
    """
    book = _dk_book()
    return {
        'starting_score': STARTING_SCORE,
        'score_scale': SCORE_SCALE,
        'confidence_prior_n': CONFIDENCE_PRIOR_N,
        'edge_half_life_days': EDGE_HALF_LIFE_S / 86400,
        'stake': getattr(book, 'STAKE', 10.0),
        'bet_time_eastern': '%d:%02d' % (getattr(book, 'BET_HOUR_ET', 8),
                                          getattr(book, 'BET_MINUTE_ET', 30)),
        'leagues': _known_leagues() or list(DEFAULTS['leagues']),
        'max_bets_per_day': MAX_BETS_PER_DAY,
        'max_edge_threshold': MAX_EDGE_THRESHOLD,
        'max_bias': MAX_BIAS,
        'max_team_bias_entries': MAX_TEAM_BIAS_ENTRIES,
        'null_baseline': (
            'what the same bets were worth at DraftKings\' own devigged price, frozen at '
            'the moment each bet was struck -- a NEGATIVE number, because it is the vig. '
            'Picking at random earns exactly this in expectation, so score above the '
            'starting score means finding games the book priced wrong. Backing favorites '
            'wins most bets and still loses to this null; backing longshots loses most '
            'bets and can beat it for weeks by luck, which is what the confidence prior '
            'is there to discount.'
        ),
        'team_findings': (
            'Measured evidence for team_bias exists: /opt/tools/dk_team_report.py scores '
            'every finished game DraftKings priced since December 2025, by team and price '
            'band, against the book\'s own devigged probability. Its ranked findings are '
            'in /opt/trades/.dk_team_findings.json (team, min_ml, max_ml, n, resid in '
            'probability points, shrunk, roi, and a holdout check -- a finding whose '
            'holdout did not hold is most likely noise), and seed_config/'
            'inject_experiments already draw most new entries from it.'
        ),
        'stake_is_not_a_knob': (
            'the $10 stake lives in dk_book.STAKE and is not in config.json: if bet size '
            'were part of the genome, the cheapest way to raise a score would be to bet '
            'more, and rank would sort the population by appetite rather than by skill'
        ),
    }
