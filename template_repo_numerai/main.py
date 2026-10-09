#!/usr/bin/env python3
"""Numerai template strategy process: selfcheck the genome, queue it, report results.

The genome is model.py (and any other *.py here except this file, plus config.json); read
model.py's docstring first. A numerai strategy does not train itself on a timer. This
process:

  1. on start, runs numerai_engine.selfcheck(): the genome's own fit()/predict() on a few
     thousand rows, under a 100s limit, as an unprivileged user (the verdict is cached per
     genome, so restarts and identical clones do not repeat it). Its verdict goes into
     state.json as `selfcheck`, which is what monitor.py's smoke test checks -- so a
     broken model.py fails the smoke test, not just a broken main.py;
  2. every tick, calls numerai_engine.request(), which queues this genome with the
     evaluator daemon (once -- identical genomes share one evaluation) and logs the
     result to /opt/trades/<name>.log when it lands;
  3. writes what it knows to state.json for humans. NOTHING in state.json is a score:
     the domain scores the genome from the engine's own results cache.

Same structural rule as every template: the module top level holds only imports,
assignments, definitions, the docstring and the `__main__` guard. The path assignment is
a plain assignment on purpose (a bare sys.path.append call is not allowed at top level).
"""
import json
import sys
import time
from pathlib import Path

sys.path = sys.path + ['/opt/tools']

import numerai_engine

CONFIG_PATH = Path('config.json')
STATE_PATH = Path('state.json')
TICK_SECONDS = 60


def load_config():
    with open(CONFIG_PATH) as f:
        return json.load(f)


def save_state(state):
    with open(STATE_PATH, 'w') as f:
        json.dump(state, f)


def main():
    config = load_config()
    name = config.get('name', 'unnamed')
    print(f'Agent {name} starting')
    ok, reason = numerai_engine.selfcheck('.')
    state = {'selfcheck': 'ok' if ok else 'failed', 'selfcheck_detail': reason}
    print(f'selfcheck: {state["selfcheck"]} ({reason})')
    save_state(state)
    while True:
        try:
            genome = numerai_engine.request(name, '.')
            res = numerai_engine.result(genome)
            state['genome'] = genome
            if res is None:
                state['evaluation'] = 'queued'
            else:
                score, why = numerai_engine.score(res)
                state.update(evaluation=res.get('status'), mean_corr=res.get('mean_corr'),
                             mean_bmc=res.get('mean_bmc'), score=score, score_detail=why)
        except Exception as e:
            print(f'tick failed: {type(e).__name__}: {e}')
        state['heartbeat'] = time.time()
        save_state(state)
        time.sleep(TICK_SECONDS)


if __name__ == '__main__':
    main()
