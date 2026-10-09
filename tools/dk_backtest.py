#!/usr/bin/env python3
"""Replay a DraftKings strategy against a fixed set of already-played slates.

The domain_draftkings analogue of kalshi_backtest.py, and the reason domain.py's contract
demands one (criterion 2): without a cheap offline replay, the only way to evaluate a
revision is to let it bet a real morning board and wait until the games are played, so
every gate in the loop would be testing that the code parses rather than that it picks.

THIS DOMAIN GETS A REAL REPLAY SET ONLY BECAUSE ESPN KEEPS THE PRICE
====================================================================
A settled game's odds vanish from the scoreboard the moment it starts, so a past board
read the obvious way has outcomes and no prices -- which would be a set with nothing to
bet into. dk_odds.closing_odds() reads the core API, which keeps DraftKings' open and
close moneyline permanently; see dk_odds.py's module docstring. That single fact is what
makes this file possible, and it is worth knowing before anyone "simplifies" the set
builder back onto the scoreboard alone.

FIXED SET, BUT NOT SEEDED -- kalshi_backtest.py's caveat, same shape
====================================================================
There is no generative model of a real MLB slate, only the real leagues' own history. So
the set here is built by crawling actual played days backwards from yesterday and caching
the result with a TTL: "fixed" means "the same set for a day at a time, so two backtests
run minutes apart are comparable," not "the same set forever."

THE AS-OF PRICE IS THE OPENING LINE, NOT THE CLOSE
==================================================
Each example prices the game at DraftKings' OPEN, falling back to the close only where
ESPN has no opening line. This is not a detail: the live domain bets a MORNING board
(dk_book.BET_HOUR_ET, 8:30 Eastern), which is far closer to the opening number than to
the price the game closes at hours later
after the market has absorbed lineups, weather and money. Replaying against the close
would systematically flatter any strategy, because the closing line is the better
forecast -- the replay would be scoring picks against a price no strategy in this domain
can ever get.

CHRONOLOGICAL, AND THE RECORD LAGS BY A DAY
===========================================
Examples are replayed oldest-first and decide() is handed the per-team record built from
EARLIER days only. A real strategy strikes its whole slate in the morning, before any of that
day's games have been played, so letting it see same-day outcomes would hand it
information the live path cannot have -- and this domain's whole premise is a strategy
learning which teams the book underprices, which is exactly the signal that leaks.

IMPORTABILITY, same rule as kalshi_backtest.py
==============================================
A candidate main.py is only replayed if its module top level is nothing but imports,
assignments, defs, the docstring and an `if __name__` guard, and it defines a top-level
`decide(game, record, state, config) -> 'home' | 'away' | None`. Importing a module runs
its top level, and the live template's top level runs a tick loop forever. Independently
implemented rather than imported from kalshi_backtest.py, so this module carries no
cross-domain dependency -- the same reasoning that file's own docstring gives.

CLI:
    python3 /opt/tools/dk_backtest.py /opt/strategies/<name> [--rebuild]
"""
import ast
import datetime
import importlib.util
import json
import os
import sys
import time

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import dk_book
import dk_odds

BACKTEST_SET_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 '.dk_backtest_set.json')
SET_TTL = 24 * 3600
N_GAMES = 500           # stop crawling once the set is this big
MAX_DAYS = 45           # ...or once it has walked back this far, whichever comes first
BACKTEST_LEAGUES = ('MLB', 'NFL', 'NBA')

_TOP_LEVEL_RULE = ('the module top level may only contain imports, assignments, defs, '
                   "the docstring and an `if __name__` guard")


def _source_of(main_py):
    """main.py's text, whether given as a path, a Path, or the source itself."""
    if hasattr(main_py, 'read_text'):
        return main_py.read_text()
    if isinstance(main_py, str) and not os.path.exists(main_py):
        return main_py
    return open(main_py).read()


def _describe(node):
    """One short line naming a top-level statement, for the rejection reason."""
    try:
        text = ast.unparse(node).splitlines()[0]
    except Exception:
        text = ''
    if len(text) > 60:
        text = text[:57] + '...'
    return f'{type(node).__name__} at line {getattr(node, "lineno", "?")}' + (
        f': {text}' if text else '')


