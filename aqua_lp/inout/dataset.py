#!/home/davek/.venvs/aqua-ml/bin/python
"""Hourly in/out table and the hindsight-perfect schedule (AQUA_LP.md, "In/out model").

    dataset.py [--snapshot aqua_lp/inout/data/latest] [--step 300] [--backfill]
        writes out/table.jsonl (one row per step) and out/trips.npz (every trip's value)

**The signal is TRUE (in the pool) or FALSE (out), once a step** (`--step` seconds, 5 min
by default, the recorder's own cadence: the live manager polls every 60 s and re-centres
after 15 min out of range, so an hourly signal was too coarse; 900 and 3600 also run). The mechanics are the operator's
(2026-11-09):
  out -> in   swap AQUA for the USDC leg (live swap cost 0.323%), open one range
              `width_ticks` wide centred on the price, sized to `deploy_usd`
  in          the range stays where it was opened; it is NOT re-centred, however far
              the price goes. Out of range it earns nothing and holds one token
  in -> out   withdraw, and swap whatever USDC it holds back to AQUA (0.323%)
So the only way to re-centre is a FALSE step followed by TRUE.

**Objective: AQUA tokens.** Everything is valued in AQUA, with USDC at that moment's
pool price. Out holds only AQUA and earns exactly 0. A trip in, from step e to step x,
is worth G[e][x]: the book's AQUA at x after the exit swap, less its AQUA at e. That
covers both swaps, gas, fees, rewards (as they accrue, claimable after the exit) and the
range's own price exposure. G comes from replaying the fixed range from e with
recenter.simulate (grace set to forever, so it never re-centres), one replay per entry
step.

**Real data only.** The window starts at the recorder's first sample (2026-10-29). Every
input is recorded: trades and active liquidity from the pool's events, tps from
`set_rewards_config`, and everyone else's reward weight (`working_supply` less our own)
from the contract every 5 minutes. `reward_mult` is the live check (actual/model 0.993
over 93h, 2026-11-08). A step is `valid` if the 12h features exist and the recorder had
no gap over 15 min in it. No trip may contain an invalid step (the recorder's 15.6h
outage on 11-03): a schedule is forced out at the first one.

**`--backfill` (2026-11-18) relaxes that** by prepending `<snapshot>/samples_backfill.jsonl`
(backfill.py), which starts the table at 2026-10-06 16:05 instead. Its one estimated input
is the ICE boost inside working_supply (about +-10%, see backfill.py), so the reward side
of trips in that stretch is estimated; prices, trades and tps stay exact. A row is marked
`est` if its own 12h feature window or its step touches a backfilled sample. train.py
refuses any `est` row in HOLDOUT.

Per step:  ts, price, tick, valid, f (features), oracle (1 if the perfect schedule is in).
The perfect schedule maximises the sum of G over non-overlapping trips, by dynamic
programming over (entry, exit) pairs.
"""
import argparse
import bisect
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, ".."))
import features as F            # noqa: E402
import prep                     # noqa: E402  (its trade parser, cross-checked below)
import recenter                 # noqa: E402

OUT = os.path.join(HERE, "out")
LIVE_SWAP_COST = 0.00357        # report 168h, 2026-11-18: 11 swaps, $457 sold
REWARD_MULT = 0.984             # report 168h, 2026-11-18: actual / model accrual
XLM_USD = 0.1370                # report 168h, 2026-11-18
BOOK_AQUA_USD = 200.0           # all-AQUA book at each entry; the range takes $100 of it
MAX_SAMPLE_GAP_S = 900
NEVER = 10 ** 12                # recenter_grace_s: the range is never re-centred


def load(snapshot, name):
    with open(os.path.join(snapshot, name)) as fh:
        return [json.loads(line) for line in fh]


def replay_cfg():
    return dict(recenter.DEFAULTS, rebalance=True, swap_cost=LIVE_SWAP_COST,
                reward_mult=REWARD_MULT, xlm_usd=XLM_USD, aqua_usd=BOOK_AQUA_USD, usdc=0.0,
                wallet_keep_usdc=0.0, wallet_keep_aqua=0.0, width_ticks=120,
                deploy_usd=100.0, min_usd=5.0, recenter_grace_s=NEVER,
                recenter_min_interval_s=0)


