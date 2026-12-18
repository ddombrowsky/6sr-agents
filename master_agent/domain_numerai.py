#!/usr/bin/env python3
"""The Numerai Classic tournament domain. See NUMERAI.md before changing anything here.

THE GAME
========
A strategy's genome is model.py -- `fit(X, y, eras, config, data=None)` and
`predict(model, X, eras, config, data=None)` -- plus any other *.py beside it (except
main.py) and config.json. The judge is /opt/tools/numerai_engine.py; this module is the
thin contract wrapper around it, the same relationship domain_forecast.py has to
forecast_engine.py.

  * A single evaluator daemon (`numerai_engine.py --daemon`, kept alive by
    ensure_background_jobs) trains each genome on every 7th era of 1-905 and predicts
    held-out validation eras, one genome at a time, as an unprivileged user that cannot
    read the held-out targets. Data: Numerai v6.0 "Unity" (since 2026-11-01; v5.x was
    retired), `all` feature set (1017 int8 features in X; since SPLIT_VERSION 7 the 22
    float columns and country code too, in `data`), one era per weekly date.
  * score_path() is a cache lookup by genome hash. Score is a property of the GENOME, not
    of elapsed time: an unrevised clone inherits its parent's score instantly, and age
    buys nothing. Not evaluated yet = STARTING_SCORE.
  * The score is a lower confidence bound on the paired per-era difference, against the
    pinned template genome, of CORR_MULT * CORR + MMC_MULT * BMC on the SELECT eras --
    the live round's payout multipliers, with BMC (contribution beyond v6.0's
    lgbm_jupiter_60 benchmark) standing in for MMC -- plus, for a
    genome whose FAMILY has been submitted, a slowly-accumulating live term from Numerai's
    own scores, paired against the template slot (numerai_engine.live_adjustment, pooled
    over every submitted genome whose SELECT series correlates >= LIVE_FAMILY_CORR with
    this one's; exactly 0 when no family member has been submitted). See the engine
    docstring and paired_scores.md.
  * HOLDOUT (the most recent validation eras) is scored at evaluation time but written
    to a separate file. Under v5.3 it carried real MMC against Numerai's meta model;
    v6.0 publishes no meta model, so it is scored on CORR + BMC like SELECT. Nothing
    ranks on it; report_experiments() prints it only as an aggregate overfitting meter,
    and the paired CORR + BMC/MMC there is the promotion bar, behind the live veto.

ACTIVITY
========
activity(name) counts completed evaluations of a strategy's genomes (one JSON line each,
written by the engine to /opt/trades/<name>.log). "Idle" therefore means "no genome of
mine has finished evaluating", which after IDLE_GRACE_S means the queue is stuck or the
genome never got queued -- both worth demoting.

LIVE = SUBMITTING, UNSTAKED (Phase 2)
====================================
Promotion (monitor.py's usual path) makes a strategy "live"; the evaluator daemon then
submits live_slate() once per round: the leader to `6sr_evolved`, the next two genomes
that clear the same bar to `6sr_evolved_2/_3`, and the pinned template to `6sr_template`
as a live baseline -- each trained on every 8th era of all resolved data. The bar is
live_track_record(): beating the template on the sealed HOLDOUT, on CORR + BMC (MMC
where a meta model exists), by HOLDOUT_T_MIN standard errors, and no live veto. No money moves: the API key is refused if it has any staking scope.
live_enabled() honours domain.live_switch() like every other domain, and every slot
stops with the leader's live.flag.

Select it with DOMAIN=numerai.
"""
import json
import os
import random
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import domain

NAME = 'numerai'
ROOT_JOBS = True        # the evaluator holds the API key and held-out targets; see loop_user.py

# Read by create.sh out of this file's source with a regex: keep the literal on this line.
TEMPLATE_REPO = os.environ.get('NUMERAI_TEMPLATE_REPO', 'file:///opt/template_repo_numerai')

STARTING_SCORE = 1000.0

# How fast this domain wants to be run (domain.py group 8; written into v/env.sh by
# create.sh only). One evaluation is ~6 minutes and a cycle provisions three newcomers, so
# a 2h cycle keeps the evaluator about a sixth busy and leaves room for revision tool
# calls, which take the same lock. Revisions also spend LLM credits (glm-5.3-flash:cloud)
# three times a cycle, which is the other reason not to run hourly.
PACING = {
    'CYCLE_SLEEP': '7200',
    'IDLE_GRACE_S': '14400',
}

# A newcomer has a score as soon as its genome's evaluation lands -- normally within one
# cycle, unless the queue is backed up. Two cycles of protection is enough to cover a
# backlog without exempting anyone from the cull for long.
RANK_GRACE_S = 2 * 7200

# How long a strategy must have had to act before never having acted counts against it
# (domain.py's contract entry). monitor.py reads this member unconditionally, so it must
# exist even though PACING above also writes the same 4h into env.sh -- that env var only
# wins over this value, it does not stand in for it. Two cycles, matching RANK_GRACE_S:
# "acted" here means an evaluation landed, which a backed-up queue can delay.
IDLE_GRACE_S = 4 * 3600

SMOKE_ENV = {}

# Optional (monitor.revert_main_py): the genome lives in model.py, so a revision that
# fails the smoke test -- usually because main.py's selfcheck could not fit/predict with
# it -- must have model.py rolled back too, not just main.py.
REVERT_ON_SMOKE_FAILURE = ('main.py', 'model.py')

OBSERVE_FAILURE_NOTE = 'numerai data cache or engine unavailable'

REPLAY_DAYS = 1
REPLAY_WINDOW = 'held-out Numerai validation eras (SELECT split)'

