#!/usr/bin/env python3
"""Results for the DraftKings NFL Classic domain: what every player scored, the slate's
hindsight-optimal lineup, and -- when the operator supplies one -- the real field.

A supervised daemon (domain_dknfl.ensure_background_jobs keeps it alive), and the ONLY
writer of DATA_DIR/results/<dg>.json. Strategies never write a result: a strategy that
could book its own points would be scored on its own claims.

Each pass does three things:

1. SETTLE. For every snapshotted slate that has locked, read each of its games' ESPN box
   scores, compute DraftKings points per player (dknfl_data.box_points), and once every
   game is final write the results file -- each pool player's points, and the
   hindsight-optimal lineup's score (dknfl_lineup.optimize over ACTUAL points), which is
   the denominator of the modeled-field percentile. A pool player who appears in no box
   score scored 0, exactly as an inactive player does on DraftKings.

2. INGEST STANDINGS. DraftKings shows the field only to a logged-in entrant. The operator
   downloads a contest's standings CSV ("Export Lineups to CSV" / "Download Standings"
   on the contest page, desktop web) and drops it in DATA_DIR/standings/ -- on the host,
   v/dknfl/standings/. Each new file is matched to its slate by the players it names,
   and then:
     * its entries' points are added to that slate's `field`, so every strategy's lineup
       on that slate -- entered or not -- is ranked against the real field. A slate's
       field is the union of EVERY contest file dropped for it, whenever each arrived:
       a second file for the same slate adds its entries rather than replacing the
       first, and re-dropping a file under the same name replaces only that file's
       entries. (Contest types are mixed in -- a 13-entry cash game and a 67k GPP --
       and a user entered in both counts twice; more of the real field beats less.);
     * its per-player FPTS replace the computed points wherever they overlap, since they
       are DraftKings' own numbers (and %Drafted is kept as `ownership`, averaged across
       the slate's contests weighted by entries);
     * the slate's optimal is recomputed on those points.
   Then the field model (dknfl_book.calibration) is refit from every slate with a field.

3. FORM. Rewrite this season's per-player game log (dknfl_data.season_log) every
   HISTORY_REFRESH_S, which is what decide() sees as each player's `recent`.

CLI:
    python3 dknfl_settle.py --daemon [--interval S]
    python3 dknfl_settle.py --once
    python3 dknfl_settle.py --standings FILE.csv      # ingest one file right now
"""
import csv
import io
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import dknfl_book
import dknfl_data
import dknfl_lineup

SETTLE_INTERVAL = 900
HISTORY_REFRESH_S = 6 * 3600
# A slate is given up on (written final with whatever was read) this long after its
# last kickoff -- a postponed game must not hold every lineup on the slate unscored
# forever. Its unplayed players score 0, as DraftKings scores them.
GIVE_UP_S = 5 * 86400
PARSED_DIR = dknfl_book.DATA_DIR / 'standings_parsed'
INGESTED_PATH = dknfl_book.DATA_DIR / 'standings_ingested.json'
_last_history = [0.0]


# --------------------------------------------------------------------------------------
# 1. Settle
# --------------------------------------------------------------------------------------

def _slate_events(slate):
    times = [p['game_ts'] for p in slate['players'] if p.get('game_ts')]
    events = {g['event_id']: g for g in slate.get('games') or []}
    teams = {p['team'] for p in slate['players']}
    if times:
        try:
            for e in dknfl_data.events_between(min(times), max(times)):
                if e['home'] in teams or e['away'] in teams:
                    events[e['event_id']] = e
        except Exception:
            pass
    return list(events.values()), (max(times) if times else slate['lock_ts'])


def _match_points(pool, boxes):
    """{pool player id: computed pts} from a list of box_points() results."""
    offense, dst = {}, {}
    for b in boxes:
        offense.update(b['players'])
        dst.update(b['dst'])
    by_name = {}
    for key in offense:
        by_name.setdefault(key.partition('|')[0], []).append(key)
    points = {}
    for p in pool:
        if p['pos'] == 'DST':
            points[str(p['id'])] = float(dst.get(p['team'], 0.0))
            continue
        n = dknfl_data.norm_name(p['name'])
        key = f'{n}|{p["team"]}'
        if key not in offense and len(by_name.get(n, [])) == 1:
            key = by_name[n][0]
        points[str(p['id'])] = float((offense.get(key) or {}).get('pts', 0.0))
    return points


