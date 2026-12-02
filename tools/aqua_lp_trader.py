#!/usr/bin/env python3
"""The money boundary for the AQUA/USDC concentrated-LP bot (AQUA_LP.md, "Live").

aqua_lp_manager.py decides WHERE the range goes and HOW BIG; this module is the only code
that signs anything, and every cap below is applied here regardless of what the caller
asks. aqua_lp_recorder.py uses the read half only and never loads the key.

WHY THE AQUARIUS SDK. Range positions live on the pool contract itself (deposit_position /
withdraw_position), with Soroban auth trees for the token transfers. aquarius-sdk 0.5.1
builds those exactly as the Aquarius web app does, quotes every deposit and withdrawal
through the contract's own estimate_* calls, and derives its slippage guards from them.
Its concentrated surface is marked beta (the contracts were under external audit as of
2026-10), which is one more reason the caps below are small.

THE REWARD RULE THIS BOT IS MEASURING. Since the pool's 2026-10-06 upgrade, a user's reward
weight is `weighted_liquidity` from get_user_position_snapshot: in-range liquidity times
the ICE boost (1.0 for claudio, which holds no ICE). Out-of-range liquidity weighs 0 -- a
narrow range parked above the price earns nothing, which was checked live against two
owners holding exactly that. Pending AQUA accrues at tps * working_balance / working_supply.
reward_state() returns every one of those numbers so the recorder can test it.

SWAPS (2026-11-04). swap() sells AQUA for USDC or back, to self, as a classic SDEX path
payment, under its own caps below. Without it every exit the price takes downwards turns
the range into AQUA, and the bot sits idle once the wallet's USDC is below its keep (it
did, 11-02 and 11-03/04). The manager only calls it when `swap` is on in its config.

The signing key is the CLI's `claudio` identity, read at runtime with `stellar keys secret`
and held only in memory, as in stable_trader.py. PAPER_ONLY=1 in the environment refuses
every write.

CAUTION: deposit / withdraw / claim_rewards / swap submit real pubnet transactions. Running this
file directly only prints a read-only status report.
"""
import calendar
import json
import os
import subprocess
import sys
import time

import requests
from stellar_sdk import Asset, Keypair, Network, Server, TransactionBuilder, scval

_IDENTITY = 'claudio'
_HORIZON = 'https://horizon.stellar.org'
_TIMEOUT = 20
Q96 = 2 ** 96
SCALE = 10 ** 7          # both tokens have 7 decimals, so a raw price is a human price

# --- the one pool this module will touch ------------------------------------------------
# Verified 2026-10-28: AMM API type `concentrated`, fee 0.30%, tick spacing 60, tokens are
# the SACs of AQUA (GBNZ...AQUA, the canonical issuer) and USDC (Circle). Config cannot
# widen this; a second pool is added here by a human.
POOL = 'CBRUQ7I6C6OGHMDYWD6XQUZFB6KJ3LLPNE34EPKSPFZ2YMBJ2GIWYYZ7'
AQUA_SAC = 'CAUIKL3IYGMERDRUN6YSCLWVAKIFG5Q4YJHUKM4S4NJZQIA3BAS6OJPK'
USDC_SAC = 'CCW67TSZV3SSS2HXMBQ5JFGCKJNXKZM7UQUWUZPUTHXSTZLEO7SJMI75'
AQUA_ISSUER = 'GBNZILSTVQZ4R7IKQDGHYGY2QXL5QOFJYQMXPKWRRM5PAV7Y4M67AQUA'
USDC_ISSUER = 'GA5ZSEJYB37JRC5AVCIA5MOP4RHTM335X2KGX3IHOJAPP5RE34K4KZVN'
TICK_SPACING = 60

