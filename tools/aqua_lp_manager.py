#!/usr/bin/env python3
"""Keep one AQUA/USDC concentrated range centred on the price (AQUA_LP.md, "Live").

The purpose is MEASUREMENT, not yield: since the pool's 2026-10-06 upgrade only in-range
liquidity earns AQUA, and the open question is what a small, re-centred range actually
collects against what re-centring costs. aqua_lp_recorder.py samples the reward state;
this process only places and moves the range, and logs every action it takes.

Each pass:
  1. read the price, our ranges in this pool and the wallet
  2. no range -> open one `width_ticks` wide, centred on the current tick, sized to
     `deploy_usd` or to whichever token the wallet runs out of first
  3. a range the price has been outside for `recenter_grace_s` (and none moved within
     `recenter_min_interval_s`) -> withdraw it, then step 2 re-opens centred in the same
     pass from whatever the withdrawal returned to the wallet
  4. every `claim_every_s`, claim pending AQUA (0 = never; claiming is not needed for the
     measurement, since the recorder reads accrual from the contract either way)

A range the price leaves upwards comes back as all USDC, downwards as all AQUA, so the
wallet's mix drifts with every exit. When one token is too short for a range worth
`min_usd`:
  - `swap` off (the default): the pass logs what is missing and waits for the operator.
  - `swap` on (added 2026-11-04): it sells just enough of the long token to fund a range
    of min(deploy_usd, what the wallet can fund) at the range's ratio -- swap_plan() --
    then sizes again. It never sells the long token below what that range needs, so AQUA
    the operator holds beyond the range stays AQUA. Each swap is one `swap` row in
    events.jsonl, with the pool price it was decided at, so the recorder can cost it.
  The simulator (aqua_lp/recenter.py, `rebalance`) calls swap_plan() too.

Stopping the process leaves the range in place, by design. It stops earning the moment the
price leaves it and is otherwise harmless; the next start picks it up from chain.

Files, all in AQUA_LP_DIR (default /opt/aqua_lp, outside every watched git repo):
  config.json   the parameters; re-read every pass, so edits apply without a restart
  state.json    when the range went out of range, the last re-centre and claim
  events.jsonl  one row per transaction: open / withdraw / claim / swap / xlm_fund, with
                amounts and hashes. xlm_fund rows are the domain fund: `xlm_fund_share` of
                each claim sold for XLM, recorded as xlm_received

    aqua_lp_manager.py              run forever
    aqua_lp_manager.py --once       one pass
    aqua_lp_manager.py --dry-run    one pass that prints what it would do, submits nothing
    aqua_lp_manager.py --status     config, state and the account's ranges
    aqua_lp_manager.py --close-all  withdraw every range in the pool, then exit
"""
import fcntl
import json
import os
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aqua_lp_trader as lt

AQUA_LP_DIR = Path(os.environ.get('AQUA_LP_DIR', '/opt/aqua_lp'))
CONFIG_PATH = AQUA_LP_DIR / 'config.json'
STATE_PATH = AQUA_LP_DIR / 'state.json'
EVENTS_PATH = AQUA_LP_DIR / 'events.jsonl'
LOCK_PATH = AQUA_LP_DIR / '.manager.lock'

DEFAULT_CONFIG = {
    'width_ticks': 120,            # two spacings, ~1.2% wide (about +-0.6%)
    'deploy_usd': 40.0,            # target size of the range, both tokens at the price
    'min_usd': 5.0,                # smaller than this is not worth a 0.15 XLM deposit
    'wallet_keep_aqua': 0.0,       # AQUA the bot never deposits (e.g. a repayment float)
    'wallet_keep_usdc': 5.0,       # USDC the bot never deposits
    'recenter_grace_s': 900,       # out of range this long before moving
    'recenter_min_interval_s': 1800,
    'claim_every_s': 0,
    'interval_s': 60,
    'swap': False,                 # sell the long side when the short one starves a range
    'swap_min_usd': 1.0,           # a smaller swap is not worth the fee and the spread
    'xlm_fund_share': 0.0,         # share of each claim swapped to XLM (the domain fund)
}

# Below this an owed fund swap waits for the next claim to add to it.
XLM_FUND_MIN_USD = 0.05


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