def _optimal(pool, points):
    ids = dknfl_lineup.optimize(pool, points)
    if not ids:
        return None, None
    return dknfl_lineup.lineup_points(ids, points), ids


def settle_slate(slate, now=None, verbose=True):
    """Compute (and write) one slate's results. Returns the results dict or None."""
    t = time.time() if now is None else now
    if t < slate['lock_ts']:
        return None
    existing = dknfl_book.load_results(slate['dg'])
    standings = load_standings(slate['dg'])
    if existing and existing.get('final') and not _standings_new(existing, standings):
        return existing
    events, last_kick = _slate_events(slate)
    boxes, all_final = [], bool(events)
    for e in events:
        try:
            b = dknfl_data.box_points(e['event_id'])
        except Exception as ex:
            if verbose:
                print(f'  dg {slate["dg"]}: box {e["event_id"]} unavailable ({ex})')
            b = None
        if not b:
            all_final = False
            continue
        boxes.append(b)
        all_final = all_final and bool(b.get('final'))
    if not boxes:
        return None
    final = all_final or t > last_kick + GIVE_UP_S
    points = _match_points(slate['players'], boxes)
    res = {'dg': slate['dg'], 'label': slate.get('label'), 'lock_ts': slate['lock_ts'],
           'final': final, 'computed_ts': t, 'points_source': 'espn', 'field': [],
           'games_read': len(boxes), 'games_expected': len(events)}
    if standings:
        for pid, pts in (standings.get('fpts') or {}).items():
            if pid in points:
                points[pid] = float(pts)
        res['points_source'] = 'espn+standings'
        res['field'] = sorted(standings['field'])
        res['ownership'] = standings['ownership']
        res['standings_files'] = standings['files']
        res['contests'] = standings['contests']
    res['points'] = points
    opt, opt_ids = _optimal(slate['players'], points)
    res['optimal_pts'], res['optimal_ids'] = opt, opt_ids
    dknfl_book._write_json(dknfl_book.results_path(slate['dg']), res)
    if verbose and final:
        field = f', field of {len(res["field"])}' if res['field'] else ''
        print(f'  settled dg {slate["dg"]} ({slate.get("label")}): optimal {opt}{field}')
    return res


def settle_all(now=None, verbose=True):
    t = time.time() if now is None else now
    n = 0
    for slate in dknfl_book.list_slates():
        if slate['lock_ts'] > t:
            continue
        res = dknfl_book.load_results(slate['dg'])
        if res and res.get('final') and \
                not _standings_new(res, load_standings(slate['dg'])):
            continue
        if settle_slate(slate, t, verbose):
            n += 1
    return n


# --------------------------------------------------------------------------------------
# 2. Standings
# --------------------------------------------------------------------------------------

def _read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except Exception:
        return default


def _staged_contests(dg):
    """{filename: staged contest} for one slate. A slate staged before contests were
    merged holds one contest at the top level; read it as a one-entry map."""
    raw = _read_json(PARSED_DIR / f'{dg}.json') or {}
    if 'contests' in raw:
        return raw['contests']
    return {raw['file']: raw} if raw.get('file') else {}


def load_standings(dg):
    """Every contest staged for slate `dg`, merged: the union of their fields, DraftKings'
    FPTS (identical across contests on one slate; the largest contest's wins if not),
    and %Drafted averaged weighted by each contest's entries. None if none staged."""
    contests = _staged_contests(dg)
    if not contests:
        return None
    by_size = sorted(contests.items(), key=lambda kv: len(kv[1].get('field') or []))
    field, fpts, own_sum, own_w = [], {}, {}, {}
    for _, c in by_size:
        n = len(c.get('field') or [])
        field.extend(c.get('field') or [])
        fpts.update(c.get('fpts') or {})
        for pid, pct in (c.get('ownership') or {}).items():
            own_sum[pid] = own_sum.get(pid, 0.0) + pct * n
            own_w[pid] = own_w.get(pid, 0) + n
    own = {pid: round(own_sum[pid] / own_w[pid], 2) for pid in own_sum if own_w[pid]}
    return {'files': sorted(contests),
            'contests': sorted(c['contest'] for c in contests.values() if c.get('contest')),
            'field': field, 'fpts': fpts, 'ownership': own}


