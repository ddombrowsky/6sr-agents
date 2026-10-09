#!/usr/bin/env python3
"""The paper book for domain_draftkings: one shared slate cache, one bet ledger per strategy.

This module plays kalshi_recorder.py's dual role, for the same two reasons that one does.

  1. ONE WRITER, MANY READERS for the day's board. dk_odds.py's reads are individually
     cheap but a population of strategies each polling ESPN on its own 5-minute tick
     would multiply one slate request by the size of the population. The daemon below is
     the single writer of HISTORY_PATH; every strategy reads current_slate() out of it.
  2. THE LEDGER. place_bet() freezes DraftKings' price at the moment a bet is struck and
     appends it to the strategy's own /opt/trades/<name>.log. dk_settle.py later appends
     a matching 'settlement' row once the game is final, and cumulative_pnl() joins the
     two at read time.

NO MONEY IS AT RISK ANYWHERE IN THIS FILE. Every bet is paper. There is no order path,
no account and no credentials -- domain_draftkings.can_execute_live() is a constant
False. This is a ledger of what a strategy WOULD have staked.

THE STAKE IS FIXED HERE AND IS NOT A CONFIG KNOB
================================================
STAKE is $10, owned by this module, deliberately unreachable from config.json. Score in
this domain is denominated in dollars won against what the book's own price said those
bets were worth; if bet size were part of the genome, evolution's cheapest available
improvement would be to bet more, and rank would sort the population by appetite rather
than by skill. Fixing the stake makes the comparison between two strategies a comparison
of their picks. (cumulative_pnl() additionally reports a stake-normalized edge, so even a
future variable stake could not silently buy score -- but the knob does not exist.)

ONE BET PER GAME PER STRATEGY, ENFORCED AT WRITE TIME
=====================================================
place_bet() refuses a second bet on an event_id this strategy has already bet. This is
the same failure kalshi_recorder.cumulative_brier had to fix after the fact with hourly
bucketing: a strategy on a 5-minute tick loop that re-bets an open game accumulates
hundreds of rows that all resolve against ONE outcome, and anything that counts rows then
reads a single lucky game as hundreds of independent wins. Kalshi could only collapse
them at read time because a forecast is free to make; a bet is a discrete act, so the
duplicate is refused where it happens and `count` means what it says.

APPEND, NEVER MUTATE
====================
A bet row is never rewritten once written -- this codebase's convention for daemon-written
JSONL (see market_recorder.py), and dk_settle.py is a separate process appending to the
same file while the strategy itself may be appending too. The settlement is a new row, and
the P&L of a bet is computed at read time from the frozen price plus the outcome, never
stored.

LOG FORMAT
==========
HISTORY_PATH (shared slate history), one JSON line per (game, poll): ts plus dk_odds.py's
normalized game shape.

/opt/trades/<name>.log (per-strategy ledger), two row types:
  {'type': 'bet', 'timestamp', 'league', 'event_id', 'side': 'home'|'away', 'team',
   'opponent', 'stake', 'american', 'fair_prob', 'start_ts', 'slate_date'}
  {'type': 'settlement', 'timestamp', 'event_id', 'winner': 'home'|'away'|'push',
   'home_score', 'away_score'}
"""
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import dk_odds

STATE_FILE = Path('/opt/strategy_state.json')
STRATEGIES_DIR = Path('/opt/strategies')
HISTORY_PATH = Path('/opt/trades/.dk_slate_history.jsonl')
BET_LOG_DIR = Path('/opt/trades')

RECORD_INTERVAL = 300      # 5 min, matching the strategy tick the domain is built around

# See the module docstring. Not a config key, not an argument with a default a caller can
# override -- one number, one place.
STAKE = 10.0

DEFAULT_LEAGUES = ('MLB', 'NFL', 'NBA')

# A slate poll writes one row per game per league; three leagues in full season is well
# under 100 rows per poll, so this caps the file at roughly a month of history regardless
# of the population's league mix. Mirrors kalshi_recorder's guard.
MAX_ROWS = 200000
_ROW_BYTES = 400


def _log_path(name):
    return BET_LOG_DIR / f'{name}.log'


