#!/usr/bin/env python3
"""
Past Rotten Tomatoes readings from the Wayback Machine (archive.org).

    python3 scripts/wayback_rt.py            all settled films, biggest Kalshi markets first
    python3 scripts/wayback_rt.py --max 20   stop after 20 films (a quick first look)

The Wayback Machine keeps copies of web pages taken at various times. For each
settled Kalshi film this script lists the saved copies of its Rotten
Tomatoes page from 8 days before Kalshi's settlement until settlement, keeps
at most one copy per hour, and reads the score off each one (fresh and rotten
counts, average rating, Top Critics). That gives an hour-by-hour history of
release week to set against Kalshi's prices.

Big releases were saved many times a day; small ones a few times or not at
all. The script goes slowly (a few seconds between requests) because
archive.org is a free public service, so a full run takes several hours.
It's safe to stop and re-run: finished films and copies are skipped.
Keep the Mac awake for a long run:
    caffeinate -i python3 scripts/wayback_rt.py

Uses only the Python standard library and rt_snapshot.py's page reader.

Writes data/wayback/:
    rt_history.csv   one row per saved copy read (film, time, RT scores)
    progress.csv     one row per film: copies found, read, status
    cdx/             the list of saved copies per film (cached)
"""

import argparse
import csv
import gzip
import json
import random
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from rt_snapshot import parse_page  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
K = ROOT / "data" / "kalshi"
RT = ROOT / "data" / "rt"
OUT = ROOT / "data" / "wayback"
CDX = "https://web.archive.org/cdx/search/cdx"
WEB = "https://web.archive.org/web"
DAYS_BEFORE = 8
HOURS_AFTER = 2
PAUSE = (2.0, 4.0)        # seconds between requests
MAX_PER_FILM = 200
HEADERS = {"User-Agent": "rt-kalshi-model personal research (python urllib)",
           "Accept-Encoding": "gzip"}
HIST_FIELDS = ["event_ticker", "movie", "wayback_ts", "capture_utc", "hours_to_settle",
               "critics_pct", "critics_fresh", "critics_rotten", "critics_reviews",
               "critics_exact_pct", "critics_avg_rating", "certified_fresh",
               "top_pct", "top_fresh", "top_rotten", "top_reviews", "audience_pct",
               "http_status", "note"]
CHECK_COPY = ("20240724124200", "https://www.rottentomatoes.com/m/deadpool_and_wolverine")
PROG_FIELDS = ["event_ticker", "movie", "rt_url", "settle_time", "copies_listed", "copies_kept",
               "copies_read", "status", "updated_utc"]


def _ctx():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


CTX = _ctx()
_last = [0.0]


class Unavailable(Exception):
    pass


def body_text(r):
    """Saved pages come back exactly as stored, often still gzip-compressed."""
    raw = r.read()
    enc = (r.headers.get("Content-Encoding") or "").lower()
    try:
        if raw[:2] == b"\x1f\x8b" or "gzip" in enc:
            raw = gzip.decompress(raw)
        elif "deflate" in enc:
            try:
                raw = zlib.decompress(raw)
            except zlib.error:
                raw = zlib.decompress(raw, -zlib.MAX_WBITS)
        elif "br" in enc:
            import brotli  # only if installed: pip3 install brotli
            raw = brotli.decompress(raw)
    except Exception:
        pass
    return raw.decode("utf-8", "replace")


def get(url, tries=6):
    """Polite GET with backoff. Returns (status, text); 404 -> (404, None)."""
    for attempt in range(tries):
        wait = random.uniform(*PAUSE) - (time.time() - _last[0])
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.time()
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=60, context=CTX) as r:
                return r.status, body_text(r)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return 404, None
            if e.code in (429, 503, 502, 504, 500):
                pause = min(300, 20 * 2 ** attempt)
                print(f"    archive.org busy (HTTP {e.code}); waiting {pause}s")
                time.sleep(pause)
                continue
            return e.code, None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if "CERTIFICATE_VERIFY_FAILED" in str(e):
                sys.exit("SSL certificate error. Run: pip3 install certifi  (then re-run)")
            time.sleep(min(300, 15 * 2 ** attempt))
    raise Unavailable(f"archive.org not answering: {url[:90]}")


