#!/usr/bin/env python3
"""The DraftKings NFL Classic domain: salary-cap fantasy lineups, scored by percentile in
the contest field. No money, no login, no entry -- the operator enters picks by hand.

See DKNFL.md for the plan and the measurements. Shape follows domain_draftkings.py:
real external state on its own clock, outcomes that arrive days later in a separate
process, paper-only throughout.

THE GAME
========
Every NFL Classic slate DraftKings runs (a draft group: one player pool, one salary per
player, one lock time -- Thursday, the Sunday main, the all-week Wed-Mon, ...) gets one
lineup from every live strategy. A lineup is nine players under the $50,000 cap: QB, two
RB, three WR, TE, FLEX (RB/WR/TE) and DST.

  tools/dknfl_data.py      the keyless read layer (DraftKings lobby + salary CSV, ESPN
                           schedule, lines and box scores, RotoGuru history)
  tools/dknfl_book.py      a supervised daemon that snapshots each slate's pool before
                           it locks (DraftKings blanks salaries at lock), and the ledger:
                           submit_lineup() validates and records a strategy's lineup in
                           its own /opt/trades/<name>.log, once per slate, inside the
                           domain's build window
  tools/dknfl_settle.py    a second daemon: computes every player's DraftKings points
                           from ESPN box scores, the slate's hindsight-optimal lineup, and
                           ingests standings CSVs the operator drops in /opt/dknfl/standings
  tools/dknfl_backtest.py  the offline replay over RotoGuru's 2020-2021 weeks
  master_agent/dknfl_picks.py  what the operator runs to read the picks

THE SCORE IS PERCENTILE IN THE FIELD
====================================
Each scored slate gives a lineup a percentile in [0, 1]: the fraction of the real field
it beat, when the operator has supplied that contest's standings CSV, and otherwise a
modeled percentile from its points as a fraction of the slate's hindsight-optimal score
(dknfl_book.percentile). 0.5 is a typical entry -- the null. The score is the
recency-weighted mean percentile, shrunk toward 0.5 for a short record:

    score = STARTING_SCORE + SCORE_SCALE * (shrunk_mean_pct - 0.5)

so a strategy that beats 70% of the field on a well-evidenced record scores ~1200.

The real field can only be seen by an entrant (DraftKings puts standings behind a
login), so on the slates the operator enters, every strategy's lineup -- entered or not
-- is ranked against the real field, and the rest are ranked against the model, which
is refit from every standings file seen.

FEEDBACK IS SLOW, AND THE GRACE PERIODS SAY SO
==============================================
There are two or three Classic slates a week and each is scored only when its last game
ends -- days, not minutes. See RANK_GRACE_S and IDLE_GRACE_S. domain.py criterion 5
("enough independent bets per hour that ranking isn't noise") is failed outright by any
weekly sport; the replay set (30 real weeks) is what lets the loop judge a revision
before a season of live slates has accumulated.

STILL NO MONEY, BY CONSTRUCTION
===============================
caps() is None and can_execute_live() is a constant False. There is no entry path, no
account and no credentials anywhere in this domain. Entering a contest is the
operator's own act, by hand, in DraftKings' app.

Select it with DOMAIN=dknfl.
"""
import json
import os
import random
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import domain

NAME = 'dknfl'

TEMPLATE_REPO = os.environ.get('DKNFL_TEMPLATE_REPO', 'file:///opt/template_repo_dknfl')

STARTING_SCORE = 1000.0
SCORE_SCALE = 1000.0
NULL_PCT = 0.5

# Denominated in SCORED SLATES (effective slates, once recency-weighted). Two is small on
# purpose: there are only a couple of slates a week, and a prior of ten would keep every
# strategy pinned near STARTING_SCORE for a month. It is still enough that one lucky
# 95th-percentile Thursday does not outrank three steady weeks.
CONFIDENCE_PRIOR_N = 2.0

