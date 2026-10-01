#!/usr/bin/env python3
"""DraftKings paper-betting template: strike the morning board, then book what settles.

## Structure matters here -- read before editing

Same rule as template_repo_kalshi/main.py: the module top level must contain ONLY
imports, assignments, function/class definitions, the docstring, and the `if __name__ ==
'__main__'` guard. That is exactly what /opt/tools/dk_backtest.py::importability_report
permits, and if this file steps outside it, replay() silently stops importing decide()
and falls back to the mechanical config-only rule instead -- so a revision's real logic
becomes invisible to its own fitness check while replay() goes on returning
confident-looking numbers for a rule nobody wrote.

`sys.path = sys.path + ['/opt/tools']` is a plain assignment on purpose:
`sys.path.append(...)` is a bare call expression, which is NOT on the whitelist. Do not
"tidy" it back.

The tick loop lives in `main()` under the `__main__` guard, not at top level, so importing
this module for a replay never starts it.

## The schedule

`main()` wakes every TICK_SECONDS (5 minutes) and does two things:

  * Once a day, on the first tick at or after 8:30am Eastern, it strikes the whole day's
    board: read every bettable game, ask decide() about each, and place up to
    `max_bets_per_day` paper bets of $10 each.
  * Every tick, it reads its own settled book out of the ledger and writes it to
    state.json.

For its first 24 hours a strategy is exempt from the once-a-day rule and strikes whatever
is open on EVERY tick (dk_book.NEW_STRATEGY_GRACE_S). Without that, a strategy provisioned
at 5am does nothing for 23 hours, and one provisioned in the evening spends its single
daily placement on a board that has mostly already started -- either way its first real
evidence is two days out. The daily cap still binds, so this buys a newcomer timing, not
volume.

The clock lives in dk_book.in_bet_window(), not here, and so does the age it reads -- out
of strat_manager's birth.json, not state.json. It is the domain's rule rather than a
strategy's opinion: a revision that moved its own window to 6pm, or that kept declaring
itself newly born, would be betting a board hours more informed than the rest of the
population saw, and rank would be measuring lateness rather than skill.

Nothing in this file decides whether a bet won. dk_settle.py, a supervised daemon, is the
only writer of settlement rows; this file only ever reads the result back. A strategy that
could book its own wins would be scored on its own claims.

## Where strategy logic goes

`decide(game, record, state, config)` is what dk_backtest.py replays. It sees ONE
not-yet-started game at a time and returns 'home', 'away' or None to pass.

  game    dk_odds.py's normalized shape: `home`/`away` team abbreviations, `home_ml`/
          `away_ml` (DraftKings' American odds), `home_prob`/`away_prob` (those two
          prices DEVIGGED, so they sum to 1 -- the book's actual opinion), plus `total`,
          `spread`, `start_ts` and `league`.
  record  this strategy's own settled history, keyed 'LEAGUE:TEAM' ->
          {'bets', 'wins', 'pnl', 'edge'}. In the backtest it contains only games from
          days strictly before this one, because the board is struck before any of that
          day's games have been played.
  state   a mutable dict that persists across ticks.
  config  config.json.

## The search this domain exists to run

There is no way to beat a sportsbook on average -- the vig guarantees it, and the scoring
(see /opt/master_agent/domain_draftkings.py) is honest about that: a strategy is measured
against what its own bets were worth at DraftKings' devigged price, which is a negative
number. The hypothesis the population is exploring is narrower and not obviously false:
that the book prices some TEAMS consistently wrong, so that backing them repeatedly clears
the margin.

`team_bias` is where that hypothesis lives. It maps 'LEAGUE:TEAM' to a probability
correction to the book's devigged number for that team, in one of two forms:

  "NFL:NYG": 0.04                                   -- at every price
  "NFL:NYG": {"bias": 0.04, "max_ml": 125}          -- only when the Giants are +125 or
                                                       shorter; "min_ml" bounds the other
                                                       end, and either may be omitted

American odds order the same way probability does (-200 < -110 < +125), so the bounds are
plain numeric comparisons on that team's own moneyline. A view about a team is a view
about the game: the correction is added to that team's side and subtracted from its
opponent's, so a negative bias (the book overrates them) bets the opponent rather than
merely abstaining. team_adjustment() reads both forms; keep using it, or keep the string
`max_ml` in this file, because the domain only seeds the conditional form into a
strategy whose main.py mentions it.

The default rule bets whenever the corrected belief exceeds the book's by
`edge_threshold`. An empty team_bias with default biases means the strategy bets NOTHING,
which is the correct starting point: with no view, the book's price is the best estimate
available and every bet is a paid coin flip. seed_config and inject_experiments introduce
team biases, mostly drawn from /opt/tools/dk_team_report.py's measured findings (every
finished game DraftKings priced, by team and price band); a revision that reads `record`
and derives its own is the interesting version of this file, and the one it exists to
invite.
"""
import json
import sys
import time
from pathlib import Path

