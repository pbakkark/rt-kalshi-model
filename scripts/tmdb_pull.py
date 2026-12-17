#!/usr/bin/env python3
"""
Pull film details from TMDB (The Movie Database) for every Kalshi film
(backlog #4).

    python3 scripts/tmdb_pull.py             find films + download details
    python3 scripts/tmdb_pull.py --refresh   re-download details (cached otherwise)

Needs your TMDB API Read Access Token saved in .tmdb_token in the project
folder. Uses only the Python standard library. Run after kalshi_pull.py and
rt_snapshot.py (it uses the RT title and release date to find each film).

What it collects, all things known before a film's reviews come out:
  - budget, runtime, original language, production companies and countries
  - franchise ("collection") and which installment this is
  - TMDB genres and keywords ("based on novel", "remake", "biography"...)
  - every release date by country and type: festival premieres, limited
    and wide theatrical releases, so we know if critics saw it months ago
  - track record of the director, writers and top-billed cast: how their
    earlier films (released 30+ days before this one) were rated by TMDB users

It does NOT use this film's own TMDB rating or popularity: those come after
release and would leak the answer.

Writes data/tmdb/:
    ids.csv     Kalshi film -> TMDB id, confirmed by matching the director with
                RT's. Rows with a 'check' note deserve a look;
                to fix one, put the right tmdb_id in and set source to
                'manual' (manual rows are never overwritten).
    films.csv   one row per film with the features above
    raw/        cached TMDB responses
"""

import argparse
import csv
import difflib
import json
import re
import ssl
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
K = ROOT / "data" / "kalshi"
RT = ROOT / "data" / "rt"
OUT = ROOT / "data" / "tmdb"
API = "https://api.themoviedb.org/3"
TOKEN_FILE = ROOT / ".tmdb_token"
PRIOR_GAP_DAYS = 30        # earlier films must be out this long before the wide release
MIN_VOTES = 50             # ignore earlier films with fewer TMDB votes than this
TOP_CAST = 4
ID_FIELDS = ["event_ticker", "movie", "settle_time", "search_title", "target_date", "tmdb_id",
             "tmdb_title", "tmdb_release_date", "title_score", "days_off", "source", "check"]


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def _ctx():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


CTX = _ctx()
TOKEN = [""]
_last = [0.0]
CALLS = [0]


def get(path, params=None, tries=5):
    url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    for attempt in range(tries):
        wait = 0.03 - (time.time() - _last[0])
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.time()
        CALLS[0] += 1
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN[0]}",
                                                   "Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30, context=CTX) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 401:
                sys.exit("TMDB says the token is invalid. Copy the 'API Read Access Token' again and "
                         "re-run: pbpaste > .tmdb_token")
            if e.code == 404:
                return None
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(float(e.headers.get("Retry-After") or 2 ** attempt))
                continue
            raise
        except urllib.error.URLError as e:
            if "CERTIFICATE_VERIFY_FAILED" in str(e.reason):
                sys.exit("SSL certificate error. Run: pip3 install certifi  (then re-run)")
            time.sleep(2 ** attempt)
    raise RuntimeError(f"Giving up on {url}")


def cached(kind, key, path, params=None, refresh=False):
    p = OUT / "raw" / kind / f"{key}.json"
    if p.exists() and not refresh:
        return json.loads(p.read_text(encoding="utf-8"))
    d = get(path, params)
    if d is not None:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(d), encoding="utf-8")
    return d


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


def d(s):
    try:
        return date.fromisoformat(str(s)[:10])
    except (TypeError, ValueError):
        return None


def wide_date(f):
    """Kalshi settles the Monday after the wide release, so count back to that Friday.
    (RT's release date is sometimes a festival premiere, so it isn't used here.)"""
    s = d(f["settle_time"])
    return s - timedelta(days=3) if s else d(f["release_date"])


# --------------------------------------------------------------------------
# 1. Find each film's TMDB id
# --------------------------------------------------------------------------

ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6"}


def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\(\d{4}\)", " ", s).replace("&", " and ")
    return " ".join(ROMAN.get(w, w) for w in re.findall(r"[a-z0-9]+", s))


def title_score(a, b):
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ta, tb = set(a.split()), set(b.split())
    small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if small <= big and (len(small) >= 2 or len(min(a, b, key=len)) >= 6):
        return 0.9
    r = difflib.SequenceMatcher(None, a.replace(" ", ""), b.replace(" ", "")).ratio()
    return round(r, 3) if r >= 0.8 else 0.0


def last_names(names):
    out = set()
    for nm in names:
        w = norm(nm).split()
        if w:
            out.add(w[-1])
    return out


def movie_details(mid, refresh=False):
    return cached("movie", mid, f"/movie/{mid}",
                  {"append_to_response": "release_dates,keywords,credits"}, refresh)


