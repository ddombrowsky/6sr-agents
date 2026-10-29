# AQUA_LP.md — Blend-funded USDC/AQUA concentrated LP

**Written 2026-10-28.** Backtest of the brief "Blend-funded USDC/AQUA concentrated LP",
sized to the mm-stable live account: ~$100 of collateral in BLNT v3 Fixed plus a ~$50
AQUA tranche the operator already holds. Code in `aqua_lp/` (`fetch.py` → `prep.py` →
`backtest.py` → `report.py`). `aqua_lp/data/` is gitignored (rebuild with `fetch.py all`,
~40 min at stellar.expert's rate limit); of `aqua_lp/out/`, only the two `report_*.txt`
sweep summaries are committed.

## Verdict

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
