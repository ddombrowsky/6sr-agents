#!/usr/bin/env python3
"""Standalone self-test for the domain boundary. Proves the refactor was inert.

There is no test runner in this repo (no pytest, no CI), so this is a plain script, the
same shape as tools/selftest_portfolio.py.

RUN IT IN THE CONTAINER, via the wrapper that sets the environment up correctly:

    docker exec <container> /opt/selftest.sh

Exits 0 and prints a pass count, or exits 1 listing every failure.

Do not run it straight out of the host checkout. It will work -- nothing here needs /opt to
import, which is why domain_sdex imports strat_manager lazily -- but without /opt/tools a
dozen paths take their degraded branch (`_tools()` returns None, replay and importability
cannot be consulted, the seeded band falls back to a constant instead of being picked from
real candles), so the run is much weaker than its pass count suggests. It prints which mode
it ran in. /opt/selftest.sh also isolates the tool caches so the run cannot dirty a repo
that check_boundary_integrity halts live trading on, and checks the container's own health
on the way past.

WHAT MAKES THIS WORTH TRUSTING
==============================
The pre-refactor implementation is still in git, and it is import-clean behind its
`__main__` guard. So the strong assertions here are DIFFERENTIAL: load the last monitor.py
that predates the refactor, run the old function and the new domain member over the same
inputs, and require the same answer. That is a far better oracle than expected values
written by hand, because the thing being protected is "no decision changed", not "the
gates are correct" -- the gates' correctness is already argued at length in their
docstrings and was never in question.

Two assertions are not differential and are the most important ones anyway:

  * the contract check over every shipped domain -- sdex, null, and now forecast
    (FUTURE.md item 3's real benchmark). domain_null has no prices, no assets, no order
    book and no money; domain_forecast has all of that too, but is a REAL game (an
    independently-judged Brier score against resolved questions) and null is a test game
    (call a coin flip every round, judged by a recorder rather than by
    anything the strategy writes). This is the evidence that the boundary generalizes,
    not just that it can be typed to.
  * driving monitor's real smoke-test harness with DOMAIN=null. Reading the loop is not
    enough to show that no sdex assumption leaked into it; running it is.

RUNNING OUTSIDE THE CONTAINER
=============================
Deliberately supported, and it is why domain_sdex imports strat_manager lazily. Outside
/opt there is no /opt/tools, so `_tools()` returns None and the asset/basis paths take
their degraded branch -- but BOTH sides take it, so the differential still means
something, and it is the only way to run this before deploying. It says which mode it ran
in. Run it in the container too before letting a cycle go: only there do the asset gates,
the recorded basis distribution and the real population get exercised.
"""
import copy
import datetime
import hashlib
import importlib.util
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Short enough that the two smoke-test runs below take seconds rather than four minutes.
# Set before importing monitor, which reads it at import.
os.environ.setdefault('SMOKE_TEST_SECONDS', '3')

import domain

# How a pre-refactor monitor.py is recognised: three functions that lived in it and now
# live in domain_sdex. Used to FIND the baseline rather than trusting a hardcoded sha,
# because this file has to work in two different git repos.
#
# The outer mirror repo has master_agent/monitor.py and a history going back years. The
# container's /opt/master_agent is a SEPARATE repo, laid out flat (monitor.py at the root),
# with its own short history written by emperor.sh's self-revision passes. The commit id of
# "the last pre-refactor monitor.py" is therefore different in each, and in the container it
# is whatever the operator committed the refactor on top of. Searching for the content is
# the only thing that works in both without configuration.
#
# Override with DOMAIN_BASELINE_COMMIT to pin a specific commit; it is still checked against
# these markers, so pinning the wrong one is reported rather than silently believed.
_PRE_REFACTOR_MARKERS = ('def _config_is_sane(', 'def fetch_marks_for_cycle(',
                         'def apply_seed_thresholds(')

# REVISION_SYSTEM_PROMPT's hash at the baseline, measured outside the container (so
# friction/caps fall back to 12.0/100.0/4.0/0.50). A cross-check on the differential
# below, not a substitute for it: this constant is environment-dependent and the
# differential is not.
BASELINE_PROMPT_SHA = '26127ec4e9e8b30bd0bd7817f2931389490a57dfd7ca6d8f5ca2e1e75abb2957'

_passed = 0
_failures = []
_skipped = []


def check(label, condition, detail=''):
    global _passed
    if condition:
        _passed += 1
    else:
        _failures.append(f'{label}{": " + detail if detail else ""}')


def same(label, old, new):
    """The differential assertion. Reports both values when they disagree."""
    check(label, old == new, f'baseline {old!r} != domain {new!r}')


def differs(label, old, new, why):
    """The opposite assertion: this behaviour was changed ON PURPOSE, so it must differ.

    Added with the extra-asset removal (2026-08-13). Deleting a differential check when
    you intend to change what it pins is the easy move and the wrong one -- it leaves no
    record, and it stops noticing if the old behaviour ever comes back. This fails in
    both directions: if the two agree, either the removal was undone or the baseline
    never had the behaviour, and both deserve a red run.

    Prefer comparing modulo the intended difference (see the `assets`-key comparisons
    further down) wherever the rest of the value can still be pinned. Use this only where
    the whole value changed shape.
    """
    check(f'{label} [intentionally diverges: {why}]', old != new,
          f'baseline and domain both {old!r}, but this was supposed to change')


def without_assets(text_or_obj):
    """A config dict with the retired `assets` key removed. Accepts JSON text or a dict.

    The extra-asset removal's whole config-side footprint is "this key is gone", so every
    seed_config/tweak_config comparison below can still pin every OTHER key against the
    pre-refactor baseline by normalising just this one away. That keeps the differential
    doing its job over the mechanical mutation paths -- the control arm the revised
    batches are measured against -- instead of dropping those checks wholesale.
    """
    obj = json.loads(text_or_obj) if isinstance(text_or_obj, str) else dict(text_or_obj)
    obj.pop('assets', None)
    return obj


def skip(label, why):
    _skipped.append(f'{label} ({why})')


# ---------------------------------------------------------------- loading the baseline