def importability_report(main_py):
    """(ok, reason) for whether this can import decide() from `main_py`. Accepts a path,
    a Path, or the source text itself."""
    try:
        tree = ast.parse(_source_of(main_py))
    except SyntaxError as e:
        return False, f'main.py has a syntax error: {e.msg} (line {e.lineno})'
    except Exception as e:
        return False, f'main.py could not be read: {e}'

    has_decide = False
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == 'decide':
                has_decide = True
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.ClassDef, ast.Assign,
                             ast.AnnAssign, ast.Pass)):
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue    # docstring
        if isinstance(node, ast.If):
            test = node.test
            if (isinstance(test, ast.Compare)
                    and isinstance(test.left, ast.Name) and test.left.id == '__name__'):
                continue    # __main__ guard, not executed on import
        return False, f'top-level {_describe(node)} -- {_TOP_LEVEL_RULE}'
    if not has_decide:
        return False, 'no top-level decide() function'
    return True, 'decide() is importable'


def _is_importable(main_py):
    return importability_report(main_py)[0]


def _team_adjustment(team_bias, key, ml):
    """template_repo_draftkings/main.py::team_adjustment, kept in step with it for the
    same reason as _default_decide below: a number at every price, or {'bias', 'min_ml',
    'max_ml'} only inside the bounds."""
    entry = team_bias.get(key)
    if entry is None:
        return 0.0
    if isinstance(entry, dict):
        low, high = entry.get('min_ml'), entry.get('max_ml')
        if low is not None or high is not None:
            if ml is None:
                return 0.0
            if low is not None and float(ml) < float(low):
                return 0.0
            if high is not None and float(ml) > float(high):
                return 0.0
        entry = entry.get('bias', 0.0)
    return float(entry)


def _default_decide(config):
    """The template's own rule, used when main.py cannot be imported at all. Kept in step
    with template_repo_draftkings/main.py::decide -- if that rule changes, this changes,
    or a backtest-blind candidate is silently scored against a different strategy."""
    threshold = float(config.get('edge_threshold', 0.03))
    home_bias = float(config.get('home_bias', 0.0))
    dog_bias = float(config.get('underdog_bias', 0.0))
    team_bias = config.get('team_bias') or {}

    def decide(game, record, state, cfg):
        best_side, best_edge = None, threshold
        for side in ('home', 'away'):
            fair = game.get(f'{side}_prob')
            if fair is None:
                continue
            belief = fair
            belief += home_bias if side == 'home' else -home_bias
            if fair < 0.5:
                belief += dog_bias
            other = 'away' if side == 'home' else 'home'
            league = game.get('league')
            try:
                belief += _team_adjustment(team_bias, f"{league}:{game.get(side)}",
                                           game.get(f'{side}_ml'))
                belief -= _team_adjustment(team_bias, f"{league}:{game.get(other)}",
                                           game.get(f'{other}_ml'))
            except (TypeError, ValueError):
                pass
            edge = belief - fair
            if edge >= best_edge:
                best_side, best_edge = side, edge
        return best_side

    return decide


def _load_decide(strategy_dir, config):
    main_py = os.path.join(strategy_dir, 'main.py')
    if not os.path.exists(main_py) or not _is_importable(main_py):
        return _default_decide(config), 'config-thresholds'
    try:
        spec = importlib.util.spec_from_file_location(
            f'_dkbt_{os.path.basename(strategy_dir)}', main_py)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.decide, 'main.py:decide'
    except Exception as e:
        print(f'[dk_backtest] could not import decide from {main_py}: {e}')
        return _default_decide(config), 'config-thresholds'


def _dates(max_days=MAX_DAYS):
    """'YYYYMMDD' for each of the last `max_days` complete days, most recent first.
    Today is excluded -- its games have not all been played."""
    today = datetime.datetime.now(datetime.timezone.utc).date()
    return [(today - datetime.timedelta(days=n)).strftime('%Y%m%d')
            for n in range(1, max_days + 1)]


def build_backtest_set(force=False):
    """[{'date', 'league', 'game'}, ...] oldest-first, cached to BACKTEST_SET_PATH for
    SET_TTL.

    Rebuilds by crawling real played slates on a cache miss or when `force`. Never raises:
    a failed crawl yields whatever was already cached, or []. This is the expensive call
    in the domain (one core-API request per game) and is only ever made while the cache is
    cold, never on a strategy's tick loop.
    """
    if not force and os.path.exists(BACKTEST_SET_PATH):
        try:
            with open(BACKTEST_SET_PATH) as f:
                data = json.load(f)
            if time.time() - data.get('built_at', 0) < SET_TTL and data.get('examples'):
                return data['examples']
        except Exception:
            pass
    examples = []
    for date in _dates():
        for league in BACKTEST_LEAGUES:
            try:
                games = dk_odds.resolved_slate(league, date)
            except Exception as e:
                print(f'[dk_backtest] {league} {date}: {e}')
                continue
            for game in games:
                if game.get('winner') is None:
                    continue
                examples.append({'date': date, 'league': league, 'game': game})
        if len(examples) >= N_GAMES:
            break
    # Crawled newest-first; the replay must run oldest-first so the per-team record only
    # ever contains the past. See the module docstring.
    examples.sort(key=lambda e: (e['date'], e['game'].get('start_ts') or 0))
    if examples:
        try:
            with open(BACKTEST_SET_PATH, 'w') as f:
                json.dump({'built_at': time.time(), 'examples': examples}, f)
        except Exception:
            pass
    return examples


