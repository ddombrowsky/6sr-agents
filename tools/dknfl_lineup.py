#!/usr/bin/env python3
"""DraftKings NFL Classic lineup legality and optimization.

Two jobs, kept in one module because they must agree exactly:

  * validate(ids, pool) -- is this a lineup DraftKings would accept? Nine distinct
    players from the pool, one QB, two-to-three RB, three-to-four WR, one-to-two TE,
    one DST, seven RB/WR/TE between them (the FLEX), total salary at most $50,000, and
    players from at least two different NFL games (a DraftKings Classic rule).
    dknfl_book.submit_lineup() refuses anything this rejects, so an illegal lineup
    never enters the ledger and never gets scored.
  * optimize(pool, proj, ...) -- the highest-projected legal lineup under a strategy's
    constraints. An exact integer program (scipy.optimize.milp) when scipy is importable,
    else a randomized local search that is not guaranteed optimal but always legal.

optimize() is also how dknfl_settle.py computes a slate's HINDSIGHT-OPTIMAL score (the
best lineup any strategy could have built, given what players actually scored), which is
the denominator the modeled field percentile is built on -- so it must be exact on the
container, where scipy is installed.

Strategies call optimize() from decide(); nothing stops a revision writing its own
solver, and validate() is the only thing the domain enforces.
"""
import random

SALARY_CAP = 50000
ROSTER_SLOTS = ('QB', 'RB', 'RB', 'WR', 'WR', 'WR', 'TE', 'FLEX', 'DST')
BOUNDS = {'QB': (1, 1), 'RB': (2, 3), 'WR': (3, 4), 'TE': (1, 2), 'DST': (1, 1)}
FLEX_POS = ('RB', 'WR', 'TE')
SIZE = 9

try:
    import numpy as np
    from scipy.optimize import Bounds, LinearConstraint, milp
    HAVE_MILP = True
except Exception:       # noqa: BLE001
    HAVE_MILP = False


def _game_key(p):
    t, o = p.get('team'), p.get('opp')
    return tuple(sorted((t or '', o or '')))


def validate(ids, pool, cap=SALARY_CAP):
    """(ok, reason). `pool` is the slate's player list (dicts with id/pos/salary/team)."""
    if not isinstance(ids, (list, tuple)):
        return False, 'a lineup is a list of nine player ids'
    ids = [str(i) for i in ids]
    if len(ids) != SIZE:
        return False, f'{len(ids)} players, not {SIZE}'
    if len(set(ids)) != SIZE:
        return False, 'a player appears twice'
    by_id = {str(p['id']): p for p in pool}
    missing = [i for i in ids if i not in by_id]
    if missing:
        return False, f'not in this slate\'s pool: {", ".join(missing[:3])}'
    players = [by_id[i] for i in ids]
    counts = {pos: 0 for pos in BOUNDS}
    for p in players:
        if p['pos'] not in counts:
            return False, f'{p["name"]} has unknown position {p["pos"]}'
        counts[p['pos']] += 1
    for pos, (lo, hi) in BOUNDS.items():
        if not lo <= counts[pos] <= hi:
            return False, f'{counts[pos]} {pos} (need {lo}-{hi})'
    if sum(counts[p] for p in FLEX_POS) != 7:
        return False, 'RB+WR+TE must be exactly seven'
    salary = sum(int(p['salary']) for p in players)
    if salary > cap:
        return False, f'salary ${salary:,} is over the ${cap:,} cap'
    if len({_game_key(p) for p in players}) < 2:
        return False, 'every player is from one game (DraftKings requires two)'
    return True, f'legal, ${salary:,}'


def assign_slots(ids, pool):
    """[(slot, player)] in DraftKings' roster order, the FLEX being whichever RB/WR/TE is
    left after the fixed slots fill -- the latest-kickoff one, as players usually do, so
    the FLEX keeps the most late-swap freedom. Assumes validate() passed."""
    by_id = {str(p['id']): p for p in pool}
    players = sorted((by_id[str(i)] for i in ids),
                     key=lambda p: (p.get('game_ts') or 0, -int(p['salary'])))
    need = {'QB': 1, 'RB': 2, 'WR': 3, 'TE': 1, 'DST': 1}
    fixed, flex = {}, []
    for p in players:
        if need.get(p['pos'], 0) > 0:
            need[p['pos']] -= 1
            fixed.setdefault(p['pos'], []).append(p)
        else:
            flex.append(p)
    out = []
    for slot in ROSTER_SLOTS:
        if slot == 'FLEX':
            out.append((slot, flex.pop()))
        else:
            out.append((slot, fixed[slot].pop(0)))
    return out


