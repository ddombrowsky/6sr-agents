#!/home/davek/.venvs/aqua-ml/bin/python
"""Fit in/out models to SELECT, test the chosen one once on HOLDOUT (AQUA_LP.md, "In/out model").

    train.py [--holdout-h 72] [--embargo-h 12] [--folds 3]

Reads out/table.jsonl and out/trips.npz (dataset.py). Rows are decision steps (15 min by
default); --holdout-h and --embargo-h are in hours. The split is by time:

    SELECT ........ | embargo | HOLDOUT (the last --holdout-h hours)

The embargo is the feature window, so no SELECT row's 12h of inputs overlaps HOLDOUT.

**Labels are the perfect schedule; scores are AQUA.** A model learns to predict the
oracle's TRUE/FALSE from the 12h features, but it is ranked by the AQUA its decisions
would have made: the value of each fixed-range trip they make (dataset.py, G), never by
accuracy.

**Choosing on SELECT.** Walk-forward: SELECT is cut into folds+1 blocks; each fold trains
on every block before it (less an embargo) and is scored on the next. The candidate with
the most walk-forward AQUA is chosen, refit on all of SELECT, and only then run on
HOLDOUT. It **passes** if it beats both always-in and always-out there. Because the
oracle labels use the future, the walk-forward is the only honest estimate SELECT gives.

Writes out/model.json (the chosen model, SELECT-trained, with its scores) and
out/train_report.txt. With nine days of data, the HOLDOUT is about three days. This is
the machinery running, not evidence.
"""
import argparse
import io
import json
import math
import os
import sys
import time
from contextlib import redirect_stdout

import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.tree import DecisionTreeClassifier

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import dataset                  # noqa: E402
import features as F            # noqa: E402
import model as M               # noqa: E402

OUT = dataset.OUT


FEATURE_SETS = {"market": F.NAMES, "all": F.NAMES + F.STATE_NAMES}


def candidates():
    for feats in ("all", "market"):
        for band in (0.0, 0.15):
            for weighted in (False, True):
                for c in (0.03, 0.3, 3.0):
                    yield {"kind": "logit", "C": c, "weighted": weighted, "band": band,
                           "feats": feats}
                for depth in (1, 2, 3):
                    yield {"kind": "tree", "depth": depth, "weighted": weighted,
                           "band": band, "feats": feats}
    # Untrained references. Momentum both ways on the last 1h and 3h; and re-centring:
    # always enter, and step out once the price has been outside the range k hours.
    for feat in ("ret_1h", "ret_3h"):
        for op in ("<", ">"):
            yield {"kind": "rule", "rule": {"feature": feat, "op": op, "value": 0.0}}
    for k in (1, 2, 4):
        yield {"kind": "recentre", "after": k}


def fit(spec, rows):
    """A model.json dict fitted to every decision state in the contiguous slice `rows`,
    each labelled with the best action from it (dataset.policy_samples). Two heads with
    the same hyperparameters: `enter`, on the out-states (market features only, since
    an out-state has no range), and `stay`, on the in-states. Every hour weighs the same
    in `stay`: its in-state samples share a weight of 1. `weighted` multiplies by
    |advantage| + 1, so costly mistakes count more."""
    if spec["kind"] == "rule":
        return {"kind": "rule", "features": [], "rule": spec["rule"], "band": 0.0}
    if spec["kind"] == "recentre":
        return {"kind": "recentre", "features": [], "after": spec["after"], "band": 0.0}
    key = (rows[0]["i"], rows[-1]["i"])
    if key not in _SAMPLES:
        _SAMPLES[key] = dataset.policy_samples(rows, G, RANGES)
    samples = _SAMPLES[key]
    per_hour = {}
    for f, _, _, t in samples:
        if f["in"]:
            per_hour[t] = per_hour.get(t, 0) + 1
    weight = lambda f, adv, t: ((1.0 / per_hour[t] if f["in"] else 1.0)
                                * ((abs(adv) + 1.0) if spec["weighted"] else 1.0))
    heads = {}
    for head, names, part in (("enter", F.NAMES, [s for s in samples if not s[0]["in"]]),
                              ("stay", FEATURE_SETS[spec["feats"]],
                               [s for s in samples if s[0]["in"]])):
        heads[head] = _fit_head(spec, names, part, [weight(f, a, t) for f, _, a, t in part])
    return {"kind": "split", "features": [], "band": spec["band"], **heads}


