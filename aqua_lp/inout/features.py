"""Features for the AQUA/USDC in/out model, from the last WINDOW_H hours of recorder data.

Pure Python, no numpy, no stellar_sdk: the same code builds the training table
(dataset.py) and answers the live question (recommend.py), so a model never sees an input
computed two different ways.

Only two recorder files are read, and only rows that exist for every hour of the dataset:
  pool_events.jsonl  trades and pool_state (price, active liquidity, fee = volume)
  samples.jsonl      the contract's working_supply and tps (everyone else's reward weight)
"""
import bisect
import math

WINDOW_H = 12
Q96 = 2 ** 96
SCALE = 1e7
AQUA_SAC = "CAUIKL3IYGMERDRUN6YSCLWVAKIFG5Q4YJHUKM4S4NJZQIA3BAS6OJPK"
FEE = 0.003
SAMPLE_STALE_S = 900      # a sample older than this at decision time: no answer

NAMES = ["ret_1h", "ret_3h", "ret_6h", "ret_12h", "vol_1h", "vol_12h", "hl_12h", "pos_12h",
         "ntr_1h", "ntr_12h", "usd_1h", "usd_12h", "dliq_12h", "rew", "dws_12h"]


# The strategy's own position, under the fixed-range mechanics (dataset.py): whether a
# range is open, how long ago it was opened, where the price sits against it, and how
# long the price has been outside it.
STATE_NAMES = ["in", "hrs_in", "dist", "inside", "hrs_out"]
DIST_CLIP = 4.0


def tick_of(price):
    return math.floor(math.log(price) / math.log(1.0001))


def range_state(rng=None, tick=None, hours_in=0.0, hours_outside=0.0):
    """State features. rng = (tick_lower, tick_upper) of the open range, or None if out.
    dist is the price's distance from the range's centre in half-widths (+-1 = an edge),
    clipped to +-DIST_CLIP. hours_outside counts hour boundaries in a row, ending now,
    with the price outside the range (0 while inside)."""
    if rng is None:
        return {"in": 0.0, "hrs_in": 0.0, "dist": 0.0, "inside": 0.0, "hrs_out": 0.0}
    tl, tu = rng
    d = (tick - (tl + tu) / 2) / ((tu - tl) / 2)
    return {"in": 1.0, "hrs_in": math.log1p(hours_in),
            "dist": max(-DIST_CLIP, min(DIST_CLIP, d)),
            "inside": 1.0 if tl <= tick < tu else 0.0,
            "hrs_out": math.log1p(hours_outside)}


def trades_from_events(events):
    """[(ts, s0, s1, active_l, fee_usd)], one per trade, as prep.build makes them: a
    `trade` is priced by the `pool_state` that follows it. Events must be in stream order
    and de-duplicated on id."""
    out, sqrt_p, pending = [], None, None
    for ev in events:
        topic = ev["topic"]
        if topic == "trade":
            pending = (ev["ts"], sqrt_p, ev["args"][0], int(ev["body"][2]))
        elif topic == "pool_state":
            new_sqrt = int(ev["body"][0]) / Q96
            if pending and pending[1] is not None:
                ts, s0, token_in, fee_raw = pending
                fee_usd = fee_raw / SCALE * (new_sqrt ** 2 if token_in == AQUA_SAC else 1.0)
                out.append((ts, s0, new_sqrt, int(ev["body"][2]), fee_usd))
            pending, sqrt_p = None, new_sqrt
    return out


def dedupe(events):
    seen, out = set(), []
    for ev in events:
        if ev["id"] not in seen:
            seen.add(ev["id"])
            out.append(ev)
    return out


def ws_rows(samples):
    """[(ts, working_supply of everyone else, tps)] from samples.jsonl rows."""
    return [(s["ts"], s["r_working_supply"] - (s["r_working_balance"] or 0), s["r_tps"])
            for s in samples if s.get("r_working_supply")]


class Window:
    """Indexes trades and samples once, then answers compute(t) for any t."""

    def __init__(self, trades, wsr):
        self.tr = trades
        self.tts = [t[0] for t in trades]
        self.ws = wsr
        self.wts = [w[0] for w in wsr]

    def _price_at(self, t):
        i = bisect.bisect_right(self.tts, t) - 1
        return (self.tr[i][2] ** 2, self.tr[i][3]) if i >= 0 else (None, None)

    def _ws_at(self, t):
        i = bisect.bisect_right(self.wts, t) - 1
        return self.ws[i] if i >= 0 else None

    def compute(self, t):
        """Feature dict for a decision at t from data strictly before t, or None if the
        inputs are missing or stale."""
        p, liq = self._price_at(t - 1e-9)
        w = self._ws_at(t)
        w0 = self._ws_at(t - WINDOW_H * 3600)
        if p is None or w is None or w0 is None or t - w[0] > SAMPLE_STALE_S or w[1] <= 0:
            return None
        f = {}
        for h in (1, 3, 6, 12):
            ph, _ = self._price_at(t - h * 3600)
            if ph is None:
                return None
            f[f"ret_{h}h"] = math.log(p / ph)
        p12, liq12 = self._price_at(t - WINDOW_H * 3600)
        for h in (1, 12):
            lo = bisect.bisect_left(self.tts, t - h * 3600)
            hi = bisect.bisect_left(self.tts, t)
            seg = self.tr[lo:hi]
            f[f"vol_{h}h"] = math.sqrt(sum(math.log(x[2] / x[1]) ** 2 for x in seg if x[1]))
            f[f"ntr_{h}h"] = math.log1p(len(seg))
            f[f"usd_{h}h"] = math.log1p(sum(x[4] for x in seg) / FEE)
            if h == 12:
                prices = [p12] + [x[2] ** 2 for x in seg]
                lo_p, hi_p = min(prices), max(prices)
                f["hl_12h"] = math.log(hi_p / lo_p)
                f["pos_12h"] = (math.log(p / lo_p) / math.log(hi_p / lo_p)
                                if hi_p > lo_p else 0.5)
        f["dliq_12h"] = math.log(max(liq, 1) / max(liq12, 1))
        # AQUA/s per unit of in-range liquidity, the reward side of being in.
        f["rew"] = math.log(w[2] / w[1])
        f["dws_12h"] = math.log(w[1] / w0[1]) if w0[1] > 0 else 0.0
        return f