def _git_show(repo, ref):
    """`git -C repo show ref` stdout, or None."""
    r = subprocess.run(['git', '-C', str(repo), 'show', ref],
                       capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else None


def _layouts():
    """The (repo, path prefix) pairs monitor.py might live under, nearest first.

    ('', so monitor.py at the repo root) is the container's /opt/master_agent;
    ('master_agent/') is the outer mirror repo. Trying both is what lets one script run in
    either place, which matters because the differential is the whole value of this file
    and it is silently worthless if the baseline cannot be found.
    """
    here = Path(__file__).resolve().parent
    return [(here, ''), (here.parent, 'master_agent/')]


def _find_baseline(max_commits=200):
    """(repo, prefix, commit) for the newest pre-refactor monitor.py, or None.

    Content-addressed rather than configured: walk each candidate repo's history for
    monitor.py and take the first commit whose blob still defines the functions that moved
    into domain_sdex. A pinned DOMAIN_BASELINE_COMMIT is verified the same way instead of
    being trusted.
    """
    forced = os.environ.get('DOMAIN_BASELINE_COMMIT')
    for repo, prefix in _layouts():
        if not (repo / '.git').exists():
            continue
        path = f'{prefix}monitor.py'
        if forced:
            commits = [forced]
        else:
            log = subprocess.run(['git', '-C', str(repo), 'log', '--format=%H',
                                  f'-n{max_commits}', '--', path],
                                 capture_output=True, text=True)
            commits = log.stdout.split() if log.returncode == 0 else []
        for commit in commits:
            blob = _git_show(repo, f'{commit}:{path}')
            if blob and all(m in blob for m in _PRE_REFACTOR_MARKERS):
                return repo, prefix, commit
    return None


_BASELINE = _find_baseline()
BASELINE_COMMIT = _BASELINE[2][:12] if _BASELINE else '(not found)'


def _load_baseline_monitor():
    """The pre-refactor monitor.py, imported as its own module. None if unavailable.

    strat_manager is stubbed, not imported: it mkdirs /opt/strategies as an import side
    effect. This stub is not scoped to baseline monitor alone, though -- it caches into
    sys.modules['strat_manager'] for the rest of the process, so the CURRENT monitor.py
    imported below (section 5) gets it too, on purpose: see the `_strategy_python`
    monkeypatch there ("no strat_manager outside /opt"), which exists because this
    self-test is meant to run outside the container, where the real strat_manager's
    module-level mkdir has no /opt to land in. So every name current or baseline
    monitor.py reaches for on strat_manager has to be shimmed here, not just whatever
    baseline monitor.py happens to want. BIRTH_FILE is a plain filename constant
    (strat_manager.BIRTH_FILE = 'birth.json'), not a fact that drifts like a price or a
    haircut, so duplicating its value here is safe.
    """
    if _BASELINE is None:
        return None
    repo, prefix, commit = _BASELINE
    source = _git_show(repo, f'{commit}:{prefix}monitor.py')
    if source is None:
        return None
    if 'strat_manager' not in sys.modules:
        stub = types.ModuleType('strat_manager')
        stub._strategy_python = lambda: sys.executable
        stub.BIRTH_FILE = 'birth.json'
        sys.modules['strat_manager'] = stub
    path = Path(tempfile.mkdtemp(prefix='domain_baseline_')) / 'baseline_monitor.py'
    path.write_text(source)
    spec = importlib.util.spec_from_file_location('baseline_monitor', path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules['baseline_monitor'] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_master_agent(baseline=None):
    """master-agent.py (hyphen: not importable normally), from disk or at the baseline.

    Third-party imports are stubbed so this works without the container's venv. Loaded
    under a unique module name each time so baseline and current can coexist.
    """
    for name in ('httpx', 'ollama', 'pydantic', 'requests'):
        if name not in sys.modules:
            sys.modules[name] = types.ModuleType(name)
    sys.modules['ollama'].Client = lambda *a, **k: types.SimpleNamespace()
    sys.modules['ollama'].ResponseError = type('ResponseError', (Exception,), {})
    os.environ.setdefault('OLLAMA_API_KEY', 'selftest-stub')
    here = Path(__file__).resolve().parent
    if baseline is None:
        path = here / 'master-agent.py'
        label = 'current'
    else:
        repo, prefix, commit = baseline
        source = _git_show(repo, f'{commit}:{prefix}master-agent.py')
        if source is None:
            skip(f'loading master-agent.py at {commit[:12]}',
                 f'not in {repo} at that commit')
            return None
        scratch = Path(tempfile.mkdtemp(prefix='domain_baseline_ma_'))
        path = scratch / 'master_agent_at.py'
        path.write_text(source)
        # It resolves tools.json relative to its own __file__ and reads it at import.
        # Prefer the baseline's copy; fall back to the current one, which only affects
        # TOOL_SCHEMAS and not the prompt this compares.
        schemas = _git_show(repo, f'{commit}:{prefix}tools.json')
        if schemas is not None:
            (scratch / 'tools.json').write_text(schemas)
        else:
            shutil.copy(here / 'tools.json', scratch / 'tools.json')
        label = commit[:12]
    spec = importlib.util.spec_from_file_location(f'ma_{label.replace("-", "_")}', path)
    mod = importlib.util.module_from_spec(spec)
    # Section 4 ("the revision prompt, differentially") validates master-agent.py's
    # SDEX-flavored prompt/facts against the pre-refactor baseline -- that check's
    # validity has nothing to do with which domain this container currently has selected
    # for live running. But domain.get()'s no-argument fallback reads domain.DOMAIN_NAME,
    # a module constant fixed once at domain.py's own import time from the DOMAIN env var
    # -- so on a container whose /opt/env.sh sets DOMAIN=forecast (this one, since
    # FUTURE.md item 3), loading master-agent.py here resolves _DOMAIN to domain_forecast
    # and CUR_MA._FACTS has no 'unrealized_haircut' key at all, which is exactly the
    # KeyError that broke this on 2026-08-06 -- not from selftest.sh itself (which never
    # sources env.sh) but from any invocation that did source it first, e.g. one modeled
    # on once.sh's own ". env.sh" pattern. Force sdex for the load, regardless of the
    # live environment, then restore -- this is a differential against a fixed baseline,
    # not a check of whatever is currently selected.
    import domain as _domain_module
    _prior_domain_name = _domain_module.DOMAIN_NAME
    _domain_module.DOMAIN_NAME = 'sdex'
    try:
        spec.loader.exec_module(mod)
    except Exception as e:
        skip(f'loading master-agent.py ({label})', f'{type(e).__name__}: {e}')
        return None
    finally:
        _domain_module.DOMAIN_NAME = _prior_domain_name
    return mod


# ---------------------------------------------------------------------------- fixtures

_PRICE = 0.1666

# Every interesting shape a config.json has actually turned up in, from the failures the
# gates' docstrings describe. Verbatim-realistic rather than minimal: the point is to hit
# each branch of each gate on both sides of the differential.
_CONFIGS = {
    'healthy': {'name': 'X', 'schema_version': 2, 'buy_below': 0.1633,
                'sell_above': 0.1699, 'trade_amount_usd': 10.0, 'assets': []},
    'no schema_version': {'name': 'X', 'buy_below': 0.1633, 'sell_above': 0.1699,
                          'trade_amount_usd': 10.0},
    'no name': {'schema_version': 2, 'buy_below': 0.1633, 'sell_above': 0.1699},
    'wrong name': {'name': 'someone_else', 'schema_version': 2, 'buy_below': 0.1633,
                   'sell_above': 0.1699, 'trade_amount_usd': 10.0},
    'inverted band': {'name': 'X', 'schema_version': 2, 'buy_below': 0.20,
                      'sell_above': 0.16, 'trade_amount_usd': 10.0},
    'zero band': {'name': 'X', 'schema_version': 2, 'buy_below': 0.0,
                  'sell_above': 0.0, 'trade_amount_usd': 10.0},
    'band far below spot': {'name': 'X', 'schema_version': 2, 'buy_below': 0.05,
                            'sell_above': 0.06, 'trade_amount_usd': 10.0},
    'band far above spot': {'name': 'X', 'schema_version': 2, 'buy_below': 0.9,
                            'sell_above': 1.1, 'trade_amount_usd': 10.0},
    # Straddle the anchor multipliers exactly, so the differential pins the 0.5x/1.5x in
    # _thresholds_are_sane rather than only the obviously-bad bands above. At price
    # 0.1666 the floor is 0.0833 and the ceiling is 0.2499; each of these is on the
    # rejecting side of one bound and would be accepted if that bound moved one notch.
    'buy just below the 0.5x floor': {'name': 'X', 'schema_version': 2,
                                      'buy_below': 0.075, 'sell_above': 0.09,
                                      'trade_amount_usd': 10.0},
    'buy just above the 0.5x floor': {'name': 'X', 'schema_version': 2,
                                      'buy_below': 0.0834, 'sell_above': 0.09,
                                      'trade_amount_usd': 10.0},
    'sell just above the 1.5x ceiling': {'name': 'X', 'schema_version': 2,
                                         'buy_below': 0.1633, 'sell_above': 0.26,
                                         'trade_amount_usd': 10.0},
    'sell just below the 1.5x ceiling': {'name': 'X', 'schema_version': 2,
                                         'buy_below': 0.1633, 'sell_above': 0.2498,
                                         'trade_amount_usd': 10.0},
    'missing band': {'name': 'X', 'schema_version': 2, 'trade_amount_usd': 10.0},
    'string band': {'name': 'X', 'schema_version': 2, 'buy_below': 'cheap',
                    'sell_above': 'dear', 'trade_amount_usd': 10.0},
    'zero size': {'name': 'X', 'schema_version': 2, 'buy_below': 0.1633,
                  'sell_above': 0.1699, 'trade_amount_usd': 0.0},
    'basis gate 20bp': {'name': 'X', 'schema_version': 2, 'buy_below': 0.1633,
                        'sell_above': 0.1699, 'trade_amount_usd': 10.0,
                        'basis_min_bp': 20},
    'basis gate non-numeric': {'name': 'X', 'schema_version': 2, 'buy_below': 0.1633,
                               'sell_above': 0.1699, 'trade_amount_usd': 10.0,
                               'basis_min_bp': 'wide'},
    'basis gate null': {'name': 'X', 'schema_version': 2, 'buy_below': 0.1633,
                        'sell_above': 0.1699, 'trade_amount_usd': 10.0,
                        'basis_min_bp': None},
    'invented knobs': {'name': 'X', 'schema_version': 2, 'buy_below': 0.1633,
                       'sell_above': 0.1699, 'trade_amount_usd': 10.0,
                       'rsi_period': 14, 'stop_loss_pct': 0.05,
                       'news_veto_below': -0.4},
    'assets XLM': {'name': 'X', 'schema_version': 2, 'buy_below': 0.1633,
                   'sell_above': 0.1699, 'trade_amount_usd': 10.0,
                   'assets': [{'code': 'XLM', 'issuer': None, 'buy_below': 1,
                               'sell_above': 2, 'trade_amount_usd': 2.5}]},
    'assets malformed': {'name': 'X', 'schema_version': 2, 'buy_below': 0.1633,
                         'sell_above': 0.1699, 'trade_amount_usd': 10.0,
                         'assets': ['AQUA']},
    'assets not a list': {'name': 'X', 'schema_version': 2, 'buy_below': 0.1633,
                          'sell_above': 0.1699, 'trade_amount_usd': 10.0,
                          'assets': 'AQUA'},
}

_STATES = {
    'all cash': {'balance_usd': 1013.4486359716716, 'balance_xlm': 0.0},
    'fully invested': {'balance_usd': 0.0, 'balance_xlm': 5824.719188789025},
    'mixed': {'balance_usd': 500.0, 'balance_xlm': 3000.0},
    'zero': {'balance_usd': 0.0, 'balance_xlm': 0.0},
    'negative usd': {'balance_usd': -1.0, 'balance_xlm': 10.0},
    'v2 positions': {'balance_usd': 100.0, 'balance_xlm': 0.0, 'schema_version': 2,
                     'positions': {'XLM': {'amount': 4000.0, 'code': 'XLM'}}},
    'with history': {'balance_usd': 1000.0, 'balance_xlm': 0.0,
                     'price_history': [0.171397, 0.171412], 'last_buy_price': None},
}


def _scratch(cfg):
    """A throwaway strategy dir holding `cfg` as config.json. Returns the dir."""
    d = Path(tempfile.mkdtemp(prefix='domain_selftest_'))
    json.dump(cfg, open(d / 'config.json', 'w'), indent=2)
    return d


# ============================================================== 1. the contract itself

SDEX = domain.get('sdex')
NULL = domain.get('null')
FORECAST = domain.get('forecast')
MAKER = domain.get('sdex_maker')
# Neither of these is yet folded into the obs-type/encode-decode/differential sections
# below (those pin behavior against a pre-refactor monitor.py that predates both domains
# entirely) -- but a domain this file never even imports is a domain domain.check() has
# never run against, which is exactly the class of bug ("kalshi is missing a required
# contract member") that adding RANK_GRACE_S below could otherwise introduce silently.
KALSHI = domain.get('kalshi')
# Same reasoning as KALSHI above: domain_draftkings is not in the differential sections
# either (it postdates the pre-refactor monitor.py they pin against), but a domain this
# file never imports is a domain domain.check() has never been run against.
DRAFTKINGS = domain.get('draftkings')
# Same reasoning again for domain_dknfl (DraftKings NFL Classic lineups).
DKNFL = domain.get('dknfl')

for mod in (SDEX, NULL, FORECAST, MAKER, KALSHI, DRAFTKINGS, DKNFL):
    problems = domain.check(mod)
    check(f'{mod.NAME} satisfies the contract', not problems, '; '.join(problems))

check('DOMAIN_NAME defaults to sdex',
      domain.get().NAME == os.environ.get('DOMAIN', 'sdex'))
check('the registry is cached', domain.get('sdex') is SDEX)

# RANK_GRACE_S used to be the single constant YOUNG_GRACE_S, applied by monitor.py to
# every domain alike -- see domain.py's contract entry for why it became per-domain.
# sdex/null/forecast/sdex_maker all resolve fast enough that the old flat 3h default still
# applies, and what that default MEANT was three cycles of grace before a newcomer's score
# is trusted enough to cull it. Pinned as three cycles rather than as the literal 10800 so
# that a domain which changes its own cadence (domain_null's PACING, group 8) has to move
# this with it: at 120s cycles a flat 3h is 90 cycles of exemption, which is a population
# that cannot turn over at all. kalshi is the one domain the per-domain split was built
# for, so its value must genuinely differ, not just be present.
for mod in (SDEX, NULL, FORECAST, MAKER):
    cycle = int(getattr(mod, 'PACING', {}).get('CYCLE_SLEEP', 3600))
    check(f'{mod.NAME} RANK_GRACE_S is three of its own cycles ({3 * cycle}s)',
          mod.RANK_GRACE_S == 3 * cycle,
          f'RANK_GRACE_S={mod.RANK_GRACE_S}, CYCLE_SLEEP={cycle}')
check('kalshi RANK_GRACE_S exceeds the generic default to match slow real-world resolution',
      KALSHI.RANK_GRACE_S > 3 * 3600, KALSHI.RANK_GRACE_S)
# draftkings is slower still, and for a different reason than kalshi's: its bets arrive in
# ONE daily batch rather than continuously, so a grace period shorter than a couple of
# boards can expire on a strategy that has bet exactly once. Pin that it clears kalshi's,
# so a later "tuning" pass cannot quietly bring it back down to a single slate.
# IDLE_GRACE_S became a domain member one domain after RANK_GRACE_S did, for a sharper
# reason than symmetry -- see domain.py's contract entry. Pin the same two things:
# every domain that predates the change keeps monitor.py's old flat 3h (so moving the
# constant moved no behaviour), and the domain it was introduced for genuinely differs.
check('every pre-existing domain keeps the old flat 3h IDLE_GRACE_S',
      SDEX.IDLE_GRACE_S == NULL.IDLE_GRACE_S == FORECAST.IDLE_GRACE_S
      == MAKER.IDLE_GRACE_S == KALSHI.IDLE_GRACE_S == 3 * 3600,
      f'{SDEX.IDLE_GRACE_S}, {NULL.IDLE_GRACE_S}, {FORECAST.IDLE_GRACE_S}, '
      f'{MAKER.IDLE_GRACE_S}, {KALSHI.IDLE_GRACE_S}')

# The property that actually matters, and the bug this member was added to fix: monitor's
# rank-cull exemption reads `age < YOUNG_GRACE_S and name not in idle_names`, so a strategy
# marked idle loses its domain's RANK_GRACE_S entirely. In a domain where declining to act
# is valid (check_smoke_state says so in as many words), IDLE_GRACE_S shorter than the
# interval between opportunities reaps the most selective strategies before they have been
# offered one. draftkings strikes one board a day, so anything under 24h voids its own 72h
# grace -- assert it clears a full board with room to spare.
check('draftkings IDLE_GRACE_S covers at least one full board, so it cannot void '
      'its own RANK_GRACE_S',
      DRAFTKINGS.IDLE_GRACE_S >= 24 * 3600
      and DRAFTKINGS.IDLE_GRACE_S > 3 * 3600,
      f'IDLE_GRACE_S={DRAFTKINGS.IDLE_GRACE_S}, RANK_GRACE_S={DRAFTKINGS.RANK_GRACE_S}')

check('draftkings RANK_GRACE_S covers more than one daily board',
      DRAFTKINGS.RANK_GRACE_S >= KALSHI.RANK_GRACE_S >= 3 * 3600,
      f'{DRAFTKINGS.RANK_GRACE_S} vs kalshi {KALSHI.RANK_GRACE_S}')

# The paper stake must not be reachable from a genome. domain_draftkings scores in dollars
# won against the book's own price, so a config that could set its own stake would let a
# revision raise its score by betting more -- the check is cheap and the failure would be
# silent, since a bigger stake looks exactly like a better strategy on the leaderboard.
check('draftkings does not carry a stake in its config defaults',
      'stake' not in DRAFTKINGS.DEFAULTS and 'stake' not in str(DRAFTKINGS.DEFAULTS),
      sorted(DRAFTKINGS.DEFAULTS))
check('draftkings caps() is None -- it has no real money to cap',
      DRAFTKINGS.caps() is None, DRAFTKINGS.caps())
check('draftkings refuses live execution',
      DRAFTKINGS.can_execute_live('anything')[0] is False
      and DRAFTKINGS.live_enabled()[0] is False)

# Score ranks per-bet quality, not record length. Until 2026-10-08 the shrunk edge was
# multiplied by count a second time, so a 16-bet record at +0.45/bet ranked below an
# 88-bet record at +0.08/bet -- the leaderboard measured age.
check('draftkings score is bounded by the per-bet edge, whatever the volume',
      DRAFTKINGS._shrunk_edge(10000, 0.1) <= 0.1)
check('draftkings ranks a short strong record above a long weak one',
      DRAFTKINGS._shrunk_edge(16, 0.45) > DRAFTKINGS._shrunk_edge(88, 0.08))

# prepare_smoke_config must set force_slate (a 120s smoke run will essentially never land
# in the 8:30 window) and sanitize_config must take it back out of a live config. The two
# are a pair: if either half is dropped, either every candidate fails its smoke test for
# the time of day, or a strategy keeps a permanent licence to ignore the shared schedule.
# 2:30am and 4pm US Eastern, as UTC. Fixed instants rather than "now" so these checks
# mean the same thing whichever side of the placement time the test happens to run on.
_DK_PRE_DAWN = datetime.datetime(2026, 8, 24, 6, 30, tzinfo=datetime.timezone.utc)
_DK_AFTERNOON = datetime.datetime(2026, 8, 24, 20, 0, tzinfo=datetime.timezone.utc)


def strat_manager_birth_file():
    """strat_manager.BIRTH_FILE, so the two modules cannot drift apart on the filename.
    dk_book names it as a literal on purpose (it is imported by every strategy tick loop
    and must not pull strat_manager in), and a literal in two places is a literal that
    will eventually disagree with itself -- see score.py's haircut."""
    from strat_manager import BIRTH_FILE
    return BIRTH_FILE


# The new-strategy grace (dk_book.NEW_STRATEGY_GRACE_S): for its first 24h a strategy
# strikes whatever is open on every tick instead of waiting for the next 8:30. Two
# properties are worth pinning, because getting either backwards is silent.
#
#   1. an UNKNOWN age must not read as young. The age comes from strat_manager's
#      birth.json; if that cannot be read the honest answer is None, and None taking the
#      permissive branch would hand every strategy with an unreadable marker -- including
#      every strategy predating the marker -- a permanent licence to bet round the clock.
#   2. the grace must EXPIRE. A grace that never ended would make the shared schedule
#      decorative and every strategy's record incomparable with every other's.
#
# Tools-dependent, so skipped outside the container -- which is where CLAUDE.md says to
# trust this file anyway.
try:
    sys.path.append('/opt/tools')
    import dk_book as _dk_book
except Exception:
    _dk_book = None
if _dk_book is None:
    _skipped.append('the draftkings new-strategy grace (/opt/tools/dk_book.py not importable)')
else:
    check('draftkings grace: an unknown age is NOT young',
          _dk_book.in_bet_window('20260824', now=_DK_PRE_DAWN, age_s=None)[0] is False)
    check('draftkings grace: a newborn bets pre-dawn even having placed today',
          _dk_book.in_bet_window('20260824', now=_DK_PRE_DAWN, age_s=60.0)[0] is True)
    check('draftkings grace expires, restoring the shared morning schedule',
          _dk_book.in_bet_window(
              '20260824', now=_DK_PRE_DAWN,
              age_s=_dk_book.NEW_STRATEGY_GRACE_S + 1)[0] is False)
    check('draftkings grace does not break the mature once-a-day rule',
          _dk_book.in_bet_window(None, now=_DK_AFTERNOON, board_open=True,
                                 age_s=_dk_book.NEW_STRATEGY_GRACE_S + 1)[0] is True
          and _dk_book.in_bet_window('20260824', now=_DK_AFTERNOON,
                                     age_s=_dk_book.NEW_STRATEGY_GRACE_S + 1)[0] is False)

    # An EMPTY board must not consume the day's placement. Every genome stamps
    # last_slate_date inside `if should_place`, so a True here is what burns a whole day:
    # the strategy places nothing, records the day as done, and sits out the real board
    # when it appears. That happened to the whole population on 2026-08-24 (see
    # dk_book.BET_HOUR_ET). The check lives in dk_book rather than in main.py because a
    # `clone_*` strategy copies its PARENT's main.py -- a template-only fix had reached
    # one of twenty-six live strategies -- and `board_open` is passed explicitly so these
    # stay deterministic instead of depending on whatever is on the real board right now.
    _MATURE = _dk_book.NEW_STRATEGY_GRACE_S + 1
    check('draftkings: an empty board does not consume the day, however late it is',
          _dk_book.in_bet_window(None, now=_DK_AFTERNOON, age_s=_MATURE,
                                 board_open=False)[0] is False)
    check('draftkings: a board that IS there past the clock places',
          _dk_book.in_bet_window(None, now=_DK_AFTERNOON, age_s=_MATURE,
                                 board_open=True)[0] is True)
    check('draftkings: the empty-board check never overrides the clock',
          _dk_book.in_bet_window(None, now=_DK_PRE_DAWN, age_s=_MATURE,
                                 board_open=True)[0] is False)
    check('draftkings: a newborn still strikes every tick, board check or not',
          _dk_book.in_bet_window('20260824', now=_DK_PRE_DAWN, age_s=60.0,
                                 board_open=False)[0] is True)
    check('draftkings: a board with nothing on it reads False and never raises',
          _dk_book.board_is_open(leagues=['__no_such_league__']) is False)
    check('draftkings reads the birth marker strat_manager actually writes',
          _dk_book.BIRTH_FILE == strat_manager_birth_file(),
          f'{_dk_book.BIRTH_FILE} vs {strat_manager_birth_file()}')

    # decayed_edge on a synthetic ledger: an old losing bet must weigh less than a fresh
    # winning one, and nothing settled must read as no evidence, not as zero edge.
    _hl = 86400.0
    _bet = lambda eid, ts: {'type': 'bet', 'event_id': eid, 'side': 'A',
                            'american': 100, 'fair_prob': 0.5, 'stake': 10.0,
                            'timestamp': ts}
    _ledger = [_bet('old', 0.0), {'type': 'settlement', 'event_id': 'old', 'winner': 'B'},
               _bet('new', 10 * _hl), {'type': 'settlement', 'event_id': 'new',
                                       'winner': 'A'}]
    _real_read_rows = _dk_book._read_rows
    try:
        _dk_book._read_rows = lambda _name: _ledger
        _n, _edge = _dk_book.decayed_edge('x', _hl, now=10 * _hl)
        _dk_book._read_rows = lambda _name: [_bet('open', 0.0)]
        _none = _dk_book.decayed_edge('x', _hl, now=0.0)
    finally:
        _dk_book._read_rows = _real_read_rows
    check('draftkings decayed_edge: a 10-half-life-old loss barely dents a fresh win',
          abs(_n - (1.0 + 0.5 ** 10)) < 1e-9 and _edge > 0.99, f'{_n} {_edge}')
    check('draftkings decayed_edge: nothing settled is no evidence',
          _none == (0.0, None), str(_none))

_smoked = DRAFTKINGS.prepare_smoke_config({'name': 'x'}, None)
check('draftkings prepare_smoke_config forces a slate', _smoked.get('force_slate') is True,
      _smoked)
_dk_dir = Path(tempfile.mkdtemp(prefix='domain_selftest_dk_'))
_dk_cfg = _dk_dir / 'config.json'
_dk_cfg.write_text(json.dumps({'name': 'x', 'force_slate': True, 'team_bias': {}}))
_removed = DRAFTKINGS.sanitize_config(str(_dk_cfg), None)
check('draftkings sanitize_config strips force_slate from a live config',
      'force_slate' not in json.loads(_dk_cfg.read_text())
      and any('force_slate' in line for line in _removed), _removed)

# team_bias entries come in two forms: a number, or {'bias', 'min_ml', 'max_ml'} limiting
# the correction to a band of that team's own moneyline. Every validator has to accept the
# second form or repair_config silently strips the hypothesis the report seeded, and has
# to reject a band that matches no price.
check('draftkings accepts both team_bias forms',
      DRAFTKINGS._bias_entry_ok(0.05)
      and DRAFTKINGS._bias_entry_ok({'bias': 0.05, 'max_ml': 125})
      and DRAFTKINGS._bias_entry_ok({'bias': -0.05, 'min_ml': -200, 'max_ml': -110}))
check('draftkings rejects malformed bounded entries',
      not DRAFTKINGS._bias_entry_ok({'bias': 0.05, 'min_ml': 200, 'max_ml': 100})
      and not DRAFTKINGS._bias_entry_ok({'bias': 0.05, 'cap': 1})
      and not DRAFTKINGS._bias_entry_ok({'max_ml': 125})
      and not DRAFTKINGS._bias_entry_ok({'bias': DRAFTKINGS.MAX_BIAS * 2}))
_dk_cfg.write_text(json.dumps({
    'name': 'x', 'leagues': ['MLB', 'NFL'], 'edge_threshold': 0.03, 'max_bets_per_day': 5,
    'home_bias': 0.0, 'underdog_bias': 0.0,
    'team_bias': {'MLB:NYY': {'bias': 0.5, 'max_ml': 125.4},
                  'NFL:NYG': {'bias': 0.03, 'min_ml': 200, 'max_ml': 100},
                  'NFL:DAL': 0.02}}))
DRAFTKINGS.repair_config(str(_dk_cfg), 'x', None)
_repaired = json.loads(_dk_cfg.read_text())
check('draftkings repair clamps a bounded entry, drops an empty band, keeps a number',
      _repaired['team_bias'] == {'MLB:NYY': {'bias': DRAFTKINGS.MAX_BIAS, 'max_ml': 125},
                                 'NFL:DAL': 0.02}
      and DRAFTKINGS.config_is_sane(_repaired, 'x', None), _repaired['team_bias'])
_dk_child = _dk_dir / 'child.json'
DRAFTKINGS.tweak_config(str(_dk_cfg), str(_dk_child), 'y')
_child_bias = json.loads(_dk_child.read_text())['team_bias']
check('draftkings tweak keeps a bounded entry bounded, within one step of its parent',
      isinstance(_child_bias.get('MLB:NYY'), dict)
      and abs(_child_bias['MLB:NYY']['max_ml'] - 125) <= 10
      and isinstance(_child_bias.get('NFL:DAL'), float), _child_bias)
shutil.rmtree(_dk_dir, ignore_errors=True)

# decide() must read the bounded form, and a team view must cut both ways: a negative
# bias on one side bets the opponent. dk_backtest's fallback rule has to agree with the
# template exactly, or a candidate whose main.py cannot be imported is replayed as a
# different strategy.
try:
    import dk_backtest as _dk_backtest
    _spec = importlib.util.spec_from_file_location(
        '_dk_template_main', '/opt/template_repo_draftkings/main.py')
    _dk_template = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_dk_template)
except Exception as _e:
    _dk_backtest = _dk_template = None
    _skipped.append(f'draftkings bounded team_bias decide checks ({_e})')
if _dk_backtest is not None:
    def _dk_game(nyg_ml, dal_ml):
        hp, ap = (0.5, 0.5)
        try:
            import dk_odds as _o
            hp, ap = _o.devig(nyg_ml, dal_ml)
        except Exception:
            pass
        return {'league': 'NFL', 'home': 'NYG', 'away': 'DAL', 'home_ml': nyg_ml,
                'away_ml': dal_ml, 'home_prob': hp, 'away_prob': ap}
    _cases = [
        ({'NFL:NYG': {'bias': 0.10, 'max_ml': 125}}, _dk_game(120, -140), 'home'),
        ({'NFL:NYG': {'bias': 0.10, 'max_ml': 125}}, _dk_game(150, -175), None),
        ({'NFL:NYG': -0.10}, _dk_game(-150, 130), 'away'),
        ({'NFL:NYG': {'bias': -0.10, 'min_ml': -200}}, _dk_game(-250, 210), None),
    ]
    for _bias, _game, _want in _cases:
        _cfg = {'edge_threshold': 0.03, 'home_bias': 0.0, 'underdog_bias': 0.0,
                'team_bias': _bias}
        _got_bt = _dk_backtest._default_decide(_cfg)(_game, {}, {}, _cfg)
        _got_tm = _dk_template.decide(_game, {}, {}, _cfg)
        check(f'draftkings decide {_bias} NYG {_game["home_ml"]:+d} -> {_want}',
              _got_bt == _want and _got_tm == _want,
              f'backtest={_got_bt} template={_got_tm}')

# ------------------------------------------------------------------------- group 8: PACING
#
# Optional, and read on the HOST by create.sh out of the module's source rather than out of
# an imported module -- so the thing that has to hold is that the source-parsed answer and
# the imported one agree. A PACING that only exists after an import would be written into
# no env.sh and silently do nothing.
for mod in (SDEX, NULL, FORECAST, MAKER, KALSHI):
    from_source = domain.pacing_from_source(mod.__file__)
    check(f'{mod.NAME} PACING parses the same from source as from the module',
          from_source == getattr(mod, 'PACING', {}),
          f'{from_source} vs {getattr(mod, "PACING", {})}')

check('null asks for the fast cadence its whole purpose depends on',
      NULL.PACING.get('CYCLE_SLEEP') == '120'
      and NULL.PACING.get('EMPEROR_RUN_HOURS') == '5m',
      NULL.PACING)
# A window shorter than a cycle would stop monitor.py at its first sleep every time, and
# the emperor would review a log with one cycle in it.
check('null emperor window is longer than one null monitor cycle',
      60 * 5 > int(NULL.PACING['CYCLE_SLEEP']))
for other in (SDEX, FORECAST, MAKER, KALSHI):
    check(f'{other.NAME} declares no PACING and keeps the image cadence',
          not hasattr(other, 'PACING'), getattr(other, 'PACING', None))

# These values are written into a file emperor.sh sources as root, so the validator is a
# safety boundary and not a style check.
check('check_pacing rejects a non-dict', domain.check_pacing(['CYCLE_SLEEP=1']))
check('check_pacing rejects a lowercase key', domain.check_pacing({'cycle_sleep': '1'}))
check('check_pacing rejects a non-string value', domain.check_pacing({'CYCLE_SLEEP': 120}))
check('check_pacing rejects shell metacharacters',
      domain.check_pacing({'CYCLE_SLEEP': '1; rm -rf /'}))
check('check_pacing rejects a value with a space',
      domain.check_pacing({'CYCLE_SLEEP': '1 2'}))
check('check_pacing accepts a bare number and a duration',
      not domain.check_pacing({'CYCLE_SLEEP': '120', 'EMPEROR_RUN_HOURS': '5m'}))
_bad = types.ModuleType('domain_fake')
_bad.PACING = {'X': 'a b'}
check('domain.check() carries check_pacing, so a bad PACING fails the contract',
      any('PACING' in p for p in domain.check(_bad)))

# ------------------------------------------------------------------ the live kill switch
#
# DOMAIN.live_enabled() is the coarse "may real money move at all right now" gate, as
# opposed to can_execute_live's per-strategy "could THIS code place an order". It exists
# because there was no domain-agnostic way to say "run this population, but not for real":
# a money-free domain hardcoded can_execute_live to False, and sdex could only be stopped
# by a file behind the money boundary that the loop never looked at, so monitor went on
# promoting and flagging strategies whose every order was being refused.
#
# It fails CLOSED, so most of what is worth pinning is that it says NO in the ambiguous
# cases -- including a typo'd on-value, which is the one people get wrong.

for mod in (SDEX, NULL, FORECAST, MAKER, KALSHI):
    verdict = mod.live_enabled()
    check(f'{mod.NAME} live_enabled returns (bool, str)',
          isinstance(verdict, tuple) and len(verdict) == 2
          and isinstance(verdict[0], bool) and isinstance(verdict[1], str), repr(verdict))

for mod in (NULL, FORECAST, KALSHI):
    ok, why = mod.live_enabled()
    check(f'{mod.NAME} can never be switched live', ok is False and bool(why), repr(why))

_saved_live_env = os.environ.get(domain.LIVE_ENV_VAR)
_saved_live_file = domain.LIVE_DISABLED_FILE
_switch_dir = Path(tempfile.mkdtemp(prefix='live_switch_'))
try:
    os.environ.pop(domain.LIVE_ENV_VAR, None)
    domain.LIVE_DISABLED_FILE = _switch_dir / '.live_disabled'
    check('unset env and no sentinel leaves live ON -- every existing deployment sets '
          'neither, so the default must not change under them',
          domain.live_switch() == (True, ''), repr(domain.live_switch()))
    for _value in ('1', 'on', 'yes', 'true', 'ENABLED', 'Live', ' on '):
        os.environ[domain.LIVE_ENV_VAR] = _value
        check(f'{domain.LIVE_ENV_VAR}={_value!r} keeps live on',
              domain.live_switch()[0] is True, repr(domain.live_switch()))
    for _value in ('0', 'off', 'no', 'false', 'paper', 'of', '', 'yse'):
        os.environ[domain.LIVE_ENV_VAR] = _value
        _ok, _why = domain.live_switch()
        check(f'{domain.LIVE_ENV_VAR}={_value!r} switches live off (unrecognised means '
              f'off, so a typo fails safe)',
              _ok is False and domain.LIVE_ENV_VAR in _why, repr(_why))
    os.environ.pop(domain.LIVE_ENV_VAR, None)

    domain.LIVE_DISABLED_FILE.write_text('winding down for the weekend\nignored second line\n')
    _ok, _why = domain.live_switch()
    check('the sentinel file switches live off',
          _ok is False and str(domain.LIVE_DISABLED_FILE) in _why, repr(_why))
    check('the sentinel file explains itself in the reason, first line only',
          'weekend' in _why and 'ignored second line' not in _why, repr(_why))
    # A domain that moves money must consult the generic switch FIRST -- before anything
    # environmental, so an operator's "stop" cannot be outvoted by a healthy money
    # boundary. Checked here rather than by reading the source because the ordering is
    # the whole guarantee.
    for _mod in (SDEX, MAKER):
        _ok, _why = _mod.live_enabled()
        check(f'{_mod.NAME} defers to the generic switch before anything else',
              _ok is False and str(domain.LIVE_DISABLED_FILE) in _why, repr(_why))
finally:
    domain.LIVE_DISABLED_FILE = _saved_live_file
    if _saved_live_env is None:
        os.environ.pop(domain.LIVE_ENV_VAR, None)
    else:
        os.environ[domain.LIVE_ENV_VAR] = _saved_live_env
    shutil.rmtree(_switch_dir, ignore_errors=True)

# Nothing in the loop may need an attribute off `obs`, so every domain's observation type
# is free to differ. Assert they actually do -- if they were the same shape, this whole
# file would be testing one domain twice.
_sdex_obs = SDEX.Observation(price=_PRICE, marks={'XLM': _PRICE})
_null_obs = NULL.Observation(tick=0)
_forecast_obs = FORECAST.Observation(tick=0)
# The maker observes a BOOK, not a scalar -- which is why re-exporting sdex's Observation
# would both fail the check below and be wrong. A taker needs one price to compare a
# threshold against; a maker needs to know what is already resting where, because that is
# its queue position.
_maker_obs = MAKER.Observation(mid=_PRICE, bid=_PRICE * 0.9995, ask=_PRICE * 1.0005,
                               spread_bp=10.0, bid_depth_usd=1000.0,
                               ask_depth_usd=1000.0, cex_mid=_PRICE,
                               bids=[{'p': _PRICE * 0.9995, 'usd': 5.0}],
                               asks=[{'p': _PRICE * 1.0005, 'usd': 5.0}],
                               marks={'XLM': _PRICE})
check('the four domains have pairwise-unrelated observation types',
      len({type(_sdex_obs), type(_null_obs), type(_forecast_obs),
           type(_maker_obs)}) == 4)

# ============================================== 2. observation encode/decode round trip
#
# The quietest failure surface in the refactor: a decode mismatch makes revise_strategy
# exit non-zero, _run_revision return False, and every newcomer fall back to a mechanical
# tweak -- which reads in the log as an ordinary cycle. That is the exact shape of the bug
# that hid the dead revision layer for weeks.

for label, mod, obs in (('sdex', SDEX, _sdex_obs), ('null', NULL, _null_obs),
                        ('forecast', FORECAST, _forecast_obs),
                        ('sdex_maker', MAKER, _maker_obs)):
    encoded = mod.encode_observation(obs)
    # A str is the whole requirement: monitor passes argv as a list, so no shell sees it
    # and spaces are harmless. What is NOT allowed is returning a dict or a tuple, which
    # subprocess would reject with a confusing TypeError inside _run_revision.
    check(f'{label} encodes to a single argv token', isinstance(encoded, str),
          repr(encoded))
    decoded = mod.decode_observation(encoded)
    check(f'{label} observation survives the round trip', decoded is not None)
    check(f'{label} decode("") is None', mod.decode_observation('') is None)
    check(f'{label} decode(None) is None', mod.decode_observation(None) is None)
    check(f'{label} decode(garbage) is None', mod.decode_observation('not an obs') is None)

check('sdex argv 5 is still the bare price string, as before the refactor',
      SDEX.encode_observation(_sdex_obs) == str(_PRICE),
      SDEX.encode_observation(_sdex_obs))
check('sdex decodes a hand-typed price',
      SDEX.decode_observation('0.1666').price == 0.1666)
check('sdex round-trips the price exactly',
      SDEX.decode_observation(SDEX.encode_observation(_sdex_obs)).price == _PRICE)
check('sdex also accepts a structured observation',
      SDEX.decode_observation(json.dumps({'price': 0.2, 'marks': {}})).price == 0.2)

# The two branches of the old price_line, verbatim.
check('observation_line states the price as ground truth',
      SDEX.observation_line(_sdex_obs) ==
      f'Current XLM/USD price (fetched from CoinGecko by monitor.py moments ago, '
      f'this is ground truth -- not a historical or typical price): ${_PRICE}\n')
check('observation_line(None) is the NOT PROVIDED branch',
      SDEX.observation_line(None) ==
      'Current XLM/USD price: NOT PROVIDED for this cycle -- fetch it yourself '
      '(exec curl, or /opt/tools/price_feed.py) before setting any thresholds.\n')

# ==================================== 2b. the extra-asset stack is gone and stays gone
#
# Removed 2026-08-13. These are cheap and they are the check that notices a well-meaning
# emperor pass (or a revision with exec access) putting any of it back: every name below
# was a live entry point into multi-asset trading, and a partial restoration -- an
# injector with no verification gate, say -- is worse than either state.

for _gone in ('_assets_are_sane', '_inject_discovered_assets', '_inject_reflector_assets',
              '_next_candidate_assets', '_next_discovered_assets', '_next_reflector_assets',
              '_record_admission', '_leg_round_trip', 'VERIFIED_ASSETS_FILE',
              'ASSET_APPROVAL_TTL', 'REFLECTOR_INJECT_CHANCE', 'REFLECTOR_INJECT_COUNT'):
    check(f'domain_sdex.{_gone} is gone', not hasattr(SDEX, _gone))

check('sdex marks carry XLM and nothing else',
      list(SDEX.observe_population(SDEX.Observation(price=_PRICE), {}).marks) == ['XLM'])
check('prepare_live has nothing left to prepare',
      SDEX.prepare_live('nonexistent_strategy') == {})

import score as _score_check
for _gone in ('ILLIQUID_HAIRCUT', 'STALE_MARK_MAX_AGE'):
    check(f'score.{_gone} is gone', not hasattr(_score_check, _gone))

# sanitize_config's whole remaining job: delete the key wherever it is inherited from.
for _label, _payload in (('a populated list', [{'code': 'AQUA', 'issuer': 'GBNZ'}]),
                         ('an empty list', []),
                         ('a non-list', 'AQUA')):
    _d = _scratch({'name': 'X', 'schema_version': 2, 'buy_below': 0.1633,
                   'sell_above': 0.1699, 'trade_amount_usd': 10.0, 'assets': _payload})
    try:
        SDEX.sanitize_config(_d / 'config.json', _sdex_obs)
        _after = json.loads((_d / 'config.json').read_text())
        check(f'sanitize_config strips assets [{_label}]', 'assets' not in _after)
        check(f'sanitize_config keeps every other key [{_label}]',
              _after.get('buy_below') == 0.1633 and _after.get('trade_amount_usd') == 10.0,
              repr(_after))
    finally:
        shutil.rmtree(_d, ignore_errors=True)

# ================================================== 3. differential against the baseline

BASE = _load_baseline_monitor()

# A FAILURE, not a skip. Everything below this line is the reason this file exists, and a
# run that cannot find a baseline would otherwise print "ok - N checks passed" having
# verified almost nothing -- which is worse than a red run, because it reads as evidence.
check('a pre-refactor monitor.py was found to compare against', BASE is not None,
      f'searched for {", ".join(_PRE_REFACTOR_MARKERS)} in the monitor.py history of '
      + ' and '.join(f'{r}/{p}' for r, p in _layouts())
      + '; pin one with DOMAIN_BASELINE_COMMIT')

if BASE is None:
    skip('every differential check', 'no pre-refactor monitor.py found')
else:
    IN_CONTAINER = Path('/opt/tools').exists()

    # ---- the four gates, plus the composed verdict, over every fixture
    for label, cfg in _CONFIGS.items():
        # config_is_sane lost its fourth term (_assets_are_sane) with the extra-asset
        # removal, so it now diverges from the baseline on exactly the configs the
        # baseline rejected FOR their assets block and on no others. Branching on the
        # baseline's own asset verdict states that rule precisely, and keeps the check
        # environment-independent: outside the container _assets_are_sane could not
        # consult /opt/tools and passed everything, so there is nothing to diverge from.
        base_assets_ok = BASE._assets_are_sane(copy.deepcopy(cfg), _sdex_obs.marks)
        base_verdict = BASE._config_is_sane(copy.deepcopy(cfg), _PRICE,
                                            _sdex_obs.marks, name='X')
        new_verdict = SDEX.config_is_sane(copy.deepcopy(cfg), 'X', _sdex_obs)
        if base_assets_ok:
            same(f'config_is_sane [{label}]', base_verdict, new_verdict)
        else:
            differs(f'config_is_sane [{label}]', base_verdict, new_verdict,
                    'an assets block is no longer a reason to reject a whole revision; '
                    'sanitize_config deletes the key instead')
        same(f'_required_keys_are_sane [{label}]',
             BASE._required_keys_are_sane(copy.deepcopy(cfg), 'X'),
             SDEX._required_keys_are_sane(copy.deepcopy(cfg), 'X'))
        same(f'_thresholds_are_sane [{label}]',
             BASE._thresholds_are_sane(copy.deepcopy(cfg), _PRICE),
             SDEX._thresholds_are_sane(copy.deepcopy(cfg), _PRICE))
        same(f'_basis_gate_is_sane [{label}]',
             BASE._basis_gate_is_sane(copy.deepcopy(cfg)),
             SDEX._basis_gate_is_sane(copy.deepcopy(cfg)))
        # No price at all: repair_config and prepare_smoke_config both branch on this,
        # and a wrong answer here silently reverts every revised main.py.
        same(f'_thresholds_are_sane, no price [{label}]',
             BASE._thresholds_are_sane(copy.deepcopy(cfg), None),
             SDEX._thresholds_are_sane(copy.deepcopy(cfg), None))

    # ---- normalize_config: same return value AND same file on disk
    for label, cfg in _CONFIGS.items():
        old_dir, new_dir = _scratch(cfg), _scratch(cfg)
        try:
            same(f'normalize_config returns [{label}]',
                 BASE._normalize_config(old_dir / 'config.json', 'X'),
                 SDEX.normalize_config(new_dir / 'config.json', 'X'))
            same(f'normalize_config writes [{label}]',
                 (old_dir / 'config.json').read_text(),
                 (new_dir / 'config.json').read_text())
        finally:
            shutil.rmtree(old_dir, ignore_errors=True)
            shutil.rmtree(new_dir, ignore_errors=True)

    # ---- repair_config: same repair strings AND same file on disk.
    # Seeded, because _seed_band_half_bp picks with random.choice when regime is readable.
    for label, cfg in _CONFIGS.items():
        old_dir, new_dir = _scratch(cfg), _scratch(cfg)
        try:
            random.seed(1234)
            old_repairs = BASE._repair_config(old_dir / 'config.json', _PRICE, 'X')
            random.seed(1234)
            new_repairs = SDEX.repair_config(new_dir / 'config.json', 'X', _sdex_obs)
            same(f'repair_config reports [{label}]', old_repairs, new_repairs)
            same(f'repair_config writes [{label}]',
                 (old_dir / 'config.json').read_text(),
                 (new_dir / 'config.json').read_text())
        finally:
            shutil.rmtree(old_dir, ignore_errors=True)
            shutil.rmtree(new_dir, ignore_errors=True)

    # ---- seed_config / tweak_config: the two mechanical mutation paths.
    # These are what every unrevised newcomer gets, i.e. the control arm the revised
    # batches are compared against, so a divergence here quietly changes the experiment.
    for label, cfg in _CONFIGS.items():
        old_dir, new_dir = _scratch(cfg), _scratch(cfg)
        try:
            random.seed(4321)
            BASE.apply_seed_thresholds(old_dir / 'config.json', 'X', _PRICE)
            random.seed(4321)
            SDEX.seed_config(new_dir / 'config.json', 'X', _sdex_obs)
            # Modulo the retired key: every other key -- the seeded band, the carried
            # trade size, whatever knob a revision invented -- is still pinned exactly.
            same(f'seed_config writes, less the assets key [{label}]',
                 without_assets((old_dir / 'config.json').read_text()),
                 without_assets((new_dir / 'config.json').read_text()))
            check(f'seed_config writes no assets key [{label}]',
                  'assets' not in json.loads((new_dir / 'config.json').read_text()))
        finally:
            shutil.rmtree(old_dir, ignore_errors=True)
            shutil.rmtree(new_dir, ignore_errors=True)

        parent_dir = _scratch(cfg)
        old_dir, new_dir = _scratch({}), _scratch({})
        try:
            random.seed(9999)
            old_ok = BASE.apply_random_tweak(parent_dir / 'config.json',
                                             old_dir / 'config.json', 'X')
            random.seed(9999)
            new_ok = SDEX.tweak_config(parent_dir / 'config.json',
                                       new_dir / 'config.json', 'X')
            same(f'tweak_config returns [{label}]', old_ok, new_ok)
            same(f'tweak_config writes, less the assets key [{label}]',
                 without_assets((old_dir / 'config.json').read_text()),
                 without_assets((new_dir / 'config.json').read_text()))
            check(f'tweak_config writes no assets key [{label}]',
                  'assets' not in json.loads((new_dir / 'config.json').read_text()))
        finally:
            for d in (parent_dir, old_dir, new_dir):
                shutil.rmtree(d, ignore_errors=True)

    # ---- the unreadable-parent path, which is what routes a clone to a seeded config
    missing = Path(tempfile.mkdtemp(prefix='domain_selftest_')) / 'nope.json'
    same('tweak_config on a missing parent',
         BASE.apply_random_tweak(missing, missing.parent / 'a.json', 'X'),
         SDEX.tweak_config(missing, missing.parent / 'b.json', 'X'))
    bad = missing.parent / 'list.json'
    bad.write_text('[1, 2, 3]')
    same('tweak_config on a non-object parent',
         BASE.apply_random_tweak(bad, missing.parent / 'c.json', 'X'),
         SDEX.tweak_config(bad, missing.parent / 'd.json', 'X'))
    shutil.rmtree(missing.parent, ignore_errors=True)

    # ---- scoring, including the unreadable-state path that sorts to -inf
    for label, state in _STATES.items():
        d = _scratch({'name': 'X'})
        try:
            json.dump(state, open(d / 'state.json', 'w'))
            same(f'score [{label}]',
                 BASE.score_from_strategy_path(str(d), _PRICE, _sdex_obs.marks),
                 SDEX.score_path(str(d), _sdex_obs))
            # marks empty -> score_path passes None -> the XLM-only path, which is what
            # a cycle whose asset tooling was unavailable actually takes.
            same(f'score, no marks [{label}]',
                 BASE.score_from_strategy_path(str(d), _PRICE),
                 SDEX.score_path(str(d), SDEX.Observation(price=_PRICE, marks={})))
            # score() must default the XLM mark from obs.price the way the old
            # score_from_strategy_path did, or a cycle with no asset marks scores the
            # base leg at zero.
            import score as _score_mod
            same(f'score() defaults the XLM mark [{label}]',
                 _score_mod.compute_score_multi(copy.deepcopy(state),
                                                {'XLM': _PRICE}),
                 SDEX.score(copy.deepcopy(state),
                            SDEX.Observation(price=_PRICE, marks={})))
        finally:
            shutil.rmtree(d, ignore_errors=True)

    empty = _scratch({'name': 'X'})       # no state.json at all
    try:
        same('score with no state.json',
             BASE.score_from_strategy_path(str(empty), _PRICE),
             SDEX.score_path(str(empty), _sdex_obs))
        (empty / 'state.json').write_text('{not json')
        same('score with unreadable state.json',
             BASE.score_from_strategy_path(str(empty), _PRICE),
             SDEX.score_path(str(empty), _sdex_obs))
    finally:
        shutil.rmtree(empty, ignore_errors=True)

    # ---- config_signature: the dedup key select_parents ranks on.
    # The baseline's tuple is (buy, sell, size, asset_sig, basis_min_bp); the asset
    # element at index 3 went with the extra-asset stack, so the new tuple is the old one
    # with that position removed. Compared that way rather than dropped, because the
    # remaining four elements decide which parents select_parents treats as duplicates,
    # and a silent change there costs a revision slot per cycle.
    for label, cfg in _CONFIGS.items():
        d = _scratch(cfg)
        try:
            old_sig = BASE._config_signature({'path': str(d)})
            new_sig = SDEX.config_signature({'path': str(d)})
            same(f'config_signature, less the asset element [{label}]',
                 None if old_sig is None else old_sig[:3] + old_sig[4:], new_sig)
        finally:
            shutil.rmtree(d, ignore_errors=True)
    same('config_signature on a missing dir',
         BASE._config_signature({'path': '/nonexistent'}),
         SDEX.config_signature({'path': '/nonexistent'}))

    # ---- caps and the replay/importability gates.
    # caps() now records only the two XLM caps; the five non-base ones described legs
    # that no longer exist. stellar_trader still defines and enforces all seven -- it is
    # the money boundary and was deliberately not touched -- so the baseline still reads
    # them and the two XLM values must still agree exactly.
    _old_caps, _new_caps = BASE._stellar_caps(), SDEX.caps()
    if _old_caps is None or _new_caps is None:
        same('caps (both unavailable)', _old_caps, _new_caps)
    else:
        same('caps, the XLM pair that survived',
             {k: _old_caps[k] for k in ('max_trade_usd', 'max_daily_usd')}, _new_caps)
        check('caps no longer records the non-base caps',
              not any(k.endswith('_nonbase') or 'per_asset' in k or 'stuck' in k
                      for k in _new_caps),
              repr(sorted(_new_caps)))
    same('importability of a good main.py',
         BASE._importability_check('def decide(price, history, state, config):\n    return None\n'),
         SDEX.importability('def decide(price, history, state, config):\n    return None\n'))
    same('importability of a blind main.py',
         BASE._importability_check('import sys\nsys.path.append("/opt/tools")\n'
                                   'def decide(p, h, s, c):\n    return None\n'),
         SDEX.importability('import sys\nsys.path.append("/opt/tools")\n'
                            'def decide(p, h, s, c):\n    return None\n'))
    check('REPLAY_DAYS matches the old BACKTEST_GATE_DAYS',
          SDEX.REPLAY_DAYS == BASE.BACKTEST_GATE_DAYS,
          f'{SDEX.REPLAY_DAYS} != {BASE.BACKTEST_GATE_DAYS}')
    check('REPLAY_WINDOW reproduces the old gate message',
          SDEX.REPLAY_WINDOW == f'{BASE.BACKTEST_GATE_DAYS}d of real candles',
          SDEX.REPLAY_WINDOW)

    # ---- the smoke-test hooks, against the code they were cut out of
    for label, cfg in _CONFIGS.items():
        old_cfg, new_cfg = copy.deepcopy(cfg), copy.deepcopy(cfg)
        # This is the inline block main_py_is_sane used to run before the smoke run.
        if not BASE._thresholds_are_sane(old_cfg, _PRICE):
            old_cfg['buy_below'] = round(_PRICE * 0.98, 6)
            old_cfg['sell_above'] = round(_PRICE * 1.02, 6)
        same(f'prepare_smoke_config [{label}]',
             old_cfg, SDEX.prepare_smoke_config(new_cfg, _sdex_obs))

    check('MAIN_PY_IMPORTABILITY moved with its default',
          SDEX.MAIN_PY_IMPORTABILITY == BASE.MAIN_PY_IMPORTABILITY)

    # check_smoke_state's success value must be only the clause the harness appends, so
    # that "ran 120s, net worth 1000.00" comes back byte-identical.
    ok, detail = SDEX.check_smoke_state(_STATES['all cash'], _CONFIGS['healthy'], _sdex_obs)
    check('check_smoke_state returns a clause, not a sentence',
          ok and detail.startswith('net worth ') and 'ran ' not in detail, repr(detail))
    ok, detail = SDEX.check_smoke_state(_STATES['negative usd'], _CONFIGS['healthy'],
                                        _sdex_obs)
    check('check_smoke_state rejects a negative balance', not ok, repr(detail))
    ok, detail = SDEX.check_smoke_state(_STATES['zero'], _CONFIGS['healthy'], _sdex_obs)
    check('check_smoke_state rejects a zero net worth', not ok, repr(detail))

    # ---- check_replayable must never turn an internal failure into a rejection
    check('check_replayable is None when the gate is off',
          (lambda: (setattr(SDEX, 'MAIN_PY_IMPORTABILITY', 'off'),
                    SDEX.check_replayable('nonsense', None, 'X'),
                    setattr(SDEX, 'MAIN_PY_IMPORTABILITY', BASE.MAIN_PY_IMPORTABILITY))[1]
           )() is None)
    check('check_replayable passes a sighted main.py',
          SDEX.check_replayable('def decide(p, h, s, c):\n    return None\n',
                                None, 'X') is None)

    # ---- the population on disk, if there is one. Dozens to hundreds of real cases.
    state_file = domain.STATE_FILE
    if state_file.exists():
        try:
            population = json.loads(state_file.read_text())
        except Exception:
            population = {}
        for name, entry in list(population.items()):
            cfg_path = Path(entry.get('path', '')) / 'config.json'
            if not cfg_path.exists():
                continue
            try:
                cfg = json.load(open(cfg_path))
            except Exception:
                continue
            if not isinstance(cfg, dict):
                continue
            # Same two allowances as the fixture loop above, for the same reasons: the
            # baseline's asset verdict decides whether config_is_sane may diverge, and
            # config_signature is compared with the baseline's asset element removed.
            # This loop runs over the REAL population, so it is the check that would
            # actually have caught a lineage still carrying a declared leg -- roughly a
            # dozen did at removal time.
            if BASE._assets_are_sane(copy.deepcopy(cfg), _sdex_obs.marks):
                same(f'live config_is_sane [{name}]',
                     BASE._config_is_sane(copy.deepcopy(cfg), _PRICE, _sdex_obs.marks,
                                          name=name),
                     SDEX.config_is_sane(copy.deepcopy(cfg), name, _sdex_obs))
            else:
                differs(f'live config_is_sane [{name}]',
                        BASE._config_is_sane(copy.deepcopy(cfg), _PRICE, _sdex_obs.marks,
                                             name=name),
                        SDEX.config_is_sane(copy.deepcopy(cfg), name, _sdex_obs),
                        'an assets block no longer rejects a config')
            _old_sig = BASE._config_signature(entry)
            same(f'live config_signature, less the asset element [{name}]',
                 None if _old_sig is None else _old_sig[:3] + _old_sig[4:],
                 SDEX.config_signature(entry))
            same(f'live score [{name}]',
                 BASE.score_from_strategy_path(entry['path'], _PRICE, _sdex_obs.marks),
                 SDEX.score_path(entry['path'], _sdex_obs))
            same(f'live activity [{name}]',
                 BASE.trade_stats(name), SDEX.activity(name))
            same(f'live turnover [{name}]',
                 BASE.turnover_stats(name), SDEX.turnover_stats(name))
            same(f'live activity_log_path [{name}]',
                 BASE.trade_log_path(name), SDEX.activity_log_path(name))
            same(f'live can_execute_live [{name}]',
                 BASE.main_py_calls_execute_trade(name), SDEX.can_execute_live(name))
    else:
        skip('the real-population differential', f'{state_file} does not exist')

# =============================================== 4. the revision prompt, differentially

CUR_MA = _load_master_agent()
BASE_MA = _load_master_agent(_BASELINE) if _BASELINE else None
if CUR_MA is None:
    skip('prompt checks', 'could not load master-agent.py from disk')
elif BASE_MA is None:
    skip('prompt differential', f'could not load master-agent.py at {BASELINE_COMMIT}')
else:
    # There used to be a same('REVISION_SYSTEM_PROMPT is byte-identical to the
    # baseline', ...) pair here, proving the 2026 domain-plugin refactor (hardcoded sdex
    # text -> _build_sdex_revision_system_prompt()) did not alter the prompt itself. That
    # was a one-time proof about THAT refactor, not a promise the wording would never
    # change again -- and it was retired 2026-08-11 when the prompt was deliberately
    # rewritten for a token-diet pass (see the "freeze was lifted" comment above
    # _build_sdex_revision_system_prompt in master-agent.py). Keeping it would fail this
    # self-test forever for a change that was intentional; the checks below it, which
    # verify every number the prompt states still matches the module that enforces it,
    # are the ones that still matter and do not depend on exact wording.
    if not Path('/opt/tools').exists():
        check('the baseline prompt hash matches the recorded constant',
              hashlib.sha256(BASE_MA.REVISION_SYSTEM_PROMPT.encode()).hexdigest()
              == BASELINE_PROMPT_SHA)
    # Every fact the prompt states must still come from the module that enforces it.
    facts = CUR_MA._FACTS
    same('prompt haircut', BASE_MA.score.UNREALIZED_HAIRCUT, facts['unrealized_haircut'])
    same('prompt XLM round trip', BASE_MA._XLM_RT_BP, facts['xlm_round_trip_bp'])
    same('prompt max trade', BASE_MA._MAX_TRADE_USD, facts['max_trade_usd'])
    # The baseline also stated a non-base round trip and a non-base per-trade cap. Both
    # described the extra-asset legs and went with them; the prompt no longer mentions
    # either, so prompt_facts must not still be computing them.
    check('prompt_facts no longer states the non-base numbers',
          'nonbase_round_trip_bp' not in facts and 'max_trade_usd_nonbase' not in facts,
          repr(sorted(facts)))
    check('ROLE_* are no longer hand-duplicated',
          CUR_MA.ROLE_REFINE is domain.ROLE_REFINE
          and CUR_MA.ROLE_EXPLORE is domain.ROLE_EXPLORE)
    check('revise-strategy takes six positional argv and an optional prompt file',
          CUR_MA.revise_strategy.__code__.co_argcount == 7
          and CUR_MA.revise_strategy.__defaults__[-1] == '')
    _msgs, _role, _ = CUR_MA._compose_revision_messages(
        'nosuch', 'nosuch', '1000', '{"nosuch": 1000}', '', domain.ROLE_INPLACE)
    check('an in-place revision is not turned into an explore',
          _role == domain.ROLE_INPLACE and 'IN-PLACE' in _msgs[-1]['content'])
    check('an in-place revision opens a fresh conversation',
          [m['role'] for m in _msgs] == ['system', 'user'])

# ============================== 5. the loop, driven against a domain with no money in it
#
# The assertion nothing else can make: monitor.py's real smoke-test harness, over a domain
# that has no price, no order book and no caps. If an sdex assumption is left in the loop,
# this is what finds it.

import monitor

# The wiring, not just the value: monitor must READ these from the domain rather than
# keep its own literal. Both were flat constants in monitor.py once, and a revision pass
# that "tidied" either back to a number would restore the exact bug each was split out to
# fix -- silently, because a leaderboard sorted on a 3h idle rule looks completely normal.
# Guarded on the env vars, which deliberately override and would make this a false failure.
if 'IDLE_GRACE_S' not in os.environ:
    check('monitor takes IDLE_GRACE_S from the domain',
          monitor.IDLE_GRACE_S == monitor.DOMAIN.IDLE_GRACE_S,
          f'{monitor.IDLE_GRACE_S} vs {monitor.DOMAIN.IDLE_GRACE_S}')
if 'YOUNG_GRACE_S' not in os.environ:
    check('monitor takes YOUNG_GRACE_S from the domain',
          monitor.YOUNG_GRACE_S == monitor.DOMAIN.RANK_GRACE_S,
          f'{monitor.YOUNG_GRACE_S} vs {monitor.DOMAIN.RANK_GRACE_S}')

_real_domain = monitor.DOMAIN
monitor._strategy_python = lambda: sys.executable     # no strat_manager outside /opt
monitor.SMOKE_TEST_SECONDS = int(os.environ['SMOKE_TEST_SECONDS'])

_LIVE_MAIN = '''import json
import time

def decide(round_no, flips, state, config):
    return 1

def main():
    state = {'picks': 0}
    json.dump(state, open('state.json', 'w'))
    while True:
        time.sleep(1)
        state['picks'] += 1
        json.dump(state, open('state.json', 'w'))

if __name__ == '__main__':
    main()
'''
_DEAD_MAIN = 'def decide(r, f, s, c):\n    return 1\n'          # no loop; exits at once
_BROKEN_MAIN = 'def decide(r, f, s, c)\n    return 1\n'          # syntax error

for label, source, expect_ok in (('a running main.py', _LIVE_MAIN, True),
                                 ('a main.py that exits', _DEAD_MAIN, False),
                                 ('a main.py that will not parse', _BROKEN_MAIN, False)):
    monitor.DOMAIN = NULL
    d = _scratch({'name': 'nulltest', 'lookback': 1})
    try:
        (d / 'main.py').write_text(source)
        ok, reason = monitor.main_py_is_sane(d, 'nulltest', _null_obs)
        check(f'null domain: the smoke harness accepts {label}' if expect_ok
              else f'null domain: the smoke harness rejects {label}',
              ok is expect_ok, reason)
        if expect_ok:
            check('null domain: the harness formats the domain clause',
                  reason.startswith(f'ran {monitor.SMOKE_TEST_SECONDS}s, ')
                  and 'picks' in reason, reason)
    finally:
        monitor.DOMAIN = _real_domain
        shutil.rmtree(d, ignore_errors=True)

# The rest of the genome path, against the same money-free domain.
monitor.DOMAIN = NULL
try:
    d = _scratch({'lookback': 0})
    try:
        cfg_path = d / 'config.json'
        check('null domain: normalize_config fills its own keys',
              NULL.normalize_config(cfg_path, 'nulltest') is True)
        check('null domain: repair_config clamps its own knob',
              len(NULL.repair_config(cfg_path, 'nulltest', _null_obs)) == 1)
        cfg = json.load(open(cfg_path))
        check('null domain: config_is_sane accepts the repaired config',
              NULL.config_is_sane(cfg, 'nulltest', _null_obs) is True, json.dumps(cfg))
        check('null domain: config_is_sane rejects a name mismatch',
              NULL.config_is_sane(cfg, 'someone_else', _null_obs) is False)
        NULL.seed_config(cfg_path, 'nulltest', _null_obs)
        check('null domain: seed_config writes a sane config',
              NULL.config_is_sane(json.load(open(cfg_path)), 'nulltest', _null_obs))
        child = d / 'child.json'
        check('null domain: tweak_config mutates a parent',
              NULL.tweak_config(cfg_path, child, 'child') is True)
        check('null domain: the mutation is sane',
              NULL.config_is_sane(json.load(open(child)), 'child', _null_obs))
        check('null domain: replay returns the contract shape',
              set(NULL.replay(d)) >= {'trades', 'beats_null'})
        check('null domain: replay is None on an unreadable dir',
              NULL.replay('/nonexistent') is None)
        check('null domain: caps() is None and nothing minds', NULL.caps() is None)
        check('null domain: can_execute_live fails closed',
              NULL.can_execute_live('nulltest')[0] is False)
        # select_parents and the reporters must not touch an sdex concept either.
        perf = [('a', 1001.0), ('b', 1000.0)]
        state = {'a': {'path': str(d)}, 'b': {'path': str(d)}}
        monitor.select_parents(perf, state, 2)
        monitor.print_idle_report(perf, state, {'a': 1, 'b': 0}, _null_obs)
        NULL.report_activity(perf, 8)
        check('null domain: the loop reporters run', True)
    finally:
        shutil.rmtree(d, ignore_errors=True)
finally:
    monitor.DOMAIN = _real_domain

# ------------------------------------------- revising a strategy in place (once.sh --strategy)
#
# Driven end to end with the model, strat_manager and the registry faked, and real git: the
# promise under test is that every way out leaves either gated new code or the old version,
# with state.json as it was.

import prompt_file

_pf = Path(tempfile.mkdtemp(prefix='promptfile_'))
try:
    prompt_file.write(_pf / 'p', 'be good\n\n# x', 'do ```this```')
    check('prompt file round-trips', prompt_file.read(_pf / 'p') == ('be good\n\n# x', 'do ```this```'))
    for _label, _text in (('a missing marker', f'{prompt_file.SYSTEM_MARK}\na\n'),
                          ('an empty task', f'{prompt_file.SYSTEM_MARK}\na\n{prompt_file.TASK_MARK}\n')):
        (_pf / 'p').write_text(_text)
        try:
            prompt_file.read(_pf / 'p')
            _raised = False
        except ValueError:
            _raised = True
        check(f'prompt file with {_label} is refused', _raised)
finally:
    shutil.rmtree(_pf, ignore_errors=True)


def _drive_inplace(revision, *, live=False, survives=True, running=True, prompt_text=None,
                   verdict=None):
    """Run monitor.revise_in_place over a scratch strategy. Returns what is left of it.
    `verdict` stands in for the replay of its decisions, which needs real history."""
    root = Path(tempfile.mkdtemp(prefix='inplace_'))
    d = root / 's1'
    d.mkdir()
    (d / 'main.py').write_text(_LIVE_MAIN)
    (d / 'config.json').write_text(json.dumps({'name': 's1', 'lookback': 1}))
    (d / '.gitignore').write_text('state.json\n.strategy-revision-history.json\n')
    git = lambda *a: subprocess.run(
        ['git', '-c', 'user.name=t', '-c', 'user.email=t@localhost', '-C', str(d), *a],
        capture_output=True, text=True, check=True).stdout.strip()
    git('init', '-q', '-b', 'orig')
    git('add', '-A')
    git('commit', '-qm', 'one')
    # Uncommitted work, which must survive a failed revision too.
    (d / 'config.json').write_text(json.dumps({'name': 's1', 'lookback': 3}))
    (d / 'state.json').write_text('{"picks": 41}')
    registry = {'s1': {'path': str(d), 'status': 'running' if running else 'stopped', 'pid': 1}}
    calls = []
    real_run = subprocess.run

    def fake_run(cmd, *a, **k):
        if cmd[0] == '/opt/strat_manager.py':
            calls.append(cmd[1])
            if cmd[1] in ('start', 'stop'):
                registry['s1']['status'] = 'running' if cmd[1] == 'start' else 'stopped'
            return subprocess.CompletedProcess(cmd, 0, '', '')
        if 'dump-revision-prompt' in cmd:
            return subprocess.CompletedProcess(cmd, 0, 'dumped', '')
        return real_run(cmd, *a, **k)

    def fake_revision(*a, **k):
        check('in place: the strategy is stopped before the model starts', calls[-1:] == ['stop']
              or not running, repr(calls))
        return revision(d, git)

    def fake_running(name, settle_s=0):
        up = registry['s1']['status'] == 'running'
        return up and (survives or not settle_s or 'revised_at' not in registry['s1'])

    patches = dict(
        DOMAIN=NULL, load_state=lambda: copy.deepcopy(registry),
        save_state=lambda st: (registry.clear(), registry.update(copy.deepcopy(st))),
        load_live_strategy=lambda: {'name': 's1'} if live else None,
        _run_revision=fake_revision, _strategy_is_running=fake_running,
        _run_smoke_retry=lambda *a, **k: False,
        _why_not_worth_running=lambda *a: verdict,
        INPLACE_PROMPT_FILE=root / 'prompt.md',
        subprocess=types.SimpleNamespace(**{**vars(subprocess), 'run': fake_run}))
    saved = {k: getattr(monitor, k) for k in patches}
    handlers = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        for k, v in patches.items():
            setattr(monitor, k, v)
        rc = monitor.revise_in_place('s1', yes=True, prompt_text=prompt_text)
        return types.SimpleNamespace(
            rc=rc, calls=calls, entry=registry['s1'], branch=git('branch', '--show-current'),
            dirty=git('status', '--porcelain'), main=(d / 'main.py').read_text(),
            config=json.loads((d / 'config.json').read_text()),
            state=(d / 'state.json').read_text(), extra=(d / 'extra.py').exists())
    finally:
        for k, v in saved.items():
            setattr(monitor, k, v)
        for s, h in handlers.items():
            signal.signal(s, h)
        shutil.rmtree(root, ignore_errors=True)


def _rev_good(d, git):
    git('checkout', '-qb', 'auto/x')
    (d / 'main.py').write_text(_LIVE_MAIN.replace('return 1', 'return 0'))
    (d / 'config.json').write_text(json.dumps({'name': 'renamed', 'lookback': 5}))
    (d / 'state.json').write_text('{"picks": 9999}')
    git('commit', '-qam', 'mine')
    return True


def _rev_broken(d, git):
    # Commits to the original branch, then leaves it: both have to be undone.
    (d / 'main.py').write_text(_BROKEN_MAIN)
    (d / 'extra.py').write_text('x = 1\n')
    (d / 'state.json').unlink()
    git('commit', '-qam', 'bad')
    git('checkout', '-qb', 'auto/y')
    return True


def _rev_interrupted(d, git):
    (d / 'main.py').write_text('half')
    raise KeyboardInterrupt


_r = _drive_inplace(_rev_good)
check('in place: a good revision is kept', _r.rc == 0 and 'return 0' in _r.main
      and _r.config == {'name': 's1', 'lookback': 5} and not _r.dirty, repr(_r))
check('in place: state.json is the one from before', _r.state == '{"picks": 41}', _r.state)
check('in place: a good revision is started and stamped',
      _r.calls[-1] == 'start' and _r.entry['revision_started_at'] <= _r.entry['revised_at'], repr(_r))

for _label, _rev, _kw in (
        ('a revision that fails its checks', _rev_broken, {}),
        ('a revision the model abandoned', lambda d, git: _rev_broken(d, git) and False, {}),
        ('an interrupted revision', _rev_interrupted, {}),
        ('a revision that is no better', _rev_good, {'verdict': 'is no better'}),
        ('a revision that dies on restart', _rev_good, {'survives': False})):
    _r = _drive_inplace(_rev, **_kw)
    check(f'in place: {_label} leaves the old version running',
          _r.rc == 1 and _r.main == _LIVE_MAIN and _r.config == {'name': 's1', 'lookback': 3}
          and _r.state == '{"picks": 41}' and _r.branch == 'orig' and not _r.dirty
          and not _r.extra and _r.entry['status'] == 'running' and _r.calls[-1] == 'start'
          and 'revised_at' not in _r.entry, repr(_r))

_r = _drive_inplace(lambda d, git: True)
check('in place: finding no improvement keeps the old version and exits 0',
      _r.rc == 0 and _r.main == _LIVE_MAIN and _r.branch == 'orig' and _r.calls[-1] == 'start'
      and 'revised_at' not in _r.entry, repr(_r))
_r = _drive_inplace(_rev_broken, running=False)
check('in place: a strategy that was stopped stays stopped after a failure',
      _r.rc == 1 and 'start' not in _r.calls, repr(_r.calls))
_r = _drive_inplace(_rev_good, live=True)
check('in place: the live strategy is refused before anything is stopped',
      _r.rc == 1 and 'stop' not in _r.calls, repr(_r.calls))

_r = _drive_inplace(_rev_good, prompt_text='no markers')
check('in place: an unusable edited prompt is refused before anything is stopped',
      _r.rc == 1 and 'stop' not in _r.calls, repr(_r.calls))

# The web UI: what it lets through, over real HTTP, and what its reader will open.
import http.client
import threading
import web_ui
import web_ui_worker as _WW
_ui = Path(tempfile.mkdtemp(prefix='webui_'))
_ui_saved = (web_ui.Handler.token, web_ui.fast, web_ui.running_monitor, web_ui.ENV_FILE,
             _WW.STATE_FILE, _WW.TRADES, web_ui.subprocess)
_ui_server = web_ui.ThreadingHTTPServer(('127.0.0.1', 0), web_ui.Handler)
try:
    threading.Thread(target=_ui_server.serve_forever, daemon=True).start()
    _ran = []
    web_ui.Handler.token = 'sesame'
    web_ui.fast = types.SimpleNamespace(ask=lambda op, **k: {'names': ['s1', 's2'], 'live': 's2'})
    web_ui.running_monitor = lambda: None
    web_ui.subprocess = types.SimpleNamespace(
        DEVNULL=subprocess.DEVNULL,
        run=lambda cmd, **k: _ran.append(cmd[1:]) or types.SimpleNamespace(returncode=0, stdout='ok',
                                                                           stderr=''))

    def _http(method, path, body=None, cookie='sesame', header='1'):
        c = http.client.HTTPConnection('127.0.0.1', _ui_server.server_port, timeout=10)
        c.request(method, path, None if body is None else json.dumps(body),
                  {'Cookie': f'{web_ui.COOKIE}={cookie}', **({'X-SSR-UI': header} if header else {})})
        r = c.getresponse()
        r.read()
        c.close()
        return r.status

    check('web UI: only the token signs in', [_http('GET', '/', cookie='x'), _http('GET', '/?token=x', cookie='x'),
          _http('GET', '/?token=sesame', cookie='x'), _http('GET', '/')] == [401, 401, 303, 200])
    check('web UI: a POST needs the token and the header',
          [_http('POST', '/api/stop', {'name': 's1'}, cookie='x'),
           _http('POST', '/api/stop', {'name': 's1'}, header=None)] == [401, 403] and not _ran)
    check('web UI: unknown names, options and the live strategy are refused',
          [_http('POST', '/api/stop', {'name': n}) for n in ('nope', '--all', '../s1', None, 's2')]
          == [404, 400, 400, 400, 409] and not _ran, repr(_ran))
    check('web UI: stop goes through strat_manager',
          _http('POST', '/api/stop', {'name': 's1'}) == 200
          and _http('POST', '/api/stop', {'name': 's2', 'live_ok': True}) == 200
          and _ran == [['stop', 's1'], ['stop', 's2']], repr(_ran))

    web_ui.ENV_FILE = _ui / 'env.sh'
    web_ui.ENV_FILE.write_text('export A=1\nexport MASTER_AGENT_MODEL=gpt\nexport B=2\n')
    web_ui.set_model('glm')
    try:
        web_ui.set_model('glm;id')
        _bad = True
    except web_ui.Refused:
        _bad = False
    check('web UI: the model is changed in env.sh and nothing else is', not _bad
          and web_ui.ENV_FILE.read_text() == 'export A=1\nexport MASTER_AGENT_MODEL=glm\nexport B=2\n')

    _d = _ui / 's1'
    _d.mkdir()
    (_ui / 'secret').write_text('SECRET')
    (_d / 'main.py').write_text('print(1)')
    subprocess.run(['git', 'init', '-q', str(_d)], check=True)
    (_d / 'leak').symlink_to(_ui / 'secret')
    (_d / 'sub').symlink_to(_ui)
    _WW.STATE_FILE, _WW.TRADES = _ui / 'state.json', _ui / 'trades'
    _WW.TRADES.mkdir()
    _WW.STATE_FILE.write_text(json.dumps({'s1': {'path': str(_d)}}))
    (_WW.TRADES / 's1.log').symlink_to(_ui / 'secret')

    def _refuses(fn, *a):
        try:
            fn(*a)
        except Exception:
            return True
        return False
    check('web UI: the reader lists and opens only real files of the strategy',
          _WW.files('s1') == ['main.py'] and _WW.file('s1', 'main.py')['text'] == 'print(1)'
          and all(_refuses(_WW.file, 's1', f) for f in ('leak', 'sub/secret', '../secret', '.git/config'))
          and _refuses(_WW.log, 's1', 'activity') and _refuses(_WW.runlog, '../env.sh')
          and _refuses(_WW.diff, 's1', '--output=x'), repr(_WW.files('s1')))
finally:
    _ui_server.shutdown()
    _ui_server.server_close()
    (web_ui.Handler.token, web_ui.fast, web_ui.running_monitor, web_ui.ENV_FILE,
     _WW.STATE_FILE, _WW.TRADES, web_ui.subprocess) = _ui_saved
    shutil.rmtree(_ui, ignore_errors=True)

# same_decisions: the case that prompted it was a tie-break added to a majority of 11.
_MAJ = """def decide(round_no, flips, state, config):
    got = [flips[round_no - j] for j in range(1, 12) if round_no - j in flips]
    return 1 if 2 * sum(got) %s len(got) else 0
"""
_sd = Path(tempfile.mkdtemp(prefix='samedec_'))
_sd_flips, _sd_run = NULL.FLIPS_PATH, monitor.DOMAIN
try:
    _rng = random.Random(1)
    NULL.FLIPS_PATH = _sd / 'flips.jsonl'
    NULL.FLIPS_PATH.write_text(''.join(json.dumps({'round': i, 'flip': _rng.randint(0, 1)}) + '\n'
                                       for i in range(1000)))
    for _n, _src in (('ge', _MAJ % '>='), ('gt', _MAJ % '>'),
                     ('one', 'def decide(r, f, s, c):\n    return 1\n'),
                     ('bad', 'def decide(\n')):
        (_sd / _n).mkdir()
        (_sd / _n / 'main.py').write_text(_src)
        (_sd / _n / 'config.json').write_text('{}')
    check('same_decisions sees through a tie-break that never fires',
          NULL.same_decisions(_sd / 'ge', _sd / 'gt') is True)
    check('same_decisions tells different rules apart',
          NULL.same_decisions(_sd / 'ge', _sd / 'one') is False)
    check('same_decisions has no verdict on code that will not load',
          NULL.same_decisions(_sd / 'ge', _sd / 'bad') is None)
    # And through monitor, from a commit and a working tree.
    _g = lambda *a: subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@localhost',
                                    '-C', str(_sd / 'ge'), *a], capture_output=True, text=True,
                                   check=True).stdout.strip()
    _g('init', '-q'); _g('add', '-A'); _g('commit', '-qm', 'one')
    monitor.DOMAIN = NULL
    for _src, _want in ((_MAJ % '>', True), ('def decide(r, f, s, c):\n    return 1\n', False)):
        (_sd / 'ge' / 'main.py').write_text(_src)
        check(f'monitor rejects a revision only if no decision changed ({_want})',
              monitor._decides_as_before(_sd / 'ge', 'x', _g('rev-parse', 'HEAD')) is _want)

    # duplicate_of: the case that prompted it was an explore that shipped another's rule.
    _LAG = 'def decide(r, f, s, c):\n    return f.get(r - 3, 1)%s\n'
    for _n, _src in (('maj', _MAJ % '>='), ('lag', _LAG % ''),
                     ('near', _LAG % ' if r % 200 else 1 - f.get(r - 3, 1)'),
                     ('far', _LAG % ' if r % 20 else 1 - f.get(r - 3, 1)'),
                     ('idle', 'def decide(r, f, s, c):\n    return None\n')):
        (_sd / _n).mkdir()
        (_sd / _n / 'main.py').write_text(_src)
        (_sd / _n / 'config.json').write_text('{}')
    _pop = {n: _sd / n for n in ('one', 'maj', 'bad', 'idle', 'lag')}
    check('duplicate_of names the strategy that was copied, past ones that will not load',
          NULL.duplicate_of(_sd / 'lag', _pop) == ('lag', 1.0))
    check('duplicate_of catches a near copy (0.5% of rounds differ)',
          (NULL.duplicate_of(_sd / 'near', _pop) or [None])[0] == 'lag')
    check('duplicate_of lets a 5% difference through', NULL.duplicate_of(_sd / 'far', _pop) is None)
    check('duplicate_of has no verdict on a newcomer that will not load or never picks',
          NULL.duplicate_of(_sd / 'bad', _pop) is None
          and NULL.duplicate_of(_sd / 'idle', _pop) is None)

    # improvement: the case that prompted it was a rule searched for on the rounds it was
    # then reported on. `real` is right on three rounds in four, `luck` only on the newest.
    _all = [json.loads(x) for x in NULL.FLIPS_PATH.read_text().splitlines()]
    for r in _all[500:]:
        r['flip'] = r['flip'] if r['round'] % 4 == 0 else _all[r['round'] - 5]['flip']
    NULL.FLIPS_PATH.write_text(''.join(json.dumps(r) + '\n' for r in _all))
    _new30 = {r['round']: r['flip'] for r in _all[-40:]}
    for _n, _src in (('real', 'def decide(r, f, s, c):\n    return f.get(r - 5, 1)\n'),
                     ('luck', f'T = {_new30}\ndef decide(r, f, s, c):\n'
                              f'    return T.get(r, 1 if r % 9 else 0)\n'),
                     ('half', 'def decide(r, f, s, c):\n    return 1 if r % 2 else None\n')):
        (_sd / _n).mkdir()
        (_sd / _n / 'main.py').write_text(_src)
        (_sd / _n / 'config.json').write_text('{}')
    _imp = lambda a, b: (NULL.improvement(_sd / a, _sd / b) or [None])[0]
    check('improvement accepts a rule that is really better', _imp('one', 'real') is True)
    check('improvement rejects a worse one', _imp('real', 'one') is False)
    check('improvement rejects one that is good on the newest rounds only',
          _imp('one', 'luck') is False, NULL.improvement(_sd / 'one', _sd / 'luck'))
    check('improvement counts a skipped round as neither right nor wrong',
          _imp('half', 'real') is True and _imp('half', 'idle') is None)
    check('improvement has no verdict on code that will not load', _imp('one', 'bad') is None)
    _g('checkout', '-q', '--', '.')
    _old_head = _g('rev-parse', 'HEAD')
    for _src, _want in (('real', None), ('one', 'is not measurably better')):
        (_sd / 'ge' / 'main.py').write_text((_sd / _src / 'main.py').read_text())
        _why = monitor._why_not_worth_running(_sd / 'ge', 'x', _old_head, monitor.ROLE_REFINE)
        check(f'monitor asks the domain whether a revision is better ({_src})',
              _why is None if _want is None else _want in (_why or ''), _why)

    _sd_state = monitor.load_state
    _gate_saved = (monitor._decides_as_before, monitor.main_py_is_sane)
    try:
        monitor._decides_as_before = lambda *a: False
        monitor.main_py_is_sane = lambda *a, **k: (True, 'stub')
        (_sd / 'new').mkdir()
        (_sd / 'new' / 'main.py').write_text(_LAG % '')
        (_sd / 'new' / 'config.json').write_text('{"name": "new", "lookback": 1}')
        def _gate(role, status):
            monitor.load_state = lambda: {
                'lag': {'path': str(_sd / 'lag'), 'status': status},
                'new': {'path': str(_sd / 'new'), 'status': 'running'}}
            return monitor._gate_strategy(_sd / 'new', 'new', {}, 'x', True, True, role=role)
        check('gate: an explore that copies a running strategy is unrevised',
              _gate(monitor.ROLE_EXPLORE, 'running') is False)
        check('gate: a stopped strategy may be reinvented',
              _gate(monitor.ROLE_EXPLORE, 'stopped') is True)
        check('gate: a refine is not held to it', _gate(monitor.ROLE_REFINE, 'running') is True)
    finally:
        monitor.load_state = _sd_state
        monitor._decides_as_before, monitor.main_py_is_sane = _gate_saved
