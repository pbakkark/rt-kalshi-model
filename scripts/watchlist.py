#!/usr/bin/env python3
"""
Monday watchlist: which open Kalshi Rotten Tomatoes films fit the
"weak film + late review embargo" setup right now?

    python3 scripts/watchlist.py            films settling in the next 10 days
    python3 scripts/watchlist.py --all      every open film
    python3 scripts/watchlist.py --paper    also record flagged strikes as paper trades
    python3 scripts/watchlist.py --offline  use saved prices (data/kalshi/markets.csv)

Best run Monday ~10 AM ET, one week before a film settles. Uses only the
Python standard library. Live prices come from Kalshi's public API.

THE SETUP (from review_timing.py, 2024-2026 films; a hypothesis, not proof):
  1. Weak: the market expects a score below 60 a week before settlement.
  2. Late: reviews are due after Wednesday 10 AM ET of release week, or no
     embargo date has been announced. (Read from data/embargo/embargoes.csv
     and the latest Rotten Tomatoes snapshot.)
  Such films settled on average ~6 points below the week-out price; about 70%
  settled lower, but some went sharply the other way. Average gap by time
  (ET, release week): Mon 10am -6.2, Tue 10am -5.4, Wed 10am -2.1, Thu 10am 0.
  So: buy Monday to Tuesday morning; the window closes Wednesday 10 AM; the
  correction is usually done by Thursday morning (a natural time to sell).

For setups it lists strikes priced 10-90c with the cost of buying "No",
Kalshi's fee, and a rough "if history repeats" estimate (the market's own
probability curve shifted down 6 points). Not financial advice.

Writes data/watchlist/<date>.csv; with --paper, appends to
data/watchlist/paper_trades.csv (one contract per flagged strike) so the
rule can be scored after settlement.
"""

import argparse
import csv
import json
import math
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from kalshi_pull import Api, movie_name, num, to_ts  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
K = ROOT / "data" / "kalshi"
RT = ROOT / "data" / "rt"
EMB = ROOT / "data" / "embargo" / "embargoes.csv"
OUT = ROOT / "data" / "watchlist"

WEAK_BELOW = 60
LATE_CUTOFF_H = 120        # Wednesday 10 AM ET = 120h before the Monday 10 AM reading
BEST_BUY_UNTIL_H = 144     # Tuesday 10 AM ET: most of the drift is still ahead until then
WINDOW_OPENS_H = 8 * 24    # look from ~8 days out ...
HISTORY_SHIFT = 6.0        # weak + late films settled ~6 pts below the week-out price
PRICE_MIN, PRICE_MAX = 0.10, 0.90

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:  # very old Python: fall back to Eastern Standard Time
    ET = timezone(timedelta(hours=-5))


def fee(p):
    return 0.07 * p * (1 - p)


def read_csv(path):
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


# --------------------------------------------------------------------------
# Market-implied score (same method as market_analysis.py, no numpy)
# --------------------------------------------------------------------------

def monotone_decreasing(y):
    blocks = []
    for v in reversed(y):
        blocks.append([v, 1])
        while len(blocks) > 1 and blocks[-2][0] > blocks[-1][0]:
            v2, w2 = blocks.pop()
            v1, w1 = blocks.pop()
            blocks.append([(v1 * w1 + v2 * w2) / (w1 + w2), w1 + w2])
    out = []
    for v, w in blocks:
        out += [v] * w
    return list(reversed(out))


def survival_curve(strikes, probs):
    """P(score > x) for x = 0..99, interpolated between strikes."""
    pts = sorted(zip(strikes, probs))
    k = [p[0] for p in pts]
    s = [min(1.0, max(0.0, v)) for v in monotone_decreasing([p[1] for p in pts])]
    xs, ys = [-1.0] + k + [100.0], [1.0] + s + [0.0]

    def at(x):
        if x <= xs[0]:
            return 1.0
        if x >= xs[-1]:
            return 0.0
        for i in range(1, len(xs)):
            if x <= xs[i]:
                x0, x1, y0, y1 = xs[i - 1], xs[i], ys[i - 1], ys[i]
                return y0 if x1 == x0 else y0 + (y1 - y0) * (x - x0) / (x1 - x0)
        return 0.0
    return at


