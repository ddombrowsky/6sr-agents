#!/usr/bin/env python3
"""DraftKings NFL Classic template: build one salary-cap lineup per slate.

## Structure matters here -- read before editing

The module top level must contain ONLY imports, assignments, function/class definitions,
the docstring, and the `if __name__ == '__main__'` guard. That is exactly what
/opt/tools/dknfl_backtest.py::importability_report permits; step outside it and the
replay silently stops importing decide() and replays the CHALK lineup instead, so a
revision's real logic becomes invisible to its own fitness check.

`sys.path = sys.path + ['/opt/tools']` is a plain assignment on purpose: `.append(...)`
is a bare call expression, which is NOT on the whitelist. Do not "tidy" it back.

## The schedule is the domain's

main() wakes every TICK_SECONDS. For each open Classic slate it has not yet built for,
it asks dknfl_book.in_build_window() whether the slate's build window is open (from four
hours before lock until ten minutes before), and on the first tick inside it calls
decide() once and submits the result. One lineup per slate, refused after that. The clock
lives in dknfl_book, not here: every strategy sees the same news at the same time, so
rank measures lineups rather than lateness.

Nothing in this file scores a lineup. dknfl_settle.py (a supervised daemon) computes what
every player scored once the slate is final, and the domain ranks each lineup's points
against the field. A strategy that could score itself would be scored on its own claims.

## Where strategy logic goes

`decide(slate, record, state, config)` is what dknfl_backtest.py replays. It returns a
list of nine DraftKings player ids, or None to skip the slate (a skipped slate scores
nothing -- it is not a zero, but it is not evidence either).

  slate   {'dg', 'label', 'lock_ts', 'season', 'games', 'players', ...}
          games:   [{'home', 'away', 'start_ts', 'total', 'spread', 'home_implied',
                     'away_implied'}]  -- DraftKings' own line via ESPN. All None in the
                     replay, which has no lines.
          players: [{'id', 'name', 'pos' (QB/RB/WR/TE/DST), 'salary', 'team', 'opp',
                     'home', 'game_ts', 'avg_ppg', 'status' ('' / Q / D / O / IR ...),
                     'recent': [DraftKings points in each earlier game this season,
                                oldest first]}]
  record  this strategy's own scored history, oldest first: [{'dg', 'label', 'points',
          'pct' (percentile in the field, 0-1), 'source' ('field' or 'model'),
          'optimal' (the slate's hindsight-best score), 'ids'}]
  state   a mutable dict that persists across ticks.
  config  config.json.

The lineup must be legal: QB, 2-3 RB, 3-4 WR, 1-2 TE (seven RB/WR/TE in all, which is
the FLEX), one DST, total salary at most $50,000, players from at least two games.
dknfl_lineup.optimize() returns the best legal lineup for any projection you hand it,
with stacking constraints; dknfl_lineup.validate() is the rule the ledger enforces.

## What wins

Scoring is percentile in the contest field (see /opt/master_agent/domain_dknfl.py). The
contests this domain exists for are large-field tournaments that pay only the top, so a
safe lineup that finishes at the 60th percentile every week is worth nothing to the
operator -- but it is what maximizing average projected points tends to build, because
every other entrant builds the same thing. Upside comes from correlation (a QB with his
own receivers; a bring-back from the other side of a high-total game), from players the
field is not on, and from ceiling rather than mean. The template's knobs are a start on
that; a revision that reads `record` to learn which of its own choices paid, or that
derives a different projection entirely, is the interesting version of this file.
"""
import json
import random
import statistics
import sys
import time
from pathlib import Path

# Plain assignment, deliberately. See the module docstring.
sys.path = sys.path + ['/opt/tools']

import dknfl_book
import dknfl_lineup

CONFIG_PATH = Path('config.json')
STATE_PATH = Path('state.json')
TICK_SECONDS = 600

LEAGUE_TEAM_TOTAL = 22.5
OUT_STATUSES = ('O', 'IR', 'D', 'PUP', 'SUS', 'NA', 'OUT')
# How much a typical player's game score varies around his mean, as a fraction of it,
# for a player with too few games to measure his own.
POSITION_VOLATILITY = {'QB': 0.35, 'RB': 0.5, 'WR': 0.6, 'TE': 0.6, 'DST': 0.7}
# Points per $1,000 of salary DraftKings' pricing roughly implies, for a player with no
# history at all (a rookie's first game, or week 1).
SALARY_IMPLIED_PER_K = 2.2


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
    return {'lineups_built': 0}


def save_state(state):
    with open(STATE_PATH, 'w') as f:
        json.dump(state, f)


def implied_totals(slate):
    """{team: Vegas implied points} for every game that has a line."""
    out = {}
    for g in slate.get('games') or []:
        if g.get('home_implied') is not None:
            out[g['home']] = float(g['home_implied'])
        if g.get('away_implied') is not None:
            out[g['away']] = float(g['away_implied'])
    return out


