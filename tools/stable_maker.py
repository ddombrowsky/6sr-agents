#!/usr/bin/env python3
"""A standalone market maker for a stable pair (STABLE_PLAN.md). PYUSD/USDC to start.

Live-only, one instance per account, no evolutionary loop: parameters live in a config
file an operator tunes by hand. If this process is running, it is quoting real money.

Each pass, in order:
  1. confirm trustlines to both tokens, and read the account
  2. read our resting offers on the pair -- the order state lives on chain, so a restart
     simply picks up whatever is resting
  3. compute the center from the EXTERNAL book (ours removed). If the external mid is
     outside depeg_band_bp of 1.0, cancel everything on the pair and latch halted; only
     `--resume` clears it. Nothing re-quotes into a depeg on its own
  4. build the desired ladder and diff it against what is resting, replacing only what
     drifted past the re-quote tolerance, in an order that cannot self-cross
  5. submit the whole diff as ONE transaction (stable_trader.apply_orders)
  6. account: page Horizon for new trades, payments and fees since the last pass, and
     append a net-worth row

Stopping the process leaves offers resting, by design; step 3 runs first on the next start.

SCORE. net worth now - net worth at start - net deposits - fees, where net worth is both
tokens marked at the external mid (quote at 1), deposits/withdrawals are read from
Horizon's payment history, and fees are XLM fee_charged valued at the XLM price when
seen. The XLM balance itself is left out so XLM's price swings on the reserve do not
swamp a few cents of spread. Realized spread capture (per maker fill, edge against the
mid at the pass the fill was seen) is recorded separately -- it is the number to judge
parameters by, since the score also moves with inventory.

Files, all in STABLE_DIR (default /opt/stable, outside every watched git repo):
  config.json    the parameters; re-read every pass, so edits apply without a restart
  state.json     starting point, Horizon cursors, running totals, halt latch
  networth.jsonl one row per pass
  fills.jsonl    one row per maker fill

    stable_maker.py              run forever
    stable_maker.py --once       one pass
    stable_maker.py --dry-run    one pass that prints the orders and submits nothing
    stable_maker.py --status     print state and the latest net-worth row
    stable_maker.py --orders     list our open offers: sizes, and the price both ways
    stable_maker.py --resume     clear the depeg latch
"""
import calendar
import fcntl
import json
import os
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import assets
import stable_trader as st

STABLE_DIR = Path(os.environ.get('STABLE_DIR', '/opt/stable'))
CONFIG_PATH = STABLE_DIR / 'config.json'
STATE_PATH = STABLE_DIR / 'state.json'
NETWORTH_PATH = STABLE_DIR / 'networth.jsonl'
FILLS_PATH = STABLE_DIR / 'fills.jsonl'
LOCK_PATH = STABLE_DIR / '.lock'

_HORIZON = 'https://horizon.stellar.org'
_TIMEOUT = 20
_PAGE = 200
# A level smaller than this is left out of the ladder rather than quoted. It is what keeps
# a one-sided inventory (all quote, no base yet) from asking for zero-size offers, which
# Stellar reads as a cancel.
MIN_ORDER_USD = 1.0
# Horizon's synthetic offer ids (>= 2^62) mark the side that took liquidity. See
# dex_trades._SYNTHETIC_OFFER_ID.
_SYNTHETIC_OFFER_ID = 1 << 62

DEFAULT_CONFIG = {
    'base': 'PYUSD',                  # a stable_trader.KNOWN_ASSETS name, or CODE:ISSUER
    'quote': 'USDC',
    'center_source': 'mid',           # 'mid' (external book) or 'fixed'
    'center': 1.0,                    # used when center_source is 'fixed'
    'offset_bp': 3.0,                 # center to the first level
    'step_bp': 3.0,                   # between levels
    'sizes': [1, 1, 1],               # per-level weights, inner to outer; len = levels
    'inventory_skew_bp': 0.0,         # center shift at full imbalance; 0 disables
    'depeg_band_bp': 50.0,            # |external mid - 1| that pulls everything
    'requote_tolerance_bp': 1.0,      # price drift before an offer is replaced
    'requote_size_pct': 25.0,         # size drift before an offer is replaced
    'deploy_fraction': 0.8,           # share of each token's balance put into orders
    'xlm_floor': 2.0,                 # below this spendable XLM, no new offers
    'interval_s': 60,
}


