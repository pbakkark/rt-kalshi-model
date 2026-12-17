#!/usr/bin/env python3
"""
Pull every Kalshi Rotten Tomatoes market: the series, one event per film,
one market per strike, settled scores, and hourly price history.

Run from the project folder:
    python3 scripts/kalshi_pull.py

Options:
    --skip-candles      metadata and outcomes only (fast, ~1 minute)
    --refresh           re-download price history even if already saved
    --interval 60       candle size in minutes: 1, 60 or 1440
    --series KXRT ...   pull only these series tickers (skips auto-discovery)
    --recent-days 10    price history only for open films and films settled
                        in the last 10 days (used by the scheduled weekly job)

Uses only the Python standard library, so nothing needs installing.
Kalshi's market data is public; no account or API key is needed.

Outputs (in data/kalshi/):
    series.csv      every Rotten Tomatoes series found
    events.csv      one row per film: settle time, final score, volume
    markets.csv     one row per strike contract
    candles/<event>.csv   hourly prices for every strike of that film
    raw/            the untouched API responses, for re-parsing later
"""

import argparse
import csv
import json
import math
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE_URLS = [
    "https://api.elections.kalshi.com/trade-api/v2",
    "https://external-api.kalshi.com/trade-api/v2",
]
ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "kalshi"
MIN_SECONDS_BETWEEN_CALLS = 0.12  # stays well under Kalshi's public rate limit
SETTLED_STATUSES = {"settled", "finalized", "determined"}


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def _ssl_context():
    try:
        import certifi  # present on many Macs; fixes python.org installs
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


class Api:
    def __init__(self):
        self.base = BASE_URLS[0]
        self.ctx = _ssl_context()
        self._last = 0.0
        self.calls = 0
        self._tried_hosts = {self.base}

    def _switch_host(self):
        """Move to a Kalshi host not tried yet. Returns False if none left."""
        for b in BASE_URLS:
            if b not in self._tried_hosts:
                self._tried_hosts.add(b)
                self.base = b
                print(f"  (switching to {urllib.parse.urlparse(b).netloc})")
                return True
        return False

    def get(self, path, params=None):
        """GET a JSON endpoint. Returns None on 404."""
        params = {k: v for k, v in (params or {}).items() if v not in (None, "")}
        for attempt in range(6):
            wait = MIN_SECONDS_BETWEEN_CALLS - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            url = self.base + path
            if params:
                url += "?" + urllib.parse.urlencode(params)
            req = urllib.request.Request(url, headers={
                "Accept": "application/json",
                "User-Agent": "rt-kalshi-model/1.0",
            })
            self._last = time.time()
            self.calls += 1
            try:
                with urllib.request.urlopen(req, timeout=30, context=self.ctx) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                if e.code in (429, 500, 502, 503, 504):
                    time.sleep(2 ** attempt)
                    continue
                body = e.read().decode("utf-8", "replace")[:300]
                if e.code == 403 and self._switch_host():
                    continue
                if e.code == 403 and "ip_blocked" in body:
                    sys.exit(
                        "\nKalshi is blocking requests from your current network "
                        "(\"Request blocked by IP policy\") on every host it offers.\n"
                        "This usually means a VPN, a corporate network or a cloud "
                        "IP address. Turn off any VPN or switch networks\n"
                        "(e.g. home Wi-Fi or a phone hotspot) and re-run.")
                raise RuntimeError(f"HTTP {e.code} for {url}: {body}") from None
            except urllib.error.URLError as e:
                reason = str(e.reason)
                if "CERTIFICATE_VERIFY_FAILED" in reason:
                    sys.exit(
                        "\nSSL certificate error. Fix it once with either:\n"
                        "  pip3 install certifi\n"
                        "or, if you installed Python from python.org, run\n"
                        "  /Applications/Python 3.*/Install Certificates.command\n"
                        "then re-run this script.")
                # try the alternate Kalshi host once before backing off
                if attempt == 0 and self._switch_host():
                    continue
                time.sleep(2 ** attempt)
        raise RuntimeError(f"Giving up on {path} after repeated failures")

    def paginate(self, path, params, key):
        out, cursor = [], None
        while True:
            p = dict(params)
            if cursor:
                p["cursor"] = cursor
            data = self.get(path, p)
            if not data:
                break
            out.extend(data.get(key) or [])
            cursor = data.get("cursor")
            if not cursor:
                break
        return out


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------

