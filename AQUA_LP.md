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
  range, using whatever the wallet holds. **It never swaps**: when one token runs short it
  logs that and waits. It never autostarts (`/opt/aqua_lp.sh start`). Stopping it leaves
  the range in the pool.
- `tools/aqua_lp_recorder.py` is read-only and autostarts. Every 5 minutes it samples the
  price, claudio's ranges and the contract's reward bookkeeping for claudio. `/opt/aqua_lp.sh
  report [H]` compares actual accrual against `∫ tps × working_balance / working_supply dt`
  and reports time in range, the reward yield on deployed dollars and re-centre counts.
- The operator borrows AQUA (XOXNO) and manages that loan by hand. Nothing here reads or
  touches it.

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