def log(msg):
    print(f'{time.strftime("%Y-%m-%d %H:%M:%S")} {msg}', flush=True)


def _read_json(path, default=None):
    try:
        return json.loads(path.read_text())
    except Exception:
        return default


def _write_json(path, value):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value, indent=2))
    tmp.replace(path)


def _append(path, row):
    with path.open('a') as f:
        f.write(json.dumps(row, separators=(',', ':')) + '\n')


# --- config ---------------------------------------------------------------------------

def _spec(name):
    return st.KNOWN_ASSETS.get(name) or assets.normalize(name)


def validate_config(cfg):
    """(config with base/quote resolved to specs, None) or (None, reason)."""
    merged = {**DEFAULT_CONFIG, **(cfg or {})}
    try:
        merged['base'], merged['quote'] = st.check_pair(_spec(merged['base']),
                                                        _spec(merged['quote']))
        for key in ('center', 'offset_bp', 'step_bp', 'inventory_skew_bp', 'depeg_band_bp',
                    'requote_tolerance_bp', 'requote_size_pct', 'deploy_fraction',
                    'xlm_floor', 'interval_s'):
            merged[key] = float(merged[key])
        sizes = [float(w) for w in merged['sizes']]
    except (KeyError, TypeError, ValueError) as e:
        return None, f'bad config: {e}'
    per_side = st.MAX_OPEN_OFFERS // 2
    checks = [
        (merged['center_source'] in ('mid', 'fixed'), "center_source must be 'mid' or 'fixed'"),
        (abs(merged['center'] - 1.0) * 1e4 < merged['depeg_band_bp'],
         'center must be inside depeg_band_bp of 1.0'),
        (merged['offset_bp'] > 0, 'offset_bp must be > 0'),
        (merged['step_bp'] >= 0, 'step_bp must be >= 0'),
        (1 <= len(sizes) <= per_side and all(w > 0 for w in sizes),
         f'sizes must be 1-{per_side} positive weights'),
        (merged['inventory_skew_bp'] >= 0, 'inventory_skew_bp must be >= 0'),
        (0 < merged['depeg_band_bp'] <= st.HARD_BAND_BP,
         f'depeg_band_bp must be in (0, {st.HARD_BAND_BP}]'),
        (merged['requote_tolerance_bp'] >= 0 and merged['requote_size_pct'] >= 0,
         'requote tolerances must be >= 0'),
        (0 < merged['deploy_fraction'] <= 1, 'deploy_fraction must be in (0, 1]'),
        (merged['xlm_floor'] >= st.MIN_XLM_BUFFER,
         f'xlm_floor must be >= {st.MIN_XLM_BUFFER}'),
        (merged['interval_s'] >= 10, 'interval_s must be >= 10'),
    ]
    for ok, reason in checks:
        if not ok:
            return None, reason
    merged['sizes'] = sizes
    return merged, None


def load_config(previous=None):
    """The current config. On first run writes DEFAULT_CONFIG. An invalid edit keeps
    `previous` (if any) rather than stopping the bot -- a typo should not strand quotes."""
    if not CONFIG_PATH.exists():
        _write_json(CONFIG_PATH, DEFAULT_CONFIG)
        log(f'wrote default config to {CONFIG_PATH}')
    cfg, reason = validate_config(_read_json(CONFIG_PATH, {}))
    if cfg is None:
        if previous is None:
            raise SystemExit(f'{CONFIG_PATH}: {reason}')
        log(f'{CONFIG_PATH}: {reason}; keeping the previous config')
        return previous
    return cfg


# --- the ladder -----------------------------------------------------------------------

def external_mid(ext):
    if not ext['bids'] or not ext['asks']:
        return None
    return (ext['bids'][0][0] + ext['asks'][0][0]) / 2