def replay(strategy_dir, examples=None):
    """Replay `strategy_dir` over the fixed set of played slates.

    Returns the shape domain.py's criterion 2 expects, plus this domain's own detail:
    {'trades', 'beats_null', 'null_pct', 'pnl', 'expected', 'staked', 'mean_edge',
     'decide_source'}.

    `null_pct` is the null's return per dollar staked -- what these exact bets were worth
    at DraftKings' own devigged price, which is a negative number (the vig). `beats_null`
    asks whether the picks actually cleared it. A strategy that bets nothing has no
    trades and therefore no verdict, which is correct: declining to bet is neither an
    edge nor a failure.
    """
    if examples is None:
        examples = build_backtest_set()
    if not examples:
        return {'trades': 0, 'beats_null': None, 'null_pct': None, 'pnl': None,
                'decide_source': None,
                'error': 'no backtest examples available (crawl failed or no played '
                         'slates in range)'}

    config_path = os.path.join(strategy_dir, 'config.json')
    config = {}
    if os.path.exists(config_path):
        try:
            with open(config_path) as f:
                config = json.load(f)
        except Exception as e:
            print(f'[dk_backtest] could not read {config_path}: {e}')

    decide, source = _load_decide(strategy_dir, config)
    leagues = config.get('leagues') or list(BACKTEST_LEAGUES)
    try:
        max_per_day = int(config.get('max_bets_per_day', 5))
    except (TypeError, ValueError):
        max_per_day = 5

    state = {}
    record = {}          # visible to decide(): only days strictly before the current one
    pending = []         # this day's settled bets, folded into `record` at the day break
    current_date = None
    bets_today = 0
    trades = 0
    pnl_sum = expected_sum = staked_sum = edge_sum = 0.0

    for example in examples:
        game = example['game']
        if game.get('league') not in leagues:
            continue
        if example['date'] != current_date:
            for key, pnl, expected, won in pending:
                acc = record.setdefault(key, {'bets': 0, 'wins': 0, 'pnl': 0.0,
                                              'edge': 0.0})
                acc['bets'] += 1
                acc['wins'] += 1 if won else 0
                acc['pnl'] += pnl
                acc['edge'] += (pnl - expected) / dk_book.STAKE
            pending = []
            current_date = example['date']
            bets_today = 0
        if bets_today >= max_per_day:
            continue
        try:
            side = decide(game, record, state, config)
        except Exception as e:
            if trades == 0:
                return {'error': f'decide() raised {type(e).__name__}: {e}',
                        'decide_source': source, 'trades': 0, 'beats_null': None,
                        'null_pct': None, 'pnl': None}
            break
        if side not in ('home', 'away'):
            continue
        bet = {'stake': dk_book.STAKE, 'american': game.get(f'{side}_ml'),
               'fair_prob': game.get(f'{side}_prob'), 'side': side}
        pnl, expected = dk_book.bet_pnl(bet, game['winner'])
        if pnl is None:
            continue        # a push, or a side this set could not price
        bets_today += 1
        trades += 1
        pnl_sum += pnl
        expected_sum += expected
        staked_sum += dk_book.STAKE
        edge_sum += (pnl - expected) / dk_book.STAKE
        pending.append((f"{game.get('league')}:{game.get(side)}", pnl, expected,
                        game['winner'] == side))

    if trades == 0:
        return {'trades': 0, 'beats_null': None, 'null_pct': None, 'pnl': 0.0,
                'expected': 0.0, 'staked': 0.0, 'mean_edge': None,
                'decide_source': source}
    return {
        'trades': trades,
        'decide_source': source,
        'pnl': round(pnl_sum, 4),
        'expected': round(expected_sum, 4),
        'staked': round(staked_sum, 2),
        'mean_edge': edge_sum / trades,
        'beats_null': pnl_sum > expected_sum,
        'null_pct': expected_sum / staked_sum,
    }


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print(__doc__.strip().splitlines()[-1])
        sys.exit(1)
    path = sys.argv[1]
    if '--rebuild' in sys.argv:
        built = build_backtest_set(force=True)
        print(f'rebuilt: {len(built)} example(s)')
        examples = built
    else:
        examples = None
    print(json.dumps(replay(path, examples=examples), indent=2))
