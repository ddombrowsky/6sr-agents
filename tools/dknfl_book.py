#!/usr/bin/env python3
"""Slate snapshots and the lineup ledger for the DraftKings NFL Classic domain.

The dk_book.py of domain_dknfl: one supervised single-writer daemon plus the functions
every strategy and the domain read.

THE DAEMON SNAPSHOTS EACH SLATE'S POOL BEFORE IT LOCKS
======================================================
DraftKings blanks every salary the moment a slate locks (dknfl_data's docstring), so the
pool a lineup was built from cannot be fetched afterwards. `--daemon` re-reads the lobby
every RECORD_INTERVAL and rewrites DATA_DIR/slates/<dg>.json for every Classic slate
locking within LOOKAHEAD_S -- refreshing injury statuses and Vegas lines until lock, and
never touching the file again after. That frozen file is the pool lineups are validated
against, scored against, and replayed from.

THE CLOCK IS THE DOMAIN'S, NOT THE STRATEGY'S
=============================================
A lineup may be submitted only inside in_build_window(): from BUILD_LEAD_S before lock
until CUTOFF_S before lock. Every strategy in the population builds on the first tick
inside that window, so they all see the same injury news and the same lines. A strategy
that could choose its own time would be scored partly on how late it looked, which is
not skill. The window opens sixteen hours before lock -- the evening before a 1pm kickoff
-- because the operator can usually only read the picks (dknfl_picks.py) and enter them
by hand the night before. It was four hours until 2026-11-25, which put Thursday's picks
at 9am on a holiday morning. The cost is overnight and game-morning news: a lineup can
hold a player ruled out at inactives (90 minutes before kickoff), which the operator
handles with DraftKings' late swap; the four-hour window missed inactives too.

ONE LINEUP PER STRATEGY PER SLATE, ENFORCED AT THE WRITE
========================================================
submit_lineup() refuses a second lineup for a slate, an illegal lineup
(dknfl_lineup.validate), and anything after the cutoff. The ledger is
/opt/trades/<name>.log, one JSON row per lineup, and nothing a strategy writes about
itself anywhere else is ever scored.

REBUILDS ARE THE OPERATOR'S, AND THEY ARE POPULATION-WIDE
--------------------------------------------------------
The one exception: the operator can ask for every strategy to rebuild a slate
(request_rebuild, `/opt/picks.sh --rebuild <dg>`), typically on game morning after the
evening-before build, so new injury designations reach the lineups. The request is a
file in DATA_DIR/rebuilds/. Any lineup older than it is *superseded*: lineup_for() stops
returning it (so main.py, which skips a slate it has a lineup for, builds again on its
next tick, unchanged) and submit_lineup() accepts one replacement row. lineups() -- and
so scoring -- reads only the latest row per slate. A strategy whose rebuild fails keeps
its old lineup, which is still scored. A request covers every strategy at once, so they
still all see the same news; it is refused within CUTOFF_S + REBUILD_MARGIN_S of lock,
so every strategy gets a tick to rebuild before the cutoff. decide()'s noise is seeded
by strategy and slate, so a rebuild changes a lineup only if the snapshot changed.

SCORING: PERCENTILE IN THE FIELD
================================
A slate is scored once dknfl_settle.py has written DATA_DIR/results/<dg>.json (every
game final). A lineup's points are the sum of its players' points. Its percentile is:

  * against the REAL FIELD, when the operator has dropped that contest's standings CSV
    into DATA_DIR/standings/ -- the fraction of real entries that scored less;
  * otherwise against a MODELED field: Phi((points/optimal - mu) / sigma), where optimal
    is the slate's hindsight-optimal lineup and (mu, sigma) describe where a real field
    finishes as a fraction of optimal. Fit from every standings file seen so far
    (DATA_DIR/calibration.json); FIELD_MU/FIELD_SIGMA until the first one exists.

Both are a percentile in [0, 1] on the same scale, and within one slate both rank lineups
identically -- they differ only in how slates are weighted against each other. 0.5 is a
typical entry: the null.
"""
import json
import math
import os
import sys
import time
from pathlib import Path

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import dknfl_data
import dknfl_lineup

