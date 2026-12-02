#!/usr/bin/env python3
"""The operator's view of domain_dknfl: which lineups to enter, and how past ones did.

    /opt/picks.sh                 lineups for the next slate that has any, best strategy first
    /opt/picks.sh --dg 156932     lineups for one slate
    /opt/picks.sh --top 5         how many strategies to show (default 3)
    /opt/picks.sh --csv           also print DraftKings' bulk-upload CSV rows
    /opt/picks.sh --slates        every snapshotted slate, its free contests and status
    /opt/picks.sh --results [dg]  how every strategy's lineup scored on a finished slate
    /opt/picks.sh --rebuild 156932
                                  every strategy rebuilds that slate on its next tick
                                  (within ten minutes) from the latest salaries and
                                  injury statuses; the rebuilt lineup is the one scored

From the host: docker exec $(cat .containername) /opt/picks.sh

Strategies are ranked by DOMAIN.score_path -- the same number monitor.py ranks and culls
on -- so "the best strategy" here is the one the loop itself believes is best. A strategy
with no scored slate yet sits at the starting score; ties are broken by the replay's mean
fraction of optimal, which is the only evidence such a strategy has.

Each score is shown with the number of slates behind it. A record of fewer than
THIN_RECORD_SLATES scored slates is flagged "thin": one good slate is enough to put a
strategy on top (seed_1e3ea8de5d2e led Sun-Mon 2026-11-29 on a single Thanksgiving
slate, then finished ~178th of 200), so a thin #1 is a coin flip, not a verdict.

ENTERING BY HAND: DraftKings lets an entrant upload lineups as a CSV on the desktop site
(Lineups -> Upload Lineups, or "Edit entries" in a contest). Its header is the roster
slots, QB,RB,RB,WR,WR,WR,TE,FLEX,DST, and each row is player IDs. --csv prints exactly
that. Otherwise, enter the names in the app.

REBUILDING: picks are built the evening before (dknfl_book.BUILD_LEAD_S). If injury news
breaks after that, --rebuild asks the whole population to build that slate again. Only
the latest lineup is scored, so re-enter (or late-swap to) the rebuilt one: otherwise the
scores describe lineups you did not enter. A rebuild changes a lineup only if the news
changed -- each strategy's noise is fixed per slate.

AFTER THE CONTEST: download the standings CSV from the contest page (desktop site, "Export
Lineups to CSV" in the contest's standings) and drop it into v/dknfl/standings/ on the
host. dknfl_settle.py matches it to its slate within 15 minutes and every strategy's
lineup on that slate is rescored against the real field.
"""
import json
import os
import sys
import time
from pathlib import Path

os.environ.setdefault('DOMAIN', 'dknfl')
sys.path.append(str(Path(__file__).resolve().parent))
sys.path.append('/opt/tools')

import domain

DOMAIN = domain.get('dknfl')
import dknfl_backtest
import dknfl_book
import dknfl_lineup

# Below this many scored slates a strategy's score is mostly the prior plus one or two
# results; picks.sh flags it instead of presenting the rank as earned.
THIN_RECORD_SLATES = 3


def _when(ts):
    return time.strftime('%a %b %d %H:%M %Z', time.localtime(ts)) if ts else '?'


def running_strategies():
    try:
        state = json.loads(domain.STATE_FILE.read_text())
    except Exception:
        return []
    return [(Path(v['path']).name, v['path']) for v in state.values()
            if isinstance(v, dict) and v.get('status') == 'running' and v.get('path')]


def ranked(names_paths):
    rows = []
    for name, path in names_paths:
        score = DOMAIN.score_path(path, None)
        replay = None
        try:
            cached = dknfl_backtest.replay(path)
            replay = cached.get('mean_frac')
        except Exception:
            pass
        try:
            n_scored = len(dknfl_book.scored(name))
        except Exception:
            n_scored = 0
        rows.append((name, path, score if score is not None else DOMAIN.STARTING_SCORE,
                     replay, n_scored))
    rows.sort(key=lambda r: (-r[2], -(r[3] or 0)))
    return rows