# --------------------------------------------------------------------------------------
# The schedule. Owned here rather than in the template so the revision LLM cannot rewrite
# the clock: "place bets at 8:30am Eastern" is the domain's rule, not a strategy's
# opinion, and a revision that quietly moved its own window to just before first pitch
# would be betting a board several hours more informed than the one every other strategy
# in the population saw. Rank would then be measuring lateness.
#
# WHY 8:30 AND NOT 4am -- measured, not guessed. The original 4am rested on "the whole
# day's board is up and nothing has started", and the first half of that is false:
# DraftKings has not priced the day's games at 4am. Observed live 2026-08-24, from the
# slate daemon's own recording -- at 04:00 and 04:05 Eastern the board carried 16 NFL and
# 15 MLB games all in state 'post' with every moneyline dropped (the PREVIOUS day's
# slate), and the first pre-game row for that day carrying a DraftKings line did not
# appear until 08:08. Every strategy awake across that window ran its once-a-day
# placement pass against an unpriced board, struck nothing, and -- because main() stamped
# last_slate_date anyway (fixed alongside this) -- sat idle for the rest of the day. In
# the logs that reads exactly like a population that chose not to bet.
#
# 8:30 is deliberately later than the 08:08 that was observed rather than equal to it:
# one sighting is not a posting schedule, and the cost of being early is losing the whole
# day while the cost of being late is a board a little further from the opening line.
# tools/dk_backtest.py prices its replay set at DraftKings' OPEN, so this hour must stay
# in the morning for the offline gate to keep modelling what the live path actually gets.
#
# This does NOT make a partial board impossible -- if the day's lines post in waves, a
# strategy at 8:30 spends its max_bets_per_day on whichever games posted first, which is
# arrival order rather than skill. Whether that happens is a measurement nobody has yet
# made; see /opt/emperor_logs/board_fill-*.jsonl if a fill-curve probe is running.
# --------------------------------------------------------------------------------------

BET_HOUR_ET = 8         # 8:30am Eastern, the hour and the minute together -- see above
BET_MINUTE_ET = 30

# How long a newly provisioned strategy strikes whatever is open on EVERY tick, instead of
# once a day at BET_HOUR_ET.
#
# Without this a strategy spawned at 9am waits 23 hours before it does anything at all, and
# one spawned in the evening -- when most of the board has already started -- burns its
# once-a-day placement on a thin slate or an empty one and then sits idle until the next
# morning. Either way its first real evidence is two days out, which is most of
# domain_draftkings.RANK_GRACE_S spent proving nothing.
#
# The daily cap still binds (place_slate checks bets_today against max_bets_per_day), so
# this buys a newcomer TIMING, not volume: it can fill its five bets across the day as
# games become available rather than in one 8:30 burst. That is also the cost, and it is
# worth stating plainly -- bets struck at 7pm are priced on a board that has moved closer
# to first pitch than the 8:30 board every mature strategy sees, so a newcomer's first day
# is not strictly like-for-like with its own later days. It is bounded at 24h for exactly
# that reason.
NEW_STRATEGY_GRACE_S = 24 * 3600

# strat_manager.BIRTH_FILE. Named here rather than imported because this module is loaded
# by every strategy's tick loop and by two daemons, none of which should pull in
# strat_manager (which mkdirs /opt/strategies as an import side effect) for one constant.
BIRTH_FILE = 'birth.json'

_age_cache = {}


def strategy_age_s(name, now=None):
    """Seconds since `name` was cloned, or None if that cannot be determined.

    Reads strat_manager's birth.json -- the same marker monitor.strategy_age_s() uses, and
    for the same reason it exists at all: it is written once at clone time and overwritten
    on every clone, so a child never inherits its parent's birth time and a fresh clone is
    genuinely new. Deliberately NOT read from state.json: that file is written by the
    strategy, the revision LLM can rewrite the strategy, and a newcomer able to keep
    declaring itself newly born would keep in_bet_window()'s timing freedom forever. The
    whole point of putting the clock in this module is to keep it out of the genome's
    reach, and an age the genome supplied would hand it straight back.

    DIVERGES FROM monitor.strategy_age_s IN ONE WAY, on purpose: no st_ctime fallback.
    monitor falls back to ctime for strategies cloned before birth.json existed, where
    something beats nothing. Here the answer gates a permissive branch, and ctime moves on
    any metadata change -- a chmod or a chown would make an old strategy look newly born
    and hand it back a day of unrestricted betting. Unknown age must read as "not young",
    so unknown stays None.

    Cached per process: a birth time never changes, and this is called on a tick loop.
    """
    if name not in _age_cache:
        born = None
        try:
            born = float(json.loads(
                (STRATEGIES_DIR / name / BIRTH_FILE).read_text())['created_s'])
        except Exception:
            born = None
        _age_cache[name] = born
    born = _age_cache[name]
    if born is None:
        return None
    return max(0.0, (now or time.time()) - born)


# The Eastern clock itself lives in dk_odds, one layer down, because that module has to
# date its own scoreboard requests and cannot import this one without a cycle. Re-exported
# here so `dk_book.slate_date()` keeps working for every caller that already uses it, and
# so there is exactly one copy of the DST rule. What stays in this module is the POLICY --
# BET_HOUR_ET/BET_MINUTE_ET and in_bet_window below -- rather than the calendar
# arithmetic.
eastern_now = dk_odds.eastern_now
slate_date = dk_odds.slate_date


