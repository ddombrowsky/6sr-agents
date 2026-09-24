#!/usr/bin/env python3
"""Are stable_maker's parameters right for the market it is quoting into?

Nothing retunes the maker's config on its own (STABLE_PLAN.md: no evolutionary loop, and
the offline sweep needs weeks of recorded data). This is the stopgap: a read-only report
over the last N hours that says, in plain terms, when a parameter has gone stale. It was
written the day a 3bp offset -- right at the touch when chosen -- was being out-bid by
0.2bp within minutes, and $463 of taker sells went past without one reaching us.

Built only from files that are already being written:
  STABLE_DIR/networth.jsonl   one row per maker pass: external mid and touch, our inner
                              quotes, balances, score
  STABLE_DIR/fills.jsonl      one row per maker fill
  STABLE_DIR/config.json      the parameters being judged
  the pair's trade tape       dex_trades' cache, kept current by stable_recorder

What it measures, per side:
  FLOW      taker volume on the tape vs the volume that reached our offers
  POSITION  how often our inner quote was the best on the book, and how far behind when not
  MARKOUT   edge at fill, and where the mid went 1, 5 and 15 minutes later. A fill whose
            mid then moves against us was picked off; the net number is what the fill
            was actually worth
  SPREAD    the external spread's range against offset_bp
  INVENTORY how one-sided the account has been

    stable_report.py              the last 24 hours
    stable_report.py --hours 6
"""
import bisect
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import dex_trades
import stable_maker as sm

MARKOUTS_MIN = (1, 5, 15)
# Warning thresholds. Deliberately blunt: these decide whether a line gets printed, not
# anything the bot does.
MIN_FLOW_USD = 100.0          # tape volume on a side before "no fills" means anything
MIN_TOP_SHARE = 0.5           # fraction of passes our inner quote should be the best
MIN_MARKOUT_FILLS = 10        # sized fills on a side before its markout is worth a warning
# Fills worth less than this are dust: other bots routinely take 0.0001 of an offer, and
# on the first live night they were ~90% of the fill count and ~0% of the money. Counted,
# but left out of the edge and markout numbers, which are weighted by USD over the rest.
DUST_FILL_USD = 0.10
ONE_SIDED = 0.8               # |imbalance| treated as one-sided
ONE_SIDED_HOURS = 3.0


def _read_jsonl(path, since):
    out = []
    try:
        with path.open() as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if row.get('t', 0) >= since:
                    out.append(row)
    except FileNotFoundError:
        pass
    return out


def _pct(values, q):
    if not values:
        return None
    values = sorted(values)
    return values[min(len(values) - 1, int(q * len(values)))]


def _wmean(pairs):
    """USD-weighted mean of (value, usd) pairs."""
    total = sum(w for _, w in pairs)
    return sum(v * w for v, w in pairs) / total if total else None


def _fmt(value, spec='+.2f', none='  n/a'):
    return none if value is None else format(value, spec)


class _Mids:
    """The external mid series the maker logged, for looking up the mid after a fill."""

    def __init__(self, rows):
        pairs = sorted((r['t'], r['mid']) for r in rows if r.get('mid'))
        self.ts = [t for t, _ in pairs]
        self.mids = [m for _, m in pairs]

    def at_or_after(self, t, max_gap_s=180):
        i = bisect.bisect_left(self.ts, t)
        if i < len(self.ts) and self.ts[i] - t <= max_gap_s:
            return self.mids[i]
        return None


def _imbalance(row):
    base, quote, mid = row.get('base') or 0.0, row.get('quote') or 0.0, row.get('mid') or 1.0
    total = base * mid + quote
    return (base * mid - quote) / total if total else 0.0