def _record(n_scored):
    """How much evidence sits behind a score, for the operator."""
    if n_scored == 0:
        return 'no scored slates -- ranked by replay only'
    s = f'{n_scored} scored slate{"s" if n_scored != 1 else ""}'
    return s + (' -- THIN' if n_scored < THIN_RECORD_SLATES else '')


def _target_slate(dg, names):
    if dg is not None:
        slate = dknfl_book.load_slate(dg)
        if dknfl_book.is_withdrawn(slate):
            print(f'Slate {dg} was withdrawn by DraftKings: it has no contests and is not '
                  f'built or scored.')
            return None
        return slate
    for s in dknfl_book.list_slates():
        if time.time() < s['lock_ts'] and any(
                dknfl_book.lineup_for(n, s['dg'], include_superseded=True) for n in names):
            return s
    upcoming = [s for s in dknfl_book.list_slates() if time.time() < s['lock_ts']]
    return upcoming[0] if upcoming else None


def show_picks(dg=None, top=3, csv_rows=False):
    strategies = ranked(running_strategies())
    names = [r[0] for r in strategies]
    slate = _target_slate(dg, names)
    built = [r for r in strategies
             if slate and dknfl_book.lineup_for(r[0], slate['dg'], include_superseded=True)]
    if slate is None:
        if dg is None:
            print('No open slate has been snapshotted yet. Is dknfl_book running?')
        elif not dknfl_book.load_slate(dg):
            print(f'No snapshot of slate {dg}. See /opt/picks.sh --slates.')
        return
    by_id = {str(p['id']): p for p in slate['players']}
    print(f'Slate {slate["dg"]} -- {slate["label"]}, {slate["game_count"]} games, '
          f'locks {_when(slate["lock_ts"])}')
    opens = slate['lock_ts'] - dknfl_book.BUILD_LEAD_S
    if time.time() < opens:
        print(f'  build window opens {_when(opens)}; no strategy has built for it yet.')
    for c in (slate.get('free_contests') or [])[:3]:
        print(f'  free contest: {c["name"]} -- ${c["prize_pool"]:,.0f}, '
              f'{c["entries"]} entered, {c["per_user"]} per user')
    req = dknfl_book.rebuild_requested_ts(slate['dg'])
    if req is not None:
        rows = [dknfl_book.lineup_for(n, slate['dg'], include_superseded=True)
                for n in names]
        rows = [r for r in rows if r]
        waiting = sum(1 for r in rows if dknfl_book.is_superseded(r))
        print(f'  rebuild requested {_when(req)}: '
              + (f'{waiting} of {len(rows)} strategies still to rebuild (within ten '
                 f'minutes of the request)' if waiting else
                 f'all {len(rows)} strategies have rebuilt'))
    if built and built[0][4] < THIN_RECORD_SLATES:
        n = built[0][4]
        print(f'  CAUTION: the top-ranked strategy has {n} scored slate'
              f'{"s" if n != 1 else ""} (thin record: < {THIN_RECORD_SLATES}). Its rank '
              f'is mostly noise; the players most of these lineups share are a steadier '
              f'guide than #1 alone.')
    print()
    shown, csv_out = 0, []
    for name, path, score, replay, n_scored in strategies:
        row = dknfl_book.lineup_for(name, slate['dg'], include_superseded=True)
        if row is None:
            continue
        shown += 1
        rep = f', replay {replay:.1%} of optimal' if replay is not None else ''
        built = f'built {_when(row.get("timestamp"))}'
        if dknfl_book.is_superseded(row):
            built += ', REBUILD PENDING'
        elif row.get('replaces'):
            built += ', rebuilt'
        print(f'#{shown} {name}  (score {score:.1f}, {_record(n_scored)}{rep}; {built})')
        for slot, pid in row['slots']:
            p = by_id.get(pid, {})
            status = f' [{p["status"]}]' if p.get('status') else ''
            print(f'    {slot:<4} {p.get("name", pid):<26} {p.get("team", ""):<4} '
                  f'${int(p.get("salary", 0)):>5,}{status}')
        print(f'    total ${row["salary"]:,}')
        csv_out.append(','.join(pid for _, pid in row['slots']))
        if shown >= top:
            break
    if not shown:
        print('No strategy has submitted a lineup for this slate yet.')
    if csv_rows and csv_out:
        print('\nDraftKings upload CSV:')
        print(','.join(dknfl_lineup.ROSTER_SLOTS))
        for line in csv_out:
            print(line)


