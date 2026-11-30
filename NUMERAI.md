# NUMERAI.md — scoping the Numerai Classic tournament as a domain

**Written 2026-10-01.** Scoping, not yet a plan of record. This is FUTURE.md ranked item 6
("sell the model's output, not the balance") made concrete for one venue, argued against
the nine criteria at the top of FUTURE.md and against the `master_agent/domain.py`
contract. Domain name: `numerai` (`DOMAIN=numerai`, `domain_numerai.py`,
`template_repo_numerai/`).

Account exists; API key pending. **Nothing in Phases 0–1 below needs the key** — every
dataset is downloadable anonymously (verified, see "Facts checked" below). The key only
gates Phase 2 (submitting).

---

## Facts checked today, not assumed

Queried `https://api-tournament.numer.ai` anonymously on 2026-10-01:

| Item | Value |
|---|---|
| Current data version | `v5.3` (v5.0–v5.2 still listed) |
| `train.parquet` | 3.30 GB |
| `validation.parquet` | 5.68 GB |
| `live.parquet` | 12 MB (daily) |
| `validation_benchmark_models.parquet` | 128 MB |
| `train_benchmark_models.parquet` | 65 MB |
| `meta_model.parquet` | 15 MB |
| Round 1366 | opened 2026-09-30 12:00Z, closes 2026-10-01 12:00Z, **resolves 2026-12-28** |

So: a new round opens every weekday (Tue–Sat per the notebooks), each has a 24h submission
window, and each takes **~89 days to resolve**. The payout target is `target` (60 business
days, "ender60"); `target_ender_20` is the previous one and still in the data.

Host (no container for this worktree yet): 8 cores, **15 GB RAM shared with the local
qwen3.5 Ollama model** (see memory: no Ollama cloud), **36 GB free** on `/home` (84% used).
Those three numbers shape everything below more than anything about Numerai does.

From `example-scripts/` (cloned, gitignored):

- Rows are (stock, era); eras are one week apart. Features are int bins 0–4 (missing =
  whole feature-era filled with 2). Target bins 0, .25, .5, .75, 1.
- Feature sets in `features.json`: `small`, `medium`, `faith`, `quantum` (807, new in
  v5.3), `all` (2000+).
- Metrics come from `numerai_tools.scoring`: `numerai_corr` (CORR) and
  `correlation_contribution` (MMC against the meta model, **BMC** against a fixed public
  benchmark — `v53_lgbm_ender60` is what Diagnostics uses). Numerai's own agent framework
  (`numerai/agents/`) treats **BMC as the research objective** because MMC's reference
  moves with the crowd; their notebook shows why with the Faith release.
- Validation needs a **13-era embargo** after the last training era (60-day target
  overlaps ~12 weekly eras). Their CV config uses `embargo: 13`.
- Submission is either self-hosted (`numerapi` uploads a predictions CSV for a model
  slot) or a **cloudpickled `predict(live_features, live_benchmark_models)`** that Numerai
  runs for you daily — which must match their container's Python (3.12 default) and be
  free of repo imports.

---

## Against the nine criteria

| # | Criterion | Verdict |
|---|---|---|
| 1 | Fitness inside a cycle | **Live: fails badly** (89 days). **Offline: passes** — score a genome on held-out validation eras in minutes. The loop must rank on the offline score; live results become `live_track_record`. |
| 2 | Cheap offline replay | **Passes natively.** The held-out validation split *is* the replay. Nothing to record or backfill. |
| 3 | Null strategy | **Passes, cleanly.** The published benchmark (`v53_lgbm_ender60`) — BMC is literally "contribution beyond the null". |
| 4 | Caps outside agent reach | **Different shape, and better than sdex's.** No money until staking. Numerai API keys are *scoped*: a key created **without the stake scope** cannot move NMR no matter what code runs as root. That is a cap enforced by the venue, which this codebase has never had. See Phase 2. |
| 5 | Enough independent bets | **Passes with a caveat.** Deterministic: same genome → same score, so ranking is not sampling noise *between runs*. But the score itself is a mean over a few hundred highly autocorrelated eras, so its standard error is real and must be in the score (shrinkage), and selection over many genomes on the same eras overfits them (see "Design problem 2"). |
| 6 | Where does the information come from? | **Does not apply** in the KALSHI §3 sense — there is no price that already absorbed the features. The model *is* the product. |
| 7 | Net-of-friction P&L | **Partly.** No friction exists. Payout is `stake × f(CORR, MMC)`; offline BMC/CORR is the closest proxy to it Numerai itself recommends. Honest gap: MMC (paid) ≠ BMC (measured). |
| 8 | Prize at capacity | **The weak point, stated plainly.** Unstaked submissions earn nothing; payouts scale with NMR staked, so capital becomes the constraint again at Phase 3. What it *teaches* is the strong point — see next section. |
| 9 | Mutation produces real variance | **Passes by construction.** The genome is model code (`model.py`: preprocessing, feature choice, learner, target ensemble, neutralization). `_run_revision` is the operator that matters. Caveat: the revision model is local qwen3.5 on CPU, which is now the binding constraint on genome quality. |

### Why do this one anyway

FUTURE.md criterion 8's 2026-08-24 note: across five domains the loop has never found an
edge, and "whether the loop works at all is therefore still untested, because every domain
so far had scoring that was either noise-dominated or zero-variance. Testing it needs a
*deterministic* scorer (a fixed dataset and a held-out split)". **This domain is exactly
that scorer**, on a problem where large, real, well-documented improvements over a naive
baseline exist (feature sets, deeper GBMs, target ensembles, feature neutralization — the
example notebooks are a ladder of them). If the loop cannot climb that ladder, nothing
else in FUTURE.md is worth running on it. If it can, the sealed holdout says so honestly,
and Numerai's live scoring is an un-gameable external audit three months later.

---

## Design problem 1: compute, not cleverness

A population of LightGBM models on 2000+ features does not fit on this box. The
`all`-feature training set alone is several GB as int8 before LightGBM's own copies, and
qwen3.5 already holds a large share of 15 GB. Training time on "deep" params is hours.

Consequences for the design:

- **One evaluator, serial, out of the strategies' hands.** Strategies do not train
  themselves on a timer the way sdex strategies tick. A single `numerai_evaluator` daemon
  (supervised by `ensure_background_jobs()`, like the kalshi recorder) pops a queue of
  `(strategy, genome_hash)` and evaluates one at a time under hard limits: wall-clock
  timeout, `RLIMIT_AS`, `n_jobs`, `nice`. Concurrency = 1 is the RAM cap.
