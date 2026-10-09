# DRAFTKINGS.md — sports moneylines as a domain

**Written 2026-08-23.** The engineering record for `DOMAIN=draftkings`: $10 paper
moneyline bets struck on an 8:30am Eastern board across MLB, NFL and NBA, settled every five
minutes as games finish, and scored against what the book's own price said those bets were
worth. Grounded in the `master_agent/domain.py` contract and shaped after
`domain_kalshi.py`, which is the closest existing domain and the one whose closing
post-mortem should be read before this one.

## Read KALSHI.md's OUTCOME section first

`KALSHI.md` closed on 2026-08-18 with a negative result that is structural, not a tuning
problem, and every part of it transfers here — harder:

- the leaderboard measured noise, because feedback resolved more slowly than the cull
  cadence;
- a real, decades-documented mispricing (favourite–longshot bias) existed and was still
  unharvestable, because friction exceeded it;
- the scoring objective was never profit.

A sportsbook is the same shape with a bigger toll. Measured on real DraftKings MLB
moneylines through this domain's own code, the two-sided hold is **1.7–1.9%**, and because
a moneyline stake pays a multiple, the expected loss per dollar staked is **≈4.4%**
(`tools/dk_backtest.py`'s `null_pct` on a three-day 2026-06 sample: −4.38%). Kalshi's
unharvestable edge was ~1.4¢ against ~1–2¢ of friction. Here the friction is roughly three
times larger and there is no equivalent published bias of that size to aim at.

**This domain is therefore built as an experiment, not as a plan to make money**, and the
code says so where it matters: `prompt_facts()['null_baseline']` tells the revision model
in as many words that the null is negative and that backing favourites wins most bets while
still losing to it. The hypothesis actually under test is narrower than "beat the book":
*does DraftKings misprice particular teams persistently enough to clear the margin?* That
is a real, falsifiable question, `team_bias` is where the population expresses an answer,
and `dk_book.team_record()` is the instrument that reads it back. It may well be false.

## The data source is not DraftKings, and could not be

The request named the unofficial API at `github.com/SeanDrum/Draft-Kings-API-Documentation`.
That documentation is for **DraftKings Daily Fantasy** — contests, draft groups, draftable
players, salaries. It carries no game odds of any kind, so it cannot answer the only
question this domain asks. Measured 2026-08-23 from this network:

| endpoint | result |
| --- | --- |
| `api.draftkings.com/.../sports/v1/sports` and the rest of the DFS surface | 200 — contests and salaries, no odds |
| `sportsbook.draftkings.com/sites/US-SB/api/v5/eventgroups/<id>` | **403 AkamaiGHost** |
| the same under `US-NJ-SB`, `US-NH-SB`, `/api/sportscontent/...` | 403 or no route |
| `sportsbook.draftkings.com/leagues/baseball/mlb` (HTML) | 200, but `window.__INITIAL_STATE__` ships `"eventGroups":{}` and hydrates from the blocked API |

The 403 is a path-level bot rule, not a UA or IP check — the HTML page answers 200 from the
same client with the same headers. There is no server-side route to DraftKings' own
sportsbook JSON from here.

**ESPN publishes DraftKings' line as a named odds provider** (`provider.id == '100'`),
keylessly, and that is what `tools/dk_odds.py` reads. The prices are DraftKings' own —
moneyline, spread and total — they simply arrive through someone else's endpoint. Two
endpoints do two jobs:

- `site.api.espn.com/.../scoreboard[?dates=YYYYMMDD]` — the day's board, start times,
  status, live scores, and the current DK line **for games that have not started**.
- `sports.core.api.espn.com/.../events/<id>/competitions/<id>/odds` — one game's DK open
  and close, **and it survives the game**.

That second row is load-bearing. The scoreboard drops its odds block the moment a game goes
in-progress, so a past slate read the obvious way has outcomes and no prices — a replay set
with nothing to bet into. The core API keeps them, which is the only reason this domain can
satisfy `domain.py`'s criterion 2 at all. Verified live for MLB 2026-04-01, NFL 2025-12-14
and NBA 2026-01-15.

## What was built

| file | role | analogue |
| --- | --- | --- |
| `tools/dk_odds.py` | keyless read layer, odds arithmetic, devigging | `kalshi_api.py` |
| `tools/dk_book.py` | single-writer slate daemon **and** the paper ledger; owns the stake and the 8:30am clock | `kalshi_recorder.py` |
| `tools/dk_settle.py` | supervised daemon that finds finished games and appends results | `kalshi_reconcile.py` |
| `tools/dk_backtest.py` | offline replay over already-played slates | `kalshi_backtest.py` |
| `template_repo_draftkings/` | the seed genome: `decide()` plus a 5-minute tick loop | `template_repo_kalshi/` |
| `master_agent/domain_draftkings.py` | the contract implementation | `domain_kalshi.py` |

Registered in `copy.sh`'s `SYNCED_DIRS` and in `selftest_domain.py`'s contract sweep.
`create.sh draftkings` bootstraps it — the template URL is read out of the module, as for
every other domain.

## Design decisions worth defending

### The null is the book's own devigged price, and it is negative

Every settled bet is compared against

```
expected = p_fair * profit_on_win − (1 − p_fair) * stake
```

where `p_fair` is DraftKings' two-sided implied probability **normalized to sum to 1**,
frozen at the moment the bet was struck. This is `domain.py` criterion 3's "null strategy
to measure against", and the strict analogue of `domain_kalshi`'s frozen `p_market`.

Devigging is not cosmetic. Raw implied probabilities sum to more than 1, and a strategy
comparing its belief against the raw number would find "edge" on every underdog in the
league by reading the margin as a mispricing — the population would converge on longshots
for a reason with nothing to do with skill. Both the price a bet is struck at and the null
it is scored against use the normalized number.

### One bet per game, refused at the write

`domain_kalshi` had to repair this after the fact: a tick loop re-forecasting one open
market produced hundreds of rows resolving against a single outcome, and everything that
counted rows read one lucky market as hundreds of independent wins — which bought real
score, because `count` was both the shrinkage denominator and the volume weight. Kalshi
could only collapse them at read time with hourly bucketing, because a forecast is free.

A bet is a discrete act, so `dk_book.place_bet()` refuses a second bet on a game this
strategy has already bet, and `count` is a count of real games. That is why
`CONFIDENCE_PRIOR_N` (15) is so much smaller than kalshi's: different unit, not a
different appetite for evidence.

### Score ranks recent per-bet edge, not record length — changed 2026-10-08

The score was originally `1000 + 100 × min(count, 200) × shrunk_edge`, kalshi's shape. The
cap was never reached (the oldest strategy had 114 settled bets after six weeks), so the
volume weight multiplied count a second time on top of the shrinkage, and score grew with
every bet a strategy lived long enough to make. Measured that day: a 16-bet record at
+0.45/bet ranked 8th, behind 88- and 99-bet records at +0.08 and +0.14/bet whose last two
weeks were the weakest in the population. Nor was there any recency: an August bet weighed
as much as yesterday's, so a revision barely moved a long-lived strategy's rank.

Now `score = 1000 + 1000 × shrunk_edge`, where shrunk_edge comes from
`dk_book.decayed_edge()`: each settled bet weighted `0.5 ** (age / 21 days)`, the weights'
sum serving as the effective count that the `CONFIDENCE_PRIOR_N` shrinkage sees. Volume
enters once, through the prior, as the small-sample penalty it is. `cumulative_pnl()` is
left unchanged because every strategy's `main.py` reads its 5-tuple.

### The stake is $10, and it is not in the genome

`dk_book.STAKE`, deliberately unreachable from `config.json`. Score is denominated in
dollars won against the book's price; if bet size were part of the genome, the cheapest
available improvement would be to bet more, and rank would sort the population by appetite
rather than by skill. `selftest_domain.py` pins that no stake key appears in the domain's
config defaults.

### The placement clock lives in the tool, not in the strategy

`dk_book.in_bet_window()` decides when a board may be struck — both *when* (the 8:30
clock) and *whether* (there has to be a board; see below). A revision that moved its own
window to just before first pitch would be betting a board hours more informed than the
rest of the population saw, and rank would be measuring lateness. `prepare_smoke_config`
sets `force_slate` so a 120-second smoke run does not have to wait until 8:30, and
`sanitize_config` strips that key back out of any live config — the two halves are a pair,
and `selftest_domain.py` checks both.

Eastern time is computed rather than looked up: a container without `tzdata` makes
`zoneinfo.ZoneInfo('America/New_York')` raise, and a placement pass that died on a missing
timezone database would look exactly like a strategy that chose not to bet. `zoneinfo` is
tried first; the fallback implements the post-2007 US rule.

### Why the clock is 8:30 and not 4am — measured on 2026-08-24

The original hour rested on "the whole day's board is up and nothing has started". The
second half is true; the first half was not. DraftKings has not priced the day's games at
4am, and the slate daemon's own recording shows it: at 04:00 and 04:05 Eastern on
2026-08-24 the board carried 16 NFL and 15 MLB games all in state `post` with every
moneyline dropped — the *previous* day's slate — and the first pre-game row carrying a
DraftKings line did not appear until 08:08. Every strategy awake across that window ran
its once-a-day placement pass against an unpriced board and struck nothing.

Two separate faults produced that outcome and both are fixed:

* `dk_odds._scoreboard` was asking ESPN for the undated scoreboard, which answered with
  yesterday's board. Fixed at 08:06 that morning — `dates` is now always sent.
* `main()` stamped `last_slate_date` after a pass that saw an **empty** board, so a
  strategy that had merely failed to find a board recorded the day as placed and sat out
  the real one when it appeared. `place_slate` now returns what it *saw* as well as what
  it did, and only a non-empty board closes the day. Passing on a real board still closes
  it — that is a decision, not a miss.

The second fix is in the template, and **a template fix does not reach the population**:
a `clone_*` strategy copies its *parent's* `main.py`, not the template, so only newly
minted `seed_*` strategies pick it up. Measured the same afternoon, it had reached one of
twenty-six live strategies. So the real guard is one layer down — `in_bet_window()`
returns False when the clock has passed but the board is empty. Every genome stamps
`last_slate_date` inside `if should_place`, so answering it there fixes all of them at
once without touching a single strategy repo, and puts it where the rest of the schedule
already lives so a revision cannot rewrite it. `board_is_open()` fails **closed**: an
unreadable board and an empty one are the same situation from the caller's side, neither
is a decision, and both leave the day open to be retried. The board read is deliberately
the last check in the function, so on a normal day it happens once per strategy per day.

8:30 is deliberately later than the observed 08:08 rather than equal to it: one sighting
is not a posting schedule, and the costs are asymmetric — being early loses the entire
day, being late costs a board slightly further from the opening line.

**This does not make a partial board impossible.** If a day's lines post in waves, a
strategy at 8:30 spends `max_bets_per_day` on whichever games posted first, which is
arrival order rather than skill. Nobody has yet measured the fill curve. ESPN publishes
the full game list for a date long before DraftKings prices any of it (15 games listed for
2026-08-25 with zero moneylines at 13:51 the day before), so that denominator is available
if the cap ever needs to unlock in proportion to how much of the board has actually
posted.

### A strategy's first 24 hours are exempt from the placement clock

`dk_book.NEW_STRATEGY_GRACE_S` (24h): a newly cloned strategy strikes whatever is open on
**every** tick rather than once a day. Without it, a strategy provisioned at 9am does
nothing for 23 hours, and one provisioned in the evening spends its single daily placement
on a board that has mostly already started — either way its first real evidence is two days
out, which is most of `RANK_GRACE_S` spent proving nothing.

The daily cap still binds, so this buys a newcomer **timing, not volume**: it fills its five
bets across the day as games become available instead of in one 8:30 burst. That is also the
cost and it is worth stating plainly — bets struck at 7pm are priced on a board that has
moved closer to first pitch than the 8:30 board every mature strategy sees, so a newcomer's
first day is not strictly like-for-like with its own later days. Bounded at 24h for exactly
that reason.

The age comes from `strat_manager`'s `birth.json` — written once at clone time and
overwritten on every clone, so a child never inherits its parent's birth time — read inside
`dk_book`, not passed in by the strategy. `state.json` would be the easy source and the
wrong one: it is written by the strategy, the revision LLM can rewrite the strategy, and a
newcomer able to keep declaring itself newly born would keep the timing freedom forever.
The whole point of putting the clock in `dk_book` is to keep it out of the genome's reach.

This diverges from `monitor.strategy_age_s()` in one way on purpose: **no `st_ctime`
fallback.** `monitor` falls back to ctime for strategies predating `birth.json`, where
something beats nothing. Here the answer gates a permissive branch, and ctime moves on any
metadata change — a `chmod` or `chown` would make an old strategy look newly born and hand
it back a day of unrestricted betting. Unknown age reads as "not young".
`selftest_domain.py` pins that, that the grace expires, and that `dk_book.BIRTH_FILE`
still matches `strat_manager.BIRTH_FILE`.

### The smoke test does not require a bet

Where `domain_kalshi.check_smoke_state` demands a logged forecast, this one demands only
that the tick loop ran and booked its ledger. Two reasons, either of which would otherwise
revert good revisions wholesale:

1. a board can legitimately be empty — two of the three leagues are out of season for
   months at a time, and by evening every game has started;
2. **declining to bet is a valid strategy here, and is the default one.** With no team
   opinion nothing clears `edge_threshold`, and requiring a bet would fail exactly the
   strategies that correctly refuse to pay the vig for no reason.

`seed_config` nonetheless seeds two or three random team opinions, so a fresh spawn is
falsifiable rather than permanently inert.

### `RANK_GRACE_S` is 72 hours

A strategy spawned at noon does not bet until 8:30 the next morning, and those games are not final until that
evening: roughly 36 hours before its score is anything but `STARTING_SCORE`. Bets also
arrive in one daily batch rather than continuously, so a 24-hour grace (kalshi's) can still
expire on a strategy that has bet exactly once. 72 hours is three boards.
`selftest_domain.py` pins that it stays at or above kalshi's.

### `IDLE_GRACE_S` is 48 hours, and that is what makes `RANK_GRACE_S` mean anything

`monitor.py` used to apply a flat 3h "you have had time to act" rule to every domain. That
number was fatal here, and not in a cosmetic way:

- `idle` (never acted, and older than `IDLE_GRACE_S`) is the **first key** in monitor's
  rank sort, so an idle strategy lands below every strategy that has acted *whatever its
  score* — including one with a worse score and a long losing record.
- monitor's rank-cull exemption reads `age < YOUNG_GRACE_S and name not in idle_names`.
  Being idle therefore **voids this domain's 72h `RANK_GRACE_S` entirely.**

Put together: a selective strategy that had not bet within three hours of birth was ranked
last and stopped at three hours old — before a single one of its teams had played. And
selectivity is the thing this domain exists to search for. Measured on this population, a
three-team genome bets about **0.75 times a day**, so being idle at the 3h mark is its
normal condition rather than a fault; `check_smoke_state` already says in as many words
that declining to bet is valid here.

`IDLE_GRACE_S` is now a domain contract member (`domain.py` criterion 1), for the same
reason `RANK_GRACE_S` became one a domain earlier: how long before never-having-acted means
something is a statement about how often a domain *offers* a chance to act, and domains
differ by orders of magnitude on it. Every domain that predates the change keeps the old
flat 3h, so nothing else moved. This one takes **48h — two full boards**: long enough that a
strategy has genuinely been offered chances and turned them down, short enough that a genome
which can never fire is still reaped.

`selftest_domain.py` pins the legacy value, pins that this domain's clears a full board, and
pins that `monitor` reads **both** graces from the domain rather than a literal — a
"tidy-up" restoring either number would reintroduce the bug silently, because a leaderboard
sorted on a 3h idle rule looks completely normal.

### The backtest prices at the OPEN, not the close

The live domain bets a morning board, which is far closer to the opening number than to the
price a game closes at after the market has absorbed lineups, weather and money. Replaying
against the close would flatter every strategy, because the closing line is the better
forecast — the replay would be scoring picks against a price no strategy in this domain can
ever get. Examples fall back to the close only where ESPN has no opening line.

The replay is chronological and the per-team record handed to `decide()` lags by a day, for
the same reason: a real strategy strikes its whole slate before any of that day's games
have been played.

## Watching a running population

Two files exist per strategy in `/opt/trades/`, and they answer different questions:

- `<name>.run.log` — the strategy's own stdout. Shows the placement pass as it happens
  (`bet $10.00 on SEA (+110) vs CHC -- book's fair price 0.468`) and nothing about
  settlement, which happens in another process and logs to `dk_settle.log`.
- `<name>.log` — the JSONL ledger. Both `bet` and `settlement` rows, appended, never
  mutated. Complete, but "which bets are still open" is a join between the two row types
  on `event_id` and is not readable at a glance.

So `dk_book.py` has a CLI for the questions you actually ask of a live population. Both
read local ledgers only — no network, safe against a running container:

```
docker exec <container> python3 /opt/leaderboard.py          # who is leading
docker exec <container> python3 /opt/tools/dk_book.py --open  # what everyone is holding
docker exec <container> python3 /opt/tools/dk_book.py --open <name>
docker exec <container> python3 /opt/tools/dk_book.py --book  # pnl vs the null, per strategy
```

`--open` prints one line per unsettled bet with the team, the price, what it pays, **the
book's frozen fair probability**, and how long until (or since) first pitch:

```
clone_9f2a: 3 open bet(s)
  MLB SEA vs CHC (home) +110 $10.00 to win $11.00 | book's fair price 0.468 | starts in 15m
  MLB SD vs MIN (home) -147 $10.00 to win $6.80 | book's fair price 0.585 | starts in 15m
```

The fair price is printed next to the odds deliberately: "is this a good bet" is not
answerable from the price alone, and the gap between the two is the entire domain.

With no argument both subcommands cover every strategy in `/opt/strategy_state.json`.
`monitor.py`'s own cycle output already prints `report_activity` (pnl against the null) and
`report_experiments` (the per-team record, which is the hypothesis under test) without
being asked.

## Seasonality is a first-class fact here

MLB, NFL and NBA do not overlap cleanly. On the day this was built the MLB board had 15
games, NFL had 16 preseason games and NBA had exactly one; in February the NBA board is
full and MLB's is empty. So:

- `observe()` returns a real `Observation` with `open_games == 0` rather than `None` on an
  empty board — `None` halts the whole cycle and must mean only "the API was unreachable".
  Scoring, ranking, culling and revision are all computable from settled bets on a day with
  no board.
- `dk_book.discover_target_leagues()` polls only the leagues the live population actually
  bets, so an out-of-season league costs nothing.
- `stuck_report()` stays silent on an empty board and speaks only when a **live** board is
  going unbet by every strategy — which has one likely cause worth naming, thresholds no
  configured bias can clear.

## What would make this worth continuing, and what would close it

Continue if, after a run of at least a few `EDGE_HALF_LIFE_S` (~6 weeks at the default
cap of 5 bets/day), some team appears in `report_experiments()` with a positive
per-bet edge over a sample large enough not to be noise — and the same team is still there
a month later. That is the only outcome that distinguishes this from KALSHI.md's.

Close it the moment the leaderboard looks like kalshi's did: peaks that regress past zero
as evidence accumulates. The honest early-warning instrument is already there —
`report_activity` prints `pnl` against the null on every cycle, and a population whose best
strategy cannot clear a −4.4% baseline over hundreds of settled games has answered the
question.

**Explicitly not built, and not to be built without a separate decision:** any real-money
path. `caps()` is `None`, `can_execute_live()` and `live_enabled()` are constant `False`,
and there is no account, credential or order code anywhere in this domain. Sports betting
with real stakes is legally and practically a different project from anything in this repo.
