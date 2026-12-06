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

DATA (since 2026-11-01): Numerai Classic v6.0 "Unity", built by /opt/numerai_v6_cache.py.
Since SPLIT_VERSION 6 (2026-11-12) the `all` feature set, cache/v6.0_all: 1017 int8
features in X.npy; before that `medium` (350). Since SPLIT_VERSION 7 (2026-11-14) the
rest of v6.0's 1040 reach genomes too, through `data` rather than X: the 22 float columns
(15 `*_factor` risk factors, 7 `*_country_ranknorm` technicals; NaN where absent) as
data["float_X"], and feature_country as an int8 code, data["country"] (-1 = missing).
fit() gets them for its training rows and predict() for the rows it predicts -- held-out
and live alike -- when it accepts a `data` argument (_call_predict). v6.0 rows are (numerai_ticker, date);
the cache numbers each weekly date as an era (1 = 2003-01-03), so train holds eras
1..835 and validation 836..1231. v5.x data was retired by Numerai (training/validation
downloads on 2026-10-16, live on 2026-11-06), and with it every v5.3 genome.

SPLITS (eras are weekly; the target looks ~13 eras ahead, hence the embargoes)
=======
  full   train every 7th era of 1..905, SELECT every era of 919..1125 and 1139..1170,
         HOLDOUT every era of 1184..1231 -- the daemon's split. SELECT is what ranks;
         HOLDOUT is written to a separate file and only the promotion gate and an
         aggregate overfitting line ever read it. (SPLIT_VERSION 5; see SPLITS.)
  quick  train every 28th era of 1..905, SELECT every 4th era of 919..1125 and of
         1139..1170, no HOLDOUT -- for the revision agent's backtest tool.

Training eras past 835 live in the validation cache, whose targets file the child cannot
open, so the parent hands it exactly the training eras' targets (run_child) -- the same
mechanism the `live` split uses. Those eras end 13 before SELECT begins, so nothing the
child is given overlaps a scored era.

EVALUATED == SUBMITTED. Live rows reach predict() as one era, LIVE_ERA, with features
only, and no benchmark or meta-model predictions exist for them in any cache. So the
child cannot read bench.npy or meta.npy either (CHILD_UNREADABLE), and held-out rows reach
predict() under opaque era numbers (PREDICT_ERA_BASE), exactly as live rows do. Until
SPLIT_VERSION 3 every top genome added a benchmark column it looked up by era number;
the lookup found nothing live, so the model scored was not the model submitted.
fit() may still use benchmark columns for its own training rows (data["train_bench"]),
which the live fit has too.

Until 2026-10-02 (SPLIT_VERSION 1) the full split trained on every 4th era of 1..574 and
ranked on every 2nd era of 588..1000, with HOLDOUT 1014..1226. Across 44 evaluated
genomes SELECT advantage predicted HOLDOUT advantage at Spearman +0.26 overall and -0.05
among the 36 that beat the template, while early-half SELECT predicted late-half SELECT
at 0.92: the loop had converged on whatever generalized across eras that ended 4-8 years
before the live data. No reshaping of the SELECT statistic helped (all within noise), so
the window moved instead. See NUMERAI.md.
  smoke  2 training eras, 1 prediction era, never scored -- main.py's selfcheck, so the
         loop's 120s smoke test exercises model.py and not only main.py.

THE SCORE
=========
Per SELECT era, metric = CORR_MULT * CORR + MMC_MULT * BMC, with the multipliers read
from the live round's payout config. BMC -- the offline stand-in for MMC -- is
contribution beyond the BMC_BENCHMARKS columns jointly (v6.0: the single lgbm_jupiter_60
benchmark). Under v5.3 HOLDOUT carried real MMC against Numerai's meta model; v6.0
publishes no meta model, so HOLDOUT is scored on BMC as well and the promotion gate
(domain_numerai.live_track_record, via holdout_paired) uses CORR_MULT * CORR + MMC_MULT *
BMC there. Real (N)MMC reaches the loop only through the live ledger. The genome's per-era metric minus the REFERENCE genome's
(the template, pinned on first evaluation) is the paired difference d. Phase 0 measured
that a paired difference is 2-3x less noisy than an absolute score, and that consecutive
eras are strongly autocorrelated, so SE(d) uses an autocorrelation-corrected effective
sample size. Score = STARTING_SCORE + SCORE_SCALE * (mean(d) - SE(d)): a lower confidence
bound, so a noisy genome cannot outrank a steady one on luck.

