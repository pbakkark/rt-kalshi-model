#!/usr/bin/env python3
"""
How each open film's Rotten Tomatoes score has moved over the last day.

    python3 scripts/rt_changes.py                  every open film with reviews: last 24, 6, 3 and 1 hours
    python3 scripts/rt_changes.py --hours 12 2     other windows (one section each)
    python3 scripts/rt_changes.py --film dune      one film: every reading in the window
    python3 scripts/rt_changes.py --all            include films that have already settled
    python3 scripts/rt_changes.py --as-of 2026-12-21T15:00Z   the window ending at another time
    python3 scripts/rt_changes.py --no-load        skip loading the newest staged files first
    python3 scripts/rt_changes.py --local          read data/rt/snapshots.csv on this Mac instead

Where the readings come from
  The hourly GitHub job uploads each reading to the Snowflake stage, and the
  daily job (about 5 AM CT) loads the stage into RAW. So by default this script
  first loads whatever is staged (the same step the daily job runs; it wakes
  the warehouse for under a minute) and then reads RAW.RT_SNAPSHOTS directly,
  which makes it current to the last hourly run. MARTS.FCT_RT_READINGS is only
  rebuilt by the daily job, so it isn't used here.

Columns
  Since    the reading the change is measured from: the last one at or before
           the start of the window, or the first one inside it if there's none
  Then/Now the Tomatometer Kalshi settles on (whole number), exact fresh % in brackets
  Change   whole-number change (exact change in brackets)
  New      reviews added since then, fresh / rotten, and the fresh share of just
           those new reviews (where the score is being pulled toward)
  Top      Top Critics fresh / total, then -> now

Needs snowflake-connector-python (in .venv), except with --local.
"""

import argparse
import contextlib
import csv
import io
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ROOT / "data" / "rt" / "snapshots.csv"
FIELDS = ["fetched_utc", "event_ticker", "movie", "settle_time", "critics_pct", "critics_exact_pct",
          "critics_fresh", "critics_rotten", "critics_reviews", "top_fresh", "top_reviews"]
LOOKBACK_EXTRA_H = 24      # also read this far before the window, to find the starting reading

try:
    from zoneinfo import ZoneInfo
    SHOW_TZ, TZ_LABEL = ZoneInfo("America/Chicago"), "CT"
except Exception:
    SHOW_TZ, TZ_LABEL = timezone.utc, "UTC"


# --------------------------------------------------------------------------
# Reading the data
# --------------------------------------------------------------------------

def ts(s):
    if not s:
        return None
    s = str(s).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        t = datetime.fromisoformat(s)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def num(s):
    try:
        return float(s) if s not in (None, "") else None
    except (TypeError, ValueError):
        return None


def from_snowflake(since, load_first):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import warehouse
    if load_first:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            total, errors = warehouse.load()
        print(f"Loaded {total:,} new staged rows into RAW." if total else "Nothing new in the stage.")
        if errors:
            print(f"  ({len(errors)} files had skipped rows; run scripts/warehouse.py load to see them)")
    con = warehouse.connect()
    cur = con.cursor()
    try:
        # fetched_utc is ISO text in UTC, so comparing it as text against an
        # ISO cut-off works; the exact window is applied in Python below.
        cur.execute(f"select {', '.join(FIELDS)} from RAW.RT_SNAPSHOTS where fetched_utc >= %s",
                    (since.strftime("%Y-%m-%dT%H:%M"),))
        return [dict(zip(FIELDS, r)) for r in cur.fetchall()]
    finally:
        cur.close()
        con.close()


