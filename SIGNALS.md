# SIGNALS.md — scoping Numerai Signals as a domain

**Written 2026-10-22.** Scoping, not a plan of record. This is NUMERAI.md's "Future: a
Signals domain" section, argued against the nine criteria at the top of FUTURE.md and
against what Classic has already taught. Domain name: `signals` (`DOMAIN=signals`,
`domain_signals.py`, `template_repo_signals/`, `tools/signals_engine.py`).

**Timing is already decided and this document does not change it.** NUMERAI.md sets the
decision point for starting Signals as the first resolved live comparison of evolved vs
`6sr_template`. Round 1367 resolves around 2026-12-29, so that comparison lands in early
January 2027. Phase 0 below is the exception. It is a measurement, not domain code. It
runs outside the loop and decides whether that January decision has anything to decide.

---

## Facts checked today, not assumed

Queried `https://api-tournament.numer.ai` anonymously on 2026-10-22, from inside
`ssr_agent07`:

| Item | Value |
|---|---|
| Current data version | **`signals/v3.1`**. Only `live*` files remain under v3.0. The `example-scripts/signals` notebook still says v3.0 and is stale. |
| `train.parquet` | 2.18 GB, 4,329,443 rows, 1,068 cols, dates 2003-01-03 → 2018-12-28 (835 weekly eras, ~5.2k tickers/era) |
| `validation.parquet` | 1.40 GB, 2,717,738 rows, dates 2019-01-04 → 2026-10-16 (407 weekly eras, ~6.7k tickers/era). **Targets resolved through 2026-07-17.** |
| `live.parquet` | 4.4 MB, 7,149 tickers. US 2,484 · JP 1,162 · TW 484 · CN 387 · KR 385 · GB 240 · AU 238 · CA 205 … |
| `train_/validation_neutralizer.parquet` | **7.38 GB / 4.65 GB**, 300 `neutralizer_*` columns |
| `*_benchmark_models.parquet` | 23 MB / 17 MB, **one** benchmark: `lgbm_jupiter_60` |
| `validation_example_preds.parquet` | 17 MB (the notebook's public stand-in for the meta model) |
| Features (`features.json`) | `small` 101, `medium` 351, `all` 1,040, `signals` 23. Obfuscated groups `constitution/charisma/wisdom/strength/dexterity/endurance/agility/intelligence`, plus 23 named factors (beta, size, value, momentum, PPO, ADV, …). Int bins, as in Classic. |
| Targets | 24, of which 13 are 60-day. `target` == `target_jupiter_60` (corr 1.0 on both files). |
| Round 1382 (tournament 11) | open 2026-10-22 12:32Z, close 2026-10-23 12:00Z, **resolves 2027-01-19**. Daily. |
| Payout | **`0.5 × neutral_corr + 2.0 × neutral_mmc`**. Classic is 3·corr + 15·mmc. Every other score config has multiplier 0. |
| Payout target | **`target_chili_60`**, which is **not in the v3.1 data**. The data's `target` is jupiter_60. See open question 1. |
| Classic round 1382, same day | target `target_ender_60`, unchanged |
| Host | 8 cores, 15 GB RAM (8 GB available while Classic runs), 104 GB free on `/opt` |

Accepted ticker formats for submission: `numerai_ticker` (`"<ticker> <ISO country>"`, given
for the whole history), `composite_figi` (only from 2022-09), `bloomberg_ticker`, `cusip`,
`sedol`.

### What the v3.1 dataset changes about the idea

NUMERAI.md's sketch assumed "bring your own data" meant building a price pipeline from
nothing. That is no longer true. **Signals now ships a full Classic-style feature matrix
with real tickers.** That changes the design two ways:

- **The cost drops.** No price or fundamentals pipeline is needed to get a working model.
  The template is Numerai's own LightGBM on `medium` and needs no data work at all, the
  same as Classic.
- **The point is easy to lose.** A population can climb Signals on Numerai's features alone
  and reproduce Classic with a different payout. That would teach nothing Classic is not
  already teaching. The domain is only worth running if the scorer can tell **"better model
  over Numerai's features"** apart from **"information Numerai's features do not contain."**
  The second is criterion 6's exogenous branch. No domain here has tested it yet, and it is
  the reason to do Signals at all. The rest of this document is built around keeping those
  two apart.

---

## Against the nine criteria

| # | Criterion | Verdict |
|---|---|---|
| 1 | Fitness inside a cycle | **Same as Classic.** Live fails (~89 days). Offline passes: score a genome on held-out validation eras in minutes. |
| 2 | Cheap offline replay | **Passes, but each outside source needs its own history.** Numerai's side is free: 1,242 weekly eras, 2003 → 2026. Any outside source can only be scored over the eras for which its *point-in-time* history exists. See Design problem 1. |
| 3 | Null strategy | **Passes, with two nulls.** (a) The pinned template (LightGBM on Numerai features), as in Classic. (b) **The same genome with its outside columns permuted within each era.** (b) is new, and it is what measures criterion 6 directly. See Design problem 3. |
| 4 | Caps outside agent reach | **Same as Classic.** The no-stake API key is the cap, and `submit_slate` already refuses a key with stake scope. New surface: outside fetchers make network calls, so they run in the engine and never in a genome. |
| 5 | Enough independent bets | **Somewhat worse than Classic.** ~6.7k tickers per era, but outside data covers only part of the universe (US-only sources cover ~35% of live tickers) and only part of the history. Measure the paired SE in Phase 0, as NUMERAI.md did. Don't assume it. |
| 6 | Where does the information come from? | **This is the point.** In Classic the criterion did not apply. Here it is the test. Payout is *neutral* corr and *neutral* MMC, scored after neutralizing against 300 columns, so a signal that merely re-expresses a known factor or the price history is projected out by Numerai before it is paid. Whatever survives that projection is, almost by definition, outside information. |
| 7 | Net-of-friction P&L | **Partly, as in Classic.** No friction. The payout formula is published and can be read daily. Offline gap: neutral_mmc needs the meta model, which is not public. Use the example preds / `lgbm_jupiter_60` as a proxy, then live scores. |
| 8 | Prize at capacity | **Still weak.** Unstaked submissions earn nothing, and payoutFactor is 0.237 today. What it *teaches* is the strong point: it is the first test of whether this loop can find information rather than a better fit. |
| 9 | Mutation produces real variance | **Passes, with a second axis.** The genome is model code plus feature-construction code over an engine-owned data store. Revisions can change *which data* and *how it is turned into features*, not just the learner. |

### Why do this one anyway

Every negative result in FUTURE.md comes down to criterion 6: the genome saw only what the
price already reflected. Classic set criterion 6 aside rather than passing it. Signals is
the first venue where the scorer itself, through neutralization against 300 columns, rewards
*only* what Numerai did not already have, and where the result is checked externally on
live data. If the loop can find outside information here, that is new. If it can only
improve the model over Numerai's own features, the exogenous ablation (Design problem 3)
shows that quickly and cheaply. That is also a real answer: it would say outside
information has to come from a human, not from this loop.

---

## Design problem 1: point-in-time data, or the backtest is fiction

Every outside source must be stored **as it was knowable on each date**, keyed by the
time it became public. Using the date it refers to is wrong. The failures, most likely
first:

1. **Publication lag.** A 10-Q for the quarter ending 2019-03-31 was filed in May. Keying
   it to March leaks two months of the future, and with a 60-day target that is most of
   the signal. Key everything by the source's own publication timestamp: EDGAR
   `acceptanceDateTime`, FINRA file date, and so on. Then apply a fixed **availability lag**
   to Numerai's era date: data stamped after the era's Friday close is not visible to that
   era.
2. **Restatements.** Fundamentals APIs serve the *current* value. XBRL `companyfacts`
   keeps every filing's value with its `filed` date, so the as-first-reported value can be
   rebuilt. Commercial "fundamentals" endpoints mostly cannot, so they are excluded.
3. **Survivorship in the ticker map. This is subtle, and it leaks.** Numerai's history
   includes stocks that were later delisted. A map built from today's
   `company_tickers.json` covers only the survivors. Then "has outside data" itself
   becomes a feature that predicts survival, which is a future fact. **Map from symbols as
   filed**: Form 4's `issuerTradingSymbol` and XBRL's `dei:TradingSymbol`, which are
   point-in-time by construction. Measure coverage by era for delisted vs surviving names
   in Phase 0. A coverage gap that differs between the two groups is a leak, not a nuisance.
4. **Vendor backfill.** A source whose history was written later (a dataset launched in
   2021 that "goes back" to 2010) has survivorship and lookahead built in, and none of it
   can be repaired. Prefer sources that were published as they happened and archived
   unchanged.

**The engine owns all of this. No genome does.** Fetchers, the store and the as-of join
live in `tools/signals_data.py`. A genome gets per-era feature columns that the engine has
already clipped to the era date, and it never makes a network call. The evaluation child
runs as `nobody`, as in Classic, and the sandbox's network can be shut off outright.

### Candidate sources (free, archived as published, cross-sectional)

The scorer neutralizes against market-wide and factor structure, so only **stock-specific**
data can score. Macro series (FRED and the like) are the same for every stock on a date
and drop out of the cross-section. They are excluded.

| Source | What | History | Coverage | Notes |
|---|---|---|---|---|
| EDGAR Form 3/4/5 | insider buys and sells, sizes, roles | 2003+ (structured XML) | US | `issuerTradingSymbol` as filed, which solves item 3. Fair-access limit 10 req/s with a User-Agent. |
| EDGAR XBRL `companyfacts` | as-filed fundamentals: accruals, revisions, filing-date effects | ~2009–2011+ | US | Every value carries `filed`. Rebuild first-reported values. |
| EDGAR filing metadata | 8-K item mix, late filings (NT 10-K), filing-time effects, text length or sentiment of MD&A | 2001+ | US | Cheap. Text features cost more to compute. |
| EDGAR 13F | institutional holdings changes | 2013+ (structured) | US | Filed 45 days after quarter end, so the lag is large but known. |
| FINRA daily short-sale volume | short volume / total volume | believed ~2009+ | US | Verify start date and file format in Phase 0. |
| Wikipedia pageviews | attention per company article | 2015-07+ | global | Needs a company→article map, built point-in-time from revisions or frozen and audited. |
| GDELT | news volume and tone by organisation | 2015+ | global | Entity matching is noisy. Last priority. |

US-only sources cover ~2,484 of 7,149 live tickers. Decide how uncovered rows are filled
(the template's own prediction, unchanged), and confirm that this does not break
submission rules (open question 2).

## Design problem 2: the revision model knows the future

Classic's ids are obfuscated, so the revision LLM's world knowledge is useless there.
**Signals uses real tickers, and the revision model has read the 2019–2025 news.** A
genome that ranks `NVDA US` high because the model "remembers" 2023 will score brilliantly
on validation and mean nothing. This leak does not exist in Classic, and no file
permission stops it, because the leak is in the model's weights.

Mitigations, in the engine:

- **Genomes never see tickers.** The child gets per-era rows under opaque ids, as Classic
  does since `SPLIT_VERSION` 3. The engine joins outside data to Numerai rows, so a genome
  that never sees `NVDA US` cannot hard-code it. The join keys stay in the engine.
- **Static check on genome source.** Reject string literals that match any
  `numerai_ticker`, FIGI, CIK or company name in the universe. It is cheap, and it catches
  the lazy version of the leak.
- **HOLDOUT after the revision model's training cutoff.** For the eras the revision model
  has read about, opaque ids are the only protection. HOLDOUT must lie past the cutoff
  of every model that writes genomes. The cutoff of `glm-5.3-flash` is not established
  (open question 3). With targets resolved only through 2026-07-17, a cutoff in 2025
  leaves a HOLDOUT of a year or less. That is narrower than Classic's 93 eras would have
  been, and it may be the binding constraint on the whole design.
- **Live scores remain the final check**, as in Classic.

## Design problem 3: scoring that separates information from fitting

The per-era metric mirrors the payout: `0.5·NCORR + 2.0·NMMC_proxy`, with the
multipliers read daily as `refresh_payout_weights` already does for tournament 8. It is
paired against the pinned template, with shrinkage by the paired SE, as in Classic.
`NMMC_proxy` is `numerai_tools.scoring.neutral_contribution` against `lgbm_jupiter_60`
(or the example preds, whichever Phase 0 shows tracks live NMMC better). Neutralizers are
the published 300 columns per era.

Then a second number, which Classic does not need:

- **Exogenous ablation.** For each genome, re-run `predict()` with every outside column
  **permuted within era**. Keep the fitted model: this is a test of the model's reliance
  on those columns, not a refit. The paired drop is the genome's **information
  contribution**. Report it beside the score, in the leaderboard, and in the revision
  prompt.
- **Promotion requires both:** a HOLDOUT advantage over the template, as in Classic, *and*
  an information contribution with t ≥ the HOLDOUT bar. A genome that wins on modeling
  alone is ranked normally but never promoted. Classic already has a slot for that kind of
  genome.

This costs one extra predict per evaluation (minutes, not a refit). It is the line that
keeps this domain from turning into Classic with a different payout.

## Design problem 4: compute, shared with a running Classic

- Data is smaller than Classic's: 3.6 GB of raw features against 9 GB. The neutralizers
  are the new weight: 12 GB of float columns. Cache them as float16 or int8 memmaps in
  `/opt/signals_data/`, then delete the parquet. Disk (104 GB free) is fine.
- **Cores are the constraint.** NUMERAI.md's Phase 0 measured a fit going from 211 s to
  1,336 s when two jobs shared the 8 cores. Two evaluators in two containers on one host
  will interfere in exactly that way. Either take Classic's heavy lock across containers
  (a host-level lock file mounted into both), or run Signals only after Classic's
  population settles. Decide when building (open question 4). Do not discover the answer
  from slow cycles.
- Outside-data fetching is network-bound and runs in its own daemon, outside the heavy lock.

---

## Phased plan

### Phase 0 — the ceiling test, no domain code (can start now)

FUTURE.md's lesson from YIELD.md is that a kill criterion has to be attached to something
that blocks. So Phase 0 writes `/opt/signals_data/phase0.json`, and **`create.sh signals`
refuses to bootstrap unless that file says `pass`**. The plan enforces itself.

1. Download v3.1 train/validation/neutralizers/benchmarks/features.json and build the
   memmap cache. Record sizes and RAM. Reproduce the notebook's template model on
   `medium` with `target_jupiter_60`. Check our NCORR against `numerai_tools`.
2. Measure noise: the paired SE of `0.5·NCORR + 2·NMMC_proxy` between two genomes, and
   n_eff. This sizes SELECT and HOLDOUT, as NUMERAI.md's step 4 did.
3. Build the point-in-time store for **two sources only**: EDGAR Form 4 and FINRA short
   volume. They are the cheapest, they cover the most history, and Form 4 carries its own
   as-filed ticker. Record the coverage by era, split by later-delisted vs surviving names
   (Design problem 1, item 3).
4. **Hand-made signals, no loop.** For each source, two or three obvious features (net
   insider buying over 90 days; short-volume ratio z-score), ranked per era. Score each
   *standalone* and *added to the template* on validation eras 2019 → cutoff.
5. **Kill criterion:** if no hand-made outside feature has a neutral contribution beyond
   the template with t ≥ 2 on validation, **stop**. The loop cannot manufacture
   information that the obvious version of the data does not carry, and the remaining
   sources are weaker or noisier than these two. Write the result up in this document's
   OUTCOME section as KALSHI.md and YIELD.md did.
6. Also record whether the coverage audit (step 3) found a survivorship difference. A
   "pass" built on a leaky map is a fail.

### Phase 1 — money-free, submission-free `domain_signals.py`

A new module, not `domain_numerai.py` extended, for the reason NUMERAI.md gives. The files
are flat, so `copy.sh` deploys them. `template_repo_signals` goes into `SYNCED_DIRS`.

- `tools/signals_data.py`: the fetchers, the point-in-time store and the as-of join. The
  only network-touching code. Run as a supervised background job.
- `tools/signals_engine.py`: the judge. Reuse Classic's design (the genome hash, the
  `nobody` child, the serial queue under the heavy lock, the `results_vN/` cache, the
  three-way split, the pinned reference). Add the payout-mirroring scorer, the exogenous
  ablation, and the ticker-literal static check. Import from `numerai_engine.py` where the
  code is generic, rather than copying it.
- `template_repo_signals/`: `model.py` (`fit`/`predict` over Numerai `medium` + whatever
  outside columns `config.json` names, initially none, so that the template **is** the
  null), `main.py` (selfcheck, queue), `config.json`.
- `master_agent/domain_signals.py`: the contract wrapper, shaped like
  `domain_numerai.py`. `report_experiments` adds information contribution and per-source
  coverage.
- `master-agent.py`: Signals prompts that say plainly what scores (neutral contribution
  beyond 300 neutralizers) and what does not (factor bets, price-history transforms,
  ticker knowledge), plus the list of available outside columns and their coverage.
- `selftest_domain.py` contract checks.

**What Phase 1 has to show:** the population's best **information contribution** on
HOLDOUT rises above the Phase 0 hand-made features. A rising score with flat information
contribution means the loop is doing Classic again, which is a reusable answer too.

### Phase 2 — submit, unstaked

Reuse `live_slate` / `submit_slate` and the same no-stake key, against the tournament 11
model slots (count unknown, open question 5). Slots: `6sr_signals` (leader),
`6sr_signals_template` (live null). Live outside data comes from the same
`signals_data.py` store at the round's data datestamp, and a live run whose outside data is
stale is **refused** rather than submitted with gaps filled in silently. First resolved
scores arrive about 89 days after the first submission.

### Phase 3 — staking

Out of scope, same as Classic.

---

## Explicitly out of scope

- **Paid data** (Quandl/Nasdaq Data Link, Polygon, commercial fundamentals). Revisit only
  if Phase 0 passes on free sources and coverage is the binding constraint.
- **LLM-proposed new sources.** It is tempting to let the revision model add a fetcher. A
  fetcher is network code that runs outside the sandbox, and point-in-time correctness is
  exactly what an unreviewed fetcher gets wrong (Design problem 1). New sources are added
  by a human, behind the Phase 0 bar, one at a time.
- **CryptoSignals** (tournament 12). Its universe is small, and on-chain data is mostly
  already priced in. Not before this one has a result.
- **Text-heavy features** (MD&A sentiment, GDELT tone) until the cheap structured sources
  have a result.

## Open questions

1. **Payout target `target_chili_60` is not in v3.1.** The data's `target` is
   jupiter_60. Either chili is newer than the dataset, or the round-level field means
   something else. Ask Numerai's forum or support, or check whether a v3.2 dataset
   appears. Until this is settled, score offline on jupiter_60 and note that the gap
   between it and chili is part of the offline-to-live gap.
2. **Submission coverage rules.** Is there a minimum ticker count, and how are missing
   tickers scored? This decides how rows without US data are filled.
3. **The revision model's training cutoff.** This sets the earliest era that HOLDOUT can
   trust (Design problem 2). If it cannot be established, use the model's release date as
   a conservative bound.
4. **Sharing the host with Classic:** a cross-container heavy lock, or run Signals only
   after Classic settles. The numbers in Design problem 4 say they cannot both run at
   full speed.
5. **Tournament 11 model slots.** `maxModelSlots` requires auth. Check with the key, as
   Classic did.

## Status

Facts table checked 2026-10-22. Nothing built. Phase 0 is the next step, and it is
deliberately outside the January decision point: it needs no container changes and no
model credits, and only writes `/opt/signals_data/`. Its two model-fitting steps (1 and
4) must take Classic's heavy lock, or they will slow Classic's evaluator in the way
Design problem 4 describes.