finally:
    NULL.FLIPS_PATH, monitor.DOMAIN = _sd_flips, _sd_run
    shutil.rmtree(_sd, ignore_errors=True)

# The monthly cap on cloud revisions.
import revision_budget as _RB
_rb_dir2 = Path(tempfile.mkdtemp(prefix='budget_'))
_rb_saved2 = (_RB.USAGE_FILE, os.environ.get('REVISION_CAP_PER_MONTH'))
try:
    _RB.USAGE_FILE = _rb_dir2 / 'usage.json'
    os.environ['REVISION_CAP_PER_MONTH'] = '12'
    _gpt, _glm = 'gpt-oss:120b-cloud', 'glm-5.3-flash:cloud'
    check('budget: an untouched month allows both', _RB.check(_gpt)[0] and _RB.check(_glm)[0])
    for _m in (_glm, _gpt, 'qwen4'):
        _RB.charge(_m)
    check('budget: glm counts 10, gpt 1, local 0',
          list(json.loads(_RB.USAGE_FILE.read_text()).values()) == [11])
    check('budget: beam counts 2', _RB.units('beam:cloud') == 2)
    check('budget: refuses what would pass the cap, allows what fits',
          not _RB.check(_glm)[0] and _RB.check(_gpt)[0] and _RB.check('qwen4')[0])
    _RB.USAGE_FILE.write_text('{"2000-01": 999}')
    check('budget: an earlier month does not count', _RB.check(_glm)[0])
    _RB.USAGE_FILE.write_text('garbage')
    check('budget: an unreadable count refuses', not _RB.check(_gpt)[0])
    os.environ['REVISION_CAP_PER_MONTH'] = 'off'
    check('budget: off means no cap', _RB.check(_glm)[0])
    if CUR_MA is not None:
        check('budget: every nickname the loop can use is priced or treated as expensive',
              all(_RB.units(m) >= 1 or not CUR_MA._is_cloud_model(m)
                  for m in CUR_MA.MODEL_NICKNAMES.values()))
