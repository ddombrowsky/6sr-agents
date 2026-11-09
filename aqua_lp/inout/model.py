"""A trained in/out model as plain JSON, and its pure-Python predictor.

No sklearn or numpy at prediction time, so the file trained on the host (Python 3.12)
answers identically in the container (3.14). train.py checks the JSON's predictions
against sklearn's on every row before writing it.

    {"kind": "split"|"logit"|"tree"|"rule"|"recentre"|"const", "features": [...], "mean": [...], "std": [...],
     "coef": [...], "intercept": x                          # logit
     "left": [...], "right": [...], "feature": [...], "threshold": [...], "p_in": [...]  # tree
     "rule": {"feature": name, "op": "<"|">", "value": x}  # rule
     "after": k                       # recentre: out after k hours outside the range
     "enter": {...}, "stay": {...}    # split: one head for out-states, one for in-states
     "band": b}       # hysteresis: in above 0.5 + b, out below 0.5 - b, else unchanged
"""
import math


def p_in(m, feats):
    """Probability the hour should be spent in the pool."""
    if m["kind"] == "split":
        return p_in(m["stay"] if feats["in"] else m["enter"], feats)
    x = [feats[n] for n in m["features"]]
    if m["kind"] == "rule":
        r = m["rule"]
        v = feats[r["feature"]]
        return 1.0 if (v < r["value"] if r["op"] == "<" else v > r["value"]) else 0.0
    if m["kind"] == "const":
        return m["p"]
    if m["kind"] == "recentre":
        # Always enter; once in, stay while the price has been outside < `after` hours.
        if not feats["in"]:
            return 1.0
        return 1.0 if feats["hrs_out"] < math.log1p(m["after"]) - 1e-12 else 0.0
    z = [(v - mu) / sd for v, mu, sd in zip(x, m["mean"], m["std"])]
    if m["kind"] == "logit":
        s = m["intercept"] + sum(c * v for c, v in zip(m["coef"], z))
        return 1.0 / (1.0 + math.exp(-s)) if s > -700 else 0.0
    node = 0
    while m["left"][node] != -1:
        node = (m["left"][node] if z[m["feature"][node]] <= m["threshold"][node]
                else m["right"][node])
    return m["p_in"][node]


def decide(m, feats, prev):
    """1 (in), 0 (out), or prev inside the hysteresis band; None feats -> prev."""
    if feats is None:
        return prev
    p = p_in(m, feats)
    if p > 0.5 + m.get("band", 0.0):
        return 1
    if p < 0.5 - m.get("band", 0.0):
        return 0
    return prev