def _standings_new(res, standings):
    """True if the slate's staged contests differ from the ones `res` was settled on."""
    if not standings:
        return False
    if not res:
        return True
    return res.get('standings_files') != standings['files']


def _float(v):
    try:
        return float(str(v).strip().rstrip('%'))
    except (TypeError, ValueError):
        return None


def parse_standings(text):
    """DraftKings' contest standings CSV -> {'field': [points...], 'players': {name:
    (fpts, pct_drafted)}}. The file has two side-by-side tables: entries (Rank, EntryId,
    EntryName, TimeRemaining, Points, Lineup) and, in the same rows, players (Player,
    Roster Position, %Drafted, FPTS)."""
    text = text.lstrip('﻿')
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None) or []
    cols = {h.strip(): i for i, h in enumerate(header) if h.strip()}
    field, players = [], {}
    for row in reader:
        def col(name):
            i = cols.get(name)
            return row[i].strip() if i is not None and i < len(row) else ''
        if col('EntryId') and col('Points'):
            pts = _float(col('Points'))
            if pts is not None:
                field.append(pts)
        if col('Player'):
            players[col('Player')] = (_float(col('FPTS')), _float(col('%Drafted')))
    return {'field': field, 'players': players}


def _match_slate(player_names, now=None):
    """The locked slate whose pool contains the most of `player_names`, or None."""
    t = time.time() if now is None else now
    wanted = {dknfl_data.norm_name(n) for n in player_names}
    best, best_hits = None, 0
    for s in dknfl_book.list_slates():
        if s['lock_ts'] > t:
            continue
        names = {dknfl_data.norm_name(p['name']) for p in s['players']}
        hits = len(wanted & names)
        # Prefer the smaller pool on a tie: a 3-game slate's players are all also in the
        # 16-game Wed-Mon pool, and the file came from exactly one of them.
        if hits > best_hits or (hits == best_hits and best is not None and
                                hits and len(s['players']) < len(best['players'])):
            best, best_hits = s, hits
    if best is None or best_hits < max(5, int(0.8 * len(wanted))):
        return None
    return best


def ingest_standings(path, now=None, verbose=True):
    """Parse one standings CSV and stage it for its slate. Returns the dg or None."""
    path = Path(path)
    parsed = parse_standings(path.read_text(errors='replace'))
    if not parsed['field'] or not parsed['players']:
        if verbose:
            print(f'  {path.name}: no entries or no players found; is this a standings CSV?')
        return None
    slate = _match_slate(parsed['players'], now)
    if slate is None:
        if verbose:
            print(f'  {path.name}: matches no snapshotted slate that has locked')
        return None
    by_name = {}
    for p in slate['players']:
        by_name.setdefault(dknfl_data.norm_name(p['name']), []).append(p)
    fpts, own = {}, {}
    for name, (pts, pct) in parsed['players'].items():
        cands = by_name.get(dknfl_data.norm_name(name)) or []
        if len(cands) != 1:
            continue
        pid = str(cands[0]['id'])
        if pts is not None:
            fpts[pid] = pts
        if pct is not None:
            own[pid] = pct
    m = re.search(r'(\d{6,})', path.name)
    contests = _staged_contests(slate['dg'])
    contests[path.name] = {'file': path.name, 'contest': int(m.group(1)) if m else None,
                           'field': parsed['field'], 'fpts': fpts, 'ownership': own,
                           'ingested_ts': time.time()}
    dknfl_book._write_json(PARSED_DIR / f'{slate["dg"]}.json', {'contests': contests})
    if verbose:
        total = sum(len(c.get('field') or []) for c in contests.values())
        print(f'  {path.name}: {len(parsed["field"])} entries -> dg {slate["dg"]} '
              f'({slate.get("label")}), {len(fpts)} player scores; slate field now '
              f'{total} from {len(contests)} contest(s)')
    return slate['dg']