def trips(stream, bounds, valid, cfg):
    """For each entry step e, replay the range it opens, never re-centred, and read the
    book at every later step boundary x while the trip holds:
      G[e][x]   AQUA gained by the trip e -> x after the exit swap (None where the trip
                would contain an invalid step, or e itself is invalid: G[e] is None)
      V[e, x]   the same before the exit swap (numpy, NaN where undefined)
      IR[e, x]  whether the price is inside the range at x
    """
    import numpy as np
    sts = [s[0] for s in stream]
    n = len(bounds) - 1
    G, ranges = [None] * n, [None] * n
    V = np.full((n, n + 1), np.nan)
    IR = np.zeros((n, n + 1), dtype=bool)
    for e in range(n):
        if not valid[e]:
            continue
        sub = stream[bisect.bisect_left(sts, bounds[e]):]
        if len(sub) < 2:  # nothing after the entry to replay (end of the snapshot)
            continue
        # The range simulate opens: the live manager's placement at the entry price.
        ranges[e] = recenter.mgr.centred_range(F.tick_of(sub[0][1] ** 2), cfg["width_ticks"])
        book = []
        recenter.simulate(cfg, sub, book=book)
        v0 = cfg["aqua_usd"] / sub[0][1] ** 2
        bts = [b[0] for b in book]
        g = [None] * (n + 1)
        for x in range(e + 1, n + 1):
            if not valid[x - 1]:
                break
            i = max(bisect.bisect_right(bts, bounds[x]) - 1, 0)
            _, price, value, in_range, usdc = book[i]
            exit_cost = (max(usdc, 0.0) * cfg["swap_cost"]
                         + cfg["gas_other_xlm"] * cfg["xlm_usd"]) / price
            g[x] = value - v0 - exit_cost
            V[e, x] = value - v0
            IR[e, x] = in_range
        G[e] = g
    return G, V, IR, ranges


def value_to_go(G, a, b):
    """W[t], t in a..b+1: the most AQUA obtainable from boundary t to b, starting out at
    t, with a FALSE step between trips. W[a] equals oracle(G, b, start=a)'s best."""
    W = {b: 0.0, b + 1: 0.0}
    for t in range(b - 1, a - 1, -1):
        best = W[t + 1]
        row = G[t]
        if row:
            for x in range(t + 1, b + 1):
                g = row[x]
                if g is None:
                    break
                v = g + W[x + 1]
                if v > best:
                    best = v
        W[t] = best
    return W


class Position:
    """The range-state features of one open range, updated one step at a time, as the
    live bot would see them: hours since entry, hours since the price was last inside."""

    def __init__(self, rng, entry_ts):
        self.rng, self.entry_ts, self.last_inside_ts = rng, entry_ts, entry_ts

    def at(self, ts, tick):
        inside = self.rng[0] <= tick < self.rng[1]
        if inside:
            self.last_inside_ts = ts
        return F.range_state(self.rng, tick, (ts - self.entry_ts) / 3600,
                             0.0 if inside else (ts - self.last_inside_ts) / 3600)


def sample_lags(n):
    """Entry lags (in steps) whose in-states are kept for training: every lag up to 12,
    then a ladder growing by about a third, so each decision step contributes tens of
    states, not hundreds. The features see lags only through log hours."""
    lags, k = set(range(1, 13)), 12
    while k < n:
        k = int(k * 4 / 3) + 1
        lags.add(k)
    return lags


def policy_samples(rows, G, ranges):
    """Decision states in the contiguous slice `rows`, labelled with the best action
    from each (within the slice): (features, label, advantage, step index).
      out at step t:          1 = enter now
      in since e, at step t:  1 = stay in      (for lags t - e in sample_lags)
    The advantage is how much AQUA the better action is worth over the other."""
    a, b = rows[0]["i"], rows[-1]["i"] + 1
    W = value_to_go(G, a, b)
    by_i = {r["i"]: r for r in rows}
    lags = sample_lags(b - a)
    out = []
    for e in range(a, b):
        row = G[e]
        if not (by_i[e]["valid"] and row):
            continue
        # Best continuation from each t: max over x >= t of G[e][x] + W[x+1].
        cont = {}
        run = None
        for x in range(b, e, -1):
            g = row[x]
            if g is not None:
                v = g + W[x + 1]
                run = v if run is None or v > run else run
            cont[x] = run
        r = by_i[e]
        enter = cont.get(e + 1)
        if enter is not None:
            out.append((dict(r["f"], **F.range_state()), int(enter > W[e + 1]),
                        enter - W[e + 1], e))
        pos = Position(ranges[e], r["ts"])
        for t in range(e + 1, b):
            rt = by_i[t]
            if not rt["valid"] or row[t] is None:
                break
            state = pos.at(rt["ts"], rt["tick"])
            if t - e not in lags:
                continue
            stay = cont.get(t + 1)
            if stay is None:
                break
            leave = row[t] + W[t + 1]
            out.append((dict(rt["f"], **state), int(stay > leave), stay - leave, t))
    return out


