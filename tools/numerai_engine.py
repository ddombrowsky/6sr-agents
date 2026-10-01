#!/usr/bin/env python3
"""The numerai domain's judge: genome snapshots, the evaluation queue, the child harness
that trains and predicts, scoring, and the serial evaluator daemon. See NUMERAI.md.

WHO DOES WHAT
=============
A strategy's genome is every *.py in its directory except main.py, plus config.json
(minus `name`). Its identity is the sha256 of those bytes -- `genome_hash()` -- so two
strategies with the same genome share one evaluation and a renamed clone costs nothing.

  main.py (the strategy process)  -> request(name, '.')      queue my genome, log results
  numerai_engine.py --daemon      -> evaluates the queue, ONE genome at a time
  domain_numerai.score_path()     -> score(result, reference)   cheap: reads the cache
  sr_agent_tools.backtest_numerai_strategy -> backtest(dir)  the QUICK split, synchronous

Nothing a strategy writes is ever read as a score. The daemon (root) trains and predicts
by running THIS file as `--child` under uid `nobody`, and scores the predictions itself.
The child is handed only the training rows and the held-out FEATURES; the held-out
targets file is chmod 0600 (owner: the volume's user), so genome code running in the
child cannot open it. That stops a genome reading answers at evaluation time. It does
not stop the revision LLM, which runs as root, from reading them while it writes the
genome -- the plausibility ceiling, the sealed HOLDOUT and, in Phase 2, Numerai's own
live scores are the defences against that (NUMERAI.md "Design problem 2").

SPLITS (eras are weekly; the target looks ~13 eras ahead, hence the embargoes)
=======
  full   train every 4th era of 1..574, SELECT every 2nd era of 588..1000,
         HOLDOUT every era of 1014..1226 -- the daemon's split. SELECT is what ranks;
         HOLDOUT is written to a separate file and only the promotion gate and an
         aggregate overfitting line ever read it.
  quick  train every 16th era, SELECT every 8th era of 588..1000, no HOLDOUT -- for the
         revision agent's backtest tool. ~1.5 min instead of ~6.
  smoke  2 training eras, 1 prediction era, never scored -- main.py's selfcheck, so the
         loop's 120s smoke test exercises model.py and not only main.py.

THE SCORE
=========
Per SELECT era, metric = CORR_MULT * CORR + MMC_MULT * BMC, with the multipliers read
from the live round's payout config (BMC against Numerai's v53_lgbm_ender60 benchmark is
the offline stand-in for MMC). The genome's per-era metric minus the REFERENCE genome's
(the template, pinned on first evaluation) is the paired difference d. Phase 0 measured
that a paired difference is 2-3x less noisy than an absolute score, and that consecutive
eras are strongly autocorrelated, so SE(d) uses an autocorrelation-corrected effective
sample size. Score = STARTING_SCORE + SCORE_SCALE * (mean(d) - SE(d)): a lower confidence
bound, so a noisy genome cannot outrank a steady one on luck.
"""
import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

import numpy as np

DATA_DIR = Path(os.environ.get('NUMERAI_DATA_DIR', '/opt/numerai_data'))
CACHE_DIR = DATA_DIR / 'cache' / 'v5.3_medium'
GENOMES_DIR = DATA_DIR / 'genomes'
QUEUE_DIR = DATA_DIR / 'queue'
RESULTS_DIR = DATA_DIR / 'results'
HEAVY_LOCK = DATA_DIR / '.heavy.lock'
QUEUE_LOCK = DATA_DIR / '.queue.lock'
PAYOUT_FILE = DATA_DIR / 'payout.json'
REFERENCE_FILE = RESULTS_DIR / 'reference.json'
PID_FILE = DATA_DIR / 'evaluator.pid'
LOG_FILE = DATA_DIR / 'evaluator.log'
TRADES_DIR = Path(os.environ.get('NUMERAI_TRADES_DIR', '/opt/trades'))
TEMPLATE_DIR = Path(os.environ.get('NUMERAI_TEMPLATE_DIR', '/opt/template_repo_numerai'))
PYTHON = os.environ.get('STRATEGY_PYTHON', '/opt/agents/venv/bin/python')