# Each scored slate's weight halves every EDGE_HALF_LIFE_S from its lock. Four weeks:
# NFL usage and roles shift over a season, and a strategy should be ranked on what its
# current genome is building now, but a half-life shorter than a few slates would rank
# on the last one alone.
EDGE_HALF_LIFE_S = 28 * 86400

# A strategy spawned on a Tuesday builds its first lineup Thursday morning and is not
# scored until that slate's last game ends Thursday night; one spawned Friday waits for
# Sunday's main slate, scored Sunday night, or the all-week slate, scored Monday night.
# Eight days covers a full week's slates with a day to spare, so a newcomer is never
# culled on STARTING_SCORE before its first result.
RANK_GRACE_S = 8 * 86400

# "Never built a lineup" only means something once a strategy has been offered a build
# window. The longest gap between Classic build windows in a regular-season week is
# Monday night to Wednesday/Thursday morning, about three days; five covers it and a
# late-posted slate. Shorter than this would void RANK_GRACE_S (monitor's rank-cull
# exemption skips idle strategies -- see domain.py).
IDLE_GRACE_S = 5 * 86400

SMOKE_ENV = {}

OBSERVE_FAILURE_NOTE = 'Could not reach the DraftKings lobby'

REPLAY_WINDOW = ('30 real DraftKings weeks (RotoGuru salaries and points, 2020-2021 '
                 'weeks 3-17)')
REPLAY_DAYS = 30

TRADES_DIR = domain.TRADES_DIR

# The genome's knobs and their hard bounds. The template's decide() reads all of them; a
# revision may ignore any, but must leave them in range or repair_config puts them back.
#   name: (default, low, high, kind)
KNOBS = {
    'w_avg': (0.6, 0.0, 1.0, float),
    'recent_n': (3, 1, 8, int),
    'vegas_weight': (1.0, 0.0, 3.0, float),
    'upside': (0.5, 0.0, 3.0, float),
    'noise': (0.05, 0.0, 0.5, float),
    'q_penalty': (0.85, 0.0, 1.0, float),
    'qb_stack': (1, 0, 3, int),
    'bringback': (0, 0, 2, int),
    'max_per_team': (4, 2, 8, int),
    'min_salary': (48000, 40000, 50000, int),
}
BOOL_KNOBS = {'avoid_dst_vs_offense': True}
DEFAULTS = {**{k: v[0] for k, v in KNOBS.items()}, **BOOL_KNOBS}


def _strategy_python():
    from strat_manager import _strategy_python as resolve
    return resolve()


@dataclass
class Observation:
    """When the lobby was read, and what the schedule looks like -- live proof of
    reachability plus the size of the opportunity."""
    ts: float = 0.0
    open_slates: int = 0
    building: int = 0
    next_label: str = ''
    next_lock_ts: float = 0.0


def _tool(module_name):
    try:
        if '/opt/tools' not in sys.path:
            sys.path.append('/opt/tools')
        return __import__(module_name)
    except Exception as e:
        print(f'{module_name} unavailable ({e})')
        return None


def _data():
    return _tool('dknfl_data')


def _book():
    return _tool('dknfl_book')


def _backtest():
    return _tool('dknfl_backtest')


# --------------------------------------------------------------------------------------
# Criterion 1
# --------------------------------------------------------------------------------------

def observe():
    """A direct lobby read. None means DraftKings could not be reached; a lobby with no
    NFL Classic slate (the offseason) is a real Observation with open_slates == 0, and
    the loop scores, ranks and culls normally on it."""
    data = _data()
    if data is None:
        return None
    try:
        slates = [s for s in data.classic_slates(data.lobby()) if s['lock_ts'] > time.time()]
    except Exception as e:
        print(f'  lobby read failed ({e})')
        return None
    book = _book()
    building = 0
    if book is not None:
        try:
            building = sum(1 for s in book.open_slates() if book.in_build_window(s))
        except Exception:
            building = 0
    nxt = slates[0] if slates else {}
    return Observation(ts=time.time(), open_slates=len(slates), building=building,
                       next_label=nxt.get('label', ''),
                       next_lock_ts=float(nxt.get('lock_ts') or 0.0))


