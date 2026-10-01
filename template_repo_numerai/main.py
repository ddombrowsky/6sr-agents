#!/usr/bin/env python3
"""Numerai template strategy process: keeps state.json alive, nothing else -- yet.

The genome is model.py, not this file; read its docstring first. A numerai strategy does
not train itself on a timer. In NUMERAI.md Phase 1 this loop will hash model.py +
config.json and, when the hash changes, queue the genome with the evaluator daemon
(/opt/tools/numerai_engine.py), then sleep. Until that engine exists it only writes a
heartbeat, because monitor.py's smoke test requires a readable state.json.

Same structural rule as every template: the module top level holds only imports,
assignments, definitions, the docstring and the `__main__` guard.
"""
import json
import time
from pathlib import Path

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
    print(f"Agent {config.get('name', 'unnamed')} starting (numerai stub: no evaluator yet)")
    state = {'heartbeat': time.time()}
    while True:
        state['heartbeat'] = time.time()
        save_state(state)
        time.sleep(TICK_SECONDS)


if __name__ == '__main__':
    main()