# The knobs the template's model.py reads, and what seed/tweak may set them to. A
# revision may add any other key; these are only the ones the loop itself can mutate.
# v6.0 target names ('target' = target_jupiter_60, the payout target).
TARGET_CHOICES = ('target', 'target_eleven_60', 'target_camille_60', 'target_sydney_60')
NEUTRALIZE_RANGE = (0.0, 1.0)
COLSAMPLE_RANGE = (0.02, 0.5)


@dataclass
class Observation:
    data_version: str = 'v6.0'
    queued: int = 0
    reference: str = ''


def _engine():
    try:
        if '/opt/tools' not in sys.path:
            sys.path.append('/opt/tools')
        import numerai_engine
        return numerai_engine
    except Exception as e:
        print(f'numerai_engine unavailable ({e})')
        return None


# --------------------------------------------------------------------- criterion 1

def observe():
    eng = _engine()
    if eng is None:
        return None
    ok, why = eng.ready()
    if not ok:
        print(why)
        return None
    st = eng.status()
    return Observation(data_version=eng.manifest().get('version', 'v6.0'),
                       queued=st['queued'], reference=st['reference'] or '')


def observe_population(obs, state):
    return obs


def encode_observation(obs):
    return json.dumps({'data_version': obs.data_version, 'queued': obs.queued,
                       'reference': obs.reference})


def decode_observation(text):
    if not text:
        return None
    try:
        d = json.loads(text)
        return Observation(data_version=str(d['data_version']), queued=int(d['queued']),
                           reference=str(d.get('reference', '')))
    except Exception:
        return None


def observation_line(obs):
    if obs is None:
        return 'No observation for this cycle.\n'
    return (f'Numerai data {obs.data_version}; {obs.queued} genome(s) waiting for '
            f'evaluation. There is no price in this domain.\n')


def _score_genome(h):
    eng = _engine()
    if eng is None or not h:
        return None
    return eng.score(eng.result(h))[0]


def score(state_dict, obs):
    """Fallback only: score_path() is authoritative. Reads the genome hash main.py wrote
    and scores THAT from the engine's cache -- never a number the strategy wrote."""
    s = _score_genome(state_dict.get('genome'))
    if s is None:
        return STARTING_SCORE, ['genome']
    return s, []


def score_path(strategy_path, obs):
    eng = _engine()
    if eng is None:
        return None
    try:
        s = eng.score(eng.result(eng.genome_hash(strategy_path)))[0]
    except Exception as e:
        print(f'could not score {strategy_path}: {e}')
        return None
    if Path(strategy_path).name in duplicates():
        return min(s, DUPLICATE_SCORE)
    return s


# ------------------------------------------------------------- signal (selection only)
#
# monitor.py's anti-signal channel (see ANTI_SIGNAL_T there). score_path() ranks a genome
# on its paired lcb against the template; this is the cruder question "does it know
# anything at all": the t of its own per-era CORR against zero over the full SELECT split
# (never HOLDOUT). A genome at t = -4 ranks eras backwards, and negating its predictions
# is worth as much as a genome at +4.
ANTI_SIGNAL_T = 4.0


def signal(name, strategy_path=None, obs=None):
    """(t, eras) of the genome's per-era CORR against zero, from its full result, with
    the engine's autocorrelation-adjusted SE. None until it has an ok full result."""
    eng = _engine()
    if eng is None or strategy_path is None:
        return None
    try:
        res = eng.result(eng.genome_hash(strategy_path))
        if not res or res.get('status') != 'ok':
            return None
        import numpy as np
        corr = np.array([c for c in res.get('corr') or [] if c is not None], dtype=float)
        if len(corr) < 20:
            return None
        _n_eff, se = eng._neff_se(corr)
        if not se:
            return None
        return float(corr.mean() / se), len(corr)
    except Exception:
        return None


# ---------------------------------------------------------------------------- inversion

INVERTED_MODULE = 'inverted_parent'
INVERT_MARKER = '# 6sr-inversion-shim'

_INVERT_SHIM = '''%(marker)s
"""Mechanical inversion of `%(parent)s`, written by the loop, not by a revision.

`%(parent)s` ranked eras consistently BACKWARDS (per-era CORR t = %(t)s over %(n)s eras).
That is as much information as ranking them right, so this genome trains the parent's
model unchanged -- its code is in %(module)s.py -- and predicts the NEGATION of what it
predicts. Only the order within an era is scored, so negation reverses every era's
ranking. Revise freely; the loop only wrote this as a starting point.
"""
import inspect

import %(module)s as parent


def _call(fn, args, data):
    try:
        takes_data = 'data' in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        takes_data = False
    return fn(*args, data=data) if takes_data else fn(*args)


def fit(X, y, eras, config, data=None):
    return _call(parent.fit, (X, y, eras, config), data)


def predict(model, X, eras, config, data=None):
    import numpy as np
    return -np.asarray(_call(parent.predict, (model, X, eras, config), data), dtype=float)
'''


def invert_strategy(strategy_dir, name, parent_name, t=None, n=None):
    """Turn a fresh clone of an anti-signal genome into its mirror: same fit(), negated
    predict(). -> (ok, why). Inverting an inversion restores the original model.py."""
    d = Path(strategy_dir)
    model_py, inner_py = d / 'model.py', d / f'{INVERTED_MODULE}.py'
    try:
        source = model_py.read_text()
    except Exception as e:
        return False, f'cannot read model.py ({e})'
    if INVERT_MARKER in source and inner_py.exists():
        model_py.write_text(inner_py.read_text())
        inner_py.unlink()
        return True, 'un-inverted an inversion: restored the original model.py'
    if inner_py.exists():
        return False, f'{inner_py.name} already exists'
    import ast
    try:
        tree = ast.parse(source)
    except SyntaxError as e:
        return False, f'model.py does not parse ({e})'
    defs = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    if not {'fit', 'predict'} <= defs:
        return False, 'model.py has no module-level fit() and predict()'
    inner_py.write_text(source)
    model_py.write_text(_INVERT_SHIM % {
        'marker': INVERT_MARKER, 'parent': parent_name, 'module': INVERTED_MODULE,
        't': 'unknown' if t is None else f'{t:+.1f}', 'n': 'unknown' if n is None else n})
    return True, f'model.py now negates {parent_name}\'s predictions ({INVERTED_MODULE}.py)'


