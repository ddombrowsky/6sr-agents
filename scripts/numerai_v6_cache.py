#!/usr/bin/env python3
"""Build the numerai domain's data cache from Numerai Classic v6.0 ("Unity").

v6.0 replaced v5.x on 2026-10-16 (v5.x training/validation downloads retired; v5.x live
data ends 2026-11-06). Its rows are keyed by (numerai_ticker, date), not (id, era), and it
ships one benchmark model and no meta-model file. This script writes the SAME cache layout
tools/numerai_engine.py has always read, so the engine's split/score/child code is
unchanged:

    cache/v6.0_<featureset>/<split>/   split in (train, validation)
        X.npy        int8   (n, n_features)   feature bins 0..4 (missing = 2)
        targets.npy  float16 (n, n_targets)   'target' first; NaN where unresolved
        era.npy      int16  (n,)              weekly era number, see below
        bench.npy    float32 (n, n_bench)     benchmark predictions, NaN if absent
        meta.npy     float32 (n,)             all NaN: v6.0 publishes no meta model
    cache/v6.0_<featureset>/manifest.json

ERA NUMBERS: v6.0 has no era column. A row's era is 1 + whole weeks between its date and
ERA_ORIGIN (2003-01-03, the first training date; every v6.0 date is a Friday), so train
dates map to eras 1..835 and validation continues from 836 with no gaps. The manifest
keeps the era -> date table, so a live round's date can be placed on the same axis.

Only text features are dropped (v6.0 medium has one, feature_country); the int8 cache
cannot hold them. The manifest lists what was dropped. Validation's `test` rows (no
targets, ever) are dropped as v5.3's were.

Run inside the container after downloading the raw files:

    NUMERAI_DATA_DIR=/opt/numerai_data_v6 /opt/agents/venv/bin/python \
        /opt/numerai_v6_cache.py [--features medium]
"""
import argparse
import datetime as dt
import json
import os
import resource
import time
from pathlib import Path

import numpy as np

DATA_DIR = Path(os.environ.get('NUMERAI_DATA_DIR', '/opt/numerai_data'))
VERSION = 'v6.0'
RAW = DATA_DIR / 'raw' / VERSION
ERA_ORIGIN = dt.date(2003, 1, 3)


def log(msg):
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024 / 1024
    print(f'[{time.strftime("%H:%M:%S")}] {msg} (peak rss {rss:.2f} GB)', flush=True)


