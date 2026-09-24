#!/usr/bin/env python3
"""The money boundary for the stable-pair market maker (STABLE_PLAN.md).

stable_maker.py decides WHERE to rest and HOW BIG; this module is the only code that
signs anything, and every cap below is applied here regardless of what the caller asks.

WHY NOT stellar_trader.py. Its caps are sized for XLM/USDC at ~$8 and several of them
are shared with sdex_maker (MAX_OPEN_OFFERS=4, MAX_RESTING_USD_TOTAL=$8); raising them
there would loosen that domain too. Its offer functions are hardwired to the XLM/USDC
book, and its asset gate (_still_tradeable) refuses any asset with clawback enabled --
which PYUSD has (checked live on Horizon, 2026-09-23). A stable/stable pair also has a
different risk shape: the danger is not price drift but a depeg, so the central cap here
is a hard price band around 1.0 rather than a notional budget.

WHY THE SDK AND NOT THE `stellar` CLI. One pass of the maker is several offer changes, and
the CLI signs one operation per transaction. apply_orders() puts the whole pass in ONE
transaction: one fee, one sequence number, and atomic -- a process killed mid-pass cannot
leave half a ladder moved. The offer ids Stellar assigns come back in the transaction
result, so nothing has to be matched up against Horizon afterwards. The signing key is
still the CLI's `claudio` identity, read at runtime with `stellar keys secret` and held
only in memory, so no secret is ever written to a file.

Pair orientation: `base` is the asset bought and sold, `quote` is what it is priced in.
For PYUSD/USDC, price is USDC per PYUSD. A 'bid' buys base with quote; an 'ask' sells
base for quote. Amounts are in base units on both sides.

CAUTION: apply_orders / cancel_all / ensure_trustline submit real pubnet transactions.
Running this file directly only prints a read-only status report.
"""
import json
import os
import subprocess
import sys
from decimal import ROUND_DOWN, Decimal

import requests
from stellar_sdk import (Asset, ChangeTrust, Keypair, ManageBuyOffer, ManageSellOffer,
                         Network, Server, TransactionBuilder, xdr)
from stellar_sdk.exceptions import BadRequestError, BadResponseError

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import assets

_IDENTITY = 'claudio'
_HORIZON = 'https://horizon.stellar.org'
_PASSPHRASE = Network.PUBLIC_NETWORK_PASSPHRASE
_TIMEOUT = 20
_TX_TIMEOUT = 60
# Per-operation fee BID in stroops. The network charges the going rate, not the bid, so
# this only matters under surge pricing -- where it is what keeps a cancel landing.
_BASE_FEE = 1000

# --- asset allowlist ------------------------------------------------------------------
# A Stellar asset code is not an identity: a Horizon query for PYUSD on 2026-09-23
# returned 20+ issuers, nearly all impostors with toml domains like blackrock.com.se.
# These were verified against their issuers' own stellar.toml, not typed from memory:
#   USDC  Circle, the same issuer as assets.USDC_ISSUER
#   PYUSD Paxos, listed in https://token-metadata.paxos.com/.well-known/stellar.toml,
#         which is also the issuer account's home_domain
# A new token is added here by a human after the same check. Config cannot widen this.
KNOWN_ASSETS = {
    'USDC': 'USDC:GA5ZSEJYB37JRC5AVCIA5MOP4RHTM335X2KGX3IHOJAPP5RE34K4KZVN',
    'PYUSD': 'PYUSD:GDQE7IXJ4HUHV6RQHIUPRJSEZE4DRS5WY577O2FY6YQ5LVWZ7JZTU2V5',
}
ALLOWED_PAIRS = {
    (KNOWN_ASSETS['PYUSD'], KNOWN_ASSETS['USDC']),
}

# --- safety caps ----------------------------------------------------------------------
# Module-level, never caller-supplied, never read from the bot's config.json. Sized for an
# account holding ~$100 (STABLE_PLAN.md) quoting 3 levels a side.
MAX_OPEN_OFFERS = 8              # 6 quotes plus slack
MAX_OFFER_USD = 60.0             # any single offer
MAX_RESTING_USD_TOTAL = 150.0    # both sides, every offer on the pair, at once
# The depeg cap. No offer may be priced further than this from 1.0, whatever the bot
# thinks the center is. The bot's own depeg_band_bp (config) is expected to be tighter
# and to trip first; this is the backstop for a config or a bug that would not.
HARD_BAND_BP = 100.0
# Spendable XLM that must remain after every subentry this module creates (an offer or a
# trustline costs 0.5 XLM of reserve). Below it, fees stop being payable and the account
# cannot even cancel its own offers. The bot's xlm_floor may be higher, not lower.
MIN_XLM_BUFFER = 1.0

