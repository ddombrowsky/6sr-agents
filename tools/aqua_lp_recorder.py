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
                      owner list comes from, kept in stream_state.json). When stellar.expert
                      fails (it has answered 402 Payment Required since 2026-11-06), the
                      same rows come from Soroban RPC getEvents, which only reaches back
                      ~7 days: an outage longer than that is a gap, logged as one
  tx_costs.jsonl      hourly: Horizon's fee and ledger close time for each manager tx

Each capture fails on its own: a dead API skips its row and is logged, never the others.

    aqua_lp_recorder.py --daemon [--interval S]
    aqua_lp_recorder.py --once [pool|lps|market]  print one capture (lps may build
                                                  stream_state.json; nothing else is written)
    aqua_lp_recorder.py --report [--hours H]      accrual vs model, in-range time, yield
    aqua_lp_recorder.py --fund-paid [XLM] [--tx HASH] [--note TEXT]
                                                  record XLM taken out of the XLM fund
                                                  (default: its whole balance), so the
                                                  fund counts up from zero again

Files in AQUA_LP_DIR (default /opt/aqua_lp): the above, and events.jsonl from the manager
(read by --report to put claims and re-centres back into the accrual), and
fund_payouts.jsonl, the operator's ledger of XLM taken out of the XLM fund (written only by
--fund-paid; a file of its own because the manager rewrites state.json every pass).
"""
import calendar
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
# Fallback for the event stream. The public RPC keeps ~120k ledgers (7 days); our own RPC
# keeps only ~4h, too little to bridge an outage.
EVENTS_RPC = os.environ.get('AQUA_LP_EVENTS_RPC', 'https://mainnet.sorobanrpc.com')
RPC_PAGE = 1000
RPC_MAX_PAGES = 30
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


def _id_key(event_id):
    """stellar.expert's 'TOID-NNNN' as a sortable pair."""
    toid, idx = event_id.split('-')
    return int(toid), int(idx)


def _write_page(out, state, owners, rows):
    """Append one page of rows in stellar.expert's shape and advance the cursor. The state
    is written after the rows, so a crash between the two re-appends a page rather than
    skipping one; readers de-duplicate on `id`."""
    for ev in rows:
        out.write(json.dumps(ev) + '\n')
        if ev['topic'] == 'position_update':
            owners.add(ev['args'][0])
    if rows:
        state['cursor'] = rows[-1]['id']
    out.flush()
    state['owners'] = sorted(owners)
    STREAM_STATE_PATH.write_text(json.dumps(state))
    return len(rows)


def _expert_pages(out, state, owners):
    from stellar_sdk.xdr import SCVal
    added = 0
    for _ in range(STREAM_MAX_PAGES):
        url = f'{EXPERT}/explorer/public/contract/{lt.POOL}/events?order=asc&limit=200'
        if state['cursor']:
            url += '&cursor=' + state['cursor']
        records = _get_json(url)['_embedded']['records']
        added += _write_page(out, state, owners, [
            {'id': rec['id'], 'ts': rec['ts'], 'topic': rec['topics'][0],
             'args': rec['topics'][1:],
             'body': _jsonable(scval.to_native(SCVal.from_xdr(rec['bodyXdr'])))}
            for rec in records])
        if len(records) < 200:
            break
        time.sleep(1.5)
    return added


