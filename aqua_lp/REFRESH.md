# Refreshing the AQUA in/out data and models

How to turn the recorder's growing data into a new perfect schedule, a retrained model
and an updated chart. The background is in `../AQUA_LP.md`, sections "In/out model"
onward; the code is in `inout/`.

## What is being collected, and why it stays useful

The recorder runs in the `ssr_agent09` container as the supervisor program
`aqua_lp_recorder`. It autostarts with the container and never signs anything. It writes
to `/opt/aqua_lp/`, which is `v/aqua_lp/` on the host. The training pipeline reads two
files. The rest are kept for later work.

| file | cadence | used by training | what it holds |
|---|---|---|---|
| `samples.jsonl` | 5 min | yes | the contract's `working_supply` and `tps` (everyone else's reward weight), the price, and the bot's own range and wallet |
| `pool_events.jsonl` | hourly pass | yes | every pool event (trades, `pool_state`, positions, `set_rewards_config`), from stellar.expert or, since it started answering 402, Soroban RPC |
| `pool_samples.jsonl` | 5 min | not yet | liquidity_net within ±40 tick spacings of the price |
| `lp_samples.jsonl` | hourly | not yet | every LP's ranges, weighted liquidity and ICE boost |
| `market.jsonl` | hourly | not yet | Aquarius pool stats, the market's reward split and votes |
| `events.jsonl`, `tx_costs.jsonl` | per manager tx | `recommend.py` | the live manager's opens, withdrawals, claims and swaps, and their fees |

None of this depends on how the live manager is configured. Training replays its own
hypothetical range on the pool-wide data, so the data stays valid whatever the bot does.
There is one small bias: the bot's real range is part of the pool's active liquidity, so
the replay's fee share is diluted by about 3.5% while both are in range. That's the
bot's median share of active liquidity over the last 2,000 samples, measured 2026-11-09.
The reward side is exact, because the bot's own working balance is subtracted.

Checked 2026-11-09: all files current, no duplicate or out-of-order event ids, no market
errors in the last day, disk 61 GB free (the data grows by about 1 MB a day).

### What can break it

- **The recorder stops for more than about 7 days.** The public RPC (`mainnet.sorobanrpc.com`)
  keeps about 120k ledgers, and stellar.expert now wants payment. Pool events older than
  that are then gone. The recorder logs `event stream GAP` when that happens. The 5-min
  samples are lost for any outage, whatever its length; a training step needs a sample
  at least every 15 min (`dataset.MAX_SAMPLE_GAP_S`).
- **Transient DNS failures** on `soroban-rpc.aqua.network` drop single samples (49 in the
  first 10 days). Once since 11-08 that made a 15.8-min gap, which invalidates one step.
  It's harmless at this rate.
- **The reward rule changes again** (as on 2026-10-06). Labels from before the change
  describe a game that no longer exists. Watch for `apply_upgrade` or `commit_upgrade`
  in `pool_events.jsonl`.

### Health check

```
docker exec ssr_agent09 supervisorctl status aqua_lp_recorder
docker exec ssr_agent09 bash -c 'grep -E "events via|GAP|failed:" /opt/aqua_lp/aqua_lp_recorder.log | tail -5'
ls -la v/aqua_lp/*.jsonl        # samples/pool_samples within ~5 min; the rest within ~1h
```

`event stream: stellar.expert failed (HTTP 402 ...), using RPC` followed by
`+N events via https://mainnet.sorobanrpc.com` is the normal state now. `GAP` is not.

## Refresh, step by step