_BASE_RESERVE_XLM = 0.5
_FEE_BUFFER_XLM = 0.01
_STROOP = Decimal('0.0000001')

_keypair = None
_server = Server(_HORIZON)


def _paper_only():
    return bool(os.environ.get('PAPER_ONLY'))


def _keys():
    """claudio's Keypair, from the CLI's identity store. Memory only, never written."""
    global _keypair
    if _keypair is None:
        result = subprocess.run(['stellar', 'keys', 'secret', _IDENTITY],
                                capture_output=True, text=True, timeout=_TIMEOUT)
        if result.returncode != 0:
            raise RuntimeError(f"could not read {_IDENTITY}'s key: "
                               f"{(result.stderr or '').strip()}")
        _keypair = Keypair.from_secret(result.stdout.strip())
    return _keypair


def source_address():
    return _keys().public_key


def check_pair(base, quote):
    """(base, quote) canonical specs if the pair is allowlisted, else raise ValueError."""
    base, quote = assets.normalize(base), assets.normalize(quote)
    if (base, quote) not in ALLOWED_PAIRS:
        raise ValueError(f'pair {assets.display(base)}/{assets.display(quote)} '
                         f'is not in stable_trader.ALLOWED_PAIRS')
    return base, quote


def _asset(spec):
    code, issuer = assets.parse(spec)
    return Asset.native() if issuer is None else Asset(code, issuer)


# --- reads ----------------------------------------------------------------------------

def account(address=None):
    resp = requests.get(f'{_HORIZON}/accounts/{address or source_address()}',
                        timeout=_TIMEOUT)
    resp.raise_for_status()
    return resp.json()


def _balance_entry(account_json, spec):
    code, issuer = assets.parse(spec)
    for b in account_json.get('balances') or []:
        if issuer is None and b.get('asset_type') == 'native':
            return b
        if b.get('asset_code') == code and b.get('asset_issuer') == issuer:
            return b
    return None


def balance(account_json, spec):
    """On-chain balance, or None when there is no trustline (a different fact from 0)."""
    entry = _balance_entry(account_json, spec)
    return float(entry['balance']) if entry else None


def free_balance(account_json, spec):
    """Balance not already committed to resting offers (selling_liabilities).

    Stellar does not deduct a resting sell from `balance`; sizing against `balance` alone
    double-counts every token already promised to the book.
    """
    entry = _balance_entry(account_json, spec)
    if entry is None:
        return None
    return max(0.0, float(entry['balance']) - float(entry.get('selling_liabilities') or 0))


def spendable_xlm(account_json, extra_subentries=0):
    """XLM above the minimum reserve, net of XLM liabilities and a fee buffer, after
    `extra_subentries` more subentries."""
    entry = _balance_entry(account_json, 'XLM') or {}
    held = float(entry.get('balance') or 0)
    committed = float(entry.get('selling_liabilities') or 0)
    subentries = account_json.get('subentry_count', 0) + extra_subentries
    reserve = (2 + subentries) * _BASE_RESERVE_XLM
    return held - committed - reserve - _FEE_BUFFER_XLM


def order_book(base, quote, limit=20):
    """{'bids': [(price, base_amount)], 'asks': [...]} best-first, or None on failure.

    Horizon's /order_book with selling=base, buying=quote gives asks as (quote per base,
    BASE amount) and bids as (quote per base, QUOTE amount) -- dex_price.get_orderbook
    documents the same asymmetry. Bids are converted to base here so both sides agree.
    """
    params = {'limit': limit}
    params.update(assets.horizon_params(base, 'selling_asset'))
    params.update(assets.horizon_params(quote, 'buying_asset'))
    try:
        resp = requests.get(f'{_HORIZON}/order_book', params=params, timeout=_TIMEOUT)
        resp.raise_for_status()
        book = resp.json()
        asks = [(float(x['price']), float(x['amount'])) for x in book.get('asks') or []]
        bids = [(float(x['price']), float(x['amount']) / float(x['price']))
                for x in book.get('bids') or []]
        return {'bids': bids, 'asks': asks}
    except Exception as e:
        print(f'[stable_trader] could not read order book: {e}', flush=True)
        return None


def external_book(book, own):
    """`book` with our own resting amounts removed, levels that empty out dropped.

    What the rest of the market is quoting. A center or a cross check computed from the
    raw book is partly computed from our own quotes.
    """
    def strip(levels, side):
        mine = {}
        for o in own:
            if o['side'] == side:
                key = round(o['price'], 7)
                mine[key] = mine.get(key, 0.0) + o['amount']
        out = []
        for price, amount in levels:
            left = amount - mine.get(round(price, 7), 0.0)
            if left > 1e-6:
                out.append((price, left))
        return out
    return {'bids': strip(book['bids'], 'bid'), 'asks': strip(book['asks'], 'ask')}


