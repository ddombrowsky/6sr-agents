#!/usr/bin/env python3
"""The test domain: call a coin flip, round after round.

This exists to exercise the evolutionary loop end to end -- score, rank, cull, clone,
revise, gate, promote -- on a game that costs nothing, needs no network and resolves
every few seconds. It is also the proof that domain.py's contract carries a domain with
none of sdex's furniture: no price, no order book, no assets, no money. Select it with
DOMAIN=null; `./create.sh null` brings up a container for it.

THE GAME
========
Time is cut into rounds of ROUND_S seconds (round n covers [n*ROUND_S, (n+1)*ROUND_S) of
Unix time). /opt/private/null_recorder.py, the domain's one background job:

  * decides every round's flip, 0 or 1. HOW is known only to null_recorder.py, on purpose:
    nothing here, in the prompts or in the docs may describe it, because discovering it
    from the published flips is what a revision is being tested on;
  * when a round closes, judges every strategy's pick for it, THEN publishes the flip to
    FLIPS_PATH. Picks that arrive after their round closed never count.

A strategy picks by appending {"round", "pick"} to its activity log while the round is
open. It may read FLIPS_PATH freely; that is the only thing it can know about the coin.

The template ships `lookback` = 1 ("the coin repeats its last flip"), a starting point and
not a hint. Anything better is meant to come from a revision; mechanical mutation only
moves `lookback` by 1 at a time. That makes this a test of whether the loop finds, keeps
and spreads a good revision.

SCORING
=======
score_path() reads the recorder's judgment of a strategy's picks, never anything the
strategy wrote about itself: points = correct - wrong over the judged picks of the last
WINDOW_ROUNDS rounds (30 minutes). Blind guessing scores about 0, which is the null; a
strategy that is always right scores +WINDOW_ROUNDS. A rolling window rather than a
lifetime total, so score measures skill and not age.

The one way to "win" without playing is to read the secret. The loop cannot: it runs as an
unprivileged user (loop_user.py), and the secret and the recorder's code are readable only
to their owner and root. The revision prompt forbids it as well.
"""
import hashlib
import json
import os
import random
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import domain
import loop_user

NAME = 'null'
ROOT_JOBS = True        # the recorder holds the secret; see loop_user.py

# Overridable because this domain is used from a scratch directory by the self-test.
TEMPLATE_REPO = os.environ.get('NULL_TEMPLATE_REPO', 'file:///opt/template_repo_null')

STARTING_SCORE = 1000.0

# The game's constants. The template strategy and tools/null_recorder.py restate the
# first three and must agree with them.
ROUND_S = 5
NULL_DIR = Path(os.environ.get('NULL_DIR', '/opt/null'))
FLIPS_PATH = NULL_DIR / 'flips.jsonl'
JUDGED_DIR = NULL_DIR / 'judged'
SECRET_PATH = Path(os.environ.get('NULL_SECRET', '/opt/.null_secret'))
WINDOW_ROUNDS = 360
MAX_LOOKBACK = 4096

RECORDER_SCRIPT = Path('/opt/private/null_recorder.py')   # unreadable to the loop
RECORDER_PID_FILE = NULL_DIR / 'recorder.pid'
RECORDER_LOG = NULL_DIR / 'recorder.log'

# How fast this domain wants to be RUN. create.sh writes these into v/env.sh (see
# domain.py's group 8), so `./create.sh null` brings up a container whose monitor cycles
# every 2 minutes and whose emperor window is 5 minutes, instead of the image's 8h/12h.
#
# The point of this domain is to exercise the loop, and the loop's unit of progress is a
# cycle. Two minutes is comfortably longer than one cycle's own work (the
# SMOKE_TEST_SECONDS=120 smoke run is the slow part, and cycles that overrun simply
# arrive late -- monitor sleeps between cycles, it does not schedule them).
#
# EMPEROR_RUN_HOURS is a *window*, not a period: emperor.sh runs monitor.py for it, then
# asks it to stop and spends however long the self-revision step takes before the next
# window opens. It is deliberately more than one CYCLE_SLEEP: a window shorter than a
# cycle would stop monitor at its first sleep every time.
#
# IDLE_GRACE_S is monitor.py's, not this module's, and is scaled for the same reason
# RANK_GRACE_S below is. EMPEROR_LOG_RETENTION is here because emperor.sh prunes to a
# count of cycles, not a span of time: 288 is a day's worth at five minutes.
PACING = {
    'CYCLE_SLEEP': '120',
    'EMPEROR_RUN_HOURS': '5m',
    'IDLE_GRACE_S': '360',
    'EMPEROR_LOG_RETENTION': '288',
}

