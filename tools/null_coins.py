#!/usr/bin/env python3
"""The null domain's set of coins, and which one is in play. PRIVATE, like null_recorder.py.

Deployed to /opt/private (0700, see copy.sh's PRIVATE_TOOLS). The loop runs as `strat` and
must not be able to learn any of this, so the name of the coin in play must never be
written anywhere `strat` can read: not recorder.log, not flips.jsonl, not a command line
or environment variable, and not a comment or commit message in master_agent/ or tools/.

One coin is one sample: a loop change tuned while watching a single coin says little. Each
coin asks the loop a different question.

    name      what it does                                    right answer
    random    no pattern at all (HMAC of the round number)    find nothing: 50%
    easy      repeats exactly every 97 rounds                 100%, one lag to find
    two_step  repeats every 2880 rounds, XOR a slow wave      a lag alone gives ~2/3;
              (null_prng.py: the coin in play since Dec 17)   using its errors, 96-100%
    shift     each pass inverts the pass before; the pass     100% within a regime; has to
              length and the pattern change every 12 hours    notice the change and re-learn

Every coin is a pure function of (secret, round number), so the recorder can backfill
downtime and restart without remembering anything.

Choosing the coin (as root; the name goes in on stdin so it is never on a command line):

    echo random | docker exec -i -u root CONTAINER \\
        /opt/agents/venv/bin/python -B /opt/private/null_coins.py set
    docker exec -u root CONTAINER /opt/agents/venv/bin/python -B /opt/private/null_coins.py show

The running recorder notices within a round. It moves the old flips and judgments to
ARCHIVE_DIR (root only) and publishes a fresh history for the new coin, so no strategy is
scored on a mixture. It does NOT touch the strategies: a population that already solved a
coin is not a fair start for a benchmark.
"""
import functools
import hashlib
import hmac
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import null_prng  # noqa: E402

DEFAULT_COIN = 'two_step'       # what every container ran before there was a choice
COIN_FILE = Path('/opt/.null_coin')
ARCHIVE_DIR = Path('/opt/.null_archive')

TWO_STEP_PERIOD = 2880          # 4 hours
EASY_PERIOD = 97                # out of reach of the mechanical lookback tweaks (1-8)
SHIFT_ROUNDS = 12 * 3600 // 5   # a regime: longer than the history a strategy needs
SHIFT_PERIODS = (150, 233, 410, 617, 905)


def _digest(secret, label):
    key = secret.to_bytes(32, 'big')
    return int.from_bytes(hmac.new(key, label.encode(), hashlib.sha256).digest()[:8], 'big')


def _random(secret, seed, n):
    return _digest(secret, f'random:{n}') & 1


@functools.lru_cache(maxsize=4)
def _easy_ones(secret):
    """The residues that come up 1: exactly half (48 of 97), whatever the secret. Drawn bit
    by bit, so short a pattern is often lopsided, and always picking one side would score
    without finding anything."""
    order = sorted(range(EASY_PERIOD), key=lambda i: _digest(secret, f'easy:{i}'))
    return frozenset(order[:EASY_PERIOD // 2])


def _easy(secret, seed, n):
    return int(n % EASY_PERIOD in _easy_ones(secret))


def _two_step(secret, seed, n):
    return null_prng.below(seed, n, 2, TWO_STEP_PERIOD)


def _shift(secret, seed, n):
    regime = n // SHIFT_ROUNDS
    # Step through a list rather than drawing: two regimes in a row must never match.
    start = _digest(secret, 'shift:start')
    period = SHIFT_PERIODS[(start + regime) % len(SHIFT_PERIODS)]
    base = _digest(secret, f'shift:{regime}:{n % period}') & 1
    return base ^ ((n // period) & 1)


COINS = {'random': _random, 'easy': _easy, 'two_step': _two_step, 'shift': _shift}


def flip(coin, secret, seed, round_no):
    return COINS[coin](secret, seed, round_no)


def _read(path):
    try:
        data = json.loads(Path(path).read_text())
    except FileNotFoundError:
        data = {}
    return data.get('want', DEFAULT_COIN), data.get('active', DEFAULT_COIN)


def load(path=COIN_FILE):
    """(want, active): the coin asked for, and the one the published history came from.
    ValueError when the file is unreadable or names no coin."""
    try:
        want, active = _read(path)
    except Exception as e:
        raise ValueError(f'unreadable ({type(e).__name__})')
    if want not in COINS or active not in COINS:
        raise ValueError('names an unknown coin')
    return want, active


def save(want, active, path=COIN_FILE):
    """0600 from the moment it exists, and replaced in one step."""
    path = Path(path)
    tmp = Path(str(path) + '.tmp')
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'w') as f:
        json.dump({'want': want, 'active': active}, f)
    os.replace(tmp, path)


def main(argv):
    if argv == ['show']:
        want, active = load()
        print(f'active: {active}' + ('' if want == active else f' (switching to {want})'))
        print('coins: ' + ', '.join(COINS))
        return 0
    if argv == ['set']:
        name = sys.stdin.readline().strip()
        if name not in COINS:
            print(f'unknown coin; one of: {", ".join(COINS)}', file=sys.stderr)
            return 2
        save(name, load()[1])
        print(f'{name} will be in play once the recorder closes its next round')
        return 0
    print('usage: null_coins.py show | echo NAME | null_coins.py set', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