def to_ts(iso):
    if not iso:
        return None
    iso = re.sub(r"\.\d+", "", iso).replace("Z", "+00:00")  # Python 3.9-safe
    try:
        return int(datetime.fromisoformat(iso).timestamp())
    except ValueError:
        return None


def to_iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def pick(d, *keys):
    """First present, non-null value among keys (handles _dollars/_fp variants)."""
    if not isinstance(d, dict):
        return None
    for k in keys:
        if d.get(k) is not None:
            return d[k]
    return None


def movie_name(title):
    """'“Scary Movie” Rotten Tomatoes score?' -> 'Scary Movie'."""
    t = title or ""
    t = re.sub(r"(?i)\s+have a rotten tomatoes.*$", "", t)
    t = re.sub(r"(?i)\s*(·|:|-)?\s*[\"“”]?\s*rotten tomatoes score.*$", "", t)
    t = re.sub(r"(?i)^will\s+", "", t)
    return t.strip().strip('“”"\'‘’').strip()


def is_rt_series(s):
    title = (s.get("title") or "").lower()
    ticker = (s.get("ticker") or "").upper()
    sources = json.dumps(s.get("settlement_sources") or []).lower()
    # "Which of these films scores highest?" contracts are a different bet
    if "COMPAR" in ticker or "highest" in title:
        return False
    return ("rotten tomatoes" in title or "tomatometer" in title
            or "rottentomatoes" in sources)


# Shows Kalshi listed without "Season" in the title. TMDB will confirm
# film vs TV later; this is a first pass.
KNOWN_TV = {"star wars: the acolyte", "the acolyte", "agatha all along",
            "the sympathizer", "emily in paris", "outer banks", "all's fair",
            "duster", "visionquest", "blade runner 2099",
            "daredevil: born again", "alien: earth"}


def title_kind(event_title, series_ticker, rules):
    t = (event_title or "").lower()
    name = movie_name(event_title).lower()
    if ("TV" in (series_ticker or "") or re.search(r"\bseason\b|\bs\d+\b", t)
            or name in KNOWN_TV):
        return "tv"
    return "film"


def normalize_strike(m):
    """A few older markets have no strike fields; recover them from
    the 'Above 52' label so they behave like every other strike."""
    if m.get("strike_type") or m.get("floor_strike") is not None:
        return m
    mt = re.match(r"(?i)\s*above\s+(\d+(?:\.\d+)?)", m.get("yes_sub_title") or "")
    if mt:
        m["strike_type"], m["floor_strike"] = "greater", float(mt.group(1))
    return m


def score_bounds(markets):
    """Infer the settled Tomatometer score from which strikes paid out.
    Scores are whole numbers, so 'above 85 = yes' means score >= 86."""
    lo, hi = 0, 100
    for m in markets:
        res = (m.get("result") or "").lower()
        if res not in ("yes", "no"):
            continue
        st = m.get("strike_type")
        f, c = num(m.get("floor_strike")), num(m.get("cap_strike"))
        yes = res == "yes"
        if st == "greater" and f is not None:
            if yes: lo = max(lo, math.floor(f) + 1)
            else:   hi = min(hi, math.floor(f))
        elif st == "greater_or_equal" and f is not None:
            if yes: lo = max(lo, math.ceil(f))
            else:   hi = min(hi, math.ceil(f) - 1)
        elif st == "less" and c is not None:
            if yes: hi = min(hi, math.ceil(c) - 1)
            else:   lo = max(lo, math.ceil(c))
        elif st == "less_or_equal" and c is not None:
            if yes: hi = min(hi, math.floor(c))
            else:   lo = max(lo, math.floor(c) + 1)
        elif st == "between" and yes and f is not None and c is not None:
            lo, hi = max(lo, math.ceil(f)), min(hi, math.floor(c))
    return lo, hi


def write_csv(path, rows, fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def save_raw(name, obj):
    p = DATA / "raw" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(obj, indent=1), encoding="utf-8")


# --------------------------------------------------------------------------
# Pull steps
# --------------------------------------------------------------------------