# ------------------------------------------------------------------- duplicates
#
# genome_hash() is identity of code, so a revision that adds a mechanism and ships it
# default-off is a "new" genome that predicts exactly what its parent does. On
# 2026-10-12 three of the eight running slots held one model that way (clone_63ee6df001e3
# and two such revisions of it), and two of the three live slots were queued with it.
# Dedupe is on numerai_engine.prediction_fingerprint instead: the first holder of a
# prediction keeps its score, every other tracked strategy predicting the same thing
# scores DUPLICATE_SCORE -- below anything that ran and differs, above a failed
# evaluation -- so the rank-cull frees its slot.

DUPLICATE_SCORE = STARTING_SCORE - 50.0
_DUP_TTL_S = 120
_dup_cache = {}


def _fingerprints(split):
    """{name: (prediction fingerprint, genome hash, result finished)} for every tracked
    strategy with an ok `split` result. Cached: monitor scores every tracked strategy
    each cycle, and each call would otherwise re-hash the whole population."""
    eng = _engine()
    if eng is None:
        return {}

    def mtime(p):
        try:
            return p.stat().st_mtime
        except OSError:
            return None

    key = (mtime(domain.STATE_FILE), mtime(eng.LIVE_STRATEGY_FILE), mtime(eng.RESULTS_DIR))
    hit = _dup_cache.get(split)
    if hit and hit[0] == key and time.time() - hit[1] < _DUP_TTL_S:
        return hit[2]
    try:
        state = json.load(open(domain.STATE_FILE))
    except Exception:
        state = {}
    out = {}
    for name in state:
        try:
            h = eng.genome_hash(domain.STRATEGIES_DIR / name)
        except Exception:
            continue
        res = eng.result(h, split)
        fp = eng.prediction_fingerprint(res)
        if fp:
            out[name] = (fp, h, res.get('finished') or 0.0)
    _dup_cache[split] = (key, time.time(), out)
    return out


def duplicates():
    """{name: name of the strategy it duplicates} over the tracked population, on FULL
    results. Of each group predicting the same thing, the one kept is the live strategy,
    else a running one, else the earliest evaluated -- so the cull never takes the live
    model, and a running copy outranks the stopped original it copies."""
    eng = _engine()
    if eng is None:
        return {}
    try:
        live = json.load(open(eng.LIVE_STRATEGY_FILE)).get('name')
    except Exception:
        live = None
    try:
        state = json.load(open(domain.STATE_FILE))
    except Exception:
        state = {}
    groups = {}
    for name, (fp, _h, finished) in _fingerprints('full').items():
        groups.setdefault(fp, []).append(
            (name != live, (state.get(name) or {}).get('status') != 'running', finished,
             name))
    out = {}
    for members in groups.values():
        if len(members) > 1:
            members.sort()
            keep = members[0][-1]
            out.update({m[-1]: keep for m in members[1:]})
    return out


def twin_of(h, fp, split):
    """A tracked strategy whose genome is not `h` but whose `split` result has prediction
    fingerprint `fp`, or None. numerai_engine.backtest's IDENTICAL_PREDICTIONS hint."""
    for name, (f, gh, _finished) in sorted(_fingerprints(split).items()):
        if f == fp and gh != h:
            return name
    return None


def activity_log_path(name):
    return domain.TRADES_DIR / f'{name}.log'


def activity(name):
    path = activity_log_path(name)
    if not path.exists():
        return 0, 0.0, 0.0
    count, first, last = 0, 0.0, 0.0
    try:
        for line in path.read_text().splitlines():
            try:
                ts = json.loads(line).get('timestamp', 0.0)
            except Exception:
                continue
            count += 1
            first = first or ts
            last = ts
    except Exception:
        pass
    return count, first, last


def config_signature(state_entry):
    """What the genome predicts once it has a full result (prediction_fingerprint), else
    the genome hash: two strategies are the same strategy when they submit the same
    thing, whatever their code says -- see duplicates()."""
    eng = _engine()
    if eng is None:
        return None
    try:
        h = eng.genome_hash(state_entry['path'])
        return eng.prediction_fingerprint(eng.result(h)) or h
    except Exception:
        return None


# config_signature only separates genomes that predict EXACTLY alike. On 2026-10-23 the
# top 11 genomes sat within 0.001 of each other on SELECT lcb with per-era payout metrics
# correlated ~0.98, and 28 of 96 full evaluations correlated above 0.995 with an earlier
# one: select_parents kept cloning two points of one family. Above this correlation two
# parents are one family to it (monitor.select_parents, via near_duplicate).
NEAR_DUPLICATE_CORR = 0.99


def _metric_by_era(eng, state_entry):
    res = eng.result(eng.genome_hash(state_entry['path']))
    if not res or res.get('status') != 'ok' or not res.get('eras'):
        return None
    w = eng.weights()
    return {e: w['corr'] * c + w['mmc'] * b
            for e, c, b in zip(res['eras'], res['corr'], res['bmc']) if b is not None}


