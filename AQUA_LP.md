# AQUA_LP.md — Blend-funded USDC/AQUA concentrated LP

**Written 2026-10-28.** Backtest of the brief "Blend-funded USDC/AQUA concentrated LP",
sized to the mm-stable live account: ~$100 of collateral in BLNT v3 Fixed plus a ~$50
AQUA tranche the operator already holds. Code in `aqua_lp/` (`fetch.py` → `prep.py` →
`backtest.py` → `report.py`). `aqua_lp/data/` is gitignored (rebuild with `fetch.py all`,
~40 min at stellar.expert's rate limit); of `aqua_lp/out/`, only the two `report_*.txt`
sweep summaries are committed.

## CORRECTION, 2026-10-29: the reward rule changed on 2026-10-06. Read this first.

**The verdict below described a regime that no longer exists.** On 2026-10-06 the pool's
contract was upgraded (`apply_upgrade`, then a `set_rewards_config` every 12 hours from
that afternoon on). The contract now keeps each user's reward weight itself, and it can be
read directly:

- `get_user_position_snapshot(user)` returns `raw_liquidity` (every range, in range or
  not) and `weighted_liquidity`. `get_rewards_info(user)` returns `working_balance` (equal
  to the weighted figure), `working_supply`, `tps` and `boost`.
- **Out-of-range liquidity weighs zero.** Checked live: both owners whose every range was
  narrow and out of range had their full liquidity as raw and **0 weighted**. One of them
  (GA7YZYB4) held 4.4e14, 55% of the pool's raw liquidity, in 60-tick ranges about 25%
  above the price, which is exactly the farm the verdict describes. It earns nothing now.
- In range, the weight is the liquidity times the ICE boost (2.5× and 1.38× seen; 1.0 for
  an account with no ICE, such as claudio). Rewards accrue at
  `tps × working_balance / working_supply`.
- The claims agree. Over windows wholly *before* the upgrade the all-liquidity rule fits
  better (log-spread 1.02 against 1.42). Over windows wholly *after* it, the in-range rule
  fits far better (0.24 against 0.75; 42 claims). `prep.py`'s test ran over both regimes
  at once and was dominated by the 443 older claims, which is how calibration 2 below came
  out wrong for today.

Consequences:

- **The ±0.3% +56% result is history.** The current-regime row is "rewards paid only in
  range": −31%. Nothing in the sweep beats holding by more than a couple of dollars under
  that rule.
- **Delta-neutral farming with borrowed AQUA does not work** (it was discussed in chat,
  not built). It needed ranges that are never touched; those now earn nothing, and a range
  the price is inside holds both tokens, so it cannot be neutral.
- **The open question is different, and was never backtested:** a narrow range that is
  *re-centred* whenever the price leaves it. That earns in-range rewards (on 2026-10-29
  numbers, a $40 range 120 ticks wide would hold about 0.8% of the weight, roughly 2,000
  AQUA ≈ $0.57 a day while in range). Against that it pays the cost of being pushed out
  and re-entering. The strategy in `backtest.py` never re-centres, which is why its time
  in range was 4–20%. That question is what the live measurement below is for.

## Live measurement (`./create.sh aqua_lp`)

A standalone container, built exactly like `stable` (no population, no LLM, emperor
permanently inert), running on claudio:

- `tools/aqua_lp_trader.py` is the money boundary and the only code that signs. It
  allowlists this one pool, and its module-level caps can't be changed from config: 2
  ranges, $120 per deposit, $200 in total, 60–4000 ticks wide, centre within 1000 ticks of
  the price, 3 XLM kept spendable. `PAPER_ONLY=1` refuses every write.
- `tools/aqua_lp_manager.py` keeps one range (`width_ticks`, default 120) centred on the
  price, sized to `deploy_usd` (default $40). It re-centres after `recenter_grace_s` out of
  range, using whatever the wallet holds. **It swaps only if `swap` is on** (default off;
  see "Swapping" below). Otherwise, when one token runs short, it logs that and waits. It never autostarts (`/opt/aqua_lp.sh start`). Stopping it leaves
  the range in the pool.
- `tools/aqua_lp_recorder.py` is read-only and autostarts. Every 5 minutes it samples the
  price, claudio's ranges and the contract's reward bookkeeping for claudio. `/opt/aqua_lp.sh
  report [H]` compares actual accrual against `∫ tps × working_balance / working_supply dt`
  and reports time in range, the reward yield on deployed dollars and re-centre counts.
  It also records the training-data inputs below ("Training data").
- **No borrowing (corrected 2026-10-29).** XOXNO turned out to allow depositing AQUA but
  not borrowing it, so the AQUA in the wallet is the operator's own and there is no loan or
  borrow cost to model. The "borrowed AQUA" in the sections below describes the plan as
  first written.
- Rewards are claimed once a day (`claim_every_s` 86400, since 2026-10-29). A re-centre
  does not claim them: they accrue per account, not per range.

### Training data (recorded since 2026-10-29)

The event stream rebuilds the price path, every trade and every position change, but not
the reward weight of anyone else's liquidity, nor what decides the next period's emission.
Those exist only as current values, so the recorder snapshots them, all in `/opt/aqua_lp/`:

| File | Every | What |
|---|---|---|
| `pool_samples.jsonl` | 5 min | `liquidity_net` at each initialised tick within ±40 spacings (±2400 ticks) of the price; active, total raw and total weighted liquidity |
| `lp_samples.jsonl` | 1 h | every LP holding liquidity: its ranges with liquidity, weighted liquidity, working balance, ICE boost |
| `market.jsonl` | 1 h | the Aquarius AMM API's pool row (volume, TVL, APYs, `reward_tps`), the AQUA/USDC market's daily AMM/SDEX reward split, its vote snapshot (rank, votes by asset) and the vote totals |
| `pool_events.jsonl` | 1 h | the pool's stellar.expert event stream, appended past a cursor in `stream_state.json`, which also keeps the LP owner list. Same rows as `aqua_lp/fetch.py`; de-duplicate on `id` |
| `tx_costs.jsonl` | 1 h | for each manager tx: Horizon's `fee_charged`, ledger and close time (latency = close − `decided_ts`) |

The LP and tick captures are what let a replay compute `working_supply` at any price:
Σ over LPs of boost × the liquidity of their ranges that contain it. On the first pass the
LPs' summed raw and weighted liquidity came within 0.5% of the pool's totals (before the
stream had caught up past 2026-10-28); 65 of 183 owners held liquidity in 121 ranges, with
boosts from 1.0 to 2.5. An LP pass takes about 90 s of contract reads.

The stream was seeded from `aqua_lp/data/pool_events.jsonl`. On a new container, copy that
file into `/opt/aqua_lp/` before the recorder's first hourly pass, or it starts from the
pool's creation and catches up 25 pages (5,000 events) an hour.

### Swapping (drafted 2026-11-04; not deployed)

The bot sat idle twice because every exit downwards turned the range into AQUA: from
11-02 15:05 for about 17h, and from 11-04 00:30 for about 18h. Both times it was
restarted by a hand swap (5,000 AQUA, then 35,700 AQUA for 9.974 USDC, tx `0fa50031…`).

- `aqua_lp_trader.swap(sell, amount)`: AQUA↔USDC to self, as a classic SDEX path payment
  (Horizon's best strict-send path, hops limited to XLM/AQUA/USDC). Module caps:
  `MAX_SWAP_USD` $60 per swap; `MAX_SWAP_DAILY_USD` $150 over a trailing 24h, read back
  from Horizon so a restart can't reset it; `MAX_SWAP_COST` 1% (refuse a quote that much
  worse than the pool's price); a destination minimum 0.5% under the quote.
- `aqua_lp_manager.swap_plan()`: if `swap` is on and the short token starves a range below
  `min_usd`, it buys only that token's deficit, for a range of min(`deploy_usd`, everything
  above the keeps). It never sells the long token below the range's own need, so AQUA
  beyond the range stays AQUA. The swap is logged as a `swap` row with the pool price it
  was decided at.
- The recorder already treats every tx in `events.jsonl` as the manager's own, so swaps
  are excluded from outside flows and their fees are costed. `--report` adds a `swaps` line
  with the realised cost against the pool price. That is the live `swap_cost`.
- `recenter.py`'s `rebalance` now calls `swap_plan()` too. It used to rebalance the whole
  wallet to the range's ratio, which on the live wallet would have sold about $180 of the
  operator's AQUA at once. On the post era at the live default (120 ticks, 15 min grace),
  rebalance=True scores +$8.10 at `swap_cost` 0.6% and +$9.92 at 0.15% (the old rule gave
  +$6.98 at 0.6%); no-swap is unchanged at +$0.46. At `deploy_usd` 100 and 0.15%, swapping
  gives SCORE +$19.32 against +$0.37, with 50 swaps over 22.4 days (about $95 a day turned
  over), and PnL −$4.58 against −$17.74. The daily cap isn't modelled.

### XLM domain fund (2026-11-12)

The operator wants the rewards to pay for an xlm.domains name (about $10, paid in XLM).
`xlm_fund_share` (config, default 0; live 0.5) makes each daily claim owe that share of the
claimed AQUA to the fund. Once the debt is worth $0.05, the manager sells it with
`aqua_lp_trader.swap('AQUA', amount, buy='XLM')`, which is AQUA->XLM only, priced against the
pool price over the SDEX XLM/USDC mid, and under the same per-swap and daily caps. It's
logged as an `xlm_fund` row with `xlm_received`. A refused swap stays owed in `state.json`
(`xlm_fund_owed_aqua`) and is retried hourly. It keeps going past $10 (the operator's
choice). The XLM sits in the same wallet as the gas float, so the fund is the ledger of
`xlm_fund` rows, not a balance. `--report` prints an `xlm fund` line (lifetime XLM, value,
% of `XLM_FUND_TARGET_USD`), and because net worth holds no XLM, it adds fund swaps back
into p&l as a flow out. Taking the XLM out is manual: send it, then run
`/opt/aqua_lp.sh fund-paid [XLM] [--tx HASH]` (default: the whole fund balance), which appends
a row to `fund_payouts.jsonl`. The `xlm fund` line then shows `xlm_received` minus payouts,
so it starts again from zero, and a `fund paid out` line keeps the lifetime totals. It refuses
more than the fund balance, because the rest of the wallet is the gas float. Sending XLM
out doesn't touch p&l: net worth and `external_flows` count only AQUA and USDC. On 11-12 a 2,075 AQUA quote was a direct AQUA/XLM book, 0.29% under
fair.

**Effect on the data.** Neither the training data (pool-wide) nor calibration items 1–3
depends on the bot's policy. Swapping changes only the bot's own P&L and time-in-range
record, so `--report` windows should not straddle the date `swap` is switched on.

## Direction (agreed 2026-10-29)

The goal: run the live bot to gather data without losing money, then use that data in a
Numerai-style trainer for re-centring strategies. **The live bot and the trained
strategies stay unlinked for now. This is research.**

**What each part is for:**

- **The training data is public, not the bot's own record.** The pool's full event stream
  (every trade, every `pool_state` with its active liquidity, every position change, and
  the 12-hourly `set_rewards_config` reward rate since 2026-10-06) is enough to simulate any
  re-centring policy, now that the reward rule is known exactly. One input is not in the
  event stream: the total reward weight, `working_supply`. Its history has to be estimated
  (today it is about 1.5× the pool's active liquidity, the average boost); from now on the
  recorder captures it every 5 minutes.
- **The live bot calibrates the simulator.** One bot running one configuration is a single
  trajectory of a single policy, so it can't score others. What it can measure, and the
  simulator can't, is where reality differs from the model:
  1. `actual / model` accrual for a small unboosted range (the recorder report);
  2. execution: deposit and withdrawal slippage, failed transactions, gas;
  3. re-centre latency: how long the range really sits out before it moves.

  Those become the simulator's correction factors.
- **The simulator reuses the live manager's code.** It calls
  `aqua_lp_manager.centred_range` and `size_range` rather than reimplementing them, so a
  policy the trainer likes describes something the live bot can actually run.

**Risk while it runs (corrected by the backtest below).** The exposure isn't the $40 range.
It is every token the manager is allowed to use. (This was written with the AQUA borrowed,
when the book started flat; with no loan the AQUA is a long position from the start, and
"short against the loan" below means only that AQUA above the keep is sold.) Each exit downwards turns the range's USDC into AQUA, and the next range spends more
of the wallet's USDC, so a falling price converts **all USDC above `wallet_keep_usdc`** into
AQUA. Each exit upwards does the same to the AQUA above `wallet_keep_aqua`, making the book
short against the loan. At the defaults (`wallet_keep_usdc=5`, `wallet_keep_aqua=0`), that's
about $88 that can go long and $50 that can go short. Cap it before going live: set the
keep values so that only the amount you're willing to have converted is usable.

**Cautions for the trainer:**

- **The regime is young.** On 2026-10-29 the in-range rule had been live for 23 days, about
  46 reward periods. Walk-forward eras would be short and highly correlated, which is where
  a trainer finds noise. If the reward mechanics change again, as they did on 2026-10-06,
  trained strategies describe a game that no longer exists.
- **The kill criterion is set before the trainer is built** (YIELD.md §5: a criterion has to
  block something to mean anything). Build the trainer only if, after 1–2 weeks live:
  1. live `actual / model` accrual is within ±10%, **and**
  2. the best simulated re-centring policy beats doing nothing after all costs over the
     post-upgrade window, with the simulator corrected by the live numbers.

  If either fails, stop at the measurement.

**Sequence:**
1. Re-centring backtest over the post-upgrade window (below), for a prior.
2. Start the live bot.
3. After 1–2 weeks, check the calibration against the kill criterion.
4. Only then build the trainer on the simulator, with the live corrections.

## Target and scoring (agreed 2026-10-30, `aqua_lp/recenter.py`)

The trainer has no label to predict. Its candidates are re-centring policies (width,
grace, size, keep values, swapping or not), and each is scored by replaying it through the
simulator. **The target is the most reward + fees a policy earns after everything it costs,
with AQUA's price direction taken out.**

**SCORE, in USDC, on a fixed budget:**

    SCORE = rewards + fees − gas − swaps − interest − LVR − selling cost

- **Each term is valued when it accrues.** Rewards are paid in AQUA only. Each step's AQUA
  is valued at that step's pool price, as if sold when earned, less `aqua_sell_cost`
  (0.15%, the recorder's exit estimate on 2026-10-30). Swap fees come in both tokens; the
  simulator's fees are already USD at trade time (`prep.py` values the AQUA fees at the
  trade's price). Valuing at the end of the window instead would let direction back in: the
  same AQUA earned early in a rally would score more than AQUA earned early in a decline.
  Keeping AQUA after it's earned is a separate bet, and it belongs in the direction part.
- **LVR (loss-versus-rebalancing)** is what the range loses, per price step, against a
  portfolio holding the range's own AQUA at the start of the step: `x(p0)·Δp − ΔV`. It's
  the cost of being traded against at stale prices, and it grows with volatility and
  concentration, so it's what stops the narrowest range winning automatically. On an AMM
  the price moves only by trades, so trade-by-trade steps give the exact LVR, not a
  sampled one.
- **Fixed budget.** Every candidate gets the same book ($50 AQUA + $92.60 USDC). Time a
  policy spends idle or starved earns nothing and is not forgiven. A score per deployed
  dollar would excuse the live default's 94.5% idle time; this one doesn't.

**What's left is direction, and it's reported but never ranked on.** PnL against holding
splits exactly:

    PnL = SCORE + selling cost + direction
    direction = Σ over price steps of (AQUA the book holds − AQUA holding holds) × Δp

`recenter.py sweep` checks this identity on every row and refuses to write a report if it
is off by more than $1e-6 (worst so far: $6e-13). **Direction cancels in expectation, not
path by path:** for any policy, its expected value is zero if the price is a martingale.
But how widely it swings depends on how much AQUA the policy ends up holding, so it's
reported as risk: `dir` (realised), its daily sd, and `peak` (the most AQUA held beyond
what holding holds, in USD). The daily sd understates the risk whenever exposure builds
over days. Swapping to stay funded buys the falling side all the way down, so peak
exposure is the figure to read.

A one-way move through a range has almost no LVR. In the limit it is zero: a range that
turns all its USDC into AQUA on the way down loses nothing against a portfolio that
rebalances along with it. That conversion lands in `direction`. So narrow re-centring
ranges show small LVR and large direction swings, which is correct, and is why the risk
columns matter.

**Scoring across candidates.** Score is bucketed by UTC day from the window's start.
Holding scores 0 every day, so the t of the daily scores is the paired test against doing
nothing. For the trainer, the same structure as `numerai_engine`: the lower confidence
bound of the paired per-era difference from a pinned baseline policy, with the most recent
window sealed as a holdout until promotion. Not built yet: the robustness check that a
candidate still scores when its range is shifted by one tick spacing (the re-run below
showed rankings reorder at that scale).

**First results** (`out/recenter_post.txt`, `out/recenter_pool.txt`):

| era | policy | SCORE | /day | t | dir | peak | PnL |
|---|---|---|---|---|---|---|---|
| post (22.4 d, AQUA −21%) | 60 ticks, 1 h grace, swaps | **+$11.87** | +0.53 | 5.2 | −$16.87 | $87 | −$4.98 |
| post | 120 ticks, 15 min grace, swaps | +$6.98 | +0.31 | 4.5 | −$12.36 | $87 | −$5.36 |
| post | 1920 ticks, no swaps | +$0.83 | +0.04 | 17.9 | −$5.33 | $44 | −$4.50 |
| post | **live default** (120, 15 min, no swaps) | +$0.46 | +0.02 | 1.2 | −$17.20 | $86 | −$16.73 |
| pool (182 d, AQUA −16%) | 120 ticks, 1 h grace, swaps | +$26.18 | +0.14 | 5.4 | −$98.13 | $91 | −$71.85 |

1. **Every grid policy scores positive; every one still has negative PnL.** The edge is real
   but small (best: $0.53/day on $40 deployed), and price direction is several times larger.
2. **Swapping is what wins**, because policies that don't swap end up starved. The live bot
   deliberately doesn't swap, so the best policy here isn't one it can run yet.
3. **The swap cost assumption dominates the narrow rows.** `swap_cost` defaults to 0.6%;
   the recorder's exit estimate puts selling AQUA at about 0.15%. At 0.15% the top row's
   swap cost falls from $5.67 to $1.44 and SCORE rises to +$16.03. Measuring it live is
   worth more than any parameter in the grid.
4. **Pool-era rewards before 2026-10-06 are hypothetical** (the old rule paid differently),
   and the eras are short and correlated, so the t values overstate confidence.

**Open:** kill-criterion item 2 says "beats doing nothing after all costs". Under SCORE,
most policies pass; under PnL, none do. Decide which one the criterion means before the
1–2 week check.

## Calibration check (2026-11-08)

`/opt/aqua_lp.sh report 93`, the longest window that doesn't cross the 11-04 19:36 switch to
swapping: **actual/model accrual 0.993** (13,901 vs 14,006 AQUA; 0.994 over 168h). That
passes item 1 of the kill criterion (±10%). The live swap cost is **0.323%** of notional
(9 swaps, $409 sold), between the backtest's 0.6% and the recorder's 0.15% estimate. Net
p&l was −$26.88 over 93h, almost all of it AQUA's price falling on the ~722k AQUA the
wallet holds.

## In/out model (2026-11-08, `aqua_lp/inout/`)

The operator's direction: **maximise AQUA tokens**, train on **real data only**, and run the
whole Numerai-style system now, on a tiny dataset, so it improves as data accrues. The
question is when to be in the pool and when to be out. Range width and re-centring stay
the live manager's.

    aqua_lp/inout/snapshot.py    freeze v/aqua_lp (= /opt/aqua_lp) into data/<stamp>/, + manifest
    aqua_lp/inout/dataset.py     hourly table, replay, perfect schedule -> out/table.jsonl
    aqua_lp/inout/train.py       SELECT walk-forward, HOLDOUT once -> out/model.json, train_report.txt
    aqua_lp/inout/recommend.py   last 12h of /opt/aqua_lp -> {"recommend": "in"|"out", ...}

Run with `~/.venvs/aqua-ml/bin/python` (numpy 2.5.4 and scikit-learn 1.9.1, pinned to the
container's versions). `recommend.py`, `features.py` and `model.py` are pure Python, and
the model is JSON, so the same file answers on the host and in the container. Both are
checked: the JSON reproduces sklearn's probabilities, and the live features match the
training table.

- **AQUA numeraire.** "Out" holds everything as AQUA and earns 0 AQUA. "In" runs the live
  config (120 ticks, 15 min grace, swaps, $100) and is scored in AQUA, with USDC valued at
  each moment's price. Being in therefore carries AQUA's direction: the range holds USDC,
  so it gains AQUA when AQUA falls. That is part of the objective.
- **Real data** means the recorder era, 2026-10-29 onward. Everyone else's
  `working_supply`, from the contract every 5 min, replaces `boost_ratio`
  (`recenter.simulate` now takes it as an optional 7th step element; results without it
  are unchanged). `reward_mult` is the live 0.993. Recorder outages (3.5h on 10-30, 15.6h
  on 11-03) are excluded hours.
- **The perfect schedule** is a 2-state dynamic programme over each hour's always-in AQUA
  gain, with an entry/exit cost of the USDC leg's swap (0.323% of $50) plus gas: about
  1,280 AQUA per round trip.
- **Models** predict that schedule from 15 features, the 12h window of trades plus the
  contract's reward weight. They are ranked by the AQUA their decisions make, never by
  accuracy. Candidates: logistic regression, shallow trees (optionally weighted by
  |hourly gain|, optionally with hysteresis), and four untrained momentum rules.
  Walk-forward over SELECT chooses one, and HOLDOUT (last 72h, 12h embargo) scores it
  once. It passes only if it beats both always-in and always-out there.

**First run (snapshot 20261108T2231Z: 9.0 days, 216 valid hours, AQUA −7.6%):**

| schedule, whole window | AQUA | switches |
|---|---|---|
| always out | 0 | 0 |
| always in | +781 | 1 |
| perfect | +65,928 | 19 |

Always-in earned 44,451 AQUA of rewards. LVR, swaps and price exposure took back all but
781 of them. Hindsight is worth a lot, so the decision is worth modelling. **But no
candidate beat always-out in the SELECT walk-forward.** The best, "in if the 3h return <
0", made −2,750 against always-in's −9,433. On HOLDOUT it lost 3,274 AQUA, while
always-in made +19,303, within 2% of perfect: **FAIL.** With 132 SELECT hours that's
expected, and it's the honest answer: the system runs, and there is no evidence yet.

**Fixed ranges (2026-11-09, the operator's mechanics, now the only ones in the code).**
The signal is TRUE/FALSE, once an hour. FALSE→TRUE swaps half to USDC and opens one
120-tick range centred on the price. That range is **never re-centred** while TRUE.
TRUE→FALSE withdraws and swaps any USDC back to AQUA. Re-centring therefore takes one
FALSE hour. Each trip (entry e, exit x) is valued exactly by its own replay (`G[e][x]`
in `out/trips.json`, `recenter.simulate` with grace set to forever). The perfect schedule
is a DP over trip pairs with at least one FALSE hour between trips, and models are scored
by the trips their signal makes. No trip may span a recorder outage.

| schedule, 10-30 → 11-08 | AQUA | on the AQUA in the pool | trips |
|---|---|---|---|
| always out | 0 | 0% | 0 |
| always in (one range, forced out by the outage) | +7,295 | +2.0% | 3 |
| perfect | **+43,621** | **+11.9%** (5.9% of the book) | 18 |

Every perfect trip falls in a stretch when AQUA's price drops (−0.2% to −1.2%), and 12 of
the 17 gaps between trips are one-hour re-centres. The perfect schedule is in for 184
hours, in range for 163 of them. Training on these labels, a logistic regression
(C=0.3, hysteresis 0.15) was the first candidate to beat both baselines in the SELECT
walk-forward (+745 against −516 and 0). On HOLDOUT it made +6,677 against always-in's
+7,970 and perfect's +17,759: **FAIL**, narrowly.

**Range-state features (2026-11-09).** Under fixed ranges, what a model should do depends
on its own position, so it now also sees `in`, `hrs_in`, `dist` (the price's distance
from the range centre, in half-widths), `inside` and `hrs_out` (hours outside the range).
Labels are no longer the perfect schedule's TRUE/FALSE. Every reachable state (out at
hour t, or in since e at hour t) is labelled with the best action from it, using the
exact value-to-go over trips (`dataset.value_to_go`, `policy_samples`). Following those
labels reproduces the optimum exactly. That gives 11,388 states on this snapshot. Each
model has two heads: `enter` on out-states, using market features, and `stay` on
in-states. One head on both had out-states (dist 0) share leaves with "centred in range"
and never entered. Pure re-centring rules (step out after 1, 2 or 4h outside) are
untrained references. Result on 20261108T2231Z: the chosen model (logit C=0.3, weighted,
hysteresis 0.15, market features in both heads) made +2,836 in the SELECT walk-forward
against always-in's −516. The state features tied or lost there. On HOLDOUT it made
+210 against always-in's +7,970: **FAIL**. Every re-centring rule lost on SELECT.
`recommend.py` computes the same state from the live range, the manager's `open` event
and the samples.

**Finer steps (2026-11-09).** The live manager polls every 60 s and re-centres after
15 min out of range, so an hourly signal was too coarse. The step is now
`dataset.py --step` (seconds), **5 min by default**, the recorder's own cadence. Trip
values are stored as numpy arrays in `out/trips.npz`. To keep the labelled states
manageable, in-states are kept for entry lags 1–12 steps and then a ladder growing by
about a third. The hourly run reproduces exactly (+43,621).

| step | perfect AQUA | on the AQUA in the pool | trips | chosen model, HOLDOUT | always in, HOLDOUT |
|---|---|---|---|---|---|
| 60 min | +43,621 | 11.9% | 18 | +210 | +7,970 |
| 15 min | +48,971 | 13.3% | 22 | −3,404 (rule ret_3h < 0) | +7,970 |
| 5 min | +52,938 | 14.4% | 23 | 0 (never enters) | +7,954 |

A finer step raises the ceiling, but no model passes at any step. On SELECT, always-in
loses (−6,928 in the walk-forward, mostly the 11-03 → 11-05 fold), so the models that
stay out score best there. On HOLDOUT AQUA fell and staying in won.

Re-run as data accrues: `snapshot.py && dataset.py && train.py`. `out/model.json`
records whether it passed, and `recommend.py` repeats that in every answer. Nothing
calls it from the live manager.

## Re-centring backtest under the current rule (2026-10-29, `aqua_lp/recenter.py`)

The live manager's policy (its own `centred_range` / `size_range`) runs on replayed pool
trades:
- **Rewards** use the contract's formula, `tps × L / (working_supply + L)`, in range only,
  with tps from every `set_rewards_config`.
- **The one estimated input:** `working_supply` is taken as 1.5× the pool's active
  liquidity, the ratio measured live on 2026-10-29; 1.2 and 2.0 are swept.
- **The book:** $50 of borrowed AQUA plus claudio's $92.60 USDC, with the loan at 10% (0% and
  30% swept).
- **The baseline:** doing nothing (holding the borrowed AQUA) is flat by construction, so
  every PnL figure is the policy's alone.
- `rebalance=True` adds the one thing the live bot doesn't do: swap the long token for the
  short one, at 0.6%, when the wallet can't fund a range.

Results are in `aqua_lp/out/recenter_post.txt` and `recenter_pool.txt`.

**Re-run 2026-10-29 after two fixes** (same data, so only these changed):
`centred_range` used to floor the lower edge, which could leave the price at the very top
of a two-spacing range (the live bot opened one 2 ticks under its upper edge); it now
rounds, keeping the price within 30 ticks of the centre. And there is no loan: PnL is
against holding the same AQUA and USDC, and doing nothing itself lost $10.57 post-upgrade
($8.17 over the whole history) on the $50 of AQUA. The old outputs had 10% interest in
them; with it added back, **the centring fix moves the average row by −$0.04
post-upgrade (21 better, 21 worse) and +$1.15 over the whole history (13 better, 27
worse)**, but single rows swing by up to ±$8 and ±$31. Width 60 is unchanged (a
one-spacing range has only one placement). That instability is the finding: moving a
range by one tick spacing reorders the ranking, so these PnLs are mostly path luck.

**Post-upgrade, 2026-10-06 → 10-28 (22.4 days, AQUA −21%). Every one of the 78 configurations
loses against holding.**

| policy | PnL | rewards | fees | price exposure | gas + swaps | in range | idle |
|---|---|---|---|---|---|---|---|
| **live default** (120 ticks, 15 min grace, no swaps) | **−$16.73** | $0.44 | $0.17 | −$17.13 | $0.21 | 5% | 94.5% |
| best now: most rewards (60 ticks, 15 min grace, swaps) | −$2.81 | $18.61 | $5.09 | −$14.01 | $12.49 | 94% | 0% |
| best before the fix (240 ticks, 1 h grace, swaps) | −$10.21 (was −$2.15) | $4.76 | $1.69 | −$13.47 | $3.19 | 95% | 0% |
| widest (1920 ticks, 1 h grace, no swaps) | −$4.53 | $0.65 | $0.28 | −$5.37 | $0.09 | 99.6% | 0% |

**Why the live default sits idle 94.5% of the time.** The price fell steadily from the
start. Seven downward exits in the first ~30 hours turned all the USDC above
`wallet_keep_usdc` into AQUA, and a centred range needs both tokens, so the wallet could
not fund another for the remaining 21 days. The live bot has the same failure mode;
it has not hit it only because the price has been roughly flat since it started.

**Whole pool history, 2026-04-29 → 10-28** (182 days, AQUA −16%; rewards before 10-06 are
hypothetical, using the post-upgrade median rate):
- **With swaps, so always funded and in range 96–100% of the time:** every row loses. The
  best is −$3.41 at 1920 ticks (was −$7.53 with interest). Rewards and fees are both smaller
  than the loss from price exposure.
- **The no-swap rows show up to +$19, and that's a direction bet, not the strategy.** They sit
  idle 83–98% of the time: the wallet sold out of AQUA in the May–June rally and then held
  USDC through the decline. Rewards in those rows are under $9.

**What it says:**
1. **Price exposure is the whole result.** In-range rewards are real but small: about
   $0.85/day for $40 kept in range at the narrowest width, $0.20/day at 240 ticks. That's
   one AQUA move of a few percent. The reward-model inputs barely matter (boost ratio and
   reward multiplier each move PnL by under $1), because rewards are a small term.
2. **The live default is the worst shape for a falling market.** It ends up idle and
   fully converted, holding the bad side.
3. **Narrow ranges earn the most rewards and pay it back in swaps and price exposure.**
   Wider ranges lose least, because they do the least.
4. **So no policy tested pays for itself.** With the live data still to come, the backtest
   puts kill-criterion item 2 (simulated policy beats doing nothing) at **failed on the data
   available**. Over a 22-day falling window that's no surprise, and it's why the live
   calibration still matters. A re-run on a flat or rising stretch is the missing check.

**For the live run:** the measurement's job is item 1, `actual/model` accrual. That only
needs time in range, not profit. Narrow the exposure so the measurement is cheap: cap the
usable USDC and AQUA with the keep values (see "Risk while it runs") and expect it to
lose roughly in proportion to how far AQUA moves.

## Verdict (2026-10-28, superseded by the correction above)

**The kill criterion passes, but only at ±0.3%, and only because of how Aquarius pays
rewards.** Fees, borrow cost and the put-like payoff do not make money at any width. What
makes money is that **AQUA rewards follow position liquidity, in range or not**, so the
narrowest possible range collects a share of emissions far larger than its dollar
value. That is an incentive quirk, not a market edge. It is already being farmed (owners
of 60–120 tick ranges took 35% of all rewards paid), and Aquarius can change it at any
time. If they do, the strategy is worse than holding.

Pool era, 2026-04-29 → 2026-10-28, 182 days, every real trade replayed. Defaults: ±0.3%,
50/50 XLM/EURC, martingale, HF floor 1.5, max debt $60, $10 steps, tranche laddered,
rewards at 0.7× pro-rata:

| | return | vs. hold | max DD |
|---|---|---|---|
| **Strategy, ±0.3%** | **+56%** | **+$92** | 29% |
| same, rewards ×0.5 | +19% | +$37 | 34% |
| same, rewards ×0 | −33% | −$42 | 48% |
| same, rewards paid only in range | −31% | −$38 | 47% |
| No borrowing, tranche only, ±0.3% | +30% | +$53 | 27% |
| Strategy, ±1% / ±2% / ±5% / ±10% | −8% / −13% / −5% / −4% | −$4 / −$11 / +$1 / +$2 | 32–38% |
| Hold collateral + tranche | −5.5% | — | 35% |
| Leveraged spot AQUA, lump | −6.7% | | 38% |
| Leveraged spot AQUA, dip-buying ladder | −11.6% | | 47% |
| Stable-pair LP (USDC/EURC) | −5.7% | | |

The brief's question was whether fees and rewards beat borrow APR, rebalance costs and the
downside of being put AQUA. **Fees alone never do.** At ±0.3% they total $6.8 over 182
days, against $21 of gas. **Rewards do, by $193**, and nothing else in the P&L comes
close.

## What the data showed

### Sources (verified, see memory `stellar-history-sources`)
- **Pool** `CBRUQ7I6…YYZ7`: created 2026-04-29, 0.30% fee, tick spacing 60 (one spacing
  is 0.6%, so **±0.3% is the narrowest range that exists**). Full event stream from
  stellar.expert: 138,479 events, 36,882 trades. Each trade is followed by `pool_state`
  (sqrt price, tick, active liquidity), so fee share is computed per trade, not estimated.
- **Prices**: Horizon hourly AQUA/USDC, XLM/USDC, EURC/USDC from 2025-09-24. AQUA
  −68% over the year, −25% (choppy) over the pool era.
- **Blend** BLNT v3 Fixed `CACSQWCM…MCY7`: created 2026-10-25, so there is no rate history.
  XLM collateral factor 0.75, EURC 0.95, USDC liability factor 0.95. USDC 41% utilized,
  3.6% borrow APR, about $7.1k borrowable before max utilization. At $100 none of that
  binds. The borrow rate comes from the pool's own interest-rate curve.
- **Gas**, measured from real transactions: deposit 0.15 XLM, withdraw or claim 0.0075 XLM.
  The deposit fee is the largest cost at ±0.3%, because it opens about 3.5 ranges a day.

### Calibrations (`prep.py`), each larger than any swept parameter
1. **The protocol takes 50% of the fee.** LPs net 0.15%, not 0.30%, which is half of the
   API's "fee APY".
2. **Rewards follow liquidity whether or not the position is in range.** Replaying every
   position and claim and testing two rules: owners in the lowest in-range quintile were
   paid **16×** what an in-range-only rule predicts, against 0.83× under the all-liquidity
   rule. Across all quintiles the all-liquidity rule stays within 0.83–1.30×.
3. **Rewards follow liquidity, not value.** Range width varies about 200× across claimants,
   while paid/predicted varies only 0.69–1.30×. The narrowest bucket is paid 0.69×,
   possibly because of ICE boosts held by others. That is the source of the default
   `reward_mult=0.7`.
4. Historical emission rates come from the claims, week by week. The median is 4.3 AQUA/s
   against today's advertised 3.14, so emissions have been falling.

### Sweep results (`out/report_pool.txt`, `out/report_year.txt`)
- **Width is the only parameter that matters.** ±0.3%: +40% to +58% in every
  collateral/HF/rule cell except `stop`. All wider ranges are within a few points of
  holding, mostly below it.
- **Martingale beats fixed beats stop** at ±0.3% (+55% / +49% / +9% median), because more
  open ranges means more liquidity collecting rewards, not because averaging down pays.
  At wider ranges the martingale is the worst rule.
- **Borrow APR barely matters** at this size: 15% instead of 3.6% costs about $3 over 182
  days. Swap cost is noise. Gas is the largest cost.
- **The laddered tranche is worth about $55 over keeping it in the wallet** (+56% against
  +20% at ±0.3%), because its AQUA-only ranges collect rewards too.
- **Borrowing adds about $40 over no borrowing** (+$92 against +$53 vs. hold) and brings
  all of the liquidation risk.

### Stress test: the year (2025-09-24 → now, AQUA −68%)
Before 2026-04-29 the pool did not exist. Fees, depth and emissions for that stretch are
carried at pool-era medians scaled with price. **The year's headline returns (+370% at
±0.3%) are an artifact of valuing modeled AQUA rewards at the higher pre-pool prices, so
ignore them.** The stress test is useful only for the debt rules:

- **XLM-only collateral is liquidated at every width** (HF 1.3 and 1.5, one liquidation
  each). With **EURC-heavy collateral there is no liquidation in any configuration.** XLM
  falls together with AQUA, as the brief warned, and at 0.75 against 0.95 it also
  supports less debt per dollar.
- With rewards at zero, every width loses 61–73% against −42% for holding. The put-like
  payoff averaged down through a −68% decline is as bad as the brief expected.

## Risks, in order

1. **The reward rule is the whole edge, and it is a quirk.** If Aquarius switches to
   paying in-range liquidity, or to value, the ±0.3% strategy goes from +56% to about −31%.
   YIELD.md already noted Aquarius's reward mechanics are being reworked. Anyone can see
   this edge, and farmers already take 35% of the pool's rewards. More farmers dilute it
   directly.
2. **Rewards are inferred, not read from the contract.** The rule was fitted from 520
   claims. ICE boosting is not modeled beyond the 0.7× haircut, and an unboosted $150
   position may do worse than the median claimant.
3. **Only six months of real data**, and AQUA in that window was choppy rather than
   trending. The trending year shows what happens without rewards.
4. **The ending book holds AQUA.** At the end, 20–25 ranges are still open and marked at
   mid. Exiting them costs swaps that the equity curve does not include.
5. **Operational load.** About 3.5 deposits a day and ~640 position opens over six months
   is a bot, not a manual strategy.

## If this goes further

- **Measure first, live:** open one ±0.3% range for ~$10 with no borrowing and compare
  `get_user_reward` accrual against the model's prediction over a week. That checks
  calibrations 2 and 3 directly and costs nothing meaningful.
- **Drop the debt.** The no-borrow version keeps about 55% of the gain with no liquidation
  path. If borrowing is kept, use EURC-only collateral.
- The pure reward-farming version (narrow AQUA-only ranges, no USDC leg) was not swept as
  its own family. It is the obvious next variant to test.