def discover_series(api, explicit):
    if explicit:
        found = []
        for t in explicit:
            d = api.get(f"/series/{t}")
            s = (d or {}).get("series") or {"ticker": t, "title": ""}
            found.append(s)
        return found
    print("Finding Rotten Tomatoes series...")
    all_series = (api.get("/series") or {}).get("series") or []
    save_raw("all_series.json", all_series)
    found = [s for s in all_series if is_rt_series(s)]
    if not any(s.get("ticker") == "KXRT" for s in found):
        d = api.get("/series/KXRT")
        if d and d.get("series"):
            found.append(d["series"])
    print(f"  {len(found)} series (out of {len(all_series)} on Kalshi)")
    return found


def pull_series(api, series_ticker):
    events = api.paginate("/events", {"series_ticker": series_ticker,
                                      "with_nested_markets": "true",
                                      "limit": 200}, "events")
    live = api.paginate("/markets", {"series_ticker": series_ticker,
                                     "limit": 1000}, "markets")
    hist = api.paginate("/historical/markets", {"series_ticker": series_ticker,
                                                "limit": 1000}, "markets")
    markets = {}
    for m in hist:
        markets[m["ticker"]] = {**m, "_source": "historical"}
    for m in live:  # live wins if a market appears in both
        markets[m["ticker"]] = {**m, "_source": "live"}
    for e in events:  # nested markets fill any gaps
        for m in e.get("markets") or []:
            markets.setdefault(m["ticker"], {**m, "_source": "event"})
    for m in markets.values():
        m["_series_ticker"] = series_ticker
    save_raw(f"{series_ticker}_events.json", events)
    save_raw(f"{series_ticker}_markets.json", list(markets.values()))
    return events, list(markets.values())


def build_event_rows(events, markets):
    by_event = {}
    for m in markets:
        by_event.setdefault(m["event_ticker"], []).append(m)
    ev_meta = {e["event_ticker"]: e for e in events}
    rows = []
    for et, ms in by_event.items():
        e = ev_meta.get(et, {})
        title = e.get("title") or pick(ms[0], "title") or ""
        lo, hi = score_bounds(ms)
        exp_vals = {num(m.get("expiration_value")) for m in ms} - {None}
        exp_val = exp_vals.pop() if len(exp_vals) == 1 else None
        settled = any((m.get("status") or "") in SETTLED_STATUSES or m.get("result")
                      for m in ms)
        volume = round(sum(num(pick(m, "volume_fp", "volume")) or 0 for m in ms), 2)
        # A listing that never traded and has no recorded score is a dead
        # duplicate (e.g. KXONEBATTLEAFTERANOTHER): its strikes all resolve
        # "no", which would wrongly imply a score below the lowest strike.
        opened = min((to_ts(m.get("open_time")) or time.time()) for m in ms)
        void = (volume == 0 and exp_val is None
                and (settled or time.time() - opened > 7 * 86400))
        if void:
            settled, lo, hi = False, None, None
        if exp_val is not None:
            final = exp_val
        elif settled and lo == hi:
            final = lo
        else:
            final = None
        if isinstance(final, float) and final.is_integer():
            final = int(final)
        opens = [to_ts(m.get("open_time")) for m in ms if m.get("open_time")]
        closes = [to_ts(m.get("close_time")) for m in ms if m.get("close_time")]
        exps = [to_ts(pick(m, "expected_expiration_time", "latest_expiration_time",
                           "expiration_time")) for m in ms]
        exps = [x for x in exps if x]
        rows.append({
            "event_ticker": et,
            "series_ticker": e.get("series_ticker") or ms[0]["_series_ticker"],
            "movie": movie_name(title),
            "kind": title_kind(title, e.get("series_ticker") or ms[0]["_series_ticker"],
                               ms[0].get("rules_primary")),
            "event_title": title,
            "sub_title": e.get("sub_title", ""),
            "strike_date": e.get("strike_date", ""),
            "open_time": to_iso(min(opens)) if opens else "",
            "close_time": to_iso(max(closes)) if closes else "",
            "settle_time": to_iso(max(exps)) if exps else "",
            "status": "void" if void else ("settled" if settled else "open"),
            "final_score": final if final is not None else "",
            "score_lower_bound": lo if settled else "",
            "score_upper_bound": hi if settled else "",
            "score_check": ("MISMATCH" if exp_val is not None and settled
                            and not (lo <= exp_val <= hi) else ""),
            "n_strikes": len(ms),
            "strikes": " ".join(sorted({str(m.get("floor_strike") or m.get("cap_strike"))
                                        for m in ms}, key=lambda s: num(s) or 0)),
            "total_volume": volume,
        })
    rows.sort(key=lambda r: r["settle_time"] or r["close_time"])
    return rows