- **Fitness is a property of the genome, not of elapsed time.** Score is cached by
  `sha256(model.py + config.json)`. A strategy's running `main.py` only needs to (re)queue
  itself when its genome hash changes and otherwise sleep. An unrevised clone with the
  same genome costs nothing to re-score. (Contrast every previous domain, where score
  accrued over time and "age" kept leaking into rank.)
- **A fixed compute budget per evaluation, owned by the engine**, so the loop does not
  select for "uses more CPU": e.g. downsampled training eras (every 4th, as Numerai's own
  scout phase does), a capped feature count, a timeout. Over-budget = failed evaluation.
- **Data prepared once** into an int8 memmap cache under `/opt/numerai_data/` (outside
  every watched repo, like `/opt/stable/`), then the 9 GB of raw parquet can be deleted.
  Disk is tight enough (36 GB free) that this matters.
- **Revision and evaluation contend for the same cores.** Expect to pause or `nice` the
  evaluator during emperor revision windows; measure in Phase 0 before deciding.
- `RANK_GRACE_S` must cover queue latency, not resolution time — set from the measured
  evaluation time × expected queue depth.

## Design problem 2: an offline score that is honest

Three distinct ways the offline score can lie, in order of how likely they are:

1. **Selection overfitting (certain to happen).** Every cycle ranks dozens of genomes on
   the *same* validation eras. The winner's score is biased upward by construction. Fix:
   three-way split owned by the engine —
   - `TRAIN` eras (from `train.parquet`, downsampled) — the only rows `fit()` ever sees,
   - `SELECT` eras (early/mid validation, after a 13-era embargo) — what `score_path()`
     ranks on,
   - `HOLDOUT` eras (the most recent validation eras with resolved targets, after another
     embargo) — **sealed**: scored only by the promotion gate, never reported to the
     revision prompt, never ranked on.
   The SELECT→HOLDOUT gap is the overfitting meter and belongs in `report_experiments()`.
   Score = shrunk mean per-era BMC (plus a CORR term), penalised by its own standard error
   so a short or erratic record cannot outrank a steady one — the same job
   `CONFIDENCE_PRIOR_N` does in `domain_forecast`.
2. **Leakage by accident.** A genome trains on rows it is later scored on (easy with
   overlapping 60-day targets). Fix: the engine, not the genome, chooses the rows.
   The interface is `fit(X, y, eras, config) -> model` and `predict(model, X, eras) ->
   array`; the engine imports `model.py` in a subprocess and passes SELECT/HOLDOUT
   *features only*, with ids stripped.
3. **Leakage on purpose.** The revision LLM runs `exec` as root and can read
   `validation.parquet`'s targets and bake them into `model.py`. No file permission stops
   root. Mitigations, none sufficient alone:
   - run the evaluation subprocess as an unprivileged user with the target memmaps
     `0600 root` (stops a genome reading them at eval time; does not stop root-at-revision),
   - a **plausibility ceiling**: a mean per-era SELECT CORR above ~0.10 (real models live
     at 0.01–0.05) is treated as a leak and scored as a failure, and logged loudly,
   - the HOLDOUT gap (a memorised SELECT set does not transfer),
   - and the real answer: **live Numerai scores**, which nothing in the container can
     touch. This is the same "convention-enforced, audited later" threat model
     `domain_forecast`'s TRUST MODEL note already accepts, with a far better auditor.

## Design problem 3: what "live" means here

`can_execute_live` / `live_enabled` / `promotion_sizing` stop meaning "trade with money"
and start meaning "submit to a Numerai model slot". Promotion = the promoted genome's
predictions are submitted daily for slot `X`. `live_track_record(name)` reads resolved
round scores (`corr20Rep`-style / payout-target CORR and MMC) for that slot from the API —
this domain can actually answer that optional member honestly, with a ~3-month lag.

Self-hosted vs pickle upload: **self-hosted first.** It keeps the genome as-is, needs no
Python-version-matched pickling, and the container already runs 24/7. Its cost is that a
missed day is a missed round. Pickle upload is the later robustness step for whichever
genome is promoted, not for the population.

---

## Phased plan

### Phase 0 — spike, no loop code (does not need the API key)

1. Add `numerapi`, `numerai-tools`, `pyarrow`, `lightgbm`, `scikit-learn`, `cloudpickle`
   to `requirements.txt`; confirm they install in the container's `/opt/agents/venv`.
2. Download v5.3 train/validation/benchmarks/features.json; build the int8 cache for one
   fixed feature set (start with `medium`; `small` if RAM forces it); record era ranges
   and the actual size on disk and in RAM. Delete raw parquet afterwards.
3. Reproduce the example model (`small`/`medium`, 2000 trees, every-4th era) end to end
   **on this host with qwen3.5 loaded**: wall time, peak RSS, validation CORR, BMC vs
   `v53_lgbm_ender60`, and check our per-era numbers equal `numerai_tools`'.
4. Measure noise: per-era CORR/BMC std and lag-1..13 autocorrelation over the candidate
   SELECT window → standard error of the mean → how many SELECT eras are needed to
   separate a 0.002 improvement. This sizes SELECT vs HOLDOUT.
5. Run 3–4 known-better variants by hand (target ensemble, feature neutralization,
   different feature set) to confirm the gradient exists under *our* budget. If none of
   them beat the example model on HOLDOUT within the budget, the budget is wrong, not the
   loop — fix that before Phase 1.

**Kill / reshape criteria:** a single evaluation over ~20–30 min, or peak RSS that
cannot coexist with qwen3.5, means shrinking the budget (fewer features, fewer eras,
fewer trees) until it fits — and if the shrunk problem has no gradient left (step 5),
stop here.

### Phase 1 — money-free, submission-free `domain_numerai.py`

New files (flat, so `copy.sh` deploys them):

- `tools/numerai_engine.py` — data cache, the three-way split, the `fit`/`predict`
  subprocess harness, scoring (thin wrapper over `numerai_tools`), plausibility ceiling,
  the score cache keyed by genome hash. The judge; strategies never import its scoring.
- `tools/numerai_evaluator.py` — the serial queue daemon.
- `tools/numerai_backtest.py` — `replay()`'s backend: a *cheaper* evaluation (fewer
  eras) for the smoke/replay gates, with `beats_null` = BMC > 0 / CORR ≥ benchmark.
- `master_agent/domain_numerai.py` — the contract wrapper, shaped like
  `domain_forecast.py`: `score_path` reads the engine's cache (authoritative), `caps()` is
  `None`, `can_execute_live` is always False in this phase, `SMOKE_ENV = {}`,
  `config_signature` = genome hash, `seed_config`/`tweak_config` over the few numeric knobs
  in config.json (learning rate, trees, colsample, feature set name, target name) — with
  the expectation that revision, not tweak, does the work.