def observe_population(obs, state):
    return obs


def encode_observation(obs):
    return json.dumps(obs.__dict__)


def decode_observation(text):
    if not text:
        return None
    try:
        d = json.loads(text)
        return Observation(ts=float(d['ts']), open_slates=int(d['open_slates']),
                           building=int(d.get('building', 0)),
                           next_label=str(d.get('next_label', '')),
                           next_lock_ts=float(d.get('next_lock_ts', 0.0)))
    except Exception:
        return None


def _when(ts):
    return time.strftime('%a %m-%d %H:%M UTC', time.gmtime(ts)) if ts else '?'


def observation_line(obs):
    if obs is None:
        return 'No observation this cycle (the DraftKings lobby was unreachable).\n'
    if not obs.open_slates:
        return 'DraftKings lobby reachable: NO NFL Classic slate is open (offseason?).\n'
    building = (f'; {obs.building} in its build window right now' if obs.building else '')
    return (f'DraftKings lobby reachable: {obs.open_slates} NFL Classic slate(s) open, '
            f'next "{obs.next_label}" locks {_when(obs.next_lock_ts)}{building}.\n')


def _shrunk(count, mean_pct):
    if mean_pct is None:
        return NULL_PCT
    return (count * mean_pct + CONFIDENCE_PRIOR_N * NULL_PCT) / (CONFIDENCE_PRIOR_N + count)


def score(state_dict, obs):
    """STARTING_SCORE: score_path() is the judge. main.py copies its record into
    state.json, but that is a number the strategy wrote about itself."""
    return STARTING_SCORE, []


def score_path(strategy_path, obs):
    """Recency-weighted, shrunk mean field percentile from the ledger and dknfl_settle's
    results. None if the ledger cannot be read; STARTING_SCORE if nothing is scored yet
    (no evidence is not bad evidence)."""
    book = _book()
    if book is None:
        return None
    name = Path(strategy_path).name
    try:
        count, mean_pct = book.decayed_percentile(name, EDGE_HALF_LIFE_S)
    except Exception as e:
        print(f'  could not read the ledger for {name} ({e})')
        return None
    if mean_pct is None:
        return STARTING_SCORE
    return STARTING_SCORE + SCORE_SCALE * (_shrunk(count, mean_pct) - NULL_PCT)


def activity_log_path(name):
    return TRADES_DIR / f'{name}.log'


def activity(name):
    """(count, first_ts, last_ts) of lineups SUBMITTED, scored or not."""
    path = activity_log_path(name)
    count, first, last = 0, 0.0, 0.0
    if not path.exists():
        return 0, 0.0, 0.0
    try:
        with path.open() as f:
            for line in f:
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                if row.get('type') != 'lineup':
                    continue
                count += 1
                ts = float(row.get('timestamp') or 0.0)
                first = first or ts
                last = ts
    except Exception:
        pass
    return count, first, last


def config_signature(state_entry):
    try:
        cfg = json.load(open(Path(state_entry['path']) / 'config.json'))
    except Exception:
        return None
    return tuple(cfg.get(k) for k in sorted(DEFAULTS))


# --------------------------------------------------------------------------------------
# Criterion 2
# --------------------------------------------------------------------------------------

def replay(strategy_dir):
    bt = _backtest()
    if bt is None:
        return None
    try:
        result = bt.replay(str(strategy_dir))
    except Exception as e:
        print(f'  dknfl replay unavailable ({e}); not gating on it')
        return None
    if result.get('error') and not result.get('trades'):
        if result.get('decide_source') is None:
            print(f'  dknfl replay unavailable ({result["error"]}); not gating on it')
            return None
    return {'trades': int(result.get('trades', 0)), 'beats_null': result.get('beats_null'),
            'null_pct': result.get('null_pct'), 'raw': result}