MARKET_FIELDS = [
    "ticker", "event_ticker", "_series_ticker", "_source", "status", "result",
    "strike_type", "floor_strike", "cap_strike", "yes_sub_title",
    "open_time", "close_time", "expected_expiration_time",
    "latest_expiration_time", "settlement_ts", "expiration_value",
    "last_price_dollars", "yes_bid_dollars", "yes_ask_dollars",
    "volume_fp", "open_interest_fp", "settlement_value_dollars", "rules_primary",
]

CANDLE_FIELDS = [
    "event_ticker", "market_ticker", "strike", "end_period_ts", "end_period_utc",
    "price_open", "price_high", "price_low", "price_close", "price_mean",
    "yes_bid_close", "yes_ask_close", "volume", "open_interest",
]


def flatten_candle(c):
    def g(group, k):
        return pick(c.get(group) or {}, f"{k}_dollars", k)
    return {
        "end_period_ts": c.get("end_period_ts"),
        "end_period_utc": to_iso(c["end_period_ts"]) if c.get("end_period_ts") else "",
        "price_open": g("price", "open"), "price_high": g("price", "high"),
        "price_low": g("price", "low"), "price_close": g("price", "close"),
        "price_mean": g("price", "mean"),
        "yes_bid_close": g("yes_bid", "close"), "yes_ask_close": g("yes_ask", "close"),
        "volume": pick(c, "volume_fp", "volume"),
        "open_interest": pick(c, "open_interest_fp", "open_interest"),
    }


def pull_candles(api, m, interval):
    start = to_ts(m.get("open_time"))
    end = min(to_ts(m.get("close_time")) or time.time(), int(time.time()))
    if not start or start >= end:
        return []
    window = {1: 2, 60: 20, 1440: 3650}[interval] * 86400
    live_path = f"/series/{m['_series_ticker']}/markets/{m['ticker']}/candlesticks"
    hist_path = f"/historical/markets/{m['ticker']}/candlesticks"
    paths = [hist_path, live_path] if m["_source"] == "historical" else [live_path, hist_path]
    out = []
    for path in paths:
        out, ok = [], True
        t = start
        while t < end:
            t2 = min(t + window, end)
            d = api.get(path, {"start_ts": t, "end_ts": t2, "period_interval": interval})
            if d is None:
                ok = False
                break
            out.extend(d.get("candlesticks") or [])
            t = t2
        if ok:
            break
    return out


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def load_offline(series_filter):
    """Rebuild from the saved raw/ responses without calling Kalshi."""
    all_series = json.loads((DATA / "raw" / "all_series.json").read_text())
    series = [s for s in all_series if is_rt_series(s)]
    if series_filter:
        series = [s for s in series if s["ticker"] in series_filter]
    events, markets = [], []
    for s in series:
        ep = DATA / "raw" / f"{s['ticker']}_events.json"
        mp = DATA / "raw" / f"{s['ticker']}_markets.json"
        if ep.exists():
            events += json.loads(ep.read_text())
        if mp.exists():
            markets += json.loads(mp.read_text())
    return series, events, markets