Plus a LIVE term for genomes that have been submitted (paired_scores.md): Numerai's own
live scores, the only results no genome was selected on. update_live_ledger() pairs each
submitted genome's corr60/mmc60 against the template slot's on the same round, keyed by
genome hash; live_adjustment() pools those rounds over the genome's FAMILY (submitted
genomes whose paired SELECT series correlates >= LIVE_FAMILY_CORR with its own, so a fresh
clone inherits its near-copies' live record) and turns them into a shrunk,
overlap-discounted mean, added to the backtest lcb in the same units. A genome with no
submitted family member gets exactly 0.0 and is scored as before.
"""
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from contextlib import contextmanager
from pathlib import Path

import numpy as np

DATA_DIR = Path(os.environ.get('NUMERAI_DATA_DIR', '/opt/numerai_data'))
# The Numerai dataset the cache was built from, and which feature set. Live files are
# fetched as f'{DATA_VERSION}/live.parquet' (manifest()['version'] must agree).
DATA_VERSION = 'v6.0'
FEATURESET = 'all'
CACHE_DIR = DATA_DIR / 'cache' / f'{DATA_VERSION}_{FEATURESET}'
GENOMES_DIR = DATA_DIR / 'genomes'
QUEUE_DIR = DATA_DIR / 'queue'
# A score is only comparable with scores from the same SPLITS layout and the same metric,
# so each caches into its own directory. Bump SPLIT_VERSION whenever a full or quick range,
# the per-era metric, or what the child may see changes. Older directories are left in
# place as the record of what they measured. v3 (2026-10-17): BMC against both benchmark
# columns jointly, MMC on HOLDOUT, and predict() blind to the benchmark and meta files
# (NUMERAI.md "Scoring what we submit"). v4 (2026-11-01): Numerai v6.0 data -- new
# features, targets, era axis and a single benchmark (lgbm_jupiter_60); no meta model, so
# HOLDOUT is scored on BMC too (holdout_paired). v5 (2026-11-06): SELECT moved forward
# into the recent regime -- it gains eras 1139-1170 (the first third of v4's HOLDOUT) and
# HOLDOUT shrinks to the last 48 eras, 1184-1231, behind a 13-era embargo. Under v4 the
# SELECT leaders' HOLDOUT t sat at 0.2-0.5 while SELECT kept climbing: SELECT (2020-24)
# and HOLDOUT (late 2024-26) disagreed on what works, and selection was aimed at the
# older one. Training eras are unchanged, so v4 results were re-partitioned per era into
# v5 (/opt/numerai_resplit_v5.py), not re-run; quick results were not carried (quick
# gained eras) and re-run on demand. v6 (2026-11-12): same eras and metric, but the
# `all` feature set (1017 features) instead of `medium` (350) -- what the child sees
# changed, so every genome is re-run; nothing is carried from v5. v7 (2026-11-14): same
# eras, metric and X, plus the float columns and country code in `data` (F.npy,
# country.npy). A genome written before v7 cannot ask for them, so its predictions are
# unchanged: v6 results were carried into v7 once the reference re-ran and reproduced
# its v6 prediction_fingerprint exactly (the procedure is in NUMERAI.md).
SPLIT_VERSION = 7
LEGACY_RESULTS_DIR = DATA_DIR / 'results'
RESULTS_DIR = DATA_DIR / f'results_v{SPLIT_VERSION}'
HEAVY_LOCK = DATA_DIR / '.heavy.lock'
QUEUE_LOCK = DATA_DIR / '.queue.lock'
PAYOUT_FILE = DATA_DIR / 'payout.json'
REFERENCE_FILE = RESULTS_DIR / 'reference.json'
PID_FILE = DATA_DIR / 'evaluator.pid'
LOG_FILE = DATA_DIR / 'evaluator.log'
TRADES_DIR = Path(os.environ.get('NUMERAI_TRADES_DIR', '/opt/trades'))
TEMPLATE_DIR = Path(os.environ.get('NUMERAI_TEMPLATE_DIR', '/opt/template_repo_numerai'))
PYTHON = os.environ.get('STRATEGY_PYTHON', '/opt/agents/venv/bin/python')

# Phase 2: live submissions (see the LIVE SUBMISSION section below).
LIVE_DIR = DATA_DIR / 'live'
SUBMISSIONS_DIR = DATA_DIR / 'submissions'
KEY_CHECK_FILE = DATA_DIR / 'key_check.json'
LIVE_STRATEGY_FILE = Path(os.environ.get('NUMERAI_LIVE_STRATEGY_FILE', '/opt/live_strategy.json'))
STRATEGIES_DIR = Path(os.environ.get('NUMERAI_STRATEGIES_DIR', '/opt/strategies'))
MODEL_SLOT = os.environ.get('NUMERAI_MODEL_SLOT', '6sr_evolved')
LIVE_UID = 65000            # not `nobody`: see run_child
LIVE_ERA = 9999             # the era number predict() sees for live rows
# The era numbers predict() sees for held-out rows: PREDICT_ERA_BASE + 0, 1, 2 ... in era
# order. Opaque, like LIVE_ERA, so nothing keyed by era number -- a lookup into the
# benchmark or meta-model columns, say -- can work in evaluation when it cannot work live.
# Only the grouping into eras means anything.
PREDICT_ERA_BASE = 10000
# Staked slots must upload before closeStakingTime, about an hour after the round opens.
# The submission thread checks this often so a round is seen within a minute of opening.
SUBMIT_CHECK_EVERY_S = 60
# Fitted live models, one per genome, trained ahead of the round (prefit_slate) so a round
# only costs a predict. Keyed by the training data: a new cache or live split is a new
# subdirectory, and the old ones are pruned.
LIVE_MODELS_DIR = DATA_DIR / 'live_models'
LIVE_MODEL_KEEP_S = 7 * 86400       # an off-slate genome's model is kept this long
LIVE_MODEL_RETRY_S = 86400          # a genome whose model would not save is retried after
PREDICT_TIMEOUT_S = 300
# Log a DEADLINE line when a slate slot still has no upload this close to the staking close.
DEADLINE_WARN_S = 20 * 60
# A key holding any of these could move NMR. The submission path refuses to run with one.
FORBIDDEN_SCOPES = ('stake', 'web3_staking')

REFERENCE_REQUESTER = '__reference__'
SMOKE_PREFIX = 'smoketest_'     # monitor.main_py_is_sane's scratch-run names
# BMC is contribution beyond ALL of these jointly: the prediction is orthogonalized against
# their span, not against one of them. Scored against ender60 alone, the search's top
# genomes mixed in ender20 (~0.82 aligned with ender60) and stripped ender60's span from
# the blend, which credited part of ender20 as "contribution". Against both, either
# benchmark submitted as is scores exactly 0.
# v6.0 ships exactly one benchmark model.
BMC_BENCHMARKS = ('lgbm_jupiter_60',)
# Files the child may not read: benchmark and meta-model predictions exist for the eras we
# score but not for live rows, so a genome that used them at predict time was scored on a
# model it never submitted. fit() gets the benchmark columns for its own training rows
# through data["train_bench"] instead (run_child hands them over).
CHILD_UNREADABLE = ('targets.npy', 'bench.npy', 'meta.npy')

# (first, last, step) era ranges. `train` may run past 574 into the validation cache.
SPLITS = {
    # v6.0 (resolved through 1231): ~130 training eras (~700k rows). SPLIT_VERSION 5:
    # 239 SELECT eras in two blocks + 48 HOLDOUT eras (~1.9M rows predicted), 13-era
    # embargoes after training and before HOLDOUT. 1126-1138 stays unscored: it was v4's
    # embargo, so no stored result has it, and filling it would mean re-running every
    # genome. A range spec is (first, last, step) or a list of them.
    'full': {'train': (1, 905, 7), 'select': [(919, 1125, 1), (1139, 1170, 1)],
             'holdout': (1184, 1231, 1)},
    'quick': {'train': (1, 905, 28), 'select': [(919, 1125, 4), (1139, 1170, 4)],
              'holdout': None},
    'smoke': {'train': (420, 540, 120), 'select': (900, 900, 1), 'holdout': None},
    # Live: every 8th era of ALL resolved eras, train and validation alike -- the model
    # that predicts today must have seen the last decade, not just eras 1-574. ~850k rows,
    # about the evaluation's training size, so a genome that fits its budget fits this.
    'live': {'train_every': 8, 'select': None, 'holdout': None},
}

# Hard limits on one child run. Every genome gets the same budget, so the loop cannot
# select for "uses more CPU". Phase 0: the example model takes ~6 min on the full split.
# SPLIT_VERSION 6 doubled every limit for the `all` feature set (2.9x the columns): the
# template's full run went 260-300s -> 447s, and the SELECT leader's quick run took 380s,
# which projects ~1670s full -- over the old 1800s budget's 1440s fail-fast gate.
EVAL_TIMEOUT_S = {'full': int(os.environ.get('NUMERAI_EVAL_TIMEOUT_S', 3600)),
                  'quick': 1200, 'smoke': 200, 'live': 4800}
EVAL_THREADS = {'full': 8, 'quick': 8, 'smoke': 2, 'live': 8}

# Fail-fast budget gate (_evaluate_locked). A genome's full wall clock is a steady multiple
# of its quick one, so the quick result predicts an over-budget genome before it holds
# the heavy lock for the whole full budget finding out. The gate fires at PROJECT_LIMIT of the
# budget, not at the budget, because the ratio's spread and any contention eat the
# margin. The ratio belongs to the SPLITS layout: 4.6-5.5x under SPLIT_VERSION 1 (whose
# full split predicted ~2.6M rows); under v2 (~2.0M) it measured 3.5-5.1x across 36
# genomes on 2026-10-03, median 4.1, and 3.8-4.3x for every genome with a quick run over
# 200s -- the only ones near the limit (the high ratios are fast genomes, where fixed
# overhead dominates). Left at 5.5, the gate rejected four genomes whose v1 full runs had
# finished in 1329-1718s.
FULL_PER_QUICK = 4.4
PROJECT_LIMIT = 0.8


def projected_full_s(quick_res):
    """Projected full-split wall clock from a quick result, or None without a timing."""
    w = (quick_res or {}).get('wall_s')
    return round(w * FULL_PER_QUICK) if w else None


def over_budget(quick_res):
    """Why a genome with this quick result should not get a full evaluation, or None."""
    full = EVAL_TIMEOUT_S['full']
    if 'timed out' in ((quick_res or {}).get('reason') or ''):
        return (f'its quick run timed out at {EVAL_TIMEOUT_S["quick"]}s, so the full run '
                f'projects past {round(EVAL_TIMEOUT_S["quick"] * FULL_PER_QUICK)}s '
                f'(budget {full}s)')
    p = projected_full_s(quick_res)
    limit = round(PROJECT_LIMIT * full)
    if p is not None and p > limit:
        return (f'projected full run ~{p}s (quick {quick_res["wall_s"]}s x '
                f'{FULL_PER_QUICK}) is over {limit}s, {PROJECT_LIMIT:.0%} of the {full}s '
                f'budget')
    return None

# Payout multipliers for round 1366 (read from the API 2026-10-01: corr60 x3.0,
# mmc60 x15.0, target_ender_60). Fallback only -- refresh_payout_weights() replaces them
# from the live round once a day.
DEFAULT_WEIGHTS = {'corr': 3.0, 'mmc': 15.0, 'target': 'target_jupiter_60', 'round': 1366}

STARTING_SCORE = 1000.0
SCORE_SCALE = 1000.0
# A failed genome (crash, timeout, garbage predictions) ranks below anything that ran.
ERROR_SCORE = STARTING_SCORE - 100.0
# Real models live at a mean per-era CORR of 0.01-0.05; Phase 0's baseline is 0.029. A
# genome far above this has almost certainly seen the answers. Scored, logged, and ranked
# at the bottom rather than trusted.
PLAUSIBLE_CORR_CEILING = 0.10
IMPLAUSIBLE_SCORE = STARTING_SCORE - 500.0

# The live term (paired_scores.md). Only 4 genomes are submitted a round, the evolved
# ones are close relatives (backtest gaps ~0.01 against ~0.03 per-round noise on the
# payout metric), interim scores early in the 60 days are noisier still, and daily rounds
# on a 60-day target overlap heavily -- so one round's winner is close to a coin flip, and
# the term moves slowly, on accumulated evidence:
#   * each round weighs min(day, 60) / 60 (final = 1.0); rounds before LIVE_MIN_DAY not at all
#   * n_eff = sum(weights) / LIVE_OVERLAP: ~a week of daily rounds per independent look
#   * adj = mean * n_eff / (n_eff + LIVE_PRIOR_N): shrunk toward 0 until rounds accumulate
# adj is a paired payout-metric difference vs the template, the same units as the
# backtest lcb, so LIVE_WEIGHT 1.0 adds it as is. It is a shrunk MEAN, not a bound: an
# LCB here would rank every submitted genome below the never-submitted ones and make a
# slot a penalty. sd (floored at the observed per-round noise, so two lucky rounds cannot
# claim a tiny one) is reported only. LIVE_OVERLAP and LIVE_PRIOR_N are guesses until
# final scores exist: recalibrate from the first ~2 months of resolved rounds.
LIVE_LEDGER_FILE = DATA_DIR / 'live_ledger.json'
LIVE_BASELINE_SLOT = '6sr_template'     # domain_numerai.BASELINE_SLOT
LIVE_FULL_DAY = 60
LIVE_MIN_DAY = 5
LIVE_SD_FLOOR = 0.03
LIVE_OVERLAP = 5.0
LIVE_PRIOR_N = 4.0
LIVE_WEIGHT = 1.0
LIVE_LEDGER_EVERY_S = 6 * 3600
# Live evidence is pooled across a genome's FAMILY, not keyed by its hash alone. Every
# cycle clones near-copies of the leaders, so keyed by hash each new clone started with no
# live record while its siblings had weeks of it -- on 2026-10-31 each of the top 25
# genomes correlated above 0.9 with ~7 submitted genomes, and the population was ranked as
# if none of their live losses existed. Family = genomes whose per-era paired difference
# vs the template on the full SELECT split correlates >= LIVE_FAMILY_CORR with this one's
# (the same series score() ranks on, so "family" means "would have ranked alike"). Each
# member's rounds weigh by that correlation; a round several members were scored on counts
# once (see live_adjustment). The genome's own rounds always count, at 1.0.
LIVE_FAMILY_CORR = 0.9
LIVE_FAMILY_MIN_ERAS = 50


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
    if not m.get('float_features') or not all(
            (CACHE_DIR / part / f).exists() for part in ('train', 'validation')
            for f in ('F.npy', 'country.npy')):
        return False, (f'{CACHE_DIR} has no float columns (run /opt/numerai_v6_cache.py '
                       f'extras --features {FEATURESET})')
    return True, ''


# ------------------------------------------------------------------- the loop's requests
#
# The evolutionary loop (monitor, revisions, strategies) runs as LOOP_UID and can write
# nothing here (master_agent/loop_user.py). What it may ask for -- queue, selfcheck and
# quick-backtest a genome -- goes to the daemon over a socket, with the genome's bytes in
# the request, so root never opens a file the loop chose.
LOOP_UID = 1100
LOOP_SOCKET = DATA_DIR / 'loop.sock'
LOOP_MAX_BYTES = 8 << 20


def _is_loop():
    return os.geteuid() == LOOP_UID


def _ask_daemon(op, strategy_dir, **extra):
    import socket
    files = {k: v.decode() for k, v in _genome_files(strategy_dir).items()}
    msg = json.dumps({'op': op, 'files': files, **extra}).encode() + b'\n'
    give_up = time.time() + 45          # the daemon may be restarting
    while True:
        s = socket.socket(socket.AF_UNIX)
        try:
            s.connect(str(LOOP_SOCKET))
            break
        except OSError:
            s.close()
            if time.time() > give_up:
                raise RuntimeError('the numerai evaluator is not answering')
            time.sleep(2)
    with s, s.makefile('rwb') as f:
        f.write(msg)
        f.flush()
        reply = json.loads(f.readline() or b'{"error": "the evaluator closed the request"}')
    if 'error' in reply:
        raise RuntimeError(reply['error'])
    return reply['result']


def _serve_one(msg):
    name = msg.get('name') or ''
    files = {k: v.encode() for k, v in msg['files'].items()}
    for k in files:
        if k == 'main.py' or not re.fullmatch(r'\w[\w-]*\.py|config\.json', k):
            raise ValueError(f'bad genome file name {k!r}')
    d = GENOMES_DIR / _store_genome(files)
    if msg['op'] == 'backtest':
        return backtest(d)
    if msg['op'] == 'selfcheck':
        return selfcheck(d)
    if msg['op'] == 'request' and re.fullmatch(r'[\w-]+', name):
        return request(name, d, priority=bool(msg.get('priority')))
    raise ValueError('bad request')


def _loop_server():
    import socket
    import socketserver
    import struct

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            cred = self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if struct.unpack('3i', cred)[1] not in (0, LOOP_UID):
                return
            try:
                out = {'result': _serve_one(json.loads(self.rfile.readline(LOOP_MAX_BYTES)))}
            except Exception as e:
                out = {'error': f'{type(e).__name__}: {e}'}
            try:
                self.wfile.write(json.dumps(out).encode() + b'\n')
            except OSError:
                pass            # the asker gave up

    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True

    LOOP_SOCKET.unlink(missing_ok=True)
    with Server(str(LOOP_SOCKET), Handler) as srv:
        os.chmod(LOOP_SOCKET, 0o666)
        srv.serve_forever()


# ------------------------------------------------------------------------ genomes

def _read_nofollow(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as f:
        return f.read()


def _genome_files(strategy_dir):
    d = Path(strategy_dir)
    if os.geteuid() == 0:
        # Strategy directories belong to the loop, and what root reads here is republished
        # world-readable: never through a link, never outside the genome directories.
        roots = [os.path.realpath(p) for p in (STRATEGIES_DIR, GENOMES_DIR, TEMPLATE_DIR, '/tmp')]
        real = os.path.realpath(d)
        if not any(real == r or real.startswith(r + os.sep) for r in roots):
            raise ValueError(f'{d} is not a genome directory')
    files = {}
    for p in sorted(d.iterdir()):
        if p.is_symlink() or not p.is_file() or p.name.startswith('.'):
            continue
        if p.suffix == '.py' and p.name != 'main.py':
            files[p.name] = _read_nofollow(p)
    try:
        cfg = json.loads(_read_nofollow(d / 'config.json'))
    except Exception:
        cfg = {}
    if isinstance(cfg, dict):
        cfg.pop('name', None)
    files['config.json'] = json.dumps(cfg, sort_keys=True, indent=1).encode()
    return files


def genome_hash(strategy_dir):
    return _hash_files(_genome_files(strategy_dir))


def _hash_files(files):
    h = hashlib.sha256()
    for name, data in sorted(files.items()):
        h.update(name.encode() + b'\0' + hashlib.sha256(data).digest())
    return h.hexdigest()[:16]


def snapshot(strategy_dir):
    """Copy the genome to GENOMES_DIR/<hash>/, immutable and world-readable. -> hash."""
    return _store_genome(_genome_files(strategy_dir))


def _store_genome(files):
    h = _hash_files(files)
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
    # Root never writes the loop's log directory; a strategy logs its own result on its
    # next request().
    if not name or name == REFERENCE_REQUESTER or os.geteuid() == 0:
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
    h = genome_hash(strategy_dir) if _is_loop() else snapshot(strategy_dir)
    if name.startswith(SMOKE_PREFIX):
        return h
    res = result(h)
    if res is not None:
        _log_activity(name, h, res)
        return h
    if _is_loop():
        queued = _read_json(QUEUE_DIR / f'{h}.json') or {}
        if name not in queued.get('requesters', []) or (priority and not queued.get('priority')):
            _ask_daemon('request', strategy_dir, name=name, priority=priority)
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
    # A new SPLIT_VERSION keeps the same reference GENOME: only its scores are redone.
    # Newest previous version first.
    prev = [DATA_DIR / f'results_v{v}' for v in range(SPLIT_VERSION - 1, 1, -1)]
    for d in prev + [LEGACY_RESULTS_DIR]:
        old = _read_json(d / 'reference.json')
        if old and old.get('hash') and (GENOMES_DIR / old['hash']).exists():
            old = {k: v for k, v in old.items() if k not in ('carried_from', 'carried')}
            _write_json(REFERENCE_FILE, {**old, 'carried_from': str(d),
                                         'carried': time.time()})
            return old['hash']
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
    """(first, last, step), or a list of those (SPLIT_VERSION 5's two SELECT blocks)."""
    if isinstance(spec, list):
        return np.concatenate([_era_range(s) for s in spec])
    lo, hi, step = spec
    return np.arange(lo, hi + 1, step)


def _range_label(spec, prefix=''):
    """'every 4th era of 919-1125 and of 1139-1170' for a range spec."""
    specs = spec if isinstance(spec, list) else [spec]
    step = specs[0][2]
    head = 'every era' if step == 1 else f'every {step}th era'
    return f'{prefix}{head} of ' + ' and of '.join(f'{a}-{b}' for a, b, _ in specs)


def _rows_for(eras_arr, wanted):
    return np.flatnonzero(np.isin(eras_arr, wanted))


def _split_eras(split):
    s = SPLITS[split]
    parts = {'select': _era_range(s['select'])}
    if s.get('holdout'):
        parts['holdout'] = _era_range(s['holdout'])
    return _era_range(s['train']), parts


def _train_rows(split):
    """(train_rows, val_rows): the split's training rows in the train and validation
    caches. Called by the parent (to extract the validation-era targets the child may not
    read itself) and by the child, so their row orders agree."""
    if split == 'live':
        return _live_rows()
    train_eras, _ = _split_eras(split)
    out = []
    for part in ('train', 'validation'):
        E = np.asarray(np.load(CACHE_DIR / part / 'era.npy', mmap_mode='r'))
        out.append(_rows_for(E, train_eras))
    return out[0], out[1]


def _live_rows():
    """(train_rows, val_rows) for the live split: every 8th era of each cache whose payout
    target has resolved. One function, called by the parent (to extract the validation
    targets the child may not read itself) and by the child, so their row orders agree."""
    every = SPLITS['live']['train_every']
    out = []
    for part in ('train', 'validation'):
        E = np.asarray(np.load(CACHE_DIR / part / 'era.npy', mmap_mode='r'))
        out.append(_rows_for(E, np.unique(E)[::every]))
    return out[0], out[1]


def child_main(genome_dir, split, out_dir):
    """Runs unprivileged. Train on the split's training rows, predict its held-out
    features, write pred_<part>.npy. For every split but `live` it never sees a held-out
    target: it runs as `nobody` and that file is 0600, and the only validation-era
    targets the parent hands it are its own training eras', which end 13 eras before
    SELECT. For `live`, training on all validation eras is the point, so the parent hands
    it exactly those targets in its private out directory (see run_child)."""
    import importlib
    import inspect
    out = Path(out_dir)
    t0 = time.time()
    m = manifest()
    cfg = _read_json(Path(genome_dir) / 'config.json', {}) or {}
    targets = m['targets']
    tname = cfg.get('target', 'target')
    if tname not in targets:
        raise ValueError(f'config target {tname!r} is not one of the {len(targets)} '
                         f'cached targets')
    tr, va = CACHE_DIR / 'train', CACHE_DIR / 'validation'
    T = np.load(tr / 'targets.npy', mmap_mode='r')
    trows, vrows = _train_rows(split)
    # Validation-era training targets come from the parent (run_child): the validation
    # targets file itself is unreadable here, and must stay so.
    VT = (np.load(out / 'val_targets.npy') if len(vrows)
          else np.empty((0, T.shape[1]), dtype=np.float32))
    Tall = np.concatenate([np.asarray(T[trows]), VT]).astype(np.float32)
    keep = ~np.isnan(Tall[:, targets.index(tname)])
    ktr, kva = keep[:len(trows)], keep[len(trows):]
    Xtr, Xva = np.load(tr / 'X.npy', mmap_mode='r'), np.load(va / 'X.npy', mmap_mode='r')
    X = np.empty((int(keep.sum()), Xtr.shape[1]), dtype=Xtr.dtype)
    X[:int(ktr.sum())] = Xtr[trows[ktr]]
    X[int(ktr.sum()):] = Xva[vrows[kva]]
    eras = np.concatenate([np.asarray(np.load(tr / 'era.npy', mmap_mode='r')[trows[ktr]]),
                           np.asarray(np.load(va / 'era.npy', mmap_mode='r')[vrows[kva]])])
    Fall = _extras_rows(trows[ktr], vrows[kva])
    Tkeep = Tall[keep]
    y = np.ascontiguousarray(Tkeep[:, targets.index(tname)])
    del Tall
    bench_names = list(m['splits']['train'].get('bench_cols') or [])
    # The training rows' benchmark columns, from the parent (bench.npy is unreadable here).
    Bkeep = (np.load(out / 'train_bench.npy')[keep] if (out / 'train_bench.npy').exists()
             else None)

    def train_target(name):
        """Any cached target for exactly the training rows fit() was given (NaN where
        that target has not resolved)."""
        return np.ascontiguousarray(Tkeep[:, targets.index(name)])

    def train_bench(name):
        """A Numerai benchmark model's predictions for exactly the training rows fit() was
        given (NaN where absent). Training rows only: predict() never gets these."""
        if Bkeep is None:
            raise ValueError('no benchmark columns were handed to this run')
        return np.ascontiguousarray(Bkeep[:, bench_names.index(name)])
    parts = {'live': None} if split == 'live' else _split_eras(split)[1]

    data = {'feature_names': m['features'], 'target_names': targets,
            'train_target': train_target, 'bench_names': bench_names,
            'train_bench': train_bench, **_extras_meta(m), **Fall}
    del Fall

    sys.path.insert(0, str(genome_dir))
    model_mod = importlib.import_module('model')
    fit, predict = model_mod.fit, model_mod.predict
    kwargs = {}
    try:
        if 'data' in inspect.signature(fit).parameters:
            kwargs['data'] = data
    except (TypeError, ValueError):
        pass
    n_train = len(y)
    model = fit(X, y, eras, cfg, **kwargs)
    fit_s = time.time() - t0
    del X, y
    print(f'fit {fit_s:.0f}s on {n_train} rows', flush=True)

    timings = {'fit_s': round(fit_s), 'train_rows': int(n_train)}
    data.pop('float_X', None)
    data.pop('country', None)
    if split == 'live':
        # Either or both, as run_child asked: keep the model for later rounds
        # (prefit_slate), predict this round's live features (_live_predictions).
        if (out / 'save_model').exists():
            timings.update(_save_model(model, out / 'model.pkl'))
        if (out / 'live_X.npy').exists():
            timings.update(_predict_live(predict, model, out, cfg, m))
        _write_json(out / 'done.json', timings)
        return

    va = CACHE_DIR / 'validation'
    VE = np.asarray(np.load(va / 'era.npy', mmap_mode='r'))
    VX = np.load(va / 'X.npy', mmap_mode='r')
    for part, wanted in parts.items():
        t1 = time.time()
        prow = _rows_for(VE, wanted)
        pred = _call_predict(predict, model, np.asarray(VX[prow]), _opaque_eras(VE[prow]),
                             cfg, {**_extras_meta(m), **_extras_rows(None, prow)})
        pred = np.asarray(pred, dtype=np.float32).reshape(-1)
        if pred.shape[0] != prow.shape[0]:
            raise ValueError(f'predict() returned {pred.shape[0]} values for '
                             f'{prow.shape[0]} rows')
        np.save(out / f'pred_{part}.npy', pred)
        timings[f'predict_{part}_s'] = round(time.time() - t1)
        print(f'predicted {part}: {len(prow)} rows in {time.time() - t1:.0f}s', flush=True)
    _write_json(out / 'done.json', timings)


def _extras_meta(m):
    return {'float_names': list(m['float_features']),
            'country_names': list(m['country_names'])}


def _extras_rows(train_rows, val_rows):
    """{"float_X": float32 (n, n_float), "country": int8 (n,)} for train-cache rows then
    validation-cache rows, in that order (either may be None) -- the same rows, in the
    same order, as the X they accompany."""
    F, C = [], []
    for part, rows in (('train', train_rows), ('validation', val_rows)):
        if rows is None:
            continue
        F.append(np.asarray(np.load(CACHE_DIR / part / 'F.npy', mmap_mode='r')[rows]))
        C.append(np.asarray(np.load(CACHE_DIR / part / 'country.npy', mmap_mode='r')[rows]))
    return {'float_X': np.ascontiguousarray(np.concatenate(F), dtype=np.float32),
            'country': np.ascontiguousarray(np.concatenate(C), dtype=np.int8)}


def _call_predict(predict, model, X, eras, cfg, pdata):
    """predict(model, X, eras, cfg[, data=pdata]). `data` only when predict() takes it, so a
    genome written before SPLIT_VERSION 7 is called exactly as before."""
    import inspect
    try:
        takes = 'data' in inspect.signature(predict).parameters
    except (TypeError, ValueError):
        takes = False
    return predict(model, X, eras, cfg, data=pdata) if takes else predict(model, X, eras, cfg)


def _opaque_eras(eras):
    """The era labels predict() sees for held-out rows: same grouping, numbers that exist
    in no cache (PREDICT_ERA_BASE)."""
    _, inv = np.unique(eras, return_inverse=True)
    return (PREDICT_ERA_BASE + inv).astype(eras.dtype)


def _save_model(model, path):
    """Pickle a fitted live model. One that will not pickle is not an error -- that genome's
    rounds fall back to fitting at round open -- so the reason is returned, not raised."""
    import pickle
    try:
        data = pickle.dumps(model, protocol=pickle.HIGHEST_PROTOCOL)
    except Exception as e:
        try:
            import cloudpickle
            data = cloudpickle.dumps(model)
        except Exception as e2:
            return {'model_save_error': (f'{type(e).__name__}: {e}; cloudpickle: '
                                         f'{type(e2).__name__}: {e2}')[:400]}
    path.write_bytes(data)
    return {'model_bytes': len(data)}


def _predict_live(predict, model, out, cfg, m):
    LX = np.load(out / 'live_X.npy')
    pdata = {**_extras_meta(m), 'float_X': np.load(out / 'live_F.npy'),
             'country': np.load(out / 'live_country.npy')}
    t1 = time.time()
    pred = np.asarray(_call_predict(predict, model, LX,
                                    np.full(len(LX), LIVE_ERA, dtype=np.int16), cfg, pdata),
                      dtype=np.float32).reshape(-1)
    if pred.shape[0] != LX.shape[0]:
        raise ValueError(f'predict() returned {pred.shape[0]} values for {LX.shape[0]} rows')
    np.save(out / 'pred_live.npy', pred)
    return {'predict_live_s': round(time.time() - t1)}


def child_predict(genome_dir, model_path, out_dir):
    """Runs as LIVE_UID. The live split's predict() with a model prefit_slate kept: the
    round costs a model load and a predict, not a fit."""
    import importlib
    import pickle
    out = Path(out_dir)
    cfg = _read_json(Path(genome_dir) / 'config.json', {}) or {}
    # The genome's own modules first: its pickled classes resolve against them.
    sys.path.insert(0, str(genome_dir))
    predict = importlib.import_module('model').predict
    t0 = time.time()
    model = pickle.loads(Path(model_path).read_bytes())
    timings = {'prefit': True, 'load_s': round(time.time() - t0, 1)}
    timings.update(_predict_live(predict, model, out, cfg, manifest()))
    _write_json(out / 'done.json', timings)


def _drop_privileges(uid=65534):
    def preexec():
        os.setsid()
        os.umask(0o077 if uid == LIVE_UID else 0o022)
        if os.getuid() == 0:
            # Normal priority whoever launched us. The revision agent's exec runs at nice
            # 19 (sr_agent_tools.exec) so its ad-hoc fits yield to evaluations; a daemon
            # restarted from inside exec would otherwise pass that on to every child it
            # runs. Only root can lower niceness, and only root reaches here.
            os.setpriority(os.PRIO_PROCESS, 0, 0)
            os.setgroups([])
            os.setgid(uid)
            os.setuid(uid)
    return preexec


def protect_targets():
    """Held-out targets readable by their owner and root only -- never by `nobody` -- and
    the benchmark and meta-model columns likewise, in both caches (CHILD_UNREADABLE).
    Training targets stay readable: fit() needs them. fit() gets its training rows'
    benchmark columns from run_child instead."""
    paths = [CACHE_DIR / 'validation' / 'targets.npy']
    paths += [CACHE_DIR / part / f for part in ('train', 'validation')
              for f in CHILD_UNREADABLE if f != 'targets.npy']
    for p in paths:
        try:
            if p.exists() and (p.stat().st_mode & 0o077):
                os.chmod(p, 0o600)
        except Exception as e:
            log(f'could not protect {p}: {e}')


def run_child(h, split, live=None, save_model=False, model_path=None):
    """-> (ok, detail_dict, out_dir). Caller removes out_dir.

    `live` only: `live` is _live_features()'s dict (X, float_X, country). save_model
    leaves the fitted model at out_dir/model.pkl (live may then be None: fit, keep,
    predict nothing), and model_path skips the fit altogether and predicts the live rows
    with that saved model (child_predict).

    Every split but `live` runs as `nobody` (65534), which cannot read the 0600 held-out
    targets. A split whose training eras reach into the validation cache (full and quick
    train through era 900) gets exactly those eras' targets from the parent, readable by
    `nobody` because none of them is scored. `live` must train on every validation era,
    so the parent extracts exactly those targets into the out directory and the child
    runs as a DIFFERENT uid (LIVE_UID) with
    umask 077 and a 0700 out directory: whatever it writes, including anything derived
    from those targets, is unreadable to a later `nobody` evaluation. A genome that
    deliberately chmods a stash world-readable defeats this; that is the same
    "convention, audited later" threat model as the revision agent reading files as root,
    and only promoted genomes -- which already cleared HOLDOUT -- ever reach this split.
    """
    protect_targets()
    genome_dir = GENOMES_DIR / h
    out = Path(tempfile.mkdtemp(prefix=f'eval_{h}_{split}_'))
    uid = LIVE_UID if split == 'live' else 65534
    # A predict-only run trains on nothing, so it is handed no targets at all.
    none = np.empty(0, dtype=np.int64)
    trows, vrows = _train_rows(split) if model_path is None else (none, none)
    if len(vrows):
        VT = np.load(CACHE_DIR / 'validation' / 'targets.npy', mmap_mode='r')
        np.save(out / 'val_targets.npy', np.asarray(VT[vrows]))
    if len(trows) or len(vrows):
        # Benchmark columns for the training rows only, in child_main's row order.
        np.save(out / 'train_bench.npy', np.concatenate([
            np.asarray(np.load(CACHE_DIR / part / 'bench.npy', mmap_mode='r')[rows])
            for part, rows in (('train', trows), ('validation', vrows))]))
    if split == 'live':
        if live is not None:
            np.save(out / 'live_X.npy', live['X'])
            np.save(out / 'live_F.npy', live['float_X'])
            np.save(out / 'live_country.npy', live['country'])
        if save_model:
            (out / 'save_model').touch()
        for f in out.iterdir():
            os.chmod(f, 0o600)
            if os.getuid() == 0:
                os.chown(f, uid, uid)
        os.chmod(out, 0o700)
        if os.getuid() == 0:
            os.chown(out, uid, uid)
    else:
        # Only training eras' targets, all embargoed from every scored era: `nobody`
        # may read them -- it must, to train on them.
        for f in out.iterdir():
            os.chmod(f, 0o644)
        os.chmod(out, 0o777)
    threads = str(EVAL_THREADS[split])
    env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': '/tmp',
           'OMP_NUM_THREADS': threads, 'OPENBLAS_NUM_THREADS': threads,
           'MKL_NUM_THREADS': threads, 'PYTHONDONTWRITEBYTECODE': '1',
           'NUMERAI_DATA_DIR': str(DATA_DIR)}
    if model_path is None:
        cmd = [PYTHON, '-u', str(Path(__file__).resolve()), '--child', str(genome_dir),
               split, str(out)]
        timeout = EVAL_TIMEOUT_S[split]
    else:
        cmd = [PYTHON, '-u', str(Path(__file__).resolve()), '--child-predict',
               str(genome_dir), str(model_path), str(out)]
        timeout = PREDICT_TIMEOUT_S
    t0 = time.time()
    proc = subprocess.Popen(cmd, cwd=str(out), env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True,
                            preexec_fn=_drop_privileges(uid))
    try:
        output, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, 9)
        except Exception:
            pass
        proc.communicate()
        return False, {'reason': f'timed out after {timeout}s (the {split} budget)'}, out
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


