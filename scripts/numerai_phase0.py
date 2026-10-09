#!/usr/bin/env python3
"""NUMERAI.md Phase 0 spike: build the data cache, time the example model, measure noise.

Not loop code. Nothing here is imported by monitor.py or a domain module; Phase 1's
tools/numerai_engine.py takes what survives (the cache layout, the scoring functions)
and this file can then go. Deployed to /opt/numerai_phase0.py by copy.sh --to, outside
every watched repo, and run inside the container:

    /opt/agents/venv/bin/python /opt/numerai_phase0.py cache    [--features medium]
    /opt/agents/venv/bin/python /opt/numerai_phase0.py baseline [--every 4] [--trees 2000]
    /opt/agents/venv/bin/python /opt/numerai_phase0.py score    <preds.npz>
    /opt/agents/venv/bin/python /opt/numerai_phase0.py noise    <preds.scores.npz>

Layout under /opt/numerai_data/:
    raw/v5.3/*.parquet                 what numerapi downloaded
    cache/v5.3_<featureset>/<split>/   one directory per split (train, validation)
        X.npy        int8   (n, n_features)   feature bins 0..4
        targets.npy  float16 (n, n_targets)   NaN where a target has not resolved
        era.npy      int16  (n,)
        bench.npy    float32 (n, n_bench)     benchmark model predictions, NaN if absent
        meta.npy     float32 (n,)             meta model (validation only), NaN if absent
    cache/v5.3_<featureset>/manifest.json     column names, row counts, era ranges

Everything is read as memmaps, so a split costs RAM only for the rows a caller touches.
"""
import argparse
import json
import os
import resource
import sys
import time
from pathlib import Path

import numpy as np

DATA_DIR = Path(os.environ.get('NUMERAI_DATA_DIR', '/opt/numerai_data'))
VERSION = 'v5.3'
RAW = DATA_DIR / 'raw' / VERSION
# What Numerai's own Diagnostics measures BMC against (hello_numerai.ipynb).
BMC_BENCHMARK = 'v53_lgbm_ender60'


def peak_rss_gb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024 / 1024


def log(msg):
    print(f'[{time.strftime("%H:%M:%S")}] {msg} (peak rss {peak_rss_gb():.2f} GB)', flush=True)


def cache_dir(featureset):
    return DATA_DIR / 'cache' / f'{VERSION}_{featureset}'


# ------------------------------------------------------------------------------ cache

def _benchmark_lookup(split):
    import pandas as pd
    df = pd.read_parquet(RAW / f'{split}_benchmark_models.parquet')
    return df.drop(columns=['era'], errors='ignore').astype('float32')


def _meta_lookup():
    import pandas as pd
    df = pd.read_parquet(RAW / 'meta_model.parquet')
    return df['numerai_meta_model'].astype('float32')