def ingest_new_standings(verbose=True):
    if not dknfl_book.STANDINGS_DIR.exists():
        dknfl_book.STANDINGS_DIR.mkdir(parents=True, exist_ok=True)
        return 0
    seen = _read_json(INGESTED_PATH, {}) or {}
    n = 0
    for path in sorted(dknfl_book.STANDINGS_DIR.glob('*.csv')):
        stamp = f'{path.stat().st_mtime:.0f}:{path.stat().st_size}'
        if seen.get(path.name) == stamp:
            continue
        try:
            dg = ingest_standings(path, verbose=verbose)
        except Exception as e:
            print(f'  {path.name}: could not ingest ({e})')
            dg = None
        seen[path.name] = stamp
        n += 1 if dg else 0
    dknfl_book._write_json(INGESTED_PATH, seen)
    return n


def refit_calibration(verbose=True):
    """Fit (mu, sigma) of field/optimal from every settled slate that has a real field."""
    means, sds, total = [], [], 0
    for s in dknfl_book.list_slates():
        res = dknfl_book.load_results(s['dg'])
        if not res or not res.get('field') or not res.get('optimal_pts'):
            continue
        fracs = [f / res['optimal_pts'] for f in res['field']]
        if len(fracs) < 20:
            continue
        means.append(statistics.fmean(fracs))
        sds.append(statistics.pstdev(fracs))
        total += len(fracs)
    if not means:
        return None
    cal = {'mu': round(statistics.fmean(means), 4),
           'sigma': round(max(dknfl_book.MIN_SIGMA, statistics.fmean(sds)), 4),
           'n_slates': len(means), 'n_entries': total, 'fit_ts': time.time()}
    dknfl_book._write_json(dknfl_book.CALIBRATION_PATH, cal)
    if verbose:
        print(f'  field model refit on {len(means)} slate(s): mu={cal["mu"]} '
              f'sigma={cal["sigma"]}')
    return cal


# --------------------------------------------------------------------------------------
# 3. Form
# --------------------------------------------------------------------------------------

def refresh_history(now=None, force=False, verbose=True):
    t = time.time() if now is None else now
    if not force and t - _last_history[0] < HISTORY_REFRESH_S:
        return False
    season = dknfl_data.nfl_season(t)
    log = dknfl_data.season_log(season)
    if log:
        dknfl_book._write_json(dknfl_book.history_path(season), log)
        if verbose:
            print(f'  season {season} form: {len(log)} player/DST logs')
    _last_history[0] = t
    return bool(log)


def run_once(verbose=True):
    staged = ingest_new_standings(verbose)
    settled = settle_all(verbose=verbose)
    if staged or settled:
        refit_calibration(verbose)
    try:
        refresh_history(verbose=verbose)
    except Exception as e:
        print(f'  form refresh failed ({e})')
    return settled


def daemon(interval=SETTLE_INTERVAL):
    print(f'dknfl_settle daemon: every {interval}s; standings drop dir '
          f'{dknfl_book.STANDINGS_DIR}')
    while True:
        try:
            n = run_once()
            print(f'{time.strftime("%Y-%m-%d %H:%M:%S")} pass done, {n} slate(s) updated',
                  flush=True)
        except Exception as e:
            print(f'{time.strftime("%Y-%m-%d %H:%M:%S")} pass failed: {e}', flush=True)
        time.sleep(interval)


if __name__ == '__main__':
    args = sys.argv[1:]
    if '--daemon' in args:
        interval = SETTLE_INTERVAL
        if '--interval' in args:
            interval = int(args[args.index('--interval') + 1])
        daemon(interval)
    elif '--standings' in args:
        dg = ingest_standings(args[args.index('--standings') + 1])
        if dg:
            slate = dknfl_book.load_slate(dg)
            settle_slate(slate)
            refit_calibration()
    else:
        _last_history[0] = 0.0
        run_once()
