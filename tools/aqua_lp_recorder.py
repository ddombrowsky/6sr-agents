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

It also records the inputs a training set for this strategy needs (AQUA_LP.md, "Training
data") that exist only as current values and cannot be fetched later:

  pool_samples.jsonl  every pass: liquidity_net at each initialised tick within
                      TICK_WINDOW spacings of the price, active liquidity, and the pool's
                      total raw and weighted (boosted) liquidity
  lp_samples.jsonl    hourly: every LP's ranges with their liquidity, its weighted
                      liquidity, working balance and ICE boost -- with the tick map, what
                      lets a replay say what working_supply would be at any price
  market.jsonl        hourly: the Aquarius pool stats, the AQUA/USDC market's daily
                      reward split and its vote snapshot, the vote totals
  pool_events.jsonl   hourly: the pool's event stream from stellar.expert, appended past a
                      cursor (same rows as aqua_lp/fetch.py writes; also where the LP
                      owner list comes from, kept in stream_state.json)
  tx_costs.jsonl      hourly: Horizon's fee and ledger close time for each manager tx

Each capture fails on its own: a dead API skips its row and is logged, never the others.

    aqua_lp_recorder.py --daemon [--interval S]
    aqua_lp_recorder.py --once [pool|lps|market]  print one capture (lps may build
                                                  stream_state.json; nothing else is written)
    aqua_lp_recorder.py --report [--hours H]      accrual vs model, in-range time, yield

Files in AQUA_LP_DIR (default /opt/aqua_lp): the above, and events.jsonl from the manager
(read by --report to put claims and re-centres back into the accrual).
"""
import json
import os
import sys
import time
import traceback
from pathlib import Path

import requests
from stellar_sdk import scval

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aqua_lp_trader as lt

AQUA_LP_DIR = Path(os.environ.get('AQUA_LP_DIR', '/opt/aqua_lp'))
SAMPLES_PATH = AQUA_LP_DIR / 'samples.jsonl'
EVENTS_PATH = AQUA_LP_DIR / 'events.jsonl'
POOL_PATH = AQUA_LP_DIR / 'pool_samples.jsonl'
LPS_PATH = AQUA_LP_DIR / 'lp_samples.jsonl'
MARKET_PATH = AQUA_LP_DIR / 'market.jsonl'
STREAM_PATH = AQUA_LP_DIR / 'pool_events.jsonl'
STREAM_STATE_PATH = AQUA_LP_DIR / 'stream_state.json'
COSTS_PATH = AQUA_LP_DIR / 'tx_costs.jsonl'

TICK_WINDOW = 40        # spacings each side of the price: +-2400 ticks, ~+-27%
SLOW_EVERY_S = 3600     # LPs, market, event stream, tx costs
STREAM_MAX_PAGES = 25   # per pass; a long outage catches up over several passes

# AQUA/USDC's market key in Aquarius voting (marketkeys-tracker id 20). The pool address
# is the AMM's own key; the vote is per asset pair, shared by every AMM pool on it.
MARKET_KEY = 'GDNYKQZZHPDHN3WUUD5JPOK7TKUBLHUPQ3DHRI5A4ZUWYLBG22KTZYIN'
AMM_API = 'https://amm-api.aqua.network'
REWARD_API = 'https://reward-api.aqua.network'
VOTING_API = 'https://voting-tracker.aqua.network'
EXPERT = 'https://api.stellar.expert'
# stellar.expert and the Aquarius APIs reject a default python User-Agent.
HEADERS = {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'}


def log(msg):
    print(f'{time.strftime("%Y-%m-%d %H:%M:%S")} {msg}', flush=True)


def _append(path, row):
    with path.open('a') as f:
        f.write(json.dumps(row, separators=(',', ':')) + '\n')


def _get_json(url, tries=3):
    for attempt in range(tries):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=30)
            # stellar.expert sometimes answers 200 with an empty body under load.
            if resp.status_code == 200 and resp.text.strip():
                return resp.json()
            why = f'HTTP {resp.status_code}, {len(resp.text)} bytes'
        except (requests.RequestException, ValueError) as e:
            why = repr(e)
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f'{why}: {url}')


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


def pool_sample():
    """The liquidity curve near the price. liquidity_net only changes when someone
    deposits or withdraws, but it is cheap (one batched read), and a full map every pass
    means no replay has to rebuild it from events and trust that it got every one."""
    tick, price = lt.slot0()
    centre = tick // lt.TICK_SPACING * lt.TICK_SPACING
    ticks = [centre + i * lt.TICK_SPACING for i in range(-TICK_WINDOW, TICK_WINDOW + 1)]
    infos = lt._read('get_ticks_batch', [scval.to_vec([scval.to_int32(t) for t in ticks])])
    return {
        'ts': int(time.time()), 'tick': tick, 'price': price,
        'active_liquidity': int(lt._read('get_active_liquidity', [])),
        'total_raw': int(lt._read('get_total_raw_liquidity', [])),
        'total_weighted': int(lt._read('get_total_weighted_liquidity', [])),
        'window': [ticks[0], ticks[-1]],
        'liquidity_net': {str(t): int(i['liquidity_net']) for t, i in zip(ticks, infos)
                          if int(i['liquidity_gross'])},
    }


def lp_sample(owners):
    """Every LP still holding liquidity: ranges with liquidity, and its boost. The boost
    lives in each account's ICE balance, which no pool event records, so this is the only
    way a replay learns what an LP's in-range liquidity weighs."""
    tick, _ = lt.slot0()
    lps = []
    for who in sorted(owners):
        addr = scval.to_address(who)
        snap = lt._read('get_user_position_snapshot', [addr])
        if not int(snap.get('raw_liquidity', 0)):
            continue
        ranges = []
        for r in snap.get('ranges', []):
            tl, tu = int(r['tick_lower']), int(r['tick_upper'])
            pos = lt._read('get_position', [addr, scval.to_int32(tl), scval.to_int32(tu)])
            ranges.append([tl, tu, int(pos.get('liquidity', pos.get('L', 0)))])
        info = lt._read('get_rewards_info', [addr])
        lps.append({'owner': who, 'ranges': ranges,
                    'raw': int(snap['raw_liquidity']),
                    'weighted': int(snap['weighted_liquidity']),
                    'working_balance': int(info['working_balance']),
                    'boost': int(info['boost']) / lt.SCALE})
    return {'ts': int(time.time()), 'tick': tick, 'owners_checked': len(owners), 'lps': lps}


def market_sample():
    """What decides next period's emission: the market's vote and its reward split. These
    APIs serve current values only. Each source fails into an `error` field on its own."""
    row = {'ts': int(time.time())}

    def grab(name, fn):
        try:
            row[name] = fn()
        except Exception as e:
            row[name] = {'error': repr(e)[:300]}

    grab('pool', lambda: _get_json(f'{AMM_API}/pools/{lt.POOL}/'))

    def reward():
        data = _get_json(f'{REWARD_API}/api/rewards/?page_size=200')
        for item in data.get('items', data.get('results', data)):
            mk = item['market_key']
            if {(mk['asset1_code'], mk['asset1_issuer']), (mk['asset2_code'], mk['asset2_issuer'])} \
                    == {('AQUA', lt.AQUA_ISSUER), ('USDC', lt.USDC_ISSUER)}:
                return item
        return {'error': 'AQUA/USDC not in the reward list'}
    grab('reward', reward)

    def votes():
        results = _get_json(f'{VOTING_API}/api/voting-snapshot/?market_key={MARKET_KEY}')['results']
        return results[0] if results else {'error': 'no snapshot for the market key'}
    grab('votes', votes)
    grab('vote_totals', lambda: _get_json(f'{VOTING_API}/api/voting-snapshot/stats/'))
    return row


def _jsonable(value):
    # As aqua_lp/fetch.py: big ints as exact strings, bytes as hex, addresses as strkeys.
    if isinstance(value, bool) or value is None or isinstance(value, float):
        return value
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(_jsonable(k)): _jsonable(v) for k, v in value.items()}
    if isinstance(value, str):
        return value
    return getattr(value, 'address', None) or str(value)


