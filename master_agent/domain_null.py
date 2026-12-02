#!/usr/bin/env python3
"""The test domain: call a coin flip whose sequence secretly repeats every 256 rounds.

This exists to exercise the evolutionary loop end to end -- score, rank, cull, clone,
revise, gate, promote -- on a game that costs nothing, needs no network and resolves
every few seconds. It is also the proof that domain.py's contract carries a domain with
none of sdex's furniture: no price, no order book, no assets, no money. Select it with
DOMAIN=null; `./create.sh null` brings up a container for it.

THE GAME
========
Time is cut into rounds of ROUND_S seconds (round n covers [n*ROUND_S, (n+1)*ROUND_S) of
Unix time). /opt/tools/null_recorder.py, the domain's one background job:

  * draws a 256-bit secret from the OS random source on its first run and keeps it at
    SECRET_PATH (never a fixed seed);
  * makes round n's flip bit (n mod 256) of that secret -- so the flips look random but
    repeat exactly every 256 rounds;
  * when a round closes, judges every strategy's pick for it, THEN publishes the flip to
    FLIPS_PATH. Picks that arrive after their round closed never count.

A strategy picks by appending {"round", "pick"} to its activity log while the round is
open. It may read FLIPS_PATH freely; that is the only thing it can know about the coin.

What the loop should find: a strategy that calls round n the same as round n - 256 is
right every time once one full period has been published, while any rule that ignores
the period gets about half right. The template ships `lookback` = 1 ("the coin repeats
its last flip"), which is a coin flip itself. The jump to 256 is meant to come from a
revision; mechanical mutation moves `lookback` by 1 at a time and will not get there on
its own in any reasonable time. That makes this a test of whether the loop finds, keeps
and spreads a good revision.

SCORING
=======
score_path() reads the recorder's judgment of a strategy's picks, never anything the
strategy wrote about itself: points = correct - wrong over the judged picks of the last
WINDOW_ROUNDS rounds (30 minutes). Blind guessing scores about 0, which is the null; a
strategy that has learned the period scores up to +WINDOW_ROUNDS. A rolling window rather
than a lifetime total, so score measures skill and not age. The window is deliberately
NOT the period: the revision prompt states the window, and stating 256 there would hand
over the answer.

The one way to "win" without playing is to read the secret. The file is mode 0600 but
strategies run as root, so the revision prompt's rule is what forbids it. Nothing in the
genome may open SECRET_PATH.
"""
import hashlib
import json
import os
import random
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import domain

NAME = 'null'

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
PERIOD = 256
WINDOW_ROUNDS = 360
MAX_LOOKBACK = 4096

RECORDER_SCRIPT = Path('/opt/tools/null_recorder.py')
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
# needs a full period of history (~21 minutes) and then a full scoring window (30 minutes)
# before its score shows everything it can do, so this is short: rank-culling inside the first period culls on noise. Kept at
# three cycles anyway, because this domain exists to show the population turning over.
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
        code = hashlib.sha1((path / 'main.py').read_bytes()).hexdigest()[:12]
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
    # would report a lookback longer than the published history -- the winning rule,
    # early in a run -- as a strategy that never acts, and monitor would throw it away.
    return {'trades': WINDOW_ROUNDS,
            'beats_null': correct > wrong,
            'null_pct': 50.0,
            'raw': {'lookback': lookback, 'rounds_scored': len(scored),
                    'correct': correct, 'wrong': wrong}}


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
    """No mechanical novelty channel. The interesting move in this game is a structural
    one (noticing the period), and a mechanical jump that happened to land on it would
    make the test say nothing about the revision layer."""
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
    docstring for why mutation alone should not be able to find the period."""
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
        os.kill(pid, 0)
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
            [_strategy_python(), '-u', str(RECORDER_SCRIPT), '--daemon',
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
        'window_rounds': WINDOW_ROUNDS,
        'flips_path': str(FLIPS_PATH),
        'max_lookback': MAX_LOOKBACK,
        'null_baseline': ('picking blindly, which gets about half the rounds right and '
                          'so scores about the starting value'),
    }
