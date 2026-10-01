#!/usr/bin/env python3
"""Background job: find paper bets whose game is final, record the result.

The domain_draftkings analogue of kalshi_reconcile.py, and it exists for the identical
reason. dk_book.place_bet() writes a bet row the moment a strategy strikes a bet, with
DraftKings' price frozen into it and no outcome -- because the game has not been played.
This module closes that loop: for every strategy's ledger it collects the bets with no
settlement row, asks dk_odds.result() whether the game has finished, and appends a
`{'type': 'settlement', 'event_id', 'winner'}` row when it has.

WHY A SUPERVISED DAEMON RATHER THAN A CALL INSIDE score_path()
==============================================================
Checking a game's status is a network read per slate. score_path() runs on monitor's
scoring pass across the whole population every cycle and must stay cheap -- it reads
dk_book.cumulative_pnl(), which touches one local file and no network at all. Settlement
is the expensive, asynchronous half, on the games' clock rather than the loop's, exactly
as kalshi_reconcile.py is for market settlement.

THE 5-MINUTE CADENCE IS THIS DAEMON'S, NOT THE STRATEGY'S
==========================================================
The domain's design says a strategy "runs every 5 minutes and books wins and losses for
any bets that have resolved." The booking half lives here rather than in each strategy's
main.py, for the one-writer reason the whole codebase uses: N strategies each polling the
same handful of games would be N times the requests for one answer, and a strategy
writing its own settlements is a strategy that can write itself a win. A strategy's own
5-minute tick is what places bets and reads its book; this daemon is what decides what
happened.

ONE SLATE READ SERVES EVERY STRATEGY
====================================
Settlement is batched by (league, slate_date) rather than done per bet: a full day of MLB
is one scoreboard request no matter how many strategies bet it, and dk_odds' cache
collapses repeats within the TTL anyway. A daemon pass over a large population therefore
costs a handful of requests, not one per open bet.

TRUST MODEL
===========
Same seam kalshi_reconcile.py records and does not fix: the revision LLM runs as root and
could in principle append a fabricated settlement row to a strategy's own ledger. Nothing
here defends against that. It is the threat model this system already accepts for
domains with no money in them, and the real defence -- check_boundary_integrity()
covering /opt/trades/*.log -- belongs with any future move to real stakes, which this
domain does not have.
"""
import glob
import json
import os
import sys
import time
from pathlib import Path

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import dk_book
import dk_odds

TRADES_DIR = Path('/opt/trades')
SETTLE_INTERVAL = 300      # the 5-minute booking cadence the domain is specified around

# How many days back a slate is still worth asking about. A game that has not produced a
# final result in this long is not going to -- a postponement, a cancelled preseason
# fixture, an id ESPN dropped -- and asking forever would grow the daemon's per-pass cost
# without bound as the population ages. Those bets simply stay unsettled and are never
# scored, which is the honest outcome: nothing happened.
#
# The days are counted on the daemon's own clock, not the wall clock: time the daemon was
# not running does not age a slate. Counting from the game date alone meant a container
# left stopped for longer than this window stranded every bet open at shutdown, even
# though each of those games finished normally and ESPN still had the result. That
# happened -- three 2026-09-07 MLB bets came back from a 16-day outage past the window
# and had to be settled by hand.
MAX_SETTLE_AGE_DAYS = 7

# The daemon's clock: when a pass last ran, and the stretches it was down. A gap between
# passes longer than OUTAGE_GAP_S is recorded as an outage; anything shorter is just the
# sleep between passes. Outages older than OUTAGE_KEEP_DAYS are dropped -- by then every
# slate they could overlap has aged out on wall time plus far more than the window.
CLOCK_PATH = TRADES_DIR / '.dk_settle_clock.json'
OUTAGE_GAP_S = 3 * SETTLE_INTERVAL
OUTAGE_KEEP_DAYS = 120


# Files in /opt/trades that end in .log but are not a strategy ledger. Two sources:
# strat_manager.py sends each strategy's stdout to `<name>.run.log` (so its stem is
# '<name>.run'), and this domain's own two daemons write dk_book.log / dk_settle.log
# beside them. None of them contain bet rows, so including them was harmless -- but it
# made every pass open and scan a stdout log per strategy for nothing, which on a large
# population is the bulk of the work this daemon does.
_NOT_A_LEDGER = ('dk_book', 'dk_settle')


def _strategy_names():
    """Every name with a ledger, by directory listing rather than
    /opt/strategy_state.json -- a culled strategy's open bets still deserve settling, and
    this daemon should not need to know monitor's state format (kalshi_reconcile.py's
    reasoning exactly)."""
    names = set()
    for path in glob.glob(str(TRADES_DIR / '*.log')):
        stem = Path(path).stem
        if stem.startswith('.') or stem.endswith('.run') or stem in _NOT_A_LEDGER:
            continue
        names.add(stem)
    return names


def _load_clock():
    try:
        clock = json.loads(CLOCK_PATH.read_text())
        return {'last_run': float(clock.get('last_run') or 0) or None,
                'outages': [[float(a), float(b)] for a, b in clock.get('outages', [])]}
    except Exception:
        return {'last_run': None, 'outages': []}


