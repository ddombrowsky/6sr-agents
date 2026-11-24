#!/usr/bin/env python3
"""Replay a DraftKings NFL Classic strategy over real historical weeks.

domain.py criterion 2 for domain_dknfl: without this the only way to evaluate a
revision is to let it build a lineup for a live slate and wait days for the games.

THE SET IS ROTOGURU'S 2020-2021 DRAFTKINGS WEEKS
================================================
DraftKings blanks a slate's salaries at lock, so there is no way to fetch a past slate
from DraftKings itself. RotoGuru published DraftKings' own salary and DraftKings' own
points for every player, every week, through 2021 (dknfl_data.rotoguru_week). Each week
becomes one replay slate: the whole week's pool (Thursday through Monday, so a larger
pool than a live main slate), real prices, real outcomes.

What a replay slate does NOT have, and a strategy must survive without:
  * Vegas lines -- `games[*].total/spread/*_implied` are None.
  * injury status -- every `status` is ''.
  * kickoff times -- `game_ts` is None.
A strategy that leans on any of these is replayed on its fallback path. That is a real
limit of this replay, and the live score is the judge that does not share it.

NO LOOKAHEAD
============
Weeks replay in order, and a player's `recent` and `avg_ppg` are built only from weeks
before the one being decided, exactly like the live path (dknfl_book.attach_history).
The week's actual points live in a separate dict decide() never sees.

WHAT IS MEASURED
================
Per week: the lineup's points as a fraction of that week's hindsight-optimal lineup. NOT
a field percentile: a replay pool is a whole week (Thursday-Monday, ~14 games), whose
optimal is far above a live main slate's, so the live field model (fit on main-slate
standings) would put every replayed lineup near the bottom and say nothing. Fraction of
optimal ranks lineups within a week exactly as a percentile would. The NULL is the chalk lineup -- the optimal lineup by season-to-date
average points, no stacking, no upside -- which is what a field entry with no edge
builds. `beats_null` asks whether the strategy's mean fraction of optimal beats chalk's.

IMPORTABILITY: same rule as every other backtester here. main.py's top level may only be
imports, assignments, defs, the docstring and an `if __name__` guard, with a top-level
`decide(slate, record, state, config) -> [nine player ids]`.

CLI:
    python3 dknfl_backtest.py /opt/strategies/<name> [--rebuild]
"""
import ast
import hashlib
import importlib.util
import json
import os
import statistics
import sys
import time

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import dknfl_data
import dknfl_lineup

BACKTEST_YEARS = (2020, 2021)
FIRST_WEEK = 3          # weeks 1-2 have too little season-to-date form to project from
LAST_WEEK = 17
SET_VERSION = 1
SET_PATH = dknfl_data.CACHE_DIR / f'backtest_set_v{SET_VERSION}.json'
RESULT_CACHE_DIR = dknfl_data.CACHE_DIR / 'replays'

_TOP_LEVEL_RULE = ('the module top level may only contain imports, assignments, defs, '
                   "the docstring and an `if __name__` guard")


# --------------------------------------------------------------------------------------
# Importability
# --------------------------------------------------------------------------------------

def _source_of(main_py):
    if hasattr(main_py, 'read_text'):
        return main_py.read_text()
    if isinstance(main_py, str) and not os.path.exists(main_py):
        return main_py
    return open(main_py).read()


def importability_report(main_py):
    """(ok, reason): can decide() be imported from `main_py` (path or source)?"""
    try:
        tree = ast.parse(_source_of(main_py))
    except SyntaxError as e:
        return False, f'main.py has a syntax error: {e.msg} (line {e.lineno})'
    except Exception as e:
        return False, f'main.py could not be read: {e}'
    has_decide = False
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            has_decide = has_decide or node.name == 'decide'
            continue
        if isinstance(node, (ast.Import, ast.ImportFrom, ast.ClassDef, ast.Assign,
                             ast.AnnAssign, ast.Pass)):
            continue
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            continue
        if (isinstance(node, ast.If) and isinstance(node.test, ast.Compare)
                and isinstance(node.test.left, ast.Name)
                and node.test.left.id == '__name__'):
            continue
        try:
            text = ast.unparse(node).splitlines()[0][:60]
        except Exception:
            text = ''
        return False, (f'top-level {type(node).__name__} at line '
                       f'{getattr(node, "lineno", "?")}: {text} -- {_TOP_LEVEL_RULE}')
    if not has_decide:
        return False, 'no top-level decide() function'
    return True, 'decide() is importable'


def chalk_projection(players):
    """The null's projection: season-to-date average points, nothing else."""
    return {str(p['id']): float(p.get('avg_ppg') or 0.0) for p in players}


