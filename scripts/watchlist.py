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

TWO RULES ARE PAPER-TRADED SIDE BY SIDE (each with its own count):
  Rule A (locked Dec 2026): weak AND late/unannounced reviews, as above.
  Rule B (added Dec 17, 2026): every weak film, no embargo condition. In the
     2024-2026 backtest the late-review filter added nothing measurable:
     weak films with early reviews did at least as well. All weak films
     (63): median -4.5 pts, 44 settled lower vs 19 higher; since 2025 the
     median is still about -4.5 but the mean is about -4.
  Both use the same timing window and the same strikes (10-90c, buy No).

Writes data/watchlist/<date>.csv; with --paper, appends to
data/watchlist/paper_trades.csv, one row per rule per strike (a rule A
strike is logged twice, once as A and once as B), so each rule can be scored on
its own after settlement.
"""

import argparse
import csv
import json
import math
import os
import re
import subprocess
import sys
from collections import defaultdict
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
HISTORY_SHIFT = {"A": 6.0,    # weak + late films settled ~6 pts below the week-out price
                 "B": 4.5}   # all weak films: median ~4.5 pts below (a rough guide only)
PRICE_MIN, PRICE_MAX = 0.10, 0.90
SESSION_H = (164, 169)     # paper trades only in the Monday session: 9 AM-2 PM ET, a week out
BOOK_FRESH_MIN = 30        # an order book older than this isn't used to check the size on offer
DECISIONS = OUT / "decisions.csv"
INPUTS = OUT / "inputs"
DECISION_FIELDS = ["checked_utc", "code_version", "event_ticker", "movie", "settles_et", "hours_left",
                   "expected", "weak", "embargo", "window", "verdict", "rules", "recorded_a", "recorded_b",
                   "decision", "reason", "skipped_strikes", "rt_snapshot_utc", "inputs_file"]

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:  # very old Python: fall back to Eastern Standard Time
    ET = timezone(timedelta(hours=-5))


def fee(p):
    # Kalshi taker fee for one contract: 0.07 x P x (1 - P), rounded up to $0.0001
    # (fee schedule effective July 7, 2026; RT markets use the standard multiplier of 1)
    return math.ceil(round(0.07 * p * (1 - p) * 10000, 6)) / 10000


def code_version():
    """The commit this run used: GitHub sets GITHUB_SHA; on the Mac ask git."""
    if os.environ.get("GITHUB_SHA"):
        return os.environ["GITHUB_SHA"][:7]
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True,
                             text=True, timeout=5).stdout.strip()
        return out or "unknown"
    except Exception:
        return "unknown"


def latest_books():
    """Each strike's most recent order book from rt_snapshot.py (the Monday job takes one
    just before this script runs). A No buyer pays 1 - Yes bid, so the quantity on offer
    is the size at the best Yes bid."""
    books = {}
    try:
        for r in read_csv(K / "orderbooks.csv"):
            t = r.get("ticker")
            if t and r.get("fetched_utc", "") >= books.get(t, {}).get("fetched_utc", ""):
                books[t] = r
    except Exception as e:  # never let a book problem stop the watchlist
        print(f"  (order books unavailable: {str(e)[:60]})")
    return books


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
# Recording paper trades: one decision per rule per film, Monday session only
# --------------------------------------------------------------------------

def append_rows(path, rows, fields):
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


def book_check(bk, now):
    """'' if the strike can be recorded, else why not. Only a fresh book can rule a strike out."""
    if not bk or not bk.get("fetched_utc"):
        return ""
    try:
        age = (now - datetime.fromisoformat(bk["fetched_utc"])).total_seconds() / 60
        size = float(bk.get("yes_bid_size") or 0)
    except ValueError:
        return ""
    if age <= BOOK_FRESH_MIN and size < 1:
        return "nothing on offer at the No price"
    return ""


def record_paper(now, rows, candidates, film_inputs, skipped, books, cv, offline):
    """Record rule A/B paper trades for films in the Monday session, once per rule per film,
    log every film's decision (and why not) in decisions.csv, and save the inputs used."""
    if offline:
        print("\nPaper trades need live Kalshi prices: nothing recorded with --offline.")
        return
    session = [r for r in rows if SESSION_H[0] <= film_inputs[r["event_ticker"]]["hours_left"] <= SESSION_H[1]]
    if not session:
        print("\nNot the Monday session (9 AM-2 PM ET, a week before settlement): "
              "no paper trades or decisions recorded.")
        return
    log = OUT / "paper_trades.csv"
    old = read_csv(log)
    decided = {}
    for r in old:
        decided.setdefault((r.get("rule") or "A", r["event_ticker"]), r["checked_utc"])
    stamp = now.astimezone(ET).strftime("%Y-%m-%d_%H%M%S")
    inputs_file = f"inputs/{stamp}_ET.json"
    trades, decisions, saved = [], [], []
    for row in session:
        et = row["event_ticker"]
        rules = [x for x in row["rules"].split("+") if x]
        reasons, recorded = [], {"A": 0, "B": 0}
        if not row["weak"]:
            reasons.append(f"not weak (expected {row['expected']})")
        elif not rules:
            reasons.append(f"buying window {row['window']}")
        if row["weak"] and "A" not in rules and rules:
            reasons.append(f"rule A: reviews not late ({row['embargo']})")
        strikes_ok = []
        for c in (c for c in candidates if c["event_ticker"] == et):
            why = book_check(books.get(c["ticker"]), now)
            if why:
                skipped[et].append(f">{c['strike']:g} {why}")
            else:
                strikes_ok.append(c)
        for rule in rules:
            if (rule, et) in decided:
                reasons.append(f"rule {rule} already decided at {decided[(rule, et)][:16]} UTC")
                continue
            if not strikes_ok:
                reasons.append(f"rule {rule}: no strike priced 10-90c with size on offer")
                continue
            for c in strikes_ok:
                p_no_hist = c["_p_hist"][rule]
                t = {k: v for k, v in c.items() if k not in ("rules", "_p_hist")}
                t.update(rule=rule, p_no_if_history=p_no_hist,
                         edge_if_history=round(p_no_hist - c["no_cost"] - c["fee"], 3))
                trades.append(t)
                recorded[rule] += 1
        stale = [c["ticker"] for c in strikes_ok if not books.get(c["ticker"])]
        if stale and any(recorded.values()):
            reasons.append(f"no order book for {len(stale)} strike(s); size not checked")
        decision = "traded" if any(recorded.values()) else "no trade"
        decisions.append({**{k: row[k] for k in ("checked_utc", "event_ticker", "movie", "settles_et",
                                                  "expected", "weak", "embargo", "window", "verdict", "rules")},
                          "code_version": cv, "hours_left": film_inputs[et]["hours_left"],
                          "recorded_a": recorded["A"], "recorded_b": recorded["B"], "decision": decision,
                          "reason": "; ".join(reasons), "skipped_strikes": "; ".join(skipped.get(et, [])),
                          "rt_snapshot_utc": film_inputs[et]["rt_snapshot"].get("fetched_utc") or "",
                          "inputs_file": inputs_file})
        tickers = [q[3] for q in film_inputs[et]["quotes"]]
        saved.append({**film_inputs[et], "decision": decisions[-1],
                      "order_books": {tk: {k: books[tk].get(k) for k in ("fetched_utc", "yes_bid", "yes_ask",
                                                                       "yes_bid_size", "yes_levels", "no_levels")}
                                      for tk in tickers if tk in books}})

    if trades:
        fields = ["checked_utc", "rule"] + [k for k in trades[0] if k not in ("checked_utc", "rule")] \
            + ["side", "result", "pnl"]
        if old and set(fields) - set(old[0]):    # log written with fewer columns: rewrite its header
            with open(log, "w", newline="", encoding="utf-8") as fh:
                w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
                w.writeheader()
                w.writerows({**r, "rule": r.get("rule") or "A"} for r in old)  # pre-rule-B rows are A
        append_rows(log, [{**t, "side": "NO", "result": "", "pnl": ""} for t in trades], fields)
    append_rows(DECISIONS, decisions, DECISION_FIELDS)
    INPUTS.mkdir(parents=True, exist_ok=True)
    with open(OUT / inputs_file, "w", encoding="utf-8") as fh:
        json.dump({"checked_utc": now.isoformat(timespec="seconds"), "code_version": cv,
                   "settings": {"weak_below": WEAK_BELOW, "price_range": [PRICE_MIN, PRICE_MAX],
                                "session_hours_before_settle": list(SESSION_H),
                                "late_cutoff_hours": LATE_CUTOFF_H, "history_shift": HISTORY_SHIFT,
                                "fee": "0.07 x P x (1 - P), rounded up to $0.0001"},
                   "films": saved}, fh, default=str)
    n_a = sum(t["rule"] == "A" for t in trades)
    print(f"\nRecorded {len(trades)} paper trades (rule A: {n_a}, rule B: {len(trades) - n_a}) in {log}")
    for d in decisions:
        print(f"  {d['movie'][:28]:<29}{d['decision']:<10}{d['reason'][:90]}")
    print(f"Decisions in {DECISIONS}; inputs saved to {OUT / inputs_file}")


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
    books = latest_books()
    cv = code_version()
    skipped = defaultdict(list)          # event_ticker -> strikes left out and why
    film_inputs = {}                     # event_ticker -> everything the decision used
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
            if b is None or a is None or a < b or not (0 < b < 1) or not (0 < a < 1):
                skipped[f["event_ticker"]].append(f">{float(m['floor_strike']):g} no valid bid/ask")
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
        rules = [name for name, ok in (("A", verdict == "SETUP"),
                                       ("B", weak and window.startswith("OPEN"))) if ok]
        settle_et = datetime.fromtimestamp(settle, ET)
        row = {"checked_utc": now.isoformat(timespec="minutes"), "event_ticker": f["event_ticker"],
               "movie": f["movie"], "settles_et": settle_et.strftime("%a %b %d %-I%p"),
               "days_left": round(hours_left / 24, 1), "expected": imp["mean"],
               "range_80": f"{imp['p10']}-{imp['p90']}", "weak": int(weak), "embargo": e_label,
               "window": window, "verdict": verdict, "rules": "+".join(rules), "note": e_note}
        rows.append(row)
        rt_row = rt.get(f["event_ticker"]) or {}
        film_inputs[f["event_ticker"]] = {
            "event_ticker": f["event_ticker"], "movie": f["movie"],
            "settle_utc": datetime.fromtimestamp(settle, timezone.utc).isoformat(),
            "hours_left": round(hours_left, 2), "quotes": [list(q) for q in sorted(quotes)],
            "implied": imp, "weak": weak, "window": window, "verdict": verdict, "rules": rules,
            "embargo": {"label": e_label, "late": late, "note": e_note, "log_row": e_row},
            "rt_snapshot": {k: rt_row.get(k) for k in ("fetched_utc", "critics_pct", "critics_fresh",
                                                      "critics_rotten", "critics_reviews")}}
        if verdict in ("SETUP", "watch") or rules:
            main_rule = "A" if "A" in rules or not rules else "B"
            for strike, b, a, tk in sorted(quotes):
                mid = (b + a) / 2
                if not (PRICE_MIN <= mid <= PRICE_MAX):
                    skipped[f["event_ticker"]].append(f">{strike:g} mid {mid:.2f} outside 10-90c")
                    continue
                no_cost = 1 - b
                p_hist = {k: round(1 - S(strike + v), 3) for k, v in HISTORY_SHIFT.items()}
                p_no_hist = p_hist[main_rule]
                bk = books.get(tk, {})
                candidates.append({
                    "checked_utc": row["checked_utc"], "event_ticker": f["event_ticker"],
                    "movie": f["movie"], "verdict": verdict, "ticker": tk, "strike": strike,
                    "yes_bid": b, "yes_ask": a, "no_cost": round(no_cost, 3),
                    "fee": round(fee(no_cost), 4),
                    "p_no_market": round(1 - mid, 3), "p_no_if_history": round(p_no_hist, 3),
                    "edge_if_history": round(p_no_hist - no_cost - fee(no_cost), 3),
                    "expected_at_check": imp["mean"], "settles_et": row["settles_et"],
                    "book_utc": bk.get("fetched_utc", ""), "book_yes_bid": bk.get("yes_bid", ""),
                    "book_bid_size": bk.get("yes_bid_size", ""),
                    "book_bid_depth_5c": bk.get("yes_depth_5c", ""), "code_version": cv,
                    "rules": "+".join(rules), "_p_hist": p_hist})

    rows.sort(key=lambda r: r["days_left"])
    print(f"\nWATCHLIST {now.astimezone(ET):%a %b %d %Y %-I:%M %p} ET"
          + ("   (saved prices, not live)" if args.offline else ""))
    print("Rule A (SETUP) = expected score < 60 AND reviews due after Wed 10 AM ET (or no date).")
    print("Rule B = expected score < 60, any review timing. Both only while the window is open "
          "(before Wed 10 AM of release week).\n")
    print(f"{'film':<30}{'settles (ET)':<17}{'days':>5}{'expect':>8}{'80% range':>11}  "
          f"{'embargo':<30}{'window':<24}{'verdict':<8}rules")
    for r in rows:
        print(f"{r['movie'][:29]:<30}{r['settles_et']:<17}{r['days_left']:>5}{r['expected']:>8}"
              f"{r['range_80']:>11}  {r['embargo'][:29]:<30}{r['window']:<24}{r['verdict']:<8}"
              f"{r['rules'] or '-'}")
        if r["note"]:
            print(f"{'':<30}  note: {r['note'][:110]}")

    if candidates:
        print("\nSTRIKES TO CONSIDER (buy NO). 'if history' = market curve shifted down "
              f"{HISTORY_SHIFT['A']:.0f} pts for rule A films, {HISTORY_SHIFT['B']:.1f} for rule-B-only films; "
              "a rough guide, not a forecast.")
        print(f"  {'film':<26}{'strike':>8}{'yes bid/ask':>14}{'No cost':>9}{'fee':>6}"
              f"{'P(No) mkt':>11}{'if history':>12}{'edge':>7}")
        for c in candidates:
            print(f"  {c['movie'][:25]:<26}{'>' + str(int(c['strike'])):>8}"
                  f"{c['yes_bid']:>8.2f}/{c['yes_ask']:<5.2f}{c['no_cost']:>9.2f}{c['fee']:>6.3f}"
                  f"{c['p_no_market']:>11.2f}{c['p_no_if_history']:>12.2f}{c['edge_if_history']:>+7.2f}"
                  + (f"  size {float(c['book_bid_size']):,.0f}" if c["book_bid_size"] not in ("", None) else "")
                  + ("  (A+B)" if "A" in c["rules"] else "  (B only)" if c["rules"] else "  (watch only)"))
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
        record_paper(now, rows, candidates, film_inputs, skipped, books, cv, args.offline)

if __name__ == "__main__":
    main()
