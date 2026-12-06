# Signing service for live Stellar trading (design, not built)

The evolutionary loop now runs as the unprivileged user `strat` (`master_agent/loop_user.py`)
and cannot read root's `claudio` key. Live trading in `sdex` and `sdex_maker` therefore fails
until something outside the loop signs for it. Paper trading is unaffected. `stable` and
`aqua_lp` run under supervisor as root, outside the loop, and are unaffected too.

## What is wrong today, beyond the key

`stellar_trader.py` enforces the spending caps, but the records it checks them against live in
`/opt/trades`, which the loop can write: the spend ledger (`.pubnet_ledger.json`), the halt
switch (`.live_halt`), the admitted assets, the trustlines and the short buffer. A strategy that
deletes the ledger resets its daily cap. Moving the key without moving these files would leave
the caps unenforced.

## Design

One root daemon, `tools/stellar_signer.py`, under supervisor, on a Unix socket. Same shape as
the numerai evaluator's `loop.sock`, which is built and tested.

* It imports `stellar_trader` and exposes a fixed list: `submit_trade`, `place_offer`,
  `cancel_offer`, `cancel_all_offers`, `reconcile_offers`, `ensure_trustline`,
  `remove_trustline`, `wind_down`, `ensure_trading_cushion`, `record_fill_spend`, and the
  read-only status calls. No "sign this transaction" call, ever.
* Called by the loop, those functions in `stellar_trader` forward to the socket and return the
  same dicts. Strategies, `trade_logger` and `quote_executor` do not change.
* The records above move to `/opt/signer` (root-owned). Caps stay where they are, in code the
  loop cannot edit.
* It refuses everything while `/opt/.live_disabled` or the halt file exists, while
  `PAPER_ONLY` is set by the caller, or if `/opt/tools` or `/opt/master_agent` fails the
  integrity check. It checks these itself and does not take the loop's word.
* If the daemon is down, a live call returns `submitted: False`. Nothing queues or retries:
  a trade delivered late is a different trade.

## What it does not fix

Strategies share one user, so any strategy could ask for a trade while another is live. The
caps bound the loss: $4 a trade, $2000 a day. To close it, each live strategy would need its own
user.

## Decisions needed

1. **Daily cap.** The loop can spend up to `MAX_DAILY_USD` = $2000. Keep it, or lower it now
   that the signer is the only limit?
2. **Who admits a new asset?** The monitor decides today, and it is now inside the loop.
   Suggested: the signer re-runs the asset checks itself before it records an admission.
3. **Build it now or when `sdex` next goes live?** No sdex container is running.

## Testing

Testnet first, then pubnet at the minimum trade size, with the operator watching.