DATA_DIR = dknfl_data.DATA_DIR
SLATES_DIR = DATA_DIR / 'slates'
RESULTS_DIR = DATA_DIR / 'results'
HISTORY_DIR = DATA_DIR / 'history'
STANDINGS_DIR = DATA_DIR / 'standings'
REBUILDS_DIR = DATA_DIR / 'rebuilds'
CALIBRATION_PATH = DATA_DIR / 'calibration.json'
TRADES_DIR = Path(os.environ.get('DKNFL_TRADES_DIR', '/opt/trades'))
STRATEGIES_DIR = Path('/opt/strategies')
STATE_FILE = Path('/opt/strategy_state.json')
DAEMON_LOG = TRADES_DIR / 'dknfl_book.log'

RECORD_INTERVAL = 600
LOOKAHEAD_S = 8 * 86400
BUILD_LEAD_S = 16 * 3600
CUTOFF_S = 10 * 60
# A rebuild request must leave every strategy one tick (main.py's TICK_SECONDS is 600)
# plus build time before the cutoff, or some strategies rebuild and others don't.
REBUILD_MARGIN_S = 15 * 60

# Where a real GPP field finishes, as a fraction of the slate's hindsight-optimal score,
# before any standings file has been seen. Measured on public large-field NFL GPPs: the
# median entry lands near 55% of optimal and the winner near 85-90%, which a normal with
# these two parameters puts at roughly the 99.9th percentile.
FIELD_MU = 0.55
FIELD_SIGMA = 0.10
MIN_SIGMA = 0.03


def _now(now=None):
    return time.time() if now is None else now


def _read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def _write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(value))
    tmp.replace(path)


# --------------------------------------------------------------------------------------
# Slates
# --------------------------------------------------------------------------------------

def slate_path(dg):
    return SLATES_DIR / f'{int(dg)}.json'


def load_slate(dg):
    return _read_json(slate_path(dg))


def is_withdrawn(slate):
    """Did DraftKings drop this slate from the lobby before it locked? It happens: a
    draft group is replaced by a corrected one (2026-11-25, Sunday Afternoon Only 157069
    by 157535 -- same games and salaries, two late-added receivers, new player ids). A
    withdrawn slate has no contests, so nothing can be entered on it, and scoring it
    would count the replacement's games twice."""
    return bool((slate or {}).get('withdrawn_ts'))


def list_slates(include_withdrawn=False):
    """Every snapshotted slate, oldest lock first. Withdrawn slates are left out unless
    `include_withdrawn` (display only): nothing builds, scores or matches standings on
    them, because everything that does goes through here."""
    out = []
    for p in sorted(SLATES_DIR.glob('*.json')) if SLATES_DIR.exists() else []:
        s = _read_json(p)
        if s and s.get('players') and (include_withdrawn or not is_withdrawn(s)):
            out.append(s)
    out.sort(key=lambda s: s.get('lock_ts') or 0)
    return out


def open_slates(now=None):
    """Snapshotted slates that can still take a lineup (before CUTOFF_S), soonest first."""
    t = _now(now)
    return [s for s in list_slates() if t < s['lock_ts'] - CUTOFF_S]


def in_build_window(slate, now=None, force=False):
    """May a lineup be submitted to `slate` right now? `force` (smoke tests only) skips
    the window's opening edge but never the cutoff: after lock nothing can be built."""
    t = _now(now)
    lock = slate['lock_ts']
    if t >= lock - CUTOFF_S:
        return False
    return force or t >= lock - BUILD_LEAD_S


def snapshot_slates(now=None, verbose=True):
    """One daemon pass: refresh every Classic slate locking within LOOKAHEAD_S, and mark
    withdrawn any unlocked snapshot whose draft group the lobby no longer lists. Returns
    the number of slates written. Never rewrites a slate that has locked."""
    t = _now(now)
    data = dknfl_data.lobby(force=True)
    mark_withdrawn(data, t, verbose=verbose)
    written = 0
    for s in dknfl_data.classic_slates(data):
        if s['lock_ts'] <= t or s['lock_ts'] - t > LOOKAHEAD_S:
            continue
        try:
            players = dknfl_data.salaries(s['dg'])
        except Exception as e:
            if verbose:
                print(f'  dg {s["dg"]}: salary pool unavailable ({e})')
            continue
        if not players:
            continue
        times = [p['game_ts'] for p in players if p.get('game_ts')]
        games = []
        if times:
            try:
                games = dknfl_data.events_between(min(times), max(times))
            except Exception as e:
                if verbose:
                    print(f'  dg {s["dg"]}: schedule unavailable ({e})')
        teams = {p['team'] for p in players}
        games = [g for g in games if g['home'] in teams or g['away'] in teams]
        prev = load_slate(s['dg']) or {}
        snap = dict(s, players=players, games=games,
                    free_contests=dknfl_data.free_contests(s['dg'], data),
                    season=dknfl_data.nfl_season(s['lock_ts']),
                    first_seen=prev.get('first_seen') or t, updated_ts=t)
        # dict(s, ...) carries no withdrawn_ts, so a slate the lobby lists again is
        # un-withdrawn here.
        _write_json(slate_path(s['dg']), snap)
        written += 1
    return written