REFERENCE_REQUESTER = '__reference__'
SMOKE_PREFIX = 'smoketest_'     # monitor.main_py_is_sane's scratch-run names
BMC_BENCHMARK = 'v53_lgbm_ender60'

SPLITS = {
    'full': {'train_every': 4, 'select': (588, 1000, 2), 'holdout': (1014, 1226, 1)},
    'quick': {'train_every': 16, 'select': (588, 1000, 8), 'holdout': None},
    'smoke': {'train_eras': (420, 540), 'select': (900, 900, 1), 'holdout': None},
}

# Hard limits on one child run. Every genome gets the same budget, so the loop cannot
# select for "uses more CPU". Phase 0: the example model takes ~6 min on the full split.
EVAL_TIMEOUT_S = {'full': int(os.environ.get('NUMERAI_EVAL_TIMEOUT_S', 1800)),
                  'quick': 600, 'smoke': 100}
EVAL_THREADS = {'full': 8, 'quick': 8, 'smoke': 2}

# Payout multipliers for round 1366 (read from the API 2026-10-01: corr60 x3.0,
# mmc60 x15.0, target_ender_60). Fallback only -- refresh_payout_weights() replaces them
# from the live round once a day.
DEFAULT_WEIGHTS = {'corr': 3.0, 'mmc': 15.0, 'target': 'target_ender_60', 'round': 1366}

STARTING_SCORE = 1000.0
SCORE_SCALE = 1000.0
# A failed genome (crash, timeout, garbage predictions) ranks below anything that ran.
ERROR_SCORE = STARTING_SCORE - 100.0
# Real models live at a mean per-era CORR of 0.01-0.05; Phase 0's baseline is 0.029. A
# genome far above this has almost certainly seen the answers. Scored, logged, and ranked
# at the bottom rather than trusted.
PLAUSIBLE_CORR_CEILING = 0.10
IMPLAUSIBLE_SCORE = STARTING_SCORE - 500.0


def log(msg):
    print(f'[{time.strftime("%Y-%m-%d %H:%M:%S")}] {msg}', flush=True)


def _write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    tmp.write_text(json.dumps(obj, indent=1))
    os.replace(tmp, path)


def _read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def manifest():
    return _read_json(CACHE_DIR / 'manifest.json')


def ready():
    """(ok, reason): is there a data cache to evaluate against?"""
    m = manifest()
    if not m:
        return False, f'no data cache at {CACHE_DIR} (run /opt/numerai_phase0.py cache)'
    return True, ''


# ------------------------------------------------------------------------ genomes

def _genome_files(strategy_dir):
    d = Path(strategy_dir)
    files = {}
    for p in sorted(d.iterdir()):
        if not p.is_file() or p.name.startswith('.'):
            continue
        if p.suffix == '.py' and p.name != 'main.py':
            files[p.name] = p.read_bytes()
    try:
        cfg = json.loads((d / 'config.json').read_text())
    except Exception:
        cfg = {}
    if isinstance(cfg, dict):
        cfg.pop('name', None)
    files['config.json'] = json.dumps(cfg, sort_keys=True, indent=1).encode()
    return files


def genome_hash(strategy_dir):
    h = hashlib.sha256()
    for name, data in sorted(_genome_files(strategy_dir).items()):
        h.update(name.encode() + b'\0' + hashlib.sha256(data).digest())
    return h.hexdigest()[:16]


def snapshot(strategy_dir):
    """Copy the genome to GENOMES_DIR/<hash>/, immutable and world-readable. -> hash."""
    files = _genome_files(strategy_dir)
    h = genome_hash(strategy_dir)
    dest = GENOMES_DIR / h
    if not dest.exists():
        GENOMES_DIR.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=f'.{h}.', dir=GENOMES_DIR))
        for name, data in files.items():
            (tmp / name).write_bytes(data)
            os.chmod(tmp / name, 0o644)
        os.chmod(tmp, 0o755)
        try:
            os.rename(tmp, dest)
        except OSError:
            shutil.rmtree(tmp, ignore_errors=True)   # lost a race; the winner's is identical
    return h