# Plain assignment, deliberately. See the module docstring.
sys.path = sys.path + ['/opt/tools']

import dk_book

CONFIG_PATH = Path('config.json')
STATE_PATH = Path('state.json')
TICK_SECONDS = 300      # the 5-minute booking cadence; dk_settle.py runs on the same one


def load_config():
    with open(CONFIG_PATH) as f:
        return json.load(f)


def load_state():
    if STATE_PATH.exists():
        try:
            with open(STATE_PATH) as f:
                return json.load(f)
        except Exception as e:
            print(f'could not read state.json ({e}); starting fresh')
    return {'bets_placed': 0, 'last_slate_date': None}


def save_state(state):
    with open(STATE_PATH, 'w') as f:
        json.dump(state, f)


def team_adjustment(team_bias, key, ml):
    """team_bias[key] as a probability correction for that team priced at `ml`, or 0.0.

    A number applies at every price. A dict {'bias', 'min_ml', 'max_ml'} applies only
    when `ml` is inside the bounds, either of which may be absent; an unpriced side never
    matches a bounded entry. Raises TypeError/ValueError on a malformed entry.
    """
    entry = team_bias.get(key)
    if entry is None:
        return 0.0
    if isinstance(entry, dict):
        low, high = entry.get('min_ml'), entry.get('max_ml')
        if low is not None or high is not None:
            if ml is None:
                return 0.0
            if low is not None and float(ml) < float(low):
                return 0.0
            if high is not None and float(ml) > float(high):
                return 0.0
        entry = entry.get('bias', 0.0)
    return float(entry)


def decide(game, record, state, config):
    """Return 'home', 'away' or None for one not-yet-started `game`.

    The default rule: start from DraftKings' own devigged probability for a side, add
    this strategy's corrections (a global home/away tilt, an underdog tilt, and a
    per-team bias that may be limited to a price range), and bet the side whose corrected belief exceeds the book's price by at
    least `edge_threshold`. With no corrections configured, nothing clears the threshold
    and the strategy passes on the whole board -- see the module docstring for why that is
    the honest starting point rather than a bug.
    """
    try:
        threshold = float(config.get('edge_threshold', 0.03))
        home_bias = float(config.get('home_bias', 0.0))
        dog_bias = float(config.get('underdog_bias', 0.0))
    except (TypeError, ValueError):
        return None
    team_bias = config.get('team_bias') or {}

    best_side, best_edge = None, threshold
    for side in ('home', 'away'):
        fair = game.get(f'{side}_prob')
        if fair is None:
            continue
        belief = fair
        belief += home_bias if side == 'home' else -home_bias
        if fair < 0.5:
            belief += dog_bias
        # The team view is a view about the game: this side collects its own team's
        # correction and gives up its opponent's. See the module docstring.
        other = 'away' if side == 'home' else 'home'
        league = game.get('league')
        try:
            belief += team_adjustment(team_bias, f"{league}:{game.get(side)}",
                                      game.get(f'{side}_ml'))
            belief -= team_adjustment(team_bias, f"{league}:{game.get(other)}",
                                      game.get(f'{other}_ml'))
        except (TypeError, ValueError):
            pass
        edge = belief - fair
        if edge >= best_edge:
            best_side, best_edge = side, edge
    return best_side