def mark_withdrawn(data, now=None, verbose=True):
    """Mark every unlocked snapshot whose draft group `data` (the lobby) no longer lists.
    Returns the dgs newly marked. A lobby with no draft groups at all is a bad fetch,
    not every slate withdrawn at once, so it marks nothing. A slate that has locked is
    never touched: DraftKings stops listing slates once they start."""
    t = _now(now)
    groups = data.get('DraftGroups') or []
    if not groups:
        return []
    listed = set()
    for g in groups:
        try:
            listed.add(int(g['DraftGroupId']))
        except (KeyError, TypeError, ValueError):
            continue
    marked = []
    for s in list_slates():
        if s['lock_ts'] <= t or int(s['dg']) in listed:
            continue
        _write_json(slate_path(s['dg']), dict(s, withdrawn_ts=t))
        marked.append(int(s['dg']))
        if verbose:
            print(f'  dg {s["dg"]} ({s.get("label")}): no longer in the lobby; withdrawn')
    return marked


# --------------------------------------------------------------------------------------
# Player history (the current season's form), written by dknfl_settle.py
# --------------------------------------------------------------------------------------

def history_path(season):
    return HISTORY_DIR / f'season_{int(season)}.json'


def player_history(season):
    return _read_json(history_path(season), {}) or {}


def attach_history(players, log, before_ts=None):
    """Copy each player's earlier DraftKings points this season onto him as `recent`
    (oldest first). Offense is matched on normalized name + team, falling back to name
    alone when exactly one team has that name (a mid-season trade); DST on team.

    `log` rows are [week, pts] and carry no timestamps, so `before_ts` is not used to
    filter here: the settle daemon only ever writes FINAL games, and a slate's own games
    are not final until after it locks."""
    by_name = {}
    for key in log:
        name, _, team = key.partition('|')
        by_name.setdefault(name, []).append(key)
    out = []
    for p in players:
        if p['pos'] == 'DST':
            key = f'DST|{p["team"]}'
        else:
            n = dknfl_data.norm_name(p['name'])
            key = f'{n}|{p["team"]}'
            if key not in log and len(by_name.get(n, [])) == 1:
                key = by_name[n][0]
        rows = sorted(log.get(key) or [], key=lambda r: r[0])
        q = dict(p)
        q['recent'] = [float(r[1]) for r in rows]
        out.append(q)
    return out


def slate_for_decide(slate):
    """The view decide() is handed: the snapshot plus each player's `recent` form."""
    view = {k: v for k, v in slate.items() if k != 'players'}
    view['players'] = attach_history(slate['players'],
                                     player_history(slate.get('season') or
                                                    dknfl_data.nfl_season(slate['lock_ts'])))
    return view


# --------------------------------------------------------------------------------------
# The ledger
# --------------------------------------------------------------------------------------

def _log_path(name):
    return TRADES_DIR / f'{name}.log'


def _read_rows(name):
    path = _log_path(name)
    rows = []
    if not path.exists():
        return rows
    try:
        with path.open() as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:
                    continue
    except Exception:
        pass
    return rows


def lineups(name):
    """`name`'s lineups, the latest row per slate. A rebuild appends a replacement row
    rather than editing the ledger, and only the replacement is scored."""
    latest = {}
    for r in _read_rows(name):
        if r.get('type') != 'lineup':
            continue
        try:
            dg = int(r['dg'])
        except (KeyError, TypeError, ValueError):
            continue
        latest.pop(dg, None)
        latest[dg] = r
    return list(latest.values())


def rebuild_requested_ts(dg):
    """When the operator last asked for slate `dg` to be rebuilt, or None."""
    req = _read_json(REBUILDS_DIR / f'{int(dg)}.json') or {}
    try:
        return float(req['requested_ts'])
    except (KeyError, TypeError, ValueError):
        return None


