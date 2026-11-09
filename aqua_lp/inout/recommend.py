#!/usr/bin/env python3
"""In or out of the pool for the next hour, from the last 12h of recorder data.

    recommend.py [--dir /opt/aqua_lp] [--model out/model.json] [--at TS] [--prev in|out]

Pure Python (features.py + model.py, no numpy/sklearn), so it runs unchanged on the host
against a snapshot or v/aqua_lp, or in the container against /opt/aqua_lp. It reads only
the tails of pool_events.jsonl and samples.jsonl, and prints one JSON object:

    {"recommend": "in"|"out"|null, "p_in": ..., "at": ts, "prev": ...,
     "model": ..., "passed_holdout": bool, "features": {...}}

`recommend` is null when the inputs are missing or stale (no sample in the last 15 min),
and `prev` is then the answer to keep. `prev` defaults to whether the last sample shows a
range open; it matters only inside the model's hysteresis band. The range-state features
(features.STATE_NAMES) come from that range, the manager's `open` event for it in
events.jsonl, and the samples since.

Nothing here acts on the answer. The live manager does not call it (AQUA_LP.md: the bot
and trained models stay unlinked), and a model that failed its HOLDOUT says so in
`passed_holdout`.
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import features as F            # noqa: E402
import model as M               # noqa: E402

TAIL_S = (F.WINDOW_H + 12) * 3600   # spare for a long lull before the window


def tail_rows(path, since):
    """Rows with ts >= since, reading back from the end of an append-only file."""
    size = os.path.getsize(path)
    chunk = 1 << 20
    while True:
        start = max(0, size - chunk)
        with open(path, "rb") as fh:
            fh.seek(start)
            data = fh.read()
        lines = data.splitlines()
        if start > 0:
            lines = lines[1:]               # first line may be partial
        rows = []
        for line in lines:
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue                    # a row being written right now
        if start == 0 or (rows and rows[0]["ts"] < since):
            return [r for r in rows if r["ts"] >= since]
        chunk *= 4


def live_state(samples, events, at):
    """Range-state features for the live position: the range in the latest sample, its
    entry time from the manager's last matching `open` event, and the hour boundaries the
    price has spent outside it, as dataset.state_at counts them in training."""
    last = samples[-1] if samples else None
    if not last or not last.get("ranges"):
        return F.range_state(), 0
    r = last["ranges"][0]
    rng = (r["tick_lower"], r["tick_upper"])
    opens = [e["ts"] for e in events
             if e.get("event") == "open" and (e.get("tick_lower"), e.get("tick_upper")) == rng]
    entry = opens[-1] if opens else samples[0]["ts"]
    hours_in = max(0.0, (at - entry) / 3600)
    if rng[0] <= last["tick"] < rng[1]:
        outside = 0
    else:
        seen = [s["ts"] for s in samples if s["ts"] >= entry and rng[0] <= s["tick"] < rng[1]]
        since = seen[-1] if seen else entry
        outside = min(1 + int((at - since) // 3600), int(hours_in) or 1)
    return F.range_state(rng, last["tick"], hours_in, outside), 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.environ.get("AQUA_LP_DIR", "/opt/aqua_lp"))
    ap.add_argument("--model", default=os.path.join(HERE, "out", "model.json"))
    ap.add_argument("--at", type=float, default=None, help="decision time (default now)")
    ap.add_argument("--prev", choices=["in", "out"], default=None)
    args = ap.parse_args()

    with open(args.model) as fh:
        m = json.load(fh)
    at = args.at or time.time()
    events = [e for e in F.dedupe(tail_rows(os.path.join(args.dir, "pool_events.jsonl"),
                                            at - TAIL_S)) if e["ts"] < at]
    samples = [s for s in tail_rows(os.path.join(args.dir, "samples.jsonl"), at - TAIL_S)
               if s["ts"] <= at]
    feats = F.Window(F.trades_from_events(events), F.ws_rows(samples)).compute(at)
    mgr_events = []
    path = os.path.join(args.dir, "events.jsonl")
    if os.path.exists(path):
        with open(path) as fh:
            mgr_events = [json.loads(line) for line in fh if line.strip()]
    state, held = live_state(samples, [e for e in mgr_events if e["ts"] <= at], at)
    if feats is not None:
        feats.update(state)
    prev = (1 if args.prev == "in" else 0) if args.prev else held
    d = M.decide(m, feats, None) if feats else None
    if feats and d is None:                 # inside the band: keep what we have
        d = prev
    spec = m.get("spec", {})
    print(json.dumps({
        "recommend": None if d is None else ("in" if d else "out"),
        "p_in": M.p_in(m, feats) if feats else None,
        "at": int(at), "prev": "in" if prev else "out",
        "model": spec, "passed_holdout": m.get("passed"), "snapshot": m.get("snapshot"),
        "features": feats}, indent=1))


if __name__ == "__main__":
    main()