def _rpc(method, params):
    resp = requests.post(EVENTS_RPC, timeout=60,
                         json={'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
    resp.raise_for_status()
    body = resp.json()
    if 'error' in body:
        raise RuntimeError(f'{method}: {body["error"]}')
    return body['result']


def _rpc_topic(xdr):
    """A topic as stellar.expert renders it: symbols and addresses as plain strings,
    anything else as compact JSON. Checked equal to stellar.expert on 117 overlapping
    events (2026-11-08, every topic shape the pool emits in normal trading); the upgrade
    events (executable_update, 3 ever) render bytes as hex here and may differ."""
    from stellar_sdk.xdr import SCVal
    value = scval.to_native(SCVal.from_xdr(xdr))
    if isinstance(value, str):
        return value
    return getattr(value, 'address', None) or json.dumps(_jsonable(value), separators=(',', ':'))


def _rpc_row(e):
    """getEvents' event as a stellar.expert row. stellar.expert's id is the operation's
    TOID (op order counted from 1) and the event's index in the tx, padded to 4."""
    from stellar_sdk.xdr import SCVal
    toid = (e['ledger'] << 32) | (e['transactionIndex'] << 12) | (e['operationIndex'] + 1)
    topics = [_rpc_topic(t) for t in e['topic']]
    return {'id': f'{toid}-{int(e["id"].split("-")[1]):04d}',
            'ts': calendar.timegm(time.strptime(e['ledgerClosedAt'], '%Y-%m-%dT%H:%M:%SZ')),
            'topic': topics[0], 'args': topics[1:],
            'body': _jsonable(scval.to_native(SCVal.from_xdr(e['value'])))}


def _rpc_pages(out, state, owners):
    """The same rows from Soroban RPC. It keeps ~7 days, so a cursor older than its oldest
    ledger means events have been lost for good: that is logged as a gap, and the stream
    resumes from the oldest ledger it still has."""
    health = _rpc('getHealth', {})
    oldest, latest = int(health['oldestLedger']), int(health['latestLedger'])
    after = _id_key(state['cursor']) if state['cursor'] else (0, 0)
    start = after[0] >> 32
    if start < oldest:
        log(f'event stream GAP: cursor ledger {start} is older than RPC oldest {oldest}; '
            f'events between them are not recoverable from {EVENTS_RPC}')
        start = oldest
    params = {'startLedger': start,
              'filters': [{'type': 'contract', 'contractIds': [lt.POOL]}],
              'pagination': {'limit': RPC_PAGE}}
    added = 0
    for _ in range(RPC_MAX_PAGES):
        res = _rpc('getEvents', params)
        events = res.get('events') or []
        rows = [_rpc_row(e) for e in events if e.get('inSuccessfulContractCall', True)]
        added += _write_page(out, state, owners, [r for r in rows if _id_key(r['id']) > after])
        cursor = res.get('cursor')
        # Fewer than a page and the scan reached the tip: caught up. Otherwise keep going
        # from RPC's own cursor, which also moves past stretches with no pool events.
        scanned_to = int(cursor.split('-')[0]) >> 32 if cursor else latest
        if not cursor or (len(events) < RPC_PAGE and scanned_to >= latest - 1):
            break
        params = {'filters': params['filters'],
                  'pagination': {'limit': RPC_PAGE, 'cursor': cursor}}
        time.sleep(0.5)
    return added


def sync_stream(source='auto'):
    """Append the pool's new events. Returns the LP owner list. `source` is 'auto'
    (stellar.expert, then RPC for whatever it could not serve), 'expert' or 'rpc'."""
    state = _stream_state()
    owners = set(state['owners'])
    added, via = 0, 'stellar.expert'
    with STREAM_PATH.open('a') as out:
        if source in ('auto', 'expert'):
            try:
                added += _expert_pages(out, state, owners)
            except Exception as e:
                if source == 'expert':
                    raise
                log(f'event stream: stellar.expert failed ({str(e)[:120]}), using RPC')
                source = 'rpc'
        if source == 'rpc':
            via = EVENTS_RPC
            added += _rpc_pages(out, state, owners)
    if added:
        log(f'event stream: +{added} events via {via}, {len(owners)} LP owners')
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


def _asset(code, issuer):
    """'AQUA' / 'USDC' for the two tokens net_worth_usd counts, else None (XLM included:
    net worth holds none, so XLM moving in or out is not a flow it has to net)."""
    if (code, issuer) == ('AQUA', lt.AQUA_ISSUER):
        return 'AQUA'
    if (code, issuer) == ('USDC', lt.USDC_ISSUER):
        return 'USDC'
    return None


def external_flows(who, start, end, internal_txs):
    """AQUA and USDC that entered (+) or left (-) the account between start and end in
    transactions the manager did not make: operator deposits and withdrawals, airdrops,
    the operator's own swaps. Returns [(ts, asset, amount)]. Read from Horizon's payments,
    which since Protocol 20 also lists Soroban transfers as asset_balance_changes."""
    flows = []
    url = f'{lt._HORIZON}/accounts/{who}/payments?order=desc&limit=200'
    while url:
        records = _get_json(url)['_embedded']['records']
        for rec in records:
            ts = calendar.timegm(time.strptime(rec['created_at'], '%Y-%m-%dT%H:%M:%SZ'))
            if ts < start:
                return flows
            if ts > end or rec['transaction_hash'] in internal_txs:
                continue
            legs = []
            if rec['type'] == 'payment':
                legs.append((rec.get('asset_code'), rec.get('asset_issuer'),
                             rec['from'], rec['to'], rec['amount']))
            elif rec['type'] in ('path_payment_strict_send', 'path_payment_strict_receive'):
                # The source asset leaves `from` and the destination asset reaches `to`;
                # the conversion in between is the DEX. Both legs count for a swap to
                # self (from == to), which a single from->to leg would drop as src == dst.
                legs.append((rec.get('source_asset_code'), rec.get('source_asset_issuer'),
                             rec['from'], None, rec['source_amount']))
                legs.append((rec.get('asset_code'), rec.get('asset_issuer'),
                             None, rec['to'], rec['amount']))
            for c in rec.get('asset_balance_changes') or []:
                legs.append((c.get('asset_code'), c.get('asset_issuer'),
                             c.get('from'), c.get('to'), c['amount']))
            for code, issuer, src, dst, amount in legs:
                asset = _asset(code, issuer)
                if asset is None or src == dst:
                    continue
                if dst == who:
                    flows.append((ts, asset, float(amount)))
                elif src == who:
                    flows.append((ts, asset, -float(amount)))
        url = records and len(records) == 200 and \
            f'{lt._HORIZON}/accounts/{who}/payments?order=desc&limit=200' \
            f'&cursor={records[-1]["paging_token"]}'
    return flows


def tx_fees_xlm(events):
    """Fee in XLM for each manager tx, from tx_costs.jsonl or (for the last hour, which
    the recorder has not costed yet) straight from Horizon. Writes nothing."""
    costed = {row['tx']: row['fee_xlm'] for row in _rows(COSTS_PATH, 0)}
    total = 0.0
    for ev in events:
        tx = ev.get('tx')
        if not tx:
            continue
        if tx not in costed:
            costed[tx] = int(_get_json(f'{lt._HORIZON}/transactions/{tx}')['fee_charged']) / lt.SCALE
        total += costed[tx]
    return total


# What the XLM fund (manager's `xlm_fund_share`) is for: an xlm.domains name.
XLM_FUND_TARGET_USD = 10.0
FUND_PAYOUTS_PATH = AQUA_LP_DIR / 'fund_payouts.jsonl'


def fund_balance():
    """The XLM fund as a ledger: (received, paid_out, swaps, payouts). received is every
    `xlm_fund` row's xlm_received; paid_out is every --fund-paid row's xlm. The fund is
    received - paid_out. It is not read off the wallet, which also holds the gas float."""
    swaps = [e for e in _rows(EVENTS_PATH, 0) if e['event'] == 'xlm_fund' and e.get('tx')]
    payouts = _rows(FUND_PAYOUTS_PATH, 0)
    received = sum(e.get('xlm_received') or 0 for e in swaps)
    paid = sum(p['xlm'] for p in payouts)
    return received, paid, swaps, payouts


def fund_paid(args):
    """Record a payout from the XLM fund. Does not move any XLM: the operator sends it
    themselves, then runs this so the report's fund balance starts over."""
    received, paid, _, _ = fund_balance()
    balance = received - paid
    opts, amounts, i = {}, [], 0
    while i < len(args):
        if args[i] in ('--tx', '--note') and i + 1 < len(args):
            opts[args[i][2:]] = args[i + 1]
            i += 2
        else:
            amounts.append(args[i])
            i += 1
    if len(amounts) > 1:
        print(f'usage: --fund-paid [XLM] [--tx HASH] [--note TEXT]; got {amounts}',
              file=sys.stderr)
        return 2
    xlm = float(amounts[0]) if amounts else balance
    if xlm <= 0:
        print(f'nothing to record: fund balance is {balance:.7f} XLM', file=sys.stderr)
        return 1
    if xlm > balance + 1e-7:
        print(f'refused: {xlm:.7f} XLM is more than the fund balance {balance:.7f} XLM '
              f'(the rest of the wallet is the gas float)', file=sys.stderr)
        return 1
    row = {'ts': int(time.time()), 'xlm': round(xlm, 7)}
    row.update(opts)
    _append(FUND_PAYOUTS_PATH, row)
    print(f'recorded payout of {xlm:.7f} XLM; fund balance {balance:.7f} -> '
          f'{balance - xlm:.7f} XLM')
    return 0


def xlm_price():
    book = _get_json(f'{lt._HORIZON}/order_book?selling_asset_type=native'
                     f'&buying_asset_type=credit_alphanum4&buying_asset_code=USDC'
                     f'&buying_asset_issuer={lt.USDC_ISSUER}&limit=1')
    return (float(book['bids'][0]['price']) + float(book['asks'][0]['price'])) / 2


def aqua_exit_quote(aqua):
    """Best USDC out for selling `aqua` now: Aquarius' router (which sees this pool and the
    other Soroban pools) or Horizon's classic paths. Returns (usdc, venue)."""
    quotes = []
    try:
        resp = requests.post(f'{AMM_API}/api/external/v1/find-path/', headers=HEADERS,
                             json={'token_in_address': lt.AQUA_SAC,
                                   'token_out_address': lt.USDC_SAC,
                                   'amount': str(int(aqua * lt.SCALE))}, timeout=30)
        data = resp.json()
        if data.get('success'):
            quotes.append((int(data['amount']) / lt.SCALE, 'Aquarius'))
    except (requests.RequestException, ValueError, KeyError) as e:
        log(f'Aquarius quote failed: {e!r}')
    try:
        paths = _get_json(f'{lt._HORIZON}/paths/strict-send?source_asset_type=credit_alphanum4'
                          f'&source_asset_code=AQUA&source_asset_issuer={lt.AQUA_ISSUER}'
                          f'&source_amount={aqua:.7f}'
                          f'&destination_assets=USDC:{lt.USDC_ISSUER}')['_embedded']['records']
        if paths:
            quotes.append((max(float(p['destination_amount']) for p in paths), 'Horizon'))
    except (RuntimeError, KeyError) as e:
        log(f'Horizon quote failed: {e!r}')
    if not quotes:
        raise RuntimeError('no AQUA->USDC quote from either venue')
    return max(quotes)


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
    swaps = [e for e in events if e['event'] == 'swap' and e.get('amounts')]
    if swaps:
        # Cost against the pool's price when the manager decided: what was sold, less
        # what came back, both at that price. Net worth already carries it; this is
        # the number recenter.py's `swap_cost` stands in for.
        sold = sum(abs(min(e['amounts'][0] * e['price'], e['amounts'][1])) for e in swaps)
        cost = -sum(e['amounts'][0] * e['price'] + e['amounts'][1] for e in swaps)
        print(f'swaps         {len(swaps)}, ${sold:.2f} sold, cost ${cost:.4f} = '
              f'{100 * cost / sold if sold else 0:.3f}% of notional vs the pool price')
    first, last = rows[0], rows[-1]
    print(f'net worth     ${first["net_worth_usd"]:.4f} -> ${last["net_worth_usd"]:.4f} '
          f'(AQUA, USDC, ranges and pending rewards, each at its own time\'s pool price)')
    change = last['net_worth_usd'] - first['net_worth_usd']
    who = lt.address()
    pnl = None
    try:
        internal = {e['tx'] for e in _rows(EVENTS_PATH, 0) if e.get('tx')}
        flows = external_flows(who, first['ts'], last['ts'], internal)
        # Each flow is valued at the pool price of the sample nearest it, as net worth is.
        price_at = lambda t: min(rows, key=lambda r: abs(r['ts'] - t))['price']
        flow_usd = sum(amt * (price_at(t) if asset == 'AQUA' else 1.0)
                       for t, asset, amt in flows)
        net = {a: sum(amt for _, x, amt in flows if x == a) for a in ('AQUA', 'USDC')}
        print(f'flows in/out  {net["AQUA"]:+,.1f} AQUA, {net["USDC"]:+,.4f} USDC = '
              f'${flow_usd:+.4f} over {len(flows)} transfer(s) the manager did not make '
              f'(deposits, airdrops, the operator\'s own swaps)')
        # AQUA sold into the XLM fund leaves net worth (which holds no XLM) by design:
        # it is set aside, not lost, so it counts as a flow out at its decision price.
        fund_usd = -sum(e['amounts'][0] * e['price'] for e in events
                        if e['event'] == 'xlm_fund' and e.get('amounts'))
        pnl = change - flow_usd + fund_usd
        print(f'p&l at mid    ${change:+.4f} net worth change - ${flow_usd:+.4f} flows '
              f'+ ${fund_usd:.4f} to the XLM fund = ${pnl:+.4f}')
    except Exception as e:
        print(f'flows         unavailable ({e!r:.200}); p&l not computed')
    try:
        fees = tx_fees_xlm(events)
        xlm = xlm_price()
        fees_usd = fees * xlm
        print(f'tx fees       {fees:.4f} XLM over {sum(1 for e in events if e.get("tx"))} tx(s) '
              f'= ${fees_usd:.4f} at XLM {xlm:.4f} (paid in XLM, which net worth leaves out)')
    except Exception as e:
        fees_usd = None
        print(f'tx fees       unavailable ({e!r:.200})')
    # The manager never swaps, so the only swap the strategy owes is the one that turns
    # its AQUA back into USDC. Net worth marks that AQUA at mid; this is the haircut.
    aqua_held = (last['wallet']['AQUA'] + (last['r_pending'] or 0)
                 + sum(p['aqua'] + p['fee_aqua'] for p in last['ranges']))
    try:
        usdc_out, venue = aqua_exit_quote(aqua_held)
        exit_usd = aqua_held * price - usdc_out
        print(f'exit cost     ${exit_usd:.4f} to sell all {aqua_held:,.0f} AQUA held '
              f'(${aqua_held * price:.4f} at mid, ${usdc_out:.4f} via {venue}); '
              f'a one-off, not per window')
    except Exception as e:
        exit_usd = None
        print(f'exit cost     unavailable ({e!r:.200})')
    if pnl is not None and fees_usd is not None:
        line = f'net p&l       ${pnl - fees_usd:+.4f} after fees'
        if exit_usd is not None:
            line += f', ${pnl - fees_usd - exit_usd:+.4f} if the AQUA were sold now'
        print(line)
    received, paid, fund, payouts = fund_balance()
    if fund:
        balance = received - paid
        in_window = sum(e.get('xlm_received') or 0 for e in fund if e['ts'] >= since)
        # Swaps since the last payout are the ones the current balance is made of.
        start = max((p['ts'] for p in payouts), default=0)
        current = [e for e in fund if e['ts'] > start] if payouts else fund
        first = current[0]['ts'] if current else start
        try:
            value = balance * xlm_price()
            usd = f'${value:.4f}'
            pct = (f', {100 * value / XLM_FUND_TARGET_USD:.0f}% of the '
                   f'${XLM_FUND_TARGET_USD:.0f} domain target')
        except Exception:
            usd, pct = '$?', ''
        print(f'xlm fund      {balance:.4f} XLM = {usd} over {len(current)} swap(s) since '
              f'{time.strftime("%Y-%m-%d", time.gmtime(first))}{pct}; '
              f'+{in_window:.4f} XLM in this window')
        if payouts:
            print(f'fund paid out {paid:.4f} XLM over {len(payouts)} payout(s), last '
                  f'{time.strftime("%Y-%m-%d", time.gmtime(start))}; '
                  f'{received:.4f} XLM received in all')
    else:
        try:
            share = json.loads((AQUA_LP_DIR / 'config.json').read_text()).get('xlm_fund_share', 0)
            mstate = json.loads((AQUA_LP_DIR / 'state.json').read_text())
        except Exception:
            share, mstate = 0, {}
        if share:
            nxt = time.strftime('%Y-%m-%d %H:%M UTC',
                                time.gmtime(mstate.get('last_claim', 0) + 86400))
            print(f'xlm fund      0 XLM yet; {share:.0%} of each claim goes to it, next claim '
                  f'due {nxt}, {mstate.get("xlm_fund_owed_aqua", 0):.1f} AQUA owed')
    print(f'pool          tps {last["r_tps"]:.4f} AQUA/s, working_supply '
          f'{last["r_working_supply"]:.3e}, boost {last["r_boost"]:.2f}')


def main():
    args = sys.argv[1:]
    interval = int(args[args.index('--interval') + 1]) if '--interval' in args else 300
    if '--daemon' in args:
        daemon(interval)
    elif '--report' in args:
        report(float(args[args.index('--hours') + 1]) if '--hours' in args else 24.0)
    elif '--fund-paid' in args:
        return fund_paid(args[args.index('--fund-paid') + 1:])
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