def is_superseded(row):
    """Was this lineup built before the latest rebuild request for its slate?"""
    req = rebuild_requested_ts(row['dg'])
    return req is not None and float(row.get('timestamp') or 0) < req


def lineup_for(name, dg, include_superseded=False):
    """`name`'s current lineup for `dg`. A lineup a rebuild request has superseded counts
    as none (main.py builds again) unless `include_superseded`, which is for display and
    for anything asking whether a lineup exists at all."""
    for r in lineups(name):
        if int(r.get('dg', -1)) == int(dg):
            if not include_superseded and is_superseded(r):
                return None
            return r
    return None


def request_rebuild(dg, now=None):
    """Ask every strategy to rebuild slate `dg` on its next tick. Returns (ts, None) or
    (None, reason). Refused before the build window opens (nothing to rebuild yet) and
    within CUTOFF_S + REBUILD_MARGIN_S of lock (not every strategy would get a tick)."""
    t = _now(now)
    slate = load_slate(dg)
    if not slate:
        return None, f'no snapshot of slate {dg}'
    if is_withdrawn(slate):
        return None, 'DraftKings withdrew it from the lobby'
    lock = slate['lock_ts']
    if t < lock - BUILD_LEAD_S:
        return None, 'its build window has not opened, so nothing has been built to rebuild'
    latest = lock - CUTOFF_S - REBUILD_MARGIN_S
    if t >= latest:
        return None, (f'too close to lock: a rebuild has to be requested at least '
                      f'{(CUTOFF_S + REBUILD_MARGIN_S) // 60} minutes before it, so every '
                      f'strategy gets a tick before the cutoff')
    _write_json(REBUILDS_DIR / f'{int(dg)}.json',
                {'dg': int(dg), 'requested_ts': t, 'lock_ts': lock})
    return t, None


def submit_lineup(name, dg, ids, force=False, now=None):
    """Record `name`'s lineup for slate `dg`. Returns (row, None) or (None, reason).

    Refused when: the slate was never snapshotted; it is past the cutoff (always, force
    or not); it is outside the build window (unless force -- smoke tests only); this
    strategy already has a lineup for it that no rebuild request has superseded; or
    dknfl_lineup.validate() rejects it."""
    t = _now(now)
    slate = load_slate(dg)
    if not slate:
        return None, f'no snapshot of slate {dg}'
    if is_withdrawn(slate):
        return None, 'slate withdrawn from the lobby'
    if not in_build_window(slate, t, force=force):
        return None, 'outside the build window'
    if lineup_for(name, dg):
        return None, 'already submitted for this slate'
    ok, why = dknfl_lineup.validate(ids, slate['players'])
    if not ok:
        return None, f'illegal lineup: {why}'
    ids = [str(i) for i in ids]
    slots = [[slot, str(p['id'])] for slot, p in dknfl_lineup.assign_slots(ids, slate['players'])]
    by_id = {str(p['id']): p for p in slate['players']}
    row = {'type': 'lineup', 'timestamp': t, 'dg': int(dg), 'label': slate.get('label'),
           'lock_ts': slate['lock_ts'], 'ids': ids, 'slots': slots,
           'salary': sum(int(by_id[i]['salary']) for i in ids)}
    prev = lineup_for(name, dg, include_superseded=True)
    if prev:
        row['replaces'] = prev.get('timestamp')
    TRADES_DIR.mkdir(parents=True, exist_ok=True)
    with _log_path(name).open('a') as f:
        f.write(json.dumps(row) + '\n')
    return row, None


# --------------------------------------------------------------------------------------
# Results and percentiles
# --------------------------------------------------------------------------------------

def results_path(dg):
    return RESULTS_DIR / f'{int(dg)}.json'


def load_results(dg):
    return _read_json(results_path(dg))


def calibration():
    """(mu, sigma, n_slates): where a real field finishes as a fraction of optimal."""
    cal = _read_json(CALIBRATION_PATH) or {}
    try:
        mu = float(cal['mu'])
        sigma = max(MIN_SIGMA, float(cal['sigma']))
        return mu, sigma, int(cal.get('n_slates', 0))
    except (KeyError, TypeError, ValueError):
        return FIELD_MU, FIELD_SIGMA, 0


