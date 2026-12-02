#!/home/davek/.venvs/rpc-probe/bin/python
"""Phase 0 of AQUA_LP.md: pull every historical input the backtest needs, resumably.

    fetch.py events   # every event the USDC/AQUA concentrated pool ever emitted
    fetch.py bars     # hourly AQUA/USDC, XLM/USDC, EURC/USDC from Horizon
    fetch.py blend    # current reserve config + rates of the BLNT v3 Fixed pool
    fetch.py all

Sources were chosen by what actually retains history (verified 2026-10-28), not by what
looks authoritative:

- Aquarius's own API keeps a rolling 30 days of pool statistics, and only a *current*
  reward rate. stellar.expert keeps the pool's entire event stream since its creation on
  2026-04-29, and that stream carries `pool_state` (sqrt price, tick, active liquidity)
  after every trade -- enough to compute a hypothetical position's fee share per trade
  rather than estimate it from daily volume.
- Soroban RPC retains ~4h (our node) to ~7d (public), so it cannot backfill anything.
- Horizon trade_aggregations reach back ~1 year, which predates the pool. Those bars are
  classic-DEX only; they are the price path for the period before the pool existed and
  the collateral marks throughout.
- The Blend pool was created 2026-10-25, so there is no rate history to fetch at all;
  `blend` snapshots the interest-rate curve so the backtest can compute the APR from it.

Everything lands in aqua_lp/data/ (gitignored). Re-running `events` resumes from the last
saved cursor; `bars` and `blend` are cheap and simply rewrite their files.
"""
import json
import os
import sys
import time

import requests

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")

AQUA_POOL = "CBRUQ7I6C6OGHMDYWD6XQUZFB6KJ3LLPNE34EPKSPFZ2YMBJ2GIWYYZ7"
BLEND_POOL = "CACSQWCMKG45TUHCQ3LXHOB7YEEJH4W376ZHQPXH2IZ3TE4NJHFZMCY7"   # BLNT v3 "Fixed"

AQUA = ("AQUA", "GBNZILSTVQZ4R7IKQDGHYGY2QXL5QOFJYQMXPKWRRM5PAV7Y4M67AQUA")
USDC = ("USDC", "GA5ZSEJYB37JRC5AVCIA5MOP4RHTM335X2KGX3IHOJAPP5RE34K4KZVN")
EURC = ("EURC", "GDHU6WRG4IEQXM5NZ4BMPKOXHW76MZM4Y2IEMFDVXBSDP6SJY4ITNPP2")

EXPERT = "https://api.stellar.expert"
HORIZON = "https://horizon.stellar.org"
# stellar.expert, like both Aquarius APIs, rejects a default python User-Agent; it also
# intermittently answers 200 with an empty body under load, which is a retry, not an end.
HEADERS = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
PAGE = 200
PAUSE_S = 1.5


def _get_json(url, tries=30):
    delay = 2.0
    for attempt in range(tries):
        try:
            resp = requests.get(url, headers=HEADERS, timeout=30)
            if resp.status_code == 200 and resp.text.strip():
                return resp.json()
            why = "HTTP %s, %d bytes" % (resp.status_code, len(resp.text))
        except (requests.RequestException, ValueError) as exc:
            why = repr(exc)
        print("  retry %d after %s: %s" % (attempt + 1, why, url[-80:]), file=sys.stderr)
        time.sleep(delay)
        delay = min(delay * 2, 120)
    raise RuntimeError("gave up on " + url)


def _jsonable(value):
    # Big ints stay exact through JSON as strings. Most bodies are int or list of int,
    # but config and admin events carry bytes, addresses, maps and nested vectors.
    if isinstance(value, bool) or value is None or isinstance(value, float):
        return value
    if isinstance(value, int):
        return str(value)
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(_jsonable(k)): _jsonable(v) for k, v in value.items()}
    if isinstance(value, str):
        return value
    return getattr(value, "address", None) or str(value)


def _decode(body_xdr):
    from stellar_sdk import scval
    from stellar_sdk.xdr import SCVal
    return _jsonable(scval.to_native(SCVal.from_xdr(body_xdr)))


