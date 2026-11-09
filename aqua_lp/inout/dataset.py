#!/home/davek/.venvs/aqua-ml/bin/python
"""Hourly in/out table and the hindsight-perfect schedule (AQUA_LP.md, "In/out model").

    dataset.py [--snapshot aqua_lp/inout/data/latest]
        writes out/table.jsonl (one row per hour) and out/trips.json (every trip's value)

**The signal is TRUE (in the pool) or FALSE (out), once an hour.** The mechanics are the
operator's (2026-11-09):
  out -> in   swap AQUA for the USDC leg (live swap cost 0.323%), open one range
              `width_ticks` wide centred on the price, sized to `deploy_usd`
  in          the range stays where it was opened; it is NOT re-centred, however far
              the price goes. Out of range it earns nothing and holds one token
  in -> out   withdraw, and swap whatever USDC it holds back to AQUA (0.323%)
So the only way to re-centre is a FALSE hour followed by TRUE.

**Objective: AQUA tokens.** Everything is valued in AQUA, with USDC at that moment's
pool price. Out holds only AQUA and earns exactly 0. A trip in, from hour e to hour x,
is worth G[e][x]: the book's AQUA at x after the exit swap, less its AQUA at e. That
covers both swaps, gas, fees, rewards (as they accrue, claimable after the exit) and the
range's own price exposure. G comes from replaying the fixed range from e with
recenter.simulate (grace set to forever, so it never re-centres), one replay per entry
hour.

**Real data only.** The window starts at the recorder's first sample (2026-10-29). Every
input is recorded: trades and active liquidity from the pool's events, tps from
`set_rewards_config`, and everyone else's reward weight (`working_supply` less our own)
from the contract every 5 minutes. `reward_mult` is the live check (actual/model 0.993
over 93h, 2026-11-08). An hour is `valid` if the 12h features exist and the recorder had
no gap over 15 min in it. No trip may contain an invalid hour (the recorder's 15.6h
outage on 11-03): a schedule is forced out at the first one.

Per hour h:  ts, price, valid, f (features), oracle (1 if the perfect schedule is in).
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
LIVE_SWAP_COST = 0.00323        # report 93h, 2026-11-08: 9 swaps, $409 sold
REWARD_MULT = 0.993             # report 93h, 2026-11-08: actual / model accrual
XLM_USD = 0.1459                # report 93h, 2026-11-08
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


def trips(stream, hours, valid, cfg):
    """For each entry hour e: the book's AQUA value at every later boundary while the
    fixed range holds (before the exit swap), the exit swap's cost there, and whether the
    price is inside the range. G[e][x] = value - entry value - exit cost, or None where
    the trip would contain an invalid hour."""
    sts = [s[0] for s in stream]
    n = len(hours) - 1
    G, path, ranges = [None] * n, [None] * n, [None] * n
    for e in range(n):
        if not valid[e]:
            continue
        sub = stream[bisect.bisect_left(sts, hours[e]):]
        if not sub:
            continue
        # The range simulate opens: the live manager's placement at the entry price.
        ranges[e] = recenter.mgr.centred_range(F.tick_of(sub[0][1] ** 2), cfg["width_ticks"])
        book = []
        recenter.simulate(cfg, sub, book=book)
        v0 = cfg["aqua_usd"] / sub[0][1] ** 2
        bts = [b[0] for b in book]
        g, p = [None] * (n + 1), [None] * (n + 1)
        for x in range(e + 1, n + 1):
            if not valid[x - 1]:
                break
            i = max(bisect.bisect_right(bts, hours[x]) - 1, 0)
            _, price, value, in_range, usdc = book[i]
            exit_cost = (max(usdc, 0.0) * cfg["swap_cost"]
                         + cfg["gas_other_xlm"] * cfg["xlm_usd"]) / price
            g[x] = value - v0 - exit_cost
            p[x] = (value - v0, exit_cost, in_range)
        G[e], path[e] = g, p
    return G, path, ranges


def value_to_go(G, a, b):
    """W[t], t in a..b+1: the most AQUA obtainable from boundary t to b, starting out at
    t, with a FALSE hour between trips. W[a] equals oracle(G, b, start=a)'s best."""
    W = {b: 0.0, b + 1: 0.0}
    for t in range(b - 1, a - 1, -1):
        best = W[t + 1]
        for x in range(t + 1, b + 1):
            g = G[t][x] if G[t] else None
            if g is None:
                break
            best = max(best, g + W[x + 1])
        W[t] = best
    return W


def state_at(rows, ranges, e, t):
    """Range-state features at boundary t for a range opened at hour e (None: out)."""
    if e is None:
        return F.range_state()
    rng = ranges[e]
    outside = 0
    for k in range(t, e, -1):
        if rng[0] <= rows[k]["tick"] < rng[1]:
            break
        outside += 1
    return F.range_state(rng, rows[t]["tick"], t - e, outside)