# ---------------------------------------------------------------- results + queue

def result_path(h, split='full'):
    return RESULTS_DIR / f'{h}.{split}.json'


def holdout_path(h):
    return RESULTS_DIR / f'{h}.full.holdout.json'


def result(h, split='full'):
    return _read_json(result_path(h, split))


def queue_entries():
    out = []
    for p in sorted(QUEUE_DIR.glob('*.json')):
        e = _read_json(p)
        if e:
            out.append(e)
    return out


def _log_activity(name, h, res):
    """One line per (strategy, genome) evaluation in /opt/trades/<name>.log -- what
    DOMAIN.activity() counts. Deduplicated on the genome hash."""
    if not name or name == REFERENCE_REQUESTER:
        return
    path = TRADES_DIR / f'{name}.log'
    try:
        if path.exists():
            for line in path.read_text().splitlines()[-50:]:
                try:
                    if json.loads(line).get('genome') == h:
                        return
                except Exception:
                    continue
        TRADES_DIR.mkdir(parents=True, exist_ok=True)
        with open(path, 'a') as f:
            f.write(json.dumps({'timestamp': time.time(), 'genome': h,
                                'status': res.get('status'),
                                'mean_corr': res.get('mean_corr'),
                                'mean_bmc': res.get('mean_bmc')}) + '\n')
    except Exception as e:
        log(f'could not log activity for {name}: {e}')