# --- safety caps ------------------------------------------------------------------------
# Module-level, never caller-supplied, never read from the bot's config.json. Sized for
# claudio at ~$190 plus the ~$50 of AQUA the operator adds (their own; nothing is borrowed).
MAX_RANGES = 2                  # the bot runs one; the second is slack for a manual test
MAX_DEPOSIT_USD = 120.0         # any single deposit, both tokens at the pool price
MAX_TOTAL_USD = 200.0           # every position this account holds in the pool, at once
MIN_WIDTH_TICKS = TICK_SPACING  # one spacing, ~0.6% wide: the narrowest range that exists
MAX_WIDTH_TICKS = 4000          # ~49% wide; anything wider is not an in-range experiment
# A range must sit within this many ticks of the current price (~10%). The bot centres its
# range; this stops a bug or a stale price from opening one somewhere it can never earn.
MAX_TICK_DISTANCE = 1000
# Spendable XLM that must remain. Soroban fees here run 0.0075-0.15 XLM per call (measured
# on this pool), and an account that cannot pay a fee cannot withdraw its own position.
MIN_XLM_BUFFER = 3.0
SLIPPAGE = 0.02                 # guard on deposit/withdraw quotes; ranges are narrow
# Swaps (added 2026-11-04). AQUA<->USDC only, to self, as a classic path payment on the
# SDEX -- the same kind the operator made by hand on 11-03 and 11-04. Sized so one swap
# can fund the AQUA or USDC leg of a MAX_DEPOSIT_USD range, and a day's swaps cannot
# turn over more than the whole book once.
MAX_SWAP_USD = 60.0             # any single swap, at the pool price
MAX_SWAP_DAILY_USD = 150.0      # every swap in the trailing 24h, read back from Horizon
MAX_SWAP_COST = 0.01            # refuse a quote more than 1% worse than the pool's price
SWAP_SLIPPAGE = 0.005           # destination minimum, under the quote
_SWAP_HOPS = {'native', 'AQUA', 'USDC'}   # the only assets a path may pass through

_keypair = None
_client = None
_pool = None


class Refused(Exception):
    """A write this module will not make. Never retried by the caller."""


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


def address():
    """claudio's public key, without loading the secret (the recorder's path)."""
    result = subprocess.run(['stellar', 'keys', 'address', _IDENTITY],
                            capture_output=True, text=True, timeout=_TIMEOUT)
    if result.returncode != 0:
        raise RuntimeError(f"no '{_IDENTITY}' identity: {(result.stderr or '').strip()}")
    return result.stdout.strip()


def _get_pool(signing):
    """The allowlisted pool object, from a client with or without the signer."""
    global _client, _pool
    from aquarius import AquariusClient
    from aquarius.assets import Asset as AqAsset
    if _client is None or (signing and _client.signer is None):
        _client = AquariusClient('mainnet', signer=_keys() if signing else None)
        _pool = None
    if _pool is None:
        aqua = AqAsset('AQUA', AQUA_ISSUER)
        usdc = AqAsset('USDC', USDC_ISSUER)
        found = [p for p in _client.pools_for_pair(aqua, usdc) if p.address == POOL]
        if not found or found[0].type != 'concentrated':
            raise RuntimeError(f'allowlisted pool {POOL} not found as a concentrated pool')
        if found[0].tokens != [AQUA_SAC, USDC_SAC]:
            raise RuntimeError(f'pool token order is {found[0].tokens}, expected AQUA, USDC')
        if found[0].tick_spacing() != TICK_SPACING:
            raise RuntimeError('pool tick spacing changed; re-verify before trading')
        _pool = found[0]
    return _pool


def _read(fn, args, signing=False):
    pool = _get_pool(signing)
    return scval.to_native(pool._client._read_contract(POOL, fn, args))


# --- reads ------------------------------------------------------------------------------

def tick_sqrt(tick):
    return 1.0001 ** (tick / 2)


def slot0():
    """(tick, price in USDC per AQUA)."""
    data = _read('get_slot0', [])
    sqrt_p = int(data['sqrt_price_x96']) / Q96
    return int(data['tick']), sqrt_p * sqrt_p


def amounts_for(liquidity, tick_lower, tick_upper, price):
    """Uniswap-v3 token amounts (raw AQUA, raw USDC) for raw liquidity at a price.
    Checked against a real deposit on this pool to the stroop (AQUA_LP.md)."""
    s, sa, sb = price ** 0.5, tick_sqrt(tick_lower), tick_sqrt(tick_upper)
    if s <= sa:
        return liquidity * (1 / sa - 1 / sb), 0.0
    if s >= sb:
        return 0.0, liquidity * (sb - sa)
    return liquidity * (1 / s - 1 / sb), liquidity * (s - sa)