def _default_decide(slate, record, state, config):
    """Used when main.py cannot be imported: the chalk lineup. Deliberately NOT the
    template's rule -- a backtest-blind strategy should replay as the null, so it cannot
    look better than it is."""
    return dknfl_lineup.optimize(slate['players'], chalk_projection(slate['players']))


def _load_decide(strategy_dir):
    main_py = os.path.join(strategy_dir, 'main.py')
    if not os.path.exists(main_py) or not importability_report(main_py)[0]:
        return _default_decide, 'chalk-fallback'
    try:
        spec = importlib.util.spec_from_file_location(
            f'_dknflbt_{os.path.basename(strategy_dir)}', main_py)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.decide, 'main.py:decide'
    except Exception as e:
        print(f'[dknfl_backtest] could not import decide from {main_py}: {e}')
        return _default_decide, 'chalk-fallback'


# --------------------------------------------------------------------------------------
# The set
# --------------------------------------------------------------------------------------

def _hist_key(p):
    if p['pos'] == 'DST':
        return f'DST|{p["team"]}'
    return f'{dknfl_data.norm_name(p["name"])}|{p["team"]}'


def build_set(force=False, verbose=False):
    """[{'year', 'week', 'players', 'points', 'optimal', 'chalk'}], cached forever (the
    history is immutable; bump SET_VERSION to rebuild after a change here)."""
    if not force:
        try:
            data = json.loads(SET_PATH.read_text())
            if data.get('weeks'):
                return data['weeks']
        except Exception:
            pass
    weeks = []
    for year in BACKTEST_YEARS:
        log = {}
        for week in range(1, LAST_WEEK + 1):
            try:
                rows = dknfl_data.rotoguru_week(year, week)
            except Exception as e:
                print(f'[dknfl_backtest] {year} wk{week}: {e}')
                rows = []
            if not rows:
                continue
            players, points = [], {}
            for i, r in enumerate(rows):
                pid = f'{year}{week:02d}{i:04d}'
                p = {'id': pid, 'name': r['name'], 'pos': r['pos'],
                     'roster': [r['pos']] + (['FLEX'] if r['pos'] in dknfl_lineup.FLEX_POS
                                             else []),
                     'salary': r['salary'], 'team': r['team'], 'opp': r['opp'],
                     'home': r['home'], 'game_ts': None, 'status': ''}
                recent = list(log.get(_hist_key(p), []))
                p['recent'] = recent
                p['avg_ppg'] = round(statistics.fmean(recent), 2) if recent else 0.0
                players.append(p)
                points[pid] = r['pts']
            if week >= FIRST_WEEK:
                opt_ids = dknfl_lineup.optimize(players, points)
                chalk_ids = dknfl_lineup.optimize(players, chalk_projection(players))
                if opt_ids and chalk_ids:
                    weeks.append({
                        'year': year, 'week': week, 'players': players, 'points': points,
                        'optimal': dknfl_lineup.lineup_points(opt_ids, points),
                        'chalk': dknfl_lineup.lineup_points(chalk_ids, points)})
                    if verbose:
                        print(f'  {year} wk{week}: {len(players)} players, optimal '
                              f'{weeks[-1]["optimal"]}, chalk {weeks[-1]["chalk"]}')
            # Fold this week into the log only AFTER it has been built: no lookahead.
            # An offensive zero is overwhelmingly a player who did not play, which ESPN's
            # live box scores (the live `recent`) would not list at all.
            for p in players:
                pts = points[p['id']]
                if pts or p['pos'] == 'DST':
                    log.setdefault(_hist_key(p), []).append(pts)
    weeks.sort(key=lambda w: (w['year'], w['week']))
    if weeks:
        try:
            SET_PATH.parent.mkdir(parents=True, exist_ok=True)
            SET_PATH.write_text(json.dumps({'built_at': time.time(), 'weeks': weeks}))
        except Exception:
            pass
    return weeks


def _games_of(players):
    seen, games = set(), []
    for p in players:
        if not p.get('opp'):
            continue
        home, away = (p['team'], p['opp']) if p.get('home') else (p['opp'], p['team'])
        if (home, away) in seen:
            continue
        seen.add((home, away))
        games.append({'event_id': None, 'home': home, 'away': away, 'start_ts': None,
                      'total': None, 'spread': None, 'home_implied': None,
                      'away_implied': None})
    return games


# --------------------------------------------------------------------------------------
# The replay
# --------------------------------------------------------------------------------------