def lineup_points(ids, points):
    """Sum of `points[id]` (missing players score 0, as a no-show does on DraftKings)."""
    return round(sum(float(points.get(str(i), 0.0) or 0.0) for i in ids), 2)


def optimize(pool, proj, cap=SALARY_CAP, min_salary=0, qb_stack=0, bringback=0,
             max_per_team=None, avoid_dst_vs_offense=False, exclude=(), lock=(),
             seed=None):
    """The highest-`proj` legal lineup, as a list of nine ids, or None if infeasible.

    proj          {id: projected points}; a player missing from it is not considered.
    qb_stack      at least this many WR/TE from the chosen QB's own team.
    bringback     at least this many RB/WR/TE from the chosen QB's opponent.
    max_per_team  at most this many players (DST included) from any one team.
    avoid_dst_vs_offense  no offensive player facing the chosen DST.
    exclude/lock  ids that may not / must appear.
    """
    exclude = {str(i) for i in exclude}
    lock = {str(i) for i in lock}
    cands = [p for p in pool
             if str(p['id']) in proj and str(p['id']) not in exclude
             and p.get('pos') in BOUNDS]
    if not cands:
        return None
    if HAVE_MILP:
        try:
            return _optimize_milp(cands, proj, cap, min_salary, qb_stack, bringback,
                                  max_per_team, avoid_dst_vs_offense, lock)
        except Exception:       # noqa: BLE001 -- fall through to the heuristic
            pass
    return _optimize_search(cands, proj, cap, min_salary, qb_stack, bringback,
                            max_per_team, avoid_dst_vs_offense, lock, seed)


def _optimize_milp(cands, proj, cap, min_salary, qb_stack, bringback, max_per_team,
                   avoid_dst, lock):
    n = len(cands)
    ids = [str(p['id']) for p in cands]
    c = -np.array([float(proj[i]) for i in ids])
    rows, lo, hi = [], [], []

    def add(coeffs, low, high):
        rows.append(coeffs)
        lo.append(low)
        hi.append(high)

    sal = np.array([float(p['salary']) for p in cands])
    add(sal, float(min_salary), float(cap))
    add(np.ones(n), SIZE, SIZE)
    for pos, (a, b) in BOUNDS.items():
        add(np.array([1.0 if p['pos'] == pos else 0.0 for p in cands]), a, b)
    add(np.array([1.0 if p['pos'] in FLEX_POS else 0.0 for p in cands]), 7, 7)
    teams = sorted({p['team'] for p in cands})
    if max_per_team:
        for t in teams:
            add(np.array([1.0 if p['team'] == t else 0.0 for p in cands]), 0, max_per_team)
    for qi, q in enumerate(cands):
        if q['pos'] != 'QB':
            continue
        if qb_stack:
            row = np.array([1.0 if (p['team'] == q['team'] and p['pos'] in ('WR', 'TE'))
                            else 0.0 for p in cands])
            row[qi] = -float(qb_stack)
            add(row, 0, np.inf)
        if bringback and q.get('opp'):
            row = np.array([1.0 if (p['team'] == q['opp'] and p['pos'] in FLEX_POS)
                            else 0.0 for p in cands])
            row[qi] = -float(bringback)
            add(row, 0, np.inf)
    if avoid_dst:
        for di, d in enumerate(cands):
            if d['pos'] != 'DST' or not d.get('opp'):
                continue
            row = np.array([1.0 if (p['team'] == d['opp'] and p['pos'] != 'DST')
                            else 0.0 for p in cands])
            row[di] = 8.0
            add(row, 0, 8)
    # At least two games: no single game may supply all nine.
    games = {}
    for i, p in enumerate(cands):
        games.setdefault(_game_key(p), []).append(i)
    for idx in games.values():
        row = np.zeros(n)
        row[idx] = 1.0
        add(row, 0, SIZE - 1)
    lb = np.array([1.0 if i in lock else 0.0 for i in ids])
    res = milp(c, constraints=LinearConstraint(np.array(rows), lo, hi),
               integrality=np.ones(n), bounds=Bounds(lb, np.ones(n)),
               options={'time_limit': 20})
    if res.x is None or res.status not in (0, 1):
        return None
    chosen = [ids[i] for i in range(n) if res.x[i] > 0.5]
    return chosen if len(chosen) == SIZE else None


