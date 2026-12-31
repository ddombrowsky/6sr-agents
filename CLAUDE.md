# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A sandbox for experimenting with tool-calling agents against a local Ollama
server, using the `gpt-oss:120b-cloud` cloud-backed model. There is no build system,
test suite, or linter.

## Docker

The main system is designed to run in a docker container created by `create.sh`.
There should be only one container running against any given `v/` directory.
The name of the container assigned to the current worktree is stored in
`.containername`.

## Setup and running

Dependencies live in `venv` (already created; versions pinned in `requirements.txt`:
`ollama`, `httpx`, `pydantic`, `requests`). Activate it before running scripts:

```
source venv/bin/activate
```

Each script needs `OLLAMA_API_KEY` set and expects an Ollama server reachable at the
`host` hardcoded in that script. Source the key first:

```
source env.sh
python emperor-agent.py
```

- `hello.py` — minimal one-shot streaming chat, no tools. Points at `127.0.0.1:11434`.
- `emperor-agent.py` — the actual tool-calling agent: an interactive REPL
  (`main()` reads from stdin) that loops `client.chat(...)` with `tools=TOOL_SCHEMAS`
  until the model responds without a tool call (`run_turn`). Also points at
  `127.0.0.1:11434`.

`once.sh` is the operator's script for running the machine by hand, without the emperor:

```
docker exec -it $(cat .containername) /opt/once.sh                    # one monitor cycle
docker exec -it $(cat .containername) /opt/once.sh --strategy NAME    # revise NAME in place
```

`--strategy` runs `monitor.py --revise NAME`: it builds the prompt, asks whether to view or
edit it, go or abort (`--show`, `--edit`, `--yes`), and only then stops the strategy, has the
model revise it in its own directory, puts it through the same gates as a newcomer, and
restarts it. Anything that goes wrong after the stop (a failed gate, Ctrl-C, a crash on
restart) restores the old commit, never a random tweak. `state.json` is always put back as it
was. The live strategy is refused. A successful revision stamps two times into the strategy's
`strategy_state.json` entry: `revision_started_at`, before which logged activity no longer
counts towards promotion, and `revised_at`, from which its grace period restarts. Its *score*
is not reset, so in a domain with a cumulative score it still includes what the old code did.

An in-place revision may answer `NO IMPROVEMENT FOUND` and leave the code alone, which exits 0.
So may a newcomer's where the domain defines `improvement` (null does). There, any revision is
also rejected unless it beats the version it started from in a replay of recorded history
(null: z of at least 3 over every published round), whatever the model reported.
Where the domain defines `same_decisions` (null does), a revision, in place or of a newcomer,
whose decisions all match the old version's over recorded history is rejected before the
smoke test. Where it defines `duplicate_of` (null does), so is a revised explore that decides
like a running strategy (null: the same pick on 99% of the last 2,000 rounds).

The web UI (`master_agent/web_ui.py`, page `web_ui.html`) does the same from a browser: the
leaderboard, start/stop, in-place revision with an editable prompt, the revision model (saved to
`v/env.sh`), one monitor cycle, and each strategy's code, logs and history.

```
docker exec $(cat .containername) /opt/ui.sh install   # once per container; create.sh does it
docker exec $(cat .containername) /opt/ui.sh url       # the link, with its sign-in token
```

It is a supervisor program on port 8600 of the container's own address, nothing published on
the host. It runs as root because `once.sh` must, so it never opens a file the loop can write:
`web_ui_worker.py`, running as `strat`, reads those. It acts only through `strat_manager.py` and
`once.sh`, so their locks and gates apply, and a run survives a UI restart. A domain may define
`table_cells(name, info)` for its own columns (`domain.py` group 9); the rest come from
`leaderboard.collect`, which `leaderboard.py` prints from too. After changing `web_ui.py`, run
`ui.sh restart`; the worker and page reload by themselves.