finally:
    _RB.USAGE_FILE = _rb_saved2[0]
    if _rb_saved2[1] is None:
        os.environ.pop('REVISION_CAP_PER_MONTH', None)
    else:
        os.environ['REVISION_CAP_PER_MONTH'] = _rb_saved2[1]
    shutil.rmtree(_rb_dir2, ignore_errors=True)

# What the old code did is not a track record for the new code.
_log = Path(tempfile.mkdtemp(prefix='since_')) / 's1.log'
_log.write_text(''.join(json.dumps({'timestamp': float(t)}) + '\n'
                        for t in range(1000, 101000, 1000)))
_fake = types.SimpleNamespace(**{**vars(NULL), 'can_execute_live': lambda n: (True, ''),
                                 'activity_log_path': lambda n: _log,
                                 'activity': lambda n: (100, 1000.0, 100000.0)})
_saved = {k: getattr(monitor, k) for k in ('DOMAIN', 'load_state', 'MIN_LIVE_TRADES', 'MIN_LIVE_AGE_S')}
try:
    monitor.DOMAIN, monitor.MIN_LIVE_TRADES, monitor.MIN_LIVE_AGE_S = _fake, 20, 7200
    for _since, _want in ((None, True), (95000.0, False), (50000.0, True)):
        monitor.load_state = lambda: {'s1': {'revision_started_at': _since} if _since else {}}
        _ok, _why = monitor.qualifies_for_live('s1', monitor.MIN_LIVE_SCORE + 1)
        check(f'promotion counts activity since the revision (since={_since})', _ok is _want, _why)
