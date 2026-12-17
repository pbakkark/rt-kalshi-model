#!/usr/bin/env python3
"""
Metacritic critic scores for films with Kalshi markets (backlog #5).

    python3 scripts/mc_pull.py --backfill   one-time: every film's Metacritic page
    python3 scripts/mc_pull.py --now        snapshot the open films right now

rt_snapshot.py --loop also calls this for open films, so Metacritic and Rotten
Tomatoes are recorded side by side every hour of release week.

Reads each film's public Metacritic critic-reviews page (one request per film,
3-6 seconds apart). Metacritic's search page is off limits to scripts, so the
page address is guessed from the title and confirmed with the IMDb id that
TMDB gave us (run tmdb_pull.py first). Uses only the Python standard library.

From each page:
  - Metascore, number of reviews, and how many were positive, mixed, negative
  - the 10 reviews the page shows first, each with its date and score (the
    rest load in the browser, so they aren't read; the dates still show how
    early reviews were in)
  - title, release date and IMDb id, to confirm it's the right film

Outputs (data/mc/):
    urls.csv       film -> Metacritic page. Fix a wrong or missing page by
                   editing mc_url and setting source to 'manual'.
    films.csv      latest reading per film
    reviews.csv    the sampled reviews with their dates
    snapshots.csv  one row per open film per snapshot (appended)
"""

import argparse
import csv
import json
import random
import re
import ssl
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
K = ROOT / "data" / "kalshi"
RT = ROOT / "data" / "rt"
TM = ROOT / "data" / "tmdb"
OUT = ROOT / "data" / "mc"
BASE = "https://www.metacritic.com"
PAUSE_SECONDS = (3, 6)
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
                   "(KHTML, like Gecko) Version/17.5 Safari/605.1.15"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}
URL_FIELDS = ["event_ticker", "movie", "mc_url", "source", "check"]
FILM_FIELDS = ["event_ticker", "movie", "mc_url", "mc_title", "mc_release_date", "mc_imdb_id",
               "metascore", "mc_reviews", "mc_positive", "mc_mixed", "mc_negative",
               "mc_normalized_score", "mc_sentiment", "fetched_utc"]
SNAP_FIELDS = ["fetched_utc", "event_ticker", "movie", "mc_url", "settle_time", "hours_to_settle",
               "metascore", "mc_reviews", "mc_positive", "mc_mixed", "mc_negative",
               "mc_normalized_score", "http_status", "error"]
REVIEW_FIELDS = ["event_ticker", "movie", "publication", "author", "score", "date", "fetched_utc"]


class Blocked(Exception):
    pass


# --------------------------------------------------------------------------
# Fetch
# --------------------------------------------------------------------------

def _ctx():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


CTX = _ctx()
_last = [0.0]


def fetch(url):
    """(status, html); html None on 404. Raises Blocked on 403/429."""
    wait = random.uniform(*PAUSE_SECONDS) - (time.time() - _last[0])
    if wait > 0:
        time.sleep(wait)
    for attempt in range(3):
        _last[0] = time.time()
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=30, context=CTX) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return 404, None
            if e.code in (403, 429):
                raise Blocked(f"HTTP {e.code} from Metacritic")
            if attempt == 2:
                return e.code, None
        except urllib.error.URLError as e:
            if "CERTIFICATE_VERIFY_FAILED" in str(e.reason):
                sys.exit("SSL certificate error. Run: pip3 install certifi  (then re-run)")
            if attempt == 2:
                return 0, None
        time.sleep(5 * (attempt + 1))
    return 0, None


# --------------------------------------------------------------------------
# Parse the page's embedded data (Nuxt payload)
# --------------------------------------------------------------------------

PAYLOAD_RE = re.compile(r'<script[^>]*id="__NUXT_DATA__"[^>]*>(.*?)</script>', re.S)
WRAPPERS = {"Reactive", "ShallowReactive", "Ref", "ShallowRef"}


def decode_payload(html):
    m = PAYLOAD_RE.search(html or "")
    if not m:
        return None
    try:
        arr = json.loads(m.group(1))
    except json.JSONDecodeError:
        return None
    memo = {}

    def res(i, depth=0):
        if not isinstance(i, int) or i < 0 or i >= len(arr) or depth > 60:
            return None
        if i in memo:
            return memo[i]
        v = arr[i]
        if isinstance(v, list) and v and isinstance(v[0], str):
            tag = v[0]
            out = res(v[1], depth + 1) if tag in WRAPPERS and len(v) > 1 else \
                (v[1] if tag == "Date" and len(v) > 1 else None)
            memo[i] = out
        elif isinstance(v, list):
            out = memo[i] = []          # registered first, so loops in the data can't recurse forever
            out.extend(res(x, depth + 1) for x in v)
        elif isinstance(v, dict):
            out = memo[i] = {}
            out.update({k: res(x, depth + 1) for k, x in v.items()})
        else:
            out = memo[i] = v
        return out

    return arr, res


