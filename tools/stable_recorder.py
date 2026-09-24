#!/usr/bin/env python3
"""Book and tape recorder for the stable pair (STABLE_PLAN.md, "Data").

Two records, one writer:
  the BOOK   one row a minute to /opt/trades/.stable_book_<BASE>_<QUOTE>.jsonl -- the
             touch, the mid, the spread and the top levels of each side
  the TAPE   every executed trade on the pair, via dex_trades (which already takes an
             arbitrary pair) to /opt/trades/.dex_trades_<BASE>_<QUOTE>.jsonl

Started from day one because neither can be recovered later: Horizon's /order_book has no
history at all, and its /trades history is finite. Later, the two together feed an offline
sweep of stable_maker's parameters -- the replacement for an evolutionary loop.

READ-ONLY. It imports stable_trader for the allowlist and its read-only order_book(),
and calls nothing that signs.

    python3 stable_recorder.py --daemon          # forever; backfills the tape on start
    python3 stable_recorder.py                   # one snapshot + a summary
"""
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import assets
import dex_trades
import stable_trader

DATA_DIR = Path('/opt/trades')
BOOK_INTERVAL = 60
TAPE_INTERVAL = 30
BACKFILL_DAYS = dex_trades.MAX_TAPE_DAYS
_LEVELS = 10
# ~1 row a minute is ~92 days. Rows are ~700 B, so ~90 MB at the cap.
MAX_ROWS = 130000
_ROW_BYTES = 1000     # over-estimate on purpose; see market_recorder._ROW_BYTES


def default_pair():
    return stable_trader.KNOWN_ASSETS['PYUSD'], stable_trader.KNOWN_ASSETS['USDC']


def book_path(base, quote):
    return DATA_DIR / f'.stable_book_{assets.parse(base)[0]}_{assets.parse(quote)[0]}.jsonl'


def snapshot(base, quote):
    """One book row, or None when Horizon could not be read."""
    book = stable_trader.order_book(base, quote, limit=_LEVELS * 2)
    if not book or not book['bids'] or not book['asks']:
        return None
    bb, ba = book['bids'][0][0], book['asks'][0][0]
    mid = (bb + ba) / 2
    return {
        't': round(time.time(), 1),
        'bb': bb, 'ba': ba, 'mid': round(mid, 8),
        'spread_bp': round((ba - bb) / mid * 10000, 3),
        'bids': [[p, round(a, 4)] for p, a in book['bids'][:_LEVELS]],
        'asks': [[p, round(a, 4)] for p, a in book['asks'][:_LEVELS]],
    }


def _trim(path):
    try:
        if path.stat().st_size < MAX_ROWS * _ROW_BYTES:
            return
        lines = path.read_text().splitlines()[-MAX_ROWS:]
        tmp = path.with_suffix('.trim')
        tmp.write_text('\n'.join(lines) + '\n')
        tmp.replace(path)
    except Exception as e:
        print(f'[stable_recorder] trim failed ({e})', flush=True)


def record_snapshot(base, quote):
    row = snapshot(base, quote)
    if row is None:
        return None
    path = book_path(base, quote)
    with path.open('a') as f:
        f.write(json.dumps(row, separators=(',', ':')) + '\n')
    _trim(path)
    return row


def read_book(base, quote, since=None):
    """Book rows, oldest first, optionally only those at or after `since`."""
    out = []
    try:
        with book_path(base, quote).open() as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if since is None or row.get('t', 0) >= since:
                    out.append(row)
    except FileNotFoundError:
        pass
    return out


def daemon(base, quote):
    """Forever: tape every TAPE_INTERVAL, book every BOOK_INTERVAL. The single writer.

    Every step is individually guarded -- one failed request costs one interval, never
    the daemon.
    """
    print(f'[stable_recorder] {assets.display(base)}/{assets.display(quote)} -> '
          f'{book_path(base, quote)} and {dex_trades._cache_path(base, quote)}', flush=True)
    try:
        dex_trades.backfill(days=BACKFILL_DAYS, spec=base, quote=quote)
    except Exception as e:
        print(f'[stable_recorder] backfill failed ({e})', flush=True)
    next_book = 0.0
    while True:
        now = time.time()
        if now >= next_book:
            try:
                row = record_snapshot(base, quote)
                if row:
                    print(f'{row["t"]:.0f} mid {row["mid"]:.7f} '
                          f'spread {row["spread_bp"]:.2f}bp', flush=True)
                else:
                    print(f'{now:.0f} book unavailable', flush=True)
            except Exception as e:
                print(f'[stable_recorder] book failed ({e})', flush=True)
            next_book = now + BOOK_INTERVAL
        try:
            dex_trades.sync(base, quote)
            dex_trades.trim(base, quote)
        except Exception as e:
            print(f'[stable_recorder] tape failed ({e})', flush=True)
        time.sleep(TAPE_INTERVAL)


if __name__ == '__main__':
    base, quote = default_pair()
    if '--daemon' in sys.argv:
        daemon(base, quote)
    print(json.dumps(snapshot(base, quote), indent=2))
    print(json.dumps(dex_trades.span(base, quote), indent=2))
