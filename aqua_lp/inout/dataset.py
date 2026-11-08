#!/home/davek/.venvs/aqua-ml/bin/python
"""Hourly in/out table and the hindsight-perfect schedule (AQUA_LP.md, "In/out model").

    dataset.py [--snapshot aqua_lp/inout/data/latest]   writes out/table.jsonl, prints a summary

**Objective: AQUA tokens.** The book is valued in AQUA, with USDC at the pool price of
the moment. "Out" holds everything as AQUA, so it earns exactly 0 AQUA an hour. "In" runs
the live manager's policy (config.json: 120-tick range, 15 min grace, swapping on) on
$100 of it: the range holds USDC as well as AQUA, so being in also carries AQUA's price
move. It gains AQUA when AQUA falls and loses AQUA when AQUA rises. That is part of
maximising AQUA, not taken out.

**Real data only.** The window starts at the recorder's first sample (2026-10-29). Every
input is recorded: trades and active liquidity from the pool's events, tps from its
`set_rewards_config` events, and everyone else's reward weight (`working_supply` less our
own) from the contract every 5 minutes. Nothing is estimated. Being in at an hour we were
not in still has to be computed, by replaying the policy with recenter.simulate. The
live check (actual/model accrual 0.993 over 93h, 2026-11-08) is applied as `reward_mult`.

Per hour h (UTC hour boundaries):
  r_in       AQUA the in-book gained over the hour (rewards + fees - gas - swaps + the
             range's value change in AQUA), from one continuous always-in replay
  enter/exit AQUA it costs to switch at h: the swap of the USDC leg (half the range, at
             the live swap cost 0.323%) plus that tx's gas
  oracle     1 if the best schedule over the whole window is in during h: a 2-state
             dynamic programme over r_in and the switch costs, so it switches only when
             the gain covers the cost
  valid      the 12h features exist and the recorder had no gap over 15 min in the hour.
             Invalid hours (the recorder's 3.5h and 15.6h outages) are neither trained on
             nor scored; a strategy holds its last decision through them.

The approximation: an hour's r_in comes from the always-in path, so it does not depend
on when a schedule last entered. Every schedule, the oracle included, is scored on the
same table.
"""
import argparse
import bisect
import json
import math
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
BOOK_AQUA_USD = 200.0           # all-AQUA book at the start; the range takes $100 of it
MAX_SAMPLE_GAP_S = 900


def load(snapshot, name):
    rows = []
    with open(os.path.join(snapshot, name)) as fh:
        for line in fh:
            rows.append(json.loads(line))
    return rows


def replay_cfg():
    return dict(recenter.DEFAULTS, rebalance=True, swap_cost=LIVE_SWAP_COST, reward_mult=REWARD_MULT,
                xlm_usd=XLM_USD, aqua_usd=BOOK_AQUA_USD, usdc=0.0,
                wallet_keep_usdc=0.0, wallet_keep_aqua=0.0,
                width_ticks=120, deploy_usd=100.0, min_usd=5.0,
                recenter_grace_s=900, recenter_min_interval_s=1800)


def switch_costs(cfg, price):
    half = cfg["deploy_usd"] / 2 * cfg["swap_cost"]
    return ((half + cfg["gas_deposit_xlm"] * cfg["xlm_usd"]) / price,
            (half + cfg["gas_other_xlm"] * cfg["xlm_usd"]) / price)


def oracle(rows):
    """Best in/out schedule: maximise sum(d_h * r_in_h) - switch costs, starting out."""
    NEG = -1e300
    val = [0.0, NEG]                  # before the first hour: out
    back = []
    for r in rows:
        stay_out = max(val[0], val[1] - r["exit"])
        from_out = 0 if val[0] >= val[1] - r["exit"] else 1
        go_in = max(val[1], val[0] - r["enter"])
        from_in = 1 if val[1] >= val[0] - r["enter"] else 0
        back.append((from_out, from_in))
        val = [stay_out, go_in + r["r_in"]]
    s = 0 if val[0] >= val[1] else 1
    for h in range(len(rows) - 1, -1, -1):
        rows[h]["oracle"] = s
        s = back[h][s]
    return max(val)