def importability(source_or_path):
    bt = _backtest()
    if bt is None:
        return None
    try:
        return bt.importability_report(source_or_path)
    except Exception as e:
        print(f'importability check unavailable ({e}); not gating on it')
        return None


# --------------------------------------------------------------------------------------
# Criterion 4: no money here at all
# --------------------------------------------------------------------------------------

_NO_MONEY = ('the dknfl domain is paper-only: it builds lineups, and the operator enters '
             'contests by hand -- there is no entry path, account or credential here')


def live_enabled():
    return False, _NO_MONEY


def caps():
    return None


def can_execute_live(name):
    return False, _NO_MONEY


def promotion_sizing(name):
    return None


def prepare_live(name):
    return {}


def retire_live(old_name):
    return True, []


# --------------------------------------------------------------------------------------
# Criterion 6
# --------------------------------------------------------------------------------------

def _load(cfg_path):
    try:
        cfg = json.load(open(cfg_path))
    except Exception:
        return None
    return cfg if isinstance(cfg, dict) else None


def _save(cfg_path, cfg):
    json.dump(cfg, open(cfg_path, 'w'), indent=2)


def normalize_config(cfg_path, name):
    cfg = _load(cfg_path)
    if cfg is None:
        return False
    filled = {}
    if 'name' not in cfg:
        filled['name'] = name
    for key, default in DEFAULTS.items():
        if key not in cfg:
            filled[key] = default
    if not filled:
        return False
    cfg.update(filled)
    _save(cfg_path, cfg)
    print(f'  filled missing config keys for {name}: '
          f'{", ".join(f"{k}={v!r}" for k, v in filled.items())}')
    return True


def sanitize_config(cfg_path, obs=None):
    """Remove `force_slate`: a smoke-test-only override of the shared build window."""
    cfg = _load(cfg_path)
    if cfg is None or 'force_slate' not in cfg:
        return []
    cfg.pop('force_slate')
    _save(cfg_path, cfg)
    line = 'force_slate (a smoke-test-only override; the build window is shared)'
    print(f'  removed from config: {line}')
    return [line]


def _coerce(key, value):
    default, low, high, kind = KNOBS[key]
    if isinstance(value, bool):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if kind is int:
        if v != int(v):
            return None
        v = int(v)
    return v if low <= v <= high else None


def _feasible_team_cap(cfg):
    """A QB stacked with qb_stack receivers needs qb_stack + 1 slots on one team."""
    try:
        return int(cfg.get('max_per_team', 4)) >= int(cfg.get('qb_stack', 0)) + 1
    except (TypeError, ValueError):
        return False


def repair_config(cfg_path, name, obs):
    cfg = _load(cfg_path)
    if cfg is None:
        return []
    repairs = []
    for key, (default, low, high, kind) in KNOBS.items():
        if _coerce(key, cfg.get(key)) is None:
            old = cfg.get(key)
            try:
                if isinstance(old, bool):
                    raise TypeError
                clamped = min(high, max(low, float(old)))
                fixed = int(round(clamped)) if kind is int else round(clamped, 4)
            except (TypeError, ValueError):
                fixed = default
            cfg[key] = fixed
            repairs.append(f'{key} {old!r} -> {fixed!r} (outside [{low}, {high}] or not '
                           f'a{"n integer" if kind is int else " number"})')
    for key, default in BOOL_KNOBS.items():
        if not isinstance(cfg.get(key), bool):
            old = cfg.get(key)
            cfg[key] = default
            repairs.append(f'{key} {old!r} -> {default!r} (not a boolean)')
    if not _feasible_team_cap(cfg):
        old = cfg['max_per_team']
        cfg['max_per_team'] = int(cfg['qb_stack']) + 1
        repairs.append(f'max_per_team {old} -> {cfg["max_per_team"]} (a {cfg["qb_stack"]}-'
                       f'receiver stack needs that many slots on the QB\'s team)')
    if not repairs:
        return []
    _save(cfg_path, cfg)
    for line in repairs:
        print(f'  repaired config for {name}: {line}')
    return repairs