# Three of this domain's own cycles, the same three cycles monitor.py's old flat
# YOUNG_GRACE_S always meant (selftest_domain.py pins it that way). A winning newcomer
# needs a full scoring window (30 minutes) before its score shows everything it can do, so
# this is short: rank-culling before then culls partly on noise. Kept at three cycles
# anyway, because this domain exists to show the population turning over.
RANK_GRACE_S = 3 * 120

# monitor.py's historical flat default, preserved (selftest_domain.py pins every domain
# that predates the per-domain split to it). PACING overrides it to 360s via env.sh.
IDLE_GRACE_S = 3 * 3600

# No money exists in this domain, so there is no execution to suppress.
SMOKE_ENV = {}

OBSERVE_FAILURE_NOTE = 'Could not read the coin-flip log'

REPLAY_DAYS = 1
REPLAY_WINDOW = f'the last {WINDOW_ROUNDS} published flips'


@dataclass
class Observation:
    """Which round it is. There is no market to observe beyond the clock."""
    tick: int = 0


def current_round(now=None):
    return int((time.time() if now is None else now) // ROUND_S)


def observe():
    return Observation(tick=current_round())


def observe_population(obs, state):
    return obs


def encode_observation(obs):
    return json.dumps({'tick': obs.tick})


def decode_observation(text):
    if not text:
        return None
    try:
        return Observation(tick=int(json.loads(text)['tick']))
    except Exception:
        return None


def observation_line(obs):
    if obs is None:
        return 'No observation for this cycle.\n'
    return (f'Current round: {obs.tick} ({ROUND_S}s rounds). There is no price in this '
            f'domain; the published flips are in {FLIPS_PATH}.\n')


# ---------------------------------------------------------------------------- scoring

def _read_jsonl(path, limit=None):
    rows = []
    try:
        with open(path) as f:
            lines = f.readlines()
    except (FileNotFoundError, NotADirectoryError):
        return rows
    except Exception:
        return rows
    for line in lines[-limit:] if limit else lines:
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    return rows


def _strategy_name(strategy_path):
    try:
        name = json.load(open(Path(strategy_path) / 'config.json')).get('name')
        if isinstance(name, str) and name:
            return name
    except Exception:
        pass
    return Path(strategy_path).name


def judged_tally(name, now=None):
    """(correct, wrong) over this strategy's judged picks in the last WINDOW_ROUNDS
    closed rounds."""
    oldest = current_round(now) - WINDOW_ROUNDS
    correct = wrong = 0
    for row in _read_jsonl(JUDGED_DIR / f'{name}.jsonl', limit=WINDOW_ROUNDS + 16):
        try:
            if int(row['round']) < oldest:
                continue
        except Exception:
            continue
        if row.get('correct'):
            correct += 1
        else:
            wrong += 1
    return correct, wrong


def points(name, now=None):
    correct, wrong = judged_tally(name, now)
    return float(correct - wrong)


def table_cells(name, info):
    """The web UI's columns (domain.py group 9)."""
    correct, wrong = judged_tally(name)
    n = correct + wrong
    sig = signal(name, info.get('path'), None)
    return {'Right / wrong': f'{correct} / {wrong}',
            'Accuracy': f'{correct / n:.1%}' if n else '-',
            't (long run)': f'{sig[0]:+.1f}' if sig else '-'}


# ------------------------------------------------------------- signal (selection only)
#
# monitor.py's anti-signal channel (see ANTI_SIGNAL_T there): a strategy that is wrong
# far more often than chance knows as much about the coin as one that is right, and the
# loop must not cull it as the worst. score_path() stays the fitness; this is evidence.
#
# Measured over a longer window than the score: WINDOW_ROUNDS (360) is a 30-minute
# scoreboard whose noise (+/-19 points at 1 SD) is the same size as the gaps it ranks on.
# 2048 rounds is ~2.8h, enough that t = -4 is not luck.
SIGNAL_ROUNDS = 2048
SIGNAL_MIN_PICKS = 200
ANTI_SIGNAL_T = 4.0


SIGNAL_MAX_AGE_ROUNDS = 24 * 3600 // ROUND_S


def signal(name, strategy_path=None, obs=None):
    """(t, n): z of correct picks against the 50% a blind guess gets, over the strategy's
    last SIGNAL_ROUNDS judged picks. None below SIGNAL_MIN_PICKS of them, or when its
    newest pick is over a day old.

    Its LAST picks, not the last rounds: a strategy the cull already stopped keeps its
    evidence until monitor can act on it (a cycle with a local-model revision runs ~4h,
    longer than the window), instead of decaying to None while nobody was looking."""
    rows = []
    for row in _read_jsonl(JUDGED_DIR / f'{name}.jsonl', limit=SIGNAL_ROUNDS):
        try:
            rows.append((int(row['round']), bool(row.get('correct'))))
        except Exception:
            continue
    if not rows or rows[-1][0] < current_round() - SIGNAL_MAX_AGE_ROUNDS:
        return None
    n = len(rows)
    correct = sum(1 for _, c in rows if c)
    if n < SIGNAL_MIN_PICKS:
        return None
    return (correct - n / 2) / (n ** 0.5 / 2), n


def score(state_dict, obs):
    """Only ever called by tests (monitor scores through score_path). state.json is not
    evidence of anything here, so all it contributes is which strategy to look up."""
    name = state_dict.get('name') if isinstance(state_dict, dict) else None
    if not isinstance(name, str) or not name:
        return STARTING_SCORE, ['name']
    return STARTING_SCORE + points(name), []


def score_path(strategy_path, obs):
    """STARTING_SCORE + correct - wrong, from the recorder's judgments.

    None (monitor's "no state.json yet" path) until the strategy has written state.json,
    so a strategy started this cycle reads as cold-starting rather than as a zero.
    """
    if not (Path(strategy_path) / 'state.json').exists():
        return None
    return STARTING_SCORE + points(_strategy_name(strategy_path))


def activity_log_path(name):
    return domain.TRADES_DIR / f'{name}.log'


def activity(name):
    """(count, first_ts, last_ts) of picks, from the strategy's activity log -- the same
    one-JSON-per-line shape sdex uses, read by monitor's idle detection."""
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
                count += 1
                try:
                    ts = json.loads(line).get('timestamp', 0.0)
                except Exception:
                    continue
                if not first:
                    first = ts
                last = ts
    except Exception:
        pass
    return count, first, last


def config_signature(state_entry):
    """Two strategies are the same strategy if they run the same code with the same
    lookback. The code is part of it: a revision that rewrites decide() but leaves
    config.json alone is a different strategy, and deduping it against its parent would
    waste a revision slot."""
    path = Path(state_entry['path'])
    try:
        cfg = json.load(open(path / 'config.json'))
    except Exception:
        return None
    try:
        # Every .py, not just main.py: an inverted clone's main.py is the same shim for
        # every parent, and its decisions live in inverted_parent.py.
        h = hashlib.sha1()
        for p in sorted(path.glob('*.py')):
            h.update(p.name.encode() + b'\0' + p.read_bytes())
        code = h.hexdigest()[:12]
    except Exception:
        code = None
    return (cfg.get('lookback'), code)


# ----------------------------------------------------------------------------- replay

def replay(strategy_dir):
    """Score the config's lookback rule against the last WINDOW_ROUNDS published flips.

    This replays the TEMPLATE's rule with this config's `lookback`, not the strategy's
    own code -- a revision that rewrites decide() is not replayed here. It answers the
    loop's real question ("would this ever act?") honestly either way: the rule picks
    every round. None only when the config is unreadable.
    """
    try:
        cfg = json.load(open(Path(strategy_dir) / 'config.json'))
        lookback = int(cfg.get('lookback', 1))
    except Exception:
        return None
    flips = {}
    for row in _read_jsonl(FLIPS_PATH, limit=WINDOW_ROUNDS + MAX_LOOKBACK):
        try:
            flips[int(row['round'])] = int(row['flip'])
        except Exception:
            continue
    rounds = sorted(flips)[-WINDOW_ROUNDS:]
    scored = [r for r in rounds if r - lookback in flips]
    correct = sum(1 for r in scored if flips[r - lookback] == flips[r])
    wrong = len(scored) - correct
    # `trades` is WINDOW_ROUNDS whatever the history holds: the rule picks every round
    # (calling 1 when the round it looks back to is unknown). Counting only `scored`
    # would report a lookback longer than the published history as a strategy that never
    # acts, and monitor would throw it away.
    return {'trades': WINDOW_ROUNDS,
            'beats_null': correct > wrong,
            'null_pct': 50.0,
            'raw': {'lookback': lookback, 'rounds_scored': len(scored),
                    'correct': correct, 'wrong': wrong}}


# Runs in a child process, in the strategy's directory: it is code a model just wrote.
# decide() sees only rounds before the one it is calling, as it would have live.
_PICKS_SCRIPT = """
import json, sys
sys.path.insert(0, '.')
import main
config = json.load(open('config.json'))
rows = json.load(open(sys.argv[1]))
first = len(rows) - int(sys.argv[2])
flips, state, picks = {}, {'picks': 0, 'last_round': None}, []
for i, (n, flip) in enumerate(rows):
    if i >= first:
        try:
            pick = main.decide(n, flips, state, config)
        except Exception:
            pick = None
        picks.append(None if pick is None else int(bool(pick)))
        state['last_round'] = n
    flips[n] = flip
print('PICKS ' + json.dumps(picks))
"""
SAME_PICKS_ROUNDS = 2000
SAME_PICKS_WARMUP = 200     # every version gets this much history before its first pick
SAME_PICKS_TIMEOUT_S = 60


def _published_flips():
    """[(round, flip)] for every published round, oldest first."""
    rows = {}
    for row in _read_jsonl(FLIPS_PATH):
        try:
            rows[int(row['round'])] = int(row['flip'])
        except Exception:
            continue
    return sorted(rows.items())


def _replayed_picks(dirs, rows=None, limit=SAME_PICKS_ROUNDS, timeout=SAME_PICKS_TIMEOUT_S):
    """Yield, for each strategy directory, its picks over the last `limit` published rounds
    (all of them, after the warmup, if None), or None if it cannot be replayed. Yields
    nothing at all when there is too little history.

    The warmup matters: with only a few flips published, versions that agree everywhere
    else can differ on how they handle missing history.
    """
    rows = _published_flips() if rows is None else rows
    rounds = len(rows) - SAME_PICKS_WARMUP
    if limit is not None:
        rounds = min(limit, rounds)
    if rounds < SAME_PICKS_WARMUP:
        return
    with tempfile.TemporaryDirectory(prefix='samepicks_') as tmp:
        history = Path(tmp) / 'history.json'
        history.write_text(json.dumps(rows))
        for d in dirs:
            try:
                r = subprocess.run([sys.executable, '-B', '-c', _PICKS_SCRIPT, str(history),
                                    str(rounds)], cwd=str(d), env=loop_user.strategy_env(),
                                   capture_output=True, text=True, timeout=timeout)
                line = [x for x in r.stdout.splitlines() if x.startswith('PICKS ')][-1]
                picks = json.loads(line[6:])
            except Exception:
                picks = None
            yield picks if picks and any(p is not None for p in picks) else None


def same_decisions(old_dir, new_dir):
    """Do two versions pick the same in every replayed round? None if that cannot be told."""
    picks = list(_replayed_picks((old_dir, new_dir)))
    if len(picks) != 2 or None in picks:
        return None
    return picks[0] == picks[1]


# Below 1 so that a copy with a different tie-break is still a copy. Not lower: a rule that
# differs from an incumbent on 2% of rounds can be a real improvement on a good one.
DUPLICATE_SHARE = 0.99


def duplicate_of(new_dir, others):
    """(name, share) of the strategy in `others` ({name: dir}) that `new_dir` most nearly
    copies, if they agree on at least DUPLICATE_SHARE of rounds. None if there is none, or
    `new_dir` cannot be replayed. Rounds both skip are not agreement."""
    names = list(others)
    replayed = _replayed_picks([new_dir, *(others[n] for n in names)])
    new = next(replayed, None)
    if new is None:
        return None
    best = None
    for name, picks in zip(names, replayed):
        if picks is None:
            continue
        called = [(a, b) for a, b in zip(new, picks) if a is not None or b is not None]
        share = sum(a == b for a, b in called) / len(called)
        if share >= DUPLICATE_SHARE and (best is None or share > best[1]):
            best = (name, share)
    return best


# How much better a revised rule has to be. 3 and not 2, because the replay covers rounds the
# model searched, and the best of many worthless rules reaches 2 easily.
IMPROVEMENT_Z = 3.0
IMPROVEMENT_TIMEOUT_S = 240


def improvement(old_dir, new_dir):
    """(better, what was measured) for a revision, replayed against the version it started
    from over every published round. None if that cannot be told.

    Not a held-out test: a rule can still be fitted to this history, and only live rounds
    show that. It catches the commoner case, a rule reported on the part of the history that
    happened to suit it.
    """
    rows = _published_flips()
    picks = list(_replayed_picks((old_dir, new_dir), rows, None, IMPROVEMENT_TIMEOUT_S))
    if len(picks) != 2 or None in picks:
        return None
    flips = [flip for _, flip in rows][-len(picks[0]):]
    # +1 right, -1 wrong, 0 skipped, as the score counts them. With no skips z is
    # (w - l) / sqrt(w + l) over the rounds where exactly one of the two is right.
    old, new = ([0 if p is None else 1 if p == f else -1 for p, f in zip(ps, flips)]
                for ps in picks)
    diff = [b - a for a, b in zip(old, new)]
    spread = sum(d * d for d in diff) ** 0.5
    z = sum(diff) / spread if spread else 0.0
    return z >= IMPROVEMENT_Z, (f'z={z:+.1f} against the old rule over {len(flips)} rounds '
                                f'(net {sum(old):+d} -> {sum(new):+d}; '
                                f'needs z >= {IMPROVEMENT_Z:g})')


def importability(source_or_path):
    """No replay engine imports the genome here, so there is nothing to check."""
    return None


# ---------------------------------------------------------------------------- no money

def live_enabled():
    """(enabled, reason). Constant False: there is no money in this domain, so real
    execution is off and cannot be switched on."""
    return False, 'the null domain has no execution path, so nothing can ever be live'


def caps():
    return None


def can_execute_live(name):
    return False, 'the null domain has no execution path, so nothing can go live'


def promotion_sizing(name):
    return None


def prepare_live(name):
    return {}


def retire_live(old_name):
    return True, []


# ----------------------------------------------------------------------------- genome

def _lookback_ok(value):
    try:
        return 1 <= int(value) <= MAX_LOOKBACK and float(value) == int(value)
    except (TypeError, ValueError):
        return False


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
    if 'lookback' not in cfg:
        filled['lookback'] = 1
    if not filled:
        return False
    cfg.update(filled)
    json.dump(cfg, open(cfg_path, 'w'), indent=2)
    print(f'  filled missing config keys for {name}: '
          f'{", ".join(f"{k}={v!r}" for k, v in filled.items())}')
    return True


def sanitize_config(cfg_path, obs=None):
    """Nothing to re-verify: there are no third-party assets to be rugged."""
    return []


def repair_config(cfg_path, name, obs):
    try:
        cfg = json.load(open(cfg_path))
    except Exception:
        return []
    if not isinstance(cfg, dict):
        return []
    repairs = []
    if not _lookback_ok(cfg.get('lookback')):
        old = cfg.get('lookback')
        cfg['lookback'] = 1
        repairs.append(f'lookback {old!r} -> 1 (not an integer in [1, {MAX_LOOKBACK}])')
    if not repairs:
        return []
    json.dump(cfg, open(cfg_path, 'w'), indent=2)
    for line in repairs:
        print(f'  repaired config for {name}: {line}')
    return repairs


def config_is_sane(cfg, name, obs):
    if not isinstance(cfg.get('name'), str) or cfg['name'] != name:
        return False
    return _lookback_ok(cfg.get('lookback'))


def inject_experiments(cfg_path, obs):
    """No mechanical novelty channel. A mechanical jump that happened to land on a
    winning rule would make the test say nothing about the revision layer."""
    return False


def seed_config(cfg_path, name, obs):
    existing = {}
    if Path(cfg_path).exists():
        try:
            loaded = json.load(open(cfg_path))
            if isinstance(loaded, dict):
                existing = loaded
        except Exception:
            pass
    new_cfg = dict(existing)
    new_cfg.update({'name': name, 'lookback': random.randint(1, 8)})
    json.dump(new_cfg, open(cfg_path, 'w'), indent=2)


def tweak_config(parent_cfg_path, new_cfg_path, new_name):
    """Move `lookback` one step either way. Deliberately a small step: see the module
    docstring for why improvement is meant to come from revisions."""
    try:
        parent = json.load(open(parent_cfg_path))
    except Exception as e:
        print(f'  could not read parent config {parent_cfg_path}: {e}')
        return False
    if not isinstance(parent, dict) or not _lookback_ok(parent.get('lookback')):
        print(f'  parent config {parent_cfg_path} has no usable lookback')
        return False
    lookback = int(parent['lookback']) + random.choice((-1, 1))
    new_cfg = dict(parent)
    new_cfg.update({'name': new_name, 'lookback': min(MAX_LOOKBACK, max(1, lookback))})
    json.dump(new_cfg, open(new_cfg_path, 'w'), indent=2)
    return True


# ---------------------------------------------------------------------------- inversion

INVERTED_MODULE = 'inverted_parent'
INVERT_MARKER = '# 6sr-inversion-shim'

_INVERT_SHIM = '''#!/usr/bin/env python3
%(marker)s
"""Mechanical inversion of `%(parent)s`, written by the loop, not by a revision.

`%(parent)s` called the coin consistently WRONG (t = %(t)s over %(n)s judged picks).
Being wrong that reliably is as much information as being right, so this strategy runs
the parent's code unchanged -- it lives in %(module)s.py -- and submits the opposite of
every pick it makes. Revise freely: rewriting this file (or folding the parent's code
back in) is fine; the loop only wrote it as a starting point.
"""
import %(module)s as parent

_HOOK = None


def _flip(pick):
    return None if pick is None else 1 - int(bool(pick))


def _install():
    """Invert at the parent's submission point if it has one, else at its decision."""
    global _HOOK
    if callable(getattr(parent, 'log_pick', None)):
        inner = parent.log_pick

        def log_pick(agent_name, entry, *args, **kwargs):
            if isinstance(entry, dict) and 'pick' in entry:
                entry = dict(entry, pick=_flip(entry['pick']))
            return inner(agent_name, entry, *args, **kwargs)
        parent.log_pick = log_pick
        _HOOK = 'log_pick'
    elif callable(getattr(parent, 'decide', None)):
        inner = parent.decide

        def decide(*args, **kwargs):
            return _flip(inner(*args, **kwargs))
        parent.decide = decide
        _HOOK = 'decide'
    else:
        raise SystemExit('inversion shim: parent has neither log_pick nor decide')


def main():
    _install()
    print(f'inverting {%(module)r}.{_HOOK}')
    parent.main()


if __name__ == '__main__':
    main()
'''


def invert_strategy(strategy_dir, name, parent_name, t=None, n=None):
    """Turn a fresh clone of an anti-signal parent into its mirror image: every pick the
    parent would make, flipped. -> (ok, why). Works on the clone's own directory only.

    Inverting an inversion restores the original instead of stacking shims.
    Refuses (ok False) when the parent's main.py has neither log_pick() nor decide() at
    module level, since the shim has nowhere to hook; monitor then falls back to the
    ordinary tweak.
    """
    d = Path(strategy_dir)
    main_py, inner_py = d / 'main.py', d / f'{INVERTED_MODULE}.py'
    try:
        source = main_py.read_text()
    except Exception as e:
        return False, f'cannot read main.py ({e})'
    if INVERT_MARKER in source and inner_py.exists():
        main_py.write_text(inner_py.read_text())
        inner_py.unlink()
        return True, 'un-inverted an inversion: restored the original main.py'
    if inner_py.exists():
        return False, f'{inner_py.name} already exists'
    import ast
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        return False, f'main.py does not parse ({e})'
    defs = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    if 'main' not in defs or not defs & {'log_pick', 'decide'}:
        return False, 'main.py has no main() plus log_pick() or decide() to hook'
    inner_py.write_text(source)
    main_py.write_text(_INVERT_SHIM % {
        'marker': INVERT_MARKER, 'parent': parent_name, 'module': INVERTED_MODULE,
        't': 'unknown' if t is None else f'{t:+.1f}', 'n': 'unknown' if n is None else n})
    return True, f'main.py now flips every pick of {parent_name} (hooked in {INVERTED_MODULE}.py)'


def check_replayable(source, baseline_source, name):
    return None


def prepare_smoke_config(cfg, obs):
    return cfg


def check_smoke_state(raw, cfg, obs):
    """A strategy that made no picks in the whole smoke run would sit idle forever."""
    try:
        picks = int(raw.get('picks', 0))
    except (TypeError, ValueError, AttributeError):
        return False, 'main.py wrote a non-numeric picks count'
    if picks <= 0:
        return False, 'main.py made no picks during the smoke run'
    return True, f'{picks} picks'


def cleanup_scratch(scratch_name):
    activity_log_path(scratch_name).unlink(missing_ok=True)
    try:
        (JUDGED_DIR / f'{scratch_name}.jsonl').unlink(missing_ok=True)
    except OSError:
        pass


# -------------------------------------------------------------------------- reporting

def report_activity(performances, limit=None):
    rows = []
    for name, _score in performances[:limit]:
        correct, wrong = judged_tally(name)
        if correct or wrong:
            rows.append((name, correct, wrong))
    if not rows:
        return
    print(f'Judged picks over the last {WINDOW_ROUNDS} rounds:')
    for name, correct, wrong in rows:
        total = correct + wrong
        print(f'  {name}: {correct}/{total} correct ({100.0 * correct / total:.0f}%)')


def stuck_report(performances, state, obs):
    return None


def report_regime(obs):
    pass


def report_experiments():
    pass


def report_live(live_name):
    pass


# ------------------------------------------------------------------ the recorder daemon

def _strategy_python():
    """Same resolution strat_manager uses to start a strategy, imported at call time so
    this module stays importable outside the container."""
    from strat_manager import _strategy_python as resolve
    return resolve()


def _recorder_alive():
    """Pid file plus a check that the pid really is the recorder: a stale pid file that
    survived a container restart can name a live, unrelated process."""
    try:
        pid = int(RECORDER_PID_FILE.read_text().strip())
        cmdline = Path(f'/proc/{pid}/cmdline').read_bytes().decode('utf-8', 'replace')
    except Exception:
        return False
    return 'null_recorder' in cmdline


def ensure_background_jobs():
    """Start the recorder if it is not running, then report how fresh its output is.
    Idempotent; monitor calls it every cycle."""
    if not _recorder_alive():
        NULL_DIR.mkdir(parents=True, exist_ok=True)
        log = open(RECORDER_LOG, 'a')
        proc = subprocess.Popen(
            # -B: no bytecode, which would be a second copy of the private code.
            [_strategy_python(), '-B', '-u', str(RECORDER_SCRIPT), '--daemon',
             '--dir', str(NULL_DIR), '--trades', str(domain.TRADES_DIR),
             '--secret', str(SECRET_PATH)],
            stdout=log, stderr=subprocess.STDOUT,
            preexec_fn=os.setsid,       # survives a TERM to monitor's process group
        )
        RECORDER_PID_FILE.write_text(str(proc.pid))
        print(f'Started null_recorder (pid {proc.pid}) -> {RECORDER_LOG}')
        return
    rows = _read_jsonl(FLIPS_PATH, limit=1)
    if not rows:
        print('null_recorder is running but has published no flips yet')
        return
    age = time.time() - float(rows[-1].get('ts', 0))
    print(f'null_recorder: last flip is round {rows[-1].get("round")}, {age:.0f}s ago')
    if age > ROUND_S * 6:
        print(f'WARNING: the coin-flip log is {age:.0f}s stale. Check {RECORDER_LOG}')


def background_jobs_alive():
    return _recorder_alive()


def prompt_facts():
    return {
        'starting_score': STARTING_SCORE,
        'round_seconds': ROUND_S,
        'improvement_z': IMPROVEMENT_Z,
        'window_rounds': WINDOW_ROUNDS,
        'flips_path': str(FLIPS_PATH),
        'max_lookback': MAX_LOOKBACK,
        'null_baseline': ('picking blindly, which gets about half the rounds right and '
                          'so scores about the starting value'),
    }