def request(name, strategy_dir, priority=False):
    """Queue this directory's genome for a full evaluation (or log it if already done).
    -> genome hash. Safe to call every tick: idempotent.

    A monitor.py smoke run (main_py_is_sane names its scratch copy `smoketest_*`) never
    queues: the genome it is testing may be reverted a moment later, and on the first
    numerai cycle one such run cost the evaluator a 10-minute evaluation of a genome no
    strategy ended up running. Genomes that pass the gates are queued by
    DOMAIN.replay() during provisioning, and by their own main.py once started.
    """
    h = snapshot(strategy_dir)
    if name.startswith(SMOKE_PREFIX):
        return h
    res = result(h)
    if res is not None:
        _log_activity(name, h, res)
        return h
    QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    with open(QUEUE_LOCK, 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        path = QUEUE_DIR / f'{h}.json'
        entry = _read_json(path) or {'hash': h, 'created': time.time(), 'requesters': []}
        if name not in entry['requesters']:
            entry['requesters'].append(name)
        entry['priority'] = bool(entry.get('priority') or priority)
        _write_json(path, entry)
    return h


def reference_hash():
    ref = _read_json(REFERENCE_FILE)
    return ref.get('hash') if ref else None


def pin_reference():
    """The reference is the template genome as it was the first time this ran. Pinned,
    so an edit to the template repo cannot silently move every score at once."""
    h = reference_hash()
    if h:
        return h
    if not (TEMPLATE_DIR / 'model.py').exists():
        return None
    h = snapshot(TEMPLATE_DIR)
    _write_json(REFERENCE_FILE, {'hash': h, 'pinned': time.time(),
                                 'source': str(TEMPLATE_DIR)})
    return h


# ---------------------------------------------------------------------- weights

def weights():
    w = _read_json(PAYOUT_FILE)
    if w and isinstance(w.get('corr'), (int, float)) and isinstance(w.get('mmc'), (int, float)):
        return w
    return dict(DEFAULT_WEIGHTS)


def refresh_payout_weights(max_age_s=24 * 3600):
    """Re-read the live round's payout multipliers. Network failure keeps the old ones."""
    w = _read_json(PAYOUT_FILE) or {}
    if w and time.time() - w.get('fetched', 0) < max_age_s:
        return w
    try:
        import requests
        q = ('{ rounds(tournament: 8, number: 0) { number target roundScoreConfigs '
             '{ displayName isPayout defaultMultiplier } } }')
        r = requests.post('https://api-tournament.numer.ai', json={'query': q}, timeout=20)
        rnd = r.json()['data']['rounds'][0]
        corr = mmc = None
        for c in rnd['roundScoreConfigs']:
            if not c['isPayout']:
                continue
            if 'mmc' in c['displayName']:
                mmc = float(c['defaultMultiplier'])
            elif 'corr' in c['displayName']:
                corr = float(c['defaultMultiplier'])
        if corr is None or mmc is None:
            raise ValueError(f'no corr/mmc payout config in round {rnd["number"]}')
        w = {'corr': corr, 'mmc': mmc, 'target': rnd['target'], 'round': rnd['number'],
             'fetched': time.time()}
        _write_json(PAYOUT_FILE, w)
        log(f'payout weights: corr x{corr}, mmc x{mmc}, target {rnd["target"]} '
            f'(round {rnd["number"]})')
    except Exception as e:
        log(f'could not refresh payout weights ({e}); keeping {weights()}')
    return weights()


# ------------------------------------------------------------------------ child

def _era_range(spec):
    lo, hi, step = spec
    return np.arange(lo, hi + 1, step)


def _rows_for(eras_arr, wanted):
    return np.flatnonzero(np.isin(eras_arr, wanted))


def _split_eras(split, train_eras_all):
    s = SPLITS[split]
    if 'train_eras' in s:
        train = np.array(s['train_eras'])
    else:
        train = train_eras_all[::s['train_every']]
    parts = {'select': _era_range(s['select'])}
    if s.get('holdout'):
        parts['holdout'] = _era_range(s['holdout'])
    return train, parts


def child_main(genome_dir, split, out_dir):
    """Runs as `nobody`. Train on the split's training rows, predict its held-out
    features, write pred_<part>.npy. Never sees a held-out target."""
    import importlib
    import inspect
    out = Path(out_dir)
    t0 = time.time()
    m = manifest()
    cfg = _read_json(Path(genome_dir) / 'config.json', {}) or {}
    tr = CACHE_DIR / 'train'
    E = np.load(tr / 'era.npy', mmap_mode='r')
    train_eras, parts = _split_eras(split, np.unique(E))
    rows = _rows_for(np.asarray(E), train_eras)
    targets = m['targets']
    tname = cfg.get('target', 'target')
    if tname not in targets:
        raise ValueError(f'config target {tname!r} is not one of the {len(targets)} '
                         f'cached targets')
    T = np.load(tr / 'targets.npy', mmap_mode='r')
    y = np.asarray(T[rows, targets.index(tname)], dtype=np.float32)
    keep = ~np.isnan(y)
    rows, y = rows[keep], y[keep]
    X = np.asarray(np.load(tr / 'X.npy', mmap_mode='r')[rows])
    eras = np.asarray(E[rows])

    def train_target(name):
        """Any cached target for exactly the training rows fit() was given (NaN where
        that target has not resolved)."""
        return np.asarray(T[rows, targets.index(name)], dtype=np.float32)

    data = {'feature_names': m['features'], 'target_names': targets,
            'train_target': train_target}

    sys.path.insert(0, str(genome_dir))
    model_mod = importlib.import_module('model')
    fit, predict = model_mod.fit, model_mod.predict
    kwargs = {}
    try:
        if 'data' in inspect.signature(fit).parameters:
            kwargs['data'] = data
    except (TypeError, ValueError):
        pass
    model = fit(X, y, eras, cfg, **kwargs)
    fit_s = time.time() - t0
    del X, y
    print(f'fit {fit_s:.0f}s on {len(rows)} rows', flush=True)

    va = CACHE_DIR / 'validation'
    VE = np.asarray(np.load(va / 'era.npy', mmap_mode='r'))
    VX = np.load(va / 'X.npy', mmap_mode='r')
    timings = {'fit_s': round(fit_s), 'train_rows': int(len(rows))}
    for part, wanted in parts.items():
        t1 = time.time()
        prow = _rows_for(VE, wanted)
        pred = predict(model, np.asarray(VX[prow]), VE[prow], cfg)
        pred = np.asarray(pred, dtype=np.float32).reshape(-1)
        if pred.shape[0] != prow.shape[0]:
            raise ValueError(f'predict() returned {pred.shape[0]} values for '
                             f'{prow.shape[0]} rows')
        np.save(out / f'pred_{part}.npy', pred)
        timings[f'predict_{part}_s'] = round(time.time() - t1)
        print(f'predicted {part}: {len(prow)} rows in {time.time() - t1:.0f}s', flush=True)
    _write_json(out / 'done.json', timings)


def _drop_privileges():
    os.setsid()
    if os.getuid() == 0:
        os.setgroups([])
        os.setgid(65534)
        os.setuid(65534)


def protect_targets():
    """Held-out targets readable by their owner and root only -- never by `nobody`.
    Training targets stay readable: fit() needs them."""
    p = CACHE_DIR / 'validation' / 'targets.npy'
    try:
        if p.exists() and (p.stat().st_mode & 0o077):
            os.chmod(p, 0o600)
    except Exception as e:
        log(f'could not protect {p}: {e}')


def run_child(h, split):
    """-> (ok, detail_dict, out_dir). Caller removes out_dir."""
    protect_targets()
    genome_dir = GENOMES_DIR / h
    out = Path(tempfile.mkdtemp(prefix=f'eval_{h}_{split}_'))
    os.chmod(out, 0o777)
    threads = str(EVAL_THREADS[split])
    env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': '/tmp',
           'OMP_NUM_THREADS': threads, 'OPENBLAS_NUM_THREADS': threads,
           'MKL_NUM_THREADS': threads, 'PYTHONDONTWRITEBYTECODE': '1',
           'NUMERAI_DATA_DIR': str(DATA_DIR)}
    cmd = [PYTHON, '-u', str(Path(__file__).resolve()), '--child', str(genome_dir), split,
           str(out)]
    t0 = time.time()
    proc = subprocess.Popen(cmd, cwd=str(out), env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True,
                            preexec_fn=_drop_privileges)
    try:
        output, _ = proc.communicate(timeout=EVAL_TIMEOUT_S[split])
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, 9)
        except Exception:
            pass
        proc.communicate()
        return False, {'reason': f'timed out after {EVAL_TIMEOUT_S[split]}s (the {split} '
                                 f'budget)'}, out
    tail = ' | '.join((output or '').strip().splitlines()[-4:])
    if proc.returncode != 0 or not (out / 'done.json').exists():
        return False, {'reason': f'child exited rc={proc.returncode}: {tail[-600:]}'}, out
    detail = _read_json(out / 'done.json', {})
    detail['wall_s'] = round(time.time() - t0)
    return True, detail, out