def implied(strikes, probs):
    S = survival_curve(strikes, probs)
    surv = [S(x) for x in range(100)]
    cdf = [1 - v for v in surv]
    q = lambda a: next((x for x, c in enumerate(cdf) if c >= a), 100)
    return {"mean": round(sum(surv), 1), "median": q(0.5), "p10": q(0.1), "p90": q(0.9)}, S


# --------------------------------------------------------------------------
# Data sources
# --------------------------------------------------------------------------

def price(m, side):
    v = m.get(f"{side}_dollars")
    if v not in (None, ""):
        return num(v)
    v = num(m.get(side))
    return v / 100 if v is not None and v > 1 else v


def live_films(api):
    events, cursor = [], None
    while True:
        p = {"series_ticker": "KXRT", "status": "open", "with_nested_markets": "true", "limit": 200}
        if cursor:
            p["cursor"] = cursor
        d = api.get("/events", p) or {}
        events += d.get("events") or []
        cursor = d.get("cursor")
        if not cursor:
            break
    films = []
    for e in events:
        ms = [m for m in e.get("markets") or [] if (m.get("status") or "") in ("active", "open", "initialized", "")]
        films.append({"event_ticker": e["event_ticker"], "movie": movie_name(e.get("title") or ""),
                      "markets": ms})
    return films


def offline_films():
    ev = {r["event_ticker"]: r for r in read_csv(K / "events.csv")
          if r.get("status") == "open" and r.get("kind", "film") == "film"}
    by = {}
    for m in read_csv(K / "markets.csv"):
        if m["event_ticker"] in ev:
            by.setdefault(m["event_ticker"], []).append(m)
    return [{"event_ticker": et, "movie": ev[et]["movie"], "markets": by.get(et, [])} for et in ev]


def settle_ts(markets):
    ts = [to_ts(m.get("expected_expiration_time") or m.get("close_time")) for m in markets]
    ts = [t for t in ts if t]
    return max(ts) if ts else None


def latest_rt():
    out = {}
    for r in read_csv(RT / "snapshots.csv"):
        if r.get("error"):
            continue
        out[r["event_ticker"]] = r  # file is in time order, so the last row wins
    return out


def parse_et(s):
    """'2026-12-15 15:00' (ET) -> unix ts; date-only -> (ts at 00:00 ET, date_only=True)."""
    s = (s or "").strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2})(?:[ T](\d{1,2}):(\d{2}))?", s)
    if not m:
        return None, False
    d = datetime.strptime(m.group(1), "%Y-%m-%d")
    if m.group(2):
        d = d.replace(hour=int(m.group(2)), minute=int(m.group(3)))
    return d.replace(tzinfo=ET).timestamp(), not m.group(2)


