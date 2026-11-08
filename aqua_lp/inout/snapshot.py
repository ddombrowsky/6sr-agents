#!/home/davek/.venvs/aqua-ml/bin/python
"""Freeze the live recorder's data into a dataset directory (AQUA_LP.md, "In/out model").

    snapshot.py [--src v/aqua_lp] [--dst aqua_lp/inout/data]

Copies every capture the recorder and manager write (they keep appending, so a training run
must not read them live) into `<dst>/<UTC stamp>/`, cut at each file's last complete line,
with `manifest.json`: per file, rows, first/last ts and sha256. `<dst>/latest` points at
the newest snapshot. Nothing is written to the source, which is the running container's
/opt/aqua_lp seen from the host.
"""
import argparse
import hashlib
import json
import os
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.normpath(os.path.join(HERE, "..", ".."))
FILES = ["samples.jsonl", "pool_samples.jsonl", "lp_samples.jsonl", "market.jsonl",
         "pool_events.jsonl", "events.jsonl", "tx_costs.jsonl"]


def copy_complete(src, dst):
    """Copy up to the last newline: the writer may be mid-row."""
    with open(src, "rb") as fh:
        data = fh.read()
    data = data[:data.rfind(b"\n") + 1]
    with open(dst, "wb") as out:
        out.write(data)
    rows = data.splitlines()
    span = []
    for line in (rows[:1] + rows[-1:]) if rows else []:
        row = json.loads(line)
        span.append(row.get("ts") or row.get("decided_ts"))
    return {"rows": len(rows), "first_ts": span[0] if span else None,
            "last_ts": span[-1] if span else None,
            "sha256": hashlib.sha256(data).hexdigest()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=os.path.join(ROOT, "v", "aqua_lp"))
    ap.add_argument("--dst", default=os.path.join(HERE, "data"))
    args = ap.parse_args()
    stamp = time.strftime("%Y%m%dT%H%MZ", time.gmtime())
    out = os.path.join(args.dst, stamp)
    os.makedirs(out, exist_ok=False)
    manifest = {"taken": int(time.time()), "src": os.path.abspath(args.src), "files": {}}
    for name in FILES:
        manifest["files"][name] = copy_complete(os.path.join(args.src, name),
                                                os.path.join(out, name))
    with open(os.path.join(out, "manifest.json"), "w") as fh:
        json.dump(manifest, fh, indent=1)
    link = os.path.join(args.dst, "latest")
    if os.path.islink(link):
        os.remove(link)
    os.symlink(stamp, link)
    for name, info in manifest["files"].items():
        span = " -> ".join(time.strftime("%m-%d %H:%M", time.gmtime(t))
                           for t in (info["first_ts"], info["last_ts"]) if t)
        print(f"{name:20s} {info['rows']:>7} rows  {span} UTC")
    print(f"-> {out}")


if __name__ == "__main__":
    main()