def oracle(G, n, start=0):
    """Best trips with at least one FALSE step between them, since a TRUE/FALSE signal
    can only re-centre through an out step:
        best[t] = max(best[t-1], best[e-1] + G[e][t])   (best[-1] = 0)
    Over steps start..n-1 only, when `start` is given (a fold or the HOLDOUT)."""
    best, how = [0.0] * (n + 1), [None] * (n + 1)
    for t in range(start + 1, n + 1):
        bt, ht = best[t - 1], None
        for e in range(start, t):
            row = G[e]
            if not row:
                continue
            g = row[t]
            if g is None:
                continue
            v = (best[e - 1] if e > start else 0.0) + g
            if v > bt:
                bt, ht = v, e
        best[t], how[t] = bt, ht
    chosen, t = [], n
    while t > start:
        if how[t] is None:
            t -= 1
        else:
            chosen.append((how[t], t))
            t = how[t] - 1
    return best[n], sorted(chosen)


def trips_of(rows, decisions):
    """(entry, exit) index pairs a TRUE/FALSE sequence makes. A None decision keeps the
    previous state; an invalid step forces an exit; the last trip closes at the end."""
    out, entry = [], None
    for r, d in zip(rows, decisions):
        i = r["i"]
        if entry is not None and (not r["valid"] or d == 0):
            out.append((entry, i))
            entry = None
        if entry is None and r["valid"] and d == 1:
            entry = i
    if entry is not None:
        out.append((entry, rows[-1]["i"] + 1))
    return out


def score(rows, decisions, G):
    """AQUA a TRUE/FALSE sequence gains over `rows` (a contiguous slice of the table)."""
    pairs = trips_of(rows, decisions)
    total = sum(G[e][x] for e, x in pairs if G[e] and G[e][x] is not None)
    step = rows[1]["ts"] - rows[0]["ts"] if len(rows) > 1 else 3600
    return {"aqua": total, "trips": len(pairs),
            "hours_in": sum(x - e for e, x in pairs) * step / 3600}


