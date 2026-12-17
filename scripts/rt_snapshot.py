#!/usr/bin/env python3
"""
Snapshot Rotten Tomatoes scores for films with Kalshi markets.

Reads each film's public Rotten Tomatoes page (one request per film per
snapshot) and records the Tomatometer, the exact fresh/rotten counts, the
Top Critics split, the average rating and the audience score.

    python3 scripts/rt_snapshot.py              one pass: snapshot open films that are due
    python3 scripts/rt_snapshot.py --loop       keep running and snapshot on schedule
    python3 scripts/rt_snapshot.py --now        snapshot every open film right now
    python3 scripts/rt_snapshot.py --scheduled  one pass for a scheduled job that keeps no
                                                history: films in release week every run,
                                                others only on hours divisible by 6 (UTC)
    python3 scripts/rt_snapshot.py --backfill   one-time: read the page of every settled
                                                film (genre, rating, director, cast,
                                                final review counts)

Schedule (--loop): hourly once a film is within 8 days of its Kalshi
settlement, every 6 hours before that. Once a day it also re-runs
kalshi_pull.py --skip-candles so newly listed films are picked up.

Keep the Mac awake while looping:
    caffeinate -i python3 scripts/rt_snapshot.py --loop

Each snapshot also records every strike's Kalshi order book (best bid/ask,
size, depth) to data/kalshi/orderbooks.csv, and the film's Metacritic score
to data/mc/snapshots.csv (mc_pull.py), so all three line up in time.

Outputs (data/rt/):
    snapshots.csv  one row per film per snapshot (appended, never overwritten)
    films.csv      one row per film: page, release date, rating, genres,
                   director, producers, cast, review counts when read
    urls.csv       film -> Rotten Tomatoes page. Edit this file to fix a
                   wrong or missing page; your edits are kept.

Uses only the Python standard library.
"""

import argparse
import csv
import glob
import json
import random
import re
import ssl
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from kalshi_pull import Api as KalshiApi  # noqa: E402
K = ROOT / "data" / "kalshi"
RT = ROOT / "data" / "rt"
BASE = "https://www.rottentomatoes.com"

RELEASE_WINDOW_HOURS = 8 * 24
EVERY_HOURS_IN_WINDOW = 1
EVERY_HOURS_BEFORE = 6
LOOP_CHECK_MINUTES = 10
KALSHI_REFRESH_HOURS = 24
PAUSE_SECONDS = (3, 6)  # between page requests, to stay polite

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
                   "(KHTML, like Gecko) Version/17.5 Safari/605.1.15"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

SNAP_FIELDS = [
    "fetched_utc", "event_ticker", "movie", "rt_url", "settle_time", "hours_to_settle",
    "critics_pct", "critics_fresh", "critics_rotten", "critics_reviews",
    "critics_exact_pct", "critics_avg_rating", "certified_fresh",
    "top_pct", "top_fresh", "top_rotten", "top_reviews",
    "audience_pct", "audience_count", "audience_avg_rating",
    "http_status", "error",
]
FILM_FIELDS = [
    "event_ticker", "movie", "rt_url", "rt_title", "release_date", "content_rating",
    "genres", "directors", "producers", "actors",
    "critics_pct", "critics_fresh", "critics_rotten", "critics_reviews",
    "critics_avg_rating", "top_fresh", "top_rotten", "top_reviews",
    "audience_pct", "audience_count", "fetched_utc",
]
URL_FIELDS = ["event_ticker", "movie", "rt_url", "source"]
BOOK_FIELDS = [
    "fetched_utc", "event_ticker", "ticker", "strike",
    "yes_bid", "yes_ask", "yes_bid_size", "yes_ask_size",
    "yes_depth_5c", "no_depth_5c", "yes_levels", "no_levels",
]


class Blocked(Exception):
    pass


# --------------------------------------------------------------------------
# Fetch and parse
# --------------------------------------------------------------------------

def _ssl_context():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


CTX = _ssl_context()
_last_request = [0.0]
_just_fetched = {}  # page fetched while checking a guessed address, reused once