def in_bet_window(last_slate_date, now=None, age_s=None, leagues=None,
                  board_open=None):
    """(should_place, slate_date): is it time to strike today's board?

    Normally True once the Eastern clock has passed BET_HOUR_ET:BET_MINUTE_ET on a date
    this strategy has not already placed. Deliberately "past 8:30" rather than "at 8:30":
    a monitor cycle, a container restart or a smoke test can leave a strategy's first tick
    of the day at 8:37, and a rule that fired only inside one tick's width would skip the
    whole slate for the day. The last_slate_date check is what keeps it to once per day.

    `age_s` (from strategy_age_s) opens the one exception: for its first
    NEW_STRATEGY_GRACE_S a strategy strikes whatever is open on every tick, so a newcomer
    starts generating evidence within a tick instead of waiting for the next 8:30. See
    that constant for what it does and does not buy. An unknown age is NOT young -- the
    permissive branch requires positive proof that the strategy is new.

    AN EMPTY BOARD IS NOT A PLACEMENT OPPORTUNITY, and that check lives here rather than
    in the strategy. Every genome stamps `last_slate_date` inside `if should_place`, so a
    True returned over an empty board is what burns a whole day: the strategy places
    nothing, records the day as done, and sits out the real board when it appears (see
    BET_HOUR_ET for the morning that cost). template_repo_draftkings/main.py also refuses
    to stamp a board it never saw, but that fix only reaches genomes cloned from the
    template -- a `clone_*` copies its PARENT's main.py, so on 2026-08-24 it had reached
    exactly one of twenty-six live strategies. Answering it here reaches all of them at
    once, and is where the rest of the schedule already lives precisely so a revision
    cannot rewrite it.

    Deliberately checked LAST, after the clock: the board read is the only part of this
    function that touches the filesystem, and this ordering means it happens once a day
    per strategy on a normal day -- and repeatedly only while the board is genuinely
    missing, which is the case it exists to catch. The newcomer grace above is untouched
    for the same reason: it returns before this point, so a newborn keeps striking every
    tick and pays nothing for the check.

    `board_open` overrides the lookup (True/False) and exists so a test can pin the
    schedule without depending on whatever is on the real board at the moment it runs.
    """
    today = slate_date(now)
    if age_s is not None and age_s < NEW_STRATEGY_GRACE_S:
        return True, today
    if last_slate_date == today:
        return False, today
    # Compared as (hour, minute) rather than an hour alone: the placement time carries a
    # minute now, and `now_et.hour >= 8` would fire half an hour early every morning.
    now_et = eastern_now(now)
    if (now_et.hour, now_et.minute) < (BET_HOUR_ET, BET_MINUTE_ET):
        return False, today
    if board_open is None:
        board_open = board_is_open(leagues)
    return bool(board_open), today


def board_is_open(leagues=None):
    """Is there at least one bettable game right now? The question in_bet_window asks
    before letting a strategy spend its one placement of the day.

    Never raises, and a failure reads as EMPTY rather than as open. "I could not read the
    board" and "there is nothing on the board" are the same situation from the caller's
    side -- neither is a decision, and both must leave the day open to be retried on the
    next tick. Reading them as open is what stamps the day on no evidence.

    `leagues` defaults to the population's own target leagues (current_slate's default),
    not to one strategy's config: the question is "has the day's board appeared at all",
    and a strategy whose own leagues are out of season would otherwise never stamp a day
    and re-read the board on every tick forever.
    """
    try:
        return bool(current_slate(leagues))
    except Exception as e:
        print(f'[dk_book] could not read the board ({e}); treating it as empty')
        return False


def discover_target_leagues():
    """The leagues the live population actually bets, most-popular-first.

    Reads /opt/strategy_state.json and each registered strategy's config.json, the same
    way kalshi_recorder.discover_target_categories does -- polling a league nobody bets
    is a request per five minutes bought for nothing, and in this domain that matters
    more than it does there because two of the three leagues are out of season for large
    parts of the year. Falls back to all three when the population is cold or unreadable.
    """
    try:
        state = json.loads(STATE_FILE.read_text())
    except Exception:
        state = {}
    counts = Counter()
    for entry in (state or {}).values():
        path = entry.get('path') if isinstance(entry, dict) else None
        if not path:
            continue
        try:
            cfg = json.loads((Path(path) / 'config.json').read_text())
        except Exception:
            continue
        for league in cfg.get('leagues') or []:
            if league in dk_odds.LEAGUES:
                counts[league] += 1
    if not counts:
        return list(DEFAULT_LEAGUES)
    return [league for league, _ in counts.most_common()]


def snapshot(leagues=None):
    """[{ts, ...game}, ...] across `leagues` (default: the population's). No disk I/O."""
    ts = time.time()
    rows = []
    for league in (leagues or discover_target_leagues()):
        for game in dk_odds.slate(league):
            row = dict(game)
            row['ts'] = ts
            rows.append(row)
    return rows


