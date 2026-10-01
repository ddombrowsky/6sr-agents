#!/usr/bin/env python3
"""Numerai template genome: the example LightGBM model, as fit() and predict().

## This file IS the strategy

Everything that makes one numerai strategy different from another belongs here (and in
config.json): preprocessing, feature selection within what you are given, the learner,
target choice, ensembling, neutralization. main.py only queues this genome for
evaluation; it never trains or scores anything.

## Who calls it -- and who does not

The evaluator (/opt/tools/numerai_engine.py, NUMERAI.md Phase 1) imports this module in
a subprocess and calls:

    model = fit(X, y, eras, config)        # TRAIN eras only
    preds = predict(model, X, eras, config) # held-out eras, features only

The evaluator chooses every row. fit() never sees a held-out era, and predict() never
sees a target. The score is computed by the evaluator from what predict() returns, so
there is no number in this file or in state.json that the score reads.

  X      numpy array (n_rows, n_features), int8 bins 0..4 (2 = missing)
  y      numpy array (n_rows,), float target bins 0, .25, .5, .75, 1
  eras   numpy array (n_rows,), int era number per row (weekly)

predict() must return one float per row; only the per-era ORDER matters (scoring ranks
within each era).

## Structure

Same rule as the other templates: the module top level holds only imports, assignments,
function/class definitions, the docstring and the `__main__` guard, so the evaluator can
import it without side effects. Heavy imports go inside the functions that use them.
"""


def fit(X, y, eras, config):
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


def predict(model, X, eras, config):
    """One float per row of X."""
    return model.predict(X)