def fetch_events():
    path = os.path.join(DATA, "pool_events.jsonl")
    cursor, count = None, 0
    if os.path.exists(path):
        with open(path) as fh:
            for line in fh:
                cursor = json.loads(line)["id"]
                count += 1
    print("events: %d on disk, resuming after %s" % (count, cursor))

    with open(path, "a") as out:
        while True:
            url = "%s/explorer/public/contract/%s/events?order=asc&limit=%d" % (
                EXPERT, AQUA_POOL, PAGE)
            if cursor:
                url += "&cursor=" + cursor
            records = _get_json(url)["_embedded"]["records"]
            if not records:
                break
            for rec in records:
                out.write(json.dumps({
                    "id": rec["id"],
                    "ts": rec["ts"],
                    "topic": rec["topics"][0],
                    "args": rec["topics"][1:],
                    "body": _decode(rec["bodyXdr"]),
                }) + "\n")
            out.flush()
            cursor = records[-1]["id"]
            count += len(records)
            if count % 5000 < PAGE:
                print("  %d events, through %s" % (
                    count, time.strftime("%Y-%m-%d %H:%M", time.gmtime(records[-1]["ts"]))))
            if len(records) < PAGE:
                break
            time.sleep(PAUSE_S)
    print("events: %d total" % count)


def _asset_params(prefix, asset):
    if asset == "native":
        return {prefix + "_asset_type": "native"}
    return {prefix + "_asset_type": "credit_alphanum4",
            prefix + "_asset_code": asset[0], prefix + "_asset_issuer": asset[1]}


def fetch_bars(base, counter, name, resolution_ms=3600000, days=400):
    # Paged by explicit windows rather than by Horizon's `next` link: for an open-ended
    # asc query that link comes back as `start_time=0`, and following it draws a 429
    # that looks exactly like ordinary rate limiting.
    params = {"resolution": resolution_ms, "limit": 200, "order": "asc"}
    params.update(_asset_params("base", base))
    params.update(_asset_params("counter", counter))
    base_url = HORIZON + "/trade_aggregations?" + "&".join(
        "%s=%s" % kv for kv in params.items())
    now_ms = int(time.time()) // 3600 * 3600 * 1000
    start = now_ms - days * 86400 * 1000
    rows = []
    while start < now_ms:
        end = min(start + 200 * resolution_ms, now_ms)
        recs = _get_json("%s&start_time=%d&end_time=%d" % (base_url, start, end))[
            "_embedded"]["records"]
        rows.extend({"ts": int(r["timestamp"]) // 1000, "open": r["open"], "high": r["high"],
                     "low": r["low"], "close": r["close"], "base_volume": r["base_volume"],
                     "counter_volume": r["counter_volume"], "trades": r["trade_count"]}
                    for r in recs)
        start = end
        time.sleep(PAUSE_S)
    path = os.path.join(DATA, "bars_%s.jsonl" % name)
    with open(path, "w") as out:
        for row in rows:
            out.write(json.dumps(row) + "\n")
    span = "%s -> %s" % tuple(time.strftime("%Y-%m-%d %H:%M", time.gmtime(rows[i]["ts"]))
                              for i in (0, -1)) if rows else "empty"
    print("bars %s: %d hourly rows, %s" % (name, len(rows), span))


def fetch_blend():
    sys.path.insert(0, os.path.join(os.path.dirname(DATA), "..", "tools"))
    import yield_venues as yv

    storage = yv.instance_storage(BLEND_POOL)
    out = {"pool": BLEND_POOL, "fetched": int(time.time()),
           "bstop_rate": storage["Config"]["bstop_rate"],
           "oracle": yv._addr(storage["Config"]["oracle"]), "reserves": {}}
    for asset in yv.simulate(BLEND_POOL, "get_reserve_list"):
        asset = yv._addr(asset)
        reserve = yv.simulate(BLEND_POOL, "get_reserve", [yv.scval.to_address(asset)])
        util, borrow_apr, supply_apr = yv.reserve_rates(
            reserve["config"], reserve["data"], out["bstop_rate"])
        out["reserves"][yv._symbol(asset)] = {
            "asset": asset, "config": reserve["config"], "data": reserve["data"],
            "util": util, "borrow_apr": borrow_apr, "supply_apr": supply_apr}
    with open(os.path.join(DATA, "blend_fixed.json"), "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    for sym, r in out["reserves"].items():
        print("blend %-6s c_factor=%.2f l_factor=%.2f util=%.3f borrow=%.4f" % (
            sym, r["config"]["c_factor"] / 1e7, r["config"]["l_factor"] / 1e7,
            r["util"], r["borrow_apr"]))


def main():
    what = sys.argv[1] if len(sys.argv) > 1 else "all"
    os.makedirs(DATA, exist_ok=True)
    if what in ("blend", "all"):
        fetch_blend()
    if what in ("bars", "all"):
        fetch_bars(AQUA, USDC, "AQUA_USDC")
        fetch_bars("native", USDC, "XLM_USDC")
        fetch_bars(EURC, USDC, "EURC_USDC")
    if what in ("events", "all"):
        fetch_events()


if __name__ == "__main__":
    main()