finally:
    for _k, _v in _saved.items():
        setattr(monitor, _k, _v)
    shutil.rmtree(_log.parent, ignore_errors=True)
try:
    _age = monitor.strategy_age_s({'path': '/nonexistent', 'revised_at': time.time() - 100})
    check('the grace period starts over at an in-place revision', 99 <= _age < 110, repr(_age))
except ImportError as _e:
    skip('grace period after an in-place revision', str(_e))

# The null game itself: the recorder judges before it publishes, refuses late picks, and
# the domain scores from its judgments alone. Driven against a scratch directory with the
# real recorder module (from /opt/private in the container, ../tools beside a checkout).
# Deliberately blind to HOW flips are generated: that is null_recorder.py's secret, so
# these checks use only what it publishes and judges, and survive a change of algorithm.
_rec_path = next((p for p in (Path('/opt/private/null_recorder.py'),
                              Path(__file__).resolve().parent.parent / 'tools' / 'null_recorder.py')
                  if p.exists()), None)
if _rec_path is None:
    check('null game: null_recorder.py is deployed', False, 'not in /opt/private or ../tools')
else:
    _spec = importlib.util.spec_from_file_location('null_recorder_selftest', _rec_path)
    _rec_mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_rec_mod)
    _g = Path(tempfile.mkdtemp(prefix='nullgame_'))
    _saved = (NULL.NULL_DIR, NULL.FLIPS_PATH, NULL.JUDGED_DIR)
    try:
        rec = _rec_mod.Recorder(_g / 'null', _g / 'trades', _g / 'secret')
        check('null game: a secret file, if the recorder keeps one, is 0600',
              not (_g / 'secret').exists()
              or oct((_g / 'secret').stat().st_mode & 0o777) == '0o600')
        first = rec.next_round
        log = _g / 'trades' / 'gametest.log'
        log.write_text(json.dumps({'round': first, 'pick': 1}) + '\n'
                       + json.dumps({'round': first, 'pick': 0}) + '\n')
        rec.close_rounds(now=(first + 1) * _rec_mod.ROUND_S + 0.5)
        judged = [json.loads(x) for x in open(_g / 'null' / 'judged' / 'gametest.jsonl')]
        check('null game: only the first pick for a round counts, and it is judged',
              len(judged) == 1 and judged[0]['pick'] == 1, judged)
        with log.open('a') as f:
            f.write(json.dumps({'round': first, 'pick': 1}) + '\n')
        rec.close_rounds(now=(first + 2) * _rec_mod.ROUND_S + 0.5)
        judged = [json.loads(x) for x in open(_g / 'null' / 'judged' / 'gametest.jsonl')]
        check('null game: a pick for a closed round is refused as late',
              len(judged) == 1 and rec.late.get('gametest') == 1, (judged, rec.late))
        flips = [json.loads(x) for x in open(_g / 'null' / 'flips.jsonl')]
        check('null game: closed rounds are published in order',
              [f['round'] for f in flips] == [first, first + 1], flips)
        _won = flips[0]['flip'] == 1
        check('null game: the judgment agrees with the published flip',
              judged[0]['correct'] is _won, (judged, flips))
        NULL.NULL_DIR, NULL.FLIPS_PATH, NULL.JUDGED_DIR = (
            _g / 'null', _g / 'null' / 'flips.jsonl', _g / 'null' / 'judged')
        sd = _scratch({'name': 'gametest', 'lookback': 1})
        try:
            (sd / 'state.json').write_text(json.dumps({'picks': 999999, 'points': 999999}))
            got = NULL.judged_tally('gametest', now=(first + 3) * _rec_mod.ROUND_S)
            check('null game: the score comes from the judgments, not state.json',
                  got == ((1, 0) if _won else (0, 1)) and NULL.score_path(sd, None) is not None, got)
        finally:
            shutil.rmtree(sd, ignore_errors=True)
    finally:
        NULL.NULL_DIR, NULL.FLIPS_PATH, NULL.JUDGED_DIR = _saved
        shutil.rmtree(_g, ignore_errors=True)