def build_split(split, features, targets, out, bench_cols_wanted=None):
    import pyarrow.parquet as pq
    pf = pq.ParquetFile(RAW / f'{split}.parquet')
    schema_names = set(pf.schema_arrow.names)
    has_type = 'data_type' in schema_names
    # `id` is a real column the pandas metadata promotes to the index; named explicitly,
    # because iter_batches with a column list does not bring it along otherwise.
    cols = ['id', 'era'] + (['data_type'] if has_type else []) + features + targets
    upper = pf.metadata.num_rows
    out.mkdir(parents=True, exist_ok=True)

    bench = _benchmark_lookup(split)
    bench_cols = list(bench.columns) if bench_cols_wanted is None else bench_cols_wanted
    meta = _meta_lookup() if split == 'validation' else None

    X = np.lib.format.open_memmap(out / 'X.npy', 'w+', np.int8, (upper, len(features)))
    T = np.lib.format.open_memmap(out / 'targets.npy', 'w+', np.float16, (upper, len(targets)))
    E = np.lib.format.open_memmap(out / 'era.npy', 'w+', np.int16, (upper,))
    B = np.lib.format.open_memmap(out / 'bench.npy', 'w+', np.float32, (upper, len(bench_cols)))
    M = np.lib.format.open_memmap(out / 'meta.npy', 'w+', np.float32, (upper,))

    n = 0
    dropped = 0
    for batch in pf.iter_batches(batch_size=50_000, columns=cols):
        df = batch.to_pandas()
        if 'id' in df.columns:
            df = df.set_index('id')
        if has_type:
            keep = (df['data_type'] == split).to_numpy()
            dropped += int((~keep).sum())
            df = df[keep]
        k = len(df)
        if not k:
            continue
        X[n:n + k] = df[features].to_numpy(dtype=np.int8, na_value=2)
        T[n:n + k] = df[targets].to_numpy(dtype=np.float16, na_value=np.nan)
        E[n:n + k] = df['era'].astype(int).to_numpy(dtype=np.int16)
        B[n:n + k] = bench.reindex(df.index)[bench_cols].to_numpy(dtype=np.float32)
        M[n:n + k] = (meta.reindex(df.index).to_numpy(dtype=np.float32)
                      if meta is not None else np.nan)
        n += k
        if n % 500_000 < k:
            log(f'  {split}: {n} rows')
    for arr in (X, T, E, B, M):
        arr.flush()
    del X, T, E, B, M
    # Shrink each file to the rows actually kept (validation drops its test rows).
    for name in ('X', 'targets', 'era', 'bench', 'meta'):
        path = out / f'{name}.npy'
        arr = np.load(path, mmap_mode='r')
        if arr.shape[0] != n:
            np.save(out / f'{name}.tmp.npy', arr[:n])
            del arr
            os.replace(out / f'{name}.tmp.npy', path)
    eras = np.load(out / 'era.npy', mmap_mode='r')
    return {'rows': n, 'dropped_rows': dropped, 'era_min': int(eras.min()),
            'era_max': int(eras.max()), 'n_eras': int(len(np.unique(eras))),
            'bench_cols': bench_cols}


def cmd_cache(args):
    meta = json.load(open(RAW / 'features.json'))
    features = meta['feature_sets'][args.features]
    targets = ['target'] + [t for t in meta['targets'] if t != 'target']
    out = cache_dir(args.features)
    manifest = {'version': VERSION, 'featureset': args.features, 'features': features,
                'targets': targets, 'bmc_benchmark': BMC_BENCHMARK, 'splits': {}}
    t0 = time.time()
    for split in ('train', 'validation'):
        log(f'building {split}')
        cols = None
        if split == 'validation' and 'train' in manifest['splits']:
            cols = manifest['splits']['train']['bench_cols']
        info = build_split(split, features, targets, out / split, cols)
        manifest['splits'][split] = info
        log(f'{split}: {info["rows"]} rows, eras {info["era_min"]}-{info["era_max"]} '
            f'({info["n_eras"]}), dropped {info["dropped_rows"]}')
    manifest['build_seconds'] = round(time.time() - t0)
    json.dump(manifest, open(out / 'manifest.json', 'w'), indent=1)
    size = sum(p.stat().st_size for p in out.rglob('*.npy'))
    log(f'cache at {out}: {size / 1e9:.2f} GB, {manifest["build_seconds"]}s')


# ---------------------------------------------------------------------------- scoring

def numerai_corr_fast(pred, target):
    """numerai_tools.scoring.numerai_corr for one era, in numpy. Checked against the
    official implementation by `baseline`."""
    from scipy.stats import norm, rankdata
    ranked = (rankdata(pred, method='average') - 0.5) / len(pred)
    g = norm.ppf(ranked)
    p = np.sign(g) * np.abs(g) ** 1.5
    t = target - target.mean()
    t = np.sign(t) * np.abs(t) ** 1.5
    return float(np.corrcoef(p, t)[0, 1])