def rebuild(dg):
    slate = dknfl_book.load_slate(dg)
    ts, why = dknfl_book.request_rebuild(dg)
    if ts is None:
        print(f'Rebuild of slate {dg} refused: {why}.')
        return 1
    print(f'Rebuild of slate {dg} ({slate.get("label")}) requested {_when(ts)}. Every '
          f'strategy rebuilds on its next tick, within ten minutes, from the latest '
          f'salaries and injury statuses.')
    print(f'Check progress with: /opt/picks.sh --dg {dg}')
    print('Then re-enter (or late-swap to) the rebuilt lineups: only those are scored.')
    return 0


def show_slates():
    for s in dknfl_book.list_slates(include_withdrawn=True):
        res = dknfl_book.load_results(s['dg'])
        status = ('WITHDRAWN by DraftKings (no lineups, not scored)'
                  if dknfl_book.is_withdrawn(s) else
                  'scored' if res and res.get('final') else
                  'open' if time.time() < s['lock_ts'] else 'in progress')
        field = f', real field of {len(res["field"])}' if res and res.get('field') else ''
        print(f'{s["dg"]:>7}  {s["label"]:<10} {s["game_count"]:>2} games  locks '
              f'{_when(s["lock_ts"])}  {status}{field}')
        for c in (s.get('free_contests') or [])[:2]:
            print(f'           free: {c["name"]} (${c["prize_pool"]:,.0f})')


def show_results(dg=None):
    if dg is None:
        done = [s for s in dknfl_book.list_slates()
                if (dknfl_book.load_results(s['dg']) or {}).get('final')]
        if not done:
            print('No slate has been scored yet.')
            return
        dg = done[-1]['dg']
    res = dknfl_book.load_results(dg)
    if not res or not res.get('final'):
        print(f'Slate {dg} is not final yet.')
        return
    print(f'Slate {dg} ({res.get("label")}): optimal {res.get("optimal_pts")} pts; '
          f'{"real field of " + str(len(res["field"])) if res.get("field") else "modeled field"}')
    rows = []
    for name in dknfl_book.registered_names():
        for r in dknfl_book.scored(name):
            if r['dg'] == dg:
                rows.append((r['pct'], r['points'], name))
    for pct, pts, name in sorted(rows, reverse=True):
        print(f'  {pct:6.1%}  {pts:6.1f} pts  {name}')


if __name__ == '__main__':
    args = sys.argv[1:]

    def opt(flag, default=None, cast=int):
        if flag in args:
            i = args.index(flag)
            if i + 1 < len(args) and not args[i + 1].startswith('--'):
                return cast(args[i + 1])
        return default

    if '--rebuild' in args:
        dg = opt('--rebuild')
        if dg is None:
            print('usage: /opt/picks.sh --rebuild <dg>   (dg from /opt/picks.sh --slates)')
            sys.exit(2)
        sys.exit(rebuild(dg))
    elif '--slates' in args:
        show_slates()
    elif '--results' in args:
        show_results(opt('--results'))
    else:
        show_picks(dg=opt('--dg'), top=opt('--top', 3), csv_rows='--csv' in args)
