#!/usr/bin/env python3
"""
Pull every critic review (with timestamps) for chosen films through an Apify
Rotten Tomatoes review scraper (automation-lab's by default; deprecated
scrapers are skipped), then check whether the review timestamps can rebuild
the score Kalshi settled on.

    python3 scripts/rt_reviews.py --test          6 films: Avengers, Dune + 4 settled films
    python3 scripts/rt_reviews.py --films KXRT-SEN KXRT-DUNE
    python3 scripts/rt_reviews.py --check         only re-run the comparison (no new pull)

Needs an Apify API token (free account: apify.com -> Settings -> API & Integrations).
The first run asks for it and saves it to .apify_token in this folder (only
you can read that file). Each run is capped at --max-cost dollars (default $2).

Outputs (data/rt/):
    reviews.csv          one row per critic review: critic, outlet, Top Critic,
                         fresh/rotten, original score, every timestamp RT provides
    reviews_raw/<film>.json   the untouched Apify output
    review_check.csv     rebuilt score at Kalshi settlement vs the settled score

Uses only the Python standard library.
"""

import argparse
import csv
import getpass
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
K = ROOT / "data" / "kalshi"
RT = ROOT / "data" / "rt"
TOKEN_FILE = ROOT / ".apify_token"
# Tried in order; deprecated ones are skipped. Override with --actor owner~name.
ACTORS = [
    "automation-lab~rottentomatoes-reviews-scraper",
    "shahidirfan~rotten-tomatoes-reviews-scraper",
    "scraptivo~rottentomatoes-reviews-scraper",
]
API = "https://api.apify.com/v2"

REVIEW_FIELDS = [
    "event_ticker", "movie", "review_id", "sentiment", "original_score",
    "critic", "critic_is_top", "critic_approved", "publication",
    "publication_is_top", "publication_approved", "is_top_review", "language",
    "review_date", "create_date", "scheduled_date", "update_date", "status", "review_url",
]
DATE_FIELDS = ["review_date", "scheduled_date", "create_date", "update_date"]


# --------------------------------------------------------------------------
# Apify
# --------------------------------------------------------------------------

def _ctx():
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


CTX = _ctx()


def get_token():
    tok = os.environ.get("APIFY_TOKEN", "").strip()
    if not tok and TOKEN_FILE.exists():
        tok = TOKEN_FILE.read_text().strip()
    if not tok:
        print("Paste your Apify API token (apify.com -> Settings -> API & Integrations).")
        print("It is saved to .apify_token in this folder; it won't be shown as you paste.")
        tok = getpass.getpass("Apify token: ").strip()
        if not tok:
            sys.exit("No token given.")
        TOKEN_FILE.write_text(tok)
        os.chmod(TOKEN_FILE, 0o600)
    return tok


def api(method, path, token, body=None, params=None):
    url = API + path
    if params:
        url += "?" + "&".join(f"{k}={v}" for k, v in params.items())
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120, context=CTX) as r:
            return r.status, json.loads(r.read().decode() or "null")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "null")
        except json.JSONDecodeError:
            return e.code, None


def actor_info(actor, token):
    """Actor record plus its input schema (from the latest build)."""
    status, resp = api("GET", f"/acts/{actor}", token)
    if status == 401:
        TOKEN_FILE.unlink(missing_ok=True)
        sys.exit("Apify rejected the token. Re-run and paste it again.")
    if status != 200:
        return {"_status": status}, None
    act = resp["data"]
    build = ((act.get("taggedBuilds") or {}).get("latest") or {}).get("buildId")
    schema = None
    if build:
        status, b = api("GET", f"/actor-builds/{build}", token)
        if status == 200:
            d = b["data"]
            schema = d.get("inputSchema") or (d.get("actorDefinition") or {}).get("input")
            if isinstance(schema, str):
                try:
                    schema = json.loads(schema)
                except json.JSONDecodeError:
                    schema = None
    return act, schema