def from_local():
    if not LOCAL.exists():
        sys.exit(f"No {LOCAL.relative_to(ROOT)} here. Drop --local to read Snowflake.")
    with open(LOCAL, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def by_film(rows, lower, now):
    """film ticker -> readings (with a review count) between lower and now, oldest first."""
    films, seen = {}, set()
    for r in rows:
        t = ts(r.get("fetched_utc"))
        tk = (r.get("event_ticker") or "").strip()
        reviews = num(r.get("critics_reviews"))
        if not t or not tk or reviews is None or t < lower or t > now or (tk, t) in seen:
            continue
        seen.add((tk, t))
        films.setdefault(tk, []).append({
            "t": t, "ticker": tk, "movie": (r.get("movie") or tk).strip(), "settle": ts(r.get("settle_time")),
            "pct": num(r.get("critics_pct")), "exact": num(r.get("critics_exact_pct")),
            "fresh": num(r.get("critics_fresh")) or 0, "rotten": num(r.get("critics_rotten")) or 0,
            "reviews": reviews,
            "top_fresh": num(r.get("top_fresh")), "top_reviews": num(r.get("top_reviews")),
        })
    for rs in films.values():
        rs.sort(key=lambda x: x["t"])
    return films


# --------------------------------------------------------------------------
# Formatting
# --------------------------------------------------------------------------

def when(t, with_date=False):
    if t is None:
        return "?"
    t = t.astimezone(SHOW_TZ)
    hm = t.strftime("%I:%M %p").lstrip("0")
    return f"{t.strftime('%a %m/%d')} {hm}" if with_date else f"{t.strftime('%a')} {hm}"


def settles(x, now):
    s = x["settle"]
    if s is None:
        return "?"
    h = (s - now).total_seconds() / 3600
    left = f"in {h:.0f}h" if h >= 0 else "settled"
    return f"{s.astimezone(SHOW_TZ).strftime('%a %m/%d')} ({left})"


def score(x):
    if x["pct"] is None or not x["reviews"]:
        return "-"
    return f"{x['pct']:.0f}" + (f" ({x['exact']:.1f})" if x["exact"] is not None else "")


def signed(v, digits=0):
    if v is None:
        return "-"
    if round(v, digits) == 0:
        return "0" if digits == 0 else f"{0:.{digits}f}"
    return f"{v:+.{digits}f}"


def top(x):
    if not x["top_reviews"]:
        return "-"
    return f"{(x['top_fresh'] or 0):.0f}/{x['top_reviews']:.0f}"


def table(header, rows, right=()):
    widths = [max(len(str(r[i])) for r in [header] + rows) for i in range(len(header))]
    def line(r):
        return "  ".join(str(c).rjust(w) if i in right else str(c).ljust(w)
                         for i, (c, w) in enumerate(zip(r, widths))).rstrip()
    print(line(header))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        print(line(r))


# --------------------------------------------------------------------------
# Reports
# --------------------------------------------------------------------------

def overview(films, start, now, hours, include_settled):
    picked, not_read = [], []
    for tk, rs in films.items():
        last = rs[-1]
        if not include_settled and last["settle"] and last["settle"] <= now:
            continue
        if not last["reviews"]:
            continue                       # listed once at the end instead
        if last["t"] <= start:
            not_read.append(last)          # has reviews, but no reading in this window
            continue
        before = [x for x in rs if x["t"] <= start]
        base = before[-1] if before else next(x for x in rs if x["t"] > start)
        picked.append((base, last))

    far = datetime.max.replace(tzinfo=timezone.utc)
    def change(p):
        b, l = p
        return abs((l["exact"] or 0) - (b["exact"] or 0)) if b["reviews"] else 0
    picked.sort(key=lambda p: (p[1]["settle"] or far, -change(p)))

    print(f"\n== Last {hours:g} hour{'' if hours == 1 else 's'} (since {when(start, True)} {TZ_LABEL}) ==")
    if not picked:
        print(f"No {'' if include_settled else 'open '}film with reviews was read in this window.")
    else:
        rows = []
        for b, l in picked:
            d_rev = l["reviews"] - b["reviews"]
            d_fresh, d_rot = l["fresh"] - b["fresh"], l["rotten"] - b["rotten"]
            share = f"{100 * d_fresh / d_rev:.0f}%" if d_rev > 0 else "-"
            chg = "-"
            if b["reviews"] and b["pct"] is not None and l["pct"] is not None:
                chg = signed(l["pct"] - b["pct"])
                if b["exact"] is not None and l["exact"] is not None:
                    chg += f" ({signed(l['exact'] - b['exact'], 1)})"
            rows.append([
                l["movie"][:30], settles(l, now), when(b["t"]) + ("" if b["t"] <= start else "*"),
                score(b), score(l), chg,
                f"{b['reviews']:.0f} -> {l['reviews']:.0f}",
                f"{signed(d_fresh)} / {signed(d_rot)}", share,
                f"{top(b)} -> {top(l)}",
            ])
        table(["Film", "Settles", "Since", "Then", "Now", "Change", "Reviews", "New fresh/rotten",
               "New % fresh", "Top critics"], rows, right=(3, 4, 5, 8))
        if any(b["t"] > start for b, _ in picked):
            print("* first reading in the window (none from before it)")
    if not_read:
        print("Not read in this window: " + ", ".join(
            f"{x['movie']} (last read {when(x['t'])})" for x in sorted(not_read, key=lambda x: x["t"])))


def unreviewed(films, now, include_settled):
    far = datetime.max.replace(tzinfo=timezone.utc)
    lasts = [rs[-1] for rs in films.values()]
    lasts = [x for x in lasts if not x["reviews"]
             and (include_settled or not x["settle"] or x["settle"] > now)]
    if lasts:
        print("\nNo reviews yet: " + ", ".join(
            f"{x['movie']} ({x['settle'].astimezone(SHOW_TZ).strftime('%m/%d') if x['settle'] else '?'})"
            for x in sorted(lasts, key=lambda x: x["settle"] or far)))


def one_film(films, query, start, now):
    q = query.lower()
    matches = [tk for tk, rs in films.items() if tk.lower() == q] or \
              [tk for tk, rs in films.items() if q in rs[-1]["movie"].lower() or q in tk.lower()]
    if not matches:
        sys.exit(f"No readings for a film matching '{query}' in this window.")
    if len(matches) > 1:
        sys.exit("More than one film matches: "
                 + ", ".join(f"{tk} ({films[tk][-1]['movie']})" for tk in sorted(matches)))
    rs = films[matches[0]]
    before = [x for x in rs if x["t"] <= start]
    shown = (before[-1:] if before else []) + [x for x in rs if x["t"] > start]
    last = rs[-1]
    print(f"\n{last['movie']} ({last['ticker']}), settles {settles(last, now)}: readings since "
          f"{when(start, True)} {TZ_LABEL}")
    rows, prev = [], None
    for x in shown:
        d = "" if prev is None else signed(x["reviews"] - prev["reviews"])
        df = "" if prev is None else f"{signed(x['fresh'] - prev['fresh'])} / {signed(x['rotten'] - prev['rotten'])}"
        rows.append([when(x["t"], True), score(x), f"{x['reviews']:.0f}", d, df, top(x)])
        prev = x
    table(["Read at", "Score", "Reviews", "New", "New fresh/rotten", "Top critics"], rows, right=(1, 2, 3))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hours", type=float, nargs="+", default=[24, 6, 3, 1],
                    help="window lengths, one section each (default 24 6 3 1)")
    ap.add_argument("--film", help="one film: Kalshi ticker (KXRT-DUNE) or part of the title")
    ap.add_argument("--all", action="store_true", help="include films that have already settled")
    ap.add_argument("--as-of", help="end the window here instead of now (UTC, e.g. 2026-12-21T15:00Z)")
    ap.add_argument("--no-load", action="store_true", help="don't load staged files into RAW first")
    ap.add_argument("--local", action="store_true", help="read data/rt/snapshots.csv instead of Snowflake")
    args = ap.parse_args()

    now = ts(args.as_of) if args.as_of else datetime.now(timezone.utc)
    if now is None:
        sys.exit(f"Couldn't read --as-of {args.as_of!r}; use e.g. 2026-12-21T15:00Z")
    widest = max(args.hours)
    lower = now - timedelta(hours=widest + LOOKBACK_EXTRA_H)

    rows = from_local() if args.local else from_snowflake(lower, load_first=not args.no_load)
    films = by_film(rows, lower, now)
    if args.film:
        one_film(films, args.film, now - timedelta(hours=widest), now)
        return
    newest = max((rs[-1]["t"] for rs in films.values()), default=None)
    print(f"\nRotten Tomatoes changes as of {when(now, True)} {TZ_LABEL}"
          + (f" (newest reading {when(newest, True)})" if newest else " (no readings found)"))
    for h in args.hours:
        overview(films, now - timedelta(hours=h), now, h, args.all)
    unreviewed(films, now, args.all)


if __name__ == "__main__":
    main()