def find_id(titles, target, rt_dirs):
    """Best TMDB match by title and date; confirmed by the director when RT lists one."""
    cands = {}
    years = [target.year, target.year - 1, None] if target else [None]
    for t in titles:
        for y in years:
            params = {"query": t, "include_adult": "false"}
            if y:
                params["year"] = y
            res = get("/search/movie", params) or {}
            for c in (res.get("results") or [])[:10]:
                cands[c["id"]] = c
            if any(title_score(c.get("title"), t) == 1.0 for c in cands.values()):
                break
    ranked = []
    for c in cands.values():
        sc = max(max(title_score(c.get("title"), t), title_score(c.get("original_title"), t))
                 for t in titles)
        rd = d(c.get("release_date"))
        off = abs((rd - target).days) if rd and target else 999
        if sc == 0 or off > 1100:          # festival films can premiere 2+ years before wide release
            continue
        ranked.append(((-round(sc, 1), off, -(c.get("vote_count") or 0)), c, sc, off))
    ranked.sort(key=lambda r: r[0])
    want = last_names(rt_dirs)
    if not want:
        return (ranked[0] + ("no RT director",)) if ranked else None
    for r in ranked[:6]:
        m = movie_details(r[1]["id"]) or {}
        got = last_names(c["name"] for c in (m.get("credits") or {}).get("crew") or []
                         if c.get("job") == "Director")
        if want & got:
            return r + ("",)
    return (ranked[0] + ("director differs",)) if ranked else None


def match_ids(films, research=False):
    old = {r["event_ticker"]: r for r in read_csv(OUT / "ids.csv")}
    rows = []
    for i, f in enumerate(films, 1):
        o = old.get(f["event_ticker"])
        if o and (o["source"] == "manual" or (o["tmdb_id"] and not research)):
            rows.append(o)
            continue
        titles = [t for t in dict.fromkeys([re.sub(r"\s*\(\d{4}\)\s*$", "", f["rt_title"]).strip(),
                                            f["movie"]]) if t]
        target = wide_date(f)
        best = find_id(titles, target, [x for x in f["rt_directors"].split("|") if x])
        r = {"event_ticker": f["event_ticker"], "movie": f["movie"], "settle_time": f["settle_time"],
             "search_title": titles[0], "target_date": target.isoformat() if target else "",
             "source": "search"}
        if best:
            _, c, sc, off, note = best
            r.update({"tmdb_id": c["id"], "tmdb_title": c.get("title"),
                      "tmdb_release_date": c.get("release_date"), "title_score": sc, "days_off": off,
                      "check": note or ("title differs" if sc < 0.9 else "")})
        else:
            r.update({"tmdb_id": "", "check": "not found"})
        rows.append(r)
        if i % 25 == 0:
            print(f"  matched {i}/{len(films)}")
    current = {f["event_ticker"] for f in films}
    kept = [o for et, o in old.items() if et not in current]   # films not in this run's list stay
    write_csv(OUT / "ids.csv", rows + kept, ID_FIELDS)
    return rows


# --------------------------------------------------------------------------
# 2. Features
# --------------------------------------------------------------------------

def track_record(credits, role, wide, kind):
    """Earlier films of one person in one role, released 30+ days before `wide`."""
    out = []
    for c in credits.get(kind) or []:
        if kind == "crew" and c.get("job") not in role:
            continue
        if kind == "cast" and (c.get("order") is None or c["order"] > 3):
            continue
        rd = d(c.get("release_date"))
        if not rd or not wide or rd > wide - timedelta(days=PRIOR_GAP_DAYS):
            continue
        out.append((rd, c.get("id"), c.get("vote_average") or 0, c.get("vote_count") or 0))
    return sorted(set(out))


def summarize(records, prefix):
    rated = [r for r in records if r[3] >= MIN_VOTES]
    votes = [r[2] for r in rated]
    return {f"{prefix}_prior_films": len(records),
            f"{prefix}_prior_rated": len(rated),
            f"{prefix}_prior_vote_mean": round(sum(votes) / len(votes), 3) if votes else "",
            f"{prefix}_prior_vote_best": max(votes) if votes else "",
            f"{prefix}_prior_vote_last": votes[-1] if votes else "",
            f"{prefix}_prior_last3_mean": round(sum(votes[-3:]) / len(votes[-3:]), 3) if votes else ""}