def build_input(schema, urls):
    """Fill the scraper's own input form: our film pages, critic reviews only, no caps."""
    props = (schema or {}).get("properties") or {}
    body = {}
    url_key = next((k for k in props if k in ("startUrls", "urls", "start_urls")), None) \
        or next((k for k, v in props.items() if "url" in k.lower() and v.get("type") == "array"), None)
    if not url_key:
        raise ValueError("can't find the URL field in the scraper's input form")
    p = props[url_key]
    prefill = p.get("prefill") or p.get("default") or []
    as_objects = p.get("editor") == "requestListSources" or (prefill and isinstance(prefill[0], dict))
    body[url_key] = [{"url": u} for u in urls] if as_objects else list(urls)

    for k, v in props.items():
        lk = k.lower()
        if "reviewtype" in lk.replace("_", ""):
            enum = v.get("enum") or (v.get("items") or {}).get("enum") or []
            critic = [e for e in enum if "critic" in str(e).lower() and "top" not in str(e).lower()]
            choice = critic[0] if critic else "critic"
            body[k] = [choice] if v.get("type") == "array" else choice
        elif v.get("type") == "integer" and k != "pageSize" and (
                re.search(r"max.*(review|result|item)|results_wanted", lk)
                or re.search(r"max.*page|max_pages", lk)):
            cap = 10000 if "page" not in lk else 500
            body[k] = min(cap, v.get("maximum", cap))
        elif k == "pageSize" and v.get("maximum"):
            body[k] = v["maximum"]
        elif v.get("type") == "boolean" and "audience" in lk:
            body[k] = False
        elif v.get("type") == "boolean" and "top" in lk and "critic" in lk:
            body[k] = False
    return body


def run_log_tail(run_id, token, lines=40):
    url = f"{API}/actor-runs/{run_id}/log"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=60, context=CTX) as r:
            return "\n".join(r.read().decode("utf-8", "replace").splitlines()[-lines:])
    except Exception as e:  # noqa: BLE001
        return f"(couldn't read the log: {e})"


def run_one(actor, body, token, max_cost):
    """Start one scraper run, wait for it, return its dataset items."""
    status, resp = api("POST", f"/acts/{actor}/runs", token, body, {"maxTotalChargeUsd": max_cost})
    if status not in (200, 201):
        print(f"  Apify said HTTP {status}: {json.dumps(resp)[:400]}")
        return []
    run = resp["data"]
    run_id, dataset = run["id"], run["defaultDatasetId"]
    print(f"  Apify run {run_id} started; waiting for it to finish (a few minutes)...")
    while run["status"] in ("READY", "RUNNING"):
        status, resp = api("GET", f"/actor-runs/{run_id}", token, params={"waitForFinish": 60})
        if status == 200:
            run = resp["data"]
        print(f"    status: {run['status']}")
    if run["status"] != "SUCCEEDED":
        print(f"  Run ended with status {run['status']}; keeping whatever it collected.")
    items, offset = [], 0
    while True:
        status, page = api("GET", f"/datasets/{dataset}/items", token,
                           params={"format": "json", "clean": "true",
                                   "offset": offset, "limit": 1000})
        if status != 200 or not page:
            break
        items += page
        offset += len(page)
        if len(page) < 1000:
            break
    usage = (run.get("usageTotalUsd") or (run.get("stats") or {}).get("usageTotalUsd"))
    if usage is not None:
        print(f"  Apify charges for this run: ${usage:.2f}")
    if not items:
        print("\n  The run returned nothing. Last lines of its log:\n")
        print(run_log_tail(run_id, token))
        print()
    return items


