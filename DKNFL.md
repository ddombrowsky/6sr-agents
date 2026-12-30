# DKNFL — DraftKings NFL Classic lineups

`DOMAIN=dknfl` (`master_agent/domain_dknfl.py`, seed genome `template_repo_dknfl/`).

An evolving population of lineup builders for DraftKings NFL **Classic** (salary-cap)
contests. Every strategy builds one lineup for every Classic slate. You read the best
strategies' lineups, enter them by hand in the DraftKings app, and after the contest
you drop its standings file in. Every strategy's lineup, entered or not, is then ranked
against the real field. Nothing is entered automatically, and no money or credentials
are involved.

## The weekly loop (operator)

```
./create.sh dknfl && docker start $(cat .containername)      # once
docker exec -it $(cat .containername) /opt/once.sh           # a cycle; none run by themselves

docker exec $(cat .containername) /opt/picks.sh --slates      # what's on, free contests
docker exec $(cat .containername) /opt/picks.sh               # top-3 lineups, next slate
docker exec $(cat .containername) /opt/picks.sh --dg 156932 --top 2 --csv
docker exec $(cat .containername) /opt/picks.sh --results     # how the last slate scored
```

1. **Picks.** Strategies build when a slate's *build window* opens, sixteen hours before
   lock (9pm ET the evening before a 1pm lock). From then on `/opt/picks.sh` lists the lineups of the
   best-scoring strategies, ranked by the same score monitor culls on. `--csv` prints
   DraftKings' bulk-upload format: header `QB,RB,RB,WR,WR,WR,TE,FLEX,DST`, one row of
   player IDs per lineup, for the desktop site's "Upload Lineups".
   **Rebuilding.** If injury news breaks after the evening-before build, run
   `docker exec $(cat .containername) /opt/picks.sh --rebuild <dg>`. Every strategy
   rebuilds that slate on its next tick (within ten minutes) from the latest salaries
   and statuses, and only the rebuilt lineup is scored, so re-enter or late-swap to it.
   A rebuild changes a lineup only if the news changed (each strategy's noise is fixed
   per slate). Refused before the window opens and within 25 minutes of lock.
2. **Enter by hand.** Use the app or the website. Free contests show up in `--slates`
   (e.g. the $2K T-Mobile Thanksgiving contest, 2 entries per user, so enter the top
   two).
3. **After the contest**, download its standings CSV from the contest page (desktop
   site, "Export Lineups to CSV" in the standings) and put it in the volume:
   ```
   docker cp contest-standings-197950734.csv $(cat .containername):/opt/dknfl/standings/
   ```
   (`v/dknfl/standings/` on the host, which is root-owned). Within 15 minutes
   `dknfl_settle` matches it to its slate by the players it names and re-ranks every
   strategy's lineup on that slate against the real field. It also replaces computed
   points with DraftKings' own, and refits the field model used on the slates you
   didn't enter. Drop as many contests per slate as you have, all at once or days
   apart: a slate's field is the union of every file dropped for it (each later file
   adds its entries and re-settles the slate), and re-dropping a file under the same
   name replaces only that file's entries.

You can skip step 3 and the loop still runs, scored against the modeled field. The
standings file is what turns "probably good" into "beat 92% of 8,262 real entries".

**Withdrawn slates.** DraftKings sometimes replaces a draft group with a corrected one
(2026-11-25: Sunday Afternoon Only 157069 → 157535, same games and salaries, two
late-added WRs, new player IDs). When a saved slate disappears from the lobby before it
locks, `dknfl_book` marks it withdrawn: no lineups are built on it, nothing on it is
scored, and standings never match it. `--slates` still lists it, as WITHDRAWN. If the
lobby lists it again, the next snapshot restores it.

## What's reachable, and what isn't (measured 2026-11-24)

| Source | Gives | Notes |
|---|---|---|
| `www.draftkings.com/lobby/getcontests?sport=NFL` | contests + `DraftGroups` (slates) | no login. Classic = GameTypeId 1 |
| `www.draftkings.com/lineup/getavailableplayerscsv?contestTypeId=21&draftGroupId=<dg>` | salaries, positions, games, DK avg pts, injury status | **blank after lock**, so `dknfl_book` snapshots every slate until it locks |
| `api.draftkings.com` | — | 403 |
| contest standings / game center | — | 401 / login redirect; only an entrant can download standings |
| ESPN scoreboard + summary | schedule, DraftKings' own spread/total, box scores | actual DK points are **computed** from box scores |
| RotoGuru `fyday.pl?game=dk` | DK salary **and** DK points per player per week | 2014–2021 only, so it's the replay set, not current form |

The "Draft Time Matchups" (Miller Lite) game in the mobile app does not appear in the
lobby feed under any NFL game type, so it is out of scope.

## Scoring

A slate is scored when all its games are final (`dknfl_settle`, every 15 min). A lineup's
**percentile** is:

* **field**: the fraction of real entries it beat, when a standings file was supplied;
* **model**: otherwise `Φ((points/optimal − μ) / σ)`, where *optimal* is the slate's
  hindsight-best legal lineup. (μ, σ) start at (0.55, 0.10), meaning a typical GPP entry
  scores 55% of optimal and the winner about 85–90%, and are refit from every standings
  file.

Within one slate both rank lineups identically. Score is
`1000 + 1000 × (shrunk mean percentile − 0.5)`. The mean is recency-weighted (28-day
half-life) and shrunk toward 0.5 with a 2-slate prior. 0.5 is a typical entry: the null.

### Computed points are close, not exact

Checked against DraftKings' own season averages on the Thanksgiving and Sunday pools
(200+ players), every relevant player matched by name and team, with a mean absolute
difference of about 0.25 points per game. What's approximated:
* two-point conversions are parsed from ESPN's scoring-play text;
* blocked kicks are not counted;
* DST points allowed is the opponent's score minus 7 per touchdown scored by the
  opponent's defense or special teams.

A standings file replaces all of this with DraftKings' own numbers.

## Replay (domain.py criterion 2)

`dknfl_backtest.py` replays `decide()` over 30 real weeks: RotoGuru 2020–2021, weeks
3–17, using DraftKings' own salaries and points, with no lookahead. A player's `recent`
history only contains earlier weeks. The metric is fraction of each week's
hindsight-optimal. The **null is chalk**: the optimal lineup by season-average points,
with no stacking and no upside. The template replays at 43.0% of optimal vs chalk's
42.7%, so it's a starting point, not an edge.

Limits: replay weeks are whole Thursday–Monday pools and have **no Vegas lines, injury
statuses or kickoff times**. Logic that depends on those runs on its fallback path in
the replay. Results are cached by a hash of the strategy's code and config.

## The genome

`decide(slate, record, state, config) -> [9 player ids] | None`. See
`template_repo_dknfl/main.py` for the full shape. The template:
* projects each player as `w_avg·avg + (1−w_avg)·mean(last recent_n)`;
* scales that by `(team implied total / 22.5) ^ vegas_weight` (the opponent's total,
  inverted, for a DST);
* adds `upside × σ(recent)`, scales by `q_penalty` if questionable, adds seeded noise;
* optimizes with `qb_stack`, `bringback`, `max_per_team`, `min_salary` and
  `avoid_dst_vs_offense`.

Bounds are in `domain_dknfl.KNOBS`. `inject_experiments` moves one structural knob, and
`tweak_config` jitters.

`dknfl_lineup.optimize()` is an exact integer program (`scipy.optimize.milp`, under a
second for a 470-player pool). Without scipy it falls back to a randomized local search
that always returns a legal lineup but isn't guaranteed optimal. `validate()` is the
rule the ledger enforces.

## Cadence

There are two or three Classic slates a week (Thursday, Sunday main, the all-week
Wed–Mon). Each is scored the night its last game ends.
* `RANK_GRACE_S` = 8 days: a newcomer always sees a full week of slates before rank can
  cull it.
* `IDLE_GRACE_S` = 5 days: covers the longest gap between build windows.
* No `PACING`: the image's 8h monitor and 12h emperor cadence is fine for a weekly sport.

Domain.py criterion 5 (enough independent bets per hour) is failed by construction, as
it is by any weekly sport. The replay is what judges a revision in the meantime.

## Files

| File | Role |
|---|---|
| `tools/dknfl_data.py` | read layer: lobby, salary CSV, ESPN schedule/lines/box scores, DK scoring rules, RotoGuru |
| `tools/dknfl_book.py` | daemon: snapshots slates every 10 min; the ledger (`submit_lineup`, one per slate, build window, `validate`); percentile + score math |
| `tools/dknfl_settle.py` | daemon: results per slate, hindsight optimal, standings ingestion, field-model refit, season form log |
| `tools/dknfl_lineup.py` | legality + optimizer |
| `tools/dknfl_backtest.py` | replay |
| `master_agent/domain_dknfl.py` | the contract |
| `master_agent/dknfl_picks.py`, `scripts/picks.sh` | the operator report |

Runtime data lives in `/opt/dknfl/` (`slates/`, `results/`, `history/`, `standings/`,
`cache/`, `calibration.json`), outside every watched repo. Ledgers are
`/opt/trades/<name>.log`, and daemon logs are `/opt/trades/dknfl_{book,settle}.log`.

## Open directions

* **Ownership.** Standings files carry `%Drafted` (kept as `results[dg].ownership`).
  Once a few have accumulated, projected ownership is the classic GPP lever: being
  right where the field is wrong. Nothing reads it yet.
* **Lines in the replay.** ESPN's historical scoreboards may carry 2020–2021 totals and
  spreads; attaching them would let the replay exercise Vegas-based logic.
* **Multiple lineups per strategy.** Today it's one per slate, and the population
  supplies the diversity. Contests that allow 2+ entries would reward a strategy that
  builds a correlated pair.