def _same_asset(horizon_asset, spec):
    code, issuer = assets.parse(spec)
    if issuer is None:
        return horizon_asset.get('asset_type') == 'native'
    return (horizon_asset.get('asset_code') == code
            and horizon_asset.get('asset_issuer') == issuer)


def open_offers(base, quote, address=None):
    """Every offer the account has resting ON THIS PAIR, straight from Horizon.

    On-chain truth, never a local ledger. [{'id', 'side', 'price', 'amount'}] with price
    in quote per base and amount in base units, or None on failure -- which callers must
    treat as "unknown", never as "none".
    """
    try:
        resp = requests.get(f'{_HORIZON}/accounts/{address or source_address()}/offers',
                            params={'limit': 200}, timeout=_TIMEOUT)
        resp.raise_for_status()
        records = resp.json().get('_embedded', {}).get('records') or []
    except Exception as e:
        print(f'[stable_trader] could not read open offers: {e}', flush=True)
        return None
    out = []
    for r in records:
        selling, buying = r.get('selling') or {}, r.get('buying') or {}
        amount, price = float(r.get('amount') or 0), float(r.get('price') or 0)
        if not price:
            continue
        if _same_asset(selling, base) and _same_asset(buying, quote):
            out.append({'id': str(r['id']), 'side': 'ask', 'price': price,
                        'amount': amount})
        elif _same_asset(selling, quote) and _same_asset(buying, base):
            # Selling quote: amount is quote, price is base per quote.
            out.append({'id': str(r['id']), 'side': 'bid', 'price': 1.0 / price,
                        'amount': amount * price})
    return out


# --- writes ---------------------------------------------------------------------------

def _amount(value):
    """A base amount as the 7-decimal string the SDK wants, rounded DOWN so a clamp to
    the free balance can never round up past it."""
    return str(Decimal(str(value)).quantize(_STROOP, rounding=ROUND_DOWN))


def _price(value):
    return str(Decimal(str(value)).quantize(_STROOP))


def _offer_op(side, base, quote, amount, price, offer_id):
    # Both ops take price as quote per base here: manage-sell prices the asset sold
    # (base) in the asset bought, manage-buy prices the asset bought (base) in the asset
    # sold. Same number both sides, as in stellar_trader.place_offer.
    if side == 'ask':
        return ManageSellOffer(selling=_asset(base), buying=_asset(quote),
                               amount=amount, price=price, offer_id=int(offer_id))
    return ManageBuyOffer(selling=_asset(quote), buying=_asset(base),
                          amount=amount, price=price, offer_id=int(offer_id))