# The loop must actually HONOUR the switch -- a contract member nothing calls is a switch
# that switches nothing, which is the failure mode this whole file exists to catch. Driven
# against NULL (live_enabled is constant False) with every side effect monkeypatched, so
# it cannot touch a real strategy, a real flag or the integrity baseline.
monitor.DOMAIN = NULL
_gate_saved = (monitor.load_live_strategy, monitor.set_live_flag,
               monitor.check_boundary_integrity, monitor.STRATEGIES_DIR)
_gate_calls = []
_gate_dir = Path(tempfile.mkdtemp(prefix='live_gate_'))
try:
    (_gate_dir / 'held').mkdir()
    (_gate_dir / 'held' / 'main.py').write_text('# placeholder\n')
    (_gate_dir / 'held' / 'live.flag').write_text('')
    monitor.STRATEGIES_DIR = _gate_dir
    monitor.load_live_strategy = lambda: {'name': 'held'}
    monitor.set_live_flag = lambda name, live: _gate_calls.append(('flag', name, live))
    monitor.check_boundary_integrity = lambda: (_gate_calls.append(('integrity',)),
                                                (True, []))[1]
    monitor.promote_live_strategy('held', 1234.0)
    check('a disabled domain has its live flag cleared by the loop',
          ('flag', 'held', False) in _gate_calls, repr(_gate_calls))
    check('a disabled domain promotes nothing and adopts no integrity baseline',
          not any(c[0] == 'integrity' for c in _gate_calls), repr(_gate_calls))
    _ok, _lines = monitor.promote_strategy_manual('held', force=True)
    check('--promote --force cannot override the switch', _ok is False, repr(_lines))
    check('the refusal names the switch to clear',
          any(str(domain.LIVE_DISABLED_FILE) in line for line in _lines), repr(_lines))