def build(snapshot, step=300, backfill=None):
    events = F.dedupe(load(snapshot, "pool_events.jsonl"))
    samples = load(snapshot, "samples.jsonl")
    real_t0 = samples[0]["ts"]
    if backfill:
        samples = [b for b in load(snapshot, backfill)
                   if b["ts"] < real_t0] + samples
    trades = F.trades_from_events(events)
    # The live parser must agree with the simulator's, trade for trade.
    ref = prep.build(events)[0]
    assert len(ref) == len(trades) and all(
        (a["ts"], a["s0"], a["s1"], a["active_l"]) == b[:4] and abs(a["fee_usd"] - b[4]) < 1e-12
        for a, b in zip(ref, trades)), "features.trades_from_events disagrees with prep.build"
    wsr = F.ws_rows(samples)
    wts = [w[0] for w in wsr]
    sched = [(e["ts"], int(e["body"][1]) / F.SCALE) for e in events
             if e["topic"] == "set_rewards_config"]
    sts = [s[0] for s in sched]

    t_start = wsr[0][0]
    stream = []
    for ts, s0, s1, liq, fee in trades:
        if ts < t_start:
            continue
        w = wsr[bisect.bisect_right(wts, ts) - 1]
        tps = sched[bisect.bisect_right(sts, ts) - 1][1]
        stream.append((ts, s0, s1, liq, fee * recenter.LP_SHARE, tps, w[1]))
    trade_ts = [s[0] for s in stream]

    win = F.Window(trades, wsr)
    h0 = (int(t_start) // 3600 + 1) * 3600 + F.WINDOW_H * 3600
    h_end = int(min(wsr[-1][0], trades[-1][0])) // step * step
    rows = []
    for i, h in enumerate(range(h0, h_end, step)):
        feats = win.compute(h)
        lo, hi = bisect.bisect_left(wts, h - MAX_SAMPLE_GAP_S), bisect.bisect_right(wts, h + step)
        inside = wts[lo:hi]
        gap_ok = (len(inside) >= 2 and inside[0] <= h
                  and inside[-1] >= h + step - MAX_SAMPLE_GAP_S
                  and all(b - a <= MAX_SAMPLE_GAP_S for a, b in zip(inside, inside[1:])))
        j = bisect.bisect_right(trade_ts, h) - 1
        price = stream[max(j, 0)][2] ** 2
        rows.append({"i": i, "ts": h, "price": price, "tick": F.tick_of(price),
                     "valid": bool(feats) and gap_ok, "f": feats,
                     "est": h - F.WINDOW_H * 3600 < real_t0})
    bounds = [r["ts"] for r in rows] + [rows[-1]["ts"] + step]
    cfg = replay_cfg()
    G, V, IR, ranges = trips(stream, bounds, [r["valid"] for r in rows], cfg)
    best, chosen = oracle(G, len(rows))
    for r in rows:
        r["oracle"] = 0
    for e, x in chosen:
        for i in range(e, x):
            rows[i]["oracle"] = 1
    return rows, G, V, IR, chosen, best, ranges


def save_trips(path, snapshot, step, G, V, IR, chosen, best, ranges):
    import numpy as np
    n = len(G)
    Ga = np.full((n, n + 1), np.nan)
    for e, row in enumerate(G):
        if row:
            Ga[e] = [np.nan if g is None else g for g in row]
    np.savez_compressed(path, G=Ga, V=V, IR=IR,
                        ranges=np.array([r if r else (0, 0) for r in ranges]),
                        has_range=np.array([bool(r) for r in ranges]),
                        chosen=np.array(chosen, dtype=int).reshape(-1, 2),
                        meta=json.dumps({"snapshot": snapshot, "step_s": step, "best": best}))


def load_trips(path=None):
    """(meta, G as lists with None, V, IR, chosen, ranges) from out/trips.npz."""
    import numpy as np
    z = np.load(path or os.path.join(OUT, "trips.npz"))
    meta = json.loads(str(z["meta"]))
    G = []
    for row in z["G"].tolist():
        vals = [None if g != g else g for g in row]
        G.append(vals if any(v is not None for v in vals) else None)
    ranges = [tuple(r) if h else None for r, h in zip(z["ranges"].tolist(), z["has_range"])]
    return meta, G, z["V"], z["IR"], [tuple(c) for c in z["chosen"].tolist()], ranges


def summarize(rows, G, chosen, best, step):
    valid = sum(r["valid"] for r in rows)
    days = len(rows) * step / 86400
    always = score(rows, [1] * len(rows), G)
    fmt = lambda t: time.strftime("%m-%d %H:%M", time.gmtime(t))
    print(f"steps of {step // 60} min: {len(rows)} ({valid} valid, {days:.1f} days), "
          f"{fmt(rows[0]['ts'])} -> {fmt(rows[-1]['ts'] + step)} UTC, price {rows[0]['price']:.7f} -> "
          f"{rows[-1]['price']:.7f} ({100 * (rows[-1]['price'] / rows[0]['price'] - 1):+.1f}%)")
    book = BOOK_AQUA_USD / rows[0]["price"]
    print(f"{'schedule':12s} {'AQUA':>10s} {'% in pool':>10s} {'% book':>8s} {'trips':>6s} {'hours in':>9s}")
    for name, s in (("always out", {"aqua": 0.0, "trips": 0, "hours_in": 0}),
                    ("always in", always), ("perfect", {"aqua": best, "trips": len(chosen),
                                                       "hours_in": sum(x - e for e, x in chosen)
                                                       * step / 3600})):
        print(f"{name:12s} {s['aqua']:>10,.0f} {100 * s['aqua'] / (book / 2):>9.2f}% "
              f"{100 * s['aqua'] / book:>7.2f}% {s['trips']:>6d} {s['hours_in']:>9.1f}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", default=os.path.join(HERE, "data", "latest"))
    ap.add_argument("--step", type=int, default=300, help="decision step, seconds")
    ap.add_argument("--backfill", nargs="?", const="samples_backfill.jsonl", default=None,
                    help="prepend this file in the snapshot (default samples_backfill.jsonl,"
                         " estimated boosts, from 10-06)")
    args = ap.parse_args()
    snapshot = os.path.realpath(args.snapshot)
    rows, G, V, IR, chosen, best, ranges = build(snapshot, args.step, args.backfill)
    os.makedirs(OUT, exist_ok=True)
    name = os.path.basename(snapshot)
    with open(os.path.join(OUT, "table.jsonl"), "w") as fh:
        for r in rows:
            fh.write(json.dumps(dict(r, snapshot=name)) + "\n")
    save_trips(os.path.join(OUT, "trips.npz"), name, args.step, G, V, IR, chosen, best, ranges)
    summarize(rows, G, chosen, best, args.step)


if __name__ == "__main__":
    main()