def per_era_scores(pred, target, bench, eras):
    """Official per-era CORR and BMC via numerai_tools, plus the fast CORR for parity."""
    import pandas as pd
    from numerai_tools.scoring import correlation_contribution, numerai_corr
    corr, bmc, fast = {}, {}, {}
    for era in np.unique(eras):
        m = (eras == era) & ~np.isnan(target)
        if m.sum() < 100:
            continue
        p = pd.DataFrame({'prediction': pred[m]})
        # numerai_tools indexes the result frame by the Series' name, so it must have one.
        t = pd.Series(target[m].astype(np.float64), name='target')
        corr[int(era)] = float(numerai_corr(p, t)['prediction'])
        fast[int(era)] = numerai_corr_fast(pred[m], target[m].astype(np.float64))
        b = bench[m]
        if not np.isnan(b).any():
            bmc[int(era)] = float(correlation_contribution(
                p, pd.Series(b, name='benchmark'), t)['prediction'])
    return corr, bmc, fast


def summarize(series):
    v = np.array(list(series.values()))
    if not len(v):
        return {}
    cum = np.cumsum(v)
    return {'eras': len(v), 'mean': float(v.mean()), 'std': float(v.std()),
            'sharpe': float(v.mean() / v.std()) if v.std() else 0.0,
            'max_dd': float((np.maximum.accumulate(cum) - cum).max())}


# --------------------------------------------------------------------------- baseline

def cmd_baseline(args):
    import lightgbm as lgb
    out = cache_dir(args.features)
    manifest = json.load(open(out / 'manifest.json'))
    t_idx = manifest['targets'].index(args.target)
    b_idx = manifest['splits']['train']['bench_cols'].index(BMC_BENCHMARK)

    tr = out / 'train'
    E = np.load(tr / 'era.npy', mmap_mode='r')
    eras = np.unique(E)
    keep_eras = eras[::args.every]
    rows = np.flatnonzero(np.isin(E, keep_eras))
    X = np.load(tr / 'X.npy', mmap_mode='r')[rows]
    y = np.load(tr / 'targets.npy', mmap_mode='r')[rows, t_idx].astype(np.float32)
    ok = ~np.isnan(y)
    X, y = X[ok], y[ok]
    log(f'train: {len(y)} rows from {len(keep_eras)} eras (every {args.every}), '
        f'{X.shape[1]} features')

    params = dict(n_estimators=args.trees, learning_rate=0.01, max_depth=5, num_leaves=31,
                  colsample_bytree=0.1, n_jobs=args.jobs, verbose=-1)
    t0 = time.time()
    model = lgb.LGBMRegressor(**params)
    model.fit(X, y)
    fit_s = time.time() - t0
    log(f'fit {fit_s:.0f}s')
    del X, y

    va = out / 'validation'
    VE = np.load(va / 'era.npy', mmap_mode='r')
    VX = np.load(va / 'X.npy', mmap_mode='r')
    last_train = int(eras.max())
    start = last_train + args.embargo + 1
    vrows = np.flatnonzero(VE >= start)
    t0 = time.time()
    pred = np.empty(len(vrows), dtype=np.float32)
    for i in range(0, len(vrows), 200_000):
        pred[i:i + 200_000] = model.predict(VX[vrows[i:i + 200_000]])
    pred_s = time.time() - t0
    # Always scored on the payout target, whatever the model was trained on.
    VT = np.load(va / 'targets.npy', mmap_mode='r')[vrows, 0].astype(np.float64)
    VB = np.load(va / 'bench.npy', mmap_mode='r')[vrows, b_idx].astype(np.float64)
    veras = np.asarray(VE[vrows])
    log(f'predicted {len(vrows)} validation rows (eras {start}+) in {pred_s:.0f}s')
    # Saved before scoring: a fit is minutes, and a scoring bug must not cost one.
    np.savez(args.out, pred=pred, eras=veras, target=VT, bench=VB)
    run = {'params': params, 'every': args.every, 'target': args.target,
           'fit_seconds': round(fit_s), 'predict_seconds': round(pred_s),
           'peak_rss_gb': round(peak_rss_gb(), 2), 'valid_first_era': start}
    json.dump(run, open(str(args.out) + '.run.json', 'w'), indent=1)
    score_preds(args.out)


