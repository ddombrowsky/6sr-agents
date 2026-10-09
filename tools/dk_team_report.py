#!/usr/bin/env python3
"""Which teams does DraftKings misprice, and at what price? Measured directly.

The domain's hypothesis is that the book prices some TEAMS persistently wrong -- e.g.
"the Giants win more often than their price says whenever they are +125 or shorter".
The evolutionary loop is a poor instrument for finding that on its own: it only learns
about a team when some strategy happens to hold an opinion about it, each strategy's
score mixes every team it bets, and the population's record is a few hundred games. This
module answers the question the other way round: take EVERY finished game DraftKings
priced, and for every team and every price band compare how often the team actually won
against the book's own devigged probability.

Its findings are also the seed bank for the genome: domain_draftkings.seed_config and
inject_experiments draw team_bias entries from FINDINGS_PATH instead of rolling a random
team and a random number. Evolution then refines a measured lead rather than searching
the whole league blind.

WHERE THE DATA COMES FROM, AND HOW FAR BACK IT GOES
===================================================
Same source as dk_backtest.py: the scoreboard for which games were played and who won,
and the core API for DraftKings' open and close moneyline (the scoreboard drops odds once
a game starts). ESPN only carries DraftKings (provider 100) from about DK_EPOCH on --
before that it published ESPN BET's lines, measured 2026-10-01: none of 2024-25 MLB, NFL
or NBA has a DraftKings entry, and 2025-12-01 onward does. So the history is the 2025-26
NBA season, NFL from December 2025, and MLB 2026.

It is crawled into its own append-only file rather than through dk_odds' shared cache:
that cache is one JSON file rewritten on every write and trimmed to two weeks, which is
right for a tick loop and wrong for thousands of permanent rows.

THE PRICE IS THE OPEN, AS IN THE BACKTEST
=========================================
A strategy strikes a morning board, which is much nearer the opening number than the
close. Measuring against the close would ask "did the market's final word miss?", which
no strategy here can ever bet. --price close is there for comparison only.

READING THE NUMBERS -- AND WHY MOST OF THEM ARE NOISE
=====================================================
  resid   (wins - expected wins) / games: how far the book's probability was off, in
          probability points. This is what a team_bias value means.
  shrunk  resid with SHRINK_K phantom games at zero added, so 3-for-3 does not outrank
          60 games of steady evidence. This is the number findings are ranked by.
  roi     real return per dollar backing that team under that rule, vig included. A
          rule worth BETTING needs roi > 0; a rule that only has resid > 0 beats a random
          bettor (the domain's null) but still loses to the book.
  z       (wins - expected) / sqrt(sum p(1-p)).

Every team gets the best of ~25 candidate rules, so the best rule's z is inflated by
construction -- with 100+ teams, a handful of |z| > 2.5 appear from pure luck. The
honest check is the HOLDOUT column: the rule is re-chosen using only the first two-thirds
of that team's games, then scored on the last third it never saw. A real mispricing keeps
its sign out of sample; noise keeps it about half the time. The table is sorted by |z|
and hides failed holdouts by default (--all shows them); the footer counts how many of
all findings held, against that coin-flip rate.

CLI:
    python3 /opt/tools/dk_team_report.py [--update] [--league MLB] [--team NFL:NYG]
                                         [--price open|close] [--min-n N] [--top N]
                                         [--all]
"""
import argparse
import datetime
import fcntl
import json
import math
import os
import sys
import time
from pathlib import Path

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import dk_odds

TRADES_DIR = Path('/opt/trades')
HISTORY_PATH = TRADES_DIR / '.dk_team_history.jsonl'   # one finished, priced game per row
CRAWL_PATH = TRADES_DIR / '.dk_team_crawl.json'        # which (league, date) are done
FINDINGS_PATH = TRADES_DIR / '.dk_team_findings.json'  # what seed_config draws from
LOCK_PATH = TRADES_DIR / '.dk_team_report.lock'

DK_EPOCH = '20251201'   # first date ESPN carries DraftKings' line; see the docstring
SETTLE_LAG_DAYS = 2     # only crawl days this old: every game on them is final
SHRINK_K = 15.0         # phantom games at zero; matches domain_draftkings.CONFIDENCE_PRIOR_N
MIN_N = 10              # fewer games than this under a rule and it is not reported
HOLDOUT_FRACTION = 1.0 / 3.0

