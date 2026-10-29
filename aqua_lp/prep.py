#!/home/davek/.venvs/rpc-probe/bin/python
"""Turn the pool's raw event stream into what backtest.py replays, and calibrate it.

    prep.py            # writes data/trades.jsonl, prints the calibration report

Three questions get answered from data rather than assumed, because each one moves the
result by more than any parameter in the sweep:

1. **What share of the 0.30% fee reaches LPs?** `trade` reports the whole fee, but the
   pool also emits `claim_protocol_fee`, so some of it never reaches a position.
   Protocol share = protocol fees claimed / trade fees charged, per token.

2. **Do rewards follow in-range liquidity or all liquidity?** A ±0.3% range is out of
   range most of the time. If AQUA rewards are paid on total position liquidity, being
   out of range costs fees only; if they are paid on *active* liquidity, it costs
   rewards too, and rewards are ~6x fees on this pool. Tested by replaying every
   position, accruing each owner's share under both rules, and asking which one makes
   the implied reward rate (claimed AQUA / accrued share-seconds) agree across owners.

3. **What does an unboosted position actually earn?** Aquarius boosts rewards for ICE
   holders, so the advertised rewards_apy is an average over boosted and unboosted
   liquidity. The per-owner implied rates show the spread.

Output rows (one per trade):
    ts, s0, s1     sqrt price (USDC per AQUA) before and after the trade
    active_l       pool active liquidity after the trade, raw units
    total_l        sum of all open positions' liquidity, raw units
    fee_usd        fee charged on the trade in USD, before the protocol cut
"""
import bisect
import collections
import json
import math
import os
import statistics
import sys

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
AQUA_SAC = "CAUIKL3IYGMERDRUN6YSCLWVAKIFG5Q4YJHUKM4S4NJZQIA3BAS6OJPK"
USDC_SAC = "CCW67TSZV3SSS2HXMBQ5JFGCKJNXKZM7UQUWUZPUTHXSTZLEO7SJMI75"
Q96 = 2 ** 96
SCALAR = 1e7   # both tokens have 7 decimals, so raw price == human price


def tick_to_sqrt(tick):
    return 1.0001 ** (tick / 2)


def load_events():
    with open(os.path.join(DATA, "pool_events.jsonl")) as fh:
        return [json.loads(line) for line in fh]


def build(events):
    trades = []
    sqrt_p, tick, active_l = None, None, 0
    pending = None                       # trade waiting for the pool_state that follows it
    positions = collections.defaultdict(int)       # (owner, tl, tu) -> raw liquidity
    total_l = 0
    fees = collections.Counter()                   # token -> raw fee charged
    protocol = collections.Counter()               # token -> raw protocol fee claimed

    # Reward replay: per owner, accrued share-seconds under both rules since last claim.
    acc_total = collections.defaultdict(float)
    acc_active = collections.defaultdict(float)
    last_ts = None
    claims = []                                    # (ts, owner, aqua, acc_total, acc_active)

    def accrue(now):
        if last_ts is None or tick is None or now <= last_ts:
            return
        dt = now - last_ts
        owner_total = collections.defaultdict(int)
        owner_active = collections.defaultdict(int)
        for (owner, tl, tu), liq in positions.items():
            if liq <= 0:
                continue
            owner_total[owner] += liq
            if tl <= tick < tu:
                owner_active[owner] += liq
        if total_l > 0:
            for owner, liq in owner_total.items():
                acc_total[owner] += dt * liq / total_l
        denom = sum(owner_active.values())
        if denom > 0:
            for owner, liq in owner_active.items():
                acc_active[owner] += dt * liq / denom

    for ev in events:
        topic, body, ts = ev["topic"], ev["body"], ev["ts"]
        accrue(ts)
        last_ts = ts
        if topic == "trade":
            token_in = ev["args"][0]
            fee_raw = int(body[2])
            fees[token_in] += fee_raw
            pending = (ts, sqrt_p, token_in, fee_raw)
        elif topic == "pool_state":
            new_sqrt = int(body[0]) / Q96
            tick, active_l = int(body[1]), int(body[2])
            if pending and pending[1] is not None:
                p_ts, s0, token_in, fee_raw = pending
                price = new_sqrt ** 2
                fee_usd = fee_raw / SCALAR * (price if token_in == AQUA_SAC else 1.0)
                trades.append({"ts": p_ts, "s0": s0, "s1": new_sqrt, "active_l": active_l,
                               "total_l": total_l, "fee_usd": fee_usd})
            pending = None
            sqrt_p = new_sqrt
        elif topic == "position_update":
            tl, tu, delta = int(body[0]), int(body[1]), int(body[2])
            key = (ev["args"][0], tl, tu)
            positions[key] += delta
            total_l += delta
            if positions[key] <= 0:
                total_l -= positions.pop(key)
        elif topic == "claim_reward":
            owner = ev["args"][1]
            claims.append((ts, owner, int(body[0]) / SCALAR,
                           acc_total.pop(owner, 0.0), acc_active.pop(owner, 0.0)))
        elif topic == "claim_protocol_fee":
            protocol[ev["args"][0]] += int(body[1])
    return trades, fees, protocol, claims