def policy_samples(rows, G, ranges):
    """Every decision state in the contiguous slice `rows`, labelled with the best
    action from it (within the slice): (features, label, advantage, hour index).
      out at hour t:          1 = enter now
      in since e, at hour t:  1 = stay in
    The advantage is how much AQUA the better action is worth over the other."""
    a, b = rows[0]["i"], rows[-1]["i"] + 1
    W = value_to_go(G, a, b)
    by_i = {r["i"]: r for r in rows}
    index = rows_by_index(rows)
    out = []
    for e in range(a, b):
        if not (by_i[e]["valid"] and G[e]):
            continue
        # Best continuation from each t: max over x >= t of G[e][x] + W[x+1].
        cont = {}
        run = None
        for x in range(b, e, -1):
            g = G[e][x]
            if g is not None:
                v = g + W[x + 1]
                run = v if run is None else max(run, v)
            cont[x] = run
        r = by_i[e]
        enter = cont.get(e + 1)
        if enter is not None:
            out.append((dict(r["f"], **F.range_state()), int(enter > W[e + 1]),
                        enter - W[e + 1], e))
        for t in range(e + 1, b):
            rt = by_i[t]
            if not rt["valid"] or G[e][t] is None:
                break
            stay = cont.get(t + 1)
            if stay is None:
                break
            leave = G[e][t] + W[t + 1]
            out.append((dict(rt["f"], **state_at(index, ranges, e, t)),
                        int(stay > leave), stay - leave, t))
    return out


def rows_by_index(rows):
    return _RowIndex(rows)


class _RowIndex:
    """rows[k] by table index k for a slice that does not start at 0."""
    def __init__(self, rows):
        self.a, self.rows = rows[0]["i"], rows

    def __getitem__(self, k):
        return self.rows[k - self.a]


def oracle(G, n, start=0):
    """Best trips with at least one FALSE hour between them, since a TRUE/FALSE signal
    can only re-centre through an out hour:
        best[t] = max(best[t-1], best[e-1] + G[e][t])   (best[-1] = 0)
    Over hours start..n-1 only, when `start` is given (a fold or the HOLDOUT)."""
    best, how = [0.0] * (n + 1), [None] * (n + 1)
    for t in range(start + 1, n + 1):
        best[t], how[t] = best[t - 1], None
        for e in range(start, t):
            g = G[e][t] if G[e] else None
            prior = best[e - 1] if e > start else 0.0
            if g is not None and prior + g > best[t]:
                best[t], how[t] = prior + g, e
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
    previous state; an invalid hour forces an exit; the last trip closes at the end."""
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
    return {"aqua": total, "trips": len(pairs),
            "hours_in": sum(x - e for e, x in pairs)}


def build(snapshot):
    events = F.dedupe(load(snapshot, "pool_events.jsonl"))
    samples = load(snapshot, "samples.jsonl")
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
    h_end = int(min(wsr[-1][0], trades[-1][0])) // 3600 * 3600
    rows = []
    for i, h in enumerate(range(h0, h_end, 3600)):
        feats = win.compute(h)
        lo, hi = bisect.bisect_left(wts, h - MAX_SAMPLE_GAP_S), bisect.bisect_right(wts, h + 3600)
        inside = wts[lo:hi]
        gap_ok = (len(inside) >= 2 and inside[0] <= h and inside[-1] >= h + 3600 - MAX_SAMPLE_GAP_S
                  and all(b - a <= MAX_SAMPLE_GAP_S for a, b in zip(inside, inside[1:])))
        j = bisect.bisect_right(trade_ts, h) - 1
        price = stream[max(j, 0)][2] ** 2
        rows.append({"i": i, "ts": h, "price": price, "tick": F.tick_of(price),
                     "valid": bool(feats) and gap_ok, "f": feats})
    hours = [r["ts"] for r in rows] + [rows[-1]["ts"] + 3600]
    cfg = replay_cfg()
    G, path, ranges = trips(stream, hours, [r["valid"] for r in rows], cfg)
    best, chosen = oracle(G, len(rows))
    for r in rows:
        r["oracle"] = 0
    for e, x in chosen:
        for i in range(e, x):
            rows[i]["oracle"] = 1
    return rows, G, path, chosen, best, ranges


def summarize(rows, G, chosen, best):
    valid = sum(r["valid"] for r in rows)
    days = len(rows) / 24
    always = score(rows, [1] * len(rows), G)
    fmt = lambda t: time.strftime("%m-%d %H:%M", time.gmtime(t))
    print(f"hours {len(rows)} ({valid} valid, {days:.1f} days), {fmt(rows[0]['ts'])} -> "
          f"{fmt(rows[-1]['ts'] + 3600)} UTC, price {rows[0]['price']:.7f} -> "
          f"{rows[-1]['price']:.7f} ({100 * (rows[-1]['price'] / rows[0]['price'] - 1):+.1f}%)")
    book = BOOK_AQUA_USD / rows[0]["price"]
    print(f"{'schedule':12s} {'AQUA':>10s} {'% in pool':>10s} {'% book':>8s} {'trips':>6s} {'hours in':>9s}")
    for name, s in (("always out", {"aqua": 0.0, "trips": 0, "hours_in": 0}),
                    ("always in", always), ("perfect", {"aqua": best, "trips": len(chosen),
                                                       "hours_in": sum(x - e for e, x in chosen)})):
        print(f"{name:12s} {s['aqua']:>10,.0f} {100 * s['aqua'] / (book / 2):>9.2f}% "
              f"{100 * s['aqua'] / book:>7.2f}% {s['trips']:>6d} {s['hours_in']:>9d}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", default=os.path.join(HERE, "data", "latest"))
    args = ap.parse_args()
    snapshot = os.path.realpath(args.snapshot)
    rows, G, path, chosen, best, ranges = build(snapshot)
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "table.jsonl"), "w") as fh:
        for r in rows:
            fh.write(json.dumps(dict(r, snapshot=os.path.basename(snapshot))) + "\n")
    with open(os.path.join(OUT, "trips.json"), "w") as fh:
        json.dump({"snapshot": os.path.basename(snapshot), "G": G, "path": path,
                   "chosen": chosen, "best": best, "ranges": ranges}, fh)
    summarize(rows, G, chosen, best)


if __name__ == "__main__":
    main()