# ---------------------------------------------------------------------- scoring

def _fast_corr(pred, target):
    from scipy.stats import norm, rankdata
    ranked = (rankdata(pred, method='average') - 0.5) / len(pred)
    g = norm.ppf(ranked)
    p = np.sign(g) * np.abs(g) ** 1.5
    t = target - target.mean()
    t = np.sign(t) * np.abs(t) ** 1.5
    return float(np.corrcoef(p, t)[0, 1])


def score_part(pred, wanted):
    """Per-era CORR and BMC of `pred` over the validation rows of eras `wanted`.
    -> (eras, corr, bmc, problems)."""
    import pandas as pd
    from numerai_tools.scoring import correlation_contribution
    va = CACHE_DIR / 'validation'
    m = manifest()
    VE = np.asarray(np.load(va / 'era.npy', mmap_mode='r'))
    rows = _rows_for(VE, wanted)
    VT = np.asarray(np.load(va / 'targets.npy', mmap_mode='r')[rows, 0], dtype=np.float64)
    b_idx = m['splits']['validation']['bench_cols'].index(BMC_BENCHMARK)
    VB = np.asarray(np.load(va / 'bench.npy', mmap_mode='r')[rows, b_idx], dtype=np.float64)
    eras_of = VE[rows]
    problems = []
    if not np.isfinite(pred).all():
        problems.append(f'{int((~np.isfinite(pred)).sum())} non-finite predictions')
        pred = np.nan_to_num(pred, nan=0.5, posinf=1.0, neginf=0.0)
    out_eras, corr, bmc, flat = [], [], [], 0
    for era in np.unique(eras_of):
        sel = (eras_of == era) & ~np.isnan(VT)
        if sel.sum() < 100:
            continue
        p, t, b = pred[sel], VT[sel], VB[sel]
        if np.std(p) == 0:
            flat += 1
            c = bm = 0.0
        else:
            c = _fast_corr(p, t)
            bm = float(correlation_contribution(
                pd.DataFrame({'prediction': p}), pd.Series(b, name='benchmark'),
                pd.Series(t, name='target'))['prediction'])
        out_eras.append(int(era))
        corr.append(c)
        bmc.append(bm)
    if flat:
        problems.append(f'constant predictions in {flat} of {len(out_eras)} eras')
    return out_eras, corr, bmc, problems


