This new domain is a little different.  It is intended to be a market
maker for a stable pair of tokens.  The tokens should be configurable, but
we will start with USDC / PYUSD.

## Shape

* This is a live-only strategy.  The total number of running strategies is
  the number of accounts we have, which right now is only the "claudio"
  account (~$100 total).  The operator manages which account is live; the
  strategy does not arbitrate account ownership with other domains.

* No evolutionary loop.  This is a standalone bot run under supervisor, with
  its parameters in a config file tuned by hand.  It does not implement the
  `domain.py` contract (no smoke test, replay, promotion or ranking).

* No kill switch.  If the strategy is running, it is live.  On stop, offers
  are left resting; the startup reconcile picks them up again.

* Tokens are configured as (code, issuer) pairs, checked against a
  hard-coded allowlist -- look-alike assets are common on Stellar.

## Startup / loop

The strategy's order state is stored entirely on chain.  Each pass, in order:

  * confirm trustlines to the tokens we're trading, and that XLM is above
    the reserve floor (each offer and trustline locks 0.5 XLM)
  * read the state of any open orders on this pair
  * compute the center from the external book (our own offers removed); if
    the external mid is outside the depeg band, cancel every offer on the
    pair and latch halted -- only `stable_maker.py --resume` clears it
  * adjust orders as needed -- replace only those whose price or size has
    drifted past the re-quote tolerance, all in ONE atomic transaction

The same depeg check runs first on startup, since offers may have been
resting unattended while the bot was down.

## Quoting

* The goal of the strategy is to capture the spread as efficiently as
  possible.  Determine the current bid/ask center (which should be around
  1 for USDC/PYUSD), and enter 3 orders on each side.  The size of
  the orders are based on the amount of tokens available.

* Available balance is net of the selling liabilities of our own resting
  offers.

* Bid and ask replacements must be ordered so we never cross our own
  resting offer (Stellar rejects it with `OFFER_CROSS_SELF`).

## Parameters

Quoting:

  * `center_source` -- `fixed` or `mid` (book mid excluding our own offers).
    `clamped_mid` was dropped: the depeg check already halts whenever the mid
    leaves the band, so clamping to it would never change anything
  * `center` -- the fixed center, when `center_source` is `fixed`
  * `offset_bp` -- distance from center to the first level on each side
  * `step_bp` -- spacing between levels (levels at offset, offset+step,
    offset+2*step)
  * `sizes` -- per-level size profile, e.g. equal or 1:2:3 outward
  * `inventory_skew_bp` -- center shift per unit of imbalance between the
    two tokens; 0 disables it

Operating bounds:

  * `depeg_band_bp` -- max |center - 1| before everything is pulled
  * `requote_tolerance_bp` -- drift required before an order is replaced
  * `deploy_fraction` -- share of each token's balance put into orders
  * `xlm_floor` -- stop placing offers below this XLM balance
  * `interval_s` -- loop period (30-60s is plenty for a stable pair)

## Caps

`stellar_trader`'s caps are sized for XLM/USDC at ~$8, are shared with
sdex_maker, and its asset gate refuses clawback-enabled assets -- which PYUSD
is.  So rather than raising them there, the stable pair has its own money
boundary, `tools/stable_trader.py`, with its own caps (module constants, not
config): an asset/pair allowlist with issuers verified against each issuer's
stellar.toml, `HARD_BAND_BP=100` (no offer priced >1% from 1.0),
`MAX_OPEN_OFFERS=8`, `MAX_OFFER_USD=$60`, `MAX_RESTING_USD_TOTAL=$150`,
`MIN_XLM_BUFFER=1.0`, post-only (never cross the external book) and no
self-cross.  Every pass's orders are validated in submission order against a
simulation of the book and balances, then signed with the stellar SDK as one
transaction.

## Scoring

* On first start the strategy records its starting point: the ledger /
  Horizon paging cursor, and the starting balances and net worth.

* Score = current net worth - starting net worth, where net worth is:
  * both tokens marked at the book mid
  * minus XLM fees consumed (each transaction's `fee_charged`, valued at the
    XLM price when paid) -- counting fees, not the XLM balance, so XLM's
    price swings on the reserve do not swamp the spread
  * adjusted for deposits and withdrawals, read from the account's Horizon
    history since the starting point

* Realized spread capture is recorded separately (per fill: edge vs the
  mid at fill time).  That is the number to use when judging parameters;
  the net-worth score also moves with inventory.

## Implementation

  * `tools/stable_trader.py` -- the money boundary above
  * `tools/stable_maker.py` -- the bot; `--dry-run`, `--once`, `--status`,
    `--orders`, `--resume`
  * `tools/stable_recorder.py` -- the book and tape recorder below
  * `tools/stable_report.py` -- `/opt/stable.sh report [hours]`: whether the
    parameters still fit the market (flow reaching us, how often our inner
    quotes are the best on the book, markouts at +1/5/15 min, spread vs
    offset, inventory), with plain warnings.  Nothing retunes the config on
    its own; this is how a stale parameter gets noticed until the sweep exists
  * `scripts/stable.sh` -- `/opt/stable.sh start|stop|status|orders|dry-run|log`, in a
    container built by `./create.sh stable` (recorder autostarts, maker never does)

Runtime files live in `/opt/stable/` (config.json, state.json,
networth.jsonl, fills.jsonl, logs), outside every watched git repo.  Levels
worth under $1 are left out of the ladder, so a one-sided inventory quotes
one side only.  Spread capture is measured against the external mid of the
pass that first saw the fill.

Known gap: the score only sees classic payments as deposits/withdrawals.  A
Soroban contract call (e.g. the yield domain moving USDC into Blend) or a
claimed claimable balance changes the balance without a payment record, and
would read as P&L.  Don't run those on the same account.

## Data

Start recording the USDC/PYUSD book and trade tape from day one
(`market_recorder` / `dex_trades` generalized to the pair).  Horizon history
is limited and an unrecorded day cannot be recovered.  Later, that recording
feeds an offline grid sweep of the parameters above (`maker_sweep.py` /
`maker_backtest` are the precedent), and the live config is set to the
winner.  That replaces an evolutionary loop.