def near_duplicate(entry_a, entry_b):
    """Do these two strategies' full results move together era by era, above
    NEAR_DUPLICATE_CORR on the payout metric? False whenever either cannot be measured:
    this only steers which parents get cloned, so it fails open."""
    eng = _engine()
    if eng is None:
        return False
    try:
        a, b = _metric_by_era(eng, entry_a), _metric_by_era(eng, entry_b)
        if not a or not b:
            return False
        common = sorted(set(a) & set(b))
        if len(common) < 5:
            return False
        import numpy as np
        r = np.corrcoef([a[e] for e in common], [b[e] for e in common])[0, 1]
        return bool(np.isfinite(r) and r > NEAR_DUPLICATE_CORR)
    except Exception:
        return False


# --------------------------------------------------------------------- criterion 2

def replay(strategy_dir):
    """The genome's cached evaluation, or None while it has not run yet -- in which case
    it is queued right now, so the evaluator starts on it before main.py even starts.

    monitor.py calls this synchronously while provisioning, twice per newcomer, so it
    must never evaluate inline: that would be ~6 minutes per call. None is the
    contract's fail-open "could not be measured", and main.py's selfcheck has already
    stood in for "does this genome run at all" by then.
    """
    eng = _engine()
    if eng is None:
        return None
    try:
        h = eng.genome_hash(strategy_dir)
        res = eng.result(h)
        if res is None:
            eng.request(Path(strategy_dir).name, strategy_dir)
            return None
        if res.get('status') != 'ok':
            return {'trades': 0, 'beats_null': False, 'null_pct': 0.0, 'raw': res}
        rh = eng.reference_hash()
        p = eng.paired(res, eng.result(rh) if rh else None)
        return {'trades': len(res.get('eras', [])),
                'beats_null': bool(p and p['lcb'] > 0),
                'null_pct': round(100 * p['mean_diff'], 3) if p else 0.0,
                'raw': {k: res.get(k) for k in ('status', 'mean_corr', 'mean_bmc')}}
    except Exception as e:
        print(f'  numerai replay unavailable ({e}); not gating on it')
        return None


def importability(source_or_path):
    return None


# --------------------------------------------------------------------- criterion 4
#
# Phase 2: "live" means the evaluator daemon submits live_slate() -- the promoted leader,
# the next promotable genomes and the template baseline, each to its own Numerai slot --
# once per round (numerai_engine.submit_slate). Unstaked. The cap is
# the API key itself: numerai_engine.key_check refuses any key with a staking scope, so
# nothing in this container can move NMR however its code is edited -- the venue enforces
# it, not this file.

# One completed evaluation already spans 239 SELECT eras and 48 HOLDOUT eras; the
# evidence bar is live_track_record below, not an action count. See monitor.py.
MIN_LIVE_TRADES = 1
MIN_LIVE_AGE_S = 0

# The promotion bar on the sealed HOLDOUT: the genome must beat the template there, on
# the paired payout metric with real MMC in place of BMC (SPLIT_VERSION 3: HOLDOUT is the
# only span with meta-model data), by at least this many standard errors. It was 2.0 on
# SPLIT_VERSION 1's 213-era HOLDOUT (n_eff ~35), where t=2 meant a lead of ~+0.066. v2's
# HOLDOUT is 93 eras (n_eff 13-24, SE 0.02-0.07, typically ~0.05), so SE is ~1.5x wider
# and the same t would demand a lead half again as big. The bars are scaled by
# sqrt(93/213) = 0.66 to keep the same lead: 2.0 -> 1.3 here, 1.0 -> 0.7 below. On the
# first v2 population (2026-10-03) no genome reached t=2 (best 1.8); 4 reached 1.3.
# Still strict where it counts: the leader must also clear SELECT lcb > 0, and only
# monitor's #1 is ever tested against this bar, so it is one test, not a search.
# SPLIT_VERSION 4 (v6.0) keeps the same 93-era HOLDOUT length, scored on BMC (no meta
# model), so the bar is unchanged. SPLIT_VERSION 5 (2026-11-06) moves SELECT forward and
# leaves a 48-era HOLDOUT (1184-1231), so SE widens by sqrt(93/48) and the bars are
# scaled by sqrt(48/93) = 0.72 to keep the same required lead: 1.3 -> 0.9, 0.7 -> 0.5.
HOLDOUT_T_MIN = 0.9

# The lower bar for the RANK slots (live_slate). They are unstaked extra entries, so a
# weaker genome there costs a leaderboard line, not money, and its live scores are better
# out-of-sample evidence than the HOLDOUT can give. Under SPLIT_VERSION 1 a t=2 bar
# (a lead of ~+0.066) left both slots empty, so they took t >= 1.0; scaled to v2's
# shorter HOLDOUT as above, that is 0.7 (0.5 under v5's 48-era HOLDOUT). Still requires
# a positive HOLDOUT advantage, plus the SELECT lcb > 0 every candidate needs.
RANK_SLOT_T_MIN = 0.5

# The LIVE veto. HOLDOUT is a fixed span (v6.0/v5 split: eras 1184-1231, with no meta-model data
# at all), and every promotion decision spends a little of its independence. Live
# rounds are the only evidence no genome was selected on. On 2026-10-31 every top genome
# showed HOLDOUT MMC +0.004..+0.006 over the template while all three evolved slots ran
# BELOW the template slot on live mmc60 -- the two disagree, and live is the one that
# pays. So a genome whose family's live record (numerai_engine.live_adjustment, pooled
# across near-copies) is behind the template by LIVE_VETO_T standard errors, on at least
# LIVE_VETO_MIN_NEFF independent looks (n_eff 0.5 = sum of day/60 weights 2.5, e.g. 2.5
# final rounds or 15 rounds at day 10), is not promoted and takes no rank slot, whatever
# HOLDOUT says. One-sided on purpose: a good live record does not bypass HOLDOUT.
LIVE_VETO_T = 1.0
LIVE_VETO_MIN_NEFF = 0.5