def project(player, implied, config, rng):
    """Projected DraftKings points for one player, or None to leave him out."""
    if (player.get('status') or '').upper() in OUT_STATUSES:
        return None
    recent = [float(x) for x in player.get('recent') or []]
    avg = float(player.get('avg_ppg') or 0.0) or (statistics.fmean(recent) if recent else 0.0)
    n = max(1, int(config.get('recent_n', 3)))
    form = statistics.fmean(recent[-n:]) if recent else avg
    w_avg = float(config.get('w_avg', 0.6))
    base = w_avg * avg + (1.0 - w_avg) * form
    if base <= 0:
        base = player['salary'] / 1000.0 * SALARY_IMPLIED_PER_K * 0.5
    team_total = implied.get(player.get('team'))
    if team_total:
        if player['pos'] == 'DST':
            # A defense benefits from a LOW opponent total, not its own team's.
            opp_total = implied.get(player.get('opp'))
            if opp_total:
                base *= (LEAGUE_TEAM_TOTAL / opp_total) ** float(config.get('vegas_weight', 1.0))
        else:
            base *= (team_total / LEAGUE_TEAM_TOTAL) ** float(config.get('vegas_weight', 1.0))
    if len(recent) >= 3:
        spread = statistics.pstdev(recent)
    else:
        spread = base * POSITION_VOLATILITY.get(player['pos'], 0.5)
    proj = base + float(config.get('upside', 0.5)) * spread
    if (player.get('status') or '').upper() == 'Q':
        proj *= float(config.get('q_penalty', 0.85))
    noise = float(config.get('noise', 0.05))
    if noise > 0:
        proj *= max(0.0, rng.gauss(1.0, noise))
    return proj if proj > 0.5 else None


def decide(slate, record, state, config):
    """Nine player ids for `slate`, or None to skip it.

    The default rule: project each player (season average blended with recent form,
    scaled by his team's Vegas implied total, plus `upside` times how much his scores
    swing), then take the highest-projected legal lineup that stacks `qb_stack` of the
    QB's own receivers, brings back `bringback` from his opponent, and keeps to the
    team, salary and DST rules in config.json. The noise is seeded by strategy and slate,
    so the same strategy rebuilds the same lineup -- and two clones with different noise
    build different ones.
    """
    rng = random.Random(f'{config.get("name", "")}:{slate.get("dg")}')
    implied = implied_totals(slate)
    proj = {}
    for p in slate['players']:
        value = project(p, implied, config, rng)
        if value is not None:
            proj[str(p['id'])] = value
    return dknfl_lineup.optimize(
        slate['players'], proj,
        min_salary=int(config.get('min_salary', 0)),
        qb_stack=int(config.get('qb_stack', 1)),
        bringback=int(config.get('bringback', 0)),
        max_per_team=int(config.get('max_per_team', 4)) or None,
        avoid_dst_vs_offense=bool(config.get('avoid_dst_vs_offense', True)))


def build(name, config, state, slate):
    """Build and submit one lineup for `slate`. Returns True if one was recorded."""
    view = dknfl_book.slate_for_decide(slate)
    record = dknfl_book.scored(name)
    try:
        ids = decide(view, record, state, config)
    except Exception as e:
        print(f'decide() raised {type(e).__name__}: {e}; skipping dg {slate["dg"]}')
        return False
    if not ids:
        print(f'no lineup for dg {slate["dg"]} ({slate.get("label")})')
        return False
    row, why = dknfl_book.submit_lineup(name, slate['dg'], ids,
                                        force=bool(config.get('force_slate')))
    if row is None:
        print(f'lineup for dg {slate["dg"]} refused: {why}')
        return False
    by_id = {str(p['id']): p for p in slate['players']}
    picks = ', '.join(f'{slot} {by_id[pid]["name"]}' for slot, pid in row['slots'])
    print(f'dg {slate["dg"]} ({slate.get("label")}): ${row["salary"]:,} -- {picks}')
    return True


def book(name, state):
    """Copy this strategy's scored record into state.json. Bookkeeping only: the domain
    scores the ledger, never this file."""
    done = dknfl_book.scored(name)
    state.update({'scored_slates': len(done),
                  'mean_pct': round(statistics.fmean(r['pct'] for r in done), 4) if done else None,
                  'pending_slates': len(dknfl_book.pending(name)),
                  'last_tick': time.time()})


def main():
    config = load_config()
    name = config.get('name', 'unnamed')
    state = load_state()
    print(f'Agent {name} starting, {state.get("lineups_built", 0)} lineup(s) so far')
    book(name, state)
    save_state(state)
    while True:
        force = bool(config.get('force_slate'))
        for slate in dknfl_book.open_slates():
            if dknfl_book.lineup_for(name, slate['dg']):
                continue
            if not dknfl_book.in_build_window(slate, force=force):
                continue
            if build(name, config, state, slate):
                state['lineups_built'] = state.get('lineups_built', 0) + 1
            if force:
                break       # a smoke run proves one build, not every open slate
        book(name, state)
        save_state(state)
        time.sleep(TICK_SECONDS)


if __name__ == '__main__':
    main()