Cloud revisions are capped per container and month by `master_agent/revision_budget.py`:
`REVISION_CAP_PER_MONTH` in `v/env.sh` (default 300, `off` for none), in units of one
`gpt-oss:120b` revision, about $0.01. `glm` costs 10 units, `beam` 2, an unpriced cloud model 30, a
local one nothing. The count is `/opt/run/revision_usage.json`. Past the cap the loop falls
back to its mechanical tweaks and `--strategy` refuses. The emperor's own model is not counted.

The model is the caller's `MASTER_AGENT_MODEL` (`docker exec -e`), else the one in
`v/env.sh`, else `qwen`. Both forms refuse to run while another `monitor.py` holds the lock,
which includes the whole of an emperor window.

`create.sh` builds a container **and the `v/` volume it runs against**, for one domain:

```
./create.sh [--reuse-volume] [--model <nick>] [<domain>]   # domain defaults to sdex
docker start $(cat .containername)
```

Those two lines are the whole bootstrap. `v/` is gitignored, so a new worktree starts with
no volume at all, and everything the running system needs is built by `create.sh`: the
directory skeleton, a `./copy.sh --to` deploy, `v/env.sh` (with the key and `DOMAIN=`),
`git init` + first commit in `v/master_agent`, `v/tools` and every deployed
`template_repo*` (not just the selected domain's — `st.sh` walks them all, and switching
`DOMAIN` in `v/env.sh` later would otherwise land on a template that cannot be cloned),
the `domain-baseline` branch `selftest.sh` needs, and `/opt/agents/venv` built by the
*container's* interpreter. The container is left **stopped**, with the emperor **off**
(`v/emperor.sh.UNMANAGED` in place): its loop revises this system's own code, unreviewed, so
it is never on by default. Run cycles with `once.sh` or the web UI. Deleting the file turns
the emperor on.