- `template_repo_numerai/{main.py, model.py, config.json}` — `model.py` holds
  `fit`/`predict` (the example LightGBM), `main.py` only queues its own genome and sleeps.
  Same top-level-structure rules as the other templates.
- `master-agent.py`: `_build_numerai_revision_system_prompt()` + refine prompt +
  a `backtest_numerai_strategy` tool in the per-domain tool set; numbers via
  `prompt_facts()` only.
- `copy.sh` `SYNCED_DIRS` += `template_repo_numerai`; `create.sh` needs nothing new
  beyond that (the template is read from `TEMPLATE_REPO`). Data prep is a background job,
  not a create-time step — a 9 GB download should not block bootstrap.
- `selftest_domain.py` contract checks; `domain.check()` passes.
- Probably a `PACING` dict: an emperor window of 12h is fine, but `CYCLE_SLEEP` should
  roughly match evaluator throughput.

**Success for Phase 1** (the thing worth learning): the population's best HOLDOUT BMC
rises over the template's across cycles, *and* the SELECT→HOLDOUT gap stays small. Rising
SELECT with flat HOLDOUT means the loop is overfitting, which is also a real, reusable
answer.

### Phase 2 — submit, unstaked (needs the API key)

- **Create the key with only**: upload submissions, read submission/user info.
  **No stake scope.** Store it in `v/env.sh` like `OLLAMA_API_KEY` (gitignored, never in a
  watched repo). This scoping is the group-4 cap: the worst a rogue revision can do is
  submit bad predictions or burn rate limit, not move NMR.
- `tools/numerai_submit.py` behind the boundary: daily, for the promoted strategy only,
  predict on `live.parquet` and upload to a dedicated model slot. Fails closed;
  `live_switch()` stops it.
- Check the account's model-slot limit; one slot for "promoted", optionally one for the
  frozen template as a live null.
- `live_track_record` from resolved rounds. First real signal ~2026-12-28 at the earliest
  for anything submitted this week.

### Phase 3 — stake NMR

Separate decision, not part of this scope. Requires months of resolved live rounds
beating the template slot, a new key with stake scope held outside the container, and its
own caps doc in the style of `STABLE_PLAN.md`.

---

## Explicitly out of scope

- **Signals** (tournament 11, bring your own data): the exogenous-data version of this
  domain and criterion 6's other answer, but it adds a data pipeline as large as the
  model problem. Revisit only if Phase 1 shows the loop can climb -- now a planned
  follow-on once Classic is proven live; see "Future: a Signals domain" at the end.
- **Crypto** (tournament 12): toy tournament, no pickle support.
- The Numerai MCP server / `NUMERAI_MCP_AUTH`: built for Codex-style interactive agents.
  `numerapi` from Python covers everything this domain needs and does not put a second
  credential in the container.

## Decisions (2026-10-01)

1. **API key: no-stake scope.** Upload submissions + read info only. Phase 3 is a
   separate decision with a separate key.