def score(rows, decisions):
    """AQUA a schedule gains on the valid hours, after switch costs. decisions[h] is
    None where the strategy gave no answer: it keeps its previous state."""
    state, total, switches, hours_in = 0, 0.0, 0, 0
    for r, d in zip(rows, decisions):
        if d is not None and d != state:
            total -= r["enter"] if d else r["exit"]
            switches += 1
            state = d
        if r["valid"]:
            total += state * r["r_in"]
            hours_in += state
    return {"aqua": total, "switches": switches, "hours_in": hours_in}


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
    cfg = replay_cfg()
    book = []
    result = recenter.simulate(cfg, stream, book=book)
    bts = [b[0] for b in book]

    def value_at(t):
        i = bisect.bisect_right(bts, t) - 1
        return book[max(i, 0)][2], book[max(i, 0)][1]

    win = F.Window(trades, wsr)
    h0 = (int(t_start) // 3600 + 1) * 3600 + F.WINDOW_H * 3600
    h_end = int(min(wsr[-1][0], trades[-1][0])) // 3600 * 3600
    rows = []
    for h in range(h0, h_end, 3600):
        v0, p0 = value_at(h)
        v1, _ = value_at(h + 3600)
        feats = win.compute(h)
        lo, hi = bisect.bisect_left(wts, h - MAX_SAMPLE_GAP_S), bisect.bisect_right(wts, h + 3600)
        inside = wts[lo:hi]
        gap_ok = (len(inside) >= 2 and inside[0] <= h and inside[-1] >= h + 3600 - MAX_SAMPLE_GAP_S
                  and all(b - a <= MAX_SAMPLE_GAP_S for a, b in zip(inside, inside[1:])))
        enter, exit_ = switch_costs(cfg, p0)
        rows.append({"ts": h, "price": p0, "r_in": v1 - v0, "enter": enter, "exit": exit_,
                     "valid": bool(feats) and gap_ok, "f": feats})
    best = oracle(rows)
    return rows, result, best


def summarize(rows, result):
    valid = [r for r in rows if r["valid"]]
    days = len(valid) / 24
    always_in = score(rows, [1] + [None] * (len(rows) - 1))
    perfect = score(rows, [r["oracle"] for r in rows])
    print(f"hours {len(rows)} ({len(valid)} valid, {days:.1f} days), "
          f"{time.strftime('%m-%d %H:%M', time.gmtime(rows[0]['ts']))} -> "
          f"{time.strftime('%m-%d %H:%M', time.gmtime(rows[-1]['ts'] + 3600))} UTC")
    print(f"price {rows[0]['price']:.7f} -> {rows[-1]['price']:.7f} "
          f"({100 * (rows[-1]['price'] / rows[0]['price'] - 1):+.1f}%)")
    print(f"replay (always in): rewards {result['rewards_aqua']:,.0f} AQUA, in range "
          f"{100 * result['in_range']:.1f}%, {result['opens']} opens, {result['swaps']} swaps")
    pos = sum(1 for r in valid if r["r_in"] > 0)
    print(f"hours where in beats out: {pos}/{len(valid)}; mean switch cost "
          f"{sum(r['enter'] + r['exit'] for r in valid) / len(valid):,.0f} AQUA round trip")
    print(f"{'schedule':12s} {'AQUA':>10s} {'/day':>9s} {'switches':>9s} {'hours in':>9s}")
    for name, s in (("always out", {"aqua": 0.0, "switches": 0, "hours_in": 0}),
                    ("always in", always_in), ("perfect", perfect)):
        print(f"{name:12s} {s['aqua']:>10,.0f} {s['aqua'] / days:>9,.0f} "
              f"{s['switches']:>9d} {s['hours_in']:>9d}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", default=os.path.join(HERE, "data", "latest"))
    args = ap.parse_args()
    snapshot = os.path.realpath(args.snapshot)
    rows, result, _ = build(snapshot)
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "table.jsonl"), "w") as fh:
        for r in rows:
            fh.write(json.dumps(dict(r, snapshot=os.path.basename(snapshot))) + "\n")
    summarize(rows, result)


if __name__ == "__main__":
    main()