def _fit_head(spec, names, samples, w):
    if not samples:
        return {"kind": "const", "features": [], "p": 0.0}
    X = np.array([[f[n] for n in names] for f, _, _, _ in samples])
    y = np.array([lab for _, lab, _, _ in samples])
    w = np.array(w)
    mean, std = X.mean(0), X.std(0)
    std[std == 0] = 1.0
    Z = (X - mean) / std
    base = {"features": names, "mean": mean.tolist(), "std": std.tolist()}
    if len(set(y.tolist())) < 2:
        return dict(base, kind="const", p=float(y[0]))
    if spec["kind"] == "logit":
        clf = LogisticRegression(C=spec["C"], max_iter=5000).fit(Z, y, sample_weight=w)
        m = dict(base, kind="logit", coef=clf.coef_[0].tolist(),
                 intercept=float(clf.intercept_[0]))
    else:
        clf = DecisionTreeClassifier(max_depth=spec["depth"], min_samples_leaf=10,
                                     random_state=0).fit(Z, y, sample_weight=w)
        t = clf.tree_
        cls = list(clf.classes_)
        probs = t.value[:, 0, :] / t.value[:, 0, :].sum(1, keepdims=True)
        m = dict(base, kind="tree", left=t.children_left.tolist(),
                 right=t.children_right.tolist(), feature=t.feature.tolist(),
                 threshold=t.threshold.tolist(), p_in=probs[:, cls.index(1)].tolist())
    # The JSON must answer exactly as sklearn does.
    ref = clf.predict_proba(Z)[:, list(clf.classes_).index(1)]
    mine = [M.p_in(m, f) for f, _, _, _ in samples]
    assert max(abs(a - b) for a, b in zip(ref, mine)) < 1e-9, "model.json != sklearn"
    return m


def run(m, rows):
    """The model's own TRUE/FALSE sequence over rows: it starts out, sees its own range
    state each step, and is forced out at an invalid step (as dataset.trips_of scores)."""
    out, pos = [], None
    for r in rows:
        if not r["valid"]:
            out.append(0)
            pos = None
            continue
        state = pos.at(r["ts"], r["tick"]) if pos else F.range_state()
        d = M.decide(m, dict(r["f"], **state), 0 if pos is None else 1)
        if d == 1 and pos is None:
            pos = dataset.Position(RANGES[r["i"]], r["ts"])
        elif d == 0:
            pos = None
        out.append(d)
    return out


G = None                        # trip values, out/trips.npz (dataset.py)
RANGES = None                   # the range each entry hour opens
_SAMPLES = {}                   # labelled states per (first, last) row of a slice


def evaluate(m, rows):
    return dataset.score(rows, run(m, rows), G)


def baselines(rows):
    return {"always out": dataset.score(rows, [0] * len(rows), G),
            "always in": dataset.score(rows, [1] * len(rows), G),
            "perfect": perfect_in(rows)}


def perfect_in(rows):
    """The best schedule over these rows alone, so it is a true ceiling for them."""
    best, chosen = dataset.oracle(G, rows[-1]["i"] + 1, start=rows[0]["i"])
    step = rows[1]["ts"] - rows[0]["ts"]
    return {"aqua": best, "trips": len(chosen),
            "hours_in": sum(x - e for e, x in chosen) * step / 3600}


def label(spec):
    if spec["kind"] == "recentre":
        return f"re-centre after {spec['after']}h outside"
    if spec["kind"] == "rule":
        r = spec["rule"]
        return f"rule {r['feature']} {r['op']} 0"
    hp = f"C={spec['C']}" if spec["kind"] == "logit" else f"depth={spec['depth']}"
    return (f"{spec['kind']} {hp}{' w' if spec['weighted'] else ''} band={spec['band']}"
            f" {spec['feats']}")