All from the worktree root, with the research venv (numpy 2.5.4 and scikit-learn 1.9.1,
pinned to the container's versions):

```
PY=~/.venvs/aqua-ml/bin/python
$PY aqua_lp/inout/snapshot.py              # 1. freeze v/aqua_lp -> inout/data/<UTC stamp>/, latest -> it
$PY aqua_lp/inout/backfill.py --validate   # 1b. optional: estimated samples 10-06 -> 10-29
$PY aqua_lp/inout/dataset.py --step 300 --backfill   # 2. table, trip values, perfect schedule
$PY aqua_lp/inout/train.py                 # 3. SELECT walk-forward, HOLDOUT once -> model.json
$PY aqua_lp/inout/chart_data.py            # 4. CSV for the chart page
python3 aqua_lp/inout/recommend.py --dir v/aqua_lp   # 5. live answer (pure Python)
```

1. **snapshot.py** copies each file up to its last complete line and writes
   `manifest.json` (rows, spans, sha256). Snapshots are about 40 MB each and gitignored.
   Delete old ones by hand. Everything downstream reads `inout/data/latest` unless given
   `--snapshot`.
1b. **backfill.py** (2026-11-18) writes `<snapshot>/samples_backfill.jsonl`: 5-min
   samples from the first `set_rewards_config` after the 10-06 upgrade (10-06 16:05) to
   the recorder's first sample. tps is exact. working_supply is rebuilt from
   `position_update` ranges at the `pool_state` tick, times each LP's boost. Given the
   true boosts that matches the recorded value at 1.000. **The boosts are estimated**:
   the hourly LP pass only began 10-29. Claims calibrate their ratios (with true boosts,
   claims match the accrual model per LP within +-1.5%), but not their level, since
   scaling every boost alike leaves every claim unchanged. So the level is pinned at the
   10-29 boosts. `--validate` replays this on the recorder era from its end boosts: mean
   |error| 0.075 on working_supply (p5 0.86, median 0.95, p95 1.03), no better than plain
   frozen boosts (0.074). Read the backfill's reward side as about +-10%, probably a
   little generous. Without `--backfill`, dataset.py ignores the file. With it, rows
   whose 12h window touches a backfilled sample are marked `est`, and train.py refuses
   one in HOLDOUT. The 5-min build over 43 days took 9 minutes, and training took 10.
2. **dataset.py** writes `inout/out/table.jsonl` and `inout/out/trips.npz`, and prints
   always-out, always-in and the perfect schedule. `--step` is in seconds: 300 (the
   default), 900 or 3600. The cost grows with the square of the step count: at 5 min, 10
   days took 33 s and 440 MB, so a month would be about 5 minutes and about 4 GB. Use
   `--step 900` if that becomes a problem.
3. **train.py** writes `inout/out/model.json` and `train_report.txt`. Options:
   `--holdout-h 72 --embargo-h 12 --folds 3`. As data grows, lengthen the holdout
   (`--holdout-h 168` once there are a few weeks), or a 3-day window will keep measuring
   which way AQUA went those days. `model.json` records `passed`, and `recommend.py`
   repeats it in every answer.
4. **chart_data.py** writes `inout/out/schedules.csv` for the "AQUA Perfect Schedule"
   page (https://claude.ai/artifact/XkjtnaBTfbY9HjoNbETryV). To refresh the page, ask
   Claude to upload the new CSV and point the page's dataset at it, or replace the file in
   the page's Sources panel. **The page's code assumes one row per hour.** A 5- or 15-min
   CSV needs the page's step handling updated first. Until then, use `dataset.py --step
   3600` and `train.py`, then `chart_data.py`, for a CSV the page can show.
5. **recommend.py** prints `{"recommend": "in"|"out", "p_in", "features", "passed_holdout"}`.
   Nothing in the live manager calls it.

Keep the outputs of different steps apart if you compare them. `inout/out/` holds
whichever run was last, and `inout/out/step900/` holds the 15-min run of 2026-11-09.

## Constants to re-measure

These live at the top of `inout/dataset.py`. They come from the live report and should
be updated when it drifts:

| constant | value | source |
|---|---|---|
| `LIVE_SWAP_COST` | 0.00323 | `/opt/aqua_lp.sh report H`, the `swaps` line |
| `REWARD_MULT` | 0.993 | the same report, `actual/model` |
| `XLM_USD` | 0.1459 | the same report, `tx fees` line |
| replay range | 120 ticks, $100 | `replay_cfg()`; keep it in step with `/opt/aqua_lp/config.json` if the operator changes the live width or size |

Run the report inside the container:
`docker exec ssr_agent09 /opt/aqua_lp.sh report 168`. Don't let a report window cross a
change to the live config (swapping went live on 2026-11-04 19:36 EST).

## Results so far (snapshot 20261108T2231Z, 9.9 days)

| step | perfect AQUA | on the AQUA in the pool | best model on HOLDOUT | always in on HOLDOUT |
|---|---|---|---|---|
| 60 min | +43,621 | 11.9% | +210 | +7,970 |
| 15 min | +48,971 | 13.3% | −3,404 | +7,970 |
| 5 min | +52,938 | 14.4% | 0 | +7,954 |

Snapshot 20261111T2111Z (12.8 days, 5-min steps; 13h sample hole 11-10 15:32 -> 11-11
04:27 from a container restart): perfect +66,850 (18.2%), always-in +3,193 over the whole
span. SELECT always-in +8,968, best walk-forward +2,555. HOLDOUT (11-08 19:45 -> 11-11
19:45): model 0 (never enters), always-in −1,280, perfect +14,359. FAIL, a tie with
always-out. The 11-08 model scored on the days after its snapshot (11-08 22:35 -> 11-11
19:40, unseen) also never entered: 0 vs always-in −7,495. Old outputs are in
`inout/out/snap20261108_step300/`.

Snapshot 20261118T2314Z (19.9 valid days, 5-min steps, `--holdout-h 168`; host reboot
lost ~9h of samples on 11-17). Constants re-measured from the 168h report of 11-18:
`REWARD_MULT` 0.984, `LIVE_SWAP_COST` 0.00357, `XLM_USD` 0.1370. Whole span: perfect
+114,388 (31.1%), always-in +21,699; price −16.3%. SELECT (10-30 -> 11-11): always-in
−8,316, perfect +46,681, and every model scores 0 or worse walk-forward, so the chosen
one (logit C=0.03, all features) never enters. HOLDOUT (11-11 22:40 -> 11-18 22:40):
model 0, always-in +6,155, perfect +49,024. FAIL, now behind always-in rather than tied.
`dataset.py` also now skips an entry step with no samples after it (the last step of a
snapshot), which crashed `recenter.simulate` with a zero-day replay. Old outputs are in
`inout/out/snap20261111_step300/`.

Same snapshot **with the backfill** (`--backfill`, 42.7 days from 10-07 05:00, price
−35.6%; 6,565 of SELECT's 9,768 valid steps estimated). Whole span: perfect +207,710
(73.3%), always-in +32,824. SELECT walk-forward folds (10-16 / 10-24 / 11-02 starts; the
first is all backfill, the third all real): always-in +3,560 / +25,743 / +1,468 =
+30,772. Chosen: tree depth 3, weighted, all features, +6,933 / +19,770 / +11,871 =
+38,574. **This is the first model to beat always-in on SELECT**, and it does so on the
all-real fold too. HOLDOUT (the same 11-11 22:40 -> 11-18 22:40 as above): model +4,567 in
17.9h over 6 trips, always-in +6,155 in 158.5h, perfect +49,024. FAIL, short of always-in
by 1,588, but it no longer collapses to never entering. Outputs without the backfill are in
`inout/out/snap20261118_step300/`.

**Sensitivity, backfilled working_supply x1.07** (`backfill.py --ws-scale 1.07`, the
validation's median bias; `dataset.py --backfill samples_backfill_x1.07.jsonl`). The same
spec is chosen and its SELECT walk-forward rises to +45,049 against always-in +29,983,
with the all-real fold unchanged at +11,871. **HOLDOUT collapses to −38,663** (27 trips):
from 11-14 22:00 to 11-15 10:00, during the 8% drop, it entered and left at nearly every
5-min step, about 1,700 AQUA of swaps and price each time. So a 7% change to an estimated
input in the first 23 days flips the HOLDOUT result from −1.6k to −45k against
always-in. **The SELECT win is not robust.** The depth-3 tree with no band
(`band=0.0`) has no hysteresis and chatters near its threshold. Outputs are in
`inout/out/snap20261118_bf_x1.07/`. `inout/out/` was restored to the x1.0 backfill run.

No model has passed. The perfect schedule is mostly a call on AQUA's direction over the
next few hours, and SELECT (always-in −6,928) and HOLDOUT (always-in +7,970) were
opposite regimes. More recorder-era data is the main need. After that come two ideas from
`../AQUA_LP.md`: a direction model trained on the long real price history
(`pool_events.jsonl` back to 2026-04-29, Horizon bars back to 2025-09), and inputs from
other venues (classic-DEX AQUA, XLM).
