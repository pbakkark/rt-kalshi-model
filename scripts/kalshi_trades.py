#!/usr/bin/env python3
"""
Download every individual trade for every Kalshi Rotten Tomatoes film market.

    python3 scripts/kalshi_trades.py            all films (settled + open)
    python3 scripts/kalshi_trades.py --films KXRT-DUNE KXRT-AVE
    python3 scripts/kalshi_trades.py --refresh  re-download films already saved

Run after kalshi_pull.py. Public data: no Kalshi account or key needed.
Uses only the Python standard library.

Kalshi keeps recent trades on its live endpoint and older ones on a
"historical" endpoint, so both are queried for every strike and merged.
Re-runs only fetch trades newer than the ones already saved.

Writes data/kalshi/trades/<film>.csv, one row per trade:
    trade_id, ticker, strike, created_time, ts (unix seconds),
    count (contracts), yes_price (dollars), taker_side (deprecated field,
    kept for checking), taker_outcome_side, taker_book_side, is_block_trade
and data/kalshi/trades_summary.csv (one row per film: trades, contracts,
first/last trade, and a check against Kalshi's reported volume).
"""

import argparse
import csv
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from kalshi_pull import Api, DATA, num, to_ts  # noqa: E402

OUT = DATA / "trades"
FIELDS = ["trade_id", "ticker", "strike", "created_time", "ts", "count", "yes_price",
          "taker_side", "taker_outcome_side", "taker_book_side", "is_block_trade"]


def read_csv(path):
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def write_csv(path, rows, fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    tmp.replace(path)  # never leave a half-written file behind


def fetch_trades(api, ticker, min_ts=None):
    """All trades for one market from both the live and historical endpoints."""
    out = {}
    for path in ("/historical/trades", "/markets/trades"):
        cursor = None
        while True:
            params = {"ticker": ticker, "limit": 1000}
            if min_ts:
                params["min_ts"] = int(min_ts)
            if cursor:
                params["cursor"] = cursor
            data = api.get(path, params)
            if not data:
                break
            for t in data.get("trades") or []:
                out[t["trade_id"]] = t
            cursor = data.get("cursor")
            if not cursor:
                break
    return list(out.values())


def flatten(t, strike):
    return {
        "trade_id": t.get("trade_id"),
        "ticker": t.get("ticker"),
        "strike": strike,
        "created_time": t.get("created_time"),
        "ts": to_ts(t.get("created_time")),
        "count": num(t.get("count_fp", t.get("count"))),
        "yes_price": num(t.get("yes_price_dollars", t.get("yes_price"))),
        "taker_side": t.get("taker_side", ""),
        "taker_outcome_side": t.get("taker_outcome_side", ""),
        "taker_book_side": t.get("taker_book_side", ""),
        "is_block_trade": int(bool(t.get("is_block_trade"))),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--films", nargs="*", help="event tickers (default: every film)")
    ap.add_argument("--refresh", action="store_true", help="re-download from scratch")
    ap.add_argument("--recent-days", type=float, default=0,
                    help="only open films and films settled this many days ago or less")
    args = ap.parse_args()

    events = [r for r in read_csv(DATA / "events.csv")
              if r.get("kind", "film") == "film" and r.get("status") in ("settled", "open")]
    if args.films:
        events = [r for r in events if r["event_ticker"] in args.films]
    if args.recent_days:
        cutoff = time.time() - args.recent_days * 86400

        def recent(r):
            if r.get("status") == "open":
                return True
            try:
                return datetime.fromisoformat(r["settle_time"].replace("Z", "+00:00")).timestamp() >= cutoff
            except (KeyError, ValueError):
                return False
        events = [r for r in events if recent(r)]
    markets = read_csv(DATA / "markets.csv")
    by_event = {}
    for m in markets:
        by_event.setdefault(m["event_ticker"], []).append(m)

    summary = {r["event_ticker"]: r for r in read_csv(DATA / "trades_summary.csv")}
    api = Api()
    t0 = time.time()
    todo = [e for e in events
            if args.refresh or e["status"] == "open"
            or not (OUT / f"{e['event_ticker']}.csv").exists()]
    print(f"Fetching trades for {len(todo)} films "
          f"({len(events) - len(todo)} settled films already saved). "
          "The first full run can take 30-60 minutes (about 3,100 strikes); safe to stop and re-run.")

    for i, e in enumerate(todo, 1):
        et = e["event_ticker"]
        path = OUT / f"{et}.csv"
        existing = [] if args.refresh else read_csv(path)
        since = max((float(r["ts"]) for r in existing if r.get("ts")), default=None)
        rows = {r["trade_id"]: r for r in existing}
        for m in by_event.get(et, []):
            strike = m.get("floor_strike") or m.get("cap_strike")
            for t in fetch_trades(api, m["ticker"], since - 60 if since else None):
                rows[t["trade_id"]] = flatten(t, strike)
        rows = sorted(rows.values(), key=lambda r: (float(r["ts"] or 0), r["trade_id"]))
        write_csv(path, rows, FIELDS)

        contracts = sum(float(r["count"] or 0) for r in rows)
        reported = sum(num(m.get("volume_fp")) or 0 for m in by_event.get(et, []))
        summary[et] = {
            "event_ticker": et, "movie": e["movie"], "status": e["status"],
            "trades": len(rows), "contracts": round(contracts, 2),
            "kalshi_reported_volume": round(reported, 2),
            "coverage": round(contracts / reported, 3) if reported else "",
            "first_trade": rows[0]["created_time"] if rows else "",
            "last_trade": rows[-1]["created_time"] if rows else "",
        }
        cov = summary[et]["coverage"]
        print(f"  [{i}/{len(todo)}] {e['movie'][:34]:<34} {len(rows):>7} trades "
              f"{contracts:>12,.0f} contracts"
              + (f"  ({cov:.0%} of reported volume)" if cov != "" else ""))
        if i % 10 == 0 or i == len(todo):
            write_csv(DATA / "trades_summary.csv", list(summary.values()),
                      ["event_ticker", "movie", "status", "trades", "contracts",
                       "kalshi_reported_volume", "coverage", "first_trade", "last_trade"])

    s = list(summary.values())
    low = [r for r in s if r["coverage"] not in ("", None) and float(r["coverage"]) < 0.95]
    print(f"\nDone in {(time.time() - t0) / 60:.1f} min ({api.calls} API calls).")
    print(f"  {len(s)} films, {sum(int(r['trades']) for r in s):,} trades saved in {OUT}")
    if low:
        print(f"  {len(low)} films have trades covering under 95% of Kalshi's reported volume: "
              + ", ".join(r["movie"] for r in low[:8]) + ("..." if len(low) > 8 else ""))


if __name__ == "__main__":
    main()
