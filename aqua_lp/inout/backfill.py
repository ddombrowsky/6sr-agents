#!/home/davek/.venvs/aqua-ml/bin/python
"""Estimated reward samples for 2026-10-06 -> 2026-10-29, before the recorder started.

    backfill.py [--snapshot aqua_lp/inout/data/latest] [--validate] [--ws-scale K]
        writes <snapshot>/samples_backfill.jsonl; dataset.py --backfill reads it
        --ws-scale K multiplies the backfilled working_supply by K (a sensitivity check
        on the boost level) and writes samples_backfill_x<K>.jsonl instead

The recorder's samples.jsonl starts 2026-10-29 12:00. The current reward rule started at
the 2026-10-06 upgrade (AQUA_LP.md, "CORRECTION"), and the first `set_rewards_config` came
at 10-06 16:01, so that stretch can be rebuilt from the pool's own events:

  tps            `set_rewards_config` (body[1] / 1e7): exact, and equal to the recorder's
                 r_tps to the last digit over the recorder era
  working_supply  sum over LPs of boost x the liquidity of their ranges that contain the
                 current tick, with ranges replayed from `position_update` and the tick
                 from `pool_state`. Given the true boosts this matches the recorded value
                 at a ratio of 1.000 (p5-p95, checked 2026-11-18)
  our own         0: the bot's first position_update is 2026-10-29 14:26

**The ICE boost is the one estimated input.** It is not in the event stream, and the
hourly LP pass that records it only began on 10-29. Freezing each LP at its 10-29 boost
drifted to 0.98-1.17x of the true working_supply within three weeks, so the boosts are
calibrated against what each LP was actually paid instead. For an LP with two claims
inside the window, the second pays exactly what accrued between them:

    claimed = integral of tps * b * L(t) / working_supply(t) dt

(With the true hourly boosts this holds to 1.000 in aggregate over the recorder era, and
within +-1.5% per LP; no reward_mult.) working_supply itself depends on every b, so this is
solved by fixed-point iteration from the 10-29 boosts (1.0 for an LP absent then), clipped
to the contract's [1, 2.5].

**Claims fix the boosts' ratios, not their level.** Scaling every b by k leaves every LP's
share, and so every claim, unchanged, but it moves a newcomer's share by 1/k. The level is
therefore pinned: after each iteration the claiming LPs' boosts are rescaled so their
in-range-liquidity-weighted mean stays at its value under the starting boosts.
`--validate` runs the same calibration on the recorder era, starting from the boosts at
its *end* (as the backfill must) and scores both against the recorded working_supply.

Every row written carries "backfill": true. Nothing downstream may use one in HOLDOUT.
"""
import argparse
import bisect
import collections
import json
import os
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import dataset                  # noqa: E402
import features as F            # noqa: E402

STEP_S = 300
ME = "GBTFQJ6VARJYI2C6JLPUXQ4CAKRNJF3KEYXXJ5T74DV47RSSNIJCH5VM"
BOOST_MIN, BOOST_MAX = 1.0, 2.5
ITERATIONS = 30


def load_inputs(snapshot):
    events = F.dedupe(dataset.load(snapshot, "pool_events.jsonl"))
    lps = dataset.load(snapshot, "lp_samples.jsonl")
    samples = dataset.load(snapshot, "samples.jsonl")
    return events, lps, samples


def timeline(events, t0, t1, step=STEP_S):
    """[(ts, tick, {owner: in-range liquidity})] at every step in [t0, t1), each from the
    events strictly before ts. Ranges are replayed from the pool's first event."""
    pos = collections.defaultdict(lambda: collections.defaultdict(int))
    tick, i, out = None, 0, []
    evs = [e for e in events if e["topic"] in ("position_update", "pool_state")]
    for ts in range(int(t0), int(t1), step):
        while i < len(evs) and evs[i]["ts"] < ts:
            e = evs[i]
            i += 1
            if e["topic"] == "position_update":
                lo, hi, dl = map(int, e["body"])
                pos[e["args"][0]][(lo, hi)] += dl
            else:
                tick = int(e["body"][1])
        if tick is None:
            continue
        inr = {}
        for o, rs in pos.items():
            l = sum(v for (lo, hi), v in rs.items() if lo <= tick < hi)
            if l > 0:
                inr[o] = l
        out.append((ts, tick, inr))
    return out


def tps_schedule(events):
    sched = [(e["ts"], int(e["body"][1]) / F.SCALE) for e in events
             if e["topic"] == "set_rewards_config"]
    sts = [s[0] for s in sched]
    return lambda t: sched[bisect.bisect_right(sts, t) - 1][1] if bisect.bisect_right(sts, t) else None


def working_supply(tl, boost, skip=()):
    return [sum(boost.get(o, BOOST_MIN) * l for o, l in inr.items() if o not in skip)
            for _, _, inr in tl]


def claim_intervals(events, t0, t1):
    """{owner: [(start, end, amount_aqua)]} for consecutive claims both inside [t0, t1)."""
    last, out = {}, collections.defaultdict(list)
    for e in events:
        if e["topic"] != "claim_reward" or not (t0 <= e["ts"] < t1):
            continue
        o = e["args"][1]
        if o in last:
            out[o].append((last[o], e["ts"], int(e["body"][0]) / F.SCALE))
        last[o] = e["ts"]
    return out