def _validate(base, quote, orders, resting, acct, ext):
    """Walk `orders` against a simulation of the book and account, in submission order.

    Stellar applies a transaction's operations sequentially, so each order is checked
    against the state the ones before it leave behind -- that is what makes "move the
    asks up, then the bids" safe and "move the bids up first" a refusal. A refused order
    is dropped and the simulation carries on without it, so later orders are validated
    against what will really be submitted.

    Returns (accepted, refused); accepted orders carry clamped amounts.
    """
    book = {o['id']: dict(o) for o in resting}
    free = {'bid': free_balance(acct, quote), 'ask': free_balance(acct, base)}
    new_subentries = 0
    accepted, refused = [], []

    for order in orders:
        op = order.get('op')
        if op == 'cancel':
            old = book.pop(str(order['offer']['id']), None)
            if old is None:
                refused.append((order, 'not resting'))
                continue
            free[old['side']] += old['amount'] if old['side'] == 'ask' else old['amount'] * old['price']
            new_subentries -= 1
            accepted.append({'op': 'cancel', 'offer': old})
            continue
        if op != 'place':
            refused.append((order, f'unknown op {op!r}'))
            continue

        side, offer_id = order.get('side'), str(order.get('offer_id') or 0)
        try:
            price, amount = float(order['price']), float(order['amount'])
        except (KeyError, TypeError, ValueError):
            refused.append((order, 'price and amount must be numeric'))
            continue
        if side not in ('bid', 'ask') or price <= 0 or amount <= 0:
            refused.append((order, 'bad side, price or amount'))
            continue
        if abs(price - 1.0) * 10000.0 > HARD_BAND_BP:
            refused.append((order, f'price {price:.7f} outside HARD_BAND_BP of 1.0'))
            continue
        old = None
        if offer_id != '0':
            old = book.get(offer_id)
            if old is None or old['side'] != side:
                refused.append((order, f'offer {offer_id} is not a resting {side}'))
                continue

        others = [o for o in book.values() if o['id'] != offer_id]
        opposite = [o['price'] for o in others if o['side'] != side]
        if side == 'bid' and opposite and price >= min(opposite):
            refused.append((order, f'bid {price:.7f} would cross our ask {min(opposite):.7f}'))
            continue
        if side == 'ask' and opposite and price <= max(opposite):
            refused.append((order, f'ask {price:.7f} would cross our bid {max(opposite):.7f}'))
            continue
        # Post-only: a maker quote that crosses the external book is a taker order.
        if side == 'bid' and ext['asks'] and price >= ext['asks'][0][0]:
            refused.append((order, f'bid {price:.7f} would take the ask at {ext["asks"][0][0]:.7f}'))
            continue
        if side == 'ask' and ext['bids'] and price <= ext['bids'][0][0]:
            refused.append((order, f'ask {price:.7f} would take the bid at {ext["bids"][0][0]:.7f}'))
            continue

        if old is None and len(book) >= MAX_OPEN_OFFERS:
            refused.append((order, f'{len(book)} offers open (max {MAX_OPEN_OFFERS})'))
            continue
        room = MAX_RESTING_USD_TOTAL - sum(o['amount'] * o['price'] for o in others)
        available = free[side]
        if available is None:
            refused.append((order, 'no trustline for the asset this side sells'))
            continue
        if old is not None:
            available += old['amount'] if side == 'ask' else old['amount'] * old['price']
        amount = min(amount, MAX_OFFER_USD / price, max(0.0, room) / price,
                     available if side == 'ask' else available / price)
        amount_str = _amount(amount)
        if Decimal(amount_str) <= 0:
            refused.append((order, 'no room under the caps or no free balance'))
            continue
        if old is None and spendable_xlm(acct, new_subentries + 1) < MIN_XLM_BUFFER:
            refused.append((order, f'would leave under {MIN_XLM_BUFFER} spendable XLM'))
            continue

        amount = float(amount_str)
        free[side] = available - (amount if side == 'ask' else amount * price)
        if old is None:
            new_subentries += 1
        key = offer_id if old is not None else f'new{len(accepted)}'
        book[key] = {'id': key, 'side': side, 'price': price, 'amount': amount}
        accepted.append({'op': 'place', 'side': side, 'price': price, 'amount': amount,
                         'amount_str': amount_str, 'offer_id': offer_id})
    return accepted, refused


def _offer_results(result_xdr):
    """[(effect, offer_id or None)] per operation, from the transaction result."""
    out = []
    try:
        result = xdr.TransactionResult.from_xdr(result_xdr)
        for op_result in result.result.results or []:
            tr = op_result.tr
            manage = tr.manage_sell_offer_result or tr.manage_buy_offer_result
            if manage is None or manage.success is None:
                out.append((None, None))
                continue
            offer = manage.success.offer
            effect = offer.effect.name.replace('MANAGE_OFFER_', '').lower()
            offer_id = str(offer.offer.offer_id.int64) if offer.offer else None
            out.append((effect, offer_id))
    except Exception as e:
        print(f'[stable_trader] could not decode the transaction result: {e}', flush=True)
    return out


def _submit(ops, memo=None):
    """Sign and submit `ops` as one transaction. (response_dict, None) or (None, reason)."""
    try:
        source = _server.load_account(source_address())
        builder = TransactionBuilder(source, network_passphrase=_PASSPHRASE,
                                     base_fee=_BASE_FEE)
        for op in ops:
            builder.append_operation(op)
        if memo:
            builder.add_text_memo(memo[:28])
        tx = builder.set_timeout(_TX_TIMEOUT).build()
        tx.sign(_keys())
        return _server.submit_transaction(tx), None
    except (BadRequestError, BadResponseError) as e:
        codes = ((getattr(e, 'extras', None) or {}).get('result_codes')) or {}
        return None, f'rejected: {codes or e}'
    except Exception as e:
        return None, str(e)