def positions(who=None):
    """Every range the account holds here, with liquidity, value and unclaimed fees."""
    who = who or address()
    snap = _read('get_user_position_snapshot', [scval.to_address(who)])
    tick, price = slot0()
    out = []
    for r in snap.get('ranges', []):
        tl, tu = int(r['tick_lower']), int(r['tick_upper'])
        pos = _read('get_position', [scval.to_address(who), scval.to_int32(tl),
                                     scval.to_int32(tu)])
        liq = int(pos.get('liquidity', pos.get('L', 0)))
        aqua, usdc = amounts_for(liq, tl, tu, price)
        fees = [int(a) for a in _read('get_position_fees', [
            scval.to_address(who), scval.to_int32(tl), scval.to_int32(tu)])]
        out.append({'tick_lower': tl, 'tick_upper': tu, 'liquidity': liq,
                    'in_range': tl <= tick < tu,
                    'aqua': aqua / SCALE, 'usdc': usdc / SCALE,
                    'value_usd': (aqua * price + usdc) / SCALE,
                    'fee_aqua': fees[0] / SCALE, 'fee_usdc': fees[1] / SCALE})
    return out, int(snap.get('raw_liquidity', 0)), int(snap.get('weighted_liquidity', 0))


def reward_state(who=None):
    """The contract's own reward bookkeeping for the account, plus live pending AQUA."""
    who = who or address()
    info = _read('get_rewards_info', [scval.to_address(who)])
    pool = _get_pool(False)
    try:
        pending = pool.pending_rewards(who) / SCALE
    except Exception:
        pending = None
    return {
        'tps': int(info['tps']) / SCALE,                    # pool-wide AQUA per second
        'working_balance': int(info['working_balance']),
        'working_supply': int(info['working_supply']),
        'supply': int(info['supply']),                      # all raw liquidity, any range
        'boost': int(info['boost']) / SCALE,
        'to_claim': int(info['to_claim']) / SCALE,          # as of the last checkpoint
        'pending': pending,                                 # router get_user_reward, live
        'exp_at': int(info['exp_at']),                      # current reward config's expiry
    }


def balances(who=None):
    resp = requests.get(f'{_HORIZON}/accounts/{who or address()}', timeout=_TIMEOUT)
    resp.raise_for_status()
    acct = resp.json()
    out = {'XLM': 0.0, 'AQUA': 0.0, 'USDC': 0.0}
    for b in acct['balances']:
        if b['asset_type'] == 'native':
            out['XLM'] = float(b['balance'])
        elif (b.get('asset_code'), b.get('asset_issuer')) == ('AQUA', AQUA_ISSUER):
            out['AQUA'] = float(b['balance'])
        elif (b.get('asset_code'), b.get('asset_issuer')) == ('USDC', USDC_ISSUER):
            out['USDC'] = float(b['balance'])
    reserve = (2 + int(acct.get('subentry_count', 0))) * 0.5
    out['XLM_spendable'] = out['XLM'] - reserve
    return out


# --- writes -----------------------------------------------------------------------------

def _require_writable(bal):
    if _paper_only():
        raise Refused('PAPER_ONLY is set')
    if bal['XLM_spendable'] < MIN_XLM_BUFFER:
        raise Refused(f"spendable XLM {bal['XLM_spendable']:.2f} < {MIN_XLM_BUFFER}")


def deposit(tick_lower, tick_upper, aqua, usdc):
    """Open (or add to) a range with up to `aqua` AQUA and `usdc` USDC, human units.
    Returns the SDK's ConcentratedDepositResult. The contract takes only what the range
    needs at the current price and refunds the rest."""
    width = tick_upper - tick_lower
    if tick_lower % TICK_SPACING or tick_upper % TICK_SPACING:
        raise Refused('ticks must be multiples of the tick spacing')
    if not MIN_WIDTH_TICKS <= width <= MAX_WIDTH_TICKS:
        raise Refused(f'width {width} outside [{MIN_WIDTH_TICKS}, {MAX_WIDTH_TICKS}]')
    tick, price = slot0()
    if abs((tick_lower + tick_upper) / 2 - tick) > MAX_TICK_DISTANCE:
        raise Refused(f'range centre is more than {MAX_TICK_DISTANCE} ticks from the price')
    if aqua < 0 or usdc < 0:
        raise Refused('negative amount')
    value = aqua * price + usdc
    if value > MAX_DEPOSIT_USD:
        raise Refused(f'deposit ${value:.2f} > MAX_DEPOSIT_USD ${MAX_DEPOSIT_USD}')
    held, _, _ = positions()
    keys = {(p['tick_lower'], p['tick_upper']) for p in held}
    if (tick_lower, tick_upper) not in keys and len(keys) >= MAX_RANGES:
        raise Refused(f'{len(keys)} ranges open (max {MAX_RANGES})')
    if sum(p['value_usd'] for p in held) + value > MAX_TOTAL_USD:
        raise Refused(f'would exceed MAX_TOTAL_USD ${MAX_TOTAL_USD}')
    bal = balances()
    _require_writable(bal)
    if aqua > bal['AQUA'] + 1e-7 or usdc > bal['USDC'] + 1e-7:
        raise Refused('deposit exceeds wallet balance')
    pool = _get_pool(True)
    est = pool.estimate_position_deposit(
        [int(aqua * SCALE), int(usdc * SCALE)], tick_range=(tick_lower, tick_upper))
    return est.execute(slippage=SLIPPAGE)