finally:
    (monitor.load_live_strategy, monitor.set_live_flag, monitor.check_boundary_integrity,
     monitor.STRATEGIES_DIR) = _gate_saved
    monitor.DOMAIN = _real_domain
    shutil.rmtree(_gate_dir, ignore_errors=True)

# ===================================================== numerai: the live term in score()

# paired_scores.md: numerai_engine.score() adds a live term from Numerai's own scores to
# the backtest lcb. A genome with no live evidence must score BIT-IDENTICALLY to before --
# the old expression is written out here, not imported -- and the ledger must credit a
# score to the genome whose upload Numerai actually scored. Everything runs against a
# scratch ledger, scratch submission records and stubbed live scores: no network, and
# nothing under /opt/numerai_data is read or written.
try:
    import numerai_engine as NE
except Exception as e:      # numpy missing outside the container
    NE = None
    skip('numerai live term', f'cannot import numerai_engine: {type(e).__name__}: {e}')
if NE is not None:
    _ne_saved = (NE.LIVE_LEDGER_FILE, NE.SUBMISSIONS_DIR, NE.live_scores, NE.weights,
                 NE._ledger_cache, NE._paired_series, NE._family_cache)
    _ne_dir = Path(tempfile.mkdtemp(prefix='numerai_selftest_'))
    try:
        NE.LIVE_LEDGER_FILE = _ne_dir / 'live_ledger.json'
        NE.SUBMISSIONS_DIR = _ne_dir / 'submissions'
        NE._ledger_cache = (None, {})
        NE.weights = lambda: {'corr': 3.0, 'mmc': 15.0, 'target': 'target_ender_60'}
        # Family lookup reads cached full results; stubbed so nothing real is read. With
        # no series every genome's family is itself alone -- the pre-family behaviour the
        # checks below pin.
        _series = {}
        NE._paired_series = lambda h: _series.get(h)
        NE._family_cache = {}
        _rng = random.Random(7)
        _eras = list(range(1, 61))

        def _res(h, bias):
            return {'status': 'ok', 'hash': h, 'eras': _eras,
                    'corr': [0.02 + bias + _rng.gauss(0, 0.02) for _ in _eras],
                    'bmc': [bias / 4 + _rng.gauss(0, 0.005) for _ in _eras]}
        _ref, _a, _b = _res('ref0', 0.0), _res('aaaa', 0.004), _res('bbbb', 0.002)

        def _old_score(res):
            p = NE.paired(res, _ref)
            return NE.STARTING_SCORE + NE.SCORE_SCALE * p['lcb'], (
                f'{p["mean_diff"]:+.4f} +/- {p["se"]:.4f} vs template over {p["eras"]} eras')

        check('numerai: no ledger file -> score bit-identical to the backtest-only score',
              NE.score(_a, _ref) == _old_score(_a), f'{NE.score(_a, _ref)!r}')

        def _rec(rnd, slot, h, sid):
            NE._write_json(NE.SUBMISSIONS_DIR / str(rnd) / f'{slot}.json',
                           {'round': rnd, 'slot': slot, 'genome': h, 'status': 'submitted',
                            'submission_id': sid})

        def _sc(c, m, day, resolved, sid):
            return {'corr60': {'value': c, 'day': day, 'resolved': resolved, 'submission': sid},
                    'mmc60': {'value': m, 'day': day, 'resolved': resolved, 'submission': sid}}
        _rec(10, NE.LIVE_BASELINE_SLOT, 'ref0', 't10')
        _rec(10, '6sr_evolved', 'aaaa', 's10')
        _rec(11, '6sr_evolved_2', 'bbbb', 's11')    # filed under 11, scored by Numerai in 12
        _rec(11, '6sr_evolved', 'aaaa', 's11a')     # scored at day 3: too early to count
        _rec(12, '6sr_evolved_3', 'dddd', 's12')    # scored in 14, where the template is not
        _live = {
            NE.LIVE_BASELINE_SLOT: {10: _sc(0.010, 0.000, 60, True, 't10'),
                                    11: _sc(0.010, 0.000, 3, False, 't11'),
                                    12: _sc(0.020, 0.001, 30, False, 't12')},
            '6sr_evolved': {10: _sc(0.015, 0.002, 60, True, 's10'),
                            11: _sc(0.000, -0.01, 3, False, 's11a')},
            '6sr_evolved_2': {12: _sc(0.010, 0.000, 30, False, 's11'),
                              13: _sc(0.010, 0.000, 30, False, 'nobody')},
            '6sr_evolved_3': {14: _sc(0.010, 0.000, 30, False, 's12')},
        }
        NE.live_scores = lambda slot, max_age_s=None, **kw: _live.get(slot, {})

        check('numerai: an empty ledger still leaves the score bit-identical',
              not NE._write_json(NE.LIVE_LEDGER_FILE, {'genomes': {}})
              and NE.score(_a, _ref) == _old_score(_a))

        _changed, _led = NE.update_live_ledger()
        _g = _led['genomes']
        check('numerai: ledger is keyed by genome hash, template excluded',
              set(_g) == {'aaaa', 'bbbb'}, repr(sorted(_g)))
        check('numerai: a score is credited to the round Numerai scored it in, found by '
              'submission id', set(_g.get('bbbb', {}).get('rounds', {})) == {'12'},
              repr(_g.get('bbbb')))
        check('numerai: a round without a template score is skipped (round 14)',
              'dddd' not in _g and all('14' not in g['rounds'] for g in _g.values()))
        check('numerai: an unknown submission id is reported, not guessed',
              [u['submission'] for u in _led['unattributed']] == ['nobody'],
              repr(_led['unattributed']))
        check('numerai: rebuilding an unchanged ledger reports no change',
              _changed and not NE.update_live_ledger()[0])

        _d = 3.0 * (0.015 - 0.010) + 15.0 * (0.002 - 0.000)    # round 10, final, w = 1
        _neff = 1.0 / NE.LIVE_OVERLAP
        _adj, _det = NE.live_adjustment('aaaa')
        check('numerai: rounds before LIVE_MIN_DAY are ignored',
              _det is not None and _det['used'] == 1 and _det['rounds'] == 2, repr(_det))
        check('numerai: adj is the overlap-discounted, shrunk mean',
              abs(_adj - _d * _neff / (_neff + NE.LIVE_PRIOR_N)) < 1e-12,
              f'{_adj!r} vs {_d * _neff / (_neff + NE.LIVE_PRIOR_N)!r}')
        check('numerai: sd is floored', _det is not None and _det['sd'] == NE.LIVE_SD_FLOOR)
        _s, _why = NE.score(_a, _ref)
        _lcb = NE.paired(_a, _ref)['lcb']
        check('numerai: score adds LIVE_WEIGHT * adj to the lcb',
              _s == NE.STARTING_SCORE + NE.SCORE_SCALE * (_lcb + NE.LIVE_WEIGHT * _adj)
              and _s != _old_score(_a)[0] and '; live ' in _why, f'{_s!r} {_why!r}')
        _bd = 3.0 * (0.010 - 0.020) + 15.0 * (0.000 - 0.001)    # interim day 30, w = 0.5
        _bn = 0.5 / NE.LIVE_OVERLAP
        check('numerai: an interim round weighs day/60',
              abs(NE.live_adjustment('bbbb')[0] - _bd * _bn / (_bn + NE.LIVE_PRIOR_N)) < 1e-12)
        _c = _res('cccc', 0.003)
        check('numerai: a genome absent from a non-empty ledger is scored as before',
              NE.score(_c, _ref) == _old_score(_c) and NE.live_adjustment('cccc') == (0.0, None))
        # Family pooling: 'eeee' was never submitted, but its SELECT series tracks
        # aaaa's (r ~0.99) and not bbbb's, so it inherits aaaa's live round at weight r.
        _base = [_rng.gauss(0, 0.05) for _ in range(80)]
        _series['aaaa'] = {e: v for e, v in enumerate(_base)}
        _series['eeee'] = {e: v + _rng.gauss(0, 0.005) for e, v in enumerate(_base)}
        _series['bbbb'] = {e: _rng.gauss(0, 0.05) for e in range(80)}
        NE._family_cache = {}
        _fam = NE.live_family('eeee')
        check('numerai: a never-submitted near-copy finds its submitted sibling as family',
              set(_fam) == {'aaaa'} and _fam['aaaa'] >= NE.LIVE_FAMILY_CORR, repr(_fam))
        _ea, _ed = NE.live_adjustment('eeee')
        _r = _fam.get('aaaa', 0.0)
        _en = _r / NE.LIVE_OVERLAP
        check('numerai: family rounds weigh day/60 x similarity',
              _ed is not None and _ed['own'] == 0 and _ed['family'] == 1
              and abs(_ea - _d * _en / (_en + NE.LIVE_PRIOR_N)) < 1e-12, repr(_ed))
        _series['bbbb'] = {e: v + _rng.gauss(0, 0.005) for e, v in enumerate(_base)}
        NE._family_cache = {}
        _ea2, _ed2 = NE.live_adjustment('eeee')
        check('numerai: two family members on different rounds are two observations',
              _ed2 is not None and _ed2['family'] == 2 and _ed2['used'] == 2, repr(_ed2))
        check('numerai: the live veto stat is reported',
              _ed2 is not None and 't' in _ed2)
        NE._family_cache = {}
        NE.LIVE_LEDGER_FILE.write_text('{not json')
        check('numerai: an unreadable ledger falls back to the backtest-only score',
              NE.score(_a, _ref) == _old_score(_a))
    finally:
        (NE.LIVE_LEDGER_FILE, NE.SUBMISSIONS_DIR, NE.live_scores, NE.weights,
         NE._ledger_cache, NE._paired_series, NE._family_cache) = _ne_saved
        shutil.rmtree(_ne_dir, ignore_errors=True)

