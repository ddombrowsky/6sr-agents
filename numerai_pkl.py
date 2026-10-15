#!/usr/bin/env python3
"""Wrap a genome's prefit live model as the cloudpickled `predict(live_features)` that
Numerai's model upload runs (numerai-predict's py3.12 image). Run by numerai_pkl.sh, in
its Python 3.12 venv pinned to that image's versions -- not in the container, whose
interpreter is 3.14 and would write bytecode 3.12 cannot load.

    numerai_pkl.py pack   <work> <out.pkl>     build the pickle from <work>/
    numerai_pkl.py verify <work> <out.pkl>     load it as numerai-predict would and check it

<work> is what numerai_pkl.sh exported from the container: genome/ (the snapshot's *.py
and config.json), model.pkl (the live model the daemon submits with), meta.json, and
optionally live.parquet + ref.npy (a round's live features and the daemon's own
predictions for this genome on them).
"""
import json
import sys
from pathlib import Path


def make_predict(fitted, genome_predict, cfg_json, features, live_era):
    """The function Numerai calls. One argument, so numerai-predict does not download the
    benchmark models file it would pass as a second. Same feature handling as
    numerai_engine._live_features and the same ranking as _submission_frame."""
    def predict(live_features):
        import json as _json
        import numpy as np
        import pandas as pd
        from scipy.stats import rankdata
        X = live_features[features].to_numpy(dtype=np.int8, na_value=2)
        eras = np.full(len(X), live_era, dtype=np.int16)
        p = np.asarray(genome_predict(fitted, X, eras, _json.loads(cfg_json)),
                       dtype=np.float64).reshape(-1)
        if p.shape[0] != len(X) or not np.isfinite(p).all() or np.std(p) == 0:
            raise ValueError('predictions are the wrong length, non-finite or constant')
        ranked = (rankdata(p, method='ordinal') - 0.5) / len(p)
        return pd.DataFrame({'prediction': ranked}, index=live_features.index)
    return predict


def pack(work, out):
    import importlib
    import pickle
    import cloudpickle
    genome = work / 'genome'
    meta = json.loads((work / 'meta.json').read_text())
    # The genome's own modules, imported under the names the live model was pickled
    # against, then registered by value: Numerai's container has no `model` module.
    sys.path.insert(0, str(genome))
    for p in sorted(genome.glob('*.py')):
        if p.name != 'main.py':
            cloudpickle.register_pickle_by_value(importlib.import_module(p.stem))
    fitted = pickle.loads((work / 'model.pkl').read_bytes())
    cfg = json.loads((genome / 'config.json').read_text())
    fn = make_predict(fitted, sys.modules['model'].predict, json.dumps(cfg),
                      list(meta['features']), int(meta['live_era']))
    out.write_bytes(cloudpickle.dumps(fn))
    print(f'wrote {out} ({out.stat().st_size / 1e6:.1f} MB)')


def verify(work, out):
    """What numerai-predict does with the file, run with -I from an empty directory so
    nothing from the genome or this repo is importable; then, if the daemon predicted a
    round with this genome, the same round through the pickle must rank identically."""
    import inspect
    import warnings
    import numpy as np
    import pandas as pd
    warnings.simplefilter('ignore', FutureWarning)   # sklearn 1.6 renames, harmless
    model = pd.read_pickle(out)
    n_args = len(inspect.signature(model).parameters)
    if n_args != 1:
        sys.exit(f'FAIL: pickled function takes {n_args} arguments')
    live = work / 'live.parquet'
    if not live.exists():
        print('loaded OK; no live.parquet exported, predictions not checked')
        return
    df = pd.read_parquet(live)
    pred = model(df)
    if type(pred) is not pd.DataFrame or len(pred) != len(df):
        sys.exit(f'FAIL: returned {type(pred).__name__} of {len(pred)} rows for {len(df)}')
    if pred.isna().any().any() or not pred.iloc[:, 0].between(0, 1).all():
        sys.exit('FAIL: NaN or out-of-range predictions')
    if not pred.index.equals(df.index):
        sys.exit('FAIL: prediction index is not the live ids')
    print(f'predicted {len(pred)} rows of {live.name}')
    ref = work / 'ref.npy'
    if not ref.exists():
        print('no daemon predictions for this genome on that round; not compared')
        return
    from scipy.stats import spearmanr
    rho = spearmanr(pred['prediction'].to_numpy(), np.load(ref)).statistic
    print(f'rank correlation with the daemon\'s live predictions: {rho:.6f}')
    if not rho > 0.9999:
        sys.exit('FAIL: the pickle does not reproduce what the daemon submits')


if __name__ == '__main__':
    if sys.version_info[:2] != (3, 12):
        sys.exit(f'needs Python 3.12, this is {sys.version.split()[0]}')
    cmd, work, out = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
    {'pack': pack, 'verify': verify}[cmd](work.resolve(), out.resolve())
