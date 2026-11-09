#!/home/davek/.venvs/aqua-ml/bin/python
"""Hourly CSV for the "AQUA Perfect Schedule" page: perfect, best model and always in.

    chart_data.py [--out out/schedules.csv] [--holdout-h 72] [--embargo-h 12]

Reads out/table.jsonl, out/trips.json (dataset.py) and out/model.json (train.py). Per hour:
the in/out state, in-range flag and AQUA balance of the perfect fixed-range schedule and
of the model run over the whole window (its own range state each hour, as train.run
scores it), the always-in balance (one range, re-entered only after an outage), the pool
price, and whether the hour is in SELECT, the embargo or HOLDOUT. Balances start at the
book's AQUA ($200 at the first hour's price). They are marked to AQUA while a trip is
open, and drop by the exit swap at the hour the trip ends.
"""
import argparse
import csv
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import dataset as D             # noqa: E402
import train as Tr              # noqa: E402


def series(rows, G, P, pairs, start):
    pairs = sorted(tuple(p) for p in pairs)
    n, base, B = len(rows), {}, start
    for p in pairs:
        base[p] = B
        B += G[p[0]][p[1]]
    bal, state, inr = [start] * (n + 1), ["out"] * n, [""] * n
    for i in range(n):
        trip = next((p for p in pairs if p[0] <= i < p[1]), None)
        if trip:
            e, x = trip
            state[i] = "in"
            bal[i + 1] = base[trip] + (G[e][x] if i + 1 == x else P[e][i + 1][0])
            inr[i] = "yes" if P[e][i + 1][2] else "no"
        else:
            bal[i + 1] = bal[i]
    return bal, state, inr


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=os.path.join(D.OUT, "schedules.csv"))
    ap.add_argument("--holdout-h", type=int, default=72)
    ap.add_argument("--embargo-h", type=int, default=12)
    args = ap.parse_args()
    with open(os.path.join(D.OUT, "table.jsonl")) as fh:
        rows = [json.loads(line) for line in fh]
    with open(os.path.join(D.OUT, "trips.json")) as fh:
        trips = json.load(fh)
    with open(os.path.join(D.OUT, "model.json")) as fh:
        model = json.load(fh)
    assert trips["snapshot"] == rows[0]["snapshot"] == model["snapshot"], "files from different runs"
    G, P = trips["G"], trips["path"]
    Tr.G, Tr.RANGES = G, trips["ranges"]
    n, start = len(rows), D.BOOK_AQUA_USD / rows[0]["price"]
    perfect = series(rows, G, P, trips["chosen"], start)
    best = series(rows, G, P, D.trips_of(rows, Tr.run(model, rows)), start)
    always = series(rows, G, P, D.trips_of(rows, [1] * n), start)
    h, e = args.holdout_h, args.embargo_h
    split = ["select"] * (n - h - e) + ["embargo"] * e + ["holdout"] * h
    with open(args.out, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["hour", "split", "state", "in_range", "perfect_start", "perfect_end",
                    "model_state", "model_in_range", "model_start", "model_end",
                    "always_in_start", "always_in_end", "price", "recorded"])
        for i, r in enumerate(rows):
            w.writerow([time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["ts"])), split[i],
                        perfect[1][i], perfect[2][i], round(perfect[0][i], 1),
                        round(perfect[0][i + 1], 1), best[1][i], best[2][i],
                        round(best[0][i], 1), round(best[0][i + 1], 1),
                        round(always[0][i], 1), round(always[0][i + 1], 1),
                        f"{r['price']:.9f}", "yes" if r["valid"] else "no"])
    print(f"-> {args.out}: perfect {perfect[0][-1] - start:+,.0f}, model "
          f"{best[0][-1] - start:+,.0f}, always in {always[0][-1] - start:+,.0f} AQUA")


if __name__ == "__main__":
    main()