# Which genomes the daemon submits each round, to which Numerai slots (all Classic, all
# unstaked, all created on the account). The leader is monitor.py's promoted strategy;
# the RANK slots take the next best tracked strategies that clear live_track_record at
# the lower RANK_SLOT_T_MIN bar, one distinct genome per slot; the BASELINE slot always gets the
# pinned template genome, so "does evolution beat the starting point" can be answered on
# Numerai's own resolved scores, not only on HOLDOUT. A rank slot with no qualifying
# genome simply sits out that round.
LEADER_SLOT = '6sr_evolved'
RANK_SLOTS = ('6sr_evolved_2', '6sr_evolved_3')
BASELINE_SLOT = '6sr_template'


def live_slate():
    """[{slot, role, name, dir}] for this round. Empty when nothing is promoted: every
    slot, baseline included, follows the leader's live.flag (see numerai_engine._gates)."""
    eng = _engine()
    if eng is None:
        return []
    p = eng.promoted()
    if p is None:
        return []
    leader, leader_dir = p
    slate = [{'slot': LEADER_SLOT, 'role': 'leader', 'name': leader, 'dir': str(leader_dir)}]
    # Distinct by prediction, not by code: two genomes that submit the same thing would
    # spend a slot on a leaderboard line that says nothing new.
    def submits(h):
        return eng.prediction_fingerprint(eng.result(h)) or h
    taken = {submits(eng.genome_hash(leader_dir))}
    try:
        state = json.load(open(domain.STATE_FILE))
    except Exception:
        state = {}
    candidates = []
    dups = duplicates()
    for name in state:
        if name in dups:
            continue
        path = domain.STRATEGIES_DIR / name
        try:
            h = eng.genome_hash(path)
        except Exception:
            continue
        res = eng.result(h)
        if not res or res.get('status') != 'ok':
            continue
        candidates.append((eng.score(res)[0], name, h, path))
    for _score, name, h, path in sorted(candidates, reverse=True):
        if len(slate) > len(RANK_SLOTS):
            break
        if submits(h) in taken:
            continue
        ok, _why = live_track_record(name, t_min=RANK_SLOT_T_MIN)
        if not ok:
            continue
        taken.add(submits(h))
        slate.append({'slot': RANK_SLOTS[len(slate) - 1], 'role': 'rank',
                      'name': name, 'dir': str(path)})
    rh = eng.reference_hash()
    if rh and (eng.GENOMES_DIR / rh).exists():
        slate.append({'slot': BASELINE_SLOT, 'role': 'baseline', 'name': 'template',
                      'dir': str(eng.GENOMES_DIR / rh)})
    return slate


def live_enabled():
    """(enabled, reason). Fails closed: the operator's switch, the data, then the key."""
    ok, why = domain.live_switch()
    if not ok:
        return False, why
    eng = _engine()
    if eng is None:
        return False, 'numerai_engine unavailable'
    ok, why = eng.ready()
    if not ok:
        return False, why
    return eng.key_check()


def caps():
    eng = _engine()
    if eng is None:
        return None
    return {'model_slots': [LEADER_SLOT, *RANK_SLOTS, BASELINE_SLOT], 'stake': 0,
            'forbidden_key_scopes': list(eng.FORBIDDEN_SCOPES),
            'submissions_per_round': 1}


def can_execute_live(name):
    """Can THIS strategy be submitted? Its genome must have a clean full evaluation, and
    live must be enabled at all. Fails closed."""
    ok, why = live_enabled()
    if not ok:
        return False, why
    eng = _engine()
    try:
        res = eng.result(eng.genome_hash(domain.STRATEGIES_DIR / name))
    except Exception as e:
        return False, f'could not read {name}\'s genome ({e})'
    if not res or res.get('status') != 'ok':
        return False, f'{name}\'s genome has no clean full evaluation yet'
    return True, ''


def _holdout(eng, name):
    """(genome hash, reference hash, SELECT paired, HOLDOUT paired or None). Raises."""
    h = eng.genome_hash(domain.STRATEGIES_DIR / name)
    rh = eng.reference_hash()
    sel = eng.paired(eng.result(h), eng.result(rh))
    hold = eng._read_json(eng.holdout_path(h))
    ref_hold = eng._read_json(eng.holdout_path(rh))
    # On HOLDOUT: real MMC against Numerai's meta model where it exists, else BMC (v6.0).
    hp = eng.holdout_paired(hold, ref_hold)
    return h, rh, sel, hp


def live_track_record(name, t_min=HOLDOUT_T_MIN):
    """Should it go live? Only if its advantage over the template survives on the sealed
    HOLDOUT eras -- the evidence nothing in the loop was allowed to rank on. Fails closed.
    `t_min` is the leader's bar unless a caller asks for another (RANK_SLOT_T_MIN)."""
    eng = _engine()
    if eng is None:
        return False, 'numerai_engine unavailable'
    try:
        h, _rh, sel, hp = _holdout(eng, name)
    except Exception as e:
        return False, f'HOLDOUT check failed ({e})'
    if eng.result(h) is None:
        return False, 'genome not evaluated yet'
    if not sel or sel['lcb'] <= 0:
        return False, 'does not beat the template on SELECT'
    _adj, live = eng.live_adjustment(h)
    if live and live['n_eff'] >= LIVE_VETO_MIN_NEFF and live['t'] <= -LIVE_VETO_T:
        return False, (f'live record vs template {live["mean"]:+.4f} (t={live["t"]:.1f}, '
                       f'n_eff {live["n_eff"]:.2f}, {live["used"]} rounds, family of '
                       f'{live["family"]}) is behind by more than {LIVE_VETO_T} SE')
    if not hp:
        return False, 'no HOLDOUT evaluation for this genome'
    if hp['t'] < t_min:
        return False, (f'HOLDOUT advantage {hp["mean_diff"]:+.4f} '
                       f'(CORR+{hp.get("contrib", "mmc").upper()}) is only '
                       f't={hp["t"]:.1f} (need {t_min})')
    c = hp.get('contrib', 'mmc')
    return True, (f'HOLDOUT {hp["mean_diff"]:+.4f} (CORR+{c.upper()}) vs template, '
                  f't={hp["t"]:.1f} over {hp["eras"]} eras, d{c.upper()} '
                  f'{hp[f"{c}_diff"]:+.4f}')