def withdraw(tick_lower, tick_upper):
    """Close a whole range; also collects its swap fees. Withdrawals are never capped --
    the caps exist to bound what is at risk, and leaving is how risk goes down."""
    if _paper_only():
        raise Refused('PAPER_ONLY is set')
    bal = balances()
    if bal['XLM_spendable'] < 0.2:
        raise Refused('not enough XLM to pay the fee')
    return _get_pool(True).withdraw_position(tick_lower, tick_upper, slippage=SLIPPAGE)


def claim_rewards():
    if _paper_only():
        raise Refused('PAPER_ONLY is set')
    _require_writable(balances())
    return _get_pool(True).claim_rewards()


class SwapResult:
    """What the manager logs: tx_hash, and amounts [AQUA, USDC] in raw units, signed
    (+ received, - sold) so the row reads like a deposit's. An AQUA->XLM swap also sets
    xlm_received (human units), since XLM has no slot in `amounts`."""
    def __init__(self, tx_hash, amounts, xlm_received=None):
        self.tx_hash, self.amounts = tx_hash, amounts
        if xlm_received is not None:
            self.xlm_received = xlm_received


def xlm_usd():
    """Mid of the SDEX XLM/USDC book."""
    book = requests.get(f'{_HORIZON}/order_book', timeout=_TIMEOUT, params={
        'selling_asset_type': 'native', 'buying_asset_type': 'credit_alphanum4',
        'buying_asset_code': 'USDC', 'buying_asset_issuer': USDC_ISSUER,
        'limit': 1}).json()
    return (float(book['bids'][0]['price']) + float(book['asks'][0]['price'])) / 2


def _classic(code):
    return Asset(code, AQUA_ISSUER if code == 'AQUA' else USDC_ISSUER)


def _swap_quote(sell, amount, buy=None):
    """(destination amount, path) of Horizon's best strict-send path, hops limited to
    XLM / AQUA / USDC. `buy` defaults to the other pool token; 'XLM' means native."""
    buy = buy or ('USDC' if sell == 'AQUA' else 'AQUA')
    src = _classic(sell)
    dest = 'native' if buy == 'XLM' else f'{_classic(buy).code}:{_classic(buy).issuer}'
    resp = requests.get(f'{_HORIZON}/paths/strict-send', timeout=_TIMEOUT, params={
        'source_asset_type': 'credit_alphanum4', 'source_asset_code': src.code,
        'source_asset_issuer': src.issuer, 'source_amount': f'{amount:.7f}',
        'destination_assets': dest})
    resp.raise_for_status()
    best = None
    for rec in resp.json()['_embedded']['records']:
        hops = [h.get('asset_code', 'native') for h in rec['path']]
        if not set(hops) <= _SWAP_HOPS:
            continue
        if best is None or float(rec['destination_amount']) > best[0]:
            best = (float(rec['destination_amount']), rec['path'])
    if best is None:
        raise Refused(f'no {sell} path through {sorted(_SWAP_HOPS)}')
    return best


def swapped_usd_24h(who=None, price=None):
    """USD (at `price` for AQUA) sold by this account's AQUA<->USDC swaps to self in the
    last 24h. Read from chain, so a restart or a lost state file cannot reset the cap."""
    who = who or address()
    price = price if price is not None else slot0()[1]
    since = time.time() - 86400
    total, url = 0.0, f'{_HORIZON}/accounts/{who}/payments?order=desc&limit=200'
    while url:
        records = requests.get(url, timeout=_TIMEOUT).json()['_embedded']['records']
        for rec in records:
            ts = calendar.timegm(time.strptime(rec['created_at'], '%Y-%m-%dT%H:%M:%SZ'))
            if ts < since:
                return total
            if (rec['type'] == 'path_payment_strict_send' and rec['from'] == who
                    and rec['to'] == who):
                code = rec.get('source_asset_code')
                if code in ('AQUA', 'USDC'):
                    amt = float(rec['source_amount'])
                    total += amt * price if code == 'AQUA' else amt
        url = (len(records) == 200 and f'{_HORIZON}/accounts/{who}/payments?order=desc'
               f'&limit=200&cursor={records[-1]["paging_token"]}')
    return total