def score_preds(path):
    d = np.load(path)
    t0 = time.time()
    corr, bmc, fast = per_era_scores(d['pred'], d['target'], d['bench'], d['eras'])
    result = {'score_seconds': round(time.time() - t0),
              'corr': summarize(corr), 'bmc': summarize(bmc),
              'fast_corr_max_abs_diff': max(abs(corr[e] - fast[e]) for e in corr)}
    run_path = Path(str(path) + '.run.json')
    if run_path.exists():
        result = {**json.load(open(run_path)), **result}
    print(json.dumps(result, indent=1))
    np.savez(str(path).replace('.npz', '') + '.scores.npz',
             corr=np.array([[e, corr[e]] for e in sorted(corr)]),
             bmc=np.array([[e, bmc[e]] for e in sorted(bmc)]))
    json.dump(result, open(str(path) + '.json', 'w'), indent=1)
    log(f'wrote scores for {path}')


def cmd_score(args):
    score_preds(args.preds)


# ------------------------------------------------------------------------------ noise

def cmd_noise(args):
    d = np.load(args.preds)
    for name in ('corr', 'bmc'):
        series = d[name]
        if not len(series):
            continue
        v = series[:, 1]
        n = len(v)
        ac = [float(np.corrcoef(v[:-k], v[k:])[0, 1]) for k in range(1, 14)]
        # Effective sample size under the measured autocorrelation (Bartlett-style,
        # truncated at lag 13 where the 60-day target stops overlapping).
        n_eff = n / (1 + 2 * sum(max(a, 0.0) * (1 - k / n) for k, a in enumerate(ac, 1)))
        se = v.std() / np.sqrt(n_eff)
        print(f'{name}: {n} eras, mean {v.mean():+.4f}, std {v.std():.4f}, '
              f'n_eff {n_eff:.0f}, SE(mean) {se:.4f}')
        print(f'  autocorr lag1..13: {" ".join(f"{a:+.2f}" for a in ac)}')
        # Eras needed to resolve a 0.002 difference at 2 SE, if the window were sized
        # to it, scaling n_eff with n.
        need = (2 * v.std() / 0.002) ** 2 * (n / n_eff)
        print(f'  eras to resolve +/-0.002 at 2 SE: ~{need:.0f}')


# ------------------------------------------------- offline variants and paired noise

def _rank_per_era(pred, eras):
    from scipy.stats import rankdata
    out = np.empty_like(pred, dtype=np.float64)
    for era in np.unique(eras):
        m = eras == era
        out[m] = (rankdata(pred[m]) - 0.5) / m.sum()
    return out


def cmd_combine(args):
    """Per-era rank average of several prediction files over the same rows."""
    ds = [np.load(p) for p in args.inputs]
    eras = ds[0]['eras']
    for d in ds[1:]:
        assert np.array_equal(d['eras'], eras), 'prediction files cover different rows'
    pred = np.mean([_rank_per_era(d['pred'], eras) for d in ds], axis=0)
    np.savez(args.out, pred=pred.astype(np.float32), eras=eras, target=ds[0]['target'],
             bench=ds[0]['bench'])
    json.dump({'combine': [str(p) for p in args.inputs]},
              open(str(args.out) + '.run.json', 'w'))
    score_preds(args.out)