def record_snapshot(leagues=None):
    """Append this poll's rows. Returns the rows written (possibly [])."""
    rows = snapshot(leagues)
    if not rows:
        return rows
    try:
        HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        with HISTORY_PATH.open('a') as f:
            for row in rows:
                f.write(json.dumps(row) + '\n')
        _trim()
    except Exception:
        return []
    return rows


def _trim():
    """Keep the file under MAX_ROWS -- temp-file-then-replace so a reader mid-trim never
    sees a truncated file."""
    try:
        if not HISTORY_PATH.exists():
            return
        if os.path.getsize(HISTORY_PATH) < MAX_ROWS * _ROW_BYTES:
            return
        lines = HISTORY_PATH.read_text().splitlines()
        if len(lines) <= MAX_ROWS:
            return
        tmp = HISTORY_PATH.with_suffix('.tmp')
        tmp.write_text('\n'.join(lines[-MAX_ROWS:]) + '\n')
        tmp.replace(HISTORY_PATH)
    except Exception:
        pass


def tail(n=1, max_bytes=1048576):
    """The last `n` rows of the shared slate history, oldest first. Seeks from EOF rather
    than reading the whole file -- see market_recorder.tail for why."""
    try:
        if not HISTORY_PATH.exists():
            return []
        size = os.path.getsize(HISTORY_PATH)
        want = max(8192, min(int(max_bytes), max(1, int(n)) * _ROW_BYTES * 4))
        start = max(0, size - want)
        with HISTORY_PATH.open('rb') as f:
            f.seek(start)
            chunk = f.read()
        lines = chunk.decode('utf-8', 'replace').splitlines()
        if start > 0 and lines:
            lines = lines[1:]      # partial first line from an arbitrary seek offset
        out = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
        return out[-max(1, int(n)):]
    except Exception:
        return []


def current_slate(leagues=None, lookback_rows=4000):
    """The freshest reading of every game that is still bettable, across `leagues`.

    "Bettable" is dk_odds.open_slate's definition -- not started, and priced by
    DraftKings. Falls back to a direct (rate-limited, cached) dk_odds read when the shared
    log has nothing for a league yet, for exactly kalshi_recorder.current_markets's
    reason: a freshly seeded strategy, and above all a smoke-test scratch directory that
    never appears in /opt/strategy_state.json at all, would otherwise starve for a full
    RECORD_INTERVAL and fail its smoke test for a reason that has nothing to do with its
    code.
    """
    wanted = list(leagues or discover_target_leagues())
    now = time.time()

    # TAKE THE NEWEST ROW PER GAME FIRST, FILTER SECOND. Filtering inside this loop is
    # wrong and was a real bug: a `continue` on a started game means that game's newest
    # row never evicts the stale 'pre' row an earlier poll wrote, so the game stays on the
    # board forever at its last pre-game price. Observed live 2026-08-23 -- one seed
    # strategy struck four bets on games that had been in progress for five to ten
    # minutes, at prices frozen before first pitch.
    latest = {}
    for row in tail(lookback_rows):
        if row.get('league') not in wanted:
            continue
        latest[row.get('event_id')] = row       # tail() is oldest-first; later wins

    def bettable(game):
        """Not started, and priced -- dk_odds.open_slate's definition, plus a clock check.

        The `start_ts` guard is not redundant with the state check. The daemon polls every
        RECORD_INTERVAL, so between a game starting and the next poll noticing there is a
        window of up to five minutes in which the newest row still says 'pre'. A wall-clock
        comparison closes that window exactly, and does not depend on the poll cadence at
        all -- which matters because the cadence is a tuning knob and this is a
        correctness property.
        """
        if game.get('state') != 'pre':
            return False
        if game.get('home_ml') is None or game.get('away_ml') is None:
            return False
        start = game.get('start_ts')
        return not (start and start <= now)

    board = {eid: row for eid, row in latest.items() if bettable(row)}
    seen_leagues = {row.get('league') for row in board.values()}
    for league in wanted:
        if league in seen_leagues:
            continue
        for game in dk_odds.open_slate(league):
            game = dict(game, ts=now)
            if bettable(game):
                board[game['event_id']] = game
    return sorted(board.values(), key=lambda g: g.get('start_ts') or 0)


# --------------------------------------------------------------------------------------
# The ledger.
# --------------------------------------------------------------------------------------

def _read_rows(name):
    """Every parseable row of `name`'s ledger, in order. [] if there is no log yet."""
    log_path = _log_path(name)
    if not log_path.exists():
        return []
    out = []
    try:
        with log_path.open() as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        return out
    return out


def bet_events(name):
    """The set of event_ids `name` has already bet -- what place_bet() checks against."""
    return {row['event_id'] for row in _read_rows(name)
            if row.get('type') == 'bet' and row.get('event_id')}