def _stream_state():
    """{cursor, owners}. Rebuilt from pool_events.jsonl if the state file is missing, so
    seeding is just copying aqua_lp/data/pool_events.jsonl into AQUA_LP_DIR."""
    if STREAM_STATE_PATH.exists():
        return json.loads(STREAM_STATE_PATH.read_text())
    state = {'cursor': None, 'owners': []}
    owners = set()
    if STREAM_PATH.exists():
        with STREAM_PATH.open() as f:
            for line in f:
                ev = json.loads(line)
                state['cursor'] = ev['id']
                if ev['topic'] == 'position_update':
                    owners.add(ev['args'][0])
    state['owners'] = sorted(owners)
    STREAM_STATE_PATH.write_text(json.dumps(state))
    return state


def sync_stream():
    """Append the pool's new events. Returns the LP owner list."""
    from stellar_sdk.xdr import SCVal
    state = _stream_state()
    owners = set(state['owners'])
    added = 0
    with STREAM_PATH.open('a') as out:
        for _ in range(STREAM_MAX_PAGES):
            url = f'{EXPERT}/explorer/public/contract/{lt.POOL}/events?order=asc&limit=200'
            if state['cursor']:
                url += '&cursor=' + state['cursor']
            records = _get_json(url)['_embedded']['records']
            for rec in records:
                ev = {'id': rec['id'], 'ts': rec['ts'], 'topic': rec['topics'][0],
                      'args': rec['topics'][1:],
                      'body': _jsonable(scval.to_native(SCVal.from_xdr(rec['bodyXdr'])))}
                out.write(json.dumps(ev) + '\n')
                if ev['topic'] == 'position_update':
                    owners.add(ev['args'][0])
            if records:
                state['cursor'] = records[-1]['id']
                added += len(records)
            out.flush()
            # The state is written after the rows, so a crash between the two re-appends
            # a page rather than skipping one; readers de-duplicate on `id`.
            state['owners'] = sorted(owners)
            STREAM_STATE_PATH.write_text(json.dumps(state))
            if len(records) < 200:
                break
            time.sleep(1.5)
    if added:
        log(f'event stream: +{added} events, {len(owners)} LP owners')
    return owners


