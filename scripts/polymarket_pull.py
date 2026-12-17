#!/usr/bin/env python3
"""
Pull Polymarket's Rotten Tomatoes markets and match them to our Kalshi films
(backlog #3).

    python3 scripts/polymarket_pull.py                 search + price history
    python3 scripts/polymarket_pull.py --reuse-events  skip the search, use the
                                                       saved raw/events.json
    python3 scripts/polymarket_pull.py --refresh       re-download all prices

Run after kalshi_pull.py. Public data: no account, key or wallet needed.
Uses only the Python standard library.

Steps
  1. Find every Polymarket event whose title mentions Rotten Tomatoes
     (Gamma API search, including closed markets).
  2. Read each market's threshold. Polymarket has used two layouts:
       cumulative  "60+" = at least 60 (= Kalshi "Above 59")
       brackets    "<60", "60-69", "70-79", "90+" (pick one range)
     Audience-score and head-to-head markets are skipped.
  3. Read the resolution date from the rules text and match each event to a
     Kalshi film by title. same_settle = both venues read RT on the same day
     (some Polymarket events settle a week later than Kalshi's).
  4. Download Yes prices for matched films:
       3-hour prices for the market's whole life (kept permanently), and
       30-minute prices for the last 15 days before settlement when
       Polymarket still has them (roughly the last 3 months of films).
     Prices are downloaded per market, so re-runs only fetch what's missing.

Writes data/polymarket/:
    events.csv        one row per Polymarket event, with the Kalshi match
    markets.csv       one row per market (threshold, Yes token, resolution)
    prices/<kalshi event>.csv   Yes-price history per market
    raw/events.json   untouched API response (for checking the parsing)
"""

import argparse
import csv
import difflib
import json
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
K = ROOT / "data" / "kalshi"
OUT = ROOT / "data" / "polymarket"
GAMMA = "https://gamma-api.polymarket.com"
DATA = "https://data-api.polymarket.com"
QUERIES = ["rotten tomatoes", "rotten tomatoes score", "tomatometer"]
MATCH_DAYS = 21          # title must match; dates may differ by up to this
SAME_SETTLE_DAYS = 1.5   # counts as "same settlement"
FINE_BUCKET, COARSE_BUCKET = 1800, 10800
FINE_KEEP_DAYS = 95      # 30-minute data is kept for roughly 90 days
PRICE_FIELDS = ["kalshi_event", "pm_event_id", "pm_market_id", "kind", "lo", "hi",
                "kalshi_equiv_strike", "timestamp", "price", "resolution_seconds", "bucket"]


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
_last = [0.0]
CALLS = [0]