def desired_ladder(cfg, center, acct, ext):
    """{'bid': [(price, amount)], 'ask': [...]}, inner level first, amounts in base.

    Sized from TOTAL balances (resting liabilities included), because every resting offer
    is about to be replaced by one of these. The skew shifts the whole ladder away from
    the heavy side: long base lowers both sides, so asks fill sooner and bids later.
    """
    base_bal = st.balance(acct, cfg['base']) or 0.0
    quote_bal = st.balance(acct, cfg['quote']) or 0.0
    total = base_bal * center + quote_bal
    imbalance = (base_bal * center - quote_bal) / total if total > 0 else 0.0
    skewed = center * (1 - cfg['inventory_skew_bp'] * imbalance / 1e4)

    weights = cfg['sizes']
    wsum = sum(weights)
    out = {'bid': [], 'ask': []}
    for i, w in enumerate(weights):
        dist = (cfg['offset_bp'] + i * cfg['step_bp']) / 1e4
        bid, ask = round(skewed * (1 - dist), 7), round(skewed * (1 + dist), 7)
        # Post-only, decided here so the trader's refusal is a backstop rather than a
        # line in every pass's log.
        bid_amount = cfg['deploy_fraction'] * quote_bal * w / wsum / bid
        ask_amount = cfg['deploy_fraction'] * base_bal * w / wsum
        if (not ext['asks'] or bid < ext['asks'][0][0]) and bid_amount * bid >= MIN_ORDER_USD:
            out['bid'].append((bid, bid_amount))
        if (not ext['bids'] or ask > ext['bids'][0][0]) and ask_amount * ask >= MIN_ORDER_USD:
            out['ask'].append((ask, ask_amount))
    return out, imbalance


def diff_orders(cfg, desired, resting, allow_new=True, force=False):
    """The orders that turn `resting` into `desired`, in a safe submission order.

    Levels are paired inner-to-outer by rank. An offer is replaced only when its price
    moved more than requote_tolerance_bp or its size more than requote_size_pct (a
    partial fill shrinks it, so this is also what refills). `force` drops both to a hair:
    the tolerances exist to ignore noise in the mid, not a deliberate config edit, and a
    0.5bp change to offset_bp is otherwise swallowed whole by a 1bp tolerance. Order:
      cancels, then replaces moving AWAY from the other side (bids down, asks up), then
      replaces moving toward it, then new offers
    Stellar applies operations in sequence, so this is what keeps a bid from ever being
    raised through an ask that has not yet moved up.
    """
    tol_bp = 0.01 if force else cfg['requote_tolerance_bp']
    tol_pct = 0.1 if force else cfg['requote_size_pct']
    cancels, away, toward, creates = [], [], [], []
    for side in ('bid', 'ask'):
        mine = sorted((o for o in resting if o['side'] == side),
                      key=lambda o: -o['price'] if side == 'bid' else o['price'])
        want = desired[side]
        for i, offer in enumerate(mine):
            if i >= len(want):
                cancels.append({'op': 'cancel', 'offer': offer})
                continue
            price, amount = want[i]
            moved_bp = abs(offer['price'] - price) / price * 1e4
            resized = abs(offer['amount'] - amount) / amount * 100 if amount else 100
            if moved_bp <= tol_bp and resized <= tol_pct:
                continue
            order = {'op': 'place', 'side': side, 'price': price, 'amount': amount,
                     'offer_id': offer['id']}
            going_away = price < offer['price'] if side == 'bid' else price > offer['price']
            (away if going_away else toward).append(order)
        if allow_new:
            for price, amount in want[len(mine):]:
                creates.append({'op': 'place', 'side': side, 'price': price,
                                'amount': amount, 'offer_id': 0})
    return cancels + away + toward + creates


# --- accounting -----------------------------------------------------------------------

def _get(path, params):
    resp = requests.get(f'{_HORIZON}{path}', params=params, timeout=_TIMEOUT)
    resp.raise_for_status()
    return resp.json().get('_embedded', {}).get('records') or []