def evaluate(h, split='full'):
    """Run, score and cache one genome on one split. Holds the heavy lock, so no two
    evaluations ever overlap (Phase 0: overlapping LightGBM fits ran 6x slower)."""
    HEAVY_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(HEAVY_LOCK, 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        cached = result(h, split)
        if cached is not None:
            return cached
        ok, detail, out = run_child(h, split)
        res = {'hash': h, 'split': split, 'finished': time.time(), **detail}
        try:
            if not ok:
                res['status'] = 'error'
            else:
                _, parts = _split_eras(split, np.arange(1, 575))
                problems_all = []
                for part, wanted in parts.items():
                    pred = np.load(out / f'pred_{part}.npy')
                    eras, corr, bmc, problems = score_part(pred, wanted)
                    problems_all += [f'{part}: {p}' for p in problems]
                    block = {'eras': eras, 'corr': corr, 'bmc': bmc,
                             'mean_corr': float(np.mean(corr)) if corr else None,
                             'mean_bmc': float(np.mean(bmc)) if bmc else None}
                    if part == 'holdout':
                        _write_json(holdout_path(h), {'hash': h, **block})
                    else:
                        res.update(block)
                res['problems'] = problems_all
                if any('constant predictions' in p or 'non-finite' in p
                       for p in problems_all):
                    res['status'] = 'error'
                    res['reason'] = '; '.join(problems_all)
                elif split != 'smoke' and (res.get('mean_corr') or 0) > PLAUSIBLE_CORR_CEILING:
                    res['status'] = 'implausible'
                    res['reason'] = (f'mean SELECT CORR {res["mean_corr"]:.4f} is above the '
                                     f'{PLAUSIBLE_CORR_CEILING} plausibility ceiling: treated '
                                     f'as a leak, not skill')
                else:
                    res['status'] = 'ok'
        except Exception as e:
            res['status'] = 'error'
            res['reason'] = f'scoring failed: {type(e).__name__}: {e}'
        finally:
            shutil.rmtree(out, ignore_errors=True)
        _write_json(result_path(h, split), res)
        return res


def _neff_se(d, max_lag=7):
    n = len(d)
    if n < 3 or np.std(d) == 0:
        return float(n), 0.0
    ac = []
    for k in range(1, min(max_lag, n - 2) + 1):
        a = np.corrcoef(d[:-k], d[k:])[0, 1]
        ac.append(0.0 if not np.isfinite(a) else a)
    n_eff = n / (1 + 2 * sum(max(a, 0.0) * (1 - k / n) for k, a in enumerate(ac, 1)))
    return float(n_eff), float(np.std(d) / np.sqrt(n_eff))


def paired(res, ref, w=None):
    """Paired per-era comparison of a result against the reference's, on the payout
    metric. -> dict, or None if either is unusable."""
    if not res or not ref or res.get('status') != 'ok' or ref.get('status') != 'ok':
        return None
    w = w or weights()
    a = {e: w['corr'] * c + w['mmc'] * b
         for e, c, b in zip(res['eras'], res['corr'], res['bmc'])}
    r = {e: w['corr'] * c + w['mmc'] * b
         for e, c, b in zip(ref['eras'], ref['corr'], ref['bmc'])}
    common = sorted(set(a) & set(r))
    if len(common) < 5:
        return None
    d = np.array([a[e] - r[e] for e in common])
    dc = np.mean([c for e, c in zip(res['eras'], res['corr']) if e in r]) - \
        np.mean([c for e, c in zip(ref['eras'], ref['corr']) if e in a])
    db = np.mean([b for e, b in zip(res['eras'], res['bmc']) if e in r]) - \
        np.mean([b for e, b in zip(ref['eras'], ref['bmc']) if e in a])
    n_eff, se = _neff_se(d)
    mean = float(d.mean())
    return {'eras': len(common), 'mean_diff': mean, 'se': se, 'n_eff': round(n_eff),
            't': (mean / se) if se else 0.0, 'lcb': mean - se,
            'corr_diff': float(dc), 'bmc_diff': float(db)}


def score(res, ref=None):
    """-> (score, why). The number monitor.py ranks on."""
    if res is None:
        return STARTING_SCORE, 'not evaluated yet'
    status = res.get('status')
    if status == 'implausible':
        return IMPLAUSIBLE_SCORE, res.get('reason', 'implausible')
    if status != 'ok':
        return ERROR_SCORE, res.get('reason', 'evaluation failed')
    if ref is None:
        rh = reference_hash()
        ref = result(rh) if rh else None
    p = paired(res, ref)
    if p is None:
        return STARTING_SCORE, 'reference not evaluated yet'
    return STARTING_SCORE + SCORE_SCALE * p['lcb'], (
        f'{p["mean_diff"]:+.4f} +/- {p["se"]:.4f} vs template over {p["eras"]} eras')


# --------------------------------------------------------------- quick / smoke

def backtest(strategy_dir):
    """Synchronous QUICK evaluation of a strategy directory, paired against the template's
    quick result -- the revision agent's fitness check. Waits for the heavy lock."""
    ok, why = ready()
    if not ok:
        return {'error': why}
    h = snapshot(strategy_dir)
    ref_h = pin_reference()
    res = evaluate(h, 'quick')
    ref = evaluate(ref_h, 'quick') if ref_h else None
    out = {'genome': h, 'split': 'quick (train every 16th era, SELECT every 8th era)',
           'status': res.get('status'), 'reason': res.get('reason'),
           'mean_corr': res.get('mean_corr'), 'mean_bmc': res.get('mean_bmc'),
           'fit_s': res.get('fit_s'), 'wall_s': res.get('wall_s'),
           'template_mean_corr': ref.get('mean_corr') if ref else None,
           'template_mean_bmc': ref.get('mean_bmc') if ref else None,
           'weights': {k: weights()[k] for k in ('corr', 'mmc')}}
    p = paired(res, ref)
    if p:
        out['vs_template'] = p
        out['beats_template'] = p['lcb'] > 0
    full = result(h)
    if full and full.get('status') == 'ok':
        out['full_evaluation'] = {'mean_corr': full['mean_corr'],
                                  'mean_bmc': full['mean_bmc'],
                                  'score': score(full)[0]}
    else:
        out['full_evaluation'] = ('queued' if (QUEUE_DIR / f'{h}.json').exists()
                                  else full.get('status') if full else 'not requested')
    return out


def selfcheck(strategy_dir):
    """(ok, reason): can this genome fit and predict at all? A few thousand rows, a
    tight timeout, no scoring -- for the loop's 120s smoke test.

    Deliberately does NOT take the heavy lock: waiting behind a ~7-minute evaluation would
    fail every smoke test. Two threads, so it disturbs a running evaluation as little as
    possible. The verdict is cached by genome hash, because every strategy start runs
    this and a cycle starts several strategies at once: measured on the first numerai
    cycle, uncached selfchecks piled on top of the evaluator took 11-74s and one timed
    out, failing a genome that was fine. A timeout is NOT cached -- it may be contention.
    """
    ok, why = ready()
    if not ok:
        return False, why
    h = snapshot(strategy_dir)
    cached = _read_json(RESULTS_DIR / f'{h}.smoke.json')
    if cached is not None:
        return bool(cached['ok']), f'{cached["reason"]} (cached)'
    good, detail, out = run_child(h, 'smoke')
    try:
        if not good:
            verdict = (False, detail.get('reason', 'failed'))
        else:
            pred = np.load(out / 'pred_select.npy')
            if not np.isfinite(pred).all():
                verdict = (False, 'predict() returned non-finite values')
            elif np.std(pred) == 0:
                verdict = (False, 'predict() returned a constant')
            else:
                verdict = (True, f'fit+predict ok in {detail.get("wall_s")}s')
    finally:
        shutil.rmtree(out, ignore_errors=True)
    if not verdict[1].startswith('timed out'):
        _write_json(RESULTS_DIR / f'{h}.smoke.json', {'ok': verdict[0], 'reason': verdict[1]})
    return verdict


# ---------------------------------------------------------------------- daemon

def _next_job():
    entries = queue_entries()
    if not entries:
        return None
    ref = reference_hash()
    entries.sort(key=lambda e: (e['hash'] != ref, not e.get('priority'), e['created']))
    return entries[0]


def daemon(poll_s=15):
    PID_FILE.write_text(str(os.getpid()))
    log(f'numerai evaluator started (pid {os.getpid()})')
    protect_targets()
    while True:
        try:
            ok, why = ready()
            if not ok:
                log(why)
                time.sleep(300)
                continue
            refresh_payout_weights()
            ref_h = pin_reference()
            if ref_h and result(ref_h) is None:
                request(REFERENCE_REQUESTER, GENOMES_DIR / ref_h if (GENOMES_DIR / ref_h).exists()
                        else TEMPLATE_DIR, priority=True)
            job = _next_job()
            if job is None:
                time.sleep(poll_s)
                continue
            h = job['hash']
            log(f'evaluating {h} for {", ".join(job["requesters"])} '
                f'({len(queue_entries())} queued)')
            res = evaluate(h, 'full')
            s, why = score(res)
            log(f'{h}: {res.get("status")} corr={res.get("mean_corr")} '
                f'bmc={res.get("mean_bmc")} wall={res.get("wall_s")}s score={s:.1f} ({why})')
            entry = _read_json(QUEUE_DIR / f'{h}.json') or job
            for name in entry.get('requesters', []):
                _log_activity(name, h, res)
            (QUEUE_DIR / f'{h}.json').unlink(missing_ok=True)
        except Exception:
            log('evaluator loop error:\n' + traceback.format_exc())
            time.sleep(60)


def status():
    rh = reference_hash()
    ref = result(rh) if rh else None
    return {'ready': ready()[0], 'reference': rh,
            'reference_status': ref.get('status') if ref else None,
            'queued': len(queue_entries()), 'weights': weights()}


if __name__ == '__main__':
    if len(sys.argv) >= 2 and sys.argv[1] == '--child':
        child_main(sys.argv[2], sys.argv[3], sys.argv[4])
    elif len(sys.argv) >= 2 and sys.argv[1] == '--daemon':
        daemon()
    elif len(sys.argv) >= 3 and sys.argv[1] == '--backtest':
        print(json.dumps(backtest(sys.argv[2]), indent=1))
    elif len(sys.argv) >= 3 and sys.argv[1] == '--selfcheck':
        print(selfcheck(sys.argv[2]))
    else:
        print(json.dumps(status(), indent=1))
