#!/home/davek/.venvs/rpc-probe/bin/python
"""Re-centring backtest under the CURRENT reward rule (AQUA_LP.md, "Direction", step 1).

    recenter.py sweep [--era post|pool]
    recenter.py one key=value ...

The policy is the live manager's, run on replayed pool trades: one range `width_ticks` wide,
centred on the price and sized to `deploy_usd` from the wallet. Once the price has been
outside it for `recenter_grace_s`, and no re-centre happened in the last
`recenter_min_interval_s`, the range is withdrawn and re-opened centred, from whatever the
wallet then holds. Range placement and sizing call `aqua_lp_manager.centred_range` and
`size_range` themselves, so a policy that scores well here is one the live bot can run.
The `rebalance` flag tests the one thing the live bot deliberately does not do: swap the
long token for the short one when the wallet can no longer fund a range.

The book is the live one: ~$50 of the operator's AQUA (`aqua_usd`) beside claudio's USDC.
Every row's PnL is against doing nothing, i.e. holding that same AQUA and USDC, so it is
the policy's alone: in-range rewards + fees, minus the LP's price exposure, gas and swaps.
The AQUA was first planned as an XOXNO loan; XOXNO turned out not to lend AQUA
(2026-10-29), so `loan_apr` defaults to 0 and is no longer swept. With no loan, doing
nothing is not flat: it carries the AQUA's own price move, reported in the header.

Reward accrual is the contract's rule (get_rewards_info, verified 2026-10-29):
    our AQUA/s = tps * L_ours / (working_supply + L_ours), only while in range,
with tps from each `set_rewards_config` event (12-hourly since the 2026-10-06 upgrade).
The one estimated input is working_supply's history: `boost_ratio` x the pool's active
liquidity, 1.50 on 2026-10-29 (4.94e14 / 3.30e14); 1.2 and 2.0 are swept.

Eras:
  post  2026-10-06 16:01 (first set_rewards_config) -> end of data. The real regime.
  pool  2026-04-29 -> end of data: the same rule and the post-upgrade median tps applied
        to the whole pool history. Rewards before 2026-10-06 are hypothetical (the old
        rule paid differently); the point is six months of price paths, not three weeks.
"""
import json
import math
import multiprocessing
import os
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "tools"))
import aqua_lp_manager as mgr   # noqa: E402  (centred_range, size_range: the live code)
import aqua_lp_trader as lt     # noqa: E402  (amounts_for, SCALE, TICK_SPACING)

DATA = os.path.join(HERE, "data")
OUT = os.path.join(HERE, "out")
YEAR_S = 365 * 86400
LP_SHARE = 0.5            # prep.py: the protocol takes half of the 0.30% fee
UPGRADE_FIRST_CONFIG = 1791302460   # 2026-10-06 16:01, the first set_rewards_config

DEFAULTS = dict(mgr.DEFAULT_CONFIG, **{
    "era": "post",
    "aqua_usd": 50.0,         # the operator's AQUA, at the window's opening price
    "usdc": 92.60,            # claudio's USDC on 2026-10-29
    "boost_ratio": 1.5,       # working_supply / active liquidity
    "loan_apr": 0.0,          # no loan (XOXNO does not lend AQUA); kept for what-ifs
    "gas_deposit_xlm": 0.15,  # measured on this pool
    "gas_other_xlm": 0.0075,
    "xlm_usd": 0.19,
    "rebalance": False,       # swap when one side runs short (the live bot does not)
    "swap_cost": 0.006,
    "reward_mult": 1.0,       # 1.0 = the contract's formula; the live calibration goes here
})


def _jsonl(name):
    with open(os.path.join(DATA, name)) as fh:
        return [json.loads(line) for line in fh]


def tps_schedule():
    """[(from_ts, AQUA/s)] from set_rewards_config, in order."""
    out = []
    for ev in _jsonl("pool_events.jsonl"):
        if ev["topic"] == "set_rewards_config":
            out.append((ev["ts"], int(ev["body"][1]) / lt.SCALE))
    return out