def _gauss_rank(x):
    from scipy.stats import norm, rankdata
    return norm.ppf((rankdata(x, method='average') - 0.5) / len(x))


def _contribution(p, refs, t):
    """numerai_tools.scoring.correlation_contribution generalized to several reference
    columns: tie-kept rank and gaussianize the prediction and each column of `refs`
    (n, k), orthogonalize the prediction against their joint span, and dot with the
    centered target (bins x4, as numerai_tools does) over n. With k = 1 it is exactly
    correlation_contribution, which is what Numerai's BMC and MMC are."""
    P = _gauss_rank(p)
    R = np.column_stack([_gauss_rank(refs[:, j]) for j in range(refs.shape[1])])
    coef, *_ = np.linalg.lstsq(R, P, rcond=None)
    resid = P - R @ coef
    tt = t * 4 if ((t >= 0).all() and (t <= 1).all()) else t
    tt = tt - tt.mean()
    return float(resid @ tt / len(tt))


def score_part(pred, wanted):
    """Per-era CORR, BMC and MMC of `pred` over the validation rows of eras `wanted`.
    BMC is contribution beyond every BMC_BENCHMARKS column jointly. MMC is contribution
    beyond Numerai's meta model, None in eras without one (v5.3: only the
    HOLDOUT eras; v6.0: none). -> (eras, corr, bmc, mmc, problems)."""
    va = CACHE_DIR / 'validation'
    m = manifest()
    VE = np.asarray(np.load(va / 'era.npy', mmap_mode='r'))
    rows = _rows_for(VE, wanted)
    VT = np.asarray(np.load(va / 'targets.npy', mmap_mode='r')[rows, 0], dtype=np.float64)
    cols = m['splits']['validation']['bench_cols']
    b_idx = [cols.index(c) for c in BMC_BENCHMARKS]
    VB = np.asarray(np.load(va / 'bench.npy', mmap_mode='r')[rows][:, b_idx],
                    dtype=np.float64)
    VM = np.asarray(np.load(va / 'meta.npy', mmap_mode='r')[rows], dtype=np.float64)
    eras_of = VE[rows]
    problems = []
    if not np.isfinite(pred).all():
        problems.append(f'{int((~np.isfinite(pred)).sum())} non-finite predictions')
        pred = np.nan_to_num(pred, nan=0.5, posinf=1.0, neginf=0.0)
    out_eras, corr, bmc, mmc, flat = [], [], [], [], 0
    for era in np.unique(eras_of):
        sel = (eras_of == era) & ~np.isnan(VT) & np.isfinite(VB).all(axis=1)
        if sel.sum() < 100:
            continue
        p, t = pred[sel], VT[sel]
        has_meta = np.isfinite(VM[sel])
        mm = None
        if np.std(p) == 0:
            flat += 1
            c = bm = 0.0
            if has_meta.sum() >= 100:
                mm = 0.0
        else:
            c = _fast_corr(p, t)
            bm = _contribution(p, VB[sel], t)
            if has_meta.sum() >= 100:
                mm = _contribution(p[has_meta], VM[sel][has_meta, None], t[has_meta])
        out_eras.append(int(era))
        corr.append(c)
        bmc.append(bm)
        mmc.append(mm)
    if flat:
        problems.append(f'constant predictions in {flat} of {len(out_eras)} eras')
    return out_eras, corr, bmc, mmc, problems


