#!/home/davek/.venvs/rpc-probe/bin/python
"""Phase 1 of AQUA_LP.md: Blend-funded USDC/AQUA concentrated LP vs. its baselines.

    backtest.py sweep [--era pool|year]     # the parameter grid, one row per config
    backtest.py one  key=value ...          # one config, with its equity curve written out

The strategy, as specified in the brief and sized to the mm-stable live account:

  * ~$100 of collateral (XLM and/or EURC) in BLNT v3 Fixed, plus an AQUA tranche the
    operator already holds, so the first position needs no swap.
  * First position: a range centred on the price, funded by the tranche's AQUA and
    borrowed USDC.
  * A position the price has left *upwards* is all USDC: withdraw it and repay debt.
  * When the price is below every open position (all of them are AQUA), borrow and open a
    new USDC-only range directly beneath the price -- a resting buy. The positions above
    stay where they are and sell back to USDC if the price returns.
  * Sizing on those down-steps: martingale (base x mult^k), fixed (base), or stop (only
    when nothing is open, i.e. never add to a losing ladder).
  * Risk: no borrow that would take the health factor below `hf_floor`; total debt
    capped at `max_debt`; below a hard floor half-way to 1.0, close the most underwater
    positions and sell their AQUA to repay; below 1.0, liquidation.

Two eras, kept separate because only one of them is real:

  pool  2026-04-29 -> now. Replays every trade in the actual pool: fee share from the
        pool's own active liquidity after each trade, rewards from the per-week emission
        rate recovered from claims (prep.py). This is the result.
  year  2025-09-24 -> now on hourly Horizon closes. Before the pool existed there is no
        volume, liquidity or emission to replay, so those are carried at their pool-era
        medians, scaled with price. It is a stress test of the debt rules through a
        -68% decline, not an estimate of what fees would have been.

Everything is in human units (USDC per AQUA); our liquidity is converted to the pool's
raw units (x1e7, both tokens having 7 decimals) only to compare it with active_l.
"""
import json
import math
import multiprocessing
import os
import statistics
import sys
import time

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out")
YEAR_S = 365 * 86400
RAW = 1e7
TICK_SPACING = 60
LOG_TICK = math.log(1.0001)
POOL_CREATED = 1777477964
ADVERTISED_TPS = 3.139   # reward_tps from the AMM API on 2026-10-28, AQUA/s pool-wide

DEFAULTS = {
    "era": "pool",
    "width": 0.01,          # half-width of each range as a fraction of price
    "collateral_usd": 100.0,
    "xlm_frac": 0.5,        # share of collateral held as XLM, the rest EURC
    "tranche_usd": 50.0,    # AQUA the operator brings (~$50 per the operator)
    "tranche_mode": "ladder",   # ladder: surplus AQUA rests in sell ranges above the
                                # price; hold: surplus AQUA just sits in the wallet
    "step_usd": 10.0,       # base size of each new range
    "rule": "martingale",   # martingale | fixed | stop
    "mult": 1.5,
    "hf_floor": 1.5,
    "max_debt": 60.0,
    # prep.py's replay of every claim: rewards follow position *liquidity* whether or not
    # the position is in range (paid/predicted 0.83-1.30 across in-range quintiles under
    # that rule, against 1.0-16x under in-range-only), and owners of 60-120 tick ranges
    # were paid 0.69x pro-rata. 0.7 is that haircut; 1.0 / 0.5 / 0 are swept.
    "reward_mult": 0.7,
    "reward_rule": "total",    # total (all liquidity, the evidence) | active (in range)
    "borrow_apr": None,     # None = read off the pool's curve at our utilization
    "swap_cost": 0.006,     # AQUA<->USDC: 0.30% pool fee plus impact at this size
    "tx_deposit_xlm": 0.15,     # measured: deposit_liquidity fee_charged
    "tx_other_xlm": 0.0075,     # measured: withdraw / claim; borrow and repay assumed alike
    "sell_rewards_s": 86400,    # claim and sell accrued AQUA rewards this often
    "rearm": True,          # after everything has sold out above, start again below
}

C_FACTOR = {"XLM": 0.75, "EURC": 0.95}
L_FACTOR_USDC = 0.95