def _latest_token(address, kind):
    records = _get(f'/accounts/{address}/{kind}', {'order': 'desc', 'limit': 1})
    return records[0]['paging_token'] if records else '0'


def _page_forward(address, kind, cursor):
    """Every record after `cursor`, oldest first, and the new cursor."""
    out = []
    while True:
        records = _get(f'/accounts/{address}/{kind}',
                       {'order': 'asc', 'limit': _PAGE, 'cursor': cursor})
        out.extend(records)
        if records:
            cursor = records[-1]['paging_token']
        if len(records) < _PAGE:
            return out, cursor


def _ts(s):
    try:
        return calendar.timegm(time.strptime(s, '%Y-%m-%dT%H:%M:%SZ'))
    except Exception:
        return time.time()


def _is(record, prefix, spec):
    code, issuer = assets.parse(spec)
    if issuer is None:
        return record.get(f'{prefix}asset_type') == 'native'
    return (record.get(f'{prefix}asset_code') == code
            and record.get(f'{prefix}asset_issuer') == issuer)


def _flow_usd(record, me, cfg, mid):
    """Net value a payment moved into (+) or out of (-) the account, in the pair's two
    tokens only. Self-payments (path-payment swaps) are trades, not flows."""
    kind = record.get('type')
    if kind == 'create_account' or kind == 'account_merge':
        return 0.0     # XLM only, which is outside net worth
    if kind not in ('payment', 'path_payment_strict_send', 'path_payment_strict_receive'):
        return 0.0
    sender, receiver = record.get('from'), record.get('to')
    if sender == receiver:
        return 0.0
    value = 0.0
    mark = {cfg['base']: mid, cfg['quote']: 1.0}
    if receiver == me:
        for spec, px in mark.items():
            if _is(record, '', spec):
                value += float(record['amount']) * px
    if sender == me:
        prefix = 'source_' if kind.startswith('path_payment') else ''
        amount_key = 'source_amount' if prefix else 'amount'
        for spec, px in mark.items():
            if _is(record, prefix, spec):
                value -= float(record[amount_key]) * px
    return value


def _maker_fill(trade, me, cfg):
    """A trade record as {'side', 'base', 'quote', 'price', 'offer_id'} if it was one of
    OUR offers being filled on the pair, else None.

    Horizon's base/counter are its own canonical ordering, not the pair's, and the base
    party always gives up base_amount of the base asset. Our offer id is real (below
    2^62) only when we were the resting side.
    """
    if trade.get('base_account') == me:
        gave_prefix, got_prefix = 'base_', 'counter_'
        gave, got = float(trade['base_amount']), float(trade['counter_amount'])
        offer_id = int(trade.get('base_offer_id') or _SYNTHETIC_OFFER_ID)
    elif trade.get('counter_account') == me:
        gave_prefix, got_prefix = 'counter_', 'base_'
        gave, got = float(trade['counter_amount']), float(trade['base_amount'])
        offer_id = int(trade.get('counter_offer_id') or _SYNTHETIC_OFFER_ID)
    else:
        return None
    if offer_id >= _SYNTHETIC_OFFER_ID:
        return None
    if _is(trade, gave_prefix, cfg['base']) and _is(trade, got_prefix, cfg['quote']):
        return {'side': 'ask', 'base': gave, 'quote': got, 'offer_id': str(offer_id),
                'price': got / gave if gave else None}
    if _is(trade, gave_prefix, cfg['quote']) and _is(trade, got_prefix, cfg['base']):
        return {'side': 'bid', 'base': got, 'quote': gave, 'offer_id': str(offer_id),
                'price': gave / got if got else None}
    return None


def _net_value(acct, cfg, mid):
    return (st.balance(acct, cfg['base']) or 0.0) * mid + (st.balance(acct, cfg['quote']) or 0.0)