def evaluate(h, split='full'):
    """Run, score and cache one genome on one split. Holds the heavy lock, so no two
    evaluations ever overlap (Phase 0: overlapping LightGBM fits ran 6x slower)."""
    # A cached result needs no lock: results are only ever written whole, by os.replace
    # (_write_json). Checking only under the lock made every lookup -- the revision
    # agent's backtest re-reading a cached genome, the template's quick result in every
    # backtest -- wait out whatever evaluation held it, up to the whole full budget.
    # _evaluate_locked checks again, for a result that lands while we wait.
    cached = result(h, split)
    if cached is not None:
        return cached
    HEAVY_LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(HEAVY_LOCK, 'a') as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        return _evaluate_locked(h, split)


def _evaluate_locked(h, split):
    """evaluate()'s body. The caller holds HEAVY_LOCK -- flock is per open file, so this
    must never re-enter evaluate() for the quick run the budget gate needs."""
    cached = result(h, split)
    if cached is not None:
        return cached
    if split == 'full' and h != reference_hash():
        # Fail fast: a genome whose quick run projects over budget would hold the heavy
        # lock for the whole EVAL_TIMEOUT_S and then score ERROR_SCORE anyway. The quick
        # result is usually already cached by the revision agent's own backtest; when it
        # is not (a mechanical tweak), it costs about a fifth of the full run.
        quick = result(h, 'quick') or _evaluate_locked(h, 'quick')
        why = over_budget(quick)
        if why:
            res = {'hash': h, 'split': split, 'finished': time.time(), 'status': 'error',
                   'reason': f'rejected before running: {why}',
                   'projected_full_s': projected_full_s(quick)}
            _write_json(result_path(h, split), res)
            return res
    ok, detail, out = run_child(h, split)
    res = {'hash': h, 'split': split, 'finished': time.time(), **detail}
    try:
        if not ok:
            res['status'] = 'error'
        else:
            _, parts = _split_eras(split)
            problems_all = []
            for part, wanted in parts.items():
                pred = np.load(out / f'pred_{part}.npy')
                eras, corr, bmc, mmc, problems = score_part(pred, wanted)
                problems_all += [f'{part}: {p}' for p in problems]
                block = {'eras': eras, 'corr': corr, 'bmc': bmc,
                         'mean_corr': float(np.mean(corr)) if corr else None,
                         'mean_bmc': float(np.mean(bmc)) if bmc else None}
                got = [x for x in mmc if x is not None]
                if got:
                    block['mmc'] = mmc
                    block['mean_mmc'] = float(np.mean(got))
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


def paired(res, ref, w=None, contrib='bmc'):
    """Paired per-era comparison of a result against the reference's, on the payout
    metric CORR_MULT * CORR + MMC_MULT * <contrib>, where contrib is 'bmc' (SELECT, the
    ranking) or 'mmc' (HOLDOUT, the promotion gate; holdout_paired). Eras where either
    side has no value for contrib are left out. -> dict, or None if either is unusable."""
    if not res or not ref or res.get('status') != 'ok' or ref.get('status') != 'ok':
        return None
    if contrib not in res or contrib not in ref:
        return None
    w = w or weights()

    def per_era(x):
        return {e: (c, b) for e, c, b in zip(x['eras'], x['corr'], x[contrib])
                if b is not None}
    a, r = per_era(res), per_era(ref)
    common = sorted(set(a) & set(r))
    if len(common) < 5:
        return None
    metric = lambda cb: w['corr'] * cb[0] + w['mmc'] * cb[1]
    d = np.array([metric(a[e]) - metric(r[e]) for e in common])
    dc = np.mean([a[e][0] - r[e][0] for e in common])
    db = np.mean([a[e][1] - r[e][1] for e in common])
    n_eff, se = _neff_se(d)
    mean = float(d.mean())
    return {'eras': len(common), 'mean_diff': mean, 'se': se, 'n_eff': round(n_eff),
            't': (mean / se) if se else 0.0, 'lcb': mean - se,
            'corr_diff': float(dc), f'{contrib}_diff': float(db)}