def candle_rows(et):
    p = DATA / "candles" / f"{et}.csv"
    if not p.exists():
        return 0
    with open(p, encoding="utf-8") as fh:
        return max(sum(1 for _ in fh) - 1, 0)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--skip-candles", action="store_true")
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--offline", action="store_true",
                    help="rebuild the CSVs from saved raw/ data; no downloads")
    ap.add_argument("--interval", type=int, default=60, choices=[1, 60, 1440])
    ap.add_argument("--series", nargs="*")
    ap.add_argument("--recent-days", type=float, default=0,
                    help="price history only for open films and films settled this recently")
    args = ap.parse_args()

    api = Api()
    t0 = time.time()
    if args.offline:
        series, all_events, all_markets = load_offline(args.series)
        args.skip_candles = True
    else:
        series = discover_series(api, args.series)
        all_events, all_markets = [], []
        for s in series:
            ev, mk = pull_series(api, s["ticker"])
            if ev or mk:
                print(f"  {s['ticker']:<28} {len(ev):>4} events  {len(mk):>5} markets")
            all_events += ev
            all_markets += mk
    write_csv(DATA / "series.csv", series,
              ["ticker", "title", "category", "frequency", "contract_terms_url"])

    # The same film can come back under an old and a renamed series ticker
    # (e.g. RTKRAVEN / KXRTKRAVEN); keep one copy of each market and event.
    all_markets = list({m["ticker"]: m for m in all_markets}.values())
    all_events = list({e["event_ticker"]: e for e in all_events}.values())
    for m in all_markets:
        normalize_strike(m)

    event_rows = build_event_rows(all_events, all_markets)
    write_csv(DATA / "markets.csv", all_markets, MARKET_FIELDS)

    if not args.skip_candles:
        status = {r["event_ticker"]: r["status"] for r in event_rows}
        by_event = {}
        for m in all_markets:
            by_event.setdefault(m["event_ticker"], []).append(m)
        todo = [et for et in by_event
                if status.get(et) != "void" and (
                    args.refresh or status.get(et) != "settled"
                    or not (DATA / "candles" / f"{et}.csv").exists())]
        if args.recent_days:
            cutoff = time.time() - args.recent_days * 86400
            settle = {r["event_ticker"]: r.get("settle_time") for r in event_rows}

            def recent(et):
                if status.get(et) == "open":
                    return True
                try:
                    st = datetime.fromisoformat(str(settle.get(et)).replace("Z", "+00:00")).timestamp()
                except ValueError:
                    return False
                return st >= cutoff
            todo = [et for et in todo if recent(et)]
        print(f"\nDownloading price history for {len(todo)} films "
              f"({len(by_event) - len(todo)} already saved)...")
        for i, et in enumerate(todo, 1):
            rows = []
            for m in by_event[et]:
                strike = m.get("floor_strike") or m.get("cap_strike")
                for c in pull_candles(api, m, args.interval):
                    rows.append({"event_ticker": et, "market_ticker": m["ticker"],
                                 "strike": strike, **flatten_candle(c)})
            rows.sort(key=lambda r: (r["end_period_ts"] or 0, num(r["strike"]) or 0))
            write_csv(DATA / "candles" / f"{et}.csv", rows, CANDLE_FIELDS)
            print(f"  [{i}/{len(todo)}] {et:<24} {len(by_event[et]):>3} strikes "
                  f"{len(rows):>6} candles")

    # Training set: settled films with an exact score and price history.
    for r in event_rows:
        r["price_history_hours"] = candle_rows(r["event_ticker"])
        r["usable"] = int(r["status"] == "settled" and r["kind"] == "film"
                          and r["final_score"] != "" and r["price_history_hours"] > 0)
        r["exclude_reason"] = (
            "" if r["usable"] else
            "never traded (dead listing)" if r["status"] == "void" else
            "still open" if r["status"] == "open" else
            "TV show" if r["kind"] == "tv" else
            "exact score unknown (need RT)" if r["final_score"] == "" else
            "no price history")
    fields = list(event_rows[0].keys()) if event_rows else ["event_ticker"]
    write_csv(DATA / "events.csv", event_rows, fields)
    train = [r for r in event_rows if r["usable"]]
    write_csv(DATA / "training_films.csv", train, fields)

    print(f"\nDone in {time.time() - t0:.0f}s ({api.calls} API calls).")
    print(f"  Listings found: {len(event_rows)}")
    print(f"  Usable for training: {len(train)} films -> data/kalshi/training_films.csv")
    reasons = {}
    for r in event_rows:
        if r["exclude_reason"]:
            reasons.setdefault(r["exclude_reason"], []).append(r["movie"] or r["event_ticker"])
    for k, v in reasons.items():
        if k == "still open":
            continue
        print(f"  Excluded, {k}: {len(v)}  ({', '.join(v[:6])}{', ...' if len(v) > 6 else ''})")
    if any(r["score_check"] for r in event_rows):
        print("  Note: some films have a score that disagrees with strike results "
              "(see score_check column).")
    upcoming = [r for r in event_rows if r["status"] == "open" and r["kind"] == "film"]
    if upcoming:
        print(f"  Open markets ({len(upcoming)}):")
        for r in upcoming:
            print(f"    {(r['settle_time'] or r['close_time'])[:10]}  {r['movie']}")
    print(f"\nFiles are in {DATA}")


if __name__ == "__main__":
    main()