def settled_events(name):
    """The set of event_ids `name` has a settlement row for."""
    return {row['event_id'] for row in _read_rows(name)
            if row.get('type') == 'settlement' and row.get('event_id')}


def pending_events(name):
    """{event_id: {'league', 'slate_date'}} for bets with no settlement row yet --
    dk_settle.py's work queue.

    `slate_date` is carried alongside the league because ESPN indexes a scoreboard by the
    game's own start date, and by the time a game settles the daemon may be running on a
    later UTC day; without it the lookup would have to guess which board the game was on.
    """
    out = {}
    settled = settled_events(name)
    for row in _read_rows(name):
        if row.get('type') != 'bet':
            continue
        event_id = row.get('event_id')
        if event_id and event_id not in settled:
            out[event_id] = {'league': row.get('league'),
                             'slate_date': row.get('slate_date')}
    return out


def open_bets(name):
    """The full bet rows `name` is still waiting on, soonest game first.

    pending_events() answers the same question for dk_settle.py's work queue, but returns
    only what that daemon needs (an id, a league and a board date). This returns the whole
    row -- team, price, stake, the book's frozen fair probability, start time -- because
    the question a person asks of a running strategy is "what is it holding right now",
    and that is not answerable from an id.

    No network: every field was frozen into the row when the bet was struck, so this reads
    one local file and is safe to call on a tight loop or from a shell.
    """
    settled = settled_events(name)
    out = [row for row in _read_rows(name)
           if row.get('type') == 'bet' and row.get('event_id') not in settled]
    return sorted(out, key=lambda row: row.get('start_ts') or 0)


def format_open_bets(name, now=None):
    """`open_bets(name)` as printable lines, one per bet plus a header. [] if none.

    Deliberately prints the book's fair price next to the odds: "is this bet good" is not
    answerable from the price alone, and the whole domain is built around the difference
    between the two.

    The matchup is written in the usual `away @ home` order and the team wagered on is
    named after "bet", because the row stores the pick (`team`) and the pick's home/away
    role (`side`) rather than a matchup: printing "team vs opponent (side)" reads as if
    `side` described the game, and leaves which of the two names is the wager ambiguous.
    """
    rows = open_bets(name)
    if not rows:
        return []
    now = now or time.time()
    lines = [f'{name}: {len(rows)} open bet(s)']
    for row in rows:
        start = row.get('start_ts')
        if not start:
            when = 'start time unknown'
        elif start > now:
            when = f'starts in {int((start - now) // 60)}m'
        else:
            when = f'started {int((now - start) // 60)}m ago, awaiting final'
        american = row.get('american')
        fair = row.get('fair_prob')
        team, opponent, side = row.get('team'), row.get('opponent'), row.get('side')
        matchup = f'{team} @ {opponent}' if side == 'away' else f'{opponent} @ {team}'
        lines.append(
            f"  {row.get('league')} {matchup} | bet {team} ({side}) {american:+d} "
            f"${float(row.get('stake') or STAKE):.2f} to win "
            f"${dk_odds.profit_on_win(american, row.get('stake') or STAKE):.2f} "
            f"| book's fair price {fair:.3f} | {when}")
    return lines


def bets_made(name):
    """Total bets struck, settled or not -- the volume/proof-of-life count; not a score."""
    return sum(1 for row in _read_rows(name) if row.get('type') == 'bet')


def bets_today(name, date=None):
    """How many bets `name` has struck on `date` (default: today's Eastern board), for
    the per-day cap.

    Eastern, not UTC, and the same key place_bet() stamps: a west-coast night game struck
    at 9pm ET is 01:00 the next day in UTC, so a UTC key would split one board across two
    days and let a strategy bet its cap twice.
    """
    date = date or slate_date()
    return sum(1 for row in _read_rows(name)
               if row.get('type') == 'bet' and row.get('slate_date') == date)


def place_bet(name, game, side, stake=None):
    """Strike a paper bet for `name` on `side` ('home'/'away') of `game`.

    Returns the logged row, or None if the bet is refused -- a malformed side, a game
    DraftKings has not priced, or (see the module docstring) an event this strategy has
    already bet. Never raises: a strategy's tick loop must not die over one bad game.

    `stake` exists as an argument only so a caller can price a hypothetical; it defaults
    to STAKE and the live path never passes it.
    """
    if side not in ('home', 'away'):
        return None
    event_id = str(game.get('event_id') or '')
    if not event_id:
        return None
    american = game.get(f'{side}_ml')
    fair_prob = game.get(f'{side}_prob')
    if american is None or fair_prob is None:
        # Recompute rather than trust a row that predates devig(), then give up.
        home_prob, away_prob = dk_odds.devig(game.get('home_ml'), game.get('away_ml'))
        fair_prob = home_prob if side == 'home' else away_prob
        if american is None or fair_prob is None:
            return None
    if event_id in bet_events(name):
        return None
    team = game.get('home') if side == 'home' else game.get('away')
    opponent = game.get('away') if side == 'home' else game.get('home')
    row = {
        'type': 'bet',
        'timestamp': time.time(),
        'league': game.get('league'),
        'event_id': event_id,
        'side': side,
        'team': team,
        'opponent': opponent,
        'stake': float(stake if stake is not None else STAKE),
        'american': int(american),
        'fair_prob': float(fair_prob),
        'start_ts': game.get('start_ts'),
        'slate_date': slate_date(),
    }
    try:
        BET_LOG_DIR.mkdir(parents=True, exist_ok=True)
        with _log_path(name).open('a') as f:
            f.write(json.dumps(row) + '\n')
    except Exception:
        return None
    return row