def read_csv(path):
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def write_csv(path, rows, fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def append_csv(path, row, fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)


def wb(t):
    return t.strftime("%Y%m%d%H%M%S")


def from_wb(s):
    return datetime.strptime(s, "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)


def films_to_do():
    films = read_csv(K / "training_films.csv")
    films = [f for f in films if str(f.get("usable", "")).lower() in ("1", "1.0", "true")]
    urls = {r["event_ticker"]: r["rt_url"] for r in read_csv(RT / "urls.csv") if r.get("rt_url")}
    out = []
    for f in films:
        if f["event_ticker"] in urls:
            out.append({**f, "rt_url": urls[f["event_ticker"]]})
    return sorted(out, key=lambda f: -float(f.get("total_volume") or 0))


def list_copies(f, settle):
    cache = OUT / "cdx" / f"{f['event_ticker']}.json"
    if cache.exists():
        return json.loads(cache.read_text(encoding="utf-8"))
    target = f["rt_url"].split("://", 1)[-1].rstrip("/")
    q = {"url": target, "from": wb(settle - timedelta(days=DAYS_BEFORE)),
         "to": wb(settle + timedelta(hours=HOURS_AFTER)), "output": "json",
         "fl": "timestamp,statuscode,digest", "filter": "statuscode:200", "collapse": "digest"}
    status, text = get(CDX + "?" + urllib.parse.urlencode(q))
    rows = json.loads(text)[1:] if text and text.strip().startswith("[") else []
    stamps = sorted({r[0] for r in rows})
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(stamps), encoding="utf-8")
    return stamps


def thin(stamps, settle):
    """At most one copy per clock hour; always keep the last copy before settlement."""
    keep, seen = [], set()
    for s in stamps:
        hour = s[:10]
        if hour not in seen:
            seen.add(hour)
            keep.append(s)
    before = [s for s in stamps if from_wb(s) <= settle]
    if before and before[-1] not in keep:
        keep.append(before[-1])
    return sorted(keep)[-MAX_PER_FILM:]


def tidy_history():
    """Bring an older rt_history.csv up to the current columns and drop failed reads."""
    path = OUT / "rt_history.csv"
    if not path.exists():
        return
    with open(path, newline="", encoding="utf-8") as fh:
        header = next(csv.reader(fh), [])
    if header == HIST_FIELDS:
        return
    rows = [r for r in read_csv(path) if r.get("critics_reviews") or r.get("note")]
    write_csv(path, rows, HIST_FIELDS)
    # films finished by the older version may have unread copies: check them all again
    prog = read_csv(OUT / "progress.csv")
    if prog:
        write_csv(OUT / "progress.csv", [{**r, "status": "recheck"} for r in prog], PROG_FIELDS)


def self_check():
    """Read one known saved page before starting, so a problem shows up at once."""
    ts, url = CHECK_COPY
    req = urllib.request.Request(f"{WEB}/{ts}id_/{url}", headers=HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=60, context=CTX) as r:
            enc, status = r.headers.get("Content-Encoding"), r.status
            text = body_text(r)
    except Exception as e:
        sys.exit(f"Couldn't reach archive.org ({e}). Check the connection and re-run.")
    page = parse_page(text)
    if not page or page.get("critics_reviews") is None:
        sys.exit("Self-check failed: a saved Rotten Tomatoes page couldn't be read.\n"
                 f"  HTTP {status}, Content-Encoding {enc!r}, starts with {text[:80]!r}\n"
                 "Paste these lines to Claude.")
    print(f"Self-check OK (Deadpool & Wolverine, 24 Jul 2024: {page['critics_fresh']}/{page['critics_reviews']} fresh)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--max", type=int, default=0, help="stop after this many films")
    args = ap.parse_args()
    self_check()
    tidy_history()
    films = films_to_do()
    if not films:
        sys.exit("No settled films with an RT page. Run kalshi_pull.py and rt_snapshot.py --backfill first.")
    # a copy counts as done once it was read, or the page itself had no scores;
    # failed downloads are tried again on the next run
    done_rows = {(r["event_ticker"], r["wayback_ts"]) for r in read_csv(OUT / "rt_history.csv")
                 if r.get("critics_reviews") or r.get("note") == "no scores on page"}
    progress = {r["event_ticker"]: r for r in read_csv(OUT / "progress.csv")}
    todo = [f for f in films if (progress.get(f["event_ticker"]) or {}).get("status") != "done"]
    if args.max:
        todo = todo[:args.max]
    print(f"{len(films)} settled films; {len(films) - len(todo) if not args.max else sum(1 for p in progress.values() if p.get('status') == 'done')} already done; "
          f"working on {len(todo)}, biggest Kalshi markets first. Safe to stop and re-run.")
    t0, total_read = time.time(), 0
    try:
        for i, f in enumerate(todo, 1):
            settle = datetime.fromisoformat(f["close_time"].replace("Z", "+00:00"))
            stamps = list_copies(f, settle)
            keep = thin(stamps, settle)
            n_read = sum(1 for s in keep if (f["event_ticker"], s) in done_rows)
            for s in keep:
                if (f["event_ticker"], s) in done_rows:
                    continue
                status, html = get(f"{WEB}/{s}id_/{f['rt_url']}")
                page = parse_page(html) if html else None
                cap = from_wb(s)
                row = {"event_ticker": f["event_ticker"], "movie": f["movie"], "wayback_ts": s,
                       "capture_utc": cap.isoformat(timespec="seconds"),
                       "hours_to_settle": round((settle - cap).total_seconds() / 3600, 2)}
                row["http_status"] = status
                if page:
                    row.update({k: page.get(k) for k in HIST_FIELDS if k in page})
                else:
                    row["note"] = "no scores on page" if html else f"download failed (HTTP {status})"
                append_csv(OUT / "rt_history.csv", row, HIST_FIELDS)
                if html:
                    done_rows.add((f["event_ticker"], s))
                    n_read += 1
                total_read += 1
            progress[f["event_ticker"]] = {
                "event_ticker": f["event_ticker"], "movie": f["movie"], "rt_url": f["rt_url"],
                "settle_time": f["close_time"], "copies_listed": len(stamps), "copies_kept": len(keep),
                "copies_read": n_read, "status": "done" if n_read >= len(keep) else "partial",
                "updated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            write_csv(OUT / "progress.csv", list(progress.values()), PROG_FIELDS)
            rate = (time.time() - t0) / max(total_read, 1)
            print(f"  [{i}/{len(todo)}] {f['movie'][:36]:<36} {len(keep):>3} hourly copies "
                  f"(of {len(stamps)} saved)   {rate:.1f}s per copy")
    except Unavailable as e:
        sys.exit(f"\nStopped: {e}\nArchive.org is overloaded; wait 15-30 minutes and re-run "
                 "(everything so far is saved).")
    except KeyboardInterrupt:
        print("\nStopped by you. Re-run to continue where it left off.")
    hist = read_csv(OUT / "rt_history.csv")
    ok = [r for r in hist if r.get("critics_reviews") not in (None, "")]
    print(f"\n{len(ok)} readable copies across {len({r['event_ticker'] for r in ok})} films in "
          f"{OUT / 'rt_history.csv'}")


if __name__ == "__main__":
    main()