def config_is_sane(cfg, name, obs):
    if not isinstance(cfg.get('name'), str) or cfg['name'] != name:
        return False
    for key in KNOBS:
        if _coerce(key, cfg.get(key)) is None:
            return False
    for key in BOOL_KNOBS:
        if not isinstance(cfg.get(key), bool):
            return False
    return _feasible_team_cap(cfg)


def _draw(key):
    default, low, high, kind = KNOBS[key]
    if kind is int:
        return random.randint(int(low), int(high))
    return round(random.uniform(low, high), 4)


# The structural knobs: the ones that change WHAT kind of lineup gets built, rather than
# how a projection is weighted. inject_experiments moves one of these.
STRUCTURAL = ('qb_stack', 'bringback', 'max_per_team', 'upside', 'avoid_dst_vs_offense',
              'vegas_weight')


def inject_experiments(cfg_path, obs):
    """A coin flip at changing one structural knob to a fresh value: a different theory
    of what wins a tournament (stack harder, bring it back, chase ceiling, fade the
    Vegas line), as opposed to tweak_config's jitter of the current one."""
    if random.random() >= 0.5:
        return False
    cfg = _load(cfg_path)
    if cfg is None:
        return False
    key = random.choice(STRUCTURAL)
    old = cfg.get(key)
    if key == 'avoid_dst_vs_offense':
        cfg[key] = not bool(old)
    else:
        for _ in range(5):
            cfg[key] = _draw(key)
            if cfg[key] != old:
                break
    if not _feasible_team_cap(cfg):
        cfg['max_per_team'] = int(cfg['qb_stack']) + 1
    _save(cfg_path, cfg)
    print(f'  experiment: {key} {old!r} -> {cfg[key]!r}')
    return True


def seed_config(cfg_path, name, obs):
    """A genome from nothing. Every knob drawn inside its bounds, biased toward values
    that build tournament lineups (some stacking, some upside, a near-full cap)."""
    existing = _load(cfg_path) or {}
    cfg = dict(existing)
    cfg['name'] = name
    cfg.update({
        'w_avg': round(random.uniform(0.3, 0.9), 4),
        'recent_n': random.randint(2, 5),
        'vegas_weight': round(random.uniform(0.3, 1.8), 4),
        'upside': round(random.uniform(0.0, 1.5), 4),
        'noise': round(random.uniform(0.0, 0.15), 4),
        'q_penalty': round(random.uniform(0.6, 1.0), 4),
        'qb_stack': random.choice((0, 1, 1, 2, 2, 3)),
        'bringback': random.choice((0, 0, 1)),
        'max_per_team': random.randint(3, 5),
        'min_salary': random.choice((46000, 47500, 48500, 49000, 49500)),
        'avoid_dst_vs_offense': random.random() < 0.8,
    })
    if not _feasible_team_cap(cfg):
        cfg['max_per_team'] = int(cfg['qb_stack']) + 1
    cfg.pop('force_slate', None)
    _save(cfg_path, cfg)


