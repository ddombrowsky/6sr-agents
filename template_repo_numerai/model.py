#!/usr/bin/env python3
"""Numerai template genome: Numerai's example LightGBM model, plus optional feature
neutralization, as fit() and predict().

## This file IS the strategy

Everything that makes one numerai strategy different from another belongs here (and in
config.json, and in any other *.py file you add beside it -- every *.py except main.py is
part of the genome): preprocessing, which features to use, the learner, the training
target, ensembling, neutralization. main.py only queues this genome for evaluation; it
never trains or scores anything.

## Who calls it -- and who does not

/opt/tools/numerai_engine.py imports this module in a separate process, under an
unprivileged user, and calls:

    model = fit(X, y, eras, config, data=data)   # training eras only
    preds = predict(model, X, eras, config)      # held-out eras, features only

The engine chooses every row. fit() never sees a held-out era and predict() never sees a
target; the held-out targets file is not even readable from that process. The score is
computed by the engine from what predict() returns.

  X      numpy int8 (n_rows, 1017): Numerai v6.0's `all` feature set (its 22 float
         `signals` factors and text feature_country excluded), bins 0..4 (2 = missing)
  y      numpy float32 (n_rows,): the target named by config["target"] (default
         "target" = target_jupiter_60, the 60-day payout target), bins 0, .25, .5,
         .75, 1; rows where it is unresolved are already dropped
  eras   numpy int16 (n_rows,): era number per row (one per weekly date)
  data   {"feature_names": [...1017], "target_names": [...24],
          "train_target": fn(name) -> float32 array of that target for these same rows,
          NaN where unresolved,   -- for target ensembles
          "bench_names": ["lgbm_jupiter_60"],
          "train_bench": fn(name) -> that benchmark's predictions for these same rows,
          NaN where absent (training rows only; predict() never gets them)}

predict() must return one float per row of X. Only the ORDER within each era matters.

## Budget

Every genome gets the same budget: training on every 7th of eras 1-905 (~700k rows),
predicting ~2.0M held-out rows, 8 CPU threads, 3600 seconds wall clock for the
whole thing, ~10 GB RAM. The default model takes ~7.5 minutes. Over budget is a failed
evaluation. Do not set n_jobs/num_threads: the engine sets the thread count.

## Structure

The module top level holds only imports, assignments, function/class definitions, the
docstring and the `__main__` guard. Heavy imports go inside the functions that use them.
"""
import numpy as np


def fit(X, y, eras, config, data=None):
    """Train on the rows given. The default is Numerai's example model."""
    import lightgbm as lgb

    params = dict(config.get('lgbm', {}))
    params.setdefault('n_estimators', 2000)
    params.setdefault('learning_rate', 0.01)
    params.setdefault('max_depth', 5)
    params.setdefault('num_leaves', 31)
    params.setdefault('colsample_bytree', 0.1)
    params.setdefault('verbose', -1)
    model = lgb.LGBMRegressor(**params)
    model.fit(X, y)
    return model


def neutralize(pred, X, eras, proportion):
    """Remove `proportion` of each era's linear exposure to the features.

    Per era: rank the predictions, regress them on the (centered) features by least
    squares, subtract `proportion` of the fitted part, rescale. Phase 0 measured 0.5
    against all the features as a real BMC gain at a small CORR cost. Normal equations
    with a tiny ridge, not lstsq: ~10x faster for the same answer here.
    """
    from scipy.stats import rankdata
    out = np.empty(len(pred), dtype=np.float64)
    for era in np.unique(eras):
        m = np.flatnonzero(eras == era)
        p = (rankdata(pred[m]) - 0.5) / len(m)
        p = p - p.mean()
        x = X[m].astype(np.float32)
        x -= x.mean(axis=0)
        xtx = x.T @ x
        xtx[np.diag_indices_from(xtx)] += 1e-3
        beta = np.linalg.solve(xtx, x.T @ p.astype(np.float32))
        r = p - proportion * (x @ beta)
        sd = r.std()
        out[m] = r / sd if sd > 0 else r
    return out


def predict(model, X, eras, config):
    """One float per row of X."""
    pred = model.predict(X)
    proportion = float(config.get('neutralize', 0.0) or 0.0)
    if proportion > 0:
        pred = neutralize(pred, X, eras, proportion)
    return pred