def report_rewards(claims):
    """Implied pool-wide AQUA/s per claim under each rule; the right rule agrees across
    owners. Weekly buckets so a genuine change in emissions over time is not counted as
    disagreement."""
    print("\nREWARD RULE -- implied pool AQUA/s per claim (claimed / accrued share-s)")
    print("current advertised reward_tps: 3.139 AQUA/s")
    results = {}
    for label, idx, rule in (("all liquidity (A)", 3, "total"), ("in-range only (B)", 4, "active")):
        weekly = collections.defaultdict(list)
        for c in claims:
            if c[idx] > 3600 and c[2] > 0:          # ignore claims on <1h of exposure
                weekly[c[0] // (7 * 86400)].append(c[2] / c[idx])
        spreads, medians, series = [], [], {}
        for week, rates in sorted(weekly.items()):
            series[week] = statistics.median(rates)
            if len(rates) >= 3:
                logs = [math.log(r) for r in rates]
                spreads.append(statistics.pstdev(logs))
                medians.append(statistics.median(rates))
        results[rule] = (series, statistics.median(spreads) if spreads else None)
        if spreads:
            print("  %-18s weeks=%d  median log-spread across owners=%.2f  "
                  "median implied AQUA/s=%.2f (min %.2f, max %.2f)" % (
                      label, len(spreads), statistics.median(spreads),
                      statistics.median(medians), min(medians), max(medians)))
    print("  lower spread = the rule that explains who got paid what. A spread near 0.9")
    print("  is what a 2.5x boost range alone produces, so neither rule should reach 0.")
    return results


def main():
    events = load_events()
    trades, fees, protocol, claims = build(events)
    with open(os.path.join(DATA, "trades.jsonl"), "w") as out:
        for t in trades:
            out.write(json.dumps(t) + "\n")
    first, last = trades[0]["ts"], trades[-1]["ts"]
    days = (last - first) / 86400
    print("events %d -> trades %d over %.1f days" % (len(events), len(trades), days))
    print("fee charged: AQUA %.0f, USDC %.2f;  total $%.0f (%.2f/day)" % (
        fees[AQUA_SAC] / SCALAR, fees[USDC_SAC] / SCALAR,
        sum(t["fee_usd"] for t in trades), sum(t["fee_usd"] for t in trades) / days))
    for sac, name in ((AQUA_SAC, "AQUA"), (USDC_SAC, "USDC")):
        if fees[sac]:
            print("protocol share %s: %.3f  (claimed %.0f of %.0f)" % (
                name, protocol[sac] / fees[sac], protocol[sac] / SCALAR, fees[sac] / SCALAR))
    print("(protocol fees accrue until claimed, so a share below the true cut is expected"
          " near the end of the window)")
    results = report_rewards(claims)
    # The median owner is the honest proxy for an unboosted $100 position only if most
    # owners are unboosted; the spread printed above says how far that can be off.
    for rule, (series, _) in results.items():
        with open(os.path.join(DATA, "reward_tps_%s.json" % rule), "w") as fh:
            json.dump(series, fh, indent=1)
    calib = {"protocol_share": round(protocol[AQUA_SAC] / fees[AQUA_SAC], 4),
             "median_tps": statistics.median(results["active"][0].values())}
    with open(os.path.join(DATA, "calibration.json"), "w") as fh:
        json.dump(calib, fh, indent=1)
    print("\nwrote calibration.json %s" % calib)


if __name__ == "__main__":
    main()