def parse_page(html):
    dec = decode_payload(html)
    if not dec:
        return None
    arr, res = dec
    product = summary = None
    reviews = []
    for i, v in enumerate(arr):
        if not isinstance(v, dict):
            continue
        keys = v.keys()
        if product is None and {"releaseDate", "slug", "title"} <= keys and "imdbId" in keys:
            product = res(i)
        elif {"score", "reviewCount", "positiveCount"} <= keys:
            s = res(i)
            if "critic-reviews" in str(s.get("url") or "") and summary is None:
                summary = s
        elif {"publicationName", "score", "date"} <= keys:
            r = res(i)
            reviews.append({"publication": r.get("publicationName"), "author": r.get("author"),
                            "score": r.get("score"), "date": r.get("date")})
    if not product:
        return None
    summary = summary or (product.get("criticScoreSummary") or {})
    return {
        "mc_title": product.get("title"), "mc_release_date": product.get("releaseDate"),
        "mc_imdb_id": product.get("imdbId"), "mc_slug": product.get("slug"),
        "metascore": summary.get("score"), "mc_reviews": summary.get("reviewCount"),
        "mc_positive": summary.get("positiveCount"), "mc_mixed": summary.get("neutralCount"),
        "mc_negative": summary.get("negativeCount"), "mc_normalized_score": summary.get("normalizedScore"),
        "mc_sentiment": summary.get("sentiment"), "reviews": reviews,
    }


# --------------------------------------------------------------------------
# Find each film's page
# --------------------------------------------------------------------------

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


def d(s):
    try:
        return date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return None


def slugify(t):
    t = unicodedata.normalize("NFKD", t or "").encode("ascii", "ignore").decode().lower()
    t = re.sub(r"\(\d{4}\)", " ", t).replace("&", " and ")
    t = re.sub(r"['’`]", "", t)
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-")


def norm(t):
    return slugify(t).replace("-", "")


def film_info():
    """Kalshi films with their titles, wide-release date and TMDB IMDb id."""
    rt = {r["event_ticker"]: r for r in read_csv(RT / "films.csv")}
    tm = {r["event_ticker"]: r for r in read_csv(TM / "ids.csv")}
    films = []
    for e in read_csv(K / "events.csv"):
        if e.get("kind") != "film" or e.get("status") not in ("settled", "open"):
            continue
        imdb, tmdb_title = "", ""
        t = tm.get(e["event_ticker"])
        if t and t.get("tmdb_id"):
            p = TM / "raw" / "movie" / f"{int(float(t['tmdb_id']))}.json"
            if p.exists():
                m = json.loads(p.read_text(encoding="utf-8"))
                imdb, tmdb_title = m.get("imdb_id") or "", m.get("title") or ""
        s = d(e.get("settle_time"))
        films.append({**e, "rt_title": (rt.get(e["event_ticker"]) or {}).get("rt_title", ""),
                      "tmdb_title": tmdb_title, "imdb_id": imdb,
                      "wide": s - timedelta(days=3) if s else None})
    return films


def slug_candidates(f):
    titles = [re.sub(r"\s*\(\d{4}\)\s*$", "", f["rt_title"] or ""), f["tmdb_title"], f["movie"]]
    out = []
    y = f["wide"].year if f["wide"] else None
    for t in titles:
        s = slugify(t)
        if not s:
            continue
        variants = [s, slugify((t or "").replace(".", "")), s.replace("-and-", "-"), re.sub(r"^the-", "", s)]
        if ":" in (t or ""):
            variants.append(slugify(t.split(":")[0]))
        for v in variants:
            out.append(v)
            if y:
                out += [f"{v}-{y}", f"{v}-{y - 1}"]
    return list(dict.fromkeys(o for o in out if o))


def confirm(f, page):
    """Right film? IMDb id if both sides have one, else title and date."""
    if f["imdb_id"] and page.get("mc_imdb_id"):
        return f["imdb_id"] == page["mc_imdb_id"]
    rd = d(page.get("mc_release_date"))
    title_ok = norm(page.get("mc_title")) in {norm(f["rt_title"]), norm(f["tmdb_title"]), norm(f["movie"])}
    return title_ok and rd is not None and f["wide"] is not None and abs((rd - f["wide"]).days) <= 400


def page_url(slug):
    return f"{BASE}/movie/{slug}/critic-reviews/"


def find_page(f, url_map, tries=12):
    """Return (url, page) for the film, using urls.csv first, then guesses."""
    known = url_map.get(f["event_ticker"])
    if known and known.get("mc_url"):
        status, html = fetch(known["mc_url"])
        page = parse_page(html) if html else None
        if page:
            return known["mc_url"], page, status
        if known.get("source") == "manual":
            return known["mc_url"], None, status
    for slug in slug_candidates(f)[:tries]:
        url = page_url(slug)
        status, html = fetch(url)
        page = parse_page(html) if html else None
        if page and confirm(f, page):
            url_map[f["event_ticker"]] = {"event_ticker": f["event_ticker"], "movie": f["movie"],
                                          "mc_url": url, "source": "guess", "check": ""}
            write_csv(OUT / "urls.csv", list(url_map.values()), URL_FIELDS)
            return url, page, status
    return None, None, None


