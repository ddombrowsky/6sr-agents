#!/home/davek/.venvs/rpc-probe/bin/python
"""Summarise out/sweep_<era>.jsonl: the grid by width and rule, then each sensitivity.

    report.py [pool|year]
"""
import collections
import json
import os
import statistics
import sys

OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "out")
DEFAULT = {"xlm_frac": 0.5, "rule": "martingale", "hf_floor": 1.5, "max_debt": 60.0,
           "step_usd": 10.0, "tranche_usd": 50.0, "tranche_mode": "ladder",
           "reward_mult": 0.7, "reward_rule": "total", "borrow_apr": None}


def load(era):
    with open(os.path.join(OUT, "sweep_%s.jsonl" % era)) as fh:
        return [json.loads(line) for line in fh]


def differs(row):
    return {k: row["cfg"][k] for k, v in DEFAULT.items() if row["cfg"].get(k) != v}


def line(row, label):
    b = row["baselines"]
    print("  %-26s ret %+7.1f%%  vsHold %+7.2f  DD %5.1f%%  fees %6.2f  rew %7.2f  int %5.2f"
          "  tx %5.2f  swap %5.2f  inR %4.0f%%  opens %4d  lev %d liq %d  minHF %.2f"
          "  | hold %+6.1f%%  levSpot %+6.1f%%  ladder %+6.1f%%  stable %+6.1f%%" % (
              label, row["ret"] * 100, row["vs_hold"], row["max_dd"] * 100, row["fees"],
              row["rewards"], row["interest"], row["tx"], row["swap"], row["in_range"] * 100,
              row["opens"], row["delevers"], row["liquidations"], row["min_hf"],
              b["hold"] * 100, b["lev_spot_lump"] * 100, b["lev_spot_ladder"] * 100,
              b["stable_lp"] * 100))


def main():
    era = sys.argv[1] if len(sys.argv) > 1 else "pool"
    rows = load(era)
    print("ERA %s: %d configs, %.1f days" % (era, len(rows), rows[0]["days"]))

    grid = [r for r in rows if set(differs(r)) <= {"xlm_frac", "rule", "hf_floor"}]
    print("\nGRID -- median / min / max return over xlm_frac x hf_floor, per width x rule")
    cells = collections.defaultdict(list)
    for r in grid:
        cells[(r["cfg"]["width"], r["cfg"]["rule"])].append(r)
    for (width, rule), rs in sorted(cells.items()):
        rets = [r["ret"] * 100 for r in rs]
        print("  w=±%-5s %-10s med %+7.1f%%  min %+7.1f%%  max %+7.1f%%  worstDD %5.1f%%  "
              "liquidations %d  delevers %d" % (
                  "%.1f%%" % (width * 100), rule, statistics.median(rets), min(rets), max(rets),
                  max(r["max_dd"] for r in rs) * 100, sum(r["liquidations"] for r in rs),
                  sum(r["delevers"] for r in rs)))

    print("\nCOLLATERAL MIX x HF FLOOR at martingale (rows: width)")
    for r in sorted(grid, key=lambda r: (r["cfg"]["width"], r["cfg"]["xlm_frac"], r["cfg"]["hf_floor"])):
        if r["cfg"]["rule"] == "martingale":
            line(r, "w=%.3f xlm=%.1f hf=%.1f" % (r["cfg"]["width"], r["cfg"]["xlm_frac"],
                                                 r["cfg"]["hf_floor"]))

    print("\nSENSITIVITIES (everything else at default)")
    sens = collections.defaultdict(list)
    for r in rows:
        d = differs(r)
        if d and not set(d) <= {"xlm_frac", "rule", "hf_floor"}:
            sens[tuple(sorted(d.items()))].append(r)
        elif not d:
            sens[("default",)].append(r)
    for key, rs in sorted(sens.items(), key=lambda kv: str(kv[0])):
        label = "default" if key == ("default",) else ",".join("%s=%s" % kv for kv in key)
        print(" %s" % label)
        for r in sorted(rs, key=lambda r: r["cfg"]["width"]):
            line(r, "w=±%.1f%%" % (r["cfg"]["width"] * 100))


if __name__ == "__main__":
    main()