def build_stream(era):
    trades = _jsonl("trades.jsonl")
    sched = tps_schedule()
    median_tps = statistics.median(t for _, t in sched)
    start = UPGRADE_FIRST_CONFIG if era == "post" else trades[0]["ts"]
    steps, i = [], 0
    for t in trades:
        if t["ts"] < start:
            continue
        while i + 1 < len(sched) and sched[i + 1][0] <= t["ts"]:
            i += 1
        tps = sched[i][1] if sched and sched[0][0] <= t["ts"] else median_tps
        steps.append((t["ts"], t["s0"], t["s1"], t["active_l"], t["fee_usd"] * LP_SHARE, tps))
    return steps


def simulate(cfg, stream, curve=None):
    cfg = dict(DEFAULTS, **cfg)
    ts0, s_start = stream[0][0], stream[0][1]
    p0 = s_start * s_start
    debt_aqua = cfg["aqua_usd"] / p0
    wallet = {"AQUA": debt_aqua, "USDC": cfg["usdc"]}
    pos = None                      # (tick_lower, tick_upper, liquidity_raw)
    out_since, last_recenter = None, -1e18
    acc = dict(rewards_aqua=0.0, fees_usd=0.0, gas_usd=0.0, swap_usd=0.0, interest_aqua=0.0)
    count = dict(opens=0, withdraws=0, swaps=0, starved_s=0.0)
    in_range_s = 0.0
    last_ts = ts0

    def gas(xlm):
        acc["gas_usd"] += xlm * cfg["xlm_usd"]
        wallet["USDC"] -= xlm * cfg["xlm_usd"]     # XLM is topped up from USDC, in effect

    def open_at(s, now):
        nonlocal pos
        price = s * s
        tick = math.floor(math.log(price) / math.log(1.0001))
        tl, tu = mgr.centred_range(tick, cfg["width_ticks"])
        aqua, usdc, value, binding = mgr.size_range(tl, tu, price, wallet, cfg)
        if value < cfg["min_usd"] and cfg["rebalance"] and binding in ("AQUA", "USDC"):
            # Swap the long side into the ratio the range needs, then size again.
            pa, pu = lt.amounts_for(1.0, tl, tu, price)
            want_aqua_frac = pa * price / (pa * price + pu)
            total = wallet["AQUA"] * price + wallet["USDC"] - cfg["wallet_keep_usdc"]
            target_aqua_usd = min(cfg["deploy_usd"], total) * want_aqua_frac
            delta = target_aqua_usd - wallet["AQUA"] * price       # +: buy AQUA
            if abs(delta) >= 1.0:
                cost = abs(delta) * cfg["swap_cost"]
                if delta > 0:
                    wallet["USDC"] -= delta
                    wallet["AQUA"] += (delta - cost) / price
                else:
                    wallet["AQUA"] += delta / price
                    wallet["USDC"] += -delta - cost
                acc["swap_usd"] += cost
                count["swaps"] += 1
                gas(cfg["gas_other_xlm"])
                aqua, usdc, value, binding = mgr.size_range(tl, tu, price, wallet, cfg)
        if value < cfg["min_usd"]:
            return False
        pa, pu = lt.amounts_for(1.0, tl, tu, price)
        pa, pu = pa / lt.SCALE, pu / lt.SCALE
        # The contract takes the binding leg in full and the other in proportion.
        liq = min(aqua / pa if pa > 0 else float("inf"), usdc / pu if pu > 0 else float("inf"))
        wallet["AQUA"] -= liq * pa
        wallet["USDC"] -= liq * pu
        pos = (tl, tu, liq)          # liquidity in raw units (amounts were raw/SCALE)
        count["opens"] += 1
        gas(cfg["gas_deposit_xlm"])
        return True

    def withdraw_at(s):
        nonlocal pos
        aqua, usdc = lt.amounts_for(pos[2], pos[0], pos[1], s * s)
        wallet["AQUA"] += aqua / lt.SCALE
        wallet["USDC"] += usdc / lt.SCALE
        pos = None
        count["withdraws"] += 1
        gas(cfg["gas_other_xlm"])

    def in_range(s):
        return pos is not None and lt.tick_sqrt(pos[0]) <= s < lt.tick_sqrt(pos[1])

    open_at(s_start, ts0)
    s_prev = s_start
    for ts, s0, s1, active_l, fee_lp, tps in stream:
        dt = ts - last_ts
        # Between trades the price is s_prev. If the re-centre condition came due in the
        # gap, act at that moment (the live manager polls every 60s), not at the next trade.
        if dt > 0:
            seg_start = last_ts
            if pos is not None and not in_range(s_prev):
                out_since = out_since if out_since is not None else last_ts
                due = max(out_since + cfg["recenter_grace_s"],
                          last_recenter + cfg["recenter_min_interval_s"])
                if due <= ts:
                    withdraw_at(s_prev)
                    if not open_at(s_prev, due):
                        count["starved_s"] += ts - due
                    last_recenter, out_since, seg_start = due, None, max(due, last_ts)
            elif pos is None:
                if open_at(s_prev, last_ts):
                    last_recenter = last_ts
                else:
                    count["starved_s"] += dt
            # Rewards and interest over the gap, at the position that held through it.
            if in_range(s_prev):
                lr = pos[2]
                ws = cfg["boost_ratio"] * active_l
                acc["rewards_aqua"] += (tps * cfg["reward_mult"] * lr / (ws + lr)
                                        * (ts - seg_start))
                in_range_s += ts - seg_start
            acc["interest_aqua"] += debt_aqua * cfg["loan_apr"] * dt / YEAR_S
        last_ts = ts

        # The trade itself: fees for the part of its path inside our range.
        if pos is not None and fee_lp > 0:
            sa, sb = lt.tick_sqrt(pos[0]), lt.tick_sqrt(pos[1])
            lo, hi = min(s0, s1), max(s0, s1)
            frac = (1.0 if sa <= s1 < sb else 0.0) if hi - lo < 1e-15 else \
                max(0.0, min(hi, sb) - max(lo, sa)) / (hi - lo)
            if frac > 0:
                fee = fee_lp * frac * pos[2] / (active_l + pos[2])
                acc["fees_usd"] += fee
                wallet["USDC"] += fee
        if pos is not None:
            if in_range(s1):
                out_since = None
            elif out_since is None:
                out_since = ts
        s_prev = s1
        if curve is not None:
            curve.append((ts, s1 * s1, in_range(s1), acc["rewards_aqua"]))

    p_end = s_prev * s_prev
    pos_aqua, pos_usdc = (lt.amounts_for(pos[2], pos[0], pos[1], p_end) if pos else (0, 0))
    aqua_held = wallet["AQUA"] + pos_aqua / lt.SCALE + acc["rewards_aqua"]
    usdc_held = wallet["USDC"] + pos_usdc / lt.SCALE
    owed = debt_aqua + acc["interest_aqua"]
    # PnL against doing nothing (wallet AQUA == loan, USDC idle), both at the closing price.
    pnl = (aqua_held - owed) * p_end + usdc_held - cfg["usdc"]
    days = (last_ts - ts0) / 86400
    lp_price = pnl - (acc["rewards_aqua"] * p_end + acc["fees_usd"] - acc["gas_usd"]
                      - acc["swap_usd"] - acc["interest_aqua"] * p_end)
    return {
        "cfg": {k: cfg[k] for k in ("era", "width_ticks", "deploy_usd", "recenter_grace_s",
                                    "recenter_min_interval_s", "boost_ratio", "loan_apr",
                                    "rebalance", "reward_mult")},
        "days": round(days, 2),
        "pnl_usd": pnl, "pnl_per_day": pnl / days,
        "rewards_aqua": acc["rewards_aqua"], "rewards_usd": acc["rewards_aqua"] * p_end,
        "fees_usd": acc["fees_usd"], "gas_usd": acc["gas_usd"], "swap_usd": acc["swap_usd"],
        "interest_usd": acc["interest_aqua"] * p_end,
        "lp_price_usd": lp_price,      # the residual: being pushed through the range
        "in_range": in_range_s / max(1, last_ts - ts0),
        "starved_frac": count["starved_s"] / max(1, last_ts - ts0),
        **{k: v for k, v in count.items() if k != "starved_s"},
        "net_aqua_end": aqua_held - owed, "price_move": p_end / (s_start * s_start) - 1,
    }