# leaderboard.py's domain column (domain.py group 9): the HOLDOUT paired advantage over
# the template and its t, marked `pass` where live_track_record clears the leader's bar
# (HOLDOUT_T_MIN) and `pass:slot` where it clears only the rank slots' (RANK_SLOT_T_MIN).
# Read-only display -- it never feeds the ranking, which stays on SELECT.
LEADERBOARD_COLUMN = 'HOLDOUT vs TEMPLATE'


def leaderboard_cell(name):
    eng = _engine()
    if eng is None:
        return 'N/A'
    try:
        h, rh, _sel, hp = _holdout(eng, name)
    except Exception:
        return 'N/A'
    if h == rh:
        return '(reference)'
    if hp is None:
        return 'pending' if eng.result(h) is not None else '-'
    cell = f'{hp["mean_diff"]:+.4f} t={hp["t"]:+.1f}'
    if live_track_record(name)[0]:
        cell += ' pass'
    elif live_track_record(name, t_min=RANK_SLOT_T_MIN)[0]:
        cell += ' pass:slot'
    # The live term IS in the score; shown here so a rank change has a visible cause.
    adj, live = eng.live_adjustment(h)
    if live and adj:
        cell += f' live {adj:+.4f}/{live["used"]}r'
    twin = duplicates().get(name)
    if twin:
        cell += f' dup={twin}'
    return cell


def promotion_sizing(name):
    eng = _engine()
    if eng is None:
        return None
    try:
        return {'model_slot': LEADER_SLOT,
                'genome': eng.genome_hash(domain.STRATEGIES_DIR / name), 'stake': 0}
    except Exception:
        return None


def prepare_live(name):
    return {}


def retire_live(old_name):
    """Nothing to flatten: no position exists. Whatever the old genome submitted for a
    round already in progress stands; the next round gets the new leader."""
    return True, [f'  {old_name}: no position to flatten; its submission for the current '
                  f'round (if any) stands until the new leader submits']


# --------------------------------------------------------------------- criterion 6

def _load(cfg_path):
    try:
        cfg = json.load(open(cfg_path))
        return cfg if isinstance(cfg, dict) else None
    except Exception:
        return None


def _save(cfg_path, cfg):
    json.dump(cfg, open(cfg_path, 'w'), indent=2)


def _known_targets():
    eng = _engine()
    m = eng.manifest() if eng else None
    return set(m['targets']) if m else set(TARGET_CHOICES)


def normalize_config(cfg_path, name):
    cfg = _load(cfg_path)
    if cfg is None:
        return False
    filled = {}
    if cfg.get('name') != name:
        filled['name'] = name
    if 'target' not in cfg:
        filled['target'] = 'target'
    if not filled:
        return False
    cfg.update(filled)
    _save(cfg_path, cfg)
    print(f'  filled config keys for {name}: '
          f'{", ".join(f"{k}={v!r}" for k, v in filled.items())}')
    return True


def sanitize_config(cfg_path, obs=None):
    return []


def repair_config(cfg_path, name, obs):
    """Fix the two knobs the engine itself reads or the template interprets: an unknown
    training target fails every evaluation, and a neutralization proportion outside
    [0, 1] is not neutralization."""
    cfg = _load(cfg_path)
    if cfg is None:
        return []
    repairs = []
    if cfg.get('target', 'target') not in _known_targets():
        repairs.append(f'target {cfg.get("target")!r} -> \'target\' (not a cached target)')
        cfg['target'] = 'target'
    if 'neutralize' in cfg:
        try:
            v = float(cfg['neutralize'])
            ok = NEUTRALIZE_RANGE[0] <= v <= NEUTRALIZE_RANGE[1]
        except (TypeError, ValueError):
            ok = False
        if not ok:
            repairs.append(f'neutralize {cfg["neutralize"]!r} -> 0.0 (outside [0, 1])')
            cfg['neutralize'] = 0.0
    if repairs:
        _save(cfg_path, cfg)
        for line in repairs:
            print(f'  repaired config for {name}: {line}')
    return repairs


def config_is_sane(cfg, name, obs):
    if not isinstance(cfg.get('name'), str) or cfg['name'] != name:
        return False
    if cfg.get('target', 'target') not in _known_targets():
        return False
    try:
        v = float(cfg.get('neutralize', 0.0) or 0.0)
    except (TypeError, ValueError):
        return False
    return NEUTRALIZE_RANGE[0] <= v <= NEUTRALIZE_RANGE[1]


def inject_experiments(cfg_path, obs):
    """Mechanical novelty for template spawns: a coin flip at training on one of the
    alternative 60-day targets Numerai's own target-ensemble notebook uses."""
    cfg = _load(cfg_path)
    if cfg is None or cfg.get('target', 'target') != 'target' or random.random() >= 0.5:
        return False
    cfg['target'] = random.choice(TARGET_CHOICES[1:])
    _save(cfg_path, cfg)
    print(f'  seeded target={cfg["target"]}')
    return True