def report(hours=24.0):
    now = time.time()
    since = now - hours * 3600
    cfg = sm.load_config()
    state = sm._read_json(sm.STATE_PATH) or {}
    # Markouts need rows AFTER the window's fills, and the window's first score needs the
    # row just before it, so the mid series is read a little wider than the window.
    rows_all = _read_jsonl(sm.NETWORTH_PATH, since - 3600)
    rows = [r for r in rows_all if r['t'] >= since]
    fills = _read_jsonl(sm.FILLS_PATH, since)
    tape = [r for r in dex_trades.read_cache(cfg['base'], cfg['quote']) if r.get('t', 0) >= since]
    mids = _Mids(rows_all)

    lines, warnings = [], []
    add = lines.append
    add(f'stable_maker report, last {hours:g}h '
        f'({time.strftime("%Y-%m-%d %H:%M", time.gmtime(since))} to '
        f'{time.strftime("%H:%M", time.gmtime(now))} UTC)')
    add(f'config: offset {cfg["offset_bp"]:g}bp  step {cfg["step_bp"]:g}bp  '
        f'levels {len(cfg["sizes"])}  tolerance {cfg["requote_tolerance_bp"]:g}bp  '
        f'skew {cfg["inventory_skew_bp"]:g}bp  depeg band {cfg["depeg_band_bp"]:g}bp')
    if not rows:
        add('')
        add('no maker passes in this window -- is stable_maker running?')
        return '\n'.join(lines)

    # --- account -------------------------------------------------------------------
    first, last = rows[0], rows[-1]
    add('')
    add('ACCOUNT')
    add(f'  value ${last["value"]:.4f}   score {last["score"]:+.4f} '
        f'({last["score"] - first["score"]:+.4f} in window)   '
        f'spread capture {last["spread_capture_usd"]:+.4f} '
        f'({last["spread_capture_usd"] - first["spread_capture_usd"]:+.4f} in window)')
    add(f'  fees ${last["fees_usd"]:.6f}   net deposits ${last["flows_usd"]:+.4f}   '
        f'passes {len(rows)}')
    imbs = [_imbalance(r) for r in rows]
    add(f'  inventory now {last.get("base") or 0:.4f} base / {last.get("quote") or 0:.4f} '
        f'quote, imbalance {imbs[-1]:+.2f} (range {min(imbs):+.2f} to {max(imbs):+.2f}; '
        f'-1 all quote, +1 all base)')
    if state.get('halted'):
        warnings.append(f'HALTED on a depeg at {state["halted"]} -- nothing is being quoted; '
                        f'`stable_maker.py --resume` clears it')

    # --- market spread vs offset ----------------------------------------------------
    touched = [r for r in rows if r.get('ext_bid') and r.get('ext_ask')]
    add('')
    add('SPREAD (external book, ours removed)')
    if touched:
        spreads = [(r['ext_ask'] - r['ext_bid']) / r['mid'] * 1e4 for r in touched]
        half = [s / 2 for s in spreads]
        add(f'  spread bp  p10 {_pct(spreads, .1):.2f}  p50 {_pct(spreads, .5):.2f}  '
            f'p90 {_pct(spreads, .9):.2f}   (half-spread p50 {_pct(half, .5):.2f} vs '
            f'offset {cfg["offset_bp"]:g})')
        if cfg['offset_bp'] >= _pct(half, .5):
            warnings.append(f'offset_bp {cfg["offset_bp"]:g} is at or outside the median '
                            f'half-spread ({_pct(half, .5):.2f}bp): the inner quotes sit at '
                            f'or behind the touch most of the time')
    else:
        add('  (no touch data yet -- rows written before the maker logged it)')

    # --- per side: flow, position, markouts -------------------------------------------
    for side, taker, label in (('bid', 'sell', 'BIDS'), ('ask', 'buy', 'ASKS')):
        add('')
        add(label)
        quoted = [r for r in rows if r.get(f'our_{side}')]
        side_fills = [f for f in fills if f.get('side') == side]
        sized = [f for f in side_fills if (f.get('quote') or 0) >= DUST_FILL_USD]
        dust = len(side_fills) - len(sized)
        flow = sum(r.get('c') or 0 for r in tape if r.get('s') == taker)
        ours = sum(f.get('quote') or 0 for f in side_fills)
        share = ours / flow * 100 if flow else None
        add(f'  flow      taker {taker}s ${flow:,.2f}; reached us ${ours:,.2f} '
            f'({_fmt(share, ".1f")}%) in {len(sized)} fill(s)'
            + (f', plus {dust} dust fill(s) under ${DUST_FILL_USD:.2f}' if dust else ''))
        if not quoted and not side_fills:
            add(f'  not quoted in this window')
            continue

        with_touch = [r for r in quoted if r.get(f'ext_{side}')]
        if with_touch:
            if side == 'bid':
                behind = [(r['ext_bid'] - r['our_bid']) / r['mid'] * 1e4 for r in with_touch]
            else:
                behind = [(r['our_ask'] - r['ext_ask']) / r['mid'] * 1e4 for r in with_touch]
            top = sum(1 for b in behind if b <= 0) / len(behind)
            lagging = [b for b in behind if b > 0]
            add(f'  position  best on the book in {top * 100:.0f}% of {len(behind)} passes'
                + (f'; when not, median {_pct(lagging, .5):.2f}bp behind' if lagging else ''))
            if top < MIN_TOP_SHARE:
                warnings.append(f'inner {side} was the best on the book in only {top * 100:.0f}% '
                                f'of passes -- being out-quoted; lower offset_bp')
        if quoted and flow >= MIN_FLOW_USD and not sized:
            warnings.append(f'no {side} fills while ${flow:,.0f} of taker {taker}s traded')

        if sized:
            sign = 1 if side == 'bid' else -1       # a rising mid is good for a bid we filled
            edge = _wmean([(f['edge_bp'], f['quote']) for f in sized
                           if f.get('edge_bp') is not None])
            parts = [f'edge at fill {_fmt(edge)}bp']
            net5 = None
            for minutes in MARKOUTS_MIN:
                drifts = []
                for f in sized:
                    later = mids.at_or_after(f['t'] + minutes * 60)
                    if later is not None and f.get('mid'):
                        drifts.append((sign * (later - f['mid']) / f['mid'] * 1e4, f['quote']))
                drift = _wmean(drifts)
                net = None if drift is None or edge is None else edge + drift
                if minutes == 5:
                    net5 = net
                parts.append(f'+{minutes}m drift {_fmt(drift)} net {_fmt(net)}')
            add('  markout   ' + '   '.join(parts) + '   (bp, USD-weighted, + is ours)')
            if len(sized) >= MIN_MARKOUT_FILLS and net5 is not None and net5 < 0:
                warnings.append(f'{side} fills are worth {net5:+.2f}bp five minutes later on '
                                f'average: being picked off; widen offset_bp')

    # --- inventory --------------------------------------------------------------------
    cutoff = now - ONE_SIDED_HOURS * 3600
    recent = [_imbalance(r) for r in rows if r['t'] >= cutoff]
    if (rows[0]['t'] <= cutoff and recent and cfg['inventory_skew_bp'] == 0
            and all(abs(x) >= ONE_SIDED for x in recent)):
        warnings.append(f'inventory has been one-sided (|imbalance| >= {ONE_SIDED}) for '
                        f'{ONE_SIDED_HOURS:g}h+ with no skew; consider inventory_skew_bp')

    add('')
    if warnings:
        add('WARNINGS')
        lines.extend(f'  - {w}' for w in warnings)
    else:
        add('no warnings')
    return '\n'.join(lines)


if __name__ == '__main__':
    hours = 24.0
    if '--hours' in sys.argv:
        hours = float(sys.argv[sys.argv.index('--hours') + 1])
    print(report(hours))