def place_slate(name, config, state, verbose=True):
    """Strike today's board. Returns (bets placed, games that were on the board).

    THE SECOND NUMBER IS NOT COSMETIC -- main() needs it to tell two situations apart
    that a placement count alone collapses into "0":

        * the board was there and this strategy passed on all of it. A real decision;
          today is done.
        * the board was EMPTY -- DraftKings had not posted the day's lines yet, or the
          feed hiccuped. No decision was made at all, and today must stay open.

    Stamping the day in the second case is what cost the population 2026-08-24: the 4am
    pass ran before any line was posted, every strategy struck nothing, and each one
    recorded the day as placed and then sat out the real board that appeared at 08:08.
    See dk_book.BET_HOUR_ET for the measurement that moved the hour.

    `verbose` only controls the closing summary line. A strategy inside its first 24h
    runs this every tick (see main()), and an unconditional summary would put 288 lines a
    day of "0 bet(s) struck" into the run log for every newcomer -- which is where you go
    to read what a strategy actually did. Placements always print.
    """
    leagues = [lg for lg in (config.get('leagues') or []) if lg in dk_book.dk_odds.LEAGUES]
    if not leagues:
        leagues = list(dk_book.DEFAULT_LEAGUES)
    try:
        cap = int(config.get('max_bets_per_day', 5))
    except (TypeError, ValueError):
        cap = 5
    games = dk_book.current_slate(leagues)
    record = dk_book.team_record(name)
    placed = 0
    for game in games:
        if dk_book.bets_today(name) >= cap:
            break
        try:
            side = decide(game, record, state, config)
        except Exception as e:
            print(f"decide() raised {type(e).__name__}: {e}; skipping {game.get('event_id')}")
            continue
        if side not in ('home', 'away'):
            continue
        bet = dk_book.place_bet(name, game, side)
        if bet is None:
            continue
        placed += 1
        print(f"bet ${bet['stake']:.2f} on {bet['team']} ({bet['american']:+d}) "
              f"vs {bet['opponent']} -- book's fair price {bet['fair_prob']:.3f}")
    if verbose or placed:
        print(f'{len(games)} game(s) on the board, {placed} bet(s) struck')
    return placed, len(games)


def book(name, state):
    """Read the settled ledger back into state.json. Writes no settlements -- see the
    module docstring."""
    count, pnl, staked, expected, mean_edge = dk_book.cumulative_pnl(name)
    state.update({'settled': count, 'pnl': round(pnl, 4), 'staked': round(staked, 2),
                  'expected': round(expected, 4),
                  'mean_edge': None if mean_edge is None else round(mean_edge, 6),
                  'open_bets': len(dk_book.pending_events(name)),
                  'last_tick': time.time()})


def main():
    config = load_config()
    agent_name = config.get('name', 'unnamed')
    state = load_state()
    print(f"Agent {agent_name} starting, {state.get('bets_placed', 0)} bet(s) so far")

    # Persist once before the first tick. monitor.py's smoke test reverts any revision
    # that has not written a readable state.json within SMOKE_TEST_SECONDS, and a first
    # tick can outlast that on a slow interpreter start.
    book(agent_name, state)
    save_state(state)

    while True:
        # Two things widen the 8:30 rule, and neither is a knob this file should invent.
        #
        # `age_s` lets a strategy in its first 24 hours strike whatever is open on every
        # tick instead of waiting for the next 8:30 -- otherwise a newcomer spawned at 9am
        # does nothing for 23 hours. The age comes from dk_book, which reads it from the
        # git clone rather than from state.json, so this loop cannot claim to be younger
        # than it is.
        #
        # `force_slate` is set by DOMAIN.prepare_smoke_config for a 120-second smoke run,
        # which will almost never happen to land in the 8:30 window. It is not a knob a
        # revision should set: outside a smoke test it just makes the strategy re-strike a
        # board it has already bet, and place_bet() refuses those anyway.
        age_s = dk_book.strategy_age_s(agent_name)
        young = age_s is not None and age_s < dk_book.NEW_STRATEGY_GRACE_S
        should_place, today = dk_book.in_bet_window(state.get('last_slate_date'),
                                                    age_s=age_s)
        if should_place or config.get('force_slate'):
            placed, seen = place_slate(agent_name, config, state, verbose=not young)
            state['bets_placed'] = state.get('bets_placed', 0) + placed
            # Only an EMPTY board leaves today open; passing on a real one is a decision
            # and closes the day like any placement. See place_slate's docstring for the
            # day this distinction cost the whole population.
            if seen:
                state['last_slate_date'] = today
        book(agent_name, state)
        save_state(state)
        time.sleep(TICK_SECONDS)


if __name__ == '__main__':
    main()