def init_state(address, acct, cfg, mid):
    """The starting point, recorded once. Cursors first, so nothing that happens after
    this moment is missed and nothing before it is counted."""
    state = {
        'address': address, 'base': cfg['base'], 'quote': cfg['quote'],
        'started_at': time.time(),
        'cursors': {kind: _latest_token(address, kind)
                    for kind in ('payments', 'transactions', 'trades')},
        'start': {'base': st.balance(acct, cfg['base']) or 0.0,
                  'quote': st.balance(acct, cfg['quote']) or 0.0,
                  'xlm': st.balance(acct, 'XLM') or 0.0,
                  'mid': mid, 'value': _net_value(acct, cfg, mid)},
        'flows_usd': 0.0, 'fees_xlm': 0.0, 'fees_usd': 0.0,
        'spread_capture_usd': 0.0, 'fills': 0, 'fill_volume_usd': 0.0,
        'halted': None,
    }
    _write_json(STATE_PATH, state)
    log(f'recorded starting point: value {state["start"]["value"]:.4f} at mid {mid:.7f}')
    return state


def _xlm_price(quote):
    book = st.order_book('XLM', quote, limit=1)
    if book and book['bids'] and book['asks']:
        return (book['bids'][0][0] + book['asks'][0][0]) / 2
    return None


def account_pass(state, cfg, acct, mid):
    """Fold everything Horizon recorded since the last pass into `state`. Returns the
    net-worth row. A Horizon failure leaves the cursors where they were, so the next pass
    picks the same records up again."""
    me = state['address']
    cursors = state['cursors']
    try:
        payments, pay_cursor = _page_forward(me, 'payments', cursors['payments'])
        txs, tx_cursor = _page_forward(me, 'transactions', cursors['transactions'])
        trades, trade_cursor = _page_forward(me, 'trades', cursors['trades'])
    except Exception as e:
        log(f'accounting skipped this pass ({e})')
        payments, txs, trades = [], [], []
        pay_cursor, tx_cursor, trade_cursor = (cursors['payments'], cursors['transactions'],
                                               cursors['trades'])

    for record in payments:
        flow = _flow_usd(record, me, cfg, mid)
        if flow:
            state['flows_usd'] += flow
            log(f'{"deposit" if flow > 0 else "withdrawal"} of ${abs(flow):.4f} '
                f'({record.get("type")} {record.get("transaction_hash", "")[:12]})')

    fee_xlm = sum(int(tx.get('fee_charged') or 0) for tx in txs
                  if (tx.get('fee_account') or tx.get('source_account')) == me) / 1e7
    if fee_xlm:
        price = _xlm_price(cfg['quote'])
        if price is None:
            price = state.get('last_xlm_price') or 0.0
        state['last_xlm_price'] = price
        state['fees_xlm'] += fee_xlm
        state['fees_usd'] += fee_xlm * price

    for trade in trades:
        fill = _maker_fill(trade, me, cfg)
        if fill is None:
            continue
        edge = (fill['quote'] - fill['base'] * mid if fill['side'] == 'ask'
                else fill['base'] * mid - fill['quote'])
        state['spread_capture_usd'] += edge
        state['fills'] += 1
        state['fill_volume_usd'] += fill['quote']
        row = {'t': _ts(trade.get('ledger_close_time')), 'mid': mid,
               'edge_usd': round(edge, 7), 'edge_bp': round(edge / fill['quote'] * 1e4, 3)
               if fill['quote'] else None, **fill}
        _append(FILLS_PATH, row)
        # price is None on a rounding-dust fill where one side is 0.0000000; that must
        # not raise here, after the row is appended but before state.json is saved, or
        # every later pass re-appends the same batch.
        price = f'{fill["price"]:.7f}' if fill['price'] is not None else '-'
        log(f'fill {fill["side"]} {fill["base"]:.4f} @ {price} edge {row["edge_bp"]}bp')

    state['cursors'] = {'payments': pay_cursor, 'transactions': tx_cursor,
                        'trades': trade_cursor}
    value = _net_value(acct, cfg, mid)
    score = value - state['start']['value'] - state['flows_usd'] - state['fees_usd']
    return {
        't': round(time.time(), 1), 'mid': mid,
        'base': st.balance(acct, cfg['base']), 'quote': st.balance(acct, cfg['quote']),
        'xlm': st.balance(acct, 'XLM'), 'value': round(value, 7),
        'flows_usd': round(state['flows_usd'], 7), 'fees_usd': round(state['fees_usd'], 7),
        'score': round(score, 7),
        'spread_capture_usd': round(state['spread_capture_usd'], 7),
        'fills': state['fills'],
    }