def tweak_config(parent_cfg_path, new_cfg_path, new_name):
    """Jitter every continuous knob by up to 10% and nudge one integer knob by one step.
    Structural novelty is inject_experiments' job, kept separate so a lineage shows which
    kind of change it went through."""
    parent = _load(parent_cfg_path)
    if parent is None:
        print(f'  could not read parent config {parent_cfg_path}')
        return False
    cfg = dict(parent)
    cfg['name'] = new_name
    for key, (default, low, high, kind) in KNOBS.items():
        v = _coerce(key, parent.get(key))
        if v is None:
            v = default
        if kind is float:
            v = v * random.uniform(0.9, 1.1) + random.uniform(-0.01, 0.01)
            cfg[key] = round(min(high, max(low, v)), 4)
        else:
            cfg[key] = int(v)
    key = random.choice(('recent_n', 'qb_stack', 'bringback', 'max_per_team', 'min_salary'))
    default, low, high, kind = KNOBS[key]
    step = 500 if key == 'min_salary' else 1
    cfg[key] = int(min(high, max(low, cfg[key] + random.choice((-step, step)))))
    for key, default in BOOL_KNOBS.items():
        if not isinstance(cfg.get(key), bool):
            cfg[key] = default
    if not _feasible_team_cap(cfg):
        cfg['max_per_team'] = int(cfg['qb_stack']) + 1
    cfg.pop('force_slate', None)
    _save(new_cfg_path, cfg)
    return True


def check_replayable(source, baseline_source, name):
    verdict = importability(source)
    if verdict is None or verdict[0]:
        return None
    why = verdict[1]
    baseline_ok = None
    if baseline_source is not None:
        baseline_verdict = importability(baseline_source)
        baseline_ok = baseline_verdict[0] if baseline_verdict else None
    if baseline_ok:
        return False, (f'dknfl_backtest cannot import decide() from main.py ({why}), so '
                       f'the replay would score the chalk fallback rather than this code '
                       f'-- and the main.py it replaces was importable')
    print(f'NOTE: {name} is backtest-blind ({why}); the main.py it replaces was too')
    return None


def prepare_smoke_config(cfg, obs):
    """Let a 120-second smoke run build for the soonest open slate now, rather than
    waiting days for a build window. sanitize_config strips it from any live config."""
    cfg = dict(cfg)
    cfg['force_slate'] = True
    return cfg


def check_smoke_state(raw, cfg, obs):
    """Proof the tick loop ran. A lineup is NOT required: between Monday night and the
    next slate's snapshot there may be nothing open to build for, and an offseason has
    none at all."""
    try:
        last_tick = float(raw.get('last_tick', 0) or 0)
    except (TypeError, ValueError):
        return False, 'main.py wrote a non-numeric last_tick'
    if last_tick <= 0:
        return False, 'main.py ran but never completed a tick'
    try:
        built = int(raw.get('lineups_built', 0) or 0)
    except (TypeError, ValueError):
        return False, 'main.py wrote a non-numeric lineups_built'
    return True, f'{built} lineup(s) built, {raw.get("scored_slates", 0)} slate(s) scored'


def cleanup_scratch(scratch_name):
    activity_log_path(scratch_name).unlink(missing_ok=True)


# --------------------------------------------------------------------------------------
# Criterion 5's instruments and the two daemons behind them
# --------------------------------------------------------------------------------------

BOOK_SCRIPT = Path('/opt/tools/dknfl_book.py')
SETTLE_SCRIPT = Path('/opt/tools/dknfl_settle.py')
BOOK_INTERVAL = 600
SETTLE_INTERVAL = 900
BOOK_PID_FILE = TRADES_DIR / '.dknfl_book.pid'
SETTLE_PID_FILE = TRADES_DIR / '.dknfl_settle.pid'
BOOK_LOG = TRADES_DIR / 'dknfl_book.log'
SETTLE_LOG = TRADES_DIR / 'dknfl_settle.log'


def _pid_alive(pid_file, fragment):
    try:
        pid = int(pid_file.read_text().strip())
        os.kill(pid, 0)
        cmdline = Path(f'/proc/{pid}/cmdline').read_bytes().decode('utf-8', 'replace')
    except Exception:
        return False
    return fragment in cmdline


def background_jobs_alive():
    """Both must be up: without the book no slate is snapshotted and nobody can build;
    without the settler nothing is ever scored and the population sits at
    STARTING_SCORE looking busy."""
    return (_pid_alive(BOOK_PID_FILE, 'dknfl_book')
            and _pid_alive(SETTLE_PID_FILE, 'dknfl_settle'))