`UNMANAGED` blocks the emperor's cycles, not the domain's processes. At every startup,
before it checks `UNMANAGED`, `emperor.sh` runs `monitor.py --ensure-recorder` (the
domain's background daemons) and then `strat_manager.py revive`. `revive` restarts every
strategy recorded as `running` whose process died with the container; strategies marked
`stopped` stay stopped. So a plain `docker start` brings up a live population with no
evolution. `v/emperor.sh.NOJOBS` skips the hook too: `create.sh`
holds it for the whole bootstrap, and an operator can use it to keep a container's jobs
down across a restart (numerai's evaluator daemon submits to the live tournament).

The hook also restarts supervisor programs that were running by choice: any
`/opt/supervisor.wanted/<program>` marker gets `supervisorctl start <program>`.
`/opt/aqua_lp.sh start` writes the marker for `aqua_lp_manager`; `stop` and `close-all`
remove it. So a container restart brings the manager back if and only if it was last
started through the script. A bare `supervisorctl stop` leaves the marker, so the manager
comes back on the next restart. `NOJOBS` suppresses this too.

`--model <nick>` appends `export MASTER_AGENT_MODEL=<nick>` to `v/env.sh`, which beats
supervisor's `environment=MASTER_AGENT_MODEL=gpt` for both `emperor-agent.py` and
`master-agent.py` (both read it, with the same nickname table; `glm` is
`glm-5.3-flash:cloud`). The nickname is checked against `master-agent.py`'s
`MODEL_NICKNAMES` because an unknown one falls back to `gpt` silently. Omitted, nothing is
written and the image default stands.

Which template repo a domain seeds from is read out of `master_agent/domain_<name>.py`'s
`TEMPLATE_REPO` rather than kept in a table — the mapping is not mechanical
(`DOMAIN=sdex_maker` clones `/opt/template_repo_maker`), and the container re-answers the
same question from the imported module at the end so the two are compared. Every
registered domain has a template in this repo, so all of them bootstrap; a domain whose
template is missing is refused by name rather than half-built.

`./create.sh null` is the cheap end-to-end test of the whole machine: no money, no
network, no API rate limits, and a game that resolves every few seconds instead of every
few hours. Use it to check that a change to `monitor.py` or the loop still scores, ranks,
culls, clones, revises and gates — then run the real domain.

It also runs *fast*, because `domain_null.py` declares a `PACING` dict (`domain.py`'s
group 8) that `create.sh` appends to `v/env.sh` as `export` lines: **a 120s monitor cycle
and a 5m emperor window**, against the image's 8h and 12h. `emperor.sh` sources `env.sh`
before it reads `EMPEROR_RUN_HOURS` or launches `monitor.py`, so those exports beat
supervisor's `environment=` line for both processes. `EMPEROR_RUN_HOURS` is a *window*,
not a period — the self-revision LLM call runs after it — so five minutes is the floor of
an emperor cycle, not its length. Two other settings ride along for the same reason:
`IDLE_GRACE_S` (3h would be 90 cycles here) and `EMPEROR_LOG_RETENTION` (prunes by cycle
count, so 48 is under four hours at this window). `domain_null.RANK_GRACE_S` is scaled the
same way, in the module itself, since it is already a domain-owned constant.

`./create.sh stable` is not a domain. It builds a container for the standalone
stable-pair market maker (`STABLE_PLAN.md`): live-only, no population, no LLM. The
emperor stays inert forever (`v/emperor.sh.UNMANAGED` is never removed, and
`DOMAIN=stable` names no module, so monitor.py would fail at `domain.get()` if it ever
ran), and create.sh writes `/etc/supervisor/conf.d/stable.conf` into the container with
two programs: `stable_recorder`, which autostarts and never signs anything, and
`stable_maker`, which never autostarts — going live is always an explicit
`docker exec $(cat .containername) /opt/stable.sh start`, after which supervisor
restarts it if it dies. `/opt/stable.sh dry-run` prints a pass's orders and submits
nothing; `/opt/stable.sh report [hours]` (`tools/stable_report.py`) says whether the
config still fits the market, since nothing retunes it automatically. The code is
`tools/stable_trader.py` (its own money boundary and caps, separate from
`stellar_trader.py`), `tools/stable_maker.py` and `tools/stable_recorder.py`; its
runtime files live in `/opt/stable/`, outside every watched repo. It gets its own
container rather than running beside a domain because it quotes real money whenever it
runs, and should not share a machine with an agent that runs `exec` as root and may
edit `/opt/tools`.

`./create.sh aqua_lp` is the second standalone bot, built the same way: the AQUA/USDC
concentrated-LP measurement (`AQUA_LP.md`, "Live measurement"). `aqua_lp_recorder`
autostarts and never signs. `aqua_lp_manager` never autostarts on a fresh container (`/opt/aqua_lp.sh start`; after that the emperor's startup hook restores it across restarts, see above)
and keeps one range centred on the price, swapping only if `swap` is on in its config. `tools/aqua_lp_trader.py` is
its money boundary, with its own caps, and the only file that signs. Runtime files live in
`/opt/aqua_lp/`. Read AQUA_LP.md's correction section first: since the pool's 2026-10-06
upgrade only in-range liquidity earns rewards.

Every other domain declares no `PACING` and runs at the image's cadence, unchanged. The
dict is read off the domain module's *source* by `ast.literal_eval` on the host — never
imported, so `create.sh` cannot fail on a dependency — and its values are validated by
`domain.check_pacing` (which `domain.check` also calls) because they are written into a
file `emperor.sh` sources as root. The exports are written **by `create.sh` only**:
`copy.sh` never touches `v/env.sh`, so an existing volume keeps the cadence it was created
with until you re-run `create.sh` or add the lines by hand.

`v/agents/` holds a working copy of the agent scripts for execution/testing inside that
container. `v/` has since grown well beyond a script mirror into a separate multi-repo
trading-agent system (`master_agent/`, `template_repo/`, `tools/`, `strategies/`,
`trades/`); see `v/CLAUDE.md` for that.

`copy.sh` moves files between the two, and the direction depends on the flag:

- `./copy.sh --to` — root → `v/agents/`: copies `requirements.txt`,
  `emperor-agent.py`, `sr_agent_tools.py` and `tools.json` in, backing up the previous
  copy into `v/agents/bak.<random>/` first (skipped entirely on a fresh volume, where
  there is nothing to back up). It also copies `master_agent/*`, `tools/*`, every
  `template_repo*/*` in `SYNCED_DIRS` and `scripts/*.{sh,py}` across — with **flat globs**,
  so a new file must be flat inside those directories or it will silently not deploy. A new
  template repo has to be added to `SYNCED_DIRS`; `create.sh` refuses to bootstrap a domain
  whose template is missing from it, because that volume would freeze at creation time.
- `./copy.sh` (no args) — `v/` → root: copies `v/agents/*` to the repo root,
  `v/{master_agent,tools,template_repo*}/*` over their root-level counterparts, and
  `v/*.{sh,py}` back into `scripts/`.

`scripts/` is the host-side home of the files that sit at the *top* of `v/`
(== `/opt/…` in the container): `main.py`, `once.sh`, `st.sh`, `selftest.sh`,
`startall-strats.sh`, `restart_monitor.py`, `pubnet_tally.py`, `pubnet_summary.py`. Both
directions carry `.py` as well as `.sh` — a report added there deploys with no edit to
`copy.sh`. Two things that direction deliberately skips: `scripts/env.sh` is **deleted**
before the copy so a host key never lands in the volume, and `copy_files` skips symlinks,
which is why `v/monitor.py`, `v/strat_manager.py`, `v/leaderboard.py` and
`v/live_report.py` — links into `master_agent/`, recreated at the end of the `--to`
branch — never come back as second real copies inside `scripts/` that would then drift
from the modules they point at.

The top-level `master_agent/`, `template_repo/`, and `tools/` directories in *this* repo
(not `v/`) are the git-tracked mirror maintained by that no-arg direction, so their
history is the backup/reference record of what the live system has done to itself. The
sync is manual, though, so don't assume they're current unless `copy.sh` has been run
recently — and don't edit the root-level copies expecting it to affect a running system.
The live versions are the ones under `v/`, separate repos that get rewritten by the
self-modifying agent while the container runs.

## Architecture: the domain boundary (master_agent/)

`master_agent/monitor.py` is the domain-agnostic evolutionary loop: score, rank, cull,
retire, clone, revise, gate, promote, sleep. It knows nothing about what is being traded.
Everything that *is* about a specific way of making money sits behind one module:

- `master_agent/domain.py` — the contract, plus the `DOMAIN` env-var registry
  (`domain.get()`), a `check(mod)` validator, and the shared filesystem/role constants.
  Its module docstring is the spec: read it before adding anything to `monitor.py`.
  It also owns `live_switch()`, the domain-agnostic off switch for real execution
  (`/opt/.live_disabled`, or `LIVE_TRADING=off` on the monitor process), which every
  domain's `live_enabled()` contract member defers to before adding its own reasons.
  `live_enabled()` gates promotion and the live flag for the whole domain;
  `can_execute_live(name)` is the per-strategy question and neither replaces the other.
  Both fail closed. `monitor.py --live-status` prints the verdict.
- `master_agent/domain_sdex.py` — the Stellar DEX domain (the default). Prices, marks,
  order books, assets, threshold bands, the config gates, the seed/tweak fallbacks, the
  promotion gates, the real-money caps.
- `master_agent/domain_null.py` — the test domain: call a coin flip every round.
  No prices, no money, no network. Selected with
  `DOMAIN=null`. It exists to exercise the loop end to end and to prove the contract carries
  a domain with none of sdex's furniture: `./create.sh null` brings the whole system up —
  emperor loop, revision cycles and all — at the 2-minute/5-minute cadence its `PACING` dict
  asks for (above).

  Rounds are 5s of Unix time (round n = `time // 5`). `tools/null_recorder.py`, the domain's
  one background job (started by `ensure_background_jobs()`), decides each round's flip. How it
  does so is known only to that file and the ones beside it: do not describe it here, in the
  domain module or in a prompt. There is a set of coins, and one is in play at a time; which,
  and how to change it, is in the docstring of `tools/null_coins.py` (private, like the
  recorder). Never write the coin's name anywhere `strat` can read. A strategy picks by appending `{"round", "pick"}` to its
  activity log `/opt/trades/<name>.log` while the round is open. When a round closes the
  recorder judges every pick for it into `/opt/null/judged/<name>.jsonl` and only then
  publishes the flip to `/opt/null/flips.jsonl`, which strategies may read freely. Late picks
  never count; only a strategy's first pick for a round counts. After downtime the recorder
  backfills missed flips, so the sequence has no gaps.

  Score is `STARTING_SCORE + correct - wrong` over the judged picks of the last 360 rounds
  (30 minutes), read from the recorder's judgments, never from anything the strategy wrote.
  Blind guessing scores about 1000 (the null); always being right scores 1360. The seed
  genome `template_repo_null/` calls round n the same as round n - `lookback` (1 in its
  config.json); `tweak_config` moves `lookback` by ±1 and `inject_experiments` does nothing,
  so finding a better rule is left to a revision. The
  revision prompt forbids reading the secret, the judged files and the recorder's code, and
  `master_agent/loop_user.py` enforces it: the whole loop (monitor, revisions, strategies) runs
  as the unprivileged user `strat`, and the recorder deploys to `/opt/private` (0700).
- `master_agent/domain_forecast.py` — the benchmark domain FUTURE.md item 3 asked for:
  free, fast, no money, and scored by an independent judge (Brier score against resolved
  questions). Selected with
  `DOMAIN=forecast`; the mechanics (question generation, resolution, Brier scoring) live
  in `tools/forecast_engine.py`, with `tools/forecast_backtest.py` as its offline replay
  and `template_repo_forecast` as its clone source. See `v/CLAUDE.md` for the detail —
  it was built as a new module rather than by editing `domain_null.py`.
- `master_agent/domain_draftkings.py` — sports moneylines. Selected with
  `DOMAIN=draftkings`. $10 **paper** bets struck once a day on an 8:30am-Eastern board across
  MLB/NFL/NBA (a strategy's first 24h are exempt and bet every tick) and settled every
  five minutes as games finish; scored against what the same
  bets were worth at DraftKings' own devigged price, which is a negative number (the vig).
  The read layer is `tools/dk_odds.py`, the ledger and slate daemon `tools/dk_book.py`, the
  settlement daemon `tools/dk_settle.py`, the offline replay `tools/dk_backtest.py`, and
  the seed genome `template_repo_draftkings`. **The odds do not come from DraftKings' own
  API** — its sportsbook JSON is Akamai-403 from this network and its documented public API
  is Daily Fantasy, with no odds in it; ESPN publishes DraftKings' line as a named provider
  and that is what is read. See `DRAFTKINGS.md`, and read `KALSHI.md`'s OUTCOME section
  before expecting money out of it.
- `master_agent/domain_dknfl.py` — DraftKings NFL **Classic** (salary-cap fantasy)
  lineups. Selected with `DOMAIN=dknfl`, seeds from `template_repo_dknfl`. Every strategy
  builds one lineup per Classic slate (draft group) inside a shared build window (16h
  before lock to 10min before, `dknfl_book.in_build_window`). The operator reads them with
  `docker exec $(cat .containername) /opt/picks.sh` (`master_agent/dknfl_picks.py`) and
  enters them by hand. There is no entry path, no money and no login. Score is
  recency-weighted mean **percentile in the field**: against the real field when the
  operator drops that contest's standings CSV into `/opt/dknfl/standings/`, otherwise
  against a modeled field (points / hindsight-optimal through a normal refit from those
  files). Tools: `dknfl_data` (lobby, salary CSV, ESPN box scores → computed DK points,
  RotoGuru history), `dknfl_book` (slate-snapshot daemon + ledger; salaries vanish at
  lock, so the snapshot is the only copy), `dknfl_settle` (results/optimal/standings
  daemon), `dknfl_lineup` (validate + `scipy.optimize.milp` optimizer),
  `dknfl_backtest` (30 real RotoGuru weeks, null = chalk). Grace periods are in days
  (`RANK_GRACE_S` 8d, `IDLE_GRACE_S` 5d). Read `DKNFL.md` first.
- `master_agent/domain_numerai.py` — the Numerai Classic tournament (`DOMAIN=numerai`,
  seeds from `template_repo_numerai`). The genome is `model.py`'s `fit`/`predict` (every
  `*.py` except `main.py`, plus `config.json`); the judge is `tools/numerai_engine.py`,
  whose `--daemon` (kept alive by `ensure_background_jobs`) evaluates one genome at a time
  in a child process run as `nobody`, which cannot read the chmod-0600 held-out targets.
  Data is Numerai **v6.0 "Unity"** since 2026-11-01 (v5.x was retired by Numerai; v6
  submissions start with the round opening 2026-11-06), cached by
  `scripts/numerai_v6_cache.py` into `cache/v6.0_medium` with one era per weekly date —
  see NUMERAI.md "v6.0 migration".
  Score is a cache lookup by genome hash: a lower confidence bound on the paired per-era
  difference from the pinned template genome of `3·CORR + 15·BMC` (the live round's
  payout multipliers, re-read daily) on SELECT eras, BMC being contribution beyond v6.0's
  single benchmark (`lgbm_jupiter_60`); HOLDOUT is sealed and, with no v6 meta-model
  file, scored on BMC too (real NMMC arrives only via the live ledger). Since `SPLIT_VERSION` 3 the child cannot read `bench.npy`/`meta.npy` and
  `predict()` sees opaque era numbers, so what is scored is what gets submitted (NUMERAI.md
  "Scoring what we submit"). Strategy processes import the engine at start: restart them
  after deploying an engine change, or they keep reading the old results dir. main.py only runs
  a selfcheck (what the smoke test checks) and queues its genome. Data cache and results
  live in `/opt/numerai_data/`. "Live" means the daemon submits `live_slate()` once per
  round (unstaked, each genome trained on every 8th era of all resolved data, as a
  separate uid): the promoted leader to `6sr_evolved`, the next two genomes that clear
  the same bar to `6sr_evolved_2/_3`, and the pinned template to `6sr_template` as a live
  baseline. Every slot stops with the leader's `live.flag`. Promotion requires beating the
  template on the sealed HOLDOUT on CORR + BMC (`live_track_record`, t ≥ 1.3) and no live veto
  (family-pooled live record ≥ 1 SE behind the template); the money cap is the API
  key (`NUMERAI_MCP_AUTH` in `v/env.sh`), refused if it has any staking scope. Monitor's
  action-count promotion bars are domain-overridable (`MIN_LIVE_TRADES`,
  `MIN_LIVE_AGE_S`). Read `NUMERAI.md` first.

Two per-domain grace periods gate the cull, and they are a pair: `RANK_GRACE_S` protects a
strategy that HAS acted from being stopped on a score it has not had time to earn, and
`IDLE_GRACE_S` says how long before never having acted counts against it. `IDLE_GRACE_S`
became a domain member after `RANK_GRACE_S` did and for a sharper reason — `idle` is the
first key in monitor's rank sort AND the rank-cull's `RANK_GRACE_S` exemption skips idle
strategies, so setting it too short silently voids the other grace for exactly the
strategies it protects. Every domain but `draftkings`, `dknfl` and `numerai` keeps
monitor's historical flat 3h.

- `master_agent/selftest_domain.py` — run this after touching any of the above. It loads
  the pre-refactor `monitor.py` out of git and requires the new domain members to give the
  same answers, so a behaviour change cannot pass unnoticed.

**Run it in the container**, against the deployed code:

```
./copy.sh --to
docker exec $(cat .containername) /opt/selftest.sh
```

`scripts/selftest.sh` is the deployed entry point (`copy.sh --to` puts it at
`/opt/selftest.sh`, beside `once.sh` and `st.sh`). The container is the only place worth
trusting the result: only there do the real order books, the recorded basis distribution,
`regime.suggest_bands`' band grid and the live population get exercised. On a host with no
`/opt/tools`, a dozen paths quietly take their degraded branch and the run proves much less.

It checks the container as well as the refactor — three environmental faults that stay
invisible until they cost an emperor window: an interpreter that cannot `import ollama`, a
watched repo that is already dirty, and, the common one on a fresh container, a **missing
`.gitignore` in `/opt/tools` or `/opt/master_agent`**. Both directions of `copy.sh` use
`cp dir/*`, which does not match dotfiles, so those files never sync; without them the first
cache write or `__pycache__` leaves an untracked file and the next cycle prints `LIVE
TRADING HALTED`. The script prints the exact fix and deliberately does not apply it — a
self-test that edits the real-money boundary is not a self-test.

It copies `/opt/tools` to a scratch path first on `PYTHONPATH` and sets
`PYTHONDONTWRITEBYTECODE`, so running the test cannot itself dirty a watched repo, and it
diffs both watched repos before against after to prove it. Log:
`/opt/emperor_logs/selftest-<stamp>.log`, which is `v/emperor_logs/` on the host.

The baseline is found by content, not configured: it searches `/opt/master_agent`'s own
`monitor.py` history for the last commit that still defined `_config_is_sane`,
`fetch_marks_for_cycle` and `apply_seed_thresholds`. That repo is written by `emperor.sh`'s
self-revision passes, so the commit id differs from the mirror's and no constant could name
both. Not finding one is a **failure**, not a skip — a green run that verified nothing is
worse than a red one.

Rule of thumb: if you are about to write `price`, an asset code, a threshold or a trade
into `monitor.py`, it belongs in a domain module instead. The per-cycle `obs` the loop
threads around is deliberately opaque — the loop only tests it for `None`.

## Architecture: tool-calling loop

The agent pattern split across `emperor-agent.py`, `sr_agent_tools.py`, and
`tools.json` is:

1. **`tools.json`** — OpenAI-style tool schemas (`type: function`, JSON-schema
   `parameters`) passed to `client.chat(..., tools=TOOL_SCHEMAS)`. This is the
   source of truth for what the model is told is callable.
2. **`TOOLS` dict** in `emperor-agent.py` — maps each schema's `name` to the actual
   Python callable. Tool implementations can live inline in `emperor-agent.py`
   (e.g. `calculate`, `get_current_time`) or be imported from a separate module like
   `sr_agent_tools.py` (e.g. `get_uptime`).
3. **`dispatch()`** — takes one `tool_call` from the model's response, looks it up in
   `TOOLS`, calls it with the model-supplied kwargs, and returns a `{'role': 'tool',
   ...}` message.
4. **`run_turn()`** — the agent loop: send messages to the model, append its reply,
   and if it requested tool calls, dispatch each one, append the results, and go
   around again. Returns once the model replies with plain content instead of tool
   calls.

When adding a new tool: add its implementation (in `emperor-agent.py` or a new
function in `sr_agent_tools.py`), register it in the `TOOLS` dict, and add a matching
schema entry to `tools.json`. The schema `description` is what the model uses to
decide when to call the tool, so be specific about when it applies (see the
`get_uptime` schema for the level of detail expected).

`calculate` evaluates arithmetic via a restricted `ast` walk (`_eval_node`/`_OPS`)
rather than `eval()` — only `Constant`, `BinOp`, and `UnaryOp` nodes with the
operators in `_OPS` (`+ - * / **` and unary minus) are permitted.

## Secrets

`env.sh` (and `v/agents/env.sh`) contain a live `OLLAMA_API_KEY` and are gitignored.
Don't commit them or echo their contents into tracked files.