# ------------------------------------------------------------------------------ data

def _jsonl(name):
    with open(os.path.join(DATA, name)) as fh:
        return [json.loads(line) for line in fh]


def _hourly(name):
    return {r["ts"] // 3600: float(r["close"]) for r in _jsonl(name)}


class Marks:
    """Forward-filled hourly closes."""

    def __init__(self, name):
        self.by_hour = _hourly(name)
        self.first = min(self.by_hour)
        self.cache = {}

    def at(self, ts):
        hour = ts // 3600
        if hour in self.cache:
            return self.cache[hour]
        h = hour
        while h not in self.by_hour and h > self.first:
            h -= 1
        value = self.by_hour.get(h) or self.by_hour[self.first]
        self.cache[hour] = value
        return value


def reward_tps_series(rule):
    """Weekly pool-wide AQUA/s recovered from claims by prep.py under `rule`, else {}."""
    path = os.path.join(DATA, "reward_tps_%s.json" % rule)
    if os.path.exists(path):
        with open(path) as fh:
            return {int(k): v for k, v in json.load(fh).items()}
    return {}


def build_stream(era, rule="active"):
    """List of steps (ts, s0, s1, active_l, total_l, fee_usd_lp, tps). fee_usd_lp is after
    the protocol's cut; s0 -> s1 is the sqrt-price path the step's volume traversed."""
    calib = json.load(open(os.path.join(DATA, "calibration.json")))
    lp_share = 1.0 - calib["protocol_share"]
    weekly = reward_tps_series(rule)

    def tps_at(ts):
        return weekly.get(ts // (7 * 86400), calib.get("median_tps", ADVERTISED_TPS))

    trades = _jsonl("trades.jsonl")
    steps = [(t["ts"], t["s0"], t["s1"], t["active_l"], t["total_l"],
              t["fee_usd"] * lp_share, tps_at(t["ts"])) for t in trades]
    if era == "pool":
        return steps

    # Year: hourly Horizon closes up to the pool's first trade, then the real trades.
    # Depth is carried as active_l * s (USD-like) and hourly fees as a fraction of price,
    # both at their pool-era medians -- see the module docstring for why this is a
    # stress test and not an estimate.
    by_hour = {}
    for ts, s0, s1, active_l, total_l, fee, tps in steps:
        h = by_hour.setdefault(ts // 3600, [0.0, s1, active_l, total_l])
        h[0] += fee
        h[1], h[2], h[3] = s1, active_l, total_l
    depth = statistics.median(a * s for _, s, a, _ in by_hour.values())
    depth_total = statistics.median(t * s for _, s, _, t in by_hour.values())
    fee_per_price = statistics.median(f / (s * s) for f, s, _, _ in by_hour.values())
    tps0 = statistics.median(tps for *_, tps in steps)
    aqua = _jsonl("bars_AQUA_USDC.jsonl")
    pre, prev = [], None
    for bar in aqua:
        if bar["ts"] >= trades[0]["ts"]:
            break
        s = math.sqrt(float(bar["close"]))
        if prev is not None:
            pre.append((bar["ts"], prev, s, depth / s, depth_total / s,
                        fee_per_price * s * s, tps0))
        prev = s
    return pre + steps


# ------------------------------------------------------------------- liquidity math

def tick_of(price):
    return math.floor(math.log(price) / LOG_TICK)


def snap_down(tick):
    return tick // TICK_SPACING * TICK_SPACING


def sqrt_at(tick):
    return 1.0001 ** (tick / 2)


def width_ticks(width):
    """Total range width in ticks for a half-width, never below one spacing (0.6%)."""
    raw = math.log((1 + width) / (1 - width)) / LOG_TICK
    return max(TICK_SPACING, int(round(raw / TICK_SPACING)) * TICK_SPACING)


class Position:
    # `touched`: the price has been inside the range, so it holds AQUA it bought. Only a
    # touched position that the price then leaves upwards is a completed round trip; an
    # untouched resting buy sitting under the price is all USDC from the moment it opens.
    __slots__ = ("sa", "sb", "liq", "opened", "touched", "kind")

    def __init__(self, sa, sb, liq, opened, touched=False, kind="buy"):
        self.sa, self.sb, self.liq, self.opened = sa, sb, liq, opened
        self.touched, self.kind = touched, kind

    def amounts(self, s):
        if s <= self.sa:
            return self.liq * (1 / self.sa - 1 / self.sb), 0.0
        if s >= self.sb:
            return 0.0, self.liq * (self.sb - self.sa)
        return self.liq * (1 / s - 1 / self.sb), self.liq * (s - self.sa)

    def value(self, s):
        aqua, usdc = self.amounts(s)
        return aqua * s * s + usdc

    def frac_in_range(self, s0, s1):
        lo, hi = (s0, s1) if s0 <= s1 else (s1, s0)
        if hi - lo < 1e-15:
            return 1.0 if self.sa <= s1 < self.sb else 0.0
        overlap = min(hi, self.sb) - max(lo, self.sa)
        return max(0.0, overlap) / (hi - lo)


# ------------------------------------------------------------------- blend

def blend_curve():
    snap = json.load(open(os.path.join(DATA, "blend_fixed.json")))
    usdc = snap["reserves"]["USDC"]
    cfg, data = usdc["config"], usdc["data"]
    supply = int(data["b_supply"]) * int(data["b_rate"]) / 1e12 / RAW
    debt = int(data["d_supply"]) * int(data["d_rate"]) / 1e12 / RAW
    return {k: int(cfg[k]) / RAW for k in ("util", "r_base", "r_one", "r_two", "r_three")} | {
        "ir_mod": int(data["ir_mod"]) / RAW, "supply": supply, "debt": debt}


def borrow_apr(curve, our_debt):
    """interest.rs::calc_accrual at today's ir_mod with our debt added. ir_mod is held,
    not drifted: with the pool below target it would drift *down* if left alone."""
    util = min(1.0, (curve["debt"] + our_debt) / curve["supply"])
    target = curve["util"]
    if util <= target:
        base = util / target * curve["r_one"] + curve["r_base"]
        return base * curve["ir_mod"]
    if util <= 0.95:
        base = (util - target) / (0.95 - target) * curve["r_two"] + curve["r_one"] + curve["r_base"]
        return base * curve["ir_mod"]
    return ((util - 0.95) / 0.05 * curve["r_three"]
            + curve["ir_mod"] * (curve["r_two"] + curve["r_one"] + curve["r_base"]))


# ------------------------------------------------------------------- simulation

class Book:
    def __init__(self, cfg, xlm_px, eur_px, s, aqua_tranche):
        self.cfg = cfg
        col = cfg["collateral_usd"]
        self.xlm = col * cfg["xlm_frac"] / xlm_px
        self.eurc = col * (1 - cfg["xlm_frac"]) / eur_px
        self.debt = 0.0
        self.usdc = 0.0
        self.aqua = aqua_tranche
        self.reward_aqua = 0.0
        self.positions = []
        self.pnl = dict(fees=0.0, rewards=0.0, interest=0.0, tx=0.0, swap=0.0)
        self.count = dict(opens=0, closes=0, delevers=0, liquidations=0, borrow_capped=0)
        self.dead = False

    def coll_eff(self, xlm_px, eur_px):
        return self.xlm * xlm_px * C_FACTOR["XLM"] + self.eurc * eur_px * C_FACTOR["EURC"]

    def hf(self, xlm_px, eur_px, extra_debt=0.0):
        debt = self.debt + extra_debt
        return float("inf") if debt <= 1e-9 else self.coll_eff(xlm_px, eur_px) / (debt / L_FACTOR_USDC)

    def equity(self, s, xlm_px, eur_px):
        return (self.xlm * xlm_px + self.eurc * eur_px + self.usdc - self.debt
                + (self.aqua + self.reward_aqua) * s * s
                + sum(p.value(s) for p in self.positions))

    def tx(self, xlm, xlm_px):
        self.pnl["tx"] += xlm * xlm_px
        self.usdc -= xlm * xlm_px

    def repay(self):
        pay = min(self.usdc, self.debt)
        if pay > 0:
            self.usdc -= pay
            self.debt -= pay

    def borrow(self, want, xlm_px, eur_px):
        """Borrow up to `want`, inside max_debt and the health-factor floor."""
        cfg = self.cfg
        room = cfg["max_debt"] - self.debt
        hf_room = self.coll_eff(xlm_px, eur_px) * L_FACTOR_USDC / cfg["hf_floor"] - self.debt
        got = max(0.0, min(want, room, hf_room))
        if got < want - 1e-9:
            self.count["borrow_capped"] += 1
        if got < 1.0:
            return 0.0
        self.debt += got
        self.usdc += got
        self.tx(cfg["tx_other_xlm"], xlm_px)
        return got

    def sell_aqua(self, amount, s):
        proceeds = amount * s * s * (1 - self.cfg["swap_cost"])
        self.pnl["swap"] += amount * s * s * self.cfg["swap_cost"]
        self.usdc += proceeds
        return proceeds


def simulate(cfg, stream, marks_xlm, marks_eur, curve, curve_out=None):
    cfg = dict(DEFAULTS, **cfg)
    ts0, s_start = stream[0][0], stream[0][1]
    xlm0, eur0 = marks_xlm.at(ts0), marks_eur.at(ts0)
    tranche = cfg["tranche_usd"] / (s_start * s_start)
    book = Book(cfg, xlm0, eur0, s_start, tranche)
    wt = width_ticks(cfg["width"])

    def open_centred(s, ts, xlm_px, eur_px):
        tick = tick_of(s * s)
        tl = snap_down(tick - wt // 2)
        tu = tl + wt
        if not (sqrt_at(tl) < s < sqrt_at(tu)):
            tu = tl + wt + TICK_SPACING
        sa, sb = sqrt_at(tl), sqrt_at(tu)
        # Size from whichever leg binds: half the base step in USDC, or the tranche.
        liq_usdc = (cfg["step_usd"] / 2) / (s - sa)
        liq_aqua = book.aqua / (1 / s - 1 / sb) if book.aqua > 0 else 0.0
        liq = min(liq_usdc, liq_aqua)
        if liq <= 0:
            return open_below(s, ts, 0, xlm_px, eur_px)
        need = liq * (s - sa)
        if book.borrow(need - book.usdc, xlm_px, eur_px) <= 0 and book.usdc < need:
            # No borrowing allowed (max_debt=0): the tranche alone, in AQUA-only ranges
            # stacked from the next tick boundary up. The no-debt farming baseline.
            if cfg["tranche_mode"] == "ladder":
                open_sell_ladder(snap_down(tick) + TICK_SPACING, s, ts, xlm_px)
            return False
        book.usdc -= need
        book.aqua -= liq * (1 / s - 1 / sb)
        book.positions.append(Position(sa, sb, liq, ts, touched=True))
        book.count["opens"] += 1
        book.tx(cfg["tx_deposit_xlm"], xlm_px)
        if cfg["tranche_mode"] == "ladder":
            open_sell_ladder(tu, s, ts, xlm_px)
        return True

    def open_sell_ladder(tick_from, s, ts, xlm_px):
        """Stack the surplus tranche in AQUA-only ranges directly above the first one."""
        # Equal AQUA chunks worth step_usd at today's price. Sizing each at its own higher
        # price shrinks the chunks geometrically, and with wide ranges a small step never
        # exhausts the tranche.
        tl = tick_from
        chunk = cfg["step_usd"] / (s * s)
        for _ in range(20):
            if book.aqua * s * s < 1.0:
                break
            sa, sb = sqrt_at(tl), sqrt_at(tl + wt)
            aqua = min(book.aqua, chunk)
            book.aqua -= aqua
            book.positions.append(Position(sa, sb, aqua / (1 / sa - 1 / sb), ts, kind="sell"))
            book.count["opens"] += 1
            book.tx(cfg["tx_deposit_xlm"], xlm_px)
            tl += wt

    def open_below(s, ts, k, xlm_px, eur_px):
        if cfg["rule"] == "stop" and k > 0:
            return False
        size = cfg["step_usd"] * (cfg["mult"] ** k if cfg["rule"] == "martingale" else 1.0)
        if book.usdc < size:
            book.borrow(size - book.usdc, xlm_px, eur_px)
        size = min(size, book.usdc)
        if size < 1.0:
            return False
        tu = snap_down(tick_of(s * s))
        tl = tu - wt
        sa, sb = sqrt_at(tl), sqrt_at(tu)
        book.usdc -= size
        book.positions.append(Position(sa, sb, size / (sb - sa), ts))
        book.count["opens"] += 1
        book.tx(cfg["tx_deposit_xlm"], xlm_px)
        return True

    open_centred(s_start, ts0, xlm0, eur0)

    eq0 = book.equity(s_start, xlm0, eur0)
    peak, max_dd, worst = eq0, 0.0, None
    in_range_s, last_ts, last_sell = 0.0, ts0, ts0
    min_hf, max_debt_seen = float("inf"), 0.0
    curve_every, next_curve = 3600, ts0
    apr_fixed = cfg["borrow_apr"]

    for ts, s0, s1, active_l, total_l, fee_lp, tps in stream:
        dt = ts - last_ts
        last_ts = ts
        xlm_px, eur_px = marks_xlm.at(ts), marks_eur.at(ts)
        p = s1 * s1

        if dt > 0 and not book.dead:
            apr = apr_fixed if apr_fixed is not None else borrow_apr(curve, book.debt)
            interest = book.debt * math.expm1(apr * dt / YEAR_S)
            book.debt += interest
            book.pnl["interest"] += interest
            # Rewards for the interval just ended, at the position set that held through it.
            if cfg["reward_mult"] > 0 and book.positions:
                rate = tps * cfg["reward_mult"] * dt
                for pos in book.positions:
                    lr = pos.liq * RAW
                    if cfg["reward_rule"] == "active":
                        if pos.sa <= s0 < pos.sb:
                            book.reward_aqua += rate * lr / (active_l + lr)
                    else:
                        book.reward_aqua += rate * lr / (total_l + lr)
            if any(pos.sa <= s0 < pos.sb for pos in book.positions):
                in_range_s += dt

        if not book.dead:
            for pos in book.positions:
                frac = pos.frac_in_range(s0, s1)
                if frac > 0 and fee_lp > 0:
                    lr = pos.liq * RAW
                    fee = fee_lp * frac * lr / (active_l + lr)
                    book.usdc += fee
                    book.pnl["fees"] += fee

            if ts - last_sell >= cfg["sell_rewards_s"] and book.reward_aqua > 0:
                gross = book.reward_aqua * p
                book.pnl["rewards"] += gross
                book.sell_aqua(book.reward_aqua, s1)
                book.reward_aqua = 0.0
                book.tx(cfg["tx_other_xlm"], xlm_px)
                last_sell = ts

            # Step 4: anything the price has entered and then left upwards is all USDC --
            # take it, repay. An untouched resting buy the price has run away from by more
            # than a range width is stale: cancel it so step 5 can re-place it nearer.
            stale = sqrt_at(wt)
            lo, hi = min(s0, s1), max(s0, s1)
            keep = []
            for pos in book.positions:
                if hi >= pos.sa and lo < pos.sb:
                    pos.touched = True
                if (pos.touched and s1 >= pos.sb) or (
                        pos.kind == "buy" and not pos.touched and s1 > pos.sb * stale):
                    _, usdc = pos.amounts(s1)
                    book.usdc += usdc
                    book.count["closes"] += 1
                    book.tx(cfg["tx_other_xlm"], xlm_px)
                else:
                    keep.append(pos)
            book.positions = keep
            book.repay()

            # Step 5: the price is beneath the whole ladder (or there is no ladder and
            # rearm is on) -> borrow and rest a new buy directly under it.
            # k counts buys the price has fallen into; the sell ladder above is not debt.
            if book.positions:
                if s1 < min(pos.sa for pos in book.positions):
                    k = sum(1 for pos in book.positions if pos.kind == "buy")
                    open_below(s1, ts, k, xlm_px, eur_px)
            elif cfg["rearm"]:
                open_below(s1, ts, 0, xlm_px, eur_px)
            book.repay()

            # Risk controls.
            hf = book.hf(xlm_px, eur_px)
            if hf < 1.0:
                book.count["liquidations"] += 1
                for pos in book.positions:
                    aqua, usdc = pos.amounts(s1)
                    book.usdc += usdc
                    book.sell_aqua(aqua, s1)
                book.positions = []
                book.sell_aqua(book.aqua + book.reward_aqua, s1)
                book.aqua = book.reward_aqua = 0.0
                book.repay()
                if book.debt > 0:
                    # Blend's auction pays the liquidator a discount; ~10% of the debt
                    # taken from collateral, EURC first since it is the stable leg.
                    seize = book.debt * 1.10
                    take_e = min(book.eurc * eur_px, seize)
                    book.eurc -= take_e / eur_px
                    book.xlm -= (seize - take_e) / xlm_px
                    book.debt = 0.0
                book.dead = True
            elif hf < 1 + (cfg["hf_floor"] - 1) / 2:
                book.count["delevers"] += 1
                book.positions.sort(key=lambda q: q.sa, reverse=True)
                while book.positions and book.hf(xlm_px, eur_px) < cfg["hf_floor"]:
                    pos = book.positions.pop(0)
                    aqua, usdc = pos.amounts(s1)
                    book.usdc += usdc
                    book.sell_aqua(aqua, s1)
                    book.tx(cfg["tx_other_xlm"] * 2, xlm_px)
                    book.repay()
            min_hf = min(min_hf, book.hf(xlm_px, eur_px))
            max_debt_seen = max(max_debt_seen, book.debt)

        eq = book.equity(s1, xlm_px, eur_px)
        if eq > peak:
            peak = eq
        dd = 1 - eq / peak
        if dd > max_dd:
            max_dd, worst = dd, ts
        if curve_out is not None and ts >= next_curve:
            curve_out.append((ts, eq, p, xlm_px, book.debt, len(book.positions)))
            next_curve = ts + curve_every

    ts_end, s_end = stream[-1][0], stream[-1][2]
    xlm_e, eur_e = marks_xlm.at(ts_end), marks_eur.at(ts_end)
    eq_end = book.equity(s_end, xlm_e, eur_e)
    days = (ts_end - ts0) / 86400
    # What the collateral and the untouched tranche did on their own; everything else
    # (the LP's price exposure, assignment, the AQUA it ended holding) is the residual.
    hold = book_hold_value(cfg, xlm0, eur0, xlm_e, eur_e, s_start, s_end)
    return {
        "cfg": {k: cfg[k] for k in ("era", "width", "xlm_frac", "rule", "hf_floor",
                                    "max_debt", "step_usd", "tranche_usd", "tranche_mode",
                                    "reward_mult",
                                    "reward_rule", "borrow_apr")},
        "days": round(days, 1),
        "equity0": eq0, "equity": eq_end, "ret": eq_end / eq0 - 1,
        "vs_hold": eq_end - hold,
        "max_dd": max_dd, "worst_ts": worst,
        "in_range": in_range_s / max(1, ts_end - ts0),
        **{k: round(v, 4) for k, v in book.pnl.items()},
        **book.count,
        "min_hf": min_hf, "max_debt_seen": max_debt_seen,
        "debt_end": book.debt, "open_end": len(book.positions),
    }


def book_hold_value(cfg, xlm0, eur0, xlm1, eur1, s0, s1):
    col = cfg["collateral_usd"]
    return (col * cfg["xlm_frac"] * xlm1 / xlm0 + col * (1 - cfg["xlm_frac"]) * eur1 / eur0
            + cfg["tranche_usd"] * (s1 * s1) / (s0 * s0))


# ------------------------------------------------------------------- baselines

def baselines(cfg, stream, marks_xlm, marks_eur, curve):
    """Hold, leveraged spot AQUA (lump and dip-ladder), and the stable-pair LP, all on
    the same collateral, tranche, health-factor floor and debt cap as the strategy."""
    cfg = dict(DEFAULTS, **cfg)
    ts0, s0 = stream[0][0], stream[0][1]
    ts1, s1 = stream[-1][0], stream[-1][2]
    xlm0, eur0, xlm1, eur1 = marks_xlm.at(ts0), marks_eur.at(ts0), marks_xlm.at(ts1), marks_eur.at(ts1)
    p0, p1 = s0 * s0, s1 * s1
    years = (ts1 - ts0) / YEAR_S
    hold = book_hold_value(cfg, xlm0, eur0, xlm1, eur1, s0, s1)
    eq0 = cfg["collateral_usd"] + cfg["tranche_usd"]
    out = {"hold": hold / eq0 - 1}

    def leveraged(ladder):
        col = cfg["collateral_usd"]
        xlm, eurc = col * cfg["xlm_frac"] / xlm0, col * (1 - cfg["xlm_frac"]) / eur0
        aqua, debt, last_buy, k = cfg["tranche_usd"] / p0, 0.0, None, 0
        peak, max_dd, dead = eq0, 0.0, False
        step = math.exp(-2 * cfg["width"])

        def buy(usd, p, xlm_px, eur_px):
            nonlocal aqua, debt
            hf_room = (xlm * xlm_px * .75 + eurc * eur_px * .95) * .95 / cfg["hf_floor"] - debt
            usd = max(0.0, min(usd, cfg["max_debt"] - debt, hf_room))
            if usd >= 1.0:
                debt += usd
                aqua += usd * (1 - cfg["swap_cost"]) / p
                return True
            return False

        last_ts = ts0
        for ts, _, s, *_ in stream:
            p, xlm_px, eur_px = s * s, marks_xlm.at(ts), marks_eur.at(ts)
            if dead:
                continue
            apr = cfg["borrow_apr"] if cfg["borrow_apr"] is not None else borrow_apr(curve, debt)
            debt *= math.exp(apr * (ts - last_ts) / YEAR_S)
            last_ts = ts
            if last_buy is None:
                buy(cfg["step_usd"], p, xlm_px, eur_px)
                last_buy = p
            elif ladder and p <= last_buy * step:
                size = cfg["step_usd"] * (cfg["mult"] ** k if cfg["rule"] == "martingale" else 1)
                if cfg["rule"] != "stop" and buy(size, p, xlm_px, eur_px):
                    k += 1
                last_buy = p
            coll = xlm * xlm_px * .75 + eurc * eur_px * .95
            if debt > 0 and coll / (debt / .95) < 1 + (cfg["hf_floor"] - 1) / 2:
                # Same hard-floor rule as the strategy: sell AQUA to get back to the floor.
                target = coll * .95 / cfg["hf_floor"]
                sell_usd = min(aqua * p * (1 - cfg["swap_cost"]), debt - target)
                aqua -= sell_usd / (p * (1 - cfg["swap_cost"]))
                debt -= sell_usd
                if coll / (max(debt, 1e-9) / .95) < 1.0:
                    dead = True
            eq = xlm * xlm_px + eurc * eur_px + aqua * p - debt
            peak = max(peak, eq)
            max_dd = max(max_dd, 1 - eq / peak)
        eq = xlm * xlm1 + eurc * eur1 + aqua * p1 - debt
        return eq / eq0 - 1, max_dd

    out["lev_spot_lump"], out["lev_spot_lump_dd"] = leveraged(False)
    out["lev_spot_ladder"], out["lev_spot_ladder_dd"] = leveraged(True)

    # Stable pair: borrow one step, swap half to EURC, LP at the USDC/EURC concentrated
    # pool's advertised APY (0.55% fees + 3.96% AQUA, AMM API 2026-10-28). No event
    # history was pulled for it; at these numbers it is a carry trade against the borrow.
    stable_apy = (0.0055 + 0.0396 * cfg["reward_mult"])
    apr = cfg["borrow_apr"] if cfg["borrow_apr"] is not None else borrow_apr(curve, cfg["step_usd"])
    usd = cfg["step_usd"]
    stable = (hold + usd * (stable_apy - apr) * years - usd * 0.5 * 0.002
              + usd * 0.5 * (eur1 / eur0 - 1))
    out["stable_lp"] = stable / eq0 - 1
    return out


# ------------------------------------------------------------------- driver

_G = {}


def _init(era, rule="active"):
    _G["stream"] = {}
    for r in ("active", "total"):
        _G["stream"][r] = build_stream(era, r)
    _G["xlm"] = Marks("bars_XLM_USDC.jsonl")
    _G["eur"] = Marks("bars_EURC_USDC.jsonl")
    _G["curve"] = blend_curve()


def _run(cfg):
    stream = _G["stream"][cfg.get("reward_rule", "active")]
    return simulate(cfg, stream, _G["xlm"], _G["eur"], _G["curve"])


def grid(era):
    base = {"era": era}
    configs = []
    for width in (0.003, 0.01, 0.02, 0.05, 0.10):
        for rule in ("martingale", "fixed", "stop"):
            for hf in (1.3, 1.5, 2.0):
                for xf in (0.0, 0.5, 1.0):
                    configs.append(dict(base, width=width, rule=rule, hf_floor=hf, xlm_frac=xf))
    # Sensitivities around the default, per the brief.
    for rm in (1.0, 0.5, 0.0):
        for width in (0.003, 0.01, 0.02, 0.05, 0.10):
            configs.append(dict(base, width=width, reward_mult=rm))
    for apr in (0.10, 0.15):
        for width in (0.003, 0.01, 0.02, 0.05, 0.10):
            configs.append(dict(base, width=width, borrow_apr=apr))
    for width in (0.003, 0.01, 0.02, 0.05, 0.10):
        configs.append(dict(base, width=width, reward_rule="active", reward_mult=1.0))
        configs.append(dict(base, width=width, tranche_mode="hold"))
        for step in (5.0, 20.0):
            configs.append(dict(base, width=width, step_usd=step))
        for md in (30.0, 100.0):
            configs.append(dict(base, width=width, max_debt=md))
        for swap in (0.003, 0.015):
            configs.append(dict(base, width=width, swap_cost=swap))
    return configs


def sweep(era):
    os.makedirs(OUT, exist_ok=True)
    configs = grid(era)
    t0 = time.time()
    with multiprocessing.Pool(max(1, os.cpu_count() - 1), _init, (era,)) as pool:
        rows = pool.map(_run, configs, chunksize=4)
    _init(era)
    base_rows = {}
    for cfg in configs:
        key = (cfg.get("xlm_frac", 0.5), cfg.get("hf_floor", 1.5), cfg.get("rule", "martingale"),
               cfg.get("width", 0.01), cfg.get("reward_mult", 0.7), cfg.get("borrow_apr"))
        if key not in base_rows:
            base_rows[key] = baselines(cfg, _G["stream"]["active"], _G["xlm"], _G["eur"],
                                       _G["curve"])
    for cfg, row in zip(configs, rows):
        key = (cfg.get("xlm_frac", 0.5), cfg.get("hf_floor", 1.5), cfg.get("rule", "martingale"),
               cfg.get("width", 0.01), cfg.get("reward_mult", 0.7), cfg.get("borrow_apr"))
        row["baselines"] = base_rows[key]
    path = os.path.join(OUT, "sweep_%s.jsonl" % era)
    with open(path, "w") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")
    print("%d configs in %.0fs -> %s" % (len(rows), time.time() - t0, path))


def one(args):
    cfg = {}
    for arg in args:
        k, v = arg.split("=", 1)
        cfg[k] = v if k in ("era", "rule", "reward_rule", "tranche_mode") else (
            None if v == "None" else (v == "True") if v in ("True", "False") else float(v))
    era = cfg.get("era", "pool")
    _init(era)
    curve = []
    stream = _G["stream"][cfg.get("reward_rule", "active")]
    row = simulate(cfg, stream, _G["xlm"], _G["eur"], _G["curve"], curve_out=curve)
    row["baselines"] = baselines(cfg, stream, _G["xlm"], _G["eur"], _G["curve"])
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "curve.json"), "w") as fh:
        json.dump(curve, fh)
    print(json.dumps(row, indent=1, default=str))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "sweep"
    if cmd == "sweep":
        era = "year" if "--era" in sys.argv and sys.argv[sys.argv.index("--era") + 1] == "year" else "pool"
        sweep(era)
    else:
        one(sys.argv[2:])