def record_settlement(name, event_id, winner, home_score=None, away_score=None):
    """Append a settlement row. dk_settle.py's only writer entry point; returns True if
    written. Refuses a duplicate so a restarted daemon cannot double-settle."""
    event_id = str(event_id)
    if winner not in ('home', 'away', 'push'):
        return False
    if event_id in settled_events(name):
        return False
    row = {'type': 'settlement', 'timestamp': time.time(), 'event_id': event_id,
           'winner': winner, 'home_score': home_score, 'away_score': away_score}
    try:
        with _log_path(name).open('a') as f:
            f.write(json.dumps(row) + '\n')
    except Exception:
        return False
    return True


def bet_pnl(bet, winner):
    """(pnl, expected_pnl) in dollars for one settled `bet`, or (None, None) for a push.

    `pnl` is what the paper stake actually returned. `expected_pnl` is what that SAME bet
    was worth at DraftKings' own devigged price, frozen when the bet was struck:

        expected = p_fair * profit_on_win - (1 - p_fair) * stake

    That number is NEGATIVE for essentially every real bet, and it should be -- it is the
    vig. It is the null this domain scores against (domain.py criterion 3): a strategy
    with no opinion whatsoever, betting games at random, earns exactly this in
    expectation, so beating it means having found games the book priced wrong rather than
    merely having backed a lot of favorites.

    A push returns (None, None) rather than (0.0, something). A tie is a real moneyline
    outcome (NFL) but the two-outcome devigged model has no probability for it, so there
    is no honest expected value to compare 0.0 against; the bet is excluded from scoring
    on both sides rather than counted as a costless win.
    """
    if winner == 'push':
        return None, None
    stake = float(bet.get('stake') or STAKE)
    profit = dk_odds.profit_on_win(bet.get('american'), stake)
    fair_prob = bet.get('fair_prob')
    if profit is None or fair_prob is None:
        return None, None
    pnl = profit if winner == bet.get('side') else -stake
    expected = fair_prob * profit - (1.0 - fair_prob) * stake
    return pnl, expected


def cumulative_pnl(name):
    """(count, pnl, staked, expected, mean_edge) over `name`'s SETTLED bets.

    (0, 0.0, 0.0, 0.0, None) when nothing has settled -- bets struck but not yet played
    are no evidence, not zero evidence, the same distinction
    kalshi_recorder.cumulative_brier draws.

      count      settled, non-push bets -- one per real game, by construction (see the
                 module docstring): this is a count of independent outcomes, which is
                 what makes it safe for domain_draftkings._shrunk_edge to weight.
      pnl        dollars actually won or lost.
      staked     dollars put at risk across those bets.
      expected   what those same bets were worth at the book's own devigged price.
      mean_edge  mean per-bet (pnl - expected) / stake. Stake-normalized so it is a rate,
                 not a total: the score scales it by count separately, and multiplying by
                 count twice would rank a long record above a good one.
    """
    rows = _read_rows(name)
    outcomes = {}
    bets = []
    for row in rows:
        if row.get('type') == 'settlement' and row.get('event_id'):
            outcomes[row['event_id']] = row.get('winner')
        elif row.get('type') == 'bet':
            bets.append(row)
    count = 0
    pnl_sum = staked_sum = expected_sum = edge_sum = 0.0
    for bet in bets:
        winner = outcomes.get(bet.get('event_id'))
        if winner is None:
            continue
        pnl, expected = bet_pnl(bet, winner)
        if pnl is None:
            continue
        stake = float(bet.get('stake') or STAKE)
        if stake <= 0:
            continue
        count += 1
        pnl_sum += pnl
        staked_sum += stake
        expected_sum += expected
        edge_sum += (pnl - expected) / stake
    if count == 0:
        return 0, 0.0, 0.0, 0.0, None
    return count, pnl_sum, staked_sum, expected_sum, edge_sum / count