def validate_config(cfg):
    """(merged config, None) or (None, reason)."""
    merged = {**DEFAULT_CONFIG, **(cfg or {})}
    try:
        merged['width_ticks'] = int(merged['width_ticks'])
        for key in ('deploy_usd', 'min_usd', 'wallet_keep_aqua', 'wallet_keep_usdc',
                    'recenter_grace_s', 'recenter_min_interval_s', 'claim_every_s',
                    'interval_s', 'swap_min_usd', 'xlm_fund_share'):
            merged[key] = float(merged[key])
    except (TypeError, ValueError) as e:
        return None, f'bad config: {e}'
    if not isinstance(merged['swap'], bool):
        return None, 'swap must be true or false'
    checks = [
        (merged['width_ticks'] % lt.TICK_SPACING == 0,
         f'width_ticks must be a multiple of {lt.TICK_SPACING}'),
        (lt.MIN_WIDTH_TICKS <= merged['width_ticks'] <= lt.MAX_WIDTH_TICKS,
         f'width_ticks must be in [{lt.MIN_WIDTH_TICKS}, {lt.MAX_WIDTH_TICKS}]'),
        (0 < merged['min_usd'] <= merged['deploy_usd'] <= lt.MAX_DEPOSIT_USD,
         f'need 0 < min_usd <= deploy_usd <= {lt.MAX_DEPOSIT_USD}'),
        (merged['recenter_grace_s'] >= 0 and merged['recenter_min_interval_s'] >= 0,
         'recenter timings must be >= 0'),
        (merged['interval_s'] >= 15, 'interval_s must be >= 15'),
        (0 < merged['swap_min_usd'] <= lt.MAX_SWAP_USD,
         f'need 0 < swap_min_usd <= {lt.MAX_SWAP_USD}'),
        (0 <= merged['xlm_fund_share'] <= 1, 'need 0 <= xlm_fund_share <= 1'),
    ]
    for ok, reason in checks:
        if not ok:
            return None, reason
    return merged, None


def load_config():
    if not CONFIG_PATH.exists():
        _write_json(CONFIG_PATH, DEFAULT_CONFIG)
    return validate_config(_read_json(CONFIG_PATH, {}))