def seed_config(cfg_path, name, obs):
    cfg = _load(cfg_path) or {}
    lgbm = dict(cfg.get('lgbm') or {})
    lgbm['colsample_bytree'] = round(random.uniform(0.05, 0.2), 3)
    cfg.update({'name': name, 'lgbm': lgbm,
                'neutralize': round(random.choice([0.0, 0.25, 0.5, 0.75]), 2)})
    cfg.setdefault('target', 'target')
    _save(cfg_path, cfg)


def tweak_config(parent_cfg_path, new_cfg_path, new_name):
    cfg = _load(parent_cfg_path)
    if cfg is None:
        print(f'  could not read parent config {parent_cfg_path}')
        return False
    try:
        n = float(cfg.get('neutralize', 0.0) or 0.0)
    except (TypeError, ValueError):
        n = 0.0
    cfg['neutralize'] = round(min(NEUTRALIZE_RANGE[1],
                                  max(NEUTRALIZE_RANGE[0], n + random.uniform(-0.1, 0.1))), 3)
    lgbm = cfg.get('lgbm')
    if isinstance(lgbm, dict):
        try:
            c = float(lgbm.get('colsample_bytree', 0.1))
            lgbm['colsample_bytree'] = round(min(COLSAMPLE_RANGE[1], max(
                COLSAMPLE_RANGE[0], c * random.uniform(0.8, 1.25))), 4)
        except (TypeError, ValueError):
            pass
    cfg['name'] = new_name
    _save(new_cfg_path, cfg)
    return True


def check_replayable(source, baseline_source, name):
    return None


def prepare_smoke_config(cfg, obs):
    return cfg


def check_smoke_state(raw, cfg, obs):
    """main.py runs numerai_engine.selfcheck() -- the genome's own fit() and predict()
    on a few thousand rows -- before its first state.json. A genome that cannot train
    or predict fails here rather than costing an evaluation slot."""
    verdict = raw.get('selfcheck')
    detail = raw.get('selfcheck_detail', '')
    if verdict == 'ok':
        return True, f'selfcheck ok ({detail})'
    if verdict is None:
        return False, 'main.py never ran the genome selfcheck'
    return False, f'genome selfcheck failed: {detail}'


def cleanup_scratch(scratch_name):
    activity_log_path(scratch_name).unlink(missing_ok=True)


# --------------------------------------------------------------- criterion 5 reports

def report_activity(performances, limit=None):
    eng = _engine()
    if eng is None:
        return
    rh = eng.reference_hash()
    ref = eng.result(rh) if rh else None
    st = eng.status()
    print(f'Numerai evaluator: {st["queued"]} queued; reference {rh or "not pinned"} '
          f'({st["reference_status"] or "not evaluated"}); payout weights '
          f'corr x{st["weights"]["corr"]}, mmc x{st["weights"]["mmc"]}')
    if ref and ref.get('status') == 'ok':
        print(f'  template on SELECT: corr {ref["mean_corr"]:.4f}, bmc {ref["mean_bmc"]:+.4f}')
    rows = []
    for name, _s in performances[:limit]:
        path = domain.STRATEGIES_DIR / name
        try:
            h = eng.genome_hash(path)
        except Exception:
            continue
        res = eng.result(h)
        if res is None:
            rows.append(f'  {name} [{h}]: queued')
            continue
        if res.get('status') != 'ok':
            rows.append(f'  {name} [{h}]: {res.get("status")} -- {str(res.get("reason"))[:160]}')
            continue
        p = eng.paired(res, ref)
        extra = (f', vs template {p["mean_diff"]:+.4f} (t {p["t"]:+.1f}, '
                 f'dCORR {p["corr_diff"]:+.4f}, dBMC {p["bmc_diff"]:+.4f})') if p else ''
        rows.append(f'  {name} [{h}]: corr {res["mean_corr"]:.4f}, bmc '
                    f'{res["mean_bmc"]:+.4f}, {res.get("wall_s")}s{extra}')
    if rows:
        print('Numerai genomes (SELECT eras):')
        for r in rows:
            print(r)


def stuck_report(performances, state, obs):
    return None


def report_regime(obs):
    pass


def report_experiments():
    """The overfitting meter: across every evaluated genome that beats the template on
    SELECT, does the advantage survive on the sealed HOLDOUT? Aggregate only -- per-
    strategy HOLDOUT numbers are not printed, because this log feeds the emperor and the
    point of a holdout is that nothing optimizes against it."""
    eng = _engine()
    if eng is None:
        return
    rh = eng.reference_hash()
    if not rh:
        return
    ref_sel = eng.result(rh)
    ref_hold = eng._read_json(eng.holdout_path(rh))
    if not ref_sel or not ref_hold:
        return
    sel_diffs, hold_diffs = [], []
    for p in eng.RESULTS_DIR.glob('*.full.json'):
        res = eng._read_json(p)
        if not res or res.get('status') != 'ok' or res.get('hash') == rh:
            continue
        sp = eng.paired(res, ref_sel)
        hold = eng._read_json(eng.holdout_path(res['hash']))
        if not sp or not hold or sp['lcb'] <= 0:
            continue
        hp = eng.holdout_paired(hold, ref_hold)
        if hp:
            sel_diffs.append(sp['mean_diff'])
            hold_diffs.append(hp['mean_diff'])
    if sel_diffs:
        n = len(sel_diffs)
        print(f'Overfitting meter: {n} genome(s) beat the template on SELECT by '
              f'{sum(sel_diffs) / n:+.4f} on average; on the sealed HOLDOUT the same genomes '
              f'average {sum(hold_diffs) / n:+.4f}, and {sum(d > 0 for d in hold_diffs)}/{n} '
              f'still beat it there.')