# --- one pass -------------------------------------------------------------------------

def run_pass(cfg, dry_run=False, force=False):
    base, quote = cfg['base'], cfg['quote']
    address = st.source_address()

    if not dry_run:
        for spec in (base, quote):
            result = st.ensure_trustline(spec)
            if not result['ok']:
                log(f'trustline {assets.display(spec)}: {result["reason"]}; skipping pass')
                return
            if result['created']:
                log(f'opened trustline to {assets.display(spec)}')

    acct = st.account(address)
    resting = st.open_offers(base, quote, address)
    book = st.order_book(base, quote, limit=20)
    if resting is None or book is None:
        log('could not read offers or the book; leaving everything as it is')
        return
    ext = st.external_book(book, resting)
    mid = external_mid(ext)
    if mid is None:
        log('external book is one-sided; leaving everything as it is')
        return

    state = _read_json(STATE_PATH)
    if state is None and not dry_run:
        state = init_state(address, acct, cfg, mid)
    if state is not None and (state.get('base'), state.get('quote')) != (base, quote):
        raise SystemExit(f'{STATE_PATH} is for a different pair; move it aside to restart '
                         f'the score for this one')

    off_peg_bp = abs(mid - 1.0) * 1e4
    if off_peg_bp > cfg['depeg_band_bp'] and state is not None and not state.get('halted'):
        state['halted'] = {'t': time.time(), 'mid': mid}
        log(f'DEPEG: external mid {mid:.7f} is {off_peg_bp:.1f}bp from 1.0 '
            f'(band {cfg["depeg_band_bp"]}); cancelling everything and halting')
    halted = (state or {}).get('halted') or off_peg_bp > cfg['depeg_band_bp']

    if halted:
        if resting and not dry_run:
            result = st.cancel_all(base, quote)
            log(f'cancel_all: {result}')
        orders = []
    else:
        center = mid if cfg['center_source'] == 'mid' else cfg['center']
        desired, imbalance = desired_ladder(cfg, center, acct, ext)
        allow_new = st.spendable_xlm(acct) >= cfg['xlm_floor']
        if not allow_new:
            log(f'spendable XLM {st.spendable_xlm(acct):.4f} is under xlm_floor '
                f'{cfg["xlm_floor"]}; no new offers')
        orders = diff_orders(cfg, desired, resting, allow_new, force)
        if force and orders:
            log(f'config changed or first pass: re-quoting {len(orders)} offer(s) '
                f'regardless of tolerance')
        if dry_run:
            log(f'mid {mid:.7f} center {center:.7f} imbalance {imbalance:+.3f}')
            for side in ('bid', 'ask'):
                for price, amount in desired[side]:
                    log(f'  want {side} {amount:10.4f} @ {price:.7f}')
            for o in resting:
                log(f'  have {o["side"]} {o["amount"]:10.4f} @ {o["price"]:.7f} (id {o["id"]})')
            for order in orders:
                log(f'  order {order}')
            return
        if orders:
            result = st.apply_orders(base, quote, orders)
            for order, reason in result['refused']:
                log(f'refused {order.get("op")} {order.get("side", "")}: {reason}')
            if result['submitted']:
                log(f'submitted {len(result["results"])} op(s), tx {result["tx_hash"]}, '
                    f'fee {result["fee_charged"]} stroops')
            elif result['reason'] != 'nothing to submit':
                log(f'not submitted: {result["reason"]}')
            acct = st.account(address)
            if result['submitted']:
                resting = st.open_offers(base, quote, address) or resting

    if dry_run or state is None:
        return
    row = account_pass(state, cfg, acct, mid)
    # The external touch and our own inner quotes AS THEY REST after this pass, so
    # stable_report can say whether we were at the top of the book or behind it.
    bids = [o['price'] for o in resting if o['side'] == 'bid']
    asks = [o['price'] for o in resting if o['side'] == 'ask']
    row.update({'offers': len(resting), 'orders': len(orders), 'halted': bool(halted),
                'ext_bid': ext['bids'][0][0], 'ext_ask': ext['asks'][0][0],
                'our_bid': max(bids) if bids else None,
                'our_ask': min(asks) if asks else None})
    _write_json(STATE_PATH, state)
    _append(NETWORTH_PATH, row)
    log(f'mid {mid:.7f} value {row["value"]:.4f} score {row["score"]:+.4f} '
        f'capture {row["spread_capture_usd"]:+.4f} fills {row["fills"]}')