def get(url, params=None, tries=5):
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    for attempt in range(tries):
        wait = 0.2 - (time.time() - _last[0])
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.time()
        CALLS[0] += 1
        req = urllib.request.Request(url, headers={"Accept": "application/json",
                                                   "User-Agent": "rt-kalshi-model/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=40, context=CTX) as r:
                return json.loads(r.read().decode("utf-8") or "null")
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504):
                time.sleep(float(e.headers.get("Retry-After") or 2 ** attempt))
                continue
            if e.code in (400, 404):
                body = e.read().decode("utf-8", "replace")[:300]
                return {"_error": e.code, "_body": body}
            raise
        except urllib.error.URLError as e:
            if "CERTIFICATE_VERIFY_FAILED" in str(e.reason):
                sys.exit("SSL certificate error. Run: pip3 install certifi  (then re-run)")
            time.sleep(2 ** attempt)
    raise RuntimeError(f"Giving up on {url}")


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


def ts(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(re.sub(r"\.\d+", "", str(s)).replace("Z", "+00:00").replace(" ", "T"))
        return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return None


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if t else ""


def jlist(v):
    """Gamma returns some lists as JSON strings."""
    if isinstance(v, list):
        return v
    try:
        return json.loads(v) if v else []
    except (TypeError, json.JSONDecodeError):
        return []


# --------------------------------------------------------------------------
# 1. Find events
# --------------------------------------------------------------------------

def find_events():
    found = {}
    for q in QUERIES:
        for status in ("closed", "active"):
            page = 1
            while page <= 40:
                d = get(f"{GAMMA}/public-search", {"q": q, "events_status": status,
                                                   "keep_closed_markets": 1,
                                                   "limit_per_type": 50, "page": page})
                if not isinstance(d, dict) or d.get("_error"):
                    break
                evs = d.get("events") or []
                for e in evs:
                    text = (e.get("title") or "") + " " + (e.get("slug") or "").replace("-", " ")
                    if re.search(r"rotten\s*tomato|tomatometer", text, re.I):
                        found[str(e["id"])] = e
                if not (d.get("pagination") or {}).get("hasMore") or not evs:
                    break
                page += 1
    full = {}
    for i, eid in enumerate(sorted(found), 1):
        d = get(f"{GAMMA}/events/{eid}")
        full[eid] = d if isinstance(d, dict) and not d.get("_error") else found[eid]
        if i % 25 == 0:
            print(f"  read {i}/{len(found)} events")
    p = OUT / "raw" / "events.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(list(full.values()), indent=1), encoding="utf-8")
    return list(full.values())


# --------------------------------------------------------------------------
# 2. Parse events and markets
# --------------------------------------------------------------------------

QUOTES = (('"', '"'), ("“", "”"), ("'", "'"), ("‘", "’"))


def movie_from_title(title):
    t = title or ""
    for a, b in QUOTES:
        r = re.search(re.escape(a) + r"(.+?)" + re.escape(b), t)
        if r:
            return r.group(1).strip(" ?.")
    t = re.sub(r"(?i)\s*[-–:]?\s*(rotten tomatoes|tomatometer).*$", "", t)
    t = re.sub(r"(?i)^(will\s+|what will\s+)", "", t)
    return t.strip().strip('?:· -').strip()


def event_type(title):
    t = (title or "").lower()
    if "audience" in t:
        return "audience"
    if "have a higher" in t or re.search(r"\b(?:vs\.?|versus)\s.*\bhigher\b", t):
        return "compare"
    if re.search(r"\bseason\s+\d|\bseries\b", t):
        return "tv"
    return "critics"


def _strip_quoted(q):
    for a, b in QUOTES:
        q = re.sub(re.escape(a) + r".+?" + re.escape(b), " ", q)
    return q


RANGE = re.compile(r"(\d{1,3})\s*%?\s*(?:-|–|—|to|and)\s*(\d{1,3})\s*%?")


def parse_threshold(m):
    """Return (kind, lo, hi). kind: ge (at least lo), gt (above lo), lt (below lo),
    between (lo..hi). (None, None, None) if unreadable or not a critics market."""
    lab = str(m.get("groupItemTitle") or "").lower().strip()
    q = str(m.get("question") or "").lower()
    if "audience" in q or "audience" in lab:
        return None, None, None
    qs = _strip_quoted(q)
    r = re.fullmatch(r"(\d{1,3})\s*%?\s*\+", lab) or re.fullmatch(r"(?:≥|>=)\s*(\d{1,3})\s*%?", lab)
    if r:
        return "ge", int(r.group(1)), None
    r = re.fullmatch(r"(?:<|＜|under|below)\s*(\d{1,3})\s*%?", lab)
    if r:
        return "lt", int(r.group(1)), None
    r = re.fullmatch(r"(?:>|above|over)\s*(\d{1,3})\s*%?", lab)
    if r:
        return "gt", int(r.group(1)), None
    for text in (qs, lab):          # brackets: the question is more precise than the label
        r = RANGE.search(text)
        if r and int(r.group(1)) < int(r.group(2)):
            return "between", int(r.group(1)), int(r.group(2))
    r = (re.search(r"(\d{1,3})\s*%?\s*\+", qs) or re.search(r"at least\D{0,12}?(\d{1,3})", qs)
         or re.search(r"(\d{1,3})\s*%?\s*or (?:higher|more|above|greater)", qs))
    if r:
        return "ge", int(r.group(1)), None
    r = re.search(r"(?:above|more than|over|greater than|higher than|>)\D{0,6}(\d{1,3})", qs)
    if r:
        return "gt", int(r.group(1)), None
    r = re.search(r"(?:below|under|less than|lower than|<)\D{0,6}(\d{1,3})", qs)
    if r:
        return "lt", int(r.group(1)), None
    return None, None, None


MONTH = re.compile(r"(?:as of|on)\s+(?:[A-Z][a-z]+day,?\s+)?([A-Z][a-z]{2,8})\.?\s+(\d{1,2})"
                   r"(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?")


def resolve_time(e):
    """When Polymarket reads RT for this event (epoch seconds, ~10 AM ET)."""
    mk = e.get("markets") or [{}]
    fallback = ts(mk[0].get("endDate")) or ts(e.get("endDate")) or ts(mk[0].get("closedTime")) \
        or ts(e.get("closedTime"))
    desc = (e.get("description") or "") + " " + (mk[0].get("description") or "")
    for r in MONTH.finditer(desc):
        mon, day, yr = r.groups()
        for fmt in ("%B", "%b"):
            try:
                month = datetime.strptime(mon[:3] if fmt == "%b" else mon, fmt).month
                break
            except ValueError:
                month = None
        if not month:
            continue
        year = int(yr) if yr else datetime.fromtimestamp(fallback or time.time(), timezone.utc).year
        try:
            t = datetime(year, month, int(day), 15, tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
        if not yr and fallback and t < fallback - 200 * 86400:
            t = datetime(year + 1, month, int(day), 15, tzinfo=timezone.utc).timestamp()
        return t, "rules"
    return fallback, "end_date" if fallback else ""


def parse(events):
    ev_rows, mk_rows = [], []
    for e in events:
        movie = movie_from_title(e.get("title"))
        etype = event_type(e.get("title"))
        rt, rt_src = resolve_time(e)
        kinds = []
        for m in e.get("markets") or []:
            kind, lo, hi = parse_threshold(m) if etype == "critics" else (None, None, None)
            kinds.append(kind)
            outcomes = [str(o).lower() for o in jlist(m.get("outcomes"))]
            tokens = jlist(m.get("clobTokenIds"))
            prices = jlist(m.get("outcomePrices"))
            yes_i = outcomes.index("yes") if "yes" in outcomes else 0
            final_yes = None
            if m.get("closed") and prices:
                try:
                    p = float(prices[yes_i])
                    final_yes = 1 if p > 0.99 else 0 if p < 0.01 else p
                except (ValueError, IndexError):
                    pass
            equiv = lo - 1 if kind in ("ge", "lt") else lo if kind == "gt" else None
            mk_rows.append({
                "pm_event_id": e.get("id"), "movie": movie, "pm_market_id": m.get("id"),
                "question": m.get("question"), "label": m.get("groupItemTitle"),
                "kind": kind, "lo": lo, "hi": hi, "kalshi_equiv_strike": equiv,
                "yes_means": {"ge": f"score >= {lo}", "gt": f"score > {lo}", "lt": f"score < {lo}",
                              "between": f"{lo} <= score <= {hi}"}.get(kind, ""),
                "yes_token": tokens[yes_i] if len(tokens) > yes_i else "",
                "condition_id": m.get("conditionId"), "closed": m.get("closed"),
                "final_yes": final_yes, "volume": m.get("volumeNum") or m.get("volume"),
                "best_bid": m.get("bestBid"), "best_ask": m.get("bestAsk")})
        good = [k for k in kinds if k]
        layout = ("brackets" if any(k in ("between", "lt") for k in good)
                  else "cumulative" if good else "")
        ev_rows.append({"pm_event_id": e.get("id"), "pm_slug": e.get("slug"),
                        "pm_title": e.get("title"), "movie": movie, "event_type": etype,
                        "layout": layout, "pm_resolve_time": iso(rt), "resolve_source": rt_src,
                        "closed": e.get("closed"), "volume": e.get("volume"),
                        "n_markets": len(kinds), "n_parsed": len(good)})
    return ev_rows, mk_rows


# --------------------------------------------------------------------------
# 3. Match to Kalshi
# --------------------------------------------------------------------------

ROMAN = {"ii": "2", "iii": "3", "iv": "4", "v": "5", "vi": "6"}


def tokens(s):
    s = (s or "").lower().replace("&", " and ")
    s = re.sub(r"\(\d{4}\)", " ", s)
    return [ROMAN.get(w, w) for w in re.findall(r"[a-z0-9]+", s)]


def title_score(a, b):
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    if ta == tb:
        return 1.0
    small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    if set(small) <= set(big) and (len(small) >= 2 or len(small[0]) >= 5):
        return 0.9
    r = difflib.SequenceMatcher(None, "".join(ta), "".join(tb)).ratio()
    return r if r >= 0.85 else 0.0


def match(ev_rows):
    kal = [r for r in read_csv(K / "events.csv")
           if r.get("kind", "film") == "film" and r.get("status") in ("settled", "open")]
    for e in ev_rows:
        best = None
        if e["event_type"] == "critics":
            t = ts(e["pm_resolve_time"])
            for k in kal:
                sc = title_score(e["movie"], k["movie"])
                if not sc:
                    continue
                gap = abs((ts(k["settle_time"]) or 0) - t) / 86400 if t else None
                if gap is not None and gap > MATCH_DAYS:
                    continue
                key = (gap if gap is not None else 99, -sc)
                if best is None or key < best[0]:
                    best = (key, k, gap, sc)
        k = best[1] if best else {}
        e["kalshi_event"] = k.get("event_ticker", "")
        e["kalshi_movie"] = k.get("movie", "")
        e["kalshi_settle"] = k.get("settle_time", "")
        e["days_apart"] = round(best[2], 2) if best and best[2] is not None else ""
        e["same_settle"] = bool(best and best[2] is not None and best[2] <= SAME_SETTLE_DAYS)
        e["title_score"] = round(best[3], 2) if best else ""
    return ev_rows


# --------------------------------------------------------------------------
# 4. Price history
# --------------------------------------------------------------------------

def _series(params):
    pts, cursor = [], None
    while True:
        p = {"token_id": params["token_id"], "cursor": cursor} if cursor else params
        d = get(f"{DATA}/v2/prices-history", p)
        if not isinstance(d, dict) or d.get("_error"):
            if isinstance(d, dict) and d.get("_error") == 400:
                print(f"    note: {d.get('_body', '')[:120]}")
            return pts
        pts += d.get("data") or []
        cursor = (d.get("pagination") or {}).get("next_cursor")
        if not cursor:
            return pts


def history(token, resolve):
    """3-hour prices for the whole life + 30-minute prices for the last 15 days."""
    out = []
    for p in _series({"token_id": token, "interval": "max", "bucket_seconds": COARSE_BUCKET}):
        out.append((p, COARSE_BUCKET))
    now = time.time()
    if resolve and now - resolve < FINE_KEEP_DAYS * 86400:
        end = min(resolve + 43200, now - 60)
        start = end - 15 * 86400 + 60
        for p in _series({"token_id": token, "start": int(start), "end": int(end),
                          "bucket_seconds": FINE_BUCKET}):
            out.append((p, FINE_BUCKET))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--reuse-events", action="store_true", help="skip the search; use raw/events.json")
    ap.add_argument("--refresh", action="store_true", help="re-download all price history")
    args = ap.parse_args()
    t0 = time.time()

    raw = OUT / "raw" / "events.json"
    if args.reuse_events and raw.exists():
        events = json.loads(raw.read_text(encoding="utf-8"))
        print(f"Using saved search ({len(events)} events)")
    else:
        print("Finding Polymarket Rotten Tomatoes events...")
        events = find_events()
    ev_rows, mk_rows = parse(events)
    ev_rows = match(ev_rows)
    by_id = {str(e["pm_event_id"]): e for e in ev_rows}
    for m in mk_rows:
        e = by_id[str(m["pm_event_id"])]
        m["kalshi_event"], m["pm_resolve_time"] = e["kalshi_event"], e["pm_resolve_time"]
        m["same_settle"], m["layout"] = e["same_settle"], e["layout"]
    write_csv(OUT / "events.csv", ev_rows, list(ev_rows[0].keys()))
    write_csv(OUT / "markets.csv", mk_rows, list(mk_rows[0].keys()))

    crit = [e for e in ev_rows if e["event_type"] == "critics"]
    matched = [e for e in crit if e["kalshi_event"]]
    same = [e for e in matched if e["same_settle"]]
    print(f"  {len(ev_rows)} events: {len(crit)} critic-score events "
          f"({sum(e['layout'] == 'cumulative' for e in crit)} cumulative, "
          f"{sum(e['layout'] == 'brackets' for e in crit)} brackets); "
          f"skipped {len(ev_rows) - len(crit)} audience/head-to-head/TV")
    print(f"  {len(matched)} matched to {len({e['kalshi_event'] for e in matched})} Kalshi films; "
          f"{len(same)} settle the same day as Kalshi")
    bad = [m for m in mk_rows if by_id[str(m["pm_event_id"])]["event_type"] == "critics" and not m["kind"]]
    if bad:
        print(f"  {len(bad)} critic markets with an unreadable threshold, e.g. "
              + "; ".join(f"{m['movie']}: {m['label'] or m['question']}" for m in bad[:4]))

    print("\nDownloading Yes prices for matched films (only markets not already saved)...")
    todo = {}
    for m in mk_rows:
        if m["kalshi_event"] and m["yes_token"] and m["kind"]:
            todo.setdefault(m["kalshi_event"], []).append(m)
    n_new = 0
    for i, (ket, ms) in enumerate(sorted(todo.items()), 1):
        path = OUT / "prices" / f"{ket}.csv"
        old = [] if args.refresh else read_csv(path)
        have = {r["pm_market_id"] for r in old}
        open_now = any(str(m["closed"]).lower() != "true" for m in ms)
        if open_now:   # live markets: always refresh
            old, have = [r for r in old if r["pm_market_id"] not in {str(m['pm_market_id']) for m in ms}], set()
        need = [m for m in ms if str(m["pm_market_id"]) not in have]
        if not need:
            continue
        rows = list(old)
        for m in need:
            for p, b in history(m["yes_token"], ts(m["pm_resolve_time"])):
                rows.append({"kalshi_event": ket, "pm_event_id": m["pm_event_id"],
                             "pm_market_id": m["pm_market_id"], "kind": m["kind"], "lo": m["lo"],
                             "hi": m["hi"], "kalshi_equiv_strike": m["kalshi_equiv_strike"],
                             "timestamp": p.get("timestamp"), "price": p.get("price"),
                             "resolution_seconds": p.get("resolution_seconds"), "bucket": b})
        write_csv(path, rows, PRICE_FIELDS)
        n_new += len(need)
        fine = sum(1 for r in rows if str(r["bucket"]) == str(FINE_BUCKET))
        print(f"  [{i}/{len(todo)}] {ms[0]['movie'][:34]:<34} {len(need):>2} markets "
              f"{len(rows) - len(old):>6} points ({'30-min + ' if fine else ''}3-hour)")

    print(f"\nDone in {(time.time() - t0) / 60:.1f} min ({CALLS[0]} API calls, {n_new} markets downloaded). "
          f"Files in {OUT}")
    um = [e for e in crit if not e["kalshi_event"]]
    if um:
        print(f"  Critic-score events with no Kalshi film ({len(um)}): "
              + ", ".join(e["movie"] for e in um[:15]) + ("..." if len(um) > 15 else ""))


if __name__ == "__main__":
    main()