def holdout_paired(hold, ref_hold):
    """The promotion gate's comparison: paired() on the sealed HOLDOUT, with real MMC
    against Numerai's meta model where both sides have it, else BMC. v6.0 publishes no
    meta model, so under SPLIT_VERSION 4 this is always BMC (against lgbm_jupiter_60);
    live NMMC arrives only through the live ledger. The returned dict names which in
    'contrib' and carries '<contrib>_diff'. None if either side is unusable -- the gate
    fails closed."""
    if not hold or not ref_hold:
        return None
    contrib = 'mmc' if ('mmc' in hold and 'mmc' in ref_hold) else 'bmc'
    p = paired({**hold, 'status': 'ok'}, {**ref_hold, 'status': 'ok'}, contrib=contrib)
    if p is not None:
        p['contrib'] = contrib
    return p


def prediction_fingerprint(res):
    """-> str | None: identity of what a genome PREDICTS, where genome_hash() is identity
    of what it IS. Two genomes with different code -- a revision that ships its new
    mechanism default-off, say -- can predict identically, and to the loop they are one
    strategy holding two slots (domain_numerai.duplicates).

    Hashed from the per-era CORR and BMC of an ok result, not from the prediction arrays:
    those are never kept, so this works on every cached result rather than only on ones
    evaluated from now on. Both metrics are functions of each era's prediction ranks alone
    (only the order within an era is scored, or submitted), so equal fingerprints mean
    the same submission, and a monotone rescale cannot dodge it. Per split: a quick
    fingerprint is never equal to a full one."""
    if not res or res.get('status') != 'ok' or not res.get('eras'):
        return None
    h = hashlib.sha256(str(res.get('split')).encode())
    for e, c, b in zip(res['eras'], res['corr'], res['bmc']):
        h.update(f'{e}:{c:.12g}:{b:.12g};'.encode())
    return h.hexdigest()[:16]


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
    why = f'{p["mean_diff"]:+.4f} +/- {p["se"]:.4f} vs template over {p["eras"]} eras'
    adj, live = live_adjustment(res.get('hash'))
    if live is None:
        return STARTING_SCORE + SCORE_SCALE * p['lcb'], why
    return STARTING_SCORE + SCORE_SCALE * (p['lcb'] + LIVE_WEIGHT * adj), (
        f'{why}; live {adj:+.4f} over {live["used"]} rounds ({live["final"]} final, '
        f'{live["own"]} own, family of {live["family"]}), n_eff {live["n_eff"]:.2f}')


# --------------------------------------------------------------- quick / smoke

def _quick_twin(h, res):
    """Name of a tracked strategy whose genome's QUICK result predicts exactly what this
    one does, or None. Fails open: a hint for the revision agent, never a gate."""
    try:
        fp = prediction_fingerprint(res)
        if fp is None:
            return None
        if '/opt/master_agent' not in sys.path:
            sys.path.append('/opt/master_agent')
        import domain
        return domain.get('numerai').twin_of(h, fp, 'quick')
    except Exception:
        return None