def _spawn(script, pid_file, log_file, interval):
    TRADES_DIR.mkdir(parents=True, exist_ok=True)
    log = open(log_file, 'a')
    proc = subprocess.Popen(
        [_strategy_python(), '-u', str(script), '--daemon', '--interval', str(interval)],
        stdout=log, stderr=subprocess.STDOUT, cwd=str(script.parent),
        preexec_fn=os.setsid)
    pid_file.write_text(str(proc.pid))
    return proc.pid


def ensure_background_jobs():
    if not _pid_alive(BOOK_PID_FILE, 'dknfl_book'):
        pid = _spawn(BOOK_SCRIPT, BOOK_PID_FILE, BOOK_LOG, BOOK_INTERVAL)
        print(f'Started dknfl_book (pid {pid}, every {BOOK_INTERVAL}s) -> {BOOK_LOG}')
    if not _pid_alive(SETTLE_PID_FILE, 'dknfl_settle'):
        pid = _spawn(SETTLE_SCRIPT, SETTLE_PID_FILE, SETTLE_LOG, SETTLE_INTERVAL)
        print(f'Started dknfl_settle (pid {pid}, every {SETTLE_INTERVAL}s) -> {SETTLE_LOG}')
    book = _book()
    if book is None:
        return
    try:
        slates = book.list_slates()
    except Exception as e:
        print(f'could not read slate snapshots ({e})')
        return
    fresh = [s for s in slates if s.get('updated_ts') and time.time() < s['lock_ts']]
    if fresh:
        age = round(time.time() - max(s['updated_ts'] for s in fresh))
        print(f'DraftKings NFL: {len(fresh)} open slate snapshot(s), newest {age}s old')
        if age > BOOK_INTERVAL * 5:
            print(f'WARNING: slate snapshots are {age}s stale. Check {BOOK_LOG}')


def report_activity(performances, limit=None):
    book = _book()
    if book is None:
        return
    lines = []
    for name, _score in performances[:limit]:
        try:
            done = book.scored(name)
            waiting = book.pending(name)
        except Exception:
            continue
        if not done and not waiting:
            continue
        if done:
            last = done[-1]
            mean = sum(r['pct'] for r in done) / len(done)
            lines.append(f'  {name}: {len(done)} slate(s) scored, mean pct {mean:.1%}, '
                         f'last {last["label"]} {last["points"]:.1f} pts = '
                         f'{last["pct"]:.1%} ({last["source"]}); {len(waiting)} pending')
        else:
            lines.append(f'  {name}: {len(waiting)} lineup(s) pending, none scored yet')
    if lines:
        print('DraftKings NFL lineups (percentile in the field; 50% is a typical entry):')
        for line in lines:
            print(line)


def report_experiments():
    """How the population's structural knobs are spread: whether it is still exploring
    different theories of a tournament lineup or has collapsed onto one."""
    try:
        state = json.loads(domain.STATE_FILE.read_text())
    except Exception:
        return
    counts = {k: {} for k in STRUCTURAL}
    for entry in (state or {}).values():
        if not isinstance(entry, dict) or entry.get('status') != 'running':
            continue
        cfg = _load(Path(entry.get('path', '')) / 'config.json') or {}
        for k in STRUCTURAL:
            v = cfg.get(k)
            if isinstance(v, float):
                v = round(v, 1)
            counts[k][repr(v)] = counts[k].get(repr(v), 0) + 1
    if not any(counts.values()):
        return
    print('Structural knobs across running strategies:')
    for k, c in counts.items():
        print(f'  {k}: ' + ', '.join(f'{v} x{n}' for v, n in sorted(c.items())))