def _tick_clock(now=None):
    """Record that a pass is running now, and the outage before it if there was one.
    Returns the outage list for _fresh_enough(). Never raises: a clock that cannot be
    written costs only the downtime credit, which degrades to the old wall-clock window."""
    now = now or time.time()
    clock = _load_clock()
    last = clock['last_run']
    if last and now - last > OUTAGE_GAP_S:
        clock['outages'].append([last, now])
        print(f'[dk_settle] was down {round((now - last) / 3600, 1)}h; '
              f'that time does not age open slates', flush=True)
    clock['last_run'] = now
    clock['outages'] = [o for o in clock['outages']
                        if o[1] >= now - OUTAGE_KEEP_DAYS * 86400]
    try:
        tmp = CLOCK_PATH.with_suffix('.tmp')
        tmp.write_text(json.dumps(clock))
        os.replace(tmp, CLOCK_PATH)
    except Exception as e:
        print(f'[dk_settle] could not write {CLOCK_PATH} ({e})', flush=True)
    return clock['outages']


def _watched_s(since, now, outages):
    """Seconds between `since` and `now` that the daemon was actually running."""
    down = sum(max(0.0, min(end, now) - max(start, since)) for start, end in outages)
    return (now - since) - down


def _fresh_enough(slate_date, now=None, outages=()):
    """Is `slate_date` ('YYYYMMDD') recent enough to still be worth a lookup? Age is
    measured in daemon-running time since that date, so an outage does not use it up."""
    if not slate_date:
        return True         # unknown date: try today's board and let the lookup miss
    try:
        then = time.mktime(time.strptime(slate_date, '%Y%m%d'))
    except Exception:
        return True
    now = now or time.time()
    return _watched_s(then, now, outages) <= MAX_SETTLE_AGE_DAYS * 86400


def _results_for(league, slate_date):
    """{event_id: result_dict} for every finished game on one board. {} on any failure.

    Tries the recorded slate_date first and today second: a night game struck on one UTC
    date can be looked up while the daemon is running on the next one, and a bet row
    written before slate_date existed has no date at all.
    """
    out = {}
    for date in (slate_date, None):
        try:
            games = dk_odds.slate(league, date)
        except Exception as e:
            print(f'[dk_settle] slate {league} {date}: {e}', flush=True)
            continue
        for game in games:
            if not game.get('completed'):
                continue
            if game.get('home_winner'):
                winner = 'home'
            elif game.get('away_winner'):
                winner = 'away'
            else:
                winner = 'push'
            out[game['event_id']] = {'winner': winner,
                                     'home_score': game.get('home_score'),
                                     'away_score': game.get('away_score')}
        if out and date is not None:
            break           # the recorded board answered; no need for a second request
    return out


def settle_all():
    """One pass over every strategy's ledger. Returns {name: newly_settled_count} for the
    strategies that had at least one.

    Every strategy is individually guarded -- one corrupt ledger must cost that
    strategy's settlement, not the whole pass -- and the boards are fetched once and
    shared across the population.
    """
    now = time.time()
    outages = _tick_clock(now)
    pending_by_strategy = {}
    boards = set()
    for name in _strategy_names():
        try:
            pending = dk_book.pending_events(name)
        except Exception as e:
            print(f'[dk_settle] {name}: {e}', flush=True)
            continue
        if not pending:
            continue
        pending_by_strategy[name] = pending
        for info in pending.values():
            league = info.get('league')
            if league in dk_odds.LEAGUES and _fresh_enough(info.get('slate_date'), now, outages):
                boards.add((league, info.get('slate_date')))

    results = {}
    for league, slate_date in boards:
        results[(league, slate_date)] = _results_for(league, slate_date)

    out = {}
    for name, pending in pending_by_strategy.items():
        settled = 0
        for event_id, info in pending.items():
            board = results.get((info.get('league'), info.get('slate_date')))
            if not board:
                continue
            result = board.get(event_id)
            if not result:
                continue
            try:
                if dk_book.record_settlement(name, event_id, result['winner'],
                                             result.get('home_score'),
                                             result.get('away_score')):
                    settled += 1
            except Exception as e:
                print(f'[dk_settle] {name} {event_id}: {e}', flush=True)
                continue
        if settled:
            out[name] = settled
    return out


def daemon(interval=SETTLE_INTERVAL):
    """Settle forever. The single writer of settlement rows -- see dk_book.py's APPEND,
    NEVER MUTATE section for why more than one writer per ledger would be unsafe."""
    while True:
        try:
            results = settle_all()
            if results:
                print(f'{time.time()} settled: {results}', flush=True)
        except Exception as e:
            print(f'settle pass failed ({e})', flush=True)
        try:
            now = time.time()
            time.sleep(max(1.0, interval - (now % interval)))
        except Exception:
            time.sleep(interval)


if __name__ == '__main__':
    if '--daemon' in sys.argv:
        every = SETTLE_INTERVAL
        if '--interval' in sys.argv:
            try:
                every = int(sys.argv[sys.argv.index('--interval') + 1])
            except Exception:
                pass
        print(f'settling every {every}s', flush=True)
        daemon(every)
    else:
        name = sys.argv[1] if len(sys.argv) > 1 else None
        if name:
            print(f'pending for {name}: {json.dumps(dk_book.pending_events(name), indent=2)}')
            print(f'newly settled: {settle_all().get(name, 0)}')
            print('cumulative_pnl:', dk_book.cumulative_pnl(name))
        else:
            print(json.dumps(settle_all(), indent=2))