def run_actor(urls, token, max_cost, actors):
    """Try each scraper in turn until one returns reviews."""
    for actor in actors:
        act, schema = actor_info(actor, token)
        if "_status" in act:
            print(f"  {actor}: not available on Apify (HTTP {act['_status']}), skipping")
            continue
        if act.get("isDeprecated"):
            print(f"  {actor}: marked deprecated on Apify, skipping")
            continue
        try:
            body = build_input(schema, urls)
        except ValueError as e:
            print(f"  {actor}: {e}, skipping")
            continue
        print(f"  Using {actor}")
        shown = {k: (v if k not in ("startUrls", "urls") else f"[{len(urls)} films]")
                 for k, v in body.items()}
        print(f"  Input: {json.dumps(shown)}")
        items = run_one(actor, body, token, max_cost)
        if any(is_critic_row(i) for i in items):
            return items
        print(f"  {actor} returned no critic reviews; trying the next scraper.")
    return []


# --------------------------------------------------------------------------
# Flatten (field names differ between scrapers, so try each)
# --------------------------------------------------------------------------

def slug_of(url):
    m = re.search(r"rottentomatoes\.com/m/([^/?#]+)", url or "")
    return m.group(1).lower() if m else None


def first(d, *keys):
    for k in keys:
        v = d.get(k) if isinstance(d, dict) else None
        if v not in (None, ""):
            return v
    return None


def is_critic_row(item):
    t = str(first(item, "reviewType", "type", "rowType", "queryReviewType") or "critic").lower()
    return "audience" not in t and "user" not in t and "metadata" not in t and "title" != t


def item_url(item):
    for k in ("mediaUrl", "reviewsUrl", "sourceUrl", "url", "movieUrl", "inputUrl"):
        if item.get(k):
            return item[k]
    return (item.get("provenance") or {}).get("sourceUrl") or ""


def flatten(item, event_ticker, movie):
    raw = item.get("raw") or {}
    critic = raw.get("critic") or {}
    pub = raw.get("publication") or {}
    both = {**raw, **item}
    sentiment = first(both, "scoreSentiment", "reviewSentiment", "sentiment")
    if sentiment is None and "isFresh" in item:
        sentiment = "POSITIVE" if item.get("isFresh") else "NEGATIVE"
    return {
        "event_ticker": event_ticker, "movie": movie,
        "review_id": first(both, "reviewId", "id"),
        "sentiment": str(sentiment or "").upper(),
        "original_score": first(both, "originalScore", "reviewRating") or "",
        "critic": first(critic, "displayName") or first(both, "reviewerName", "criticName",
                                                        "authorDisplayName") or "",
        "critic_is_top": int(bool(first(critic, "isTopCritic") or first(both, "isTopCritic", "isTop"))),
        "critic_approved": int(bool(critic.get("tomatometerApproved"))),
        "publication": first(pub, "name") or first(both, "publicationName") or "",
        "publication_is_top": int(bool(pub.get("isTopPublication"))),
        "publication_approved": int(bool(pub.get("tomatometerApproved"))),
        "is_top_review": int(bool(raw.get("isTopReview"))),
        "language": first(both, "language") or "",
        "review_date": first(item, "reviewDate") or "",
        "create_date": first(both, "createDate") or "",
        "scheduled_date": first(both, "scheduledDate") or "",
        "update_date": first(both, "updateDate") or "",
        "status": first(both, "status") or "",
        "review_url": first(both, "publicationReviewUrl", "originalReviewUrl",
                            "fullReviewUrl", "reviewUrl") or "",
    }


# --------------------------------------------------------------------------
# Films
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


def films_with_urls():
    events = {r["event_ticker"]: r for r in read_csv(K / "events.csv")
              if r.get("kind", "film") == "film"}
    urls = {r["event_ticker"]: r["rt_url"] for r in read_csv(RT / "urls.csv") if r.get("rt_url")}
    return {et: {**events[et], "rt_url": u} for et, u in urls.items() if et in events}