def swap(sell, amount, buy=None):
    """Sell `amount` (human units) of `sell` ('AQUA' or 'USDC') for the other token, to
    self. buy='XLM' is allowed for sell='AQUA' only (the domain fund, AQUA_LP.md), and is
    priced against the pool price over the SDEX XLM/USDC mid. Refused above MAX_SWAP_USD,
    above MAX_SWAP_DAILY_USD over 24h, or when the best quote is more than MAX_SWAP_COST
    worse than the fair price."""
    if sell not in ('AQUA', 'USDC'):
        raise Refused(f'can only sell AQUA or USDC, not {sell!r}')
    default_buy = 'USDC' if sell == 'AQUA' else 'AQUA'
    buy = buy or default_buy
    if buy != default_buy and not (sell == 'AQUA' and buy == 'XLM'):
        raise Refused(f'cannot swap {sell} for {buy!r}')
    if amount <= 0:
        raise Refused('non-positive amount')
    bal = balances()
    _require_writable(bal)
    if amount > bal[sell] + 1e-7:
        raise Refused(f'swap of {amount} {sell} exceeds wallet balance {bal[sell]}')
    _, price = slot0()
    usd = amount * price if sell == 'AQUA' else amount
    if usd > MAX_SWAP_USD:
        raise Refused(f'swap ${usd:.2f} > MAX_SWAP_USD ${MAX_SWAP_USD}')
    done = swapped_usd_24h(price=price)
    if done + usd > MAX_SWAP_DAILY_USD:
        raise Refused(f'swaps would reach ${done + usd:.2f} in 24h '
                      f'(MAX_SWAP_DAILY_USD ${MAX_SWAP_DAILY_USD})')
    out, path = _swap_quote(sell, amount, buy)
    if buy == 'XLM':
        fair = amount * price / xlm_usd()
    else:
        fair = amount * price if sell == 'AQUA' else amount / price
    if out < fair * (1 - MAX_SWAP_COST):
        raise Refused(f'quote {out:.7f} is {100 * (1 - out / fair):.2f}% under the pool '
                      f'price (MAX_SWAP_COST {100 * MAX_SWAP_COST:.1f}%)')
    hops = [Asset.native() if h['asset_type'] == 'native'
            else Asset(h['asset_code'], h['asset_issuer']) for h in path]
    kp = _keys()
    server = Server(_HORIZON)
    dst = Asset.native() if buy == 'XLM' else _classic(buy)
    tx = (TransactionBuilder(server.load_account(kp.public_key),
                             Network.PUBLIC_NETWORK_PASSPHRASE, base_fee=1000)
          .append_path_payment_strict_send_op(kp.public_key, _classic(sell), f'{amount:.7f}',
                                              dst, f'{out * (1 - SWAP_SLIPPAGE):.7f}',
                                              hops)
          .set_timeout(60).build())
    tx.sign(kp)
    tx_hash = server.submit_transaction(tx)['hash']
    ops = requests.get(f'{_HORIZON}/transactions/{tx_hash}/operations',
                       timeout=_TIMEOUT).json()['_embedded']['records']
    got = float(ops[0]['amount'])
    signed = {'AQUA': 0.0, 'USDC': 0.0, sell: -amount}
    if buy == 'XLM':
        return SwapResult(tx_hash, [round(signed['AQUA'] * SCALE), 0], xlm_received=got)
    signed[buy] = got
    return SwapResult(tx_hash, [round(signed['AQUA'] * SCALE), round(signed['USDC'] * SCALE)])


def main():
    who = address()
    tick, price = slot0()
    print(f'account {who}\npool    {POOL}\ntick    {tick}  price {price:.7f} USDC/AQUA')
    print('wallet  ' + json.dumps(balances(who)))
    held, raw, weighted = positions(who)
    for p in held:
        print('range   ' + json.dumps(p))
    print(f'liquidity raw {raw}  weighted {weighted}')
    print('rewards ' + json.dumps(reward_state(who)))


if __name__ == '__main__':
    sys.exit(main())