def decayed_edge(name, half_life_s, now=None):
    """(effective_count, mean_edge) over `name`'s SETTLED bets, each weighted by
    0.5 ** (age / half_life_s), age measured from when the bet was struck.

    The same per-bet edge cumulative_pnl() averages, but recency-weighted -- this is what
    domain_draftkings.score_path ranks on. cumulative_pnl() treats an August bet exactly
    like yesterday's, so a long-lived strategy's rank was set by results its current
    main.py/config may no longer produce, and a revision barely moved it. Here old
    evidence fades, and effective_count (the sum of the weights) is what the shrinkage
    prior sees: a strategy whose record is mostly stale is correctly treated as one with
    little current evidence.

    A separate function rather than a change to cumulative_pnl(), whose 5-tuple is read
    by every strategy's own main.py -- clones copy their parent's main.py, so its
    signature cannot change without breaking the population.

    (0.0, None) when nothing has settled, the same no-evidence answer cumulative_pnl gives.
    """
    now = time.time() if now is None else now
    rows = _read_rows(name)
    outcomes = {}
    bets = []
    for row in rows:
        if row.get('type') == 'settlement' and row.get('event_id'):
            outcomes[row['event_id']] = row.get('winner')
        elif row.get('type') == 'bet':
            bets.append(row)
    weight_sum = edge_sum = 0.0
    for bet in bets:
        winner = outcomes.get(bet.get('event_id'))
        if winner is None:
            continue
        pnl, expected = bet_pnl(bet, winner)
        if pnl is None:
            continue
        stake = float(bet.get('stake') or STAKE)
        if stake <= 0:
            continue
        struck = bet.get('timestamp')
        age = max(0.0, now - float(struck)) if struck is not None else 0.0
        weight = 0.5 ** (age / half_life_s)
        weight_sum += weight
        edge_sum += weight * (pnl - expected) / stake
    if weight_sum <= 0.0:
        return 0.0, None
    return weight_sum, edge_sum / weight_sum


def closed_bets(name):
    """`name`'s settled bets joined with their settlement rows, soonest game first.

    cumulative_pnl() does the same join numerically and throws the pairs away; this
    keeps them, because the question a person asks of a finished game is "what did each
    pick do", and that is not readable from a total. Each item is (bet, settlement,
    pnl, expected) with pnl/expected exactly as bet_pnl computes them -- None for a
    push, which bet_pnl declines to score (see there for why) but whose bet still
    happened and whose result is still worth showing.
    """
    rows = _read_rows(name)
    outcomes = {r['event_id']: r for r in rows
                if r.get('type') == 'settlement' and r.get('event_id')}
    out = []
    for bet in [r for r in rows if r.get('type') == 'bet']:
        settlement = outcomes.get(bet.get('event_id'))
        if settlement is None:
            continue
        pnl, expected = bet_pnl(bet, settlement.get('winner'))
        out.append((bet, settlement, pnl, expected))
    return sorted(out, key=lambda item: item[0].get('start_ts') or 0)


def format_closed_bets(name):
    """`closed_bets(name)` as printable lines. [] if nothing has settled.

    The matchup is `away @ home` and the wagered team is named after "bet", the same
    convention format_open_bets uses, and the devigged-null value prints next to the
    result for its reason too: "was this pick good" is not answerable from the
    win/loss alone.
    """
    rows = closed_bets(name)
    if not rows:
        return []
    lines = []
    for bet, settlement, pnl, expected in rows:
        team, opponent, side = bet.get('team'), bet.get('opponent'), bet.get('side')
        matchup = f'{team} @ {opponent}' if side == 'away' else f'{opponent} @ {team}'
        home = team if side == 'home' else opponent
        away = opponent if side == 'home' else team
        h_score, a_score = settlement.get('home_score'), settlement.get('away_score')
        score = (f' | final {away} {a_score} - {home} {h_score}'
                 if a_score is not None and h_score is not None else '')
        winner = settlement.get('winner')
        if winner == 'push':
            result = f'push, ${float(bet.get("stake") or STAKE):.2f} back'
        elif winner == side:
            result = f'won ${pnl:+.2f}'
        else:
            result = f'lost ${pnl:+.2f}'
        null = '' if expected is None else f' (null ${expected:+.2f})'
        lines.append(
            f"  {bet.get('league')} {matchup} | bet {team} ({side}) "
            f"{bet.get('american'):+d} ${float(bet.get('stake') or STAKE):.2f} | "
            f"{result}{null} | {bet.get('slate_date')}{score}")
    return lines


