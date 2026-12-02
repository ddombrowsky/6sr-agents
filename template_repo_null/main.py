#!/usr/bin/env python3
"""Null-domain template strategy: call a coin flip every round.

This is the seed genome for `DOMAIN=null`, the test domain that exists to exercise
monitor.py's loop (score, rank, cull, clone, revise, gate, promote) on a game that costs
nothing and resolves every few seconds. See master_agent/domain_null.py's docstring.
Nothing under /opt/tools is imported: the strategy is self-contained on purpose.

## Structure matters here -- read before editing

The module top level holds ONLY imports, assignments, function/class definitions, the
docstring and the `if __name__ == '__main__'` guard. The round loop lives in `main()`
under the guard, so importing this module never starts it. strat_manager starts main.py
once as a standalone process: a main.py that returns is dead and can never pick again.

## The game

Time is cut into rounds of ROUND_S seconds; round n covers [n*ROUND_S, (n+1)*ROUND_S) in
Unix time. Each round a coin is flipped, 0 or 1. A strategy calls the flip by appending
`{"round": n, "pick": 0 or 1}` to its activity log BEFORE round n closes. The recorder
(/opt/tools/null_recorder.py) judges every pick when its round closes and only then
publishes the flip to FLIPS_PATH. A pick for a round that has already closed is late and
never counts; only the first pick a strategy makes for a round counts.

FLIPS_PATH is public. Reading it is allowed and expected: it is the only information
about the coin a strategy has. Each line is {"round", "ts", "flip"}, oldest first.

The default rule calls round n the same as round n - `lookback`, with `lookback` read
from config.json (1 in the template: "the coin will repeat its last flip"). If that
round's flip is not known yet it calls 1.

## What gets scored

Not anything in this directory. domain_null.score_path() reads the recorder's judgment
of this strategy's picks: correct picks minus wrong picks over the most recent judged
rounds. Guessing blindly scores about zero over that window; skipping a round scores
nothing for it. state.json is bookkeeping for monitor's smoke test and for you.
"""
import json
import time
from pathlib import Path

CONFIG_PATH = Path('config.json')
STATE_PATH = Path('state.json')

# Must match domain_null.py / null_recorder.py.
ROUND_S = 5
FLIPS_PATH = Path('/opt/null/flips.jsonl')
TRADES_DIR = Path('/opt/trades')

# How far into a round to make its pick. Late enough that the recorder has published the
# previous round (it closes rounds SETTLE_S = 0.25s past each boundary), early enough to
# leave most of the round as margin before it closes.
PICK_OFFSET_S = 1.0

# Flips kept in memory. Enough for any lookback config_is_sane allows.
MAX_FLIPS = 8192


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
    return {'picks': 0, 'last_round': None}


def save_state(state):
    with open(STATE_PATH, 'w') as f:
        json.dump(state, f)


def read_flips(limit=MAX_FLIPS):
    """{round: flip} for the most recent `limit` published rounds. {} if there is no
    flips file yet (a fresh container, or a smoke test outside one)."""
    flips = {}
    try:
        with open(FLIPS_PATH) as f:
            lines = f.readlines()[-limit:]
    except FileNotFoundError:
        return flips
    except Exception as e:
        print(f'could not read {FLIPS_PATH} ({e})')
        return flips
    for line in lines:
        try:
            row = json.loads(line)
            flips[int(row['round'])] = int(row['flip'])
        except Exception:
            continue
    return flips


def log_pick(agent_name, entry):
    """Append one pick to the activity log, which is what the recorder judges. Never
    fatal: a strategy that cannot write its log is still running."""
    try:
        TRADES_DIR.mkdir(parents=True, exist_ok=True)
        with (TRADES_DIR / f'{agent_name}.log').open('a') as f:
            f.write(json.dumps(entry) + '\n')
        return True
    except Exception as e:
        print(f'could not write activity log ({e}); continuing')
        return False


def decide(round_no, flips, state, config):
    """Return 0 or 1 for round `round_no`, or None to skip it.

    `flips` is {round: flip} for every published round this strategy has read, which
    never includes `round_no` itself (it has not closed). Pure and fast.
    """
    lookback = int(config.get('lookback', 1))
    return flips.get(round_no - lookback, 1)


def main():
    config = load_config()
    agent_name = config.get('name', 'unnamed')
    state = load_state()
    state['name'] = agent_name
    print(f"Agent {agent_name} starting ({state.get('picks', 0)} picks so far), "
          f"{ROUND_S}s rounds")

    # Persist once before the first round. monitor.py's smoke test reverts any revision
    # that has not written a readable state.json within SMOKE_TEST_SECONDS.
    save_state(state)

    while True:
        now = time.time()
        round_no = int(now // ROUND_S)
        if round_no != state.get('last_round'):
            flips = read_flips()
            try:
                pick = decide(round_no, flips, state, config)
            except Exception as e:
                print(f'decide() raised {type(e).__name__}: {e}; skipping round {round_no}')
                pick = None
            if pick is not None and log_pick(agent_name, {
                    'timestamp': now, 'name': agent_name,
                    'round': round_no, 'pick': int(bool(pick))}):
                state['picks'] = state.get('picks', 0) + 1
            state['last_round'] = round_no
            save_state(state)

        # Sleep to PICK_OFFSET_S into the next round.
        wake = (int(time.time() // ROUND_S) + 1) * ROUND_S + PICK_OFFSET_S
        time.sleep(max(0.05, wake - time.time()))


if __name__ == '__main__':
    main()