def _phi(z):
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def percentile(points, res, cal=None):
    """(pct, source) for a lineup scoring `points` on the slate whose results are `res`.
    None if the slate cannot be scored (no optimal, no field)."""
    field = (res or {}).get('field') or []
    if field:
        below = sum(1 for f in field if f < points)
        ties = sum(1 for f in field if f == points)
        return (below + 0.5 * ties) / len(field), 'field'
    optimal = (res or {}).get('optimal_pts')
    if not optimal:
        return None, None
    mu, sigma, _ = cal or calibration()
    return _phi((points / optimal - mu) / sigma), 'model'


def scored(name):
    """Every lineup of `name`'s whose slate has final results, oldest first:
    [{'dg', 'label', 'lock_ts', 'points', 'pct', 'source', 'optimal', 'ids',
      'field_size'}]. This is the `record` decide() is handed."""
    cal = calibration()
    out = []
    for row in lineups(name):
        if is_withdrawn(load_slate(row['dg'])):
            continue
        res = load_results(row['dg'])
        if not res or not res.get('final'):
            continue
        pts = dknfl_lineup.lineup_points(row['ids'], res.get('points') or {})
        pct, source = percentile(pts, res, cal)
        if pct is None:
            continue
        out.append({'dg': row['dg'], 'label': row.get('label'), 'lock_ts': row['lock_ts'],
                    'points': pts, 'pct': round(pct, 6), 'source': source,
                    'optimal': res.get('optimal_pts'), 'ids': list(row['ids']),
                    'field_size': len(res.get('field') or [])})
    out.sort(key=lambda r: r['lock_ts'])
    return out


def decayed_percentile(name, half_life_s, now=None):
    """(effective_count, weighted mean percentile) over scored slates, each weighted
    0.5 ** (age / half_life_s) by its lock time. (0.0, None) when nothing is scored."""
    t = _now(now)
    w_sum = wp_sum = 0.0
    for r in scored(name):
        w = 0.5 ** (max(0.0, t - r['lock_ts']) / half_life_s)
        w_sum += w
        wp_sum += w * r['pct']
    if w_sum <= 0:
        return 0.0, None
    return w_sum, wp_sum / w_sum


def pending(name):
    """Lineups submitted whose slate is not final yet (a withdrawn slate never will be)."""
    out = []
    for row in lineups(name):
        if is_withdrawn(load_slate(row['dg'])):
            continue
        res = load_results(row['dg'])
        if not res or not res.get('final'):
            out.append(row)
    return out


def registered_names():
    state = _read_json(STATE_FILE, {}) or {}
    return sorted(Path(v['path']).name for v in state.values()
                  if isinstance(v, dict) and v.get('path'))


def daemon(interval=RECORD_INTERVAL):
    print(f'dknfl_book daemon: snapshotting Classic slates every {interval}s into {SLATES_DIR}')
    while True:
        try:
            n = snapshot_slates()
            print(f'{time.strftime("%Y-%m-%d %H:%M:%S")} snapshotted {n} slate(s)', flush=True)
        except Exception as e:
            print(f'{time.strftime("%Y-%m-%d %H:%M:%S")} snapshot failed: {e}', flush=True)
        time.sleep(interval)


def _fmt_ts(ts):
    return time.strftime('%a %m-%d %H:%M', time.localtime(ts)) if ts else '?'


if __name__ == '__main__':
    args = sys.argv[1:]
    if '--daemon' in args:
        interval = RECORD_INTERVAL
        if '--interval' in args:
            interval = int(args[args.index('--interval') + 1])
        daemon(interval)
    elif '--once' in args:
        print(f'snapshotted {snapshot_slates()} slate(s)')
    elif '--slates' in args or not args:
        for s in list_slates():
            res = load_results(s['dg'])
            state = ('final' if res and res.get('final') else
                     'open' if time.time() < s['lock_ts'] else 'locked')
            free = s.get('free_contests') or []
            prize = f", free: {free[0]['name']}" if free else ''
            print(f"dg {s['dg']:>7}  {s['label']:<10} lock {_fmt_ts(s['lock_ts'])}  "
                  f"{s['game_count']:>2} games  {len(s['players'])} players  {state}{prize}")
    elif '--lineups' in args:
        name = args[args.index('--lineups') + 1]
        for r in scored(name):
            print(json.dumps(r))
        for r in pending(name):
            print(json.dumps({'dg': r['dg'], 'label': r.get('label'), 'pending': True}))