def sync_tx_costs():
    """Horizon's fee and close time for each manager tx not yet costed."""
    done = {row['tx'] for row in _rows(COSTS_PATH, 0)}
    for ev in _rows(EVENTS_PATH, 0):
        tx = ev.get('tx')
        if not tx or tx in done:
            continue
        data = _get_json(f'{lt._HORIZON}/transactions/{tx}')
        _append(COSTS_PATH, {'tx': tx, 'event': ev['event'], 'decided_ts': ev['ts'],
                             'ledger': data['ledger'], 'created_at': data['created_at'],
                             'successful': data['successful'],
                             'fee_xlm': int(data['fee_charged']) / lt.SCALE})
        done.add(tx)


def _capture(name, fn):
    try:
        return fn()
    except Exception:
        log(f'{name} failed:\n' + traceback.format_exc())
        return None


def daemon(interval):
    AQUA_LP_DIR.mkdir(parents=True, exist_ok=True)
    who = lt.address()
    log(f'aqua_lp_recorder: sampling {who} every {interval}s -> {SAMPLES_PATH}, '
        f'pool every {interval}s, LPs/market/events/costs every {SLOW_EVERY_S}s')
    last_slow = 0.0
    while True:
        for path, name, fn in ((SAMPLES_PATH, 'sample', lambda: sample(who)),
                               (POOL_PATH, 'pool sample', pool_sample)):
            row = _capture(name, fn)
            if row is not None:
                _append(path, row)
        if time.time() - last_slow >= SLOW_EVERY_S:
            last_slow = time.time()
            owners = _capture('event stream', sync_stream)
            if owners is None:      # stellar.expert down: the last owner list still serves
                owners = set((_capture('stream state', _stream_state) or {}).get('owners', []))
            row = _capture('LP sample', lambda: lp_sample(owners))
            if row is not None:
                _append(LPS_PATH, row)
            row = _capture('market sample', market_sample)
            if row is not None:
                _append(MARKET_PATH, row)
            _capture('tx costs', sync_tx_costs)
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
    elif 'pool' in args:
        print(json.dumps(pool_sample(), indent=1))
    elif 'lps' in args:
        print(json.dumps(lp_sample(_stream_state()['owners']), indent=1))
    elif 'market' in args:
        print(json.dumps(market_sample(), indent=1))
    else:
        print(json.dumps(sample(lt.address()), indent=1))


if __name__ == '__main__':
    sys.exit(main())