def get_page(url):
    if url in _just_fetched:
        return _just_fetched.pop(url)
    return fetch(url)


def fetch(url):
    """Return (status, html). html is None for 404. Raises Blocked on 403/429."""
    wait = random.uniform(*PAUSE_SECONDS) - (time.time() - _last_request[0])
    if wait > 0:
        time.sleep(wait)
    for attempt in range(3):
        _last_request[0] = time.time()
        req = urllib.request.Request(url, headers=HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=30, context=CTX) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return 404, None
            if e.code in (403, 429):
                raise Blocked(f"HTTP {e.code} from Rotten Tomatoes")
            if attempt == 2:
                return e.code, None
        except urllib.error.URLError as e:
            if "CERTIFICATE_VERIFY_FAILED" in str(e.reason):
                sys.exit("\nSSL certificate error. Run: pip3 install certifi  (then re-run)")
            if attempt == 2:
                return 0, None
        time.sleep(5 * (attempt + 1))
    return 0, None


SCORECARD_RE = re.compile(
    r'<script[^>]*\bid="media-scorecard-json"[^>]*>(.*?)</script>', re.S)
LD_RE = re.compile(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', re.S)


def _pct(s):
    m = re.match(r"\s*(\d+)\s*%?", str(s or ""))
    return int(m.group(1)) if m else None


def _int(x):
    try:
        return int(x)
    except (TypeError, ValueError):
        return None


def _names(v):
    if isinstance(v, dict):
        v = [v]
    return "|".join(x.get("name", "") for x in (v or []) if isinstance(x, dict))


def parse_page(html):
    """Pull scores and film details out of a Rotten Tomatoes film page."""
    m = SCORECARD_RE.search(html or "")
    if not m:
        return None
    try:
        sc = json.loads(m.group(1))
    except json.JSONDecodeError:
        return None
    critics = sc.get("criticsScore") or {}
    overlay = sc.get("overlay") or {}
    # Rotten Tomatoes sometimes hides the Top Critics breakdown for a film
    # (hasCriticsTop false, counts zeroed). Record that as missing, not as 0.
    top = overlay.get("criticsTop") or {}
    if overlay.get("hasCriticsTop") is False:
        top = {}
    aud = sc.get("audienceScore") or {}
    fresh, rotten = _int(critics.get("likedCount")), _int(critics.get("notLikedCount"))
    exact = (round(100 * fresh / (fresh + rotten), 3)
             if fresh is not None and rotten is not None and fresh + rotten else None)
    out = {
        "critics_pct": _pct(critics.get("scorePercent")),
        "critics_fresh": fresh, "critics_rotten": rotten,
        "critics_reviews": _int(critics.get("reviewCount")),
        "critics_exact_pct": exact,
        "critics_avg_rating": critics.get("averageRating") or "",
        "certified_fresh": int(bool(critics.get("certified"))),
        "top_pct": _pct(top.get("scorePercent")),
        "top_fresh": _int(top.get("likedCount")), "top_rotten": _int(top.get("notLikedCount")),
        "top_reviews": _int(top.get("reviewCount")),
        "audience_pct": _pct(aud.get("scorePercent")),
        "audience_count": aud.get("bandedRatingCount") or "",
        "audience_avg_rating": aud.get("averageRating") or "",
    }
    movie = {}
    for block in LD_RE.findall(html):
        try:
            d = json.loads(block)
        except json.JSONDecodeError:
            continue
        if isinstance(d, dict) and d.get("@type") == "Movie":
            movie = d
            break
    genre = movie.get("genre") or []
    out.update({
        "rt_title": movie.get("name", ""),
        "release_date": movie.get("dateCreated", ""),
        "content_rating": movie.get("contentRating", ""),
        "genres": "|".join(genre) if isinstance(genre, list) else str(genre),
        "directors": _names(movie.get("director")),
        "producers": _names(movie.get("producer")),
        "actors": _names(movie.get("actor")),
    })
    return out


# --------------------------------------------------------------------------
# Films and their Rotten Tomatoes pages
# --------------------------------------------------------------------------

def ascii_fold(s):
    """'Joker: Folie à Deux' -> 'Joker: Folie a Deux'."""
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()


def norm(s):
    s = re.sub(r"\s*\(\d{4}\)\s*$", "", ascii_fold(s))  # RT titles can end in "(2024)"
    s = s.lower().replace("&", "and")
    s = re.sub(r"\b(ii|iii|iv)\b", lambda m: {"ii": "2", "iii": "3", "iv": "4"}[m.group(1)], s)
    s = re.sub(r"^(disney's|from the world of john wick:)\s*", "", s)
    return re.sub(r"[^a-z0-9]", "", s)


def slugify(name):
    s = ascii_fold(name).lower().replace("&", "and")
    s = re.sub(r"[’'.:,!?]", "", s)
    return re.sub(r"[^a-z0-9]+", "_", s).strip("_")


def slug_candidates(movie, year):
    """Rotten Tomatoes page addresses don't follow one rule: titles reused
    across years get a year suffix (sometimes the festival year), sequels
    may use roman numerals, and some get a _2 suffix."""
    base = slugify(movie)
    bases = [base]
    if re.search(r"_2$", base):
        bases.append(re.sub(r"_2$", "_ii", base))
    if base.startswith("the_"):
        bases.append(base[4:])
    else:
        bases.append("the_" + base)
    out = []
    for b in bases:
        for c in (f"{b}_{year}", b, f"{b}_{year - 1}", f"{b}_{year}_2", f"{b}_{year - 2}"):
            if c not in out:
                out.append(c)
    return out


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


def load_films():
    """Films from the Kalshi pull (no TV, no dead listings)."""
    rows = read_csv(K / "events.csv")
    if not rows:
        sys.exit("No data/kalshi/events.csv yet. Run scripts/kalshi_pull.py first.")
    return [r for r in rows if r.get("kind", "film") == "film"
            and r.get("status") in ("settled", "open")]


def kalshi_urls():
    out = {}
    for f in glob.glob(str(K / "raw" / "*_events.json")):
        for e in json.loads(Path(f).read_text(encoding="utf-8")):
            for s in e.get("settlement_sources") or []:
                u = (s.get("url") or "").split("?")[0].rstrip("/")
                if re.match(r"https?://(www\.)?rottentomatoes\.com/m/[^/]+$", u):
                    out[e["event_ticker"]] = u
    return out


def load_url_map(films):
    """urls.csv wins (so manual fixes stick); Kalshi's own links fill gaps."""
    existing = {r["event_ticker"]: r for r in read_csv(RT / "urls.csv")}
    from_kalshi = kalshi_urls()
    changed = False
    for f in films:
        et = f["event_ticker"]
        if et not in existing and et in from_kalshi:
            existing[et] = {"event_ticker": et, "movie": f["movie"],
                            "rt_url": from_kalshi[et], "source": "kalshi"}
            changed = True
    if changed:
        write_csv(RT / "urls.csv", sorted(existing.values(), key=lambda r: r["event_ticker"]),
                  URL_FIELDS)
    return existing


def find_url(film, url_map):
    """Known page, or try likely page addresses and check the title matches."""
    et = film["event_ticker"]
    known = url_map.get(et)
    if known and known.get("rt_url"):
        return known["rt_url"]
    if known and known.get("source") == "not found":
        return None
    year = int((film.get("settle_time") or film.get("close_time") or "2026")[:4])
    settled = film.get("status") == "settled"
    for cand in slug_candidates(film["movie"], year):
        url = f"{BASE}/m/{cand}"
        status, html = fetch(url)
        page = parse_page(html) if html else None
        if not page or not page["rt_title"]:
            continue
        title_ok = (norm(page["rt_title"]) in norm(film["movie"])
                    or norm(film["movie"]) in norm(page["rt_title"]))
        # The page must show a release year near Kalshi's settlement year
        # (festival premieres can be up to two years earlier), and a film
        # Kalshi already settled must have reviews: a same-title page from
        # another era usually has neither.
        rel = (page.get("release_date") or "")[:4]
        year_ok = rel.isdigit() and year - 2 <= int(rel) <= year + 1
        reviews_ok = not settled or (page.get("critics_reviews") or 0) >= 10
        if title_ok and year_ok and reviews_ok:
            _just_fetched[url] = (status, html)
            url_map[et] = {"event_ticker": et, "movie": film["movie"], "rt_url": url,
                           "source": "guessed"}
            write_csv(RT / "urls.csv", sorted(url_map.values(), key=lambda r: r["event_ticker"]),
                      URL_FIELDS)
            return url
    url_map[et] = {"event_ticker": et, "movie": film["movie"], "rt_url": "",
                   "source": "not found"}
    write_csv(RT / "urls.csv", sorted(url_map.values(), key=lambda r: r["event_ticker"]),
              URL_FIELDS)
    return None


# --------------------------------------------------------------------------
# Snapshots
# --------------------------------------------------------------------------

def utcnow():
    return datetime.now(timezone.utc)


def ts(iso):
    if not iso:
        return None
    try:
        return datetime.fromisoformat(re.sub(r"\.\d+", "", iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def last_snapshots():
    last = {}
    for r in read_csv(RT / "snapshots.csv"):
        t = ts(r["fetched_utc"])
        if t and not r.get("error"):
            last[r["event_ticker"]] = max(last.get(r["event_ticker"], 0), t)
    return last


def due_films(films, force, scheduled=False):
    now = time.time()
    last = {} if scheduled else last_snapshots()
    out = []
    for f in films:
        settle = ts(f.get("settle_time") or f.get("close_time"))
        if f.get("status") != "open" or not settle:
            continue
        hours_left = (settle - now) / 3600
        if hours_left < -1:
            continue  # already settled; Kalshi status will catch up on next refresh
        every = EVERY_HOURS_IN_WINDOW if hours_left <= RELEASE_WINDOW_HOURS else EVERY_HOURS_BEFORE
        if scheduled:
            due = hours_left <= RELEASE_WINDOW_HOURS or utcnow().hour % EVERY_HOURS_BEFORE == 0
        else:
            due = now - last.get(f["event_ticker"], 0) >= every * 3600 - 120
        if force or due:
            out.append((f, hours_left))
    return sorted(out, key=lambda x: x[1])


def save_film_row(film, url, page):
    rows = {r["event_ticker"]: r for r in read_csv(RT / "films.csv")}
    rows[film["event_ticker"]] = {"event_ticker": film["event_ticker"], "movie": film["movie"],
                                  "rt_url": url, "fetched_utc": utcnow().isoformat(timespec="seconds"),
                                  **page}
    write_csv(RT / "films.csv", sorted(rows.values(), key=lambda r: r["event_ticker"]), FILM_FIELDS)


_kalshi = {"api": None, "off": False}


def _levels(raw):
    """[[price, qty], ...] in dollars, best (highest) price first."""
    out = []
    for lv in raw or []:
        try:
            p, q = float(lv[0]), float(lv[1])
        except (TypeError, ValueError, IndexError):
            continue
        out.append((p / 100 if p > 1 else p, q))  # older responses use cents
    return sorted(out, reverse=True)


def orderbook_snapshot(film, markets_by_event, stamp):
    """Record each strike's Kalshi order book alongside the RT snapshot."""
    if _kalshi["off"]:
        return ""
    if _kalshi["api"] is None:
        _kalshi["api"] = KalshiApi()
    api, n = _kalshi["api"], 0
    for m in markets_by_event.get(film["event_ticker"], []):
        if (m.get("status") or "") in ("finalized", "settled", "determined"):
            continue
        try:
            data = api.get(f"/markets/{m['ticker']}/orderbook", {"depth": 10})
        except (RuntimeError, SystemExit) as e:
            if any(code in str(e) for code in ("401", "403", "IP policy")):
                _kalshi["off"] = True
                print("  Kalshi order book isn't available without an account here; "
                      "skipping order books for this run.")
                return ""
            return f"   book skipped ({str(e)[:60]})"  # Kalshi unreachable: try next hour
        ob = (data or {}).get("orderbook_fp") or (data or {}).get("orderbook") or {}
        yes = _levels(ob.get("yes_dollars") or ob.get("yes"))
        no = _levels(ob.get("no_dollars") or ob.get("no"))
        yb = yes[0] if yes else (None, 0)
        nb = no[0] if no else (None, 0)
        append_csv(K / "orderbooks.csv", {
            "fetched_utc": stamp, "event_ticker": film["event_ticker"], "ticker": m["ticker"],
            "strike": m.get("floor_strike") or m.get("cap_strike"),
            "yes_bid": yb[0], "yes_ask": round(1 - nb[0], 4) if nb[0] is not None else None,
            "yes_bid_size": yb[1], "yes_ask_size": nb[1],
            "yes_depth_5c": round(sum(q for p, q in yes if yb[0] is not None and p >= yb[0] - 0.05), 2),
            "no_depth_5c": round(sum(q for p, q in no if nb[0] is not None and p >= nb[0] - 0.05), 2),
            "yes_levels": json.dumps(yes[:10]), "no_levels": json.dumps(no[:10]),
        }, BOOK_FIELDS)
        n += 1
    return f"   book {n} strikes" if n else ""


_mc = {"mod": None, "off": False, "urls": None}


def mc_snapshot(film, hours_left, info):
    """Metacritic reading for the same film and hour (see mc_pull.py)."""
    if _mc["off"]:
        return ""
    try:
        if _mc["mod"] is None:
            sys.path.insert(0, str(ROOT / "scripts"))
            import mc_pull
            _mc["mod"], _mc["urls"] = mc_pull, mc_pull.load_url_map()
        msg = _mc["mod"].snapshot_film(film, hours_left, _mc["urls"], info)
        if msg.startswith("MC blocked"):
            _mc["off"] = True
            msg += "; Metacritic paused until the loop restarts"
        return msg
    except Exception as e:  # Metacritic trouble must never stop the RT loop
        return f"MC skipped ({str(e)[:60]})"


def snapshot_pass(films, url_map, force=False, scheduled=False):
    todo = due_films(films, force, scheduled)
    if not todo:
        return 0
    stamp = utcnow().strftime("%Y-%m-%d %H:%M UTC")
    print(f"\n[{stamp}] snapshotting {len(todo)} film(s)")
    markets_by_event = {}
    for m in read_csv(K / "markets.csv"):
        markets_by_event.setdefault(m["event_ticker"], []).append(m)
    mc_info = None
    if not _mc["off"]:
        try:
            sys.path.insert(0, str(ROOT / "scripts"))
            import mc_pull
            mc_info = {x["event_ticker"]: x for x in mc_pull.film_info()}
        except Exception:
            mc_info = None
    for f, hours_left in todo:
        url = find_url(f, url_map)
        row = {"fetched_utc": utcnow().isoformat(timespec="seconds"),
               "event_ticker": f["event_ticker"], "movie": f["movie"], "rt_url": url or "",
               "settle_time": f.get("settle_time") or f.get("close_time"),
               "hours_to_settle": round(hours_left, 2)}
        if not url:
            row["error"] = "no Rotten Tomatoes page found (add it to data/rt/urls.csv)"
            print(f"  {f['movie'][:34]:<34}  -- {row['error']}")
            append_csv(RT / "snapshots.csv", row, SNAP_FIELDS)
            continue
        status, html = get_page(url)
        page = parse_page(html) if html else None
        row["http_status"] = status
        if not page:
            row["error"] = "page missing or layout changed"
            print(f"  {f['movie'][:34]:<34}  -- {row['error']} (HTTP {status})")
        else:
            row.update(page)
            save_film_row(f, url, page)
            exact = page["critics_exact_pct"]
            print(f"  {f['movie'][:34]:<34} {hours_left:>6.0f}h to settle   "
                  f"{(str(page['critics_pct']) + '%') if page['critics_pct'] is not None else '--':>4} "
                  f"({exact if exact is not None else '--'})  "
                  f"{page['critics_fresh'] or 0}/{page['critics_reviews'] or 0} fresh   "
                  + (f"top {page['top_fresh']}/{page['top_reviews']}" if page["top_reviews"] is not None
                     else "top -- (not shown by RT)"))
        append_csv(RT / "snapshots.csv", row, SNAP_FIELDS)
        book = orderbook_snapshot(f, markets_by_event, row["fetched_utc"])
        if book:
            print(f"  {'':<34} {book}")
        if mc_info is not None:
            mc = mc_snapshot(f, hours_left, mc_info)
            if mc:
                print(f"  {'':<34}    {mc}")
    return len(todo)


def backfill(films, url_map):
    # re-read a film when its page in urls.csv has changed (e.g. a manual fix)
    current = {et: r.get("rt_url") for et, r in url_map.items()}
    done = {r["event_ticker"] for r in read_csv(RT / "films.csv")
            if r.get("rt_url") and r.get("rt_url") == current.get(r["event_ticker"])}
    todo = [f for f in films if f["event_ticker"] not in done]
    print(f"Reading Rotten Tomatoes pages for {len(todo)} films "
          f"({len(done)} already done). About {len(todo) * 5 // 60 + 1} minutes; "
          f"safe to stop and re-run.")
    missing = []
    for i, f in enumerate(todo, 1):
        url = find_url(f, url_map)
        if not url:
            missing.append(f["movie"])
            print(f"  [{i}/{len(todo)}] {f['movie'][:40]:<40} no page found")
            continue
        status, html = get_page(url)
        page = parse_page(html) if html else None
        if page:
            save_film_row(f, url, page)
            print(f"  [{i}/{len(todo)}] {f['movie'][:40]:<40} {page['critics_pct']}% "
                  f"({page['critics_reviews']} reviews)  Kalshi settled {f.get('final_score') or '-'}")
        else:
            missing.append(f["movie"])
            print(f"  [{i}/{len(todo)}] {f['movie'][:40]:<40} page error (HTTP {status})")
    if missing:
        print(f"\n{len(missing)} films without a page. Add the right link to data/rt/urls.csv "
              "(rt_url column) and re-run --backfill.")


def refresh_kalshi():
    print(f"\n[{utcnow().strftime('%Y-%m-%d %H:%M UTC')}] refreshing Kalshi film list...")
    subprocess.run([sys.executable, str(ROOT / "scripts" / "kalshi_pull.py"), "--skip-candles"],
                   stdout=subprocess.DEVNULL, check=False)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--loop", action="store_true", help="keep running on schedule")
    ap.add_argument("--now", action="store_true", help="snapshot every open film now")
    ap.add_argument("--backfill", action="store_true", help="read every settled film's page once")
    ap.add_argument("--scheduled", action="store_true",
                    help="one pass on a fixed clock schedule (for GitHub Actions)")
    args = ap.parse_args()

    films = load_films()
    url_map = load_url_map(films)

    try:
        if args.backfill:
            backfill(films, url_map)
            return
        if not args.loop:
            n = snapshot_pass(films, url_map, force=args.now, scheduled=args.scheduled)
            if not n:
                print("No films due for a snapshot right now (use --now to force).")
            return
        print("Looping. Leave this window open; press Ctrl+C to stop.")
        ev = K / "events.csv"
        last_refresh = ev.stat().st_mtime if ev.exists() else 0.0
        while True:
            if time.time() - last_refresh > KALSHI_REFRESH_HOURS * 3600:
                refresh_kalshi()
                films = load_films()
                url_map = load_url_map(films)
                last_refresh = time.time()
            try:
                snapshot_pass(films, url_map)
            except Blocked as e:
                print(f"  {e}. Pausing for an hour before trying again.")
                time.sleep(3600)
            time.sleep(LOOP_CHECK_MINUTES * 60)
    except Blocked as e:
        sys.exit(f"\n{e}: Rotten Tomatoes is refusing requests from this network right now. "
                 "Try again later, or from a different network.")
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