_G = {}


def _init(era):
    _G["stream"] = build_stream(era)


def _run(cfg):
    return simulate(cfg, _G["stream"])


def grid(era):
    configs = []
    for width in (60, 120, 240, 480, 960, 1920):
        for grace in (0, 300, 900, 3600):
            for rebalance in (False, True):
                configs.append(dict(era=era, width_ticks=width, recenter_grace_s=grace,
                                    recenter_min_interval_s=min(1800, grace * 2),
                                    rebalance=rebalance))
    for width in (60, 120, 240, 480, 960, 1920):
        for br in (1.2, 2.0):
            configs.append(dict(era=era, width_ticks=width, boost_ratio=br))
        for rm in (0.5, 0.0):
            configs.append(dict(era=era, width_ticks=width, reward_mult=rm))
        configs.append(dict(era=era, width_ticks=width, deploy_usd=100.0))
    return configs


def fmt(r):
    c = r["cfg"]
    return ("w=%4d grace=%5d minint=%5d reb=%-5s br=%.1f apr=%.2f rm=%.1f dep=%3.0f | "
            "PnL %+7.2f (%+6.3f/d)  rew %6.2f (%7.0f AQUA)  fees %5.2f  LP %+7.2f  gas %5.2f"
            "  swap %4.2f  int %4.2f | inR %5.1f%%  starved %4.1f%%  opens %4d" % (
                c["width_ticks"], c["recenter_grace_s"], c["recenter_min_interval_s"],
                c["rebalance"], c["boost_ratio"], c["loan_apr"], c["reward_mult"],
                c["deploy_usd"], r["pnl_usd"], r["pnl_per_day"], r["rewards_usd"],
                r["rewards_aqua"], r["fees_usd"], r["lp_price_usd"], r["gas_usd"],
                r["swap_usd"], r["interest_usd"], r["in_range"] * 100,
                r["starved_frac"] * 100, r["opens"]))