2. **Revision/emperor model: `glm-5.3-flash:cloud`** (Ollama cloud, on the user's
   credits). This lifts the RAM contention Design problem 1 assumed: no local qwen3.5 in
   the 15 GB, so `medium` is the starting feature set and the evaluator only contends with
   itself. It also lifts the "local qwen on CPU limits genome quality" caveat under
   criterion 9. Two wiring gaps to close first, since neither process selects it today:
   - `create.sh` writes no `MASTER_AGENT_MODEL` into `v/env.sh`, so the container falls
     back to supervisor's `environment=MASTER_AGENT_MODEL=gpt` (gpt-oss:120b-cloud).
     Needs a `--model <nick>` option (or a domain default) that appends
     `export MASTER_AGENT_MODEL=glm` — env.sh is sourced after supervisor's line, so it wins.
   - `emperor-agent.py` ignores `MASTER_AGENT_MODEL` entirely (`MODEL =
     MODEL_NICKNAMES['gpt']`) and its `glm` nickname is still `glm-5.2:cloud`, while
     `master-agent.py`'s is `glm-5.3-flash:cloud`. Align both and have the emperor read
     the env var.
   Credit burn is the new risk: a quota-exhausted revision falls back to mechanical
   tweaks silently (see master-agent.py's weekly-quota handling), which for this domain
   means the loop stops doing the only mutation that matters. Watch for it in the logs.
3. **Own container, built by `./create.sh numerai`.** That needs `domain_numerai.py`
   (with `TEMPLATE_REPO`) and `template_repo_numerai/` in `SYNCED_DIRS` to exist before
   the first bootstrap — create.sh refuses a domain without a template. So the order is:
   minimal domain module + template + model wiring → `./create.sh numerai` → Phase 0
   *inside* that container (data cache under `/opt/numerai_data/`, i.e. in `v/`) →
   the rest of Phase 1.

## Status

**Step 1 done (2026-10-01, uncommitted):** `master_agent/domain_numerai.py` (contract
stub, `observe()` always None), `template_repo_numerai/` (`main.py` heartbeat, `model.py`
example LightGBM `fit`/`predict`, `config.json`), `SYNCED_DIRS` entry, numerai packages
in `requirements.txt` (import-checked by create.sh for this domain only), `create.sh
--model <nick>`, `emperor-agent.py` reading `MASTER_AGENT_MODEL` with `glm` aligned to
`glm-5.3-flash:cloud`, and a placeholder numerai branch in `master-agent.py` (without it
the module raised KeyError at import on the sdex prompt's facts).

**Step 2:** `./create.sh --model glm numerai`, then start it inert for Phase 0:
`touch v/emperor.sh.UNMANAGED && docker start $(cat .containername)`. The stub already
keeps monitor idle, but the emperor's own self-revision pass would still spend credits
reviewing an idle loop.

**Step 2 done:** container `ssr_agent07`, `DOMAIN=numerai`, `MASTER_AGENT_MODEL=glm`,
running inert (`v/emperor.sh.UNMANAGED`). Its interpreter is **Python 3.14**, so Numerai
pickle uploads (3.12) are out from this venv; Phase 2 submits self-hosted.

---

## Phase 0 results (2026-10-01) — PASS: the budget fits and a gradient exists

Spike code: `scripts/numerai_phase0.py` (deployed to `/opt/numerai_phase0.py`;
subcommands `cache`, `baseline`, `score`, `combine`, `neutralize`, `noise`, `compare`).
Outputs in `v/numerai_data/` (`*.npz` predictions, `*.json` results, `*.log`).

### Data and cache

- Download of all v5.3 files: ~6 min at ~30 MB/s.
- `medium` = **780 features**; **41 targets** (all cached, so target-ensemble genomes work).
- Train: 2,746,268 rows, eras 1–574 (~4.8k rows/era). Validation: 4,071,435 rows, eras
  575–1226 (~6.2k rows/era), 91,105 test rows dropped. **Targets resolved through 1226.**
- Benchmark `v53_lgbm_ender60`: train eras 158–574, **all** validation eras.
  Meta model: only eras 1133–1226 (94) — BMC, not MMC, is the only long-window metric.
- int8 memmap cache: **5.6 GB, built in 50 s**. Raw train/validation parquet (8.6 GB)
  deleted afterwards; disk now 29 GB free.

### Baseline (Numerai's example model, `medium`, every 4th train era, 2000 trees, 8 threads)

| | value |
|---|---|
| train rows | 688,182 (144 eras) |
| fit | **211 s** |
| predict, 4.0M validation rows (eras 588–1226, 13-era embargo) | 179 s |
| score (official `numerai_tools`, per era) | 26 s |
| peak RSS | **5.1 GB** |
| CORR | mean **0.0287**, std 0.0178, Sharpe 1.61, max DD 0.254 |
| BMC | mean **+0.0002** (≈ 0: the template *is* the benchmark, as it should be) |

A numpy `numerai_corr` matches the official one to 1e-7 and is the fast path for Phase 1.

### Noise

- Absolute per-era scores are heavily autocorrelated (60-day target overlap): lag-1 0.85
  for CORR, 0.76 for BMC. 639 eras are worth **n_eff ≈ 45 (CORR) / 86 (BMC)**.
  SE of an absolute mean: 0.0027 CORR, 0.0012 BMC.
- **What ranking needs is the paired difference** between two genomes on the same eras,
  and that is 2–3× tighter: SE **0.0004–0.0009**, n_eff 70–110. So the score should be a
  paired comparison against a fixed reference on fixed eras, and shrinkage should use
  the paired SE.
- Regime drift is large: baseline CORR is 0.040 / 0.028 / 0.019 across eras 588–800 /
  801–1000 / 1001–1226. Absolute HOLDOUT (recent) scores will always look worse than
  SELECT; judge the gap relative to the template, never against a fixed bar.

### Variants vs baseline (paired, t = mean diff / SE)

| variant | ΔCORR (t) | ΔBMC (t) | per-block ΔBMC (588–800 / 801–1000 / 1001+) | cost |
|---|---|---|---|---|
| V1 train on `target_teager2b_60` | +0.0001 (0.1) | +0.0011 (1.2) | +0.0026 / +0.0029 / **−0.0020** | 1 fit |
| V2 rank-avg baseline + V1 | **+0.0012 (2.4)** | +0.0006 (1.2) | +0.0013 / +0.0014 / −0.0010 | free |
| V3 50% neutralization vs all 780 features | −0.0022 (−2.5) | **+0.0024 (4.6)** | +0.0024 / +0.0028 / +0.0020 | 421 s |
| V4 2× training data (every 2nd era) | +0.0002 (0.5) | +0.0001 (0.2) | — | fit 422 s, RSS 8.1 GB |

Readings:

- **A real gradient exists under this budget.** V3 is significant and stable in all three
  blocks; V2 improves CORR significantly. The loop has something to find.
- **V1 is the overfitting trap in miniature:** clearly better on older eras, worse on the
  most recent block. A SELECT on early/mid validation would have ranked it up and a
  recent HOLDOUT would have caught it — direct evidence for the three-way split.
- **CORR and BMC trade off** (V3). The score's weighting between them is a real design
  choice, and should follow Numerai's current payout formula (read it at Phase 1; do not
  hardcode from memory).
- **More data buys nothing here** (V4): every-4th-era training stays the budget. Peak
  RSS grows 5.1 → 8.1 GB for it.

### Operational findings

- **One evaluation at a time, threads pinned.** V1 overlapped a numpy job: load 16 on 8
  cores and the fit took **1336 s instead of 211 s** — LightGBM's OpenMP degrades badly
  when oversubscribed. The evaluator must be serial and set `OMP_NUM_THREADS`/`n_jobs`.
- **Evaluation ≈ 7 min** (fit 3.5 + predict 3 + score 0.5). Predicting all 4M validation
  rows is ~40% of it; SELECT on alternate eras would roughly halve predict + score.
- **Neutralization costs 7 min** with per-era `lstsq` over 780 features — as much as a
  fit. If genomes neutralize inside `predict()`, the time budget must allow for it, or the
  engine should offer a fast shared neutralizer.
- At 7 min per genome, the evaluator gets ~8 genomes/hour. Cycle cadence and
  `RANK_GRACE_S` should be sized from that, not from the image default.

**Kill criteria: none hit.** 7 min < 20–30 min, 5 GB coexists with everything else,
and V2/V3 show headroom. Proceed to Phase 1.

---

## Phase 1 — built and running mechanically (2026-10-01); emperor still off

### What exists

- `tools/numerai_engine.py` — the judge. Genome = every `*.py` except `main.py` plus
  `config.json` minus `name`, hashed and snapshotted to `/opt/numerai_data/genomes/<hash>/`.
  A queue (`queue/`), a results cache (`results/<hash>.<split>.json`, HOLDOUT in a
  separate `*.holdout.json`), and a child harness (`--child`) that trains and predicts as
  `nobody` with the held-out targets file chmod 0600 — verified: a genome that opens it
  gets `PermissionError`. `--daemon` is the serial evaluator (one heavy job at a time
  under a file lock). Splits (as built; moved forward 2026-10-02, see "Re-split" below): `full` (train
  every 4th era; SELECT every 2nd era 588–1000, 207 eras; HOLDOUT 1014–1226, 213 eras),
  `quick` (every 16th / every 8th, ~95 s, for
  the backtest tool), `smoke` (2+1 eras, for main.py's selfcheck, cached per genome).
- Score = 1000 + 1000 × (mean − SE) of the per-era paired difference from the pinned
  template genome of **3·CORR + 15·BMC**. The multipliers are read daily from the live
  round's payout config (round 1366: corr60 ×3, mmc60 ×15, target `target_ender_60`).
  Failed genome 900; above the 0.10 CORR plausibility ceiling 500.
- `master_agent/domain_numerai.py` — the contract wrapper (score_path is a cache lookup;
  `replay()` queues and returns None rather than evaluating inline; reports print the
  evaluator queue, per-genome SELECT stats and an aggregate SELECT→HOLDOUT overfitting
  meter). `PACING`: 2 h cycle, 4 h idle grace (hand-added to `v/env.sh`).
- `template_repo_numerai/` — `model.py` (example LightGBM + `neutralize` knob, normal
  equations: ~12 s instead of Phase 0's 7 min), `main.py` (selfcheck, then queue), config.
- `master-agent.py` — real numerai system/refine/explore prompts, the
  `backtest_numerai_strategy` tool, model.py-aware config-only nudge and smoke-failure
  note. `monitor.revert_main_py` now reverts `DOMAIN.REVERT_ON_SMOKE_FAILURE`
  (numerai: `main.py`, `model.py`; every other domain unchanged).
- `scripts/numerai_dryrun_cycle.py` — one monitor cycle with the revision budget forced
  to 0: the whole loop with no LLM and no credits.

### Measured

- Reference (template) full evaluation: **448 s**; SELECT CORR **0.0341**, BMC +0.0005;
  sealed HOLDOUT CORR 0.0188 (the regime decay Phase 0 predicted).
- Two credit-free cycles bootstrapped and backfilled 8 seeds and cloned the two leaders
  by mechanical tweak. First evaluations (SELECT, vs template):

  | genome | corr | bmc | score |
  |---|---|---|---|
  | seed, neutralize 0.75 | 0.0298 | +0.0055 | 1043.4 |
  | seed, neutralize 0.25, colsample 0.197 | 0.0335 | +0.0023 | 1015.7 |
  | seed (best so far) | 0.0336 | +0.0065 | **1065.1** |

  Overfitting meter after the first two: SELECT +0.0447, HOLDOUT +0.0443, 2/2 hold —
  neutralization generalizes.
- Evaluations take 420–750 s depending on genome; with 3 newcomers per 2 h cycle the
  evaluator keeps up, but a backfill cycle queues ~1 h of work.

### Fixed during bring-up

- **Selfcheck contention:** uncached selfchecks on every strategy start, piled on the
  evaluator, took 11–74 s and one hit the 90 s limit, failing a good genome. Now cached
  per genome hash (timeouts not cached), smoke split 2+1 eras, 100 s limit.
- **Smoke runs queued evaluations:** a scratch `smoketest_*` run queued a genome that was
  then reverted, costing the evaluator 10 min. `request()` now ignores `smoketest_*`.

### First real glm-5.3-flash revision (throwaway clone `revtest_glm01`)

It worked the way the prompt intends: read the engine and the parent's results, wrote a
rank-averaged four-target LightGBM ensemble with neutralization and a self-imposed
`fit_deadline_s` fallback, smoke-tested it with its own driver, ran the backtest
(quick: corr 0.0280, bmc +0.0048, paired metric diff +0.048 over 52 eras), then tried
neutralize 0.9. Two problems:

- **It read the sealed HOLDOUT** (`results/<parent>.full.holdout.json`). The child
  sandbox protects targets at evaluation time only; the revision agent is root and can
  read anything. The prompt now forbids it explicitly, but HOLDOUT is sealed by
  convention against the revision agent. Numerai's live scores (Phase 2) are the only
  un-gameable check.
- **Revisions are slow**: each backtest call waits behind the evaluator's current job
  (up to ~12 min), so a revision with two backtests takes 20–30 min of wall clock. Not a
  credit cost, but it stretches cycles.

### Next

1. Turn the emperor on (`rm v/emperor.sh.UNMANAGED`) — this starts spending credits:
   ~3 glm revisions per 2 h cycle.
2. Watch for: revision quality, the SELECT→HOLDOUT meter as LLM genomes appear, budget
   timeouts from ensembles, credit exhaustion (revisions then silently fall back to
   mechanical tweaks).
3. Phase 2 (submissions, no-stake key) once a genome clears HOLDOUT clearly.

### Phase 2 prerequisites — done 2026-10-01

- **API key** in `v/env.sh` as `NUMERAI_MCP_AUTH` (single-quoted: the value contains
  `$`). Verified from inside the container: authenticates via GraphQL and via
  `numerapi` (split at `$` into `public_id`/`secret_key`). Scopes: `upload_submission`,
  `download_submission`, `read_submission_info`, `read_user_info` — **no `stake`**, so
  nothing holding this key can move NMR.
- **Model slot** `6sr_evolved` (Classic, id `7b87063b-51c9-4e8a-b567-c026296da56a`),
  created with `addModel` using that key, for the promoted strategy only. The account's
  original model `david101011` is not touched by this system.

---

## Phase 2 — live since round 1367 (2026-10-01)

- **Pipeline** (`numerai_engine.submit_slate`, run by the evaluator daemon every 10 min,
  before any evaluation job): promoted strategy with `live.flag` → `domain.live_switch()`
  → API key has `upload_submission` and **no** `stake`/`web3_staking` scope (refused
  otherwise — the money cap) → round open by its own `openTime..closeTime` → this genome
  not yet submitted for this round → download `live.parquet` → train the genome on the
  **live split** (every 8th era of *all* resolved eras, train + validation: 855,754 rows)
  → predict → rank → `upload_predictions` to `6sr_evolved`. A record per round goes to
  `/opt/numerai_data/submissions/<round>.json`.
- **Live split isolation:** it must train on validation targets, so it runs as uid 65000
  (not `nobody`) with umask 077 and a 0700 out dir holding exactly the targets it needs.
  Its files are unreadable to later `nobody` evaluations unless a genome deliberately
  chmods a stash — accepted, documented, and only promoted genomes reach this split.
- **Promotion bar:** `live_track_record` = SELECT lcb > 0 *and* HOLDOUT paired advantage
  with t ≥ 2. Monitor's `MIN_LIVE_TRADES`/`MIN_LIVE_AGE_S` are now domain-overridable
  (numerai: 1 and 0 — one evaluation already spans 400+ eras).
- **Gate results on the current population:** the best SELECT genome (score 1065.1)
  **fails HOLDOUT** (−0.0028, t −0.1); `seed_f9d509f8d566` (neutralize 0.75) passes
  (+0.0526, t 2.1) and is the only promotable strategy. The HOLDOUT gate is doing the job
  Phase 0 said it would need to.
- **Found and fixed:** `numerapi.check_round_open()` answers for the *staking* window
  (`closeStakingTime`, ~1 h after open); round 1367 read "not open" with 22 h of
  submission window left. The engine reads `openTime`/`closeTime` itself.
- **Dry run** (`numerai_engine.py --submit-dry-run <dir>`) for `seed_f9d509f8d566` on
  round 1367: live fit 263 s, 6,914 live rows predicted and ranked, nothing uploaded.
- **First glm revision, final:** 27 tool calls, a 4-target rank-averaged LightGBM ensemble
  with neutralization 0.9 and a self-imposed fit deadline; quick split +0.0498 vs
  template. Its genome (`5240dae1bcf798d3`) is queued for a full evaluation; the
  throwaway clone was untracked.

### To go live

`docker exec ssr_agent07 bash -c 'cd /opt/master_agent && . /opt/env.sh && python monitor.py --promote seed_f9d509f8d566'`
— the usual gates apply — then the daemon submits within ~10 minutes. With the emperor
on, monitor does this itself each cycle for whichever leader clears the HOLDOUT bar.
Resolved live scores arrive ~89 days after each round (`report_live` prints them).

### First submission — round 1367, 2026-10-01 14:32 UTC

Promoted by hand (`monitor.py --promote seed_f9d509f8d566`; gates passed: HOLDOUT
+0.0526, t 2.1). The daemon's first upload was **rejected**:
`invalid_submission_headers: headers must be one of ['id'] and one of ['prediction',
'probability']` -- numerapi serialises `df.to_csv(index=False)`, so an `id` *index* is
silently dropped, and the dry run had masked it by printing `reset_index()`. Fixed: `id`
is a column; live predictions are cached per (round, genome) so an upload retry never
refits; upload failures are recorded. Second attempt: **submitted**, submission
`fc208bd5-b02e-48fd-b642-0fc8cc374e35`, 6,914 rows, genome `c507782a2216d2ae`, live fit
291 s on 855,754 rows. Confirmed by the API as `6sr_evolved`'s latest submission.
Resolves ~2026-12-29.

### Multi-slot slate with a live template baseline (2026-10-01)

The account allows **25 model slots per tournament** (`maxModelSlots(tournament: 8)`);
four are now this system's, all Classic, all unstaked:

| slot | gets | id |
|---|---|---|
| `6sr_evolved` | monitor's promoted leader | `7b87063b-51c9-4e8a-b567-c026296da56a` |
| `6sr_evolved_2` | next-best genome clearing the HOLDOUT bar | `5b65563c-d47d-44aa-98f5-47760aebacb7` |
| `6sr_evolved_3` | the one after that | `33b462e1-4c12-4ad8-b5b3-ac7f35c653a8` |
| `6sr_template` | the pinned template genome (live baseline) | `36555390-d5c8-49ec-8ae3-567b794465c2` |

`domain_numerai.live_slate()` decides (policy in the domain); `numerai_engine.submit_slate()`
executes, one live fit per distinct genome per round (cached), records in
`submissions/<round>/<slot>.json`. Every slot follows the leader's `live.flag`, so the
operator switch and the integrity halt stop all of them. A rank slot with no qualifying
genome sits the round out — on round 1367 both did: only the leader clears HOLDOUT.
`monitor.py` is unchanged: it still promotes one leader; the rank slots are chosen fresh
from the cached results at each submission.

Round 1367: `6sr_template` submitted (`573708db-6a32-46b6-a0af-190b67f5ec9f`). The
leader's slot was **re-uploaded once** (`88e5034a-4c45-4ad1-ae5a-337bdfe6276e`, same
genome, cached identical predictions) because the record file moved to the per-slot
layout while the previous daemon, still on old code, was running and no longer found it.
Harmless here; the lesson is to restart the daemon *before* migrating its state.

### Interim live scores in `report_live` (2026-10-01)

Numerai scores each round daily while its 60-business-day target resolves.
`numerai_engine.live_scores(slot)` reads them with `numerapi.submission_scores(model_id,
last_n_rounds=120, distinct_on_round=True)` — the latest corr60/mmc60/bmc per round,
with `day` (business days scored so far) and a per-score `resolved` flag. Two API notes:
the unfiltered `submission_scores` call and `intra_round_scores` both fail server-side
(504/500), and `round_model_performances_v2` is deprecated; its round-level
`roundResolved` reads true by day 23, so "final" is taken from the per-score flag.

`report_live` now prints, per slot: the latest submission, live scores over N rounds
(final vs interim, and the day range), mean corr60/mmc60, and for each evolved slot the
paired difference from `6sr_template` on the payout metric (3·corr60 + 15·mmc60) with a
win count. First interim scores for round 1367 are due ~2026-10-07. Read-out only — no
decision consumes live scores. With the emperor off, run it by hand:

    docker exec ssr_agent07 bash -c '. /opt/env.sh; cd /opt/master_agent && python -c "import domain; domain.get().report_live(None)"'

### Manual export for a slot this system does not own (2026-10-02)

`numerai_engine.py --export-csv <genome-hash | strategy name | template | dir> [out.csv]`
writes the current round's submission CSV (the same `_submission_frame` the daemon
uploads) to `/opt/numerai_data/manual/<round>/<hash>.csv`, for uploading by hand to e.g.
`david101011` via the web UI's predictions upload. It uploads nothing and writes no
submission record. A genome already on the slate reuses its cached live fit; any other is
fitted once (~5-15 min, behind the heavy lock) and cached for the round.

---

## Re-split: SELECT moved forward to the recent eras (2026-10-02)

**Why.** After a day of evolution, `leaderboard.py` ranked the only two genomes that
cleared HOLDOUT at t ≥ 2 22nd and 24th. Across all 44 evaluated genomes, SELECT advantage
over the template predicted HOLDOUT advantage at Spearman +0.26. Among the 36 that beat
the template on SELECT it was −0.05, and in the top 30 it was −0.42. The overfitting
meter read SELECT +0.077 vs HOLDOUT +0.016 and was widening each cycle. The top five
were one lineage: on SELECT they won +0.009 BMC at a −0.003 CORR cost, and on HOLDOUT the
BMC gain shrank to +0.002 while the CORR cost stayed. Automatic promotion takes only the
#1 genome, which never cleared HOLDOUT, so it was effectively dead.

**What did not help.** SELECT-only reshapings of the score were tried against the cached
results: min of halves or thirds, late half only, mean − 2·SE, a Sharpe-style ratio. All
landed between +0.19 and +0.34 vs HOLDOUT, which is noise at n = 44 related genomes.
Early-half SELECT predicted late-half SELECT at 0.92, so the selection signal was
internally stable. It simply did not carry from 2010s eras to the recent ones. This is
the V1 trap from Phase 0, played out by the whole population.

**The new split** (`SPLITS`, `SPLIT_VERSION = 2` in `numerai_engine.py`):

| | v1 (until 2026-10-02) | v2 |
|---|---|---|
| train | every 4th of 1–574 (688k rows) | every 7th of 1–900 (669k rows: 391k train cache + 278k validation cache) |
| SELECT | every 2nd of 588–1000 (207 eras) | every era of 914–1120 (207 eras) |
| HOLDOUT | 1014–1226 (213 eras) | 1134–1226 (93 eras; also the only eras with meta-model data) |
| quick | every 16th / every 8th of 588–1000 | every 28th of 1–900 / every 4th of 914–1120 (171k rows, 52 eras) |
| predicted rows | ~2.6M | ~2.0M |

- Training past era 574 reads the validation cache. The child still cannot open the
  validation targets file, so the parent hands it exactly the training eras' targets,
  as the `live` split already did. They end 13 eras before SELECT, so no scored era is
  exposed.
- Results cache into `results_v2/`. `results/` is the v1 record and is not read. The
  reference is the same pinned template genome, carried over by `pin_reference()`. Every
  genome needs one new full evaluation (~6 min each, ~4.5 h for the population).
- **Costs.** HOLDOUT is less than half as long, so its SE is roughly 1.5× wider and
  `HOLDOUT_T_MIN = 2` / `RANK_SLOT_T_MIN = 1` are harder to clear. Revisit them once v2
  results exist. The diagnosis above also looked at HOLDOUT to make a design choice, so
  the old HOLDOUT window is no longer clean. v2's HOLDOUT is a subset of it.

**First v2 population (2026-10-03, 36 genomes scored).**
- SELECT now predicts HOLDOUT at Spearman **+0.46** (v1: +0.26), and +0.29 among the 12
  genomes that beat the template (v1: −0.05). The re-split did what it was for.
- Only 12 of 36 genomes still beat the template on SELECT; under v1 it was 36 of 44.
  The live leader `seed_f9d509f8d566` now scores 976.7, slightly below the template.
- HOLDOUT paired SE is 0.02–0.07 at n_eff 13–24. Autocorrelation of the paired
  difference has decayed to ~0.06 by lag 8, so `_neff_se`'s `max_lag=7` still holds.
- No genome reached HOLDOUT t = 2 (best 1.8). The bars were rescaled by √(93/213) to keep
  the same required *lead*: `HOLDOUT_T_MIN` 2.0 → **1.3**, `RANK_SLOT_T_MIN`
  1.0 → **0.7**.
- The budget gate's `FULL_PER_QUICK` is a property of the split. Under v2 it measured
  3.5–5.1× (3.8–4.3× for heavy genomes), so it went 5.5 → **4.4**. At 5.5 it had wrongly
  rejected four genomes whose v1 full runs finished in time.
- One more rejection was spurious: a quick run's wall clock read 5261s against a 600s
  timeout, most likely the host suspending mid-run (the timeout clock stops while
  `time.time()` does not). Rejected results are cached, so the false ones were deleted
  and requeued.

## Scoring what we submit: SPLIT_VERSION 3 (2026-10-17)

**Why.** Live MMC was negative in almost every round while the leader's offline BMC was
+0.0106 on SELECT and +0.0076 on HOLDOUT. Two causes, both in the scoring rather than in
the models:

1. **The evaluated model was not the submitted one.** The leader and every one of the
   top 15 genomes had `donors_pre: [{col: v53_lgbm_ender20, w: 1.2}]`: add 1.2× the
   gaussianized `ender20` benchmark column, looked up by era number in
   `cache/*/validation/bench.npy`, before the strip stages. Live rows come in as era
   9999, which that file does not have, so live the donor was silently skipped (the
   genome's own comment says so). Offline numbers described a model we never submitted.
2. **BMC against one column was gameable.** The strips remove `ender60`'s span, and the
   donor mixes in `ender20`, which is ~0.82 aligned with it. On its own `ender20` scores
   ≈0 BMC against `ender60` (−0.0004 over 10 HOLDOUT eras), so the credit came from the
   donor and strips together. None of it is contribution the meta model lacks.

**What changed** (`numerai_engine.py`, `SPLIT_VERSION = 3`, results in `results_v3/`):

- `predict()` is blind to everything live rows lack. `bench.npy` and `meta.npy` join the
  validation targets as unreadable from the child (`CHILD_UNREADABLE`, enforced by
  `protect_targets`), and held-out rows reach `predict()` under opaque era numbers
  (`PREDICT_ERA_BASE` + 0, 1, …), as live rows do under `LIVE_ERA`. `fit()` can still use
  the benchmark columns for its own training rows through `data["train_bench"](name)`.
  The parent hands those over in `train_bench.npy`, and the live fit gets them the same way.
- BMC is contribution beyond **both** v5.3 benchmarks jointly (`BMC_BENCHMARKS`,
  `_contribution`: orthogonalize against their span). With one column it is
  bit-for-bit `numerai_tools.correlation_contribution` (checked: |diff| 3e-18). Either
  benchmark submitted as is now scores exactly 0.
- HOLDOUT results carry **real MMC** against `meta_model.parquet`, which covers eras
  1133–1226, i.e. all of HOLDOUT. The promotion gate (`live_track_record`, the
  leaderboard column and the overfitting meter, all through `holdout_paired`) now
  compares `3·CORR + 15·MMC` with the template. SELECT still ranks on BMC: it has no
  meta-model data, and the gate stays a single test rather than a search. The t bars
  are unchanged (1.3 / 0.7) until a v3 population shows how wide the MMC SE is.
- The revision prompt says all of the above and points at what pays MMC: less common
  targets, neutralization, learners and feature subsets unlike LightGBM.

Measured once on HOLDOUT, for scale: the `ender20` / `ender60` columns themselves score
CORR +0.026 / +0.031 and MMC **+0.008 / +0.013**. So over those eras the meta model was
weaker than the benchmarks, and the template should clear HOLDOUT MMC > 0 too. The gate
compares against it, not against zero.

**Not done.** A wider benchmark set exists only in v6.0, whose
`validation_benchmark_models.parquet` probably holds many more models (not yet checked). Using it means
rebuilding the cache on v6.0's features, which is a migration, not a scoring change.
The live term still pairs live corr60/mmc60 against the template, unchanged.

## Future: a Signals domain (idea, 2026-10-02)

**Scoped in `SIGNALS.md` (2026-10-22)**, which supersedes the sketch below. The main
change: Signals v3.1 now ships its own 1,040-feature matrix, so no price pipeline is
needed. The design problem becomes keeping outside information separate from a better fit
over Numerai's features.

Classic is obfuscated by design: the ids are stand-ins Numerai never maps to stocks (and,
as far as we know, are not stable across eras), the features are binned and anonymised,
and the targets are factor-neutralised forward returns. You cannot learn which stocks a
prediction is for. Signals (tournament 11) is the version with real tickers: you bring
your own data and submit predictions keyed by ticker over Numerai's published universe
(~5,000 global equities), scored against Numerai's own targets.

**When:** only after Classic is working well, which means resolved live scores, not
HOLDOUT. Round 1367 resolves ~2026-12-29, so the first evolved-vs-`6sr_template` live
comparison lands in early January 2027. That is the decision point.

**Reusable from Classic, nearly as-is:** the evaluator daemon and heavy lock, genome
snapshots/hashing, the multi-slot slate (`live_slate` / `submit_slate`), the no-stake key
and its scope check, `_submission_frame` / `--export-csv` (Signals also takes an id +
prediction table, just keyed by ticker), and `report_live`'s paired-vs-template scoring.

**New work, and the bulk of it:** a data pipeline -- daily prices (and possibly
fundamentals) for the universe, kept point-in-time so a backtest never sees the future,
ticker mapping to Numerai's universe, and feature construction. Numerai publishes
historical Signals targets, so scoring is still externally judged rather than
self-reported. It would be a new module (`domain_signals.py` + a `signals_engine` +
`template_repo_signals`), not `domain_numerai.py` extended, for the same reason
`domain_forecast.py` did not edit `domain_null.py`.

**Open questions to settle first:** a free/cheap data source with enough history and
point-in-time hygiene; whether the 15 GB host fits the cache beside Classic's; and
whether Signals' per-round submission window and universe file fit the daemon's existing
round-open logic.

## v6.0 "Unity" migration (2026-11-01)

Numerai released Classic v6.0 on 2026-10-16 and retired v5.0–v5.3 training/validation
downloads the same day; v5.x live data ends 2026-11-06, and from the round opening that day
every submission must be on v6.0 (payouts move to NCORR/NMMC against the Numerai Meta
Model). Sources: docs.numer.ai/numerai-tournament/data, forum "The Unity Data Release".

What v6.0 is: rows keyed by `numerai_ticker` + `date` (no id, no era), 1040 features with
no name overlap with v5.3 (medium = 350 int8 bins 0..4 + `feature_country`, text), 24
targets (`target` = `target_jupiter_60`), one benchmark (`lgbm_jupiter_60`), and **no
meta-model file**. Train: 2003-01-03..2018-12-28 (835 weekly dates, 4.33M rows);
validation: 2019-01-04..2026-10-23 (2.64M rows; the last 12 dates are `test`, unresolved).

How the system took it:
- `scripts/numerai_v6_cache.py` (deployed as `/opt/numerai_v6_cache.py`) writes the same
  cache layout the engine always read, at `cache/v6.0_medium`. Era = 1 + weeks since
  2003-01-03, so train is eras 1..835 and validation 836..1231; the manifest keeps the
  era -> date table. `feature_country` is dropped (text). `meta.npy` is all NaN. 36s build.
- Engine `SPLIT_VERSION` 4 (`results_v4`): train every 7th era of 1..905, SELECT 919..1125,
  HOLDOUT 1139..1231 — v5.3's shape on the new axis. `BMC_BENCHMARKS = ('lgbm_jupiter_60',)`.
  HOLDOUT has no MMC, so `holdout_paired` falls back to BMC and the promotion gate reads
  CORR + BMC there; real NMMC reaches the loop only through the live ledger.
- Live: ids are `numerai_ticker`; the submission frame is `numerai_ticker, prediction`, with
  one retry as `numerai_ticker, signal` (Numerai's own example file's shape) if headers are
  refused. Neither could be tried before the first v6 round. `FIRST_ROUND_OPEN` keeps v6
  predictions out of rounds that opened before 2026-11-06. Live score names `ncorr*`/`nmmc*`
  are aliased onto corr60/mmc60 (`LIVE_SCORE_ALIASES`) — check after the first v6 rounds
  score.
- Measured on the template (Numerai's example LightGBM, 2000 trees, colsample 0.1): full
  258s wall (fit 121s on 683k rows), SELECT CORR 0.0300 / BMC +0.0016, HOLDOUT CORR 0.0184
  / BMC -0.0026; quick 58s (ratio 4.45, FULL_PER_QUICK 4.4 still holds); live fit 153s on
  876k rows; live predictions Spearman 0.67 with Numerai's live_example_preds.
- Every v5.3 genome was archived, not migrated: none of their 780 feature indices, targets
  or benchmark arithmetic exist in v6.0. The population restarts from the template.

## Float columns and country code (SPLIT_VERSION 7, 2026-11-14)

`SPLIT_VERSION` 6 (2026-11-12) switched X to v6.0's `all` feature set (1017 int8
features, budget 3600s). Its queue drained on 2026-11-14 with no edge: 68 genomes, best
t 0.75 against the template, 39/68 ahead. So the 23 columns the int8 cache dropped now
reach genomes, through `data` rather than X:

- `data["float_X"]` float32 (n, 22), names in `data["float_names"]`: the 15 risk factors
  `feature_<x>_factor` (adv_20d, beta, book_to_price, dividend_yield, earnings_yield,
  growth, impact_cost, market_cap, momentum_12w / 26w / 52w / 52w_less_4w, price,
  value, volatility) and the 7 `feature_<x>_country_ranknorm` technicals (ppo_60d_130d,
  ppo_60d_90d, rsi_60d / 90d / 130d, trix_60d / 130d). Roughly standardized, NaN kept:
  1.6% of train cells, 1.0% of validation, far more in 2003 (52w momentum 100%).
- `data["country"]` int8 (n,), index into `data["country_names"]` (47, from train), -1
  for missing or unseen.
- fit() gets them for its training rows. predict() gets the same four keys for the rows
  it predicts (held-out and live) only if its signature has a `data` parameter
  (`_call_predict`), so pre-v7 genomes are called exactly as before.

Cache: `numerai_v6_cache.py extras --features all` writes `F.npy` and `country.npy`
beside `X.npy` in place (7s) and adds `float_features` / `country_names` to the
manifest. It rechecks every row's era against `era.npy`; a 20k-row sample per split
matched the raw parquet for X, floats and country. `ready()` refuses a cache without
them.

Carry: every v6 result except the reference genome's was copied into `results_v7`,
since no pre-v7 genome can ask for the new data. The reference (89df619abaff075f) was
re-run, and its v7 prediction_fingerprint had to match v6 exactly. If a future change
can alter what an existing genome predicts, re-run instead of carrying.

Commits: /opt/tools 3924b21, /opt/master_agent 66f956c, template_repo_numerai b6ff246.