def backtest(strategy_dir):
    """Synchronous QUICK evaluation of a strategy directory, paired against the template's
    quick result -- the revision agent's fitness check. Waits for the heavy lock."""
    if _is_loop():
        return _ask_daemon('backtest', strategy_dir)
    ok, why = ready()
    if not ok:
        return {'error': why}
    h = snapshot(strategy_dir)
    ref_h = pin_reference()
    res = evaluate(h, 'quick')
    ref = evaluate(ref_h, 'quick') if ref_h else None
    q = SPLITS['quick']
    out = {'genome': h, 'split': f'quick (train {_range_label(q["train"])}, '
                                 f'SELECT {_range_label(q["select"])})',
           'status': res.get('status'), 'reason': res.get('reason'),
           'mean_corr': res.get('mean_corr'), 'mean_bmc': res.get('mean_bmc'),
           'fit_s': res.get('fit_s'), 'wall_s': res.get('wall_s'),
           'projected_full_s': projected_full_s(res),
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
    twin = _quick_twin(h, res)
    if twin:
        out['IDENTICAL_PREDICTIONS'] = (
            f'this genome predicts exactly what {twin} already does (same per-era scores '
            f'to 12 digits). Different code, same submission: once evaluated it is scored '
            f'as a duplicate and culled. Ship a change that alters the predictions.')
    why = over_budget(res)
    if why:
        out['OVER_BUDGET'] =(f'{why}. The evaluator rejects this genome without running '
                              f'it, and it scores below everything that ran. Make fit() '
                              f'cheaper -- fewer or smaller models, fewer trees -- and '
                              f'backtest again until this warning is gone.')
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
    h = genome_hash(strategy_dir) if _is_loop() else snapshot(strategy_dir)
    cached = _read_json(RESULTS_DIR / f'{h}.smoke.json')
    if cached is not None:
        return bool(cached['ok']), f'{cached["reason"]} (cached)'
    if _is_loop():
        try:
            return tuple(_ask_daemon('selfcheck', strategy_dir))
        except RuntimeError as e:
            return False, str(e)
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


# -------------------------------------------------------------- LIVE SUBMISSION
#
# Phase 2. Once a cycle's leader clears the domain's gates, monitor.py writes
# /opt/live_strategy.json and a live.flag in that strategy's directory. The daemon below
# then, once per round, submits the domain's SLATE (domain_numerai.live_slate): the leader
# to MODEL_SLOT, the next promotable genomes to their own slots, and the pinned template
# to a baseline slot. Each distinct genome is trained once on the `live` split, predicts
# Numerai's live features, and the ranked predictions go up.
#
# Staked slots must upload before closeStakingTime, about an hour after the round opens,
# and a live fit takes ~15 minutes, so the fit is not done at round open: the fit depends
# only on the genome and the data cache, never on the round. prefit_slate trains each
# slate genome ahead of time and keeps the model (LIVE_MODELS_DIR); at round open
# _live_predictions only loads it and predicts, seconds per slot. A genome with no kept
# model (it joined the slate late, or will not pickle) still fits at round open, after
# the slots that only predict. All of this runs on the daemon's own submission thread,
# checking every minute, never behind an evaluation; a third thread logs DEADLINE lines
# for any slot still missing near the close. This code moves no NMR either way. The gates, in
# order, all fail closed, and apply to the whole slate:
#   * a promoted strategy with live.flag present (monitor clears it on the operator's
#     switch and on a boundary-integrity halt);
#   * domain.live_switch() -- /opt/.live_disabled or LIVE_TRADING=off;
#   * the API key has upload_submission and NONE of FORBIDDEN_SCOPES -- a key that could
#     stake is refused outright, which is this domain's money cap;
#   * the round is open; per slot, this genome has not already been submitted for it.

def _auth():
    """(public_id, secret_key) from NUMERAI_MCP_AUTH ("Token PUB$SECRET") or
    NUMERAI_PUBLIC_ID/NUMERAI_SECRET_KEY, or None."""
    v = os.environ.get('NUMERAI_MCP_AUTH', '')
    if v.startswith('Token ') and '$' in v:
        pub, sec = v[len('Token '):].split('$', 1)
        return pub, sec
    pub, sec = os.environ.get('NUMERAI_PUBLIC_ID'), os.environ.get('NUMERAI_SECRET_KEY')
    return (pub, sec) if pub and sec else None


class NumeraiAPIError(RuntimeError):
    """The Numerai API gave no answer. numerapi logs a connection, timeout or HTTP error
    and returns {}, so without this every caller, numerapi's own methods included, fails
    later with a bare KeyError: 'data'."""


def _napi():
    from numerapi import NumerAPI

    class _NumerAPI(NumerAPI):
        def raw_query(self, query, *args, **kwargs):
            result = super().raw_query(query, *args, **kwargs)
            if not isinstance(result, dict) or result.get('data') is None:
                raise NumeraiAPIError('no data from api-tournament.numer.ai (network or '
                                      'HTTP error; numerapi logged the cause above)')
            return result

    a = _auth()
    if a is None:
        raise RuntimeError('no Numerai API key in the environment (NUMERAI_MCP_AUTH)')
    return _NumerAPI(public_id=a[0], secret_key=a[1], verbosity='warning')


def key_check(max_age_s=6 * 3600):
    """(ok, reason): may this key submit, and can it NOT stake? Cached; fails closed."""
    c = _read_json(KEY_CHECK_FILE)
    if _is_loop():
        # Holds no key, so it reads the daemon's verdict, at any age: calling it stale here
        # would clear live.flag and cost a round, and the daemon re-verifies before uploading.
        return (bool(c['ok']), c['reason']) if c else (False, 'API key not verified yet')
    if _auth() is None:
        return False, 'no Numerai API key in the environment (NUMERAI_MCP_AUTH)'
    if c and time.time() - c.get('checked', 0) < max_age_s:
        return bool(c['ok']), c['reason']
    try:
        info = _napi().raw_query('{ apiTokenInfo { name scopes } }',
                                 authorization=True)['data']['apiTokenInfo']
        scopes = set(info['scopes'])
        bad = sorted(scopes & set(FORBIDDEN_SCOPES))
        if bad:
            ok, reason = False, (f'API key {info["name"]!r} has {bad}: it could move NMR, so '
                                 f'this system refuses to submit with it. Use a key without '
                                 f'staking scopes.')
        elif 'upload_submission' not in scopes:
            ok, reason = False, f'API key {info["name"]!r} lacks upload_submission'
        else:
            ok, reason = True, f'key {info["name"]!r}: {sorted(scopes)}, no staking scope'
    except Exception as e:
        return False, f'could not verify the API key ({type(e).__name__}: {e})'
    _write_json(KEY_CHECK_FILE, {'ok': ok, 'reason': reason, 'checked': time.time()})
    return ok, reason


def slot_id(slot=MODEL_SLOT):
    models = _napi().get_models()
    if slot not in models:
        raise RuntimeError(f'model slot {slot!r} not found on this account '
                           f'({sorted(models)})')
    return models[slot]


def live_switch():
    """domain.live_switch(), imported from /opt/master_agent. Fails closed."""
    try:
        if '/opt/master_agent' not in sys.path:
            sys.path.append('/opt/master_agent')
        import domain
        return domain.live_switch()
    except Exception as e:
        return False, f'could not consult domain.live_switch ({e})'


def promoted():
    """(name, path) of the strategy monitor.py has made live, or None. Requires its
    live.flag: monitor clears that on every halt, and this must stop with it."""
    live = _read_json(LIVE_STRATEGY_FILE)
    name = live.get('name') if isinstance(live, dict) else None
    if not name:
        return None
    path = STRATEGIES_DIR / name
    if not (path / 'live.flag').exists():
        return None
    return name, path


def _live_features(round_number):
    """(ids, live) for this round's live file: live = {"X": int8 in the cache's feature
    order, "float_X": float32 in manifest float_features order (NaN kept), "country":
    int8 code into manifest country_names, -1 for missing or unseen}. Under v6.0 the ids
    are numerai_ticker values (the live file has a RangeIndex and ticker/date columns); a
    v5.x file keeps its id index."""
    import pandas as pd
    d = LIVE_DIR / str(round_number)
    d.mkdir(parents=True, exist_ok=True)
    path = d / 'live.parquet'
    if not path.exists():
        from numerapi import NumerAPI
        NumerAPI(verbosity='warning').download_dataset(
            f'{manifest()["version"]}/live.parquet', dest_path=str(path))
    m = manifest()
    feats, fl = m['features'], m['float_features']
    import pyarrow.parquet as pq
    keyed = 'numerai_ticker' in pq.ParquetFile(path).schema_arrow.names
    df = pd.read_parquet(path, columns=(['numerai_ticker'] if keyed else []) + feats + fl
                         + ['feature_country'])
    lut = {c: i for i, c in enumerate(m['country_names'])}
    live = {'X': df[feats].to_numpy(dtype=np.int8, na_value=2),
            'float_X': df[fl].to_numpy(dtype=np.float32, na_value=np.nan),
            'country': np.fromiter((lut.get(v, -1) for v in
                                    df['feature_country'].astype(object).tolist()),
                                   dtype=np.int8, count=len(df))}
    ids = df['numerai_ticker'].astype(str).to_numpy() if keyed else df.index.to_numpy()
    return ids, live


def current_round(napi=None):
    """The current Classic round and whether it accepts submissions NOW.

    Not numerapi.check_round_open(): that answers for the STAKING window
    (closeStakingTime, about an hour after the round opens), and observed on round 1367
    it said "not open" an hour into a round that accepts submissions for another 22.
    An unstaked slot's deadline is closeTime -- but only for its FIRST upload. Whatever is
    selected at closeStakingTime is locked for the round: later uploads are accepted,
    left unselected and shown as "queued" for the next round (rounds 1368/1369). A slot
    with nothing selected at the close still takes late uploads, latest wins (1367).
    `lock_at` is that close, as epoch seconds; _submit_one applies it.
    """
    from datetime import datetime, timezone
    napi = napi or _napi()
    r = napi.raw_query('{ rounds(tournament: 8, number: 0) '
                       '{ number openTime closeTime closeStakingTime } }')['data']['rounds'][0]
    parse = lambda t: datetime.fromisoformat(t.replace('Z', '+00:00'))
    now = datetime.now(timezone.utc)
    r['open'] = parse(r['openTime']) <= now < parse(r['closeTime'])
    r['lock_at'] = parse(r['closeStakingTime']).timestamp()
    return r


def submission_record(round_number, slot=MODEL_SLOT):
    return _read_json(SUBMISSIONS_DIR / str(round_number) / f'{slot}.json')


def _gates():
    """(ok, reason) for submitting anything at all. Every slot -- the template baseline
    included -- stops with the leader's live.flag, so the operator's switch and monitor's
    integrity halt (both of which clear that flag) stop the whole slate at once."""
    if promoted() is None:
        return False, 'no promoted strategy with live.flag'
    ok, why = live_switch()
    if not ok:
        return False, f'live switch off: {why}'
    ok, why = key_check()
    if not ok:
        return False, why
    return ready()


# Set while the submission thread waits for HEAVY_LOCK: the evaluation loop starts no new
# job until it is clear, so a live fit waits for at most the evaluation already running.
HEAVY_WANTED = threading.Event()


@contextmanager
def _heavy_lock():
    """HEAVY_LOCK for the submission thread, ahead of any queued evaluation. flock is per
    open file description, so this excludes the evaluation thread's own open() of it."""
    HEAVY_WANTED.set()
    try:
        with open(HEAVY_LOCK, 'a') as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            HEAVY_WANTED.clear()
            yield
    finally:
        HEAVY_WANTED.clear()


def _live_model_dir():
    """LIVE_MODELS_DIR/<key>: the key is the data cache's manifest and the live split, so a
    rebuilt cache or a changed split never predicts with a model trained on the old one."""
    k = hashlib.sha256((CACHE_DIR / 'manifest.json').read_bytes()
                       + json.dumps(SPLITS['live'], sort_keys=True).encode())
    return LIVE_MODELS_DIR / k.hexdigest()[:12]


def live_model_path(h):
    return _live_model_dir() / f'{h}.pkl'


def _keep_live_model(h, out, detail):
    """Move a live child's model.pkl into the store. The model was trained on validation
    targets, so it stays LIVE_UID's and 0600, like everything else that child wrote; the
    directories are 0711, so LIVE_UID can open it by name and nobody can list them."""
    src = out / 'model.pkl'
    d = _live_model_dir()
    for p in (LIVE_MODELS_DIR, d):
        p.mkdir(parents=True, exist_ok=True)
        os.chmod(p, 0o711)
    if not src.exists():
        _record_live_model_failure(h, detail.get('model_save_error') or 'no model written')
        return False
    tmp = d / f'.{h}.pkl.tmp'
    # A copy, not a rename (/tmp -> the data volume), so it arrives as the copier's: set
    # the owner and mode back to what the child wrote.
    shutil.move(str(src), tmp)
    os.chmod(tmp, 0o600)
    if os.getuid() == 0:
        os.chown(tmp, LIVE_UID, LIVE_UID)
    os.replace(tmp, d / f'{h}.pkl')
    (d / f'{h}.fail.json').unlink(missing_ok=True)
    _write_json(d / f'{h}.json', {'time': time.time(), **detail})
    return True


def _record_live_model_failure(h, reason):
    """prefit_slate skips this genome for LIVE_MODEL_RETRY_S rather than refitting it every
    minute; its rounds fit at round open meanwhile."""
    _write_json(_live_model_dir() / f'{h}.fail.json', {'time': time.time(), 'reason': reason})


def _check_live_pred(pred, n):
    if pred.shape[0] != n or not np.isfinite(pred).all() or np.std(pred) == 0:
        return 'live predictions are the wrong length, non-finite or constant'
    return None


def _live_predictions(h, round_number, ids, live):
    """(pred, detail) for genome h this round, or (None, detail). The prefit model when
    there is one (seconds); otherwise one live fit, kept for later rounds. Cached per
    (round, genome): two slots holding the same genome, or an upload retry a minute later,
    never pay twice."""
    pred_cache = LIVE_DIR / str(round_number) / f'pred_{h}.npy'
    if pred_cache.exists():
        return np.load(pred_cache), {'cached_predictions': True}
    mp = live_model_path(h)
    if mp.exists():
        good, detail, out = run_child(h, 'live', live=live, model_path=mp)
        try:
            if good:
                pred = np.load(out / 'pred_live.npy')
                bad = _check_live_pred(pred, len(ids))
                if bad is None:
                    np.save(pred_cache, pred)
                    return pred, detail
                detail['reason'] = bad
            log(f'prefit model for {h} failed ({detail.get("reason")}); fitting it now')
            mp.unlink(missing_ok=True)
        finally:
            shutil.rmtree(out, ignore_errors=True)
    with _heavy_lock():
        if pred_cache.exists():
            return np.load(pred_cache), {'cached_predictions': True}
        good, detail, out = run_child(h, 'live', live=live, save_model=True)
        try:
            if not good:
                return None, {'reason': detail.get('reason')}
            pred = np.load(out / 'pred_live.npy')
            bad = _check_live_pred(pred, len(ids))
            if bad:
                return None, {'reason': bad}
            np.save(pred_cache, pred)
            _keep_live_model(h, out, detail)
            return pred, detail
        finally:
            shutil.rmtree(out, ignore_errors=True)


def prefit_slate():
    """Fit and keep the live model of ONE slate genome that has none, so the round it is
    submitted in costs a predict instead of a fit. One per call: the submission thread
    calls this between round checks, and a fit holds it for ~15 minutes. Also prunes the
    store. -> a line to log, or None when there was nothing to do."""
    if promoted() is None:
        return None
    slate = _slate()
    hs = [snapshot(e['dir']) for e in slate]
    d = _live_model_dir()
    _prune_live_models(d, set(hs))
    for h in dict.fromkeys(hs):
        if (d / f'{h}.pkl').exists():
            continue
        fail = _read_json(d / f'{h}.fail.json')
        if fail and time.time() - fail.get('time', 0) < LIVE_MODEL_RETRY_S:
            continue
        with _heavy_lock():
            if (d / f'{h}.pkl').exists():
                continue
            good, detail, out = run_child(h, 'live', save_model=True)
            try:
                if good and _keep_live_model(h, out, detail):
                    return f'prefit {h}: kept ({detail.get("wall_s")}s)'
                reason = ((detail.get('model_save_error') or 'no model written') if good
                          else detail.get('reason'))
                if not good:
                    _record_live_model_failure(h, reason)
                return f'prefit {h}: failed, its rounds will fit at round open ({reason})'
            finally:
                shutil.rmtree(out, ignore_errors=True)
    return None


def _prune_live_models(current, keep):
    """Drop stores for other data keys, and off-slate models after LIVE_MODEL_KEEP_S (a
    genome that drops off the slate often comes back)."""
    if not LIVE_MODELS_DIR.exists():
        return
    for p in LIVE_MODELS_DIR.iterdir():
        if p.is_dir() and p != current:
            shutil.rmtree(p, ignore_errors=True)
    if not current.exists():
        return
    for p in current.iterdir():
        h = p.name.split('.')[0]
        if h and h not in keep and time.time() - p.stat().st_mtime > LIVE_MODEL_KEEP_S:
            p.unlink(missing_ok=True)


# v6.0 submission columns. Numerai's docs (submissions page, 2026-10) write
# numerai_ticker + prediction; its own live_example_preds file uses numerai_ticker +
# signal. The first is sent; _submit_one retries once with the second if the upload is
# refused for its headers. Neither could be tried before the first v6 round (2026-11-06).
# Rounds that opened before this date take v5.x data; a v6.0 submission to one is wrong
# data for that round, so submit_slate skips them (Numerai: "V6 submissions and model
# uploads open with the round opening November 6").
FIRST_ROUND_OPEN = {'v6.0': '2026-11-06'}
SUBMISSION_ID_COL = 'numerai_ticker' if DATA_VERSION >= 'v6' else 'id'
SUBMISSION_PRED_COLS = ('prediction', 'signal')


def _submission_frame(ids, pred, pred_col='prediction'):
    """The table Numerai accepts: ids and predictions ranked into (0, 1)."""
    import pandas as pd
    from scipy.stats import rankdata
    ranked = (rankdata(pred, method='ordinal') - 0.5) / len(pred)
    # The id as a COLUMN: numerapi serialises with df.to_csv(index=False), so an id
    # index is silently dropped and Numerai rejects the file
    # (invalid_submission_headers) -- how the first real submission failed.
    return pd.DataFrame({SUBMISSION_ID_COL: ids, pred_col: ranked})


def _submit_one(napi, rnd, entry, ids, live, dry_run=False, force=False):
    """Submit one slate entry {slot, role, name, dir}. -> record dict."""
    round_number = rnd['number']
    slot = entry['slot']
    h = snapshot(entry['dir'])
    prev = submission_record(round_number, slot)
    if prev and prev.get('status') == 'submitted' and prev.get('genome') == h and not force:
        return {'status': 'skipped', 'slot': slot,
                'reason': f'genome {h} already submitted for round {round_number}'}
    # An upload made before the staking close is the one Numerai scores; anything after it
    # would only queue for the next round and overwrite this record with the wrong genome.
    if (prev and prev.get('status') == 'submitted' and not force and not dry_run
            and prev.get('time', 0) < rnd['lock_at'] <= time.time()):
        return {'status': 'skipped', 'slot': slot,
                'reason': f'round {round_number} locked at staking close on genome '
                          f'{prev.get("genome")}; {h} waits for the next round'}
    pred, detail = _live_predictions(h, round_number, ids, live)
    rec = {'round': round_number, 'slot': slot, 'role': entry['role'],
           'strategy': entry['name'], 'genome': h, 'rows': int(len(ids)),
           'time': time.time(), **detail}
    if pred is None:
        rec['status'] = 'error'
    else:
        df = _submission_frame(ids, pred)
        if dry_run:
            rec.update(status='dry-run', pred_std=float(np.std(pred)),
                       head=df.head(3).to_dict('records'))
            return rec
        errors = []
        for col in SUBMISSION_PRED_COLS:
            try:
                rec['submission_id'] = napi.upload_predictions(
                    df=_submission_frame(ids, pred, col), model_id=slot_id(slot))
                rec['status'] = 'submitted'
                rec['pred_col'] = col
                break
            except Exception as e:
                errors.append(f'{col}: {type(e).__name__}: {e}')
                if 'header' not in str(e).lower() and 'column' not in str(e).lower():
                    break
        if rec.get('status') != 'submitted':
            rec['status'] = 'error'
            rec['reason'] = 'upload failed: ' + ' | '.join(errors)
    if not dry_run:
        _write_json(SUBMISSIONS_DIR / str(round_number) / f'{slot}.json', rec)
    return rec


def _slate():
    """The domain's slate: which genome goes to which slot this round. Policy lives in
    domain_numerai.live_slate(); this module only executes it."""
    if '/opt/master_agent' not in sys.path:
        sys.path.append('/opt/master_agent')
    import domain
    return domain.get('numerai').live_slate()


def submit_slate(dry_run=False, force=False):
    """Submit every slot on the domain's slate for the current round. -> list of records,
    or [record] describing why nothing was submitted."""
    ok, why = _gates()
    if not ok:
        return [{'status': 'skipped', 'reason': why}]
    napi = _napi()
    rnd = current_round(napi)
    if not rnd['open'] and not dry_run:
        return [{'status': 'skipped', 'reason': f'round {rnd["number"]} is not open '
                                                f'({rnd["openTime"]} .. {rnd["closeTime"]})'}]
    if rnd['openTime'][:10] < FIRST_ROUND_OPEN.get(DATA_VERSION, '') and not dry_run:
        return [{'status': 'skipped', 'reason': f'round {rnd["number"]} opened '
                                                f'{rnd["openTime"][:10]}, before the first '
                                                f'{DATA_VERSION} round '
                                                f'({FIRST_ROUND_OPEN[DATA_VERSION]})'}]
    slate = _slate()
    if not slate:
        return [{'status': 'skipped', 'reason': 'empty slate'}]
    ids, live = _live_features(rnd['number'])
    # Slots that only need a predict go first, so one genome without a prefit model (a
    # ~15-minute fit) cannot hold the others past the staking close. Stable sort: the
    # domain's order stands otherwise.
    slate.sort(key=lambda e: not live_model_path(genome_hash(e['dir'])).exists())
    out = []
    for entry in slate:
        try:
            out.append(_submit_one(napi, rnd, entry, ids, live, dry_run=dry_run,
                                   force=force))
        except Exception as e:
            out.append({'status': 'error', 'slot': entry.get('slot'),
                        'reason': f'{type(e).__name__}: {e}'})
    return out


def submit_dry_run(strategy_dir):
    """Test path: one directory, nothing uploaded, only the key check applied."""
    ok, why = key_check()
    if not ok:
        return {'status': 'refused', 'reason': why}
    napi = _napi()
    rnd = current_round(napi)
    ids, live = _live_features(rnd['number'])
    return _submit_one(napi, rnd, {'slot': MODEL_SLOT, 'role': 'dry-run',
                                   'name': Path(strategy_dir).name, 'dir': strategy_dir},
                       ids, live, dry_run=True)


MANUAL_DIR = DATA_DIR / 'manual'


def _resolve_genome(spec):
    """A genome hash, a strategy name, 'template', or a strategy directory -> hash."""
    if spec == 'template':
        return snapshot(TEMPLATE_DIR)
    if (GENOMES_DIR / spec / 'model.py').exists():
        return spec
    for d in (Path(spec), STRATEGIES_DIR / spec):
        if (d / 'model.py').exists():
            return snapshot(d)
    raise SystemExit(f'no genome, strategy or directory named {spec!r}')


def export_csv(spec, out_path=None):
    """Write this round's submission CSV for one genome, for a manual upload to a slot
    this system does not own. Uploads nothing and writes no submission record; the
    predictions are the same cached live fit the daemon uses, so a genome on the slate
    costs nothing and one off it is fitted once (and then cached for the daemon too)."""
    h = _resolve_genome(spec)
    rnd = current_round()
    ids, live = _live_features(rnd['number'])
    pred, detail = _live_predictions(h, rnd['number'], ids, live)
    rec = {'round': rnd['number'], 'round_open': rnd['open'], 'close': rnd['closeTime'],
           'genome': h, 'rows': int(len(ids)), **detail}
    if pred is None:
        rec['status'] = 'error'
        return rec
    path = Path(out_path) if out_path else MANUAL_DIR / str(rnd['number']) / f'{h}.csv'
    path.parent.mkdir(parents=True, exist_ok=True)
    _submission_frame(ids, pred).to_csv(path, index=False)
    os.chmod(path, 0o644)
    rec.update(status='written', path=str(path))
    return rec


LIVE_SCORE_NAMES = ('corr60', 'mmc60', 'bmc')
# From the 2026-11-06 Unity rounds Numerai pays "NCORR and NMMC" against its meta model.
# The exact score names were not published in advance; these spellings are read as the
# payout pair so the ledger keeps pairing. Unmatched names are simply not read.
# Checked 2026-11-23 on rounds 1393-1400: v6 rounds report neutral_corr / neutral_mmc /
# neutral_bmc, an identical canon_neutral_* copy of each (deliberately not mapped, so one
# name per slot is read), and season_score. Nothing matched until then, so the ledger had
# no v6 rounds at all.
LIVE_SCORE_ALIASES = {'ncorr60': 'corr60', 'nmmc60': 'mmc60', 'ncorr': 'corr60',
                      'nmmc': 'mmc60', 'ncorr_60': 'corr60', 'nmmc_60': 'mmc60',
                      'neutral_corr': 'corr60', 'neutral_mmc': 'mmc60',
                      'neutral_bmc': 'bmc'}


def live_scores(slot=MODEL_SLOT, last_n_rounds=120, max_age_s=6 * 3600):
    """A slot's live scores from Numerai, interim and final. Cached per slot.

    -> {round: {name: {'value', 'day', 'resolved', 'submission'}}} for corr60/mmc60/bmc,
    or None.

    Numerai scores a round daily while its 60-business-day target resolves: `day` counts
    the business days scored so far and `resolved` turns true at the end. Interim values
    are noisy early and firm up as `day` grows. `submission` is the id of the upload
    Numerai scored, which ties the score to a submission record (and so to a genome)
    whatever round number that record was filed under. From numerapi.submission_scores, filtered
    (latest value per round, last N rounds): the unfiltered call times out server-side,
    and round_model_performances_v2 is deprecated.
    """
    cache = DATA_DIR / f'live_scores_{slot}.json'
    c = _read_json(cache)
    if c and time.time() - c.get('fetched', 0) < max_age_s:
        return {int(k): v for k, v in c['rounds'].items()}
    try:
        rows = _napi().submission_scores(slot_id(slot), last_n_rounds=last_n_rounds,
                                         distinct_on_round=True)
        out = {}
        for r in rows or []:
            name = LIVE_SCORE_ALIASES.get(r.get('displayName'), r.get('displayName'))
            if name not in LIVE_SCORE_NAMES or r.get('value') is None:
                continue
            out.setdefault(int(r['roundNumber']), {})[name] = {
                'value': float(r['value']), 'day': r.get('day'),
                'resolved': bool(r.get('resolved')), 'submission': r.get('submissionId')}
        _write_json(cache, {'fetched': time.time(), 'rounds': out})
        return out
    except Exception as e:
        log(f'could not fetch live scores for {slot} ({e})')
        return {int(k): v for k, v in c['rounds'].items()} if c else None


def live_summary(slot, baseline=None):
    """Summary of a slot's live scores, and paired against `baseline` (another slot) on
    the payout metric over the rounds both have scores for. -> dict or None."""
    sc = live_scores(slot)
    if not sc:
        return None
    w = weights()

    def metric(r):
        if 'corr60' not in r or 'mmc60' not in r:
            return None
        return w['corr'] * r['corr60']['value'] + w['mmc'] * r['mmc60']['value']

    rounds = sorted(sc)
    final = [n for n in rounds if all(v['resolved'] for v in sc[n].values())]
    out = {'rounds': len(rounds), 'final': len(final), 'interim': len(rounds) - len(final),
           'min_day': min((v['day'] or 0) for n in rounds for v in sc[n].values()),
           'max_day': max((v['day'] or 0) for n in rounds for v in sc[n].values())}
    for name in LIVE_SCORE_NAMES:
        vals = [sc[n][name]['value'] for n in rounds if name in sc[n]]
        out[f'mean_{name}'] = float(np.mean(vals)) if vals else None
    if baseline:
        base = live_scores(baseline) or {}
        diffs = [metric(sc[n]) - metric(base[n]) for n in rounds
                 if n in base and metric(sc[n]) is not None and metric(base[n]) is not None]
        if diffs:
            out['vs_baseline'] = {'rounds': len(diffs), 'mean_diff': float(np.mean(diffs)),
                                  'wins': int(sum(d > 0 for d in diffs))}
    return out


def _live_pair(r):
    """(corr60, mmc60, day, resolved, submission id) of one round's live scores, or None
    if either payout score is missing."""
    if 'corr60' not in r or 'mmc60' not in r:
        return None
    c, m = r['corr60'], r['mmc60']
    return (c['value'], m['value'], min(c['day'] or 0, m['day'] or 0),
            c['resolved'] and m['resolved'], c.get('submission') or m.get('submission'))


def build_live_ledger(max_age_s=3600):
    """The live ledger, rebuilt from scratch: Numerai's live scores plus the submission
    records, nothing else -- so the file can be deleted and rebuilt at any time.

    -> {'genomes': {hash: {'rounds': {round: entry}}}, 'unattributed': [...]}

    Every evolved slot's scored round is paired with the template slot's score on the
    same round. The genome is found by the submission id Numerai scored, not by the round
    a record was filed under: an upload that landed in a different round than the record
    says is credited where Numerai scored it. Raw corr60/mmc60 are stored, so the payout
    weights are applied when the ledger is read (as paired() re-weights every backtest
    era) and `diff` is only the value at the weights current when this was built.
    Scores with no matching record (or no id and no record for that round) are listed in
    `unattributed`, not guessed."""
    records = {}                 # slot -> [record]
    for rd in SUBMISSIONS_DIR.glob('*'):
        if not rd.is_dir() or not rd.name.isdigit():
            continue
        for f in rd.glob('*.json'):
            rec = _read_json(f)
            if rec and rec.get('status') == 'submitted' and rec.get('genome'):
                records.setdefault(f.stem, []).append(rec)
    base = live_scores(LIVE_BASELINE_SLOT, max_age_s=max_age_s) or {}
    w = weights()
    genomes, unattributed = {}, []
    for slot in sorted(set(records) - {LIVE_BASELINE_SLOT}):
        by_sid = {r['submission_id']: r for r in records[slot] if r.get('submission_id')}
        by_round = {int(r['round']): r for r in records[slot]}
        for n, sc in sorted((live_scores(slot, max_age_s=max_age_s) or {}).items()):
            mine = _live_pair(sc)
            if mine is None:
                continue
            sid = mine[4]
            rec = by_sid.get(sid) if sid else by_round.get(n)
            if rec is None:
                unattributed.append({'slot': slot, 'round': n, 'submission': sid})
                continue
            tmpl = _live_pair(base.get(n, {}))
            if tmpl is None:
                continue
            entry = {'slot': slot, 'genome_round': int(rec['round']),
                     'diff': w['corr'] * (mine[0] - tmpl[0]) + w['mmc'] * (mine[1] - tmpl[1]),
                     'day': min(mine[2], tmpl[2]), 'resolved': bool(mine[3] and tmpl[3]),
                     'corr60': mine[0], 'mmc60': mine[1],
                     'tmpl_corr60': tmpl[0], 'tmpl_mmc60': tmpl[1], 'submission': sid}
            genomes.setdefault(rec['genome'], {'rounds': {}})['rounds'][str(n)] = entry
    return {'weights': {'corr': w['corr'], 'mmc': w['mmc']}, 'genomes': genomes,
            'unattributed': unattributed}


def update_live_ledger():
    """Rebuild the ledger and write it if it changed. -> (changed, ledger)."""
    new = build_live_ledger()
    old = _read_json(LIVE_LEDGER_FILE) or {}
    if all(old.get(k) == new[k] for k in new):
        return False, old
    new['updated'] = time.time()
    _write_json(LIVE_LEDGER_FILE, new)
    return True, new


_ledger_cache = (None, {})


def _live_ledger():
    """The ledger file, re-read only when it changes: score() runs for every strategy
    every cycle. Keyed on inode as well as mtime, since _write_json replaces the file
    (new inode) and file mtimes are only ~jiffy-resolution. Absent or unreadable -> {}."""
    global _ledger_cache
    try:
        st = LIVE_LEDGER_FILE.stat()
    except OSError:
        return {}
    key = (st.st_ino, st.st_mtime_ns, st.st_size)
    if _ledger_cache[0] != key:
        _ledger_cache = (key, _read_json(LIVE_LEDGER_FILE) or {})
    return _ledger_cache[1]


_series_cache = {}
_family_cache = {}


def _paired_series(h):
    """{era: payout-metric difference vs the reference} for genome h's full SELECT result,
    or None. Results are immutable per hash, so this is cached per (hash, reference,
    weights)."""
    rh = reference_hash()
    w = weights()
    key = (h, rh, w['corr'], w['mmc'])
    if key not in _series_cache:
        out = None
        res, ref = result(h), (result(rh) if rh else None)
        if (res and ref and res.get('status') == 'ok' and ref.get('status') == 'ok'
                and h != rh):
            r = {e: (c, b) for e, c, b in zip(ref['eras'], ref['corr'], ref['bmc'])
                 if b is not None}
            out = {e: w['corr'] * (c - r[e][0]) + w['mmc'] * (b - r[e][1])
                   for e, c, b in zip(res['eras'], res['corr'], res['bmc'])
                   if b is not None and e in r}
        _series_cache[key] = out
    return _series_cache[key]


def live_family(h):
    """-> {genome: similarity} of ledger genomes whose live rounds count for h: h itself
    at 1.0 if submitted, plus every submitted genome whose paired SELECT series correlates
    >= LIVE_FAMILY_CORR with h's (see above). {} when nothing applies."""
    led = _live_ledger().get('genomes') or {}
    if not h or not led:
        return {}
    w = weights()
    key = (h, _ledger_cache[0], reference_hash(), w['corr'], w['mmc'])
    if key in _family_cache:
        return _family_cache[key]
    fam = {h: 1.0} if h in led else {}
    a = _paired_series(h)
    if a and np.std(list(a.values())) > 0:
        for g in led:
            if g == h:
                continue
            b = _paired_series(g)
            if not b:
                continue
            common = sorted(set(a) & set(b))
            if len(common) < LIVE_FAMILY_MIN_ERAS:
                continue
            x = np.array([a[e] for e in common])
            y = np.array([b[e] for e in common])
            if x.std() == 0 or y.std() == 0:
                continue
            r = float(np.corrcoef(x, y)[0, 1])
            if np.isfinite(r) and r >= LIVE_FAMILY_CORR:
                fam[g] = r
    _family_cache[key] = fam
    return fam


def live_adjustment(h):
    """-> (adj, detail): genome h's live term, in lcb units (see LIVE_* above), from the
    live rounds of h's family (live_family). (0.0, None) when no family round is old
    enough to count -- the score is then exactly the backtest's.

    A round several family members were scored on (one per slot) is ONE observation: their
    diffs are averaged by similarity and the round weighs day/60 times the best member
    similarity. `t` (mean over its standard error at n_eff) is what the promotion veto in
    domain_numerai.live_track_record reads; the score uses the shrunk mean `adj` only."""
    try:
        led = _live_ledger().get('genomes') or {}
        fam = live_family(h)
        if not fam:
            return 0.0, None
        w = weights()
        per_round = {}
        for g, sim in fam.items():
            for n, e in led[g]['rounds'].items():
                day = LIVE_FULL_DAY if e['resolved'] else min(e['day'] or 0, LIVE_FULL_DAY)
                if day < LIVE_MIN_DAY:
                    continue
                d = (w['corr'] * (e['corr60'] - e['tmpl_corr60'])
                     + w['mmc'] * (e['mmc60'] - e['tmpl_mmc60']))
                per_round.setdefault(n, []).append((sim, day / LIVE_FULL_DAY, d,
                                                    bool(e['resolved']), g == h))
        if not per_round:
            return 0.0, None
        ws, ds, final, own = [], [], 0, 0
        for obs in per_round.values():
            sims = np.array([o[0] for o in obs])
            ds.append(float(np.average([o[2] for o in obs], weights=sims)))
            ws.append(max(o[0] * o[1] for o in obs))
            final += any(o[3] for o in obs)
            own += any(o[4] for o in obs)
        ws, ds = np.array(ws), np.array(ds)
        m = float(np.average(ds, weights=ws))
        sd = max(float(np.sqrt(np.average((ds - m) ** 2, weights=ws))), LIVE_SD_FLOOR)
        n_eff = float(ws.sum()) / LIVE_OVERLAP
        adj = m * n_eff / (n_eff + LIVE_PRIOR_N)
        t = m / (sd / np.sqrt(n_eff)) if n_eff > 0 else 0.0
        return adj, {'rounds': sum(len(led[g]['rounds']) for g in fam), 'used': len(ws),
                     'final': final, 'own': own, 'family': len(fam), 'mean': m,
                     'sd': sd, 'n_eff': n_eff, 'adj': adj, 't': float(t)}
    except Exception as e:
        log(f'live adjustment for {h} failed ({type(e).__name__}: {e}); using 0')
        return 0.0, None


# ---------------------------------------------------------------------- daemon

def _next_job():
    entries = queue_entries()
    if not entries:
        return None
    ref = reference_hash()
    entries.sort(key=lambda e: (e['hash'] != ref, not e.get('priority'), e['created']))
    return entries[0]


def _submission_loop():
    """The daemon's submission thread. A round is a daily deadline and an evaluation runs
    ~25 minutes, so submissions do not wait for the evaluation loop: this checks the round
    every SUBMIT_CHECK_EVERY_S, submits the slate when one is open, and otherwise prefits
    the slate's live models, one genome per pass so a round opening mid-prefit waits for
    at most one fit."""
    last_outcome = None
    while True:
        try:
            recs = submit_slate() if promoted() is not None else []
            # Logged when the outcome changes, not every minute: a closed round on a
            # weekend would otherwise be 1440 identical lines a day.
            outcome = [(r.get('slot'), r.get('status'), r.get('reason')) for r in recs]
            if recs and outcome != last_outcome:
                for r in recs:
                    log(f'submission: {json.dumps(r, default=str)}')
            last_outcome = outcome
        except NumeraiAPIError as e:
            log(f'submission skipped this pass: {e}')
        except Exception:
            log('submission error:\n' + traceback.format_exc())
        try:
            line = prefit_slate()
            if line:
                log(line)
                continue        # straight back to the round check, then the next genome
        except Exception:
            log('prefit error:\n' + traceback.format_exc())
        time.sleep(SUBMIT_CHECK_EVERY_S)


def _deadline_check(warned):
    """Log DEADLINE lines, once each per (round, slot): a slate slot with no upload
    DEADLINE_WARN_S before the staking close, and again if it misses it. Its own thread,
    because the submission thread is the one that may be stuck in a fit."""
    rnd = current_round()
    now, lock = time.time(), rnd['lock_at']
    if not rnd['open'] or not lock - DEADLINE_WARN_S <= now < lock + 3600:
        return
    kind = 'MISSED' if now >= lock else 'WARNING'
    ok, why = _gates()
    slate = _slate() if ok else []
    if not slate:
        missing = {'(every slot)': why if not ok else 'empty slate'}
    else:
        missing = {}
        for e in slate:
            rec = submission_record(rnd['number'], e['slot']) or {}
            if not (rec.get('status') == 'submitted' and rec.get('time', 0) < lock):
                missing[e['slot']] = rec.get('reason') or rec.get('status') or 'no upload yet'
    for slot, reason in missing.items():
        if (rnd['number'], slot, kind) in warned:
            continue
        warned.add((rnd['number'], slot, kind))
        if kind == 'WARNING':
            log(f'DEADLINE WARNING: round {rnd["number"]} {slot} has no upload '
                f'{(lock - now) / 60:.0f} min before the staking close '
                f'({rnd["closeStakingTime"]}): {reason}')
        else:
            log(f'DEADLINE MISSED: round {rnd["number"]} {slot} had no upload at the '
                f'staking close ({rnd["closeStakingTime"]}): {reason}')


def _deadline_loop():
    warned = set()
    while True:
        try:
            _deadline_check(warned)
        except NumeraiAPIError as e:
            log(f'deadline check skipped this pass: {e}')
        except Exception:
            log('deadline check error:\n' + traceback.format_exc())
        time.sleep(SUBMIT_CHECK_EVERY_S)


def daemon(poll_s=15):
    PID_FILE.write_text(str(os.getpid()))
    log(f'numerai evaluator started (pid {os.getpid()})')
    protect_targets()
    for fn in (_submission_loop, _deadline_loop, _loop_server):
        threading.Thread(target=fn, name=fn.__name__, daemon=True).start()
    last_ledger = 0.0
    while True:
        if time.time() - last_ledger >= LIVE_LEDGER_EVERY_S:
            last_ledger = time.time()
            try:
                changed, led = update_live_ledger()
                if changed:
                    log(f'live ledger: {len(led["genomes"])} genome(s), '
                        f'{sum(len(g["rounds"]) for g in led["genomes"].values())} '
                        f'paired round(s), {len(led["unattributed"])} unattributed')
            except Exception:
                log('live ledger error:\n' + traceback.format_exc())
        try:
            ok, why = ready()
            if not ok:
                log(why)
                time.sleep(300)
                continue
            refresh_payout_weights()
            if _auth():
                key_check()     # cached; the loop reads the verdict
            ref_h = pin_reference()
            if ref_h and result(ref_h) is None:
                request(REFERENCE_REQUESTER, GENOMES_DIR / ref_h if (GENOMES_DIR / ref_h).exists()
                        else TEMPLATE_DIR, priority=True)
            # A live fit is waiting for HEAVY_LOCK: let it in before the next evaluation.
            job = None if HEAVY_WANTED.is_set() else _next_job()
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
    elif len(sys.argv) >= 2 and sys.argv[1] == '--child-predict':
        child_predict(sys.argv[2], sys.argv[3], sys.argv[4])
    elif len(sys.argv) >= 2 and sys.argv[1] == '--prefit':
        print(prefit_slate())
    elif len(sys.argv) >= 2 and sys.argv[1] == '--daemon':
        daemon()
    elif len(sys.argv) >= 3 and sys.argv[1] == '--backtest':
        print(json.dumps(backtest(sys.argv[2]), indent=1))
    elif len(sys.argv) >= 3 and sys.argv[1] == '--submit-dry-run':
        print(json.dumps(submit_dry_run(sys.argv[2]), indent=1, default=str))
    elif len(sys.argv) >= 3 and sys.argv[1] == '--export-csv':
        print(json.dumps(export_csv(sys.argv[2], *sys.argv[3:4]), indent=1, default=str))
    elif len(sys.argv) >= 2 and sys.argv[1] == '--live-ledger':
        changed, led = update_live_ledger()
        print(json.dumps({'changed': changed, **led,
                          'adjustments': {h: live_adjustment(h)[1] for h in led['genomes']}},
                         indent=1, default=str))
    elif len(sys.argv) >= 2 and sys.argv[1] == '--slate-dry-run':
        print(json.dumps(submit_slate(dry_run=True), indent=1, default=str))
    elif len(sys.argv) >= 2 and sys.argv[1] == '--key-check':
        print(key_check(max_age_s=0))
    elif len(sys.argv) >= 3 and sys.argv[1] == '--selfcheck':
        print(selfcheck(sys.argv[2]))
    else:
        print(json.dumps(status(), indent=1))