def sweep(era):
    os.makedirs(OUT, exist_ok=True)
    configs = grid(era)
    t0 = time.time()
    with multiprocessing.Pool(max(1, os.cpu_count() - 1), _init, (era,)) as pool:
        rows = pool.map(_run, configs, chunksize=2)
    path = os.path.join(OUT, "recenter_%s.txt" % era)
    with open(path, "w") as fh:
        r0 = rows[0]
        head = ("era %s: %.1f days, AQUA %+.1f%% over the window, %d configs in %.0fs\n"
                "PnL is against doing nothing (the same AQUA held, USDC idle); doing nothing"
                " itself made %+.2f USD on the $%.0f of AQUA.\n" % (
                    era, r0["days"], r0["price_move"] * 100, len(rows), time.time() - t0,
                    DEFAULTS["aqua_usd"] * r0["price_move"], DEFAULTS["aqua_usd"]))
        fh.write(head)
        fh.write("\nGRID (boost_ratio 1.5, no loan, rewards at the contract formula), best first\n")
        grid_rows = [r for c, r in zip(configs, rows) if set(c) <= {
            "era", "width_ticks", "recenter_grace_s", "recenter_min_interval_s", "rebalance"}]
        for r in sorted(grid_rows, key=lambda r: -r["pnl_usd"]):
            fh.write(fmt(r) + "\n")
        fh.write("\nSENSITIVITIES at the default policy (grace 900 / min interval 1800, no swaps)\n")
        for c, r in zip(configs, rows):
            if not set(c) <= {"era", "width_ticks", "recenter_grace_s",
                              "recenter_min_interval_s", "rebalance"}:
                fh.write(fmt(r) + "\n")
    print(open(path).read())


def one(args):
    cfg = {}
    for arg in args:
        k, v = arg.split("=", 1)
        cfg[k] = v if k == "era" else (v == "True") if v in ("True", "False") else float(v)
    if "width_ticks" in cfg:
        cfg["width_ticks"] = int(cfg["width_ticks"])
    _init(cfg.get("era", "post"))
    print(json.dumps(simulate(cfg, _G["stream"]), indent=1, default=str))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "sweep"
    if cmd == "sweep":
        sweep("pool" if "--era" in sys.argv and sys.argv[sys.argv.index("--era") + 1] == "pool"
              else "post")
    else:
        one(sys.argv[2:])