def centred_range(tick, width):
    """Ticks (lower, upper), `width` apart on the spacing grid, containing `tick`, with
    `tick` as near the middle as the grid allows. The ideal lower edge is rounded to the
    nearest grid line, not floored: flooring put tick -81542 in [-81660, -81540), two
    ticks under the top of a 120-wide range, instead of [-81600, -81480)."""
    s = lt.TICK_SPACING
    lower = (tick - width // 2 + s // 2) // s * s
    if lower + width <= tick:
        lower += s
    elif lower > tick:
        lower -= s
    return lower, lower + width


def size_range(tick_lower, tick_upper, price, wallet, cfg):
    """(aqua, usdc, value_usd, binding) for the largest range within deploy_usd that the
    wallet can fund at this price without swapping."""
    per_l_aqua, per_l_usdc = lt.amounts_for(1.0, tick_lower, tick_upper, price)
    per_l_aqua, per_l_usdc = per_l_aqua / lt.SCALE, per_l_usdc / lt.SCALE
    per_l_usd = per_l_aqua * price + per_l_usdc
    avail_aqua = max(0.0, wallet['AQUA'] - cfg['wallet_keep_aqua'])
    avail_usdc = max(0.0, wallet['USDC'] - cfg['wallet_keep_usdc'])
    limits = {'deploy_usd': cfg['deploy_usd'] / per_l_usd}
    if per_l_aqua > 0:
        limits['AQUA'] = avail_aqua / per_l_aqua
    if per_l_usdc > 0:
        limits['USDC'] = avail_usdc / per_l_usdc
    binding = min(limits, key=limits.get)
    liq = limits[binding]
    # 0.5% headroom on each leg: the contract refunds what the range does not use, and
    # a deposit that asks for exactly the estimate fails if the price ticks in between.
    aqua = min(avail_aqua, liq * per_l_aqua * 1.005)
    usdc = min(avail_usdc, liq * per_l_usdc * 1.005)
    return aqua, usdc, liq * per_l_usd, binding


SWAP_PAD = 0.01   # oversell by this much so the bought leg still covers after the spread


def swap_plan(tick_lower, tick_upper, price, wallet, cfg):
    """(sell, amount, usd) to make the wallet fund a range of min(deploy_usd, everything
    above the keeps) at this range's token ratio, or None. Only the short leg's deficit
    is bought, so the long token is never sold below the range's own need. Clipped to
    the trader's MAX_SWAP_USD: one swap per pass, the next pass can top it up."""
    pa, pu = lt.amounts_for(1.0, tick_lower, tick_upper, price)
    pa_usd, pu_usd = pa / lt.SCALE * price, pu / lt.SCALE
    if pa_usd + pu_usd <= 0:
        return None
    frac = pa_usd / (pa_usd + pu_usd)            # the range's AQUA share, by value
    have_aqua = max(0.0, wallet['AQUA'] - cfg['wallet_keep_aqua']) * price
    have_usdc = max(0.0, wallet['USDC'] - cfg['wallet_keep_usdc'])
    budget = min(cfg['deploy_usd'], have_aqua + have_usdc)
    short_usdc = budget * (1 - frac) - have_usdc
    short_aqua = budget * frac - have_aqua
    if short_usdc > 0:
        usd = min(short_usdc * (1 + SWAP_PAD), have_aqua - budget * frac * (1 - SWAP_PAD),
                  lt.MAX_SWAP_USD)
        sell = 'AQUA'
    elif short_aqua > 0:
        usd = min(short_aqua * (1 + SWAP_PAD), have_usdc - budget * (1 - frac) * (1 - SWAP_PAD),
                  lt.MAX_SWAP_USD)
        sell = 'USDC'
    else:
        return None
    if usd < cfg['swap_min_usd']:
        return None
    return sell, (usd / price if sell == 'AQUA' else usd), usd


def one_pass(cfg, state, dry_run=False):
    now = time.time()
    tick, price = lt.slot0()
    held, _, _ = lt.positions()
    wallet = lt.balances()

    def act(kind, fn, **detail):
        if dry_run:
            log(f'DRY RUN would {kind}: {json.dumps(detail)}')
            return None
        result = fn()
        row = {'ts': int(now), 'event': kind, 'tick': tick, 'price': price,
               'tx': getattr(result, 'tx_hash', None), **detail}
        for attr in ('amounts', 'liquidity', 'amount', 'xlm_received'):
            if hasattr(result, attr):
                value = getattr(result, attr)
                row[attr] = ([a / lt.SCALE for a in value] if isinstance(value, list)
                             else value / lt.SCALE if attr == 'amount' else value)
        _append(EVENTS_PATH, row)
        log(f'{kind}: {json.dumps(row)}')
        return result

    # 3. re-centre: the range the price has left, once the grace period has run.
    for pos in held:
        key = f"{pos['tick_lower']}:{pos['tick_upper']}"
        if pos['in_range']:
            state.get('out_since', {}).pop(key, None)
            continue
        since = state.setdefault('out_since', {}).setdefault(key, now)
        waited = now - since
        cooled = now - state.get('last_recenter', 0) >= cfg['recenter_min_interval_s']
        if waited >= cfg['recenter_grace_s'] and cooled:
            act('withdraw', lambda p=pos: lt.withdraw(p['tick_lower'], p['tick_upper']),
                tick_lower=pos['tick_lower'], tick_upper=pos['tick_upper'],
                value_usd=round(pos['value_usd'], 4), out_for_s=int(waited))
            if not dry_run:
                state['last_recenter'] = now
                state['out_since'].pop(key, None)
                held = [p for p in held if p is not pos]
                wallet = lt.balances()

    # 2. open: nothing held (a fresh start, or the range just withdrawn above).
    if not held:
        tl, tu = centred_range(tick, cfg['width_ticks'])
        aqua, usdc, value, binding = size_range(tl, tu, price, wallet, cfg)
        plan = swap_plan(tl, tu, price, wallet, cfg) if cfg['swap'] else None
        if value < cfg['min_usd'] and plan:
            sell, amount, usd = plan
            act('swap', lambda: lt.swap(sell, amount), sell=sell, sell_amount=round(amount, 7),
                usd=round(usd, 4), for_range=[tl, tu])
            if not dry_run:
                wallet = lt.balances()
                aqua, usdc, value, binding = size_range(tl, tu, price, wallet, cfg)
        if value < cfg['min_usd']:
            short = 'AQUA' if binding == 'AQUA' else 'USDC' if binding == 'USDC' else None
            if state.get('last_short') != short or now - state.get('last_short_log', 0) > 3600:
                log(f'cannot fund a ${cfg["min_usd"]:.0f} range [{tl}, {tu}): wallet has '
                    f'{wallet["AQUA"]:.0f} AQUA / {wallet["USDC"]:.2f} USDC, short on '
                    f'{short or "nothing?"} -- waiting for the operator'
                    f'{"" if cfg["swap"] else " (swap is off)"}')
                state['last_short'], state['last_short_log'] = short, now
        else:
            act('open', lambda: lt.deposit(tl, tu, aqua, usdc), tick_lower=tl,
                tick_upper=tu, want_aqua=round(aqua, 7), want_usdc=round(usdc, 7),
                value_usd=round(value, 4), binding=binding)
            state.pop('last_short', None)

    # 4. claim, if configured.
    if cfg['claim_every_s'] > 0 and now - state.get('last_claim', 0) >= cfg['claim_every_s']:
        result = act('claim', lt.claim_rewards)
        if dry_run:
            claimed = lt.reward_state().get('to_claim') or 0.0
        else:
            state['last_claim'] = now
            claimed = getattr(result, 'amount', 0) / lt.SCALE
        if cfg['xlm_fund_share'] > 0 and claimed > 0:
            owed = state.get('xlm_fund_owed_aqua', 0.0) + cfg['xlm_fund_share'] * claimed
            if dry_run:
                log(f'DRY RUN would owe the XLM fund {owed:.7f} AQUA '
                    f'({cfg["xlm_fund_share"]:.0%} of an estimated {claimed:.1f} claimed)')
            else:
                state['xlm_fund_owed_aqua'] = owed

    # 5. the XLM fund: swap what is owed to it, once it is worth the fee.
    owed = state.get('xlm_fund_owed_aqua', 0.0)
    if owed > 0 and not dry_run and now >= state.get('xlm_fund_retry_at', 0):
        amount = min(owed, lt.balances()['AQUA'])
        if amount * price >= XLM_FUND_MIN_USD:
            try:
                act('xlm_fund', lambda: lt.swap('AQUA', amount, buy='XLM'),
                    sell='AQUA', sell_amount=round(amount, 7),
                    usd=round(amount * price, 4))
                state['xlm_fund_owed_aqua'] = owed - amount
            except lt.Refused as e:
                state['xlm_fund_retry_at'] = now + 3600
                log(f'xlm_fund swap of {amount:.1f} AQUA refused, retrying in 1h: {e}')
    return state


def close_all():
    held, _, _ = lt.positions()
    for pos in held:
        result = lt.withdraw(pos['tick_lower'], pos['tick_upper'])
        row = {'ts': int(time.time()), 'event': 'withdraw', 'reason': 'close-all',
               'tick_lower': pos['tick_lower'], 'tick_upper': pos['tick_upper'],
               'tx': result.tx_hash, 'amounts': [a / lt.SCALE for a in result.amounts]}
        _append(EVENTS_PATH, row)
        log(f'withdraw: {json.dumps(row)}')
    log(f'closed {len(held)} range(s)')


def status():
    cfg, reason = load_config()
    print('config: ' + (json.dumps(cfg) if cfg else f'INVALID: {reason}'))
    print('state:  ' + json.dumps(_read_json(STATE_PATH, {})))
    tick, price = lt.slot0()
    print(f'price:  {price:.7f} USDC/AQUA  tick {tick}')
    print('wallet: ' + json.dumps(lt.balances()))
    held, raw, weighted = lt.positions()
    for p in held:
        print('range:  ' + json.dumps(p))
    print(f'liquidity: raw {raw} weighted {weighted}')
    print('rewards: ' + json.dumps(lt.reward_state()))


def main():
    args = set(sys.argv[1:])
    AQUA_LP_DIR.mkdir(parents=True, exist_ok=True)
    if '--status' in args:
        return status()
    lock = open(LOCK_PATH, 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log('another aqua_lp_manager holds the lock; exiting')
        return 1
    if '--close-all' in args:
        return close_all()
    once = '--once' in args or '--dry-run' in args
    dry_run = '--dry-run' in args
    log(f'aqua_lp_manager starting ({"dry run" if dry_run else "LIVE"}) on {lt.address()}')
    while True:
        cfg, reason = load_config()
        if cfg is None:
            log(f'config invalid, doing nothing: {reason}')
        else:
            state = _read_json(STATE_PATH, {})
            try:
                state = one_pass(cfg, state, dry_run=dry_run)
            except lt.Refused as e:
                log(f'REFUSED by aqua_lp_trader: {e}')
            except Exception:
                log('pass failed:\n' + traceback.format_exc())
            if not dry_run:
                _write_json(STATE_PATH, state)
        if once:
            return 0
        time.sleep(cfg['interval_s'] if cfg else 60)


if __name__ == '__main__':
    sys.exit(main())