def blocks(rows, n):
    size = len(rows) // n
    return [rows[i * size:(i + 1) * size if i < n - 1 else len(rows)] for i in range(n)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--holdout-h", type=int, default=72)
    ap.add_argument("--embargo-h", type=int, default=F.WINDOW_H)
    ap.add_argument("--folds", type=int, default=3)
    args = ap.parse_args()

    global G, RANGES
    with open(os.path.join(OUT, "table.jsonl")) as fh:
        rows = [json.loads(line) for line in fh]
    meta, G, _, _, _, RANGES = dataset.load_trips()
    snapshot, step = rows[0]["snapshot"], meta["step_s"]
    assert meta["snapshot"] == snapshot, "table.jsonl and trips.npz are from different runs"
    assert rows[1]["ts"] - rows[0]["ts"] == step
    per_h = 3600 // step
    hold = rows[-args.holdout_h * per_h:]
    select = rows[:-(args.holdout_h + args.embargo_h) * per_h]
    sel_valid = [r for r in select if r["valid"]]
    # Backfilled rows (dataset.py --backfill) carry an estimated input; HOLDOUT is real only.
    assert not any(r.get("est") for r in hold), "HOLDOUT contains backfilled rows"
    n_est = sum(1 for r in sel_valid if r.get("est"))

    buf = io.StringIO()
    with redirect_stdout(buf):
        fmt = lambda t: time.strftime("%m-%d %H:%M", time.gmtime(t))
        print(f"snapshot {snapshot}")
        print(f"snapshot steps: {step // 60} min")
        print(f"SELECT  {fmt(select[0]['ts'])} -> {fmt(select[-1]['ts'] + step)} UTC, "
              f"{len(sel_valid)} valid steps, oracle in {sum(r['oracle'] for r in sel_valid)}"
              + (f", {n_est} of them backfilled (estimated boosts)" if n_est else ""))
        print(f"embargo {args.embargo_h}h")
        print(f"HOLDOUT {fmt(hold[0]['ts'])} -> {fmt(hold[-1]['ts'] + step)} UTC, "
              f"{sum(r['valid'] for r in hold)} valid steps\n")

        # Walk-forward on SELECT.
        bl = blocks(select, args.folds + 1)
        folds = []
        for k in range(1, args.folds + 1):
            train = [r for b in bl[:k] for r in b][:-args.embargo_h * per_h or None]
            folds.append((train, bl[k]))
        print("walk-forward on SELECT (AQUA per fold; always-in / perfect for reference)")
        ref_in = [baselines(test)["always in"]["aqua"] for _, test in folds]
        ref_pf = [baselines(test)["perfect"]["aqua"] for _, test in folds]
        print(f"  {'always in':34s} " + " ".join(f"{v:>9,.0f}" for v in ref_in)
              + f"  {sum(ref_in):>10,.0f}")
        print(f"  {'perfect':34s} " + " ".join(f"{v:>9,.0f}" for v in ref_pf)
              + f"  {sum(ref_pf):>10,.0f}")
        results = []
        for spec in candidates():
            per = [evaluate(fit(spec, train), test)["aqua"] for train, test in folds]
            results.append((sum(per), spec, per))
        results.sort(key=lambda x: -x[0])
        for total, spec, per in results:
            print(f"  {label(spec):34s} " + " ".join(f"{v:>9,.0f}" for v in per)
                  + f"  {total:>10,.0f}")

        best_total, best_spec, _ = results[0]
        beats_sel = best_total > max(sum(ref_in), 0.0)
        print(f"\nchosen: {label(best_spec)}  walk-forward {best_total:,.0f} AQUA vs "
              f"always-in {sum(ref_in):,.0f} / always-out 0"
              f"{'' if beats_sel else '  (does NOT beat the baselines on SELECT)'}")

        final = fit(best_spec, select)
        h = evaluate(final, hold)
        b = baselines(hold)
        print("\nHOLDOUT (scored once)")
        print(f"  {'schedule':12s} {'AQUA':>10s} {'trips':>6s} {'hours in':>9s}")
        for name, s in (("model", h), *b.items()):
            print(f"  {name:12s} {s['aqua']:>10,.0f} {s['trips']:>6d} {s['hours_in']:>9.1f}")
        passed = h["aqua"] > max(b["always in"]["aqua"], b["always out"]["aqua"])
        print(f"\n{'PASS' if passed else 'FAIL'}: model {h['aqua']:,.0f} AQUA vs best baseline "
              f"{max(b['always in']['aqua'], 0.0):,.0f} on HOLDOUT")
        pairs = dataset.trips_of(hold, run(final, hold))
        print("  model trips: " + (", ".join(
            f"{fmt(rows[e]['ts'])}+{(x - e) * step / 3600:g}h {G[e][x]:+,.0f}" for e, x in pairs)
            or "none"))

    report = buf.getvalue()
    print(report, end="")
    final.update({"spec": best_spec, "snapshot": snapshot,
                  "select": [select[0]["ts"], select[-1]["ts"] + step],
                  "holdout": [hold[0]["ts"], hold[-1]["ts"] + step], "step_s": step,
                  "walk_forward_aqua": best_total, "holdout_aqua": h["aqua"],
                  "holdout_baselines": {k: v["aqua"] for k, v in b.items()},
                  "passed": passed, "trained": int(time.time())})
    with open(os.path.join(OUT, "model.json"), "w") as fh:
        json.dump(final, fh, indent=1)
    with open(os.path.join(OUT, "train_report.txt"), "w") as fh:
        fh.write(report)


if __name__ == "__main__":
    main()
