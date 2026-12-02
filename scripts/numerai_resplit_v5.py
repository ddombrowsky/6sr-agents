#!/usr/bin/env python3
"""Carry SPLIT_VERSION 4 full results into SPLIT_VERSION 5 without re-running anything.

v5 changes only which already-scored eras count as SELECT and which as HOLDOUT (training
eras and the metric are unchanged), so each v4 genome's per-era CORR/BMC rows -- SELECT
919-1125 in <h>.full.json, HOLDOUT 1139-1231 in <h>.full.holdout.json -- are pooled and
re-partitioned by numerai_engine's v5 SPLITS. Eras in neither v5 part (1171-1183, the new
embargo) are dropped. Non-ok results are carried as they are; smoke results (unchanged
split) and reference.json are copied. Quick results are NOT carried: v5's quick split
gained eras, so they are re-run on demand. Never overwrites a v5 file.
Run with the engine's venv: /opt/agents/venv/bin/python /opt/numerai_resplit_v5.py [--dry-run]
"""
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, '/opt/tools')
import numpy as np                      # noqa: E402
import numerai_engine as eng            # noqa: E402

assert eng.SPLIT_VERSION == 5, eng.SPLIT_VERSION
SRC = eng.DATA_DIR / 'results_v4'
DST = eng.RESULTS_DIR
DRY = '--dry-run' in sys.argv


def write(path, obj):
    if path.exists():
        print(f'  exists, left alone: {path.name}')
        return
    if not DRY:
        eng._write_json(path, obj)


def block(rows, eras):
    keep = [(e, c, b) for e, c, b in rows if e in eras]
    keep.sort()
    out = {'eras': [e for e, _, _ in keep], 'corr': [c for _, c, _ in keep],
           'bmc': [b for _, _, b in keep]}
    out['mean_corr'] = float(np.mean(out['corr'])) if keep else None
    out['mean_bmc'] = float(np.mean(out['bmc'])) if keep else None
    return out


def main():
    _, parts = eng._split_eras('full')
    sel, hold = set(int(e) for e in parts['select']), set(int(e) for e in parts['holdout'])
    if not DRY:
        DST.mkdir(parents=True, exist_ok=True)
    n = {'resplit': 0, 'carried_non_ok': 0, 'skipped': 0, 'smoke': 0}
    for p in sorted(SRC.glob('*.full.json')):
        res = json.loads(p.read_text())
        h = res['hash']
        if res.get('status') != 'ok':
            write(DST / p.name, {**res, 'carried_from': 'results_v4'})
            n['carried_non_ok'] += 1
            continue
        hp = SRC / f'{h}.full.holdout.json'
        if not hp.exists() or 'mmc' in res:
            print(f'  {h}: no v4 HOLDOUT file (or MMC rows) -- left for a re-run')
            n['skipped'] += 1
            continue
        ho = json.loads(hp.read_text())
        rows = (list(zip(res['eras'], res['corr'], res['bmc']))
                + list(zip(ho['eras'], ho['corr'], ho['bmc'])))
        s, hb = block(rows, sel), block(rows, hold)
        assert len(s['eras']) == len(sel) and len(hb['eras']) == len(hold), (h, len(s['eras']), len(hb['eras']))
        new = {k: v for k, v in res.items()
               if k not in ('eras', 'corr', 'bmc', 'mean_corr', 'mean_bmc')}
        new.update(s)
        new['resplit_from'] = 'results_v4'
        if (new['mean_corr'] or 0) > eng.PLAUSIBLE_CORR_CEILING:
            new['status'] = 'implausible'
            new['reason'] = f'mean SELECT CORR {new["mean_corr"]:.4f} above the ceiling'
        write(DST / p.name, new)
        write(DST / hp.name, {'hash': h, **hb, 'resplit_from': 'results_v4'})
        n['resplit'] += 1
    for p in sorted(SRC.glob('*.smoke.json')):
        if not (DST / p.name).exists():
            if not DRY:
                shutil.copy2(p, DST / p.name)
            n['smoke'] += 1
    ref = SRC / 'reference.json'
    if ref.exists() and not (DST / 'reference.json').exists():
        r = json.loads(ref.read_text())
        write(DST / 'reference.json', {**r, 'carried_from': str(SRC)})
    print(('DRY RUN: ' if DRY else '') + json.dumps(n))


if __name__ == '__main__':
    main()