def era_of(dates):
    """Weekly era numbers for an array of 'YYYY-MM-DD' strings (or dates)."""
    d = np.asarray(dates, dtype='datetime64[D]')
    days = (d - np.datetime64(ERA_ORIGIN.isoformat(), 'D')).astype(np.int64)
    if (days % 7).any():
        raise ValueError('a v6.0 date is not on the weekly grid from ERA_ORIGIN')
    return (days // 7 + 1).astype(np.int16)


def _keys(tickers, dates):
    return (np.asarray(tickers, dtype=object).astype(str) + '|'
            + np.asarray(dates, dtype=object).astype(str))


def _benchmark_lookup(split):
    import pandas as pd
    df = pd.read_parquet(RAW / f'{split}_benchmark_models.parquet')
    cols = [c for c in df.columns if c not in ('numerai_ticker', 'date', 'era',
                                                'data_type')]
    out = df[cols].astype('float32')
    out.index = _keys(df['numerai_ticker'], df['date'])
    if not out.index.is_unique:
        out = out[~out.index.duplicated(keep='last')]
    return out


def build_split(split, features, targets, out, bench_cols_wanted=None):
    import pyarrow.parquet as pq
    pf = pq.ParquetFile(RAW / f'{split}.parquet')
    has_type = 'data_type' in set(pf.schema_arrow.names)
    cols = ['numerai_ticker', 'date'] + (['data_type'] if has_type else []) + features + targets
    upper = pf.metadata.num_rows
    out.mkdir(parents=True, exist_ok=True)

    bench = _benchmark_lookup(split)
    bench_cols = list(bench.columns) if bench_cols_wanted is None else bench_cols_wanted

    X = np.lib.format.open_memmap(out / 'X.npy', 'w+', np.int8, (upper, len(features)))
    T = np.lib.format.open_memmap(out / 'targets.npy', 'w+', np.float16, (upper, len(targets)))
    E = np.lib.format.open_memmap(out / 'era.npy', 'w+', np.int16, (upper,))
    B = np.lib.format.open_memmap(out / 'bench.npy', 'w+', np.float32, (upper, len(bench_cols)))
    M = np.lib.format.open_memmap(out / 'meta.npy', 'w+', np.float32, (upper,))

    n = dropped = 0
    dates_seen = set()
    for batch in pf.iter_batches(batch_size=50_000, columns=cols):
        df = batch.to_pandas()
        if has_type:
            keep = (df['data_type'] == split).to_numpy()
            dropped += int((~keep).sum())
            df = df[keep]
        k = len(df)
        if not k:
            continue
        X[n:n + k] = df[features].to_numpy(dtype=np.int8, na_value=2)
        T[n:n + k] = df[targets].to_numpy(dtype=np.float16, na_value=np.nan)
        dates = df['date'].astype(str).to_numpy()
        E[n:n + k] = era_of(dates)
        dates_seen.update(np.unique(dates).tolist())
        B[n:n + k] = bench.reindex(_keys(df['numerai_ticker'], dates))[bench_cols].to_numpy(
            dtype=np.float32)
        M[n:n + k] = np.nan
        n += k
        if n % 500_000 < k:
            log(f'  {split}: {n} rows')
    for arr in (X, T, E, B, M):
        arr.flush()
    del X, T, E, B, M
    for name in ('X', 'targets', 'era', 'bench', 'meta'):
        path = out / f'{name}.npy'
        arr = np.load(path, mmap_mode='r')
        if arr.shape[0] != n:
            np.save(out / f'{name}.tmp.npy', arr[:n])
            del arr
            os.replace(out / f'{name}.tmp.npy', path)
    eras = np.load(out / 'era.npy', mmap_mode='r')
    tcol = np.load(out / 'targets.npy', mmap_mode='r')[:, 0]
    resolved = np.unique(np.asarray(eras)[~np.isnan(np.asarray(tcol, dtype=np.float32))])
    bench_ok = np.isfinite(np.load(out / 'bench.npy', mmap_mode='r')).all(axis=1)
    return {'rows': n, 'dropped_rows': dropped, 'era_min': int(eras.min()),
            'era_max': int(eras.max()), 'n_eras': int(len(np.unique(eras))),
            'resolved_era_max': int(resolved.max()) if len(resolved) else None,
            'bench_coverage': round(float(bench_ok.mean()), 4),
            'bench_cols': bench_cols,
            'dates': {str(int(era_of([d])[0])): d for d in sorted(dates_seen)}}


def cmd_cache(args):
    import pyarrow.parquet as pq
    meta = json.load(open(RAW / 'features.json'))
    schema = pq.ParquetFile(RAW / 'train.parquet').schema_arrow
    types = dict(zip(schema.names, (str(t) for t in schema.types)))
    wanted = meta['feature_sets'][args.features]
    features = [f for f in wanted if types.get(f) == 'int8']
    dropped_features = [f for f in wanted if f not in features]
    targets = ['target'] + [t for t in meta['targets'] if t != 'target']
    out = DATA_DIR / 'cache' / f'{VERSION}_{args.features}'
    manifest = {'version': VERSION, 'featureset': args.features, 'features': features,
                'dropped_features': dropped_features, 'targets': targets,
                'era_origin': ERA_ORIGIN.isoformat(), 'splits': {}}
    t0 = time.time()
    for split in ('train', 'validation'):
        log(f'building {split}')
        cols = manifest['splits']['train']['bench_cols'] if split == 'validation' else None
        info = build_split(split, features, targets, out / split, cols)
        manifest['splits'][split] = info
        log(f'{split}: {info["rows"]} rows, eras {info["era_min"]}-{info["era_max"]} '
            f'({info["n_eras"]}, resolved to {info["resolved_era_max"]}), dropped '
            f'{info["dropped_rows"]}, bench coverage {info["bench_coverage"]}')
    manifest['bmc_benchmark'] = manifest['splits']['train']['bench_cols'][0]
    manifest['build_seconds'] = round(time.time() - t0)
    json.dump(manifest, open(out / 'manifest.json', 'w'), indent=1)
    size = sum(p.stat().st_size for p in out.rglob('*.npy'))
    log(f'cache at {out}: {size / 1e9:.2f} GB, {manifest["build_seconds"]}s; '
        f'{len(features)} features ({len(dropped_features)} text dropped: '
        f'{dropped_features}), {len(targets)} targets')


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd', nargs='?', default='cache', choices=['cache'])
    ap.add_argument('--features', default='medium')
    cmd_cache(ap.parse_args())