def cmd_neutralize(args):
    """Neutralize a prediction file per era against every cached feature, at a
    proportion -- the feature_neutralization notebook's linear blend."""
    d = np.load(args.preds)
    out = cache_dir(args.features)
    VE = np.load(out / 'validation' / 'era.npy', mmap_mode='r')
    VX = np.load(out / 'validation' / 'X.npy', mmap_mode='r')
    eras = d['eras']
    rows = np.flatnonzero(VE >= eras.min())
    assert np.array_equal(np.asarray(VE[rows]), eras), 'rows do not line up with the cache'
    pred = d['pred'].astype(np.float64)
    neut = np.empty_like(pred)
    t0 = time.time()
    for era in np.unique(eras):
        m = np.flatnonzero(eras == era)
        x = np.asarray(VX[rows[m]], dtype=np.float64)
        x = np.hstack([x - x.mean(0), np.ones((len(m), 1))])
        p = _rank_per_era(pred[m], np.zeros(len(m)))
        p = p - p.mean()
        beta, *_ = np.linalg.lstsq(x, p, rcond=None)
        r = p - args.proportion * (x @ beta)
        neut[m] = r / r.std()
    log(f'neutralized {len(np.unique(eras))} eras at {args.proportion} in {time.time() - t0:.0f}s')
    np.savez(args.out, pred=neut.astype(np.float32), eras=eras, target=d['target'],
             bench=d['bench'])
    json.dump({'neutralize': str(args.preds), 'proportion': args.proportion},
              open(str(args.out) + '.run.json', 'w'))
    score_preds(args.out)


def _paired(a, b):
    ea, va = a[:, 0], a[:, 1]
    eb, vb = b[:, 0], b[:, 1]
    common = np.intersect1d(ea, eb)
    diff = va[np.isin(ea, common)] - vb[np.isin(eb, common)]
    n = len(diff)
    ac = [float(np.corrcoef(diff[:-k], diff[k:])[0, 1]) for k in range(1, 14)]
    n_eff = n / (1 + 2 * sum(max(x, 0.0) * (1 - k / n) for k, x in enumerate(ac, 1)))
    se = diff.std() / np.sqrt(n_eff)
    return diff, n, n_eff, se, ac


def cmd_compare(args):
    """Paired per-era difference A - B: the noise that matters for RANKING two genomes
    on the same eras, which shared regime moves mostly cancel out of."""
    a, b = np.load(args.a), np.load(args.b)
    for name in ('corr', 'bmc'):
        diff, n, n_eff, se, ac = _paired(a[name], b[name])
        print(f'{name}: A-B over {n} eras: mean {diff.mean():+.5f}, std {diff.std():.5f}, '
              f'lag1 ac {ac[0]:+.2f}, n_eff {n_eff:.0f}, SE {se:.5f}, '
              f't {diff.mean() / se:+.1f}')
        for lo, hi in ((0, 800), (801, 1000), (1001, 9999)):
            m = (a[name][np.isin(a[name][:, 0], b[name][:, 0]), 0] >= lo)
            m &= (a[name][np.isin(a[name][:, 0], b[name][:, 0]), 0] <= hi)
            print(f'    eras {lo}-{hi}: mean diff {diff[m].mean():+.5f}')


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    c = sub.add_parser('cache')
    c.add_argument('--features', default='medium')
    b = sub.add_parser('baseline')
    b.add_argument('--features', default='medium')
    b.add_argument('--target', default='target')
    b.add_argument('--every', type=int, default=4)
    b.add_argument('--trees', type=int, default=2000)
    b.add_argument('--jobs', type=int, default=8)
    b.add_argument('--embargo', type=int, default=13)
    b.add_argument('--out', type=Path, default=DATA_DIR / 'phase0_baseline.npz')
    c2 = sub.add_parser('combine')
    c2.add_argument('out', type=Path)
    c2.add_argument('inputs', type=Path, nargs='+')
    nz = sub.add_parser('neutralize')
    nz.add_argument('preds', type=Path)
    nz.add_argument('out', type=Path)
    nz.add_argument('--proportion', type=float, default=0.5)
    nz.add_argument('--features', default='medium')
    cp = sub.add_parser('compare')
    cp.add_argument('a', type=Path)
    cp.add_argument('b', type=Path)
    s = sub.add_parser('score')
    s.add_argument('preds', type=Path)
    n = sub.add_parser('noise')
    n.add_argument('preds', type=Path)
    args = ap.parse_args()
    {'cache': cmd_cache, 'baseline': cmd_baseline, 'score': cmd_score,
     'noise': cmd_noise, 'combine': cmd_combine, 'neutralize': cmd_neutralize,
     'compare': cmd_compare}[args.cmd](args)


if __name__ == '__main__':
    main()