def embargo_status(row, rt_row, settle):
    """Return (label, is_late_or_unknown, note)."""
    reviews = int(float(rt_row.get("critics_reviews") or 0)) if rt_row else 0
    if reviews >= 10:
        return f"reviews out ({reviews})", False, "edge gone once reviews are out"
    if not row:
        return "not in embargo log", None, "check trade press / @EmbargoLiftsFor"
    status = (row.get("status") or "").lower()
    if "festival" in status or "reviews out" in status:
        return "reviews out (festival/early)", False, ""
    ts, date_only = parse_et(row.get("review_embargo_et"))
    if ts is None:
        return "no date announced", True, row.get("watch_note", "")
    h = (settle - ts) / 3600
    if date_only:
        wed = datetime.fromtimestamp(settle - LATE_CUTOFF_H * 3600, ET).date()
        day = datetime.fromtimestamp(ts, ET).date()
        if day < wed:
            return f"early ({day:%a %b %d})", False, ""
        if day == wed:
            return f"Wed {day:%b %d}, time unknown", True, "late if after 10 AM ET"
        return f"late ({day:%a %b %d})", True, ""
    when = datetime.fromtimestamp(ts, ET)
    if h >= LATE_CUTOFF_H:
        return f"early ({when:%a %b %d %-I%p} ET)", False, ""
    return f"late ({when:%a %b %d %-I%p} ET)", True, ""


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--all", action="store_true", help="show every open film, not just the next 10 days")
    ap.add_argument("--paper", action="store_true", help="record flagged strikes as paper trades")
    ap.add_argument("--offline", action="store_true", help="use saved prices instead of Kalshi's API")
    args = ap.parse_args()

    now = datetime.now(timezone.utc)
    films = offline_films() if args.offline else live_films(Api())
    emb = {r["event_ticker"]: r for r in read_csv(EMB)}
    emb_by_name = {re.sub(r"[^a-z0-9]", "", r["movie"].lower()): r for r in emb.values()}
    rt = latest_rt()

    rows, candidates = [], []
    for f in films:
        ms = [m for m in f["markets"] if (m.get("strike_type") or "greater") == "greater"
              and m.get("floor_strike") not in (None, "")]
        settle = settle_ts(f["markets"])
        if not ms or not settle:
            continue
        hours_left = (settle - now.timestamp()) / 3600
        if hours_left < 0 or (not args.all and hours_left > 10 * 24):
            continue
        quotes = []
        for m in ms:
            b, a = price(m, "yes_bid"), price(m, "yes_ask")
            if b is None or a is None or a < b:
                continue
            quotes.append((float(m["floor_strike"]), b, a, m["ticker"]))
        if len(quotes) < 2:
            continue
        imp, S = implied([q[0] for q in quotes], [(q[1] + q[2]) / 2 for q in quotes])
        e_row = emb.get(f["event_ticker"]) or emb_by_name.get(re.sub(r"[^a-z0-9]", "", f["movie"].lower()))
        e_label, late, e_note = embargo_status(e_row, rt.get(f["event_ticker"]), settle)
        weak = imp["mean"] < WEAK_BELOW
        if hours_left <= LATE_CUTOFF_H:
            window = "closed (after Wed 10am)"
        elif hours_left > WINDOW_OPENS_H:
            window = f"opens in {(hours_left - WINDOW_OPENS_H) / 24:.1f}d"
        elif hours_left > BEST_BUY_UNTIL_H:
            window = "OPEN (best: Mon-Tue AM)"
        else:
            window = "OPEN (late: Tue-Wed AM)"
        if weak and late and window.startswith("OPEN"):
            verdict = "SETUP"
        elif weak and late is not False and window != "closed (after Wed 10am)":
            verdict = "watch"
        else:
            verdict = "-"
        settle_et = datetime.fromtimestamp(settle, ET)
        row = {"checked_utc": now.isoformat(timespec="minutes"), "event_ticker": f["event_ticker"],
               "movie": f["movie"], "settles_et": settle_et.strftime("%a %b %d %-I%p"),
               "days_left": round(hours_left / 24, 1), "expected": imp["mean"],
               "range_80": f"{imp['p10']}-{imp['p90']}", "weak": int(weak), "embargo": e_label,
               "window": window, "verdict": verdict, "note": e_note}
        rows.append(row)
        if verdict in ("SETUP", "watch"):
            for strike, b, a, tk in sorted(quotes):
                mid = (b + a) / 2
                if not (PRICE_MIN <= mid <= PRICE_MAX):
                    continue
                no_cost = 1 - b
                p_no_hist = 1 - S(strike + HISTORY_SHIFT)
                candidates.append({
                    "checked_utc": row["checked_utc"], "event_ticker": f["event_ticker"],
                    "movie": f["movie"], "verdict": verdict, "ticker": tk, "strike": strike,
                    "yes_bid": b, "yes_ask": a, "no_cost": round(no_cost, 3),
                    "fee": round(fee(no_cost), 3),
                    "p_no_market": round(1 - mid, 3), "p_no_if_history": round(p_no_hist, 3),
                    "edge_if_history": round(p_no_hist - no_cost - fee(no_cost), 3),
                    "expected_at_check": imp["mean"], "settles_et": row["settles_et"]})

    rows.sort(key=lambda r: r["days_left"])
    print(f"\nWATCHLIST {now.astimezone(ET):%a %b %d %Y %-I:%M %p} ET"
          + ("   (saved prices, not live)" if args.offline else ""))
    print("Setup = expected score < 60 AND reviews due after Wed 10 AM ET (or no date), "
          "checked before Wed 10 AM of release week.\n")
    print(f"{'film':<30}{'settles (ET)':<17}{'days':>5}{'expect':>8}{'80% range':>11}  "
          f"{'embargo':<30}{'window':<24}verdict")
    for r in rows:
        print(f"{r['movie'][:29]:<30}{r['settles_et']:<17}{r['days_left']:>5}{r['expected']:>8}"
              f"{r['range_80']:>11}  {r['embargo'][:29]:<30}{r['window']:<24}{r['verdict']}")
        if r["note"]:
            print(f"{'':<30}  note: {r['note'][:110]}")

    if candidates:
        print("\nSTRIKES TO CONSIDER (buy NO). 'if history' = market curve shifted down "
              f"{HISTORY_SHIFT:.0f} pts; a rough guide, not a forecast.")
        print(f"  {'film':<26}{'strike':>8}{'yes bid/ask':>14}{'No cost':>9}{'fee':>6}"
              f"{'P(No) mkt':>11}{'if history':>12}{'edge':>7}")
        for c in candidates:
            print(f"  {c['movie'][:25]:<26}{'>' + str(int(c['strike'])):>8}"
                  f"{c['yes_bid']:>8.2f}/{c['yes_ask']:<5.2f}{c['no_cost']:>9.2f}{c['fee']:>6.3f}"
                  f"{c['p_no_market']:>11.2f}{c['p_no_if_history']:>12.2f}{c['edge_if_history']:>+7.2f}"
                  + ("" if c["verdict"] == "SETUP" else "  (watch only)"))
        print("\nStrikes on one film win or lose together: treat them as one bet, keep it small.")
        print("Timing (history): buy Monday 10 AM ET (9 AM CT); if spreads are wide (>5c), by 2 PM ET.")
        print("Don't start after Tuesday ~6 PM ET. Consider selling Thursday ~10 AM ET.")
    else:
        print("\nNo films fit the setup right now.")

    OUT.mkdir(parents=True, exist_ok=True)
    day_file = OUT / f"{now.astimezone(ET):%Y-%m-%d}.csv"
    with open(day_file, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()) if rows else ["event_ticker"])
        w.writeheader()
        w.writerows(rows)
    print(f"\nSaved {day_file}")

    if args.paper:
        setups = [c for c in candidates if c["verdict"] == "SETUP"]
        if not setups:
            print("No SETUP strikes to paper-trade (watch-only films are not recorded).")
            return
        log = OUT / "paper_trades.csv"
        existing = {(r["ticker"], r["checked_utc"][:10]) for r in read_csv(log)}
        new = [c for c in setups if (c["ticker"], c["checked_utc"][:10]) not in existing]
        write_header = not log.exists()
        with open(log, "a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(setups[0].keys()) + ["side", "result", "pnl"])
            if write_header:
                w.writeheader()
            for c in new:
                w.writerow({**c, "side": "NO", "result": "", "pnl": ""})
        print(f"Recorded {len(new)} paper trades in {log} "
              f"({len(setups) - len(new)} already recorded today).")


if __name__ == "__main__":
    main()