def team_record(name):
    """{'MLB:ATL': {'bets', 'wins', 'pnl', 'edge'}, ...} over settled bets.

    The instrument for this domain's actual search: "which teams does the book
    consistently underprice" is a per-team question, and a strategy's score is a single
    number that cannot show it. domain_draftkings.report_activity prints the top of this.
    """
    rows = _read_rows(name)
    outcomes = {r['event_id']: r.get('winner') for r in rows
                if r.get('type') == 'settlement' and r.get('event_id')}
    out = {}
    for bet in [r for r in rows if r.get('type') == 'bet']:
        winner = outcomes.get(bet.get('event_id'))
        if winner is None:
            continue
        pnl, expected = bet_pnl(bet, winner)
        if pnl is None:
            continue
        key = f"{bet.get('league')}:{bet.get('team')}"
        acc = out.setdefault(key, {'bets': 0, 'wins': 0, 'pnl': 0.0, 'edge': 0.0})
        acc['bets'] += 1
        acc['wins'] += 1 if winner == bet.get('side') else 0
        acc['pnl'] += pnl
        acc['edge'] += (pnl - expected) / float(bet.get('stake') or STAKE)
    return out


def span():
    """{'rows', 'first_ts', 'last_ts', 'hours'} over the shared slate history."""
    out = {'rows': 0, 'first_ts': None, 'last_ts': None, 'hours': 0.0}
    try:
        if not HISTORY_PATH.exists():
            return out
        with HISTORY_PATH.open() as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    ts = json.loads(line).get('ts')
                except Exception:
                    continue
                if not ts:
                    continue
                out['rows'] += 1
                if out['first_ts'] is None:
                    out['first_ts'] = ts
                out['last_ts'] = ts
    except Exception:
        pass
    if out['first_ts'] and out['last_ts']:
        out['hours'] = round((out['last_ts'] - out['first_ts']) / 3600.0, 2)
    return out


def daemon(interval=RECORD_INTERVAL):
    """Poll and append forever. The single writer of HISTORY_PATH. Every iteration
    individually guarded -- this process outlives a monitor cycle, so one bad poll costs
    one row, never the process."""
    while True:
        try:
            rows = record_snapshot()
            leagues = sorted({r.get('league') for r in rows}) if rows else []
            print(f'{time.time()} wrote {len(rows)} row(s) across {leagues}', flush=True)
        except Exception as e:
            print(f'snapshot failed ({e})', flush=True)
        try:
            now = time.time()
            time.sleep(max(1.0, interval - (now % interval)))
        except Exception:
            time.sleep(interval)


def registered_names():
    """Every strategy name in /opt/strategy_state.json, or [] -- so the CLI below can
    cover the live population without being told who is in it."""
    try:
        state = json.loads(STATE_FILE.read_text())
    except Exception:
        return []
    names = []
    for entry in (state or {}).values():
        path = entry.get('path') if isinstance(entry, dict) else None
        if path:
            names.append(Path(path).name)
    return sorted(names)


def _print_open(names):
    printed = False
    for name in names:
        lines = format_open_bets(name)
        if not lines:
            continue
        printed = True
        for line in lines:
            print(line)
    if not printed:
        print('no open bets' + (f' for {", ".join(names)}' if names else ''))


if __name__ == '__main__':
    if '--daemon' in sys.argv:
        every = RECORD_INTERVAL
        if '--interval' in sys.argv:
            try:
                every = int(sys.argv[sys.argv.index('--interval') + 1])
            except Exception:
                pass
        print(f'recording {HISTORY_PATH} every {every}s', flush=True)
        daemon(every)
    elif '--record' in sys.argv:
        print(f'wrote {len(record_snapshot())} row(s)')
    elif '--open' in sys.argv:
        # `--open [name ...]`: what is this strategy (or the whole population) holding
        # right now. Reads local ledgers only -- safe to run against a live container.
        wanted = [a for a in sys.argv[1:] if not a.startswith('-')]
        _print_open(wanted or registered_names())
    elif '--book' in sys.argv:
        # The per-bet breakdown prints only when names were given explicitly: over the
        # whole registered population it would bury the one-line summaries it sits
        # under, and "show me this strategy" is the question that wants the detail.
        given = [a for a in sys.argv[1:] if not a.startswith('-')]
        for name in (given or registered_names()):
            count, pnl, staked, expected, mean_edge = cumulative_pnl(name)
            edge = 'n/a' if mean_edge is None else f'{mean_edge * 100:+.2f}%/bet'
            print(f'{name}: {bets_made(name)} bet(s), {len(open_bets(name))} open, '
                  f'{count} settled, ${pnl:+.2f} on ${staked:.0f} staked '
                  f'(null ${expected:+.2f}, edge {edge})')
            if given:
                for line in format_closed_bets(name):
                    print(line)
    else:
        print('usage: dk_book.py [--daemon [--interval N] | --record | '
              '--open [name ...] | --book [name ...]]')
        print()
        print('target leagues:', discover_target_leagues())
        games = current_slate()
        print(f'{len(games)} bettable game(s) right now:')
        for g in games[:12]:
            print(f"  {g['league']} {g['away']}@{g['home']} "
                  f"{g['away_ml']:+d}/{g['home_ml']:+d} "
                  f"fair {g['away_prob']:.3f}/{g['home_prob']:.3f}")