def _digest(strategy_dir):
    h = hashlib.sha256(f'v{SET_VERSION}'.encode())
    for name in sorted(os.listdir(strategy_dir)):
        if name.endswith('.py') or name == 'config.json':
            try:
                with open(os.path.join(strategy_dir, name), 'rb') as f:
                    h.update(name.encode() + f.read())
            except Exception:
                pass
    for name in ('dknfl_lineup.py', 'dknfl_backtest.py'):
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), name), 'rb') as f:
                h.update(f.read())
        except Exception:
            pass
    return h.hexdigest()[:24]


def replay(strategy_dir, weeks=None, use_cache=True):
    """{'trades', 'beats_null', 'null_pct', 'mean_frac', 'null_frac', 'invalid',
        'weeks', 'weeks_beating_null', 'best_week_frac', 'decide_source', 'seconds'}.

    `trades` is the number of weeks with a legal lineup. An illegal or missing lineup
    counts as a zero-point week (DraftKings would not have accepted it). Cached by a
    hash of the strategy's code and config, since monitor replays each newcomer up to
    three times a cycle.
    """
    strategy_dir = str(strategy_dir)
    key = _digest(strategy_dir) if use_cache and weeks is None else None
    if key:
        try:
            return json.loads((RESULT_CACHE_DIR / f'{key}.json').read_text())
        except Exception:
            pass
    t0 = time.time()
    weeks = weeks if weeks is not None else build_set()
    if not weeks:
        return {'trades': 0, 'beats_null': None, 'null_pct': None, 'decide_source': None,
                'error': 'no replay weeks available (RotoGuru unreachable?)'}
    config = {}
    try:
        with open(os.path.join(strategy_dir, 'config.json')) as f:
            config = json.load(f)
    except Exception as e:
        print(f'[dknfl_backtest] could not read config.json: {e}')
    decide, source = _load_decide(strategy_dir)
    state, record = {}, []
    fracs, null_fracs = [], []
    invalid, errors = 0, []
    for w in weeks:
        slate = {'dg': f'bt{w["year"]}{w["week"]:02d}', 'label': f'{w["year"]} week {w["week"]}',
                 'lock_ts': None, 'season': w['year'], 'week': w['week'],
                 'games': _games_of(w['players']),
                 'players': [dict(p, recent=list(p['recent'])) for p in w['players']],
                 'free_contests': [], 'replay': True}
        try:
            ids = decide(slate, list(record), state, config)
        except Exception as e:
            ids = None
            errors.append(f'{slate["label"]}: {type(e).__name__}: {e}')
        ok = ids is not None and dknfl_lineup.validate(ids, w['players'])[0]
        pts = dknfl_lineup.lineup_points(ids, w['points']) if ok else 0.0
        invalid += 0 if ok else 1
        frac = pts / w['optimal']
        fracs.append(frac)
        null_fracs.append(w['chalk'] / w['optimal'])
        # `pct` in a replayed record is the week's fraction of optimal (see the module
        # docstring); live records carry a real or modeled field percentile.
        record.append({'dg': slate['dg'], 'label': slate['label'], 'points': pts,
                       'pct': round(frac, 6), 'source': 'replay', 'optimal': w['optimal'],
                       'ids': list(ids) if ok else []})
    if errors and len(errors) == len(weeks):
        result = {'trades': 0, 'beats_null': None, 'null_pct': None,
                  'decide_source': source, 'error': errors[0]}
    else:
        trades = len(weeks) - invalid
        mean_frac, null_frac = statistics.fmean(fracs), statistics.fmean(null_fracs)
        result = {
            'trades': trades, 'weeks': len(weeks), 'invalid': invalid,
            'decide_source': source,
            'mean_frac': round(mean_frac, 4), 'null_frac': round(null_frac, 4),
            # The contract's name for the null's number. Same value as null_frac.
            'null_pct': round(null_frac, 4),
            'beats_null': mean_frac > null_frac if trades else None,
            'weeks_beating_null': sum(1 for a, b in zip(fracs, null_fracs) if a > b),
            'best_week_frac': round(max(fracs), 4),
            'seconds': round(time.time() - t0, 1),
        }
        if errors:
            result['first_error'] = errors[0]
    if key and 'error' not in result:
        try:
            RESULT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
            (RESULT_CACHE_DIR / f'{key}.json').write_text(json.dumps(result))
        except Exception:
            pass
    return result


if __name__ == '__main__':
    if len(sys.argv) < 2:
        print(__doc__.strip().splitlines()[-1])
        sys.exit(1)
    if '--rebuild' in sys.argv:
        print(f'rebuilt: {len(build_set(force=True, verbose=True))} week(s)')
    print(json.dumps(replay(sys.argv[1], use_cache='--rebuild' not in sys.argv), indent=2))