# Candidate price cutoffs, in the team's own American odds. A rule is "ml <= C" or
# "ml >= C" for one of these, or every price. Negative is a favorite, positive a dog, and
# American odds order the same way probability does (-200 < -110 < +125), with nothing
# between -100 and +100 -- so a plain numeric comparison is a price comparison.
CUTOFFS = (-250, -200, -175, -150, -130, -115, 100, 115, 125, 140, 160, 200, 250)

# Display bands for --team. Same ordering rule.
BANDS = ((None, -200), (-199, -150), (-149, -115), (-114, 114), (115, 150), (151, 200),
         (201, None))


# --------------------------------------------------------------------------------------
# The crawl.
# --------------------------------------------------------------------------------------

def _core_odds(league, event_id):
    """DraftKings' open and close moneyline from the core API, uncached. None if ESPN
    has no DraftKings entry for the game. Same parse as dk_odds.closing_odds."""
    sport, lg = dk_odds.LEAGUES[league]
    url = (f'{dk_odds._CORE}/{sport}/leagues/{lg}/events/{event_id}'
           f'/competitions/{event_id}/odds')
    data = dk_odds._get(url)
    for item in data.get('items') or []:
        if str((item.get('provider') or {}).get('id')) != dk_odds.DK_PROVIDER_ID:
            continue
        home, away = item.get('homeTeamOdds') or {}, item.get('awayTeamOdds') or {}

        def opening(side):
            return dk_odds._american(((side.get('open') or {}).get('moneyLine') or {})
                                     .get('american'))
        return {'close_home_ml': dk_odds._moneyline(item, 'home'),
                'close_away_ml': dk_odds._moneyline(item, 'away'),
                'open_home_ml': opening(home), 'open_away_ml': opening(away),
                'spread': item.get('spread'), 'total': item.get('overUnder')}
    return None


def _crawl_day(league, date):
    """[row, ...] for every finished game DraftKings priced on one board. Raises on a
    network failure so the caller does not mark the day done."""
    sport, lg = dk_odds.LEAGUES[league]
    board = dk_odds._get(f'{dk_odds._SITE}/{sport}/{lg}/scoreboard', {'dates': date})
    rows = []
    for event in board.get('events') or []:
        game = dk_odds._normalize_game(league, event, None)
        if not game or not game['completed']:
            continue            # postponed or cancelled: no result to measure
        odds = _core_odds(league, game['event_id'])
        if not odds:
            continue
        winner = ('home' if game['home_winner'] else
                  'away' if game['away_winner'] else 'push')
        rows.append({'event_id': game['event_id'], 'league': league, 'date': date,
                     'start_ts': game['start_ts'], 'home': game['home'],
                     'away': game['away'], 'home_score': game['home_score'],
                     'away_score': game['away_score'], 'winner': winner, **odds})
    return rows


def _dates_to_crawl():
    start = datetime.datetime.strptime(DK_EPOCH, '%Y%m%d').date()
    end = (datetime.datetime.now(datetime.timezone.utc).date()
           - datetime.timedelta(days=SETTLE_LAG_DAYS))
    out = []
    while start <= end:
        out.append(start.strftime('%Y%m%d'))
        start += datetime.timedelta(days=1)
    return out