def _violations(sel, cands, cap, min_salary, qb_stack, bringback, max_per_team,
                avoid_dst):
    ps = [cands[i] for i in sel]
    v = 0.0
    sal = sum(p['salary'] for p in ps)
    v += max(0, sal - cap) / 100.0 + max(0, min_salary - sal) / 100.0
    team_counts = {}
    for p in ps:
        team_counts[p['team']] = team_counts.get(p['team'], 0) + 1
    if max_per_team:
        v += sum(max(0, c - max_per_team) for c in team_counts.values()) * 5
    q = next((p for p in ps if p['pos'] == 'QB'), None)
    if q is not None:
        if qb_stack:
            have = sum(1 for p in ps if p['team'] == q['team'] and p['pos'] in ('WR', 'TE'))
            v += max(0, qb_stack - have) * 5
        if bringback:
            have = sum(1 for p in ps if p['team'] == q.get('opp') and p['pos'] in FLEX_POS)
            v += max(0, bringback - have) * 5
    if avoid_dst:
        d = next((p for p in ps if p['pos'] == 'DST'), None)
        if d is not None:
            v += sum(1 for p in ps if p['team'] == d.get('opp') and p['pos'] != 'DST') * 5
    if len({_game_key(p) for p in ps}) < 2:
        v += 50
    return v


def _optimize_search(cands, proj, cap, min_salary, qb_stack, bringback, max_per_team,
                     avoid_dst, lock, seed):
    """Position-preserving swap search from greedy starts. Legal or None."""
    rng = random.Random(seed)
    by_pos = {pos: [i for i, p in enumerate(cands) if p['pos'] == pos] for pos in BOUNDS}
    for pos in by_pos:
        by_pos[pos].sort(key=lambda i: -proj[str(cands[i]['id'])])
    locked = {i for i, p in enumerate(cands) if str(p['id']) in lock}
    best, best_val = None, None
    shapes = [('QB', 'RB', 'RB', 'RB', 'WR', 'WR', 'WR', 'TE', 'DST'),
              ('QB', 'RB', 'RB', 'WR', 'WR', 'WR', 'WR', 'TE', 'DST'),
              ('QB', 'RB', 'RB', 'WR', 'WR', 'WR', 'TE', 'TE', 'DST')]
    for restart in range(24):
        shape = shapes[restart % 3]
        sel, used = [], set(locked)
        for i in locked:
            sel.append(i)
        need = list(shape)
        for i in locked:
            if cands[i]['pos'] in need:
                need.remove(cands[i]['pos'])
        ok = True
        for pos in need:
            pool = [i for i in by_pos[pos][:12] if i not in used]
            if not pool:
                ok = False
                break
            i = rng.choice(pool[:4]) if restart else pool[0]
            sel.append(i)
            used.add(i)
        if not ok:
            continue

        def value(s):
            return (sum(proj[str(cands[i]['id'])] for i in s)
                    - 100 * _violations(s, cands, cap, min_salary, qb_stack, bringback,
                                        max_per_team, avoid_dst))
        cur = value(sel)
        improved = True
        while improved:
            improved = False
            for k in range(len(sel)):
                if sel[k] in locked:
                    continue
                pos = cands[sel[k]]['pos']
                for j in by_pos[pos]:
                    if j in sel:
                        continue
                    trial = sel[:k] + [j] + sel[k + 1:]
                    tv = value(trial)
                    if tv > cur + 1e-9:
                        sel, cur, improved = trial, tv, True
                        break
        if _violations(sel, cands, cap, min_salary, qb_stack, bringback, max_per_team,
                       avoid_dst) > 0:
            continue
        if best_val is None or cur > best_val:
            best, best_val = list(sel), cur
    if best is None:
        return None
    return [str(cands[i]['id']) for i in best]