def features(f, mid, refresh):
    m = movie_details(mid, refresh)
    if not m:
        return None
    wide = wide_date(f)
    row = {"event_ticker": f["event_ticker"], "movie": f["movie"], "tmdb_id": mid,
           "tmdb_title": m.get("title"), "original_language": m.get("original_language"),
           "budget": m.get("budget") or "", "runtime": m.get("runtime") or "",
           "genres_tmdb": "|".join(g["name"] for g in m.get("genres") or []),
           "keywords": "|".join(k["name"] for k in (m.get("keywords") or {}).get("keywords") or []),
           "companies": "|".join(c["name"] for c in m.get("production_companies") or []),
           "countries": "|".join(c["iso_3166_1"] for c in m.get("production_countries") or []),
           "wide_release": wide.isoformat() if wide else ""}

    # franchise
    col = m.get("belongs_to_collection")
    row["collection"] = col["name"] if col else ""
    if col:
        c = cached("collection", col["id"], f"/collection/{col['id']}", refresh=refresh) or {}
        earlier = [p for p in c.get("parts") or []
                   if d(p.get("release_date")) and wide and d(p["release_date"]) < wide - timedelta(days=PRIOR_GAP_DAYS)]
        row["collection_prior_films"] = len(earlier)
        votes = [p.get("vote_average") for p in earlier if (p.get("vote_count") or 0) >= MIN_VOTES]
        row["collection_prior_vote_mean"] = round(sum(votes) / len(votes), 3) if votes else ""
        row["collection_prior_vote_last"] = votes[-1] if votes else ""
    else:
        row["collection_prior_films"] = 0

    # release dates (type 1 premiere, 2 limited, 3 theatrical, 4 digital)
    first_any, us = None, {}
    cert = ""
    for country in (m.get("release_dates") or {}).get("results") or []:
        for rdt in country.get("release_dates") or []:
            t, rd = rdt.get("type"), d(rdt.get("release_date"))
            if not rd:
                continue
            if t in (1, 2, 3) and (first_any is None or rd < first_any):
                first_any = rd
            if country.get("iso_3166_1") == "US":
                if t not in us or rd < us[t]:
                    us[t] = rd
                if t == 3 and rdt.get("certification"):
                    cert = rdt["certification"]
    row.update({"first_release_any": first_any.isoformat() if first_any else "",
                "us_premiere": us[1].isoformat() if 1 in us else "",
                "us_limited": us[2].isoformat() if 2 in us else "",
                "us_theatrical": us[3].isoformat() if 3 in us else "",
                "us_certification": cert,
                "days_first_release_before_wide": (wide - first_any).days if first_any and wide else ""})

    # people
    credits = m.get("credits") or {}
    directors = [c for c in credits.get("crew") or [] if c.get("job") == "Director"]
    writers = [c for c in credits.get("crew") or [] if c.get("job") in ("Screenplay", "Writer", "Story")]
    cast = sorted(credits.get("cast") or [], key=lambda c: c.get("order", 99))[:TOP_CAST]
    row["directors"] = "|".join(c["name"] for c in directors)
    row["writers"] = "|".join(dict.fromkeys(c["name"] for c in writers))
    row["top_cast"] = "|".join(c["name"] for c in cast)
    for prefix, people, role, kind in (("director", directors, ("Director",), "crew"),
                                       ("writer", writers, ("Screenplay", "Writer", "Story"), "crew"),
                                       ("cast", cast, None, "cast")):
        recs = []
        for p in {p["id"]: p for p in people}.values():
            pc = cached("person", p["id"], f"/person/{p['id']}/movie_credits", refresh=False) or {}
            recs += track_record(pc, role, wide, kind)
        row.update(summarize(sorted(set(recs)), prefix))
    return row


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--refresh", action="store_true", help="re-download film details")
    ap.add_argument("--research", action="store_true", help="redo the id search (manual rows kept)")
    args = ap.parse_args()
    if not TOKEN_FILE.exists():
        sys.exit(f"No token file. Copy your TMDB 'API Read Access Token', then run:\n"
                 f"  cd {ROOT} && pbpaste > .tmdb_token && chmod 600 .tmdb_token")
    TOKEN[0] = TOKEN_FILE.read_text(encoding="utf-8").strip()
    t0 = time.time()

    rt = {r["event_ticker"]: r for r in read_csv(RT / "films.csv")}
    films = []
    for e in read_csv(K / "events.csv"):
        if e.get("kind") != "film" or e.get("status") not in ("settled", "open"):
            continue
        r = rt.get(e["event_ticker"], {})
        films.append({"event_ticker": e["event_ticker"], "movie": e["movie"],
                      "settle_time": e["settle_time"], "rt_title": r.get("rt_title", ""),
                      "release_date": r.get("release_date", ""),
                      "rt_directors": r.get("directors", "") or ""})
    print(f"Finding {len(films)} Kalshi films on TMDB...")
    ids = match_ids(films, args.research)
    found = [r for r in ids if r.get("tmdb_id")]
    flagged = [r for r in ids if r.get("check")]
    print(f"  {len(found)} found, {len(ids) - len(found)} not found, {len(flagged)} worth a look (see ids.csv 'check')")

    print("\nDownloading details and track records...")
    by_t = {f["event_ticker"]: f for f in films}
    rows = []
    for i, r in enumerate(found, 1):
        row = features(by_t[r["event_ticker"]], int(float(r["tmdb_id"])), args.refresh)
        if row:
            rows.append(row)
        if i % 25 == 0:
            print(f"  {i}/{len(found)} films ({CALLS[0]} API calls so far)")
    fields = list(dict.fromkeys(k for row in rows for k in row))
    write_csv(OUT / "films.csv", rows, fields)
    print(f"\nDone in {(time.time() - t0) / 60:.1f} min ({CALLS[0]} API calls). {len(rows)} films in {OUT / 'films.csv'}")
    for r in flagged[:15]:
        print(f"  check ({r['check']}): {r['movie'][:34]:<34} -> {r.get('tmdb_title') or '(none)'} "
              f"{r.get('tmdb_release_date') or ''}")
    if len(flagged) > 15:
        print(f"  ...and {len(flagged) - 15} more in ids.csv")


if __name__ == "__main__":
    main()