def report_live(live_name):
    """Per slot: what was last submitted, and Numerai's live scores so far -- interim
    (still resolving, labelled with how many of the 60 business days are in) as well as
    final -- with each evolved slot paired against the template slot on the payout
    metric. Interim scores start ~6 days after a round opens and are noisy until late in
    its 60 days. The per-slot lines are a read-out; the per-genome lines below them are
    the live ledger, whose `adj` IS added to each genome's score (see
    numerai_engine.live_adjustment)."""
    eng = _engine()
    if eng is None:
        return
    rounds = sorted((d for d in eng.SUBMISSIONS_DIR.glob('*') if d.is_dir()),
                    key=lambda d: int(d.name))
    if not rounds:
        print(f'Numerai live: {live_name} is promoted; nothing submitted yet')
        return
    latest = rounds[-1]
    print(f'Numerai live (submissions: {len(rounds)} round(s), latest {latest.name}):')
    for slot in (LEADER_SLOT, *RANK_SLOTS, BASELINE_SLOT):
        r = eng._read_json(latest / f'{slot}.json')
        sub = (f'{r.get("status")} {r.get("strategy")} [{r.get("genome")}]'
               + ('' if r.get('status') == 'submitted' else f' -- {r.get("reason")}')
               if r else 'nothing this round')
        line = f'  {slot}: {sub}'
        summ = eng.live_summary(slot, None if slot == BASELINE_SLOT else BASELINE_SLOT)
        if summ and summ['rounds']:
            line += (f'; live scores on {summ["rounds"]} round(s) ({summ["final"]} final, '
                     f'{summ["interim"]} interim at day {summ["min_day"]}-{summ["max_day"]}'
                     f'/60): corr60 {summ["mean_corr60"]:+.4f}, mmc60 '
                     f'{summ["mean_mmc60"]:+.4f}')
            vs = summ.get('vs_baseline')
            if vs:
                line += (f'; vs template {vs["mean_diff"]:+.4f} payout metric, better in '
                         f'{vs["wins"]}/{vs["rounds"]} rounds')
        elif r:
            line += '; no live scores yet (they start ~6 days after a round opens)'
        print(line)
    led = eng._live_ledger()
    genomes = led.get('genomes') or {}
    if genomes:
        print('  live ledger (per genome, vs template, pooled over its family; adj is '
              'added to the score):')
    for h, g in sorted(genomes.items()):
        rounds = g['rounds']
        adj, live = eng.live_adjustment(h)
        line = (f'    [{h}] {len(rounds)} round(s) '
                f'({sum(e["resolved"] for e in rounds.values())} final), slots '
                f'{",".join(sorted({e["slot"] for e in rounds.values()}))}')
        if live:
            line += (f': family of {live["family"]}, {live["used"]} round(s) used '
                     f'({live["own"]} own): mean {live["mean"]:+.4f} sd {live["sd"]:.4f} '
                     f'n_eff {live["n_eff"]:.2f} t {live["t"]:+.1f} -> adj {adj:+.4f}')
            if live['n_eff'] >= LIVE_VETO_MIN_NEFF and live['t'] <= -LIVE_VETO_T:
                line += ' VETOED'
        else:
            line += f': none past day {eng.LIVE_MIN_DAY} yet, adj 0'
        print(line)
    for u in led.get('unattributed') or []:
        print(f'    unattributed: {u["slot"]} round {u["round"]} submission '
              f'{u["submission"]} matches no submission record')


def _pid_alive():
    eng = _engine()
    if eng is None:
        return False
    try:
        pid = int(eng.PID_FILE.read_text().strip())
        return 'numerai_engine' in Path(f'/proc/{pid}/cmdline').read_bytes().decode(
            'utf-8', 'replace')
    except Exception:
        return False


def ensure_background_jobs():
    """Keep the one evaluator daemon alive. Started detached (own session) so a TERM to
    monitor's process group does not kill an evaluation halfway."""
    if _pid_alive():
        return
    eng = _engine()
    if eng is None:
        return
    import subprocess
    eng.DATA_DIR.mkdir(parents=True, exist_ok=True)
    logf = open(eng.LOG_FILE, 'a')
    proc = subprocess.Popen([eng.PYTHON, '-u', '/opt/tools/numerai_engine.py', '--daemon'],
                            stdout=logf, stderr=subprocess.STDOUT, preexec_fn=os.setsid)
    eng.PID_FILE.write_text(str(proc.pid))
    print(f'Started numerai evaluator (pid {proc.pid}) -> {eng.LOG_FILE}')


def background_jobs_alive():
    return _pid_alive()


# --------------------------------------------------------------------- group 7

def prompt_facts():
    eng = _engine()
    w = eng.weights() if eng else {'corr': 3.0, 'mmc': 15.0, 'target': 'target_jupiter_60'}
    ref = None
    if eng:
        rh = eng.reference_hash()
        ref = eng.result(rh) if rh else None
    return {
        'starting_score': STARTING_SCORE,
        'score_scale': eng.SCORE_SCALE if eng else 1000.0,
        'corr_mult': w['corr'],
        'mmc_mult': w['mmc'],
        'payout_target': w.get('target', 'target_jupiter_60'),
        'eval_timeout_s': eng.EVAL_TIMEOUT_S['full'] if eng else 1800,
        'plausible_corr_ceiling': eng.PLAUSIBLE_CORR_CEILING if eng else 0.10,
        'duplicate_score': DUPLICATE_SCORE,
        'template_corr': (ref or {}).get('mean_corr'),
        'template_bmc': (ref or {}).get('mean_bmc'),
        'null_baseline': ("the template genome (Numerai's example LightGBM model, which "
                          "scores BMC ~0 because it is essentially Numerai's own benchmark)"),
    }