def calibrate(tl, tps, claims, b0):
    """Boosts that make each claiming LP's modelled accrual equal what it was paid."""
    b = dict(b0)
    ts = [x[0] for x in tl]
    rates = [tps(t) or 0.0 for t in ts]
    mass = collections.Counter()
    for _, _, inr in tl:
        for o, l in inr.items():
            mass[o] += l
    hist = []
    for _ in range(ITERATIONS):
        ws = working_supply(tl, b)
        new = dict(b)
        for o, ivs in claims.items():
            pred = 0.0
            paid = 0.0
            for s, e, amt in ivs:
                lo, hi = bisect.bisect_left(ts, s), bisect.bisect_left(ts, e)
                if hi - lo < 2:
                    continue
                share = sum(rates[k] * tl[k][2].get(o, 0) / ws[k] for k in range(lo, hi) if ws[k])
                pred += b.get(o, BOOST_MIN) * share * STEP_S
                paid += amt
            if pred > 0 and paid > 0:
                new[o] = min(BOOST_MAX, max(BOOST_MIN, b.get(o, BOOST_MIN) * paid / pred))
        # Pin the level (see the docstring): rescale the claimers to the starting mean.
        num0 = sum(b0.get(o, BOOST_MIN) * mass[o] for o in claims)
        num = sum(new.get(o, BOOST_MIN) * mass[o] for o in claims)
        if num > 0:
            for o in claims:
                new[o] = min(BOOST_MAX, max(BOOST_MIN, new.get(o, BOOST_MIN) * num0 / num))
        hist.append(max((abs(new[o] - b.get(o, BOOST_MIN)) for o in new), default=0.0))
        b = new
        if hist[-1] < 1e-4:
            break
    return b, hist


def boosts_at(lps, t):
    j = max(bisect.bisect_right([x["ts"] for x in lps], t) - 1, 0)
    return {x["owner"]: x["boost"] for x in lps[j]["lps"]}


def quant(xs):
    q = statistics.quantiles(xs, n=20)
    return " ".join(f"{q[k]:.3f}" for k in (0, 4, 9, 14, 18))


def validate(events, lps, samples):
    """Calibrate on the recorder era from its END boosts and score against the record."""
    t0, t1 = samples[0]["ts"], samples[-1]["ts"]
    tl = timeline(events, t0, t1)
    rec_ts = [s["ts"] for s in samples]
    rec = []
    for ts, _, _ in tl:
        j = bisect.bisect_right(rec_ts, ts) - 1
        s = samples[j]
        ok = ts - s["ts"] <= STEP_S and s.get("r_working_supply")
        rec.append(s["r_working_supply"] if ok else None)
    true_ws = [sum(boosts_at(lps, ts).get(o, BOOST_MIN) * l for o, l in inr.items())
               for ts, _, inr in tl]
    end = boosts_at(lps, t1)
    cal, hist = calibrate(tl, tps_schedule(events), claim_intervals(events, t0, t1), end)
    print(f"validation on the recorder era {fmt(t0)} -> {fmt(t1)} UTC, {len(tl)} steps, "
          f"calibration converged in {len(hist)} iterations (last change {hist[-1]:.5f})")
    print("ratio to recorded working_supply, p5 p25 p50 p75 p95:")
    for name, ws in (("true hourly boosts", true_ws),
                     ("frozen end boosts", working_supply(tl, end)),
                     ("claims-calibrated", working_supply(tl, cal))):
        r = [w / x for w, x in zip(ws, rec) if x]
        mae = statistics.mean(abs(v - 1) for v in r)
        print(f"  {name:20s} {quant(r)}   mean |err| {mae:.3f}")


def fmt(t):
    return time.strftime("%m-%d %H:%M", time.gmtime(t))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", default=os.path.join(HERE, "data", "latest"))
    ap.add_argument("--validate", action="store_true")
    ap.add_argument("--ws-scale", type=float, default=1.0)
    args = ap.parse_args()
    snapshot = os.path.realpath(args.snapshot)
    events, lps, samples = load_inputs(snapshot)
    if args.validate:
        validate(events, lps, samples)
        print()
    tps = tps_schedule(events)
    t0 = next(e["ts"] for e in events if e["topic"] == "set_rewards_config")
    t1 = samples[0]["ts"]
    tl = timeline(events, (t0 // STEP_S + 1) * STEP_S, t1)
    assert all(ME not in inr for _, _, inr in tl), "the bot held a range before 10-29"
    b0 = boosts_at(lps, t1)
    claims = claim_intervals(events, t0, t1)
    b, hist = calibrate(tl, tps, claims, b0)
    moved = sorted(((o, b0.get(o, BOOST_MIN), b[o]) for o in claims if o in b),
                   key=lambda x: -abs(x[2] - x[1]))
    ws_cal, ws_frozen = working_supply(tl, b), working_supply(tl, b0)
    name = ("samples_backfill.jsonl" if args.ws_scale == 1.0
            else f"samples_backfill_x{args.ws_scale:g}.jsonl")
    path = os.path.join(snapshot, name)
    n = 0
    with open(path, "w") as fh:
        for (ts, tick, _), w in zip(tl, ws_cal):
            if w <= 0 or tps(ts) is None:
                continue
            fh.write(json.dumps({"ts": ts, "tick": tick, "r_tps": tps(ts),
                                 "r_working_supply": int(w * args.ws_scale),
                                 "r_working_balance": 0,
                                 "backfill": True}) + "\n")
            n += 1
    r = [a / c for a, c in zip(ws_frozen, ws_cal) if c]
    print(f"backfill {fmt(tl[0][0])} -> {fmt(t1)} UTC: {n} rows -> {path}")
    print(f"  {sum(len(v) for v in claims.values())} claim intervals from {len(claims)} LPs, "
          f"{len(hist)} iterations (last change {hist[-1]:.5f})")
    print(f"  frozen 10-29 boosts / calibrated working_supply, p5 p25 p50 p75 p95: {quant(r)}")
    print("  largest boost changes (10-29 -> calibrated):")
    for o, a, c in moved[:8]:
        print(f"    {o[:8]}  {a:.2f} -> {c:.2f}")


if __name__ == "__main__":
    main()