def update(verbose=True):
    """Crawl every (league, date) since DK_EPOCH not already stored. Returns the number of
    games added. Holds an exclusive lock, so a second concurrent update (the domain's
    daily refresh and a person at the CLI) waits out the first instead of doubling the
    requests. The first run is ~1000 board requests plus one per game -- tens of minutes;
    every run after that fetches only the days since."""
    TRADES_DIR.mkdir(parents=True, exist_ok=True)
    with open(LOCK_PATH, 'w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            done = set(json.loads(CRAWL_PATH.read_text()).get('done', []))
        except Exception:
            done = set()
        todo = [(lg, d) for d in _dates_to_crawl() for lg in dk_odds.LEAGUES
                if f'{lg}:{d}' not in done]
        added = 0
        for i, (league, date) in enumerate(todo, 1):
            try:
                rows = _crawl_day(league, date)
            except Exception as e:
                print(f'[dk_team_report] {league} {date}: {e}', flush=True)
                continue        # not marked done; the next update retries it
            if rows:
                with open(HISTORY_PATH, 'a') as f:
                    for row in rows:
                        f.write(json.dumps(row) + '\n')
            added += len(rows)
            done.add(f'{league}:{date}')
            # Persist progress every day crawled so an interrupted first run resumes.
            tmp = CRAWL_PATH.with_suffix('.tmp')
            tmp.write_text(json.dumps({'done': sorted(done), 'updated_at': time.time()}))
            os.replace(tmp, CRAWL_PATH)
            if verbose and (rows or i % 50 == 0):
                print(f'  {i}/{len(todo)} {league} {date}: {len(rows)} games '
                      f'({added} added so far)', flush=True)
        # Touch even when there was nothing to do, so the domain's freshness check sees a
        # completed update today.
        try:
            data = json.loads(CRAWL_PATH.read_text())
        except Exception:
            data = {'done': sorted(done)}
        data['updated_at'] = time.time()
        CRAWL_PATH.write_text(json.dumps(data))
    return added


def updated_at():
    try:
        return float(json.loads(CRAWL_PATH.read_text()).get('updated_at') or 0)
    except Exception:
        return 0.0


def load_history():
    """Every stored game, de-duplicated by event_id (an interrupted day is re-crawled and
    re-appended), oldest first."""
    games = {}
    try:
        with open(HISTORY_PATH) as f:
            for line in f:
                try:
                    row = json.loads(line)
                except Exception:
                    continue
                games[row['event_id']] = row
    except FileNotFoundError:
        return []
    return sorted(games.values(), key=lambda r: (r.get('start_ts') or 0, r['event_id']))


# --------------------------------------------------------------------------------------
# The measurement.
# --------------------------------------------------------------------------------------

def observations(games, price='open'):
    """{'LEAGUE:TEAM': [obs, ...]} oldest first, one obs per team per game: the team's own
    moneyline, the book's devigged probability for it, and whether it won. Pushes are
    dropped -- the two-outcome devig has no probability for them (dk_book.bet_pnl's rule).
    """
    other = 'close' if price == 'open' else 'open'
    out = {}
    for g in games:
        if g.get('winner') not in ('home', 'away'):
            continue
        home_ml, away_ml = g.get(f'{price}_home_ml'), g.get(f'{price}_away_ml')
        if home_ml is None or away_ml is None:
            home_ml, away_ml = g.get(f'{other}_home_ml'), g.get(f'{other}_away_ml')
        p_home, p_away = dk_odds.devig(home_ml, away_ml)
        if p_home is None:
            continue
        for side, ml, p in (('home', home_ml, p_home), ('away', away_ml, p_away)):
            profit = dk_odds.profit_on_win(ml, 1.0)
            won = g['winner'] == side
            out.setdefault(f"{g['league']}:{g[side]}", []).append({
                'ml': ml, 'p': p, 'won': won, 'ts': g.get('start_ts') or 0,
                'roi': profit if won else -1.0,
            })
    return out


def _stats(obs):
    n = len(obs)
    if not n:
        return None
    wins = sum(o['won'] for o in obs)
    exp = sum(o['p'] for o in obs)
    var = sum(o['p'] * (1 - o['p']) for o in obs)
    return {'n': n, 'wins': wins, 'exp_wins': exp,
            'resid': (wins - exp) / n,
            'shrunk': (wins - exp) / (n + SHRINK_K),
            'roi': sum(o['roi'] for o in obs) / n,
            'z': (wins - exp) / math.sqrt(var) if var > 0 else 0.0}


def _rules():
    yield None, None
    for c in CUTOFFS:
        yield None, c       # ml <= c
        yield c, None       # ml >= c


def _matches(ml, min_ml, max_ml):
    return (min_ml is None or ml >= min_ml) and (max_ml is None or ml <= max_ml)


def rule_text(min_ml, max_ml):
    def fmt(v):
        return f'{v:+d}'
    if min_ml is None and max_ml is None:
        return 'any price'
    if min_ml is None:
        return f'at {fmt(max_ml)} or shorter'
    if max_ml is None:
        return f'at {fmt(min_ml)} or longer'
    return f'{fmt(min_ml)}..{fmt(max_ml)}'


def best_rule(obs, min_n=MIN_N):
    """(min_ml, max_ml, stats) for the rule with the largest |shrunk| residual, or None."""
    best = None
    for min_ml, max_ml in _rules():
        s = _stats([o for o in obs if _matches(o['ml'], min_ml, max_ml)])
        if not s or s['n'] < min_n:
            continue
        if best is None or abs(s['shrunk']) > abs(best[2]['shrunk']):
            best = (min_ml, max_ml, s)
    return best


def holdout(obs, min_n=MIN_N):
    """Choose the rule on the first 2/3 of `obs`, score it on the last 1/3. The
    out-of-sample residual and game count, or None if either part is too thin."""
    cut = int(len(obs) * (1 - HOLDOUT_FRACTION))
    train, test = obs[:cut], obs[cut:]
    chosen = best_rule(train, max(5, int(min_n * (1 - HOLDOUT_FRACTION))))
    if not chosen:
        return None
    min_ml, max_ml, train_stats = chosen
    s = _stats([o for o in test if _matches(o['ml'], min_ml, max_ml)])
    if not s or s['n'] < 3:
        return None
    return {'rule': [min_ml, max_ml], 'train_resid': train_stats['resid'],
            'n': s['n'], 'resid': s['resid'],
            'held': (s['resid'] > 0) == (train_stats['resid'] > 0)}


def findings(games, price='open', min_n=MIN_N, league=None):
    """One entry per team with a reportable rule, strongest |shrunk| first."""
    out = []
    for team, obs in observations(games, price).items():
        if league and not team.startswith(f'{league}:'):
            continue
        chosen = best_rule(obs, min_n)
        if not chosen:
            continue
        min_ml, max_ml, s = chosen
        out.append({'team': team, 'min_ml': min_ml, 'max_ml': max_ml,
                    'rule': rule_text(min_ml, max_ml), 'games': len(obs), **s,
                    'holdout': holdout(obs, min_n)})
    out.sort(key=lambda f: -abs(f['shrunk']))
    return out


def write_findings(found, price):
    tmp = FINDINGS_PATH.with_suffix('.tmp')
    tmp.write_text(json.dumps({'built_at': time.time(), 'price': price,
                               'shrink_k': SHRINK_K, 'findings': found}))
    os.replace(tmp, FINDINGS_PATH)


def load_findings():
    """The last written findings list, or [] -- the domain's seed bank. Never raises."""
    try:
        return json.loads(FINDINGS_PATH.read_text()).get('findings') or []
    except Exception:
        return []


# --------------------------------------------------------------------------------------
# Printing.
# --------------------------------------------------------------------------------------

def _row(f):
    h = f.get('holdout')
    held = ('     -' if not h else
            f"{h['resid'] * 100:+5.1f}{'✓' if h['held'] else '✗'} n={h['n']}")
    side = 'back' if f['resid'] > 0 else 'fade'
    return (f"  {f['team']:9s} {side} {f['rule']:22s} {f['n']:4d} "
            f"{f['wins']:4d} {f['exp_wins']:6.1f} {f['resid'] * 100:+6.1f} "
            f"{f['shrunk'] * 100:+6.1f} {f['roi'] * 100:+6.1f}% {f['z']:+5.1f}  {held}")


HEADER = ('  team      bet  rule                      n wins    exp  resid shrunk'
          '     roi     z  holdout')


def print_report(found, games, price, top, show_all=False):
    """The ranked table. Sorted by |z| -- how unlikely the result is if the book were
    right -- rather than by |shrunk|, which is effect size and lets a 13-game rule outrank
    a 60-game one. Rows whose holdout failed are hidden unless `show_all`; rows with too
    few games for a holdout ('-') are kept. The footer's held/checked rate is over ALL
    findings, before hiding, because that rate is the whole noise check."""
    leagues = {}
    for g in games:
        leagues[g['league']] = leagues.get(g['league'], 0) + 1
    first = min((g['date'] for g in games), default='-')
    last = max((g['date'] for g in games), default='-')
    print(f'{len(games)} DraftKings-priced games {first}..{last} '
          f'({", ".join(f"{k} {v}" for k, v in sorted(leagues.items()))}), '
          f'priced at the {price}. Units: resid/shrunk in probability points.')
    rows = sorted(found, key=lambda f: -abs(f['z']))
    if not show_all:
        rows = [f for f in rows if (f.get('holdout') or {}).get('held') is not False]
    print(HEADER)
    for f in rows[:top]:
        print(_row(f))
    checked = [f for f in found if f.get('holdout')]
    held = sum(f['holdout']['held'] for f in checked)
    if checked:
        hidden = '' if show_all else (f' The {len(checked) - held} that failed are hidden '
                                      f'(--all shows them).')
        print(f'\nSorted by |z|. Holdout: {held}/{len(checked)} findings kept their sign on '
              f'games the rule was not chosen from; noise alone keeps it about half the '
              f'time (~{len(checked) / 2:.0f}), so well above that is evidence and near it '
              f'is not.{hidden}')
    print('back = the book underrates them under that rule; fade = it overrates them '
          '(bet the opponent). Only roi > 0 beats the vig.')


def print_team(team, games, price, min_n):
    obs = observations(games, price).get(team)
    if not obs:
        print(f'no games for {team} (keys look like NFL:NYG)')
        return
    s = _stats(obs)
    print(f'{team}: {s["n"]} games, won {s["wins"]} vs {s["exp_wins"]:.1f} the book '
          f'expected (resid {s["resid"] * 100:+.1f}, roi {s["roi"] * 100:+.1f}%, '
          f'z {s["z"]:+.1f}), priced at the {price}')
    print('\n  by price band          n wins    exp  resid     roi')
    for lo, hi in BANDS:
        b = _stats([o for o in obs if _matches(o['ml'], lo, hi)])
        if b:
            print(f'  {rule_text(lo, hi):20s} {b["n"]:4d} {b["wins"]:4d} '
                  f'{b["exp_wins"]:6.1f} {b["resid"] * 100:+6.1f} {b["roi"] * 100:+6.1f}%')
    print('\n  every rule with n >= %d, strongest first' % min_n)
    ranked = []
    for lo, hi in _rules():
        r = _stats([o for o in obs if _matches(o['ml'], lo, hi)])
        if r and r['n'] >= min_n:
            ranked.append((rule_text(lo, hi), r))
    for text, r in sorted(ranked, key=lambda x: -abs(x[1]['shrunk']))[:12]:
        print(f'  {text:22s} {r["n"]:4d} {r["wins"]:4d} {r["exp_wins"]:6.1f} '
              f'{r["resid"] * 100:+6.1f} shrunk {r["shrunk"] * 100:+5.1f} '
              f'roi {r["roi"] * 100:+6.1f}% z {r["z"]:+.1f}')
    h = holdout(obs, min_n)
    if h:
        print(f'\n  holdout: rule {rule_text(*h["rule"])} chosen on the first 2/3 '
              f'(resid {h["train_resid"] * 100:+.1f}) scored {h["resid"] * 100:+.1f} '
              f'on the last {h["n"]} games -> {"held" if h["held"] else "did not hold"}')


def main(argv=None):
    ap = argparse.ArgumentParser(
        description='Which teams DraftKings misprices, by price band (see module doc).')
    ap.add_argument('--update', action='store_true',
                    help='fetch finished days not yet stored before reporting '
                         '(the first run takes tens of minutes)')
    ap.add_argument('--quiet', action='store_true',
                    help='with --update: no report, just refresh history and findings')
    ap.add_argument('--league', choices=sorted(dk_odds.LEAGUES))
    ap.add_argument('--team', help="one team in detail, e.g. NFL:NYG")
    ap.add_argument('--price', choices=('open', 'close'), default='open')
    ap.add_argument('--min-n', type=int, default=MIN_N)
    ap.add_argument('--top', type=int, default=25)
    ap.add_argument('--all', action='store_true',
                    help='also show findings whose holdout failed')
    args = ap.parse_args(argv)

    if args.update:
        added = update(verbose=not args.quiet)
        print(f'history updated: {added} games added', flush=True)
    games = load_history()
    if not games:
        print(f'no history at {HISTORY_PATH} -- run with --update first')
        return 1
    if args.team:
        team = args.team.upper()
        if ':' not in team:
            matches = sorted({f"{g['league']}:{g[s]}" for g in games for s in ('home', 'away')
                              if g[s] == team})
            if len(matches) != 1:
                print(f'{team} is ambiguous or unknown: {matches or "no match"} '
                      f'-- use LEAGUE:TEAM')
                return 1
            team = matches[0]
        print_team(team, games, args.price, args.min_n)
        return 0
    found = findings(games, args.price, args.min_n, args.league)
    # The seed bank is always the full, default-priced view, whatever this run displays.
    if not args.league and args.price == 'open' and args.min_n == MIN_N:
        write_findings(found, args.price)
    elif args.update:
        write_findings(findings(games), 'open')
    if not args.quiet:
        print_report(found, games, args.price, args.top, args.all)
    return 0


if __name__ == '__main__':
    sys.exit(main())