def print_orders(cfg):
    """Our resting offers on the pair, straight from Horizon, as a table: size in both
    tokens and the price both ways round, against the external book. Reads only."""
    base, quote = cfg['base'], cfg['quote']
    b, q = assets.parse(base)[0], assets.parse(quote)[0]
    resting = st.open_offers(base, quote)
    if resting is None:
        raise SystemExit('could not read open offers')
    book = st.order_book(base, quote, limit=20)
    ext = st.external_book(book, resting) if book else None
    mid = external_mid(ext) if ext else None
    if ext and ext['bids'] and ext['asks']:
        print(f'external bid {ext["bids"][0][0]:.7f}  ask {ext["asks"][0][0]:.7f}  '
              f'mid {mid:.7f} {q}/{b}')
    if not resting:
        print(f'no open offers on {assets.display(base)}/{assets.display(quote)}')
        return
    # Asks above bids, highest price first, the way a book reads.
    resting = sorted(resting, key=lambda o: -o['price'])
    print(f'{"side":4} {"id":>12} {b:>12} {q:>12} {q + "/" + b:>12} {b + "/" + q:>12}'
          f' {"vs mid":>8}')
    for o in resting:
        vs_mid = f'{(o["price"] / mid - 1) * 1e4:+7.2f}bp' if mid else ''
        print(f'{o["side"]:4} {o["id"]:>12} {o["amount"]:12.4f} {o["amount"] * o["price"]:12.4f}'
              f' {o["price"]:12.7f} {1 / o["price"]:12.7f} {vs_mid:>8}')
    for side in ('bid', 'ask'):
        mine = [o for o in resting if o['side'] == side]
        print(f'{side}s: {len(mine)}, {sum(o["amount"] for o in mine):.4f} {b} / '
              f'{sum(o["amount"] * o["price"] for o in mine):.4f} {q}')


def _lock():
    handle = LOCK_PATH.open('w')
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit(f'another stable_maker holds {LOCK_PATH}')
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def main(argv):
    STABLE_DIR.mkdir(parents=True, exist_ok=True)
    if '--status' in argv:
        print(json.dumps(_read_json(STATE_PATH), indent=2))
        try:
            print(NETWORTH_PATH.read_text().splitlines()[-1])
        except (FileNotFoundError, IndexError):
            pass
        return
    if '--resume' in argv:
        state = _read_json(STATE_PATH)
        if state and state.get('halted'):
            log(f'clearing depeg latch set at {state["halted"]}')
            state['halted'] = None
            _write_json(STATE_PATH, state)
        return
    if '--dry-run' in argv:
        run_pass(load_config(), dry_run=True)
        return
    if '--orders' in argv:
        print_orders(load_config())
        return

    lock = _lock()
    cfg = load_config()
    log(f'stable_maker {assets.display(cfg["base"])}/{assets.display(cfg["quote"])} '
        f'as {st.source_address()}')
    force = True     # the first pass re-quotes to the current config, whatever is resting
    while True:
        try:
            run_pass(cfg, force=force)
        except SystemExit:
            raise
        except Exception as e:
            log(f'pass failed: {e!r}')
        if '--once' in argv:
            break
        time.sleep(cfg['interval_s'])
        previous, cfg = cfg, load_config(previous=cfg)
        force = cfg != previous
        if force:
            log('config changed')
    del lock


if __name__ == '__main__':
    main(sys.argv[1:])
