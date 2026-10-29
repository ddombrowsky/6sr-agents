#!/usr/bin/env python3
"""Read-only recorder for the AQUA/USDC concentrated-LP measurement (AQUA_LP.md, "Live").

Never signs anything and never loads a key, so it runs whether or not the manager does:
a stretch with no range open is a measurement too (accrual should be exactly zero).

Every `--interval` seconds (default 300) it appends one row to samples.jsonl with the
pool price, claudio's ranges, and the contract's own reward bookkeeping for claudio:
working_balance (in-range liquidity x boost), working_supply, tps and pending AQUA. The
question it exists to answer is whether

    pending AQUA accrued  ==  integral of  tps * working_balance / working_supply  dt

for a small unboosted range -- i.e. whether the in-range rule read off the contract is the
whole story -- and how many AQUA per dollar-day an in-range position actually earns.

    aqua_lp_recorder.py --daemon [--interval S]
    aqua_lp_recorder.py --once
    aqua_lp_recorder.py --report [--hours H]      accrual vs model, in-range time, yield

Files in AQUA_LP_DIR (default /opt/aqua_lp): samples.jsonl here, events.jsonl from the
manager (read by --report to put claims and re-centres back into the accrual).
"""
import json
import os
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aqua_lp_trader as lt

AQUA_LP_DIR = Path(os.environ.get('AQUA_LP_DIR', '/opt/aqua_lp'))
SAMPLES_PATH = AQUA_LP_DIR / 'samples.jsonl'
EVENTS_PATH = AQUA_LP_DIR / 'events.jsonl'


def log(msg):
    print(f'{time.strftime("%Y-%m-%d %H:%M:%S")} {msg}', flush=True)


def sample(who):
    tick, price = lt.slot0()
    held, raw, weighted = lt.positions(who)
    rewards = lt.reward_state(who)
    wallet = lt.balances(who)
    in_pos_usd = sum(p['value_usd'] for p in held)
    return {
        'ts': int(time.time()), 'tick': tick, 'price': price,
        'ranges': held, 'raw_liquidity': raw, 'weighted_liquidity': weighted,
        'in_range': any(p['in_range'] for p in held),
        'position_usd': round(in_pos_usd, 6),
        'wallet': wallet,
        'net_worth_usd': round(in_pos_usd + wallet['USDC'] + wallet['AQUA'] * price
                               + sum(p['fee_usdc'] + p['fee_aqua'] * price for p in held)
                               + (rewards['pending'] or 0) * price, 6),
        **{f'r_{k}': v for k, v in rewards.items()},
        # The model's instantaneous rate for this account, AQUA/s.
        'model_aqua_per_s': (rewards['tps'] * rewards['working_balance']
                             / rewards['working_supply'] if rewards['working_supply'] else 0.0),
    }


def daemon(interval):
    AQUA_LP_DIR.mkdir(parents=True, exist_ok=True)
    who = lt.address()
    log(f'aqua_lp_recorder: sampling {who} every {interval}s -> {SAMPLES_PATH}')
    while True:
        try:
            row = sample(who)
            with SAMPLES_PATH.open('a') as f:
                f.write(json.dumps(row, separators=(',', ':')) + '\n')
        except Exception:
            log('sample failed:\n' + traceback.format_exc())
        time.sleep(interval)


def _rows(path, since):
    out = []
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if row.get('ts', 0) >= since:
                out.append(row)
    return out


def report(hours):
    since = time.time() - hours * 3600
    rows = _rows(SAMPLES_PATH, since)
    events = _rows(EVENTS_PATH, since)
    if len(rows) < 2:
        print(f'fewer than 2 samples in the last {hours}h')
        return
    claimed = {e['ts']: e.get('amount') or 0 for e in events if e['event'] == 'claim'}
    model = actual = in_range_s = dollar_s = 0.0
    gaps = 0
    for a, b in zip(rows, rows[1:]):
        dt = b['ts'] - a['ts']
        if dt > 3 * 600:          # recorder was down; do not integrate across the hole
            gaps += 1
            continue
        # A re-centre (or the first open) between two samples changes the ranges. The
        # interval then belongs to the NEW position: the manager acts within a minute of
        # the earlier sample, so averaging in the old rate (0 for a first open) would
        # undercount the model by up to half an interval at every re-centre.
        ranges_a = [(p['tick_lower'], p['tick_upper']) for p in a['ranges']]
        ranges_b = [(p['tick_lower'], p['tick_upper']) for p in b['ranges']]
        if ranges_a != ranges_b:
            model += b['model_aqua_per_s'] * dt
            ref = b
        else:
            model += (a['model_aqua_per_s'] + b['model_aqua_per_s']) / 2 * dt
            ref = a
        claims = sum(v for t, v in claimed.items() if a['ts'] < t <= b['ts'])
        if a['r_pending'] is not None and b['r_pending'] is not None:
            actual += b['r_pending'] - a['r_pending'] + claims
        if ref['in_range']:
            in_range_s += dt
        dollar_s += ref['position_usd'] * dt
    span = rows[-1]['ts'] - rows[0]['ts']
    price = rows[-1]['price']
    opens = sum(1 for e in events if e['event'] == 'open')
    withdraws = sum(1 for e in events if e['event'] == 'withdraw')
    print(f'window        {hours}h requested, {span / 3600:.1f}h sampled, {len(rows)} samples, '
          f'{gaps} gap(s) skipped')
    print(f'in range      {100 * in_range_s / max(span, 1):.1f}% of the time')
    print(f'AQUA accrued  actual {actual:,.1f}   model {model:,.1f}   '
          f'actual/model {actual / model if model else float("nan"):.3f}')
    if dollar_s > 0:
        per_dollar_day = actual * price / (dollar_s / 86400)
        print(f'reward yield  ${actual * price:.4f} on ${dollar_s / max(span, 1):.2f} average '
              f'deployed = {per_dollar_day * 100:.3f}%/day, {per_dollar_day * 36500:.1f}% APR '
              f'(AQUA at {price:.7f}, gross of selling it)')
    print(f're-centres    {opens} open(s), {withdraws} withdrawal(s)')
    first, last = rows[0], rows[-1]
    print(f'net worth     ${first["net_worth_usd"]:.4f} -> ${last["net_worth_usd"]:.4f} '
          f'(both at their own time\'s AQUA price; deposits by the operator are not '
          f'netted out)')
    print(f'pool          tps {last["r_tps"]:.4f} AQUA/s, working_supply '
          f'{last["r_working_supply"]:.3e}, boost {last["r_boost"]:.2f}')


def main():
    args = sys.argv[1:]
    interval = int(args[args.index('--interval') + 1]) if '--interval' in args else 300
    if '--daemon' in args:
        daemon(interval)
    elif '--report' in args:
        report(float(args[args.index('--hours') + 1]) if '--hours' in args else 24.0)
    else:
        print(json.dumps(sample(lt.address()), indent=1))


if __name__ == '__main__':
    sys.exit(main())