def pick_test_films(films):
    """The two films settling Monday plus four settled films spread over time."""
    open_now = [f for f in films.values() if f["status"] == "open"]
    open_now.sort(key=lambda f: f["settle_time"])
    settled = sorted([f for f in films.values() if f["status"] == "settled" and f.get("final_score")],
                     key=lambda f: f["settle_time"])
    picks = open_now[:2]
    if settled:
        n = len(settled)
        picks += [settled[int(i * (n - 1) / 3)] for i in range(4)]
    return list({f["event_ticker"]: f for f in picks}.values())


# --------------------------------------------------------------------------
# Check: can timestamps rebuild the settled score?
# --------------------------------------------------------------------------

def ts(s):
    """ISO timestamp, or a day-only date like 'Mar 20, 2024' (taken as end of that day, UTC)."""
    if not s:
        return None
    try:
        return datetime.fromisoformat(re.sub(r"\.\d+", "", s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        pass
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%Y-%m-%d"):
        try:
            d = datetime.strptime(s.strip(), fmt).replace(hour=23, minute=59, tzinfo=timezone.utc)
            return d.timestamp()
        except ValueError:
            continue
    return None


def rebuilt_score(reviews, cutoff, field):
    """Tomatometer from reviews whose `field` timestamp is at or before cutoff."""
    use = [r for r in reviews if r["sentiment"] in ("POSITIVE", "NEGATIVE")
           and (ts(r[field]) or float("inf")) <= cutoff]
    if not use:
        return None, 0
    fresh = sum(r["sentiment"] == "POSITIVE" for r in use)
    return 100 * fresh / len(use), len(use)


def check():
    reviews = read_csv(RT / "reviews.csv")
    if not reviews:
        sys.exit("No data/rt/reviews.csv yet; run a pull first.")
    films = films_with_urls()
    by_film = {}
    for r in reviews:
        by_film.setdefault(r["event_ticker"], []).append(r)
    snaps = read_csv(RT / "snapshots.csv")
    rows = []
    print("\nCAN REVIEW TIMESTAMPS REBUILD THE SCORE?")
    print("Rebuilt = share of fresh reviews among those timestamped before the cutoff.\n")
    for et, revs in by_film.items():
        f = films.get(et, {})
        n_dates = {fld: sum(1 for r in revs if r[fld]) for fld in DATE_FIELDS}
        print(f"{f.get('movie', et)}  ({len(revs)} reviews; timestamps present: "
              + ", ".join(f"{k} {v}" for k, v in n_dates.items()) + ")")
        settle = ts(f.get("settle_time"))
        final = f.get("final_score")
        if settle and final and f.get("status") == "settled":
            for fld in DATE_FIELDS:
                pct, n = rebuilt_score(revs, settle, fld)
                if pct is None:
                    continue
                miss = int(pct + 0.5) - float(final)  # RT shows a rounded whole number
                rows.append({"event_ticker": et, "movie": f.get("movie"), "compare_to": "Kalshi settled score",
                             "at_utc": f.get("settle_time"), "date_field": fld,
                             "rebuilt_pct": round(pct, 2), "rebuilt_reviews": n,
                             "actual_pct": final, "actual_reviews": "", "difference": miss})
                print(f"   at settlement, using {fld:<15}: rebuilt {pct:5.1f}% from {n:>3} reviews"
                      f"  vs Kalshi settled {final}  ({miss:+.0f})")
        film_snaps = [s for s in snaps if s["event_ticker"] == et and s.get("critics_reviews")
                      and not s.get("error")]
        for s in film_snaps:
            for fld in DATE_FIELDS:
                pct, n = rebuilt_score(revs, ts(s["fetched_utc"]), fld)
                if pct is None:
                    continue
                rows.append({"event_ticker": et, "movie": f.get("movie"), "compare_to": "our snapshot",
                             "at_utc": s["fetched_utc"], "date_field": fld,
                             "rebuilt_pct": round(pct, 2), "rebuilt_reviews": n,
                             "actual_pct": s["critics_exact_pct"], "actual_reviews": s["critics_reviews"],
                             "difference": round(pct - float(s["critics_exact_pct"] or 0), 2)})
        if film_snaps:
            last = film_snaps[-1]
            for fld in DATE_FIELDS:
                pct, n = rebuilt_score(revs, ts(last["fetched_utc"]), fld)
                if pct is not None:
                    print(f"   at our snapshot {last['fetched_utc'][:16]}, {fld:<15}: rebuilt "
                          f"{pct:5.1f}% from {n:>3} reviews vs page {last['critics_exact_pct']}% "
                          f"from {last['critics_reviews']}")
    write_csv(RT / "review_check.csv", rows,
              ["event_ticker", "movie", "compare_to", "at_utc", "date_field", "rebuilt_pct",
               "rebuilt_reviews", "actual_pct", "actual_reviews", "difference"])
    kal = [r for r in rows if r["compare_to"] == "Kalshi settled score"]
    if kal:
        print("\nSUMMARY vs Kalshi settled scores")
        for fld in DATE_FIELDS:
            d = [abs(float(r["difference"])) for r in kal if r["date_field"] == fld]
            if d:
                print(f"  {fld:<15} films {len(d)}  exact {sum(x == 0 for x in d)}  "
                      f"within 1 {sum(x <= 1 for x in d)}  avg miss {sum(d) / len(d):.1f}")
    print(f"\nDetails: {RT / 'review_check.csv'}")


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--test", action="store_true", help="pull 6 films and compare")
    ap.add_argument("--films", nargs="*", help="event tickers to pull (see data/rt/urls.csv)")
    ap.add_argument("--check", action="store_true", help="only re-run the comparison")
    ap.add_argument("--max-cost", type=float, default=2.0, help="dollar cap for the Apify run")
    ap.add_argument("--actor", help="Apify scraper to use, as owner~name")
    args = ap.parse_args()

    if args.check:
        check()
        return
    films = films_with_urls()
    if args.test:
        chosen = pick_test_films(films)
    elif args.films:
        missing = [t for t in args.films if t not in films]
        if missing:
            sys.exit(f"No Rotten Tomatoes page known for: {', '.join(missing)} (see data/rt/urls.csv)")
        chosen = [films[t] for t in args.films]
    else:
        ap.print_help()
        return

    print("Pulling critic reviews for:")
    for f in chosen:
        print(f"  {f['event_ticker']:<24} {f['movie']:<34} {f['rt_url']}")
    token = get_token()
    by_slug = {slug_of(f["rt_url"]): f for f in chosen}
    items = run_actor([f["rt_url"] for f in chosen], token, args.max_cost,
                      [args.actor] if args.actor else ACTORS)
    print(f"  {len(items)} items returned")

    rows, unmatched = [], 0
    raw_by_film = {}
    for it in items:
        if not is_critic_row(it):
            continue
        f = by_slug.get(slug_of(item_url(it)))
        if not f and len(chosen) == 1:
            f = chosen[0]
        if not f:
            unmatched += 1
            continue
        raw_by_film.setdefault(f["event_ticker"], []).append(it)
        rows.append(flatten(it, f["event_ticker"], f["movie"]))
    if unmatched:
        print(f"  {unmatched} reviews couldn't be matched to a film (kept in reviews_raw/_unmatched.json)")
    for et, its in raw_by_film.items():
        p = RT / "reviews_raw" / f"{et}.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(its, indent=1), encoding="utf-8")

    # replace these films' rows in reviews.csv, keep everything else
    pulled = set(raw_by_film)
    keep = [r for r in read_csv(RT / "reviews.csv") if r["event_ticker"] not in pulled]
    write_csv(RT / "reviews.csv", keep + rows, REVIEW_FIELDS)
    for et in pulled:
        n = sum(r["event_ticker"] == et for r in rows)
        print(f"  {films[et]['movie']:<34} {n:>4} reviews")
    if not rows:
        print("No reviews came back. Paste the output above to Claude.")
        return
    check()


if __name__ == "__main__":
    main()