# ------------------------------------------------------------------- dknfl (NFL Classic)
#
# A weekly sport: a slate is scored days after a lineup is built. The two grace periods
# must cover a full week of slates, or the rank-cull reaps newcomers on STARTING_SCORE
# before their first result (and a too-short IDLE_GRACE_S voids RANK_GRACE_S outright).
check('dknfl RANK_GRACE_S covers a full week of slates',
      DKNFL.RANK_GRACE_S >= 7 * 86400, DKNFL.RANK_GRACE_S)
check('dknfl IDLE_GRACE_S covers the longest gap between build windows',
      DKNFL.IDLE_GRACE_S >= 3 * 86400, DKNFL.IDLE_GRACE_S)
check('dknfl caps() is None and live execution is refused',
      DKNFL.caps() is None and DKNFL.can_execute_live('x')[0] is False
      and DKNFL.live_enabled()[0] is False)
check('dknfl: no evidence scores the null, and the shrink pulls toward 0.5',
      DKNFL._shrunk(0.0, None) == DKNFL.NULL_PCT
      and DKNFL.NULL_PCT < DKNFL._shrunk(1.0, 0.9) < DKNFL._shrunk(10.0, 0.9) < 0.9)
_smoked = DKNFL.prepare_smoke_config({'name': 'x'}, None)
check('dknfl prepare_smoke_config forces a build', _smoked.get('force_slate') is True)
_dkn_dir = Path(tempfile.mkdtemp(prefix='dknfl_selftest_'))
try:
    _cfg = _dkn_dir / 'config.json'
    _cfg.write_text(json.dumps(dict(DKNFL.DEFAULTS, name='x', force_slate=True)))
    check('dknfl sanitize_config strips force_slate from a live config',
          DKNFL.sanitize_config(_cfg) and 'force_slate' not in json.loads(_cfg.read_text()))
    check('dknfl DEFAULTS are sane', DKNFL.config_is_sane(json.loads(_cfg.read_text()),
                                                          'x', None))
    _cfg.write_text(json.dumps(dict(DKNFL.DEFAULTS, name='x', qb_stack=3, max_per_team=2,
                                    upside='lots', recent_n=True)))
    DKNFL.repair_config(_cfg, 'x', None)
    check('dknfl repair_config makes an infeasible/garbled config sane',
          DKNFL.config_is_sane(json.loads(_cfg.read_text()), 'x', None),
          _cfg.read_text())
    _ok = True
    for _ in range(25):
        DKNFL.seed_config(_cfg, 'x', None)
        _ok &= DKNFL.config_is_sane(json.loads(_cfg.read_text()), 'x', None)
        DKNFL.tweak_config(_cfg, _cfg, 'x')
        _ok &= DKNFL.config_is_sane(json.loads(_cfg.read_text()), 'x', None)
        DKNFL.inject_experiments(_cfg, None)
        _ok &= DKNFL.config_is_sane(json.loads(_cfg.read_text()), 'x', None)
    check('dknfl seed/tweak/inject always yield a sane config', _ok)
finally:
    shutil.rmtree(_dkn_dir, ignore_errors=True)

try:
    sys.path.append('/opt/tools')
    import dknfl_lineup as _DL
    import dknfl_book as _DB
except Exception as _e:
    _skipped.append(f'dknfl lineup/percentile checks ({_e})')
else:
    def _pl(i, pos, team, opp, salary):
        return {'id': str(i), 'name': f'p{i}', 'pos': pos, 'team': team, 'opp': opp,
                'salary': salary, 'game_ts': i}
    _pool = ([_pl(1, 'QB', 'A', 'B', 6000), _pl(2, 'RB', 'A', 'B', 5000),
              _pl(3, 'RB', 'C', 'D', 5000), _pl(4, 'WR', 'A', 'B', 5000),
              _pl(5, 'WR', 'C', 'D', 5000), _pl(6, 'WR', 'B', 'A', 5000),
              _pl(7, 'TE', 'D', 'C', 4000), _pl(8, 'WR', 'D', 'C', 5000),
              _pl(9, 'DST', 'C', 'D', 3000), _pl(10, 'QB', 'C', 'D', 9000),
              _pl(11, 'RB', 'B', 'A', 9500)])
    _legal = ['1', '2', '3', '4', '5', '6', '7', '8', '9']
    check('dknfl validate accepts a legal lineup', _DL.validate(_legal, _pool)[0],
          _DL.validate(_legal, _pool)[1])
    check('dknfl validate rejects two QBs',
          not _DL.validate(['1', '10', '3', '4', '5', '6', '7', '8', '9'], _pool)[0])
    check('dknfl validate rejects a lineup over the cap',
          not _DL.validate(['10', '11', '3', '4', '5', '6', '7', '8', '9'], _pool)[0])
    check('dknfl validate rejects a duplicate player',
          not _DL.validate(['1', '2', '2', '4', '5', '6', '7', '8', '9'], _pool)[0])
    _slots = [s for s, _ in _DL.assign_slots(_legal, _pool)]
    check('dknfl assign_slots fills DraftKings roster order', tuple(_slots) == _DL.ROSTER_SLOTS,
          _slots)
    _opt = _DL.optimize(_pool, {p['id']: float(p['salary']) / 1000 for p in _pool})
    check('dknfl optimize returns a legal lineup', bool(_opt) and _DL.validate(_opt, _pool)[0],
          _opt)
    _res = {'field': [10.0, 20.0, 30.0, 40.0], 'optimal_pts': 100.0}
    check('dknfl percentile against a real field counts the entries beaten',
          _DB.percentile(30.0, _res) == (0.625, 'field'), _DB.percentile(30.0, _res))
    _pm, _src = _DB.percentile(_DB.FIELD_MU * 100.0, {'optimal_pts': 100.0},
                               (_DB.FIELD_MU, _DB.FIELD_SIGMA, 0))
    check('dknfl modeled percentile puts the field median at 0.5',
          _src == 'model' and abs(_pm - 0.5) < 1e-9, (_pm, _src))

    # Rebuilds (dknfl_book "REBUILDS ARE THE OPERATOR'S"): one lineup per slate until the
    # operator asks, then exactly one replacement, and only the replacement is scored.
    # Run against scratch dirs so the live ledger and slates are never touched.
    _rb_dir = Path(tempfile.mkdtemp(prefix='dknfl_rebuild_'))
    _rb_saved = (_DB.SLATES_DIR, _DB.REBUILDS_DIR, _DB.TRADES_DIR)
    try:
        _DB.SLATES_DIR = _rb_dir / 'slates'
        _DB.REBUILDS_DIR = _rb_dir / 'rebuilds'
        _DB.TRADES_DIR = _rb_dir / 'trades'
        _t0 = 1_800_000_000.0
        _lock = _t0 + 3 * 3600
        _DB._write_json(_DB.slate_path(1), {'dg': 1, 'label': 't', 'lock_ts': _lock,
                                            'players': _pool})
        _r1, _ = _DB.submit_lineup('x', 1, _legal, now=_t0)
        _r2, _why2 = _DB.submit_lineup('x', 1, _legal, now=_t0 + 1)
        check('dknfl ledger refuses a second lineup with no rebuild request',
              _r1 is not None and _r2 is None, _why2)
        _req, _ = _DB.request_rebuild(1, now=_t0 + 2)
        check('dknfl a rebuild request supersedes the lineup for main.py but not for display',
              _req is not None and _DB.lineup_for('x', 1) is None
              and _DB.lineup_for('x', 1, include_superseded=True) is not None)
        _r3, _why3 = _DB.submit_lineup('x', 1, _legal, now=_t0 + 3)
        _r4, _ = _DB.submit_lineup('x', 1, _legal, now=_t0 + 4)
        check('dknfl ledger takes exactly one replacement per rebuild request',
              _r3 is not None and _r3.get('replaces') == _t0 and _r4 is None, _why3)
        check('dknfl only the latest lineup per slate is scored',
              [r['timestamp'] for r in _DB.lineups('x')] == [_t0 + 3]
              and _DB.lineup_for('x', 1)['timestamp'] == _t0 + 3)
        _early, _ = _DB.request_rebuild(1, now=_lock - _DB.BUILD_LEAD_S - 1)
        _late, _ = _DB.request_rebuild(1, now=_lock - _DB.CUTOFF_S - _DB.REBUILD_MARGIN_S)
        check('dknfl rebuild refused before the window and too close to lock',
              _early is None and _late is None)

        # Withdrawn slates (dknfl_book.is_withdrawn): a draft group the lobby stops
        # listing before lock is dropped from building and scoring, and a bad (empty)
        # lobby fetch withdraws nothing. (Restoring a slate that comes back happens in
        # snapshot_slates, which needs the network, so it is not checked here.)
        _DB._write_json(_DB.slate_path(2), {'dg': 2, 'label': 'u', 'lock_ts': _lock,
                                            'players': _pool})
        _lobby = {'DraftGroups': [{'DraftGroupId': 1}]}
        check('dknfl an empty lobby withdraws nothing',
              _DB.mark_withdrawn({'DraftGroups': []}, _t0) == [])
        check('dknfl a draft group missing from the lobby is withdrawn',
              _DB.mark_withdrawn(_lobby, _t0) == [2]
              and [s['dg'] for s in _DB.list_slates()] == [1]
              and [s['dg'] for s in _DB.list_slates(include_withdrawn=True)] == [1, 2])
        _w, _why_w = _DB.submit_lineup('x', 2, _legal, force=True, now=_t0)
        check('dknfl ledger refuses a lineup on a withdrawn slate', _w is None, _why_w)
        check('dknfl a locked slate is never withdrawn',
              _DB.mark_withdrawn({'DraftGroups': [{'DraftGroupId': 9}]}, _lock + 1) == [])

    finally:
        _DB.SLATES_DIR, _DB.REBUILDS_DIR, _DB.TRADES_DIR = _rb_saved
        shutil.rmtree(_rb_dir, ignore_errors=True)

# --------------------------------------------------------------------------------- done

mode = 'in the container' if Path('/opt/tools').exists() else 'outside the container'
if _BASELINE:
    _repo, _prefix, _commit = _BASELINE
    print(f'ran {mode}; baseline {_commit[:12]} ({_prefix or ""}monitor.py in {_repo})')
else:
    print(f'ran {mode}; NO BASELINE FOUND -- every differential check was skipped')
for s in _skipped:
    print(f'  SKIP {s}')

if _failures:
    print(f'\nFAILED {len(_failures)} of {_passed + len(_failures)} checks:\n')
    for f in _failures:
        print(f'  - {f}')
    sys.exit(1)

print(f'ok - {_passed} checks passed')