def apply_orders(base, quote, orders):
    """Validate a pass's orders against the caps and submit them as ONE transaction.

    `orders` is a list, applied in order, of
        {'op': 'cancel', 'offer': <an open_offers() entry>}
        {'op': 'place', 'side': 'bid'|'ask', 'price', 'amount', 'offer_id': 0 | id}
    where a non-zero offer_id replaces that offer in place.

    Returns {'submitted', 'tx_hash', 'fee_charged', 'results', 'refused', 'reason'}:
    `results` is the accepted orders, each with the `effect` Stellar reports (created,
    updated or deleted -- a replace that filled completely on submission reads deleted)
    and the resulting `offer_id`; `refused` is [(order, reason)] for what was dropped.
    """
    empty = {'submitted': False, 'tx_hash': None, 'fee_charged': 0, 'results': [],
             'refused': []}
    if _paper_only():
        return {**empty, 'reason': 'PAPER_ONLY is set'}
    try:
        base, quote = check_pair(base, quote)
        address = source_address()
        acct = account(address)
    except Exception as e:
        return {**empty, 'reason': str(e)}
    resting = open_offers(base, quote, address)
    book = order_book(base, quote, limit=20)
    if resting is None or book is None:
        return {**empty, 'reason': 'could not read resting offers or the order book'}

    accepted, refused = _validate(base, quote, orders, resting, acct,
                                  external_book(book, resting))
    if not accepted:
        return {**empty, 'refused': refused, 'reason': 'nothing to submit'}

    ops = []
    for order in accepted:
        if order['op'] == 'cancel':
            old = order['offer']
            ops.append(_offer_op(old['side'], base, quote, '0', _price(old['price']),
                                 old['id']))
        else:
            ops.append(_offer_op(order['side'], base, quote, order['amount_str'],
                                 _price(order['price']), order['offer_id']))
    response, error = _submit(ops)
    if error:
        return {**empty, 'refused': refused, 'reason': error}

    effects = _offer_results(response.get('result_xdr', ''))
    for i, order in enumerate(accepted):
        effect, offer_id = effects[i] if i < len(effects) else (None, None)
        order['effect'] = effect
        order['new_offer_id'] = offer_id
    return {'submitted': True, 'tx_hash': response.get('hash'),
            'fee_charged': int(response.get('fee_charged') or 0),
            'results': accepted, 'refused': refused, 'reason': None}


def cancel_all(base, quote):
    """Cancel every offer on the pair in one transaction. {'ok', 'cancelled', 'reason'}."""
    try:
        base, quote = check_pair(base, quote)
    except ValueError as e:
        return {'ok': False, 'cancelled': 0, 'reason': str(e)}
    resting = open_offers(base, quote)
    if resting is None:
        return {'ok': False, 'cancelled': 0, 'reason': 'could not read resting offers'}
    if not resting:
        return {'ok': True, 'cancelled': 0, 'reason': None}
    result = apply_orders(base, quote, [{'op': 'cancel', 'offer': o} for o in resting])
    return {'ok': result['submitted'], 'cancelled': len(result['results']),
            'reason': result['reason']}


def ensure_trustline(spec):
    """Open a trustline to an allowlisted asset if it is missing and affordable.

    {'ok', 'created', 'reason'}. Refuses unless MIN_XLM_BUFFER survives the new subentry.
    """
    spec = assets.normalize(spec)
    if spec not in KNOWN_ASSETS.values():
        return {'ok': False, 'created': False, 'reason': f'{spec} is not allowlisted'}
    try:
        acct = account()
    except Exception as e:
        return {'ok': False, 'created': False, 'reason': str(e)}
    if balance(acct, spec) is not None:
        return {'ok': True, 'created': False, 'reason': 'trustline already exists'}
    if _paper_only():
        return {'ok': False, 'created': False, 'reason': 'PAPER_ONLY is set'}
    if spendable_xlm(acct, extra_subentries=1) < MIN_XLM_BUFFER:
        return {'ok': False, 'created': False,
                'reason': f'a new trustline would leave under {MIN_XLM_BUFFER} spendable '
                          f'XLM -- fund the account first'}
    _, error = _submit([ChangeTrust(asset=_asset(spec))])
    if error:
        return {'ok': False, 'created': False, 'reason': error}
    return {'ok': True, 'created': True, 'reason': None}


if __name__ == '__main__':
    base, quote = KNOWN_ASSETS['PYUSD'], KNOWN_ASSETS['USDC']
    address = source_address()
    acct = account(address)
    print(f'{_IDENTITY} ({address})')
    for spec in ('XLM', base, quote):
        print(f'  {assets.display(spec):14} balance={balance(acct, spec)} '
              f'free={free_balance(acct, spec)}')
    print(f'  spendable XLM {spendable_xlm(acct):.4f} '
          f'({acct.get("subentry_count", 0)} subentries)')
    book = order_book(base, quote, limit=3)
    if book:
        print(f'  book bid {book["bids"][:1]} ask {book["asks"][:1]}')
    print(json.dumps(open_offers(base, quote, address), indent=2))