def save(f, url, page, stamp):
    rows = {r["event_ticker"]: r for r in read_csv(OUT / "films.csv")}
    rows[f["event_ticker"]] = {"event_ticker": f["event_ticker"], "movie": f["movie"], "mc_url": url,
                               "fetched_utc": stamp, **{k: v for k, v in page.items() if k != "reviews"}}
    write_csv(OUT / "films.csv", sorted(rows.values(), key=lambda r: r["event_ticker"]), FILM_FIELDS)
    old = [r for r in read_csv(OUT / "reviews.csv") if r["event_ticker"] != f["event_ticker"]]
    new = [{"event_ticker": f["event_ticker"], "movie": f["movie"], "fetched_utc": stamp, **r}
           for r in page["reviews"]]
    write_csv(OUT / "reviews.csv", old + new, REVIEW_FIELDS)


def load_url_map():
    return {r["event_ticker"]: r for r in read_csv(OUT / "urls.csv")}


# --------------------------------------------------------------------------
# Modes
# --------------------------------------------------------------------------

def snapshot_film(f, hours_left, url_map=None, info=None):
    """One snapshot of one open film; used by rt_snapshot.py --loop. Returns a short status."""
    url_map = url_map if url_map is not None else load_url_map()
    info = info or {x["event_ticker"]: x for x in film_info()}
    fi = info.get(f["event_ticker"])
    if not fi:
        return "MC: film unknown (run tmdb_pull.py)"
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    row = {"fetched_utc": stamp, "event_ticker": f["event_ticker"], "movie": f["movie"],
           "settle_time": f.get("settle_time"), "hours_to_settle": round(hours_left, 2)}
    try:
        url, page, status = find_page(fi, url_map)
    except Blocked as e:
        row["error"] = str(e)
        append_csv(OUT / "snapshots.csv", row, SNAP_FIELDS)
        return f"MC blocked ({e})"
    row.update({"mc_url": url or "", "http_status": status})
    if not page:
        row["error"] = "no Metacritic page found" if not url else "page missing or layout changed"
        append_csv(OUT / "snapshots.csv", row, SNAP_FIELDS)
        return f"MC: {row['error']}"
    row.update({k: page.get(k) for k in SNAP_FIELDS if k in page})
    append_csv(OUT / "snapshots.csv", row, SNAP_FIELDS)
    save(fi, url, page, stamp)
    if page["metascore"] is None:
        return f"MC: no Metascore yet ({page['mc_reviews'] or 0} reviews)"
    return (f"MC {page['metascore']} ({page['mc_reviews']} reviews: {page['mc_positive']} pos / "
            f"{page['mc_mixed']} mixed / {page['mc_negative']} neg)")


def backfill(redo=False):
    films = film_info()
    url_map = load_url_map()
    done = {r["event_ticker"] for r in read_csv(OUT / "films.csv")}
    todo = [f for f in films if redo or f["event_ticker"] not in done]
    print(f"Reading Metacritic pages for {len(todo)} films ({len(done)} already done). "
          f"Roughly {len(todo) * 9 // 60 + 1} minutes; safe to stop and re-run.")
    missing = []
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for i, f in enumerate(todo, 1):
        url, page, status = find_page(f, url_map)
        if page:
            save(f, url, page, stamp)
            print(f"  [{i}/{len(todo)}] {f['movie'][:38]:<38} Metascore {page['metascore'] if page['metascore'] is not None else '--':>3} "
                  f"({page['mc_reviews'] or 0} reviews)  RT settled {f.get('final_score') or '-'}")
        else:
            missing.append(f)
            print(f"  [{i}/{len(todo)}] {f['movie'][:38]:<38} no page found")
            if f["event_ticker"] not in url_map:
                url_map[f["event_ticker"]] = {"event_ticker": f["event_ticker"], "movie": f["movie"],
                                              "mc_url": "", "source": "", "check": "not found"}
                write_csv(OUT / "urls.csv", list(url_map.values()), URL_FIELDS)
    if missing:
        print(f"\n{len(missing)} films without a page: " + ", ".join(m["movie"] for m in missing[:15])
              + ("..." if len(missing) > 15 else ""))
        print("If one exists, put its address in data/mc/urls.csv (mc_url), set source to 'manual', and re-run.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--backfill", action="store_true", help="read every film's page once")
    ap.add_argument("--redo", action="store_true", help="with --backfill: re-read films already done")
    ap.add_argument("--now", action="store_true", help="snapshot open films now")
    args = ap.parse_args()
    try:
        if args.backfill:
            backfill(args.redo)
        elif args.now:
            info = {x["event_ticker"]: x for x in film_info()}
            url_map = load_url_map()
            now = time.time()
            for e in read_csv(K / "events.csv"):
                if e.get("kind") == "film" and e.get("status") == "open":
                    st = datetime.fromisoformat(e["settle_time"].replace("Z", "+00:00")).timestamp()
                    print(f"  {e['movie'][:38]:<38} " + snapshot_film(e, (st - now) / 3600, url_map, info))
        else:
            ap.print_help()
    except Blocked as e:
        sys.exit(f"\nStopped: {e}. Metacritic is refusing requests; wait an hour and re-run "
                 "(finished films are saved).")


if __name__ == "__main__":
    main()