def stuck_report(performances, state, obs):
    """A slate is in its build window and no running strategy has built for it."""
    if obs is None or not getattr(obs, 'building', 0):
        return None
    book = _book()
    if book is None:
        return None
    names = [name for name, _ in performances]
    if not names:
        return None
    try:
        window = [s for s in book.open_slates() if book.in_build_window(s)]
    except Exception:
        return None
    for s in window:
        # A lineup a rebuild request has superseded still counts: the slate is not stuck
        # for the ten minutes it takes the population to rebuild.
        built = [n for n in names if book.lineup_for(n, s['dg'], include_superseded=True)]
        if not built and time.time() > s['lock_ts'] - book.BUILD_LEAD_S + 3 * 600:
            return (f'STUCK: slate {s["dg"]} ({s["label"]}) has been in its build window '
                    f'for over half an hour and none of the {len(names)} running '
                    f'strategies has submitted a lineup. Check the strategy logs for '
                    f'"refused" or a decide() exception -- see {domain.first_few(names)}.')
    return None


def report_regime(obs):
    book = _book()
    if book is None:
        return
    try:
        slates = book.list_slates()
    except Exception:
        return
    now = time.time()
    upcoming = [s for s in slates if s['lock_ts'] > now]
    if not upcoming:
        print('Slates: none open (offseason, or the week\'s slates have all locked).')
        return
    for s in upcoming:
        free = s.get('free_contests') or []
        prize = (f', top free contest: {free[0]["name"]} (${free[0]["prize_pool"]:,.0f})'
                 if free else '')
        print(f'Slate {s["dg"]} {s["label"]}: {s["game_count"]} games, locks '
              f'{_when(s["lock_ts"])}{prize}')


def report_live(live_name):
    pass


LEADERBOARD_COLUMN = 'LAST SLATE'


def table_cells(name, info):
    """The web UI's columns (domain.py group 9)."""
    book = _book()
    done, waiting = book.scored(name), book.pending(name)
    last = done[-1] if done else None
    return {'Slates scored': len(done), 'Pending': len(waiting),
            'Mean percentile': f'{sum(r["pct"] for r in done) / len(done):.1%}' if done else '-',
            'Last slate': (f'{last["label"]}: {last["points"]:.1f} pts, {last["pct"]:.1%} '
                           f'({last["source"]})') if last else '-'}


def leaderboard_cell(name):
    book = _book()
    if book is None:
        return '-'
    try:
        done = book.scored(name)
    except Exception:
        return '-'
    if not done:
        return f'{len(book.pending(name))} pending'
    last = done[-1]
    return f'{last["pct"]:.0%} {last["source"]}'


def prompt_facts():
    book = _book()
    lineup = _tool('dknfl_lineup')
    return {
        'starting_score': STARTING_SCORE,
        'score_scale': SCORE_SCALE,
        'confidence_prior_n': CONFIDENCE_PRIOR_N,
        'half_life_days': EDGE_HALF_LIFE_S / 86400,
        'salary_cap': getattr(lineup, 'SALARY_CAP', 50000),
        'build_lead_hours': getattr(book, 'BUILD_LEAD_S', 4 * 3600) / 3600,
        'cutoff_minutes': getattr(book, 'CUTOFF_S', 600) / 60,
        'knobs': {k: [v[1], v[2]] for k, v in KNOBS.items()},
        'null_baseline': (
            'a percentile of 0.5 -- a typical entry in the field. Live, a lineup is '
            'ranked against the REAL field on any slate whose contest standings the '
            'operator has supplied, and against a model of the field (points as a '
            'fraction of the slate\'s hindsight-optimal lineup) otherwise. In the replay '
            'the null is the chalk lineup: the best lineup by season-average points, '
            'with no stacking and no upside, which is what a field entry with no edge '
            'builds.'),
        'what_wins': (
            'the contests the operator enters are large-field tournaments that pay only '
            'the very top, and percentile rewards finishing high, not finishing safe. '
            'Maximizing average projected points builds the same lineup as everyone '
            'else; correlation (a QB with his own receivers, a bring-back from the other '
            'side of a high-total game), ceiling rather than mean, and players the field '
            'is not on are what move a lineup up the field'),
    }
