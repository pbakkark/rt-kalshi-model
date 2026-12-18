#!/usr/bin/env python3
"""
How much to put on each strike: a Kelly sizing model for Kalshi's Rotten Tomatoes
markets. Paper trading only; not financial advice.

    python3 scripts/sizing.py               every open film settling within 10 days,
                                            using the latest saved order books
    python3 scripts/sizing.py --refresh     fetch Kalshi's film list and fresh order books first
    python3 scripts/sizing.py --budget 1000 --kelly 0.5   pot per film, share of full Kelly
    python3 scripts/sizing.py --log         also record the recommendations (the Monday job does)
    python3 scripts/sizing.py --score       how the recorded recommendations turned out
    python3 scripts/sizing.py --backtest    walk-forward test on past films (local data)
    python3 scripts/sizing.py --rebuild-history   refresh the learning set from market_analysis.py

HOW IT DECIDES
 1. The market's view. Each strike's mid price is the market's probability that the
    score ends above that strike. Together they give a full distribution for the
    final score (same method as watchlist.py).
 2. What history says about that view. For settled films it compares the market's
    expected score a week out with the score Kalshi settled on, separately for weak
    films (market expects under 60) and the rest. Newer films count more (a film's
    weight halves every --half-life days, default 365), misses are capped at 20
    points, and a mild prior centred on "the market is right" (plus or minus 5
    points) keeps a few odd films from swinging it. The result is a shift with its
    own uncertainty, e.g. "weak films settle 4.1 +/- 1.8 points below the market".
    Every film that settles updates it, including the films this script logs.
 3. The model's view. If the shift is at least one standard error away from zero
    (--caution), it moves the market's whole distribution by that shift; if not, it
    takes the market's prices as they are. In the backtest a shift smaller than its
    own uncertainty was mostly noise, and betting on it lost money; for weak films
    the shift is about 2.4 standard errors from zero (December 2026). It doesn't
    widen the distribution for the shift's uncertainty (--blur does): cheap
    long-shot contracts are already overpriced, and widening made them look like
    bargains that then lost. The gap fades as reviews arrive (about 60% of it is
    left at Tuesday 10 AM ET, 25% at Wednesday, none by Thursday), so runs at
    other times scale the shift to match.
 4. Sizing. Every strike, both Yes and No, and every price level in the order book
    is a possible purchase: cost = price + Kalshi's fee, payout = $1 if that side
    wins. It picks how many contracts to buy at each level to maximise the expected
    log of the film's pot (the Kelly criterion), which accounts for every strike on
    a film being decided by the same score. It then bets a fraction of that (half by
    default), never more than the size on offer and never more than the pot. Only
    contracts with a positive expected value are considered, so deeper, worse-priced
    levels are used only while they still pay.
 5. No bet only when no contract on the film has a positive expected value at the
    prices on offer (or the edge is too small for one whole contract). For films
    that aren't weak the learned shift is about zero, so the market's own prices,
    after the spread and fee, usually leave nothing worth buying; in the backtest,
    betting on them lost money. The amount of history alone never forces a no-bet.

BACKTEST (December 2026, defaults, 218 films, each learning only from earlier films):
    bets on 68 films (59 of 63 weak, 9 of 155 others); +$13.88 per film overall,
    +$41 per weak film since 2025; half Kelly spends a median $106 on a film it bets
    on; worst film -$212, best +$704. Run --backtest to refresh.

Needs numpy and scipy. Reads data/kalshi/events.csv, markets.csv and orderbooks.csv
(kalshi_pull.py, rt_snapshot.py) and data/model/sizing_history.csv. With --log it
appends to data/watchlist/sizing_films.csv (one row per film per run) and
data/watchlist/sizing_bets.csv (one row per recommended purchase).
"""

import argparse
import csv
import json
import math
import subprocess
import sys
import warnings
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
from scipy.optimize import minimize

sys.path.insert(0, str(Path(__file__).resolve().parent))
from kalshi_pull import to_ts  # noqa: E402
from watchlist import ET, K, OUT, SESSION_H, code_version, fee, implied, read_csv, settle_ts  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
HISTORY = ROOT / "data" / "model" / "sizing_history.csv"
FILMS_LOG = OUT / "sizing_films.csv"
BETS_LOG = OUT / "sizing_bets.csv"

WEAK_BELOW = 60
WINDOW_DAYS = 10
PRIOR_SD = 5.0        # prior on the shift: centred on 0 (market right), +/- 5 points
GAP_CAP = 20.0        # cap each film's miss at +/- 20 points when learning
MIN_EV = 0.002        # a contract must be expected to make at least 0.2c to be considered
MAX_PRICE = 0.98
MAX_CURVE_SPREAD = 0.15  # one-sided strike: use it only this close to $1 or $0
SCORES = np.arange(101)
# Share of the week-out gap left at each hour before settlement (weak films, 2024-26)
FADE = [(96, 0.0), (108, 0.10), (120, 0.25), (132, 0.52), (144, 0.60), (156, 0.77), (168, 1.0)]
GH_X, GH_W = np.polynomial.hermite.hermgauss(9)

FILM_FIELDS = ["run_utc", "event_ticker", "movie", "close_time", "hours_left", "market_mean",
               "weak", "shift", "shift_sd", "n_history", "model_mean", "budget", "kelly",
               "spend", "exp_profit", "p_loss", "worst_case", "decision", "reason", "book_utc",
               "code_version"]
BET_FIELDS = ["run_utc", "event_ticker", "movie", "ticker", "strike", "side", "contracts",
              "avg_price", "limit_price", "cost", "p_win_model", "p_win_market", "exp_profit",
              "book_utc"]


# --------------------------------------------------------------------------
# Learning the shift
# --------------------------------------------------------------------------

def fnum(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def load_history(events):
    """Settled films with the market's expected score a week out and the final score."""
    rows = []
    for r in read_csv(HISTORY):
        m, f, c = fnum(r.get("implied_mean")), fnum(r.get("final_score")), to_ts(r.get("close_time"))
        if None not in (m, f, c):
            rows.append({"event_ticker": r["event_ticker"], "close": c, "mean": m, "final": f})
    seen = {r["event_ticker"] for r in rows}
    first = {}                                   # films this script logged a week out
    for r in read_csv(FILMS_LOG):
        h = fnum(r.get("hours_left"))
        if h is not None and 150 <= h <= 186 and r["event_ticker"] not in seen:
            first.setdefault(r["event_ticker"], r)
    for et, r in first.items():
        f = fnum(events.get(et, {}).get("final_score"))
        m, c = fnum(r.get("market_mean")), to_ts(r.get("close_time"))
        if None not in (f, m, c):
            rows.append({"event_ticker": et, "close": c, "mean": m, "final": f})
    return rows


def fit_shift(hist, as_of, weak, half_life, caution=1.0):
    """Points the market is too high by (positive = settles lower), with its uncertainty."""
    g, w = [], []
    for h in hist:
        if h["close"] > as_of or (h["mean"] < WEAK_BELOW) != weak:
            continue
        g.append(max(-GAP_CAP, min(GAP_CAP, h["final"] - h["mean"])))
        w.append(0.5 ** ((as_of - h["close"]) / 86400 / half_life))
    if len(g) < 3:
        return {"shift": 0.0, "sd": PRIOR_SD, "n": len(g), "n_eff": float(len(g)), "used": 0.0}
    g, w = np.array(g), np.array(w)
    m = float(np.sum(w * g) / np.sum(w))
    var = float(np.sum(w * (g - m) ** 2) / np.sum(w))
    n_eff = float(np.sum(w) ** 2 / np.sum(w ** 2))
    se2 = max(var, 1.0) / n_eff
    prec = 1 / PRIOR_SD ** 2 + 1 / se2
    shift, sd = -(m / se2) / prec, math.sqrt(1 / prec)
    # Act on the shift only if it is at least `caution` standard errors from zero;
    # a shift smaller than its own uncertainty is mostly noise (it lost money).
    used = shift if abs(shift) > caution * sd else 0.0
    return {"shift": shift, "sd": sd, "n": len(g), "n_eff": n_eff, "used": used}


def fade(hours_left):
    if hours_left >= FADE[-1][0]:
        return 1.0
    if hours_left <= FADE[0][0]:
        return 0.0
    for (h0, f0), (h1, f1) in zip(FADE, FADE[1:]):
        if h0 <= hours_left <= h1:
            return f0 + (f1 - f0) * (hours_left - h0) / (h1 - h0)
    return 1.0


def score_pmf(S, shift=0.0, sd=0.0):
    """P(final score = 0..100): the market curve S moved down by a shift ~ N(shift, sd)."""
    pmf = np.zeros(101)
    for x, w in zip(GH_X, GH_W):
        d = shift + math.sqrt(2) * sd * x
        surv = np.array([S(t + d) for t in range(-1, 101)])
        pmf += w / math.sqrt(math.pi) * (surv[:-1] - surv[1:])
    pmf = np.clip(pmf, 0, None)
    return pmf / pmf.sum()


# --------------------------------------------------------------------------
# Order books and the Kelly allocation
# --------------------------------------------------------------------------

def levels(raw):
    """[[price, size], ...] in dollars, best (highest) bid first."""
    try:
        lv = json.loads(raw) if isinstance(raw, str) else raw or []
    except ValueError:
        return []
    out = []
    for p, q in lv:
        p, q = float(p), float(q)
        if q > 0:
            out.append((p / 100 if p > 1 else p, q))
    return sorted(out, reverse=True)


def instruments(ladder, pmf, min_price):
    """Every purchase on offer with a positive expected value under the model.
    Buying Yes takes the No bids (price 1 - No bid); buying No takes the Yes bids."""
    out = []
    for lad in ladder:
        k = lad["strike"]
        for side, bids in (("yes", lad["no_bids"]), ("no", lad["yes_bids"])):
            pay = (SCORES > k) if side == "yes" else (SCORES <= k)
            p_win = float(pmf @ pay)
            for bid, size in bids:
                price = round(1 - bid, 4)
                if not (min_price <= price <= MAX_PRICE):
                    continue
                cost = price + fee(price)
                if p_win - cost > MIN_EV:
                    out.append({"strike": k, "side": side, "ticker": lad["ticker"], "price": price,
                                "size": size, "cost": cost, "pay": pay.astype(float),
                                "p_win": p_win, "book_utc": lad.get("book_utc", "")})
    return out


def kelly(pmf, inst, budget):
    """Contracts at each level that maximise E[log pot] (full Kelly)."""
    n = len(inst)
    if n == 0:
        return np.zeros(0)
    keep = pmf > 1e-12
    p = pmf[keep]
    c = np.array([i["cost"] for i in inst])
    R = np.array([i["pay"][keep] for i in inst]) - c[:, None]      # profit per contract
    Rd = R / c[:, None]                                             # profit per dollar spent
    cap = np.array([i["size"] for i in inst]) * c                   # dollars on offer

    def f(y):
        W = np.maximum(1 + (y @ Rd) / budget, 1e-12)
        return -float(p @ np.log(W)), -(Rd @ (p / W)) / budget

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)   # SLSQP's harmless bound-clipping notices
        res = _solve(f, n, cap, budget)
    return np.clip(res.x, 0, cap) / c


def _solve(f, n, cap, budget):
    return minimize(f, np.zeros(n), jac=True, method="SLSQP",
                   bounds=list(zip(np.zeros(n), cap)),
                   constraints=[{"type": "ineq", "fun": lambda y: budget - y.sum(),
                                 "jac": lambda y: -np.ones(n)}],
                   options={"maxiter": 1000, "ftol": 1e-14})


def allocate(pmf, pmf_market, ladder, budget, frac, min_price):
    """Fractional Kelly, filled best price first within each strike and side, whole contracts."""
    inst = instruments(ladder, pmf, min_price)
    if not inst:
        return [], inst
    x = kelly(pmf, inst, budget) * frac
    groups = defaultdict(list)
    for i, xi in zip(inst, x):
        groups[(i["strike"], i["side"])].append((i, xi))
    lines = []
    for (k, side), items in sorted(groups.items()):
        total = math.floor(sum(xi for _, xi in items) + 1e-6)
        fills, left = [], total
        for i, _ in sorted(items, key=lambda t: t[0]["price"]):      # walk the book
            take = min(left, math.floor(i["size"]))
            if take > 0:
                fills.append((i, take))
                left -= take
        if not fills:
            continue
        n = sum(t for _, t in fills)
        cost = sum(t * i["price"] for i, t in fills)
        fees = math.ceil(round(sum(0.07 * t * i["price"] * (1 - i["price"]) for i, t in fills) * 10000, 6)) / 10000
        pay = fills[0][0]["pay"]
        lines.append({"strike": k, "side": side, "ticker": fills[0][0]["ticker"], "contracts": n,
                      "avg_price": cost / n, "limit_price": max(i["price"] for i, _ in fills),
                      "cost": cost + fees, "pay": pay, "p_win_model": float(pmf @ pay),
                      "p_win_market": float(pmf_market @ pay), "book_utc": fills[0][0]["book_utc"]})
    spend = sum(l["cost"] for l in lines)
    while spend > budget and lines:               # rounding can't push past the pot, but be sure
        lines[-1]["contracts"] -= 1
        lines[-1]["cost"] -= lines[-1]["avg_price"]
        lines = [l for l in lines if l["contracts"] > 0]
        spend = sum(l["cost"] for l in lines)
    for l in lines:
        l["exp_profit"] = l["contracts"] * l["p_win_model"] - l["cost"]
    return lines, inst


def outcomes(lines, budget):
    W = np.full(101, float(budget))
    for l in lines:
        W += l["contracts"] * l["pay"] - l["cost"]
    return W - budget                                       # profit for each final score


# --------------------------------------------------------------------------
# Live sizing
# --------------------------------------------------------------------------

def open_films(now):
    events = {e["event_ticker"]: e for e in read_csv(K / "events.csv")}
    by_event = defaultdict(list)
    for m in read_csv(K / "markets.csv"):
        if (m.get("status") or "") in ("active", "open", "initialized", ""):
            by_event[m["event_ticker"]].append(m)
    books = {}
    for r in read_csv(K / "orderbooks.csv"):
        if r.get("fetched_utc", "") >= books.get(r.get("ticker"), {}).get("fetched_utc", ""):
            books[r["ticker"]] = r
    films = []
    for et, e in events.items():
        if e.get("status") != "open" or e.get("kind", "film") != "film":
            continue
        ms = by_event.get(et, [])
        settle = settle_ts(ms)
        if not ms or not settle:
            continue
        hours_left = (settle - now.timestamp()) / 3600
        if not (0 < hours_left <= WINDOW_DAYS * 24):
            continue
        ladder = []
        for m in ms:
            b = books.get(m["ticker"])
            k = fnum(m.get("floor_strike")) or fnum(m.get("cap_strike"))
            if not b or k is None:
                continue
            ladder.append({"strike": k, "ticker": m["ticker"], "book_utc": b["fetched_utc"],
                           "yes_bids": levels(b.get("yes_levels")), "no_bids": levels(b.get("no_levels"))})
        films.append({"event_ticker": et, "movie": e.get("movie") or et, "settle": settle,
                      "hours_left": hours_left, "ladder": sorted(ladder, key=lambda l: l["strike"])})
    return events, sorted(films, key=lambda f: (f["settle"], f["movie"]))


def market_curve(ladder):
    """The market's P(score > strike) from each strike's mid, as in market_analysis.py,
    which the learned shift was measured against. A strike with bids on one side only
    (e.g. Yes bid 99c, nobody selling) is priced between its bid and the $1 or $0
    bound, if that bound is close enough to say something."""
    pts = []
    for l in ladder:
        if l["yes_bids"] and l["no_bids"]:
            bid, ask = l["yes_bids"][0][0], 1 - l["no_bids"][0][0]
            if ask < bid:
                continue
        elif l["yes_bids"] or l["no_bids"]:
            bid = l["yes_bids"][0][0] if l["yes_bids"] else 0.0
            ask = 1 - l["no_bids"][0][0] if l["no_bids"] else 1.0
            if ask - bid > MAX_CURVE_SPREAD:
                continue
        else:
            continue
        pts.append((l["strike"], (bid + ask) / 2))
    if len(pts) < 2:
        return None, None
    stats, S = implied([p[0] for p in pts], [p[1] for p in pts])
    return stats, S


def money(v, sign=False):
    s = f"{abs(v):,.2f}"
    return (("+" if v >= 0 else "-") if sign else ("-" if v < 0 else "")) + "$" + s


def size_film(f, hist, now, args):
    row = {"run_utc": now.isoformat(timespec="minutes"), "event_ticker": f["event_ticker"],
           "movie": f["movie"], "close_time": datetime.fromtimestamp(f["settle"], timezone.utc).isoformat(),
           "hours_left": round(f["hours_left"], 1), "budget": args.budget, "kelly": args.kelly,
           "spend": 0, "exp_profit": 0, "p_loss": 0, "worst_case": 0, "decision": "no bet", "reason": ""}
    ages = [(now - datetime.fromisoformat(l["book_utc"])).total_seconds() / 60 for l in f["ladder"]
            if l.get("book_utc")]
    row["book_utc"] = min((l["book_utc"] for l in f["ladder"]), default="")
    stats, S = market_curve(f["ladder"])
    if S is None:
        row["reason"] = "no order book with both sides quoted (run with --refresh)"
        return row, [], None
    if ages and max(ages) > args.max_book_age:
        row["reason"] = f"order book is {max(ages):.0f} minutes old (run with --refresh)"
        return row, [], None
    weak = stats["mean"] < WEAK_BELOW
    fit = fit_shift(hist, now.timestamp(), weak, args.half_life, args.caution)
    fd = fade(f["hours_left"])
    pmf = score_pmf(S, fit["used"] * fd, fit["sd"] * fd if args.blur else 0.0)
    pmf_mkt = score_pmf(S)
    row.update(market_mean=stats["mean"], weak=int(weak), shift=round(fit["used"] * fd, 2),
               shift_sd=round(fit["sd"] * fd, 2), n_history=fit["n"],
               model_mean=round(float(pmf @ SCORES), 1))
    lines, inst = allocate(pmf, pmf_mkt, f["ladder"], args.budget, args.kelly, args.min_price)
    if not lines:
        if inst:
            row["reason"] = "edge too small for one whole contract at this pot size"
        else:
            best = None
            for lad in f["ladder"]:
                for side, bids in (("yes", lad["no_bids"]), ("no", lad["yes_bids"])):
                    if bids:
                        price = 1 - bids[0][0]
                        pay = (SCORES > lad["strike"]) if side == "yes" else (SCORES <= lad["strike"])
                        ev = float(pmf @ pay) - price - fee(price)
                        if args.min_price <= price <= MAX_PRICE and (best is None or ev > best[0]):
                            best = (ev, side, lad["strike"], price)
            row["reason"] = ("no contract has a positive expected value at these prices"
                             + (f" (best: {best[1].upper()} >{best[2]:g} at {best[3]:.2f}, "
                                f"{100 * best[0]:+.1f}c each)" if best else ""))
        return row, [], pmf
    prof = outcomes(lines, args.budget)
    row.update(decision="bet", spend=round(sum(l["cost"] for l in lines), 2),
               exp_profit=round(float(pmf @ prof), 2), p_loss=round(float(pmf[prof < -1e-9].sum()), 3),
               worst_case=round(float(prof.min()), 2))
    return row, lines, pmf


def print_film(row, lines, fit_note):
    when = datetime.fromisoformat(row["close_time"]).astimezone(ET)
    head = (f"\n{row['movie']}  (settles {when:%a %b %-d %-I %p} ET, {row['hours_left'] / 24:.1f} days)")
    print(head)
    if "market_mean" not in row:
        print(f"  NOT SIZED: {row['reason']}")
        return
    tag = "weak" if row["weak"] else "not weak"
    print(f"  market expects {row['market_mean']:.1f}; model {row['model_mean']:.1f} "
          f"({tag}: shift {row['shift']:+.1f} +/- {row['shift_sd']:.1f} pts, {fit_note})")
    if not lines:
        print(f"  NO BET: {row['reason']}")
        return
    print(f"  {'buy':<5}{'strike':>7}{'contracts':>11}{'up to':>8}{'avg':>7}{'cost':>11}"
          f"{'P(win) model':>14}{'market':>8}{'exp. profit':>13}")
    for l in lines:
        print(f"  {l['side'].upper():<5}{'>' + format(l['strike'], 'g'):>7}{l['contracts']:>11,}"
              f"{l['limit_price']:>8.2f}{l['avg_price']:>7.3f}{money(l['cost']):>11}"
              f"{l['p_win_model']:>14.2f}{l['p_win_market']:>8.2f}{money(l['exp_profit'], True):>13}")
    print(f"  spend {money(row['spend'])} of {money(row['budget'])}; expected profit "
          f"{money(row['exp_profit'], True)}; chance of losing money {100 * row['p_loss']:.0f}%; "
          f"worst case {money(row['worst_case'], True)}")


def append(path, rows, fields):
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerows(rows)


def run_live(args):
    if args.refresh:
        for cmd in (["scripts/kalshi_pull.py", "--series", "KXRT", "--skip-candles"],
                    ["scripts/rt_snapshot.py", "--now"]):
            print("Running", " ".join(cmd), flush=True)
            subprocess.run([sys.executable] + cmd, cwd=ROOT, check=False)
    now = datetime.now(timezone.utc)
    events, films = open_films(now)
    hist = load_history(events)
    print(f"\nSIZING {now.astimezone(ET):%a %b %-d %Y %-I:%M %p} ET: pot {money(args.budget)} per film, "
          f"{args.kelly:g} x Kelly, learned from {len(hist)} settled films "
          f"(newer count more; half-life {args.half_life:g} days)")
    near = [f for f in films if fade(f["hours_left"]) == 0]
    films = [f for f in films if fade(f["hours_left"]) > 0]
    if not films:
        print("No open films far enough from settlement to size.")
    film_rows, bet_rows = [], []
    for f in films:
        row, lines, _ = size_film(f, hist, now, args)
        fit = fit_shift(hist, now.timestamp(), bool(row.get("weak")), args.half_life, args.caution)
        print_film(row, lines, f"learned {fit['shift']:+.1f} +/- {fit['sd']:.1f} from {fit['n']} films")
        film_rows.append(row)
        for l in lines:
            bet_rows.append({"run_utc": row["run_utc"], "event_ticker": row["event_ticker"],
                             "movie": row["movie"], "ticker": l["ticker"], "strike": l["strike"],
                             "side": l["side"].upper(), "contracts": l["contracts"],
                             "avg_price": round(l["avg_price"], 4), "limit_price": l["limit_price"],
                             "cost": round(l["cost"], 4), "p_win_model": round(l["p_win_model"], 4),
                             "p_win_market": round(l["p_win_market"], 4),
                             "exp_profit": round(l["exp_profit"], 2), "book_utc": l["book_utc"]})
    total = sum(r["spend"] for r in film_rows)
    print(f"\nTotal across films: spend {money(total)}, expected profit "
          f"{money(sum(r['exp_profit'] for r in film_rows), True)}. Strikes on one film win or lose "
          "together; the chance of losing is per film.")
    print("Prices move: 'up to' is the highest price the plan pays; don't chase above it.")
    if near:
        print("Too close to settlement to size (the historical gap is gone by Thursday of release week): "
              + ", ".join(f"{f['movie']} ({f['hours_left'] / 24:.1f} days)" for f in near))
    if args.log:
        # One logged decision per film, made in the Monday session (9 AM-2 PM ET, a week out):
        # retries and manual runs can't add a second one.
        done = {r["event_ticker"] for r in read_csv(FILMS_LOG)
                if SESSION_H[0] <= (fnum(r.get("hours_left")) or 0) <= SESSION_H[1]}
        keep = [r for r in film_rows if SESSION_H[0] <= r["hours_left"] <= SESSION_H[1]
                and r["event_ticker"] not in done]
        ids = {r["event_ticker"] for r in keep}
        cv = code_version()
        append(FILMS_LOG, [{**r, "code_version": cv} for r in keep], FILM_FIELDS)
        append(BETS_LOG, [b for b in bet_rows if b["event_ticker"] in ids], BET_FIELDS)
        skipped = [r["movie"] for r in film_rows if r["event_ticker"] not in ids]
        print(f"Logged {len(keep)} films and {sum(b['event_ticker'] in ids for b in bet_rows)} purchases "
              f"to {FILMS_LOG.parent}"
              + (f"; not logged (already decided, or not the Monday session): {', '.join(skipped)}"
                 if skipped else ""))


# --------------------------------------------------------------------------
# Scoring the log, rebuilding history, backtest
# --------------------------------------------------------------------------

def score(args):
    events = {e["event_ticker"]: e for e in read_csv(K / "events.csv")}
    by = defaultdict(list)
    for b in read_csv(BETS_LOG):
        by[(b["run_utc"], b["event_ticker"])].append(b)
    films = read_csv(FILMS_LOG)
    if not films:
        print("Nothing logged yet (the Monday job logs with --log).")
        return
    print(f"{'run (UTC)':<18}{'film':<30}{'final':>6}{'spend':>11}{'result':>11}")
    tot_s = tot_p = 0.0
    n_bet = n_settled = 0
    for r in films:
        final = fnum(events.get(r["event_ticker"], {}).get("final_score"))
        bets = by.get((r["run_utc"], r["event_ticker"]), [])
        spend = sum(float(b["cost"]) for b in bets)
        if final is None:
            res = "open"
        else:
            pnl = sum(int(float(b["contracts"])) * ((final > float(b["strike"])) == (b["side"] == "YES"))
                      for b in bets) - spend
            res = money(pnl, True)
            n_settled += 1
            if bets:
                n_bet += 1
                tot_s += spend
                tot_p += pnl
        print(f"{r['run_utc'][:16]:<18}{r['movie'][:29]:<30}{'' if final is None else int(final):>6}"
              f"{money(spend):>11}{res:>11}" + ("" if bets else f"  no bet: {r['reason'][:50]}"))
    if n_bet:
        print(f"\nSettled films bet on: {n_bet} of {n_settled}; spent {money(tot_s)}, "
              f"result {money(tot_p, True)} ({100 * tot_p / tot_s:+.1f}% of spend)")


def rebuild_history(args):
    src = K / "analysis" / "checkpoints.csv"
    rows = [r for r in read_csv(src) if r["checkpoint"] == "T-7d"
            and fnum(r.get("implied_mean")) is not None and fnum(r.get("final_score")) is not None]
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    with open(HISTORY, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["event_ticker", "movie", "close_time", "implied_mean", "final_score"])
        for r in sorted(rows, key=lambda r: r["close_time"]):
            w.writerow([r["event_ticker"], r["movie"], r["close_time"], r["implied_mean"], r["final_score"]])
    print(f"Wrote {len(rows)} films to {HISTORY}")


def backtest(args):
    cps = [r for r in read_csv(K / "analysis" / "checkpoints.csv") if r["checkpoint"] == "T-7d"
           and fnum(r.get("implied_mean")) is not None and fnum(r.get("final_score")) is not None]
    hist = [{"event_ticker": r["event_ticker"], "close": to_ts(r["close_time"]),
             "mean": float(r["implied_mean"]), "final": float(r["final_score"])} for r in cps]
    ladders = defaultdict(list)
    for r in read_csv(K / "analysis" / "strike_probs.csv"):
        if r["checkpoint"] == "T-7d":
            mid, spr = fnum(r["price"]), fnum(r["spread"]) or 0.0
            if mid is not None:
                ladders[r["event_ticker"]].append((float(r["strike"]), mid, spr))
    size = args.bt_size if args.bt_size > 0 else 1e9
    res = []
    for r in sorted(cps, key=lambda r: r["close_time"]):
        et, final = r["event_ticker"], float(r["final_score"])
        lad = sorted(ladders.get(et, []))
        if len(lad) < 2:
            continue
        as_of = to_ts(r["close_time"]) - 168 * 3600
        ladder = [{"strike": k, "ticker": f"{et}-{k:g}", "yes_bids": [(m - s / 2, size)],
                   "no_bids": [(1 - (m + s / 2), size)]} for k, m, s in lad]
        stats, S = market_curve(ladder)
        if S is None:
            continue
        weak = stats["mean"] < WEAK_BELOW
        fit = fit_shift(hist, as_of, weak, args.half_life, args.caution)
        pmf = score_pmf(S, fit["used"], fit["sd"] if args.blur else 0.0)
        lines, _ = allocate(pmf, score_pmf(S), ladder, args.budget, args.kelly, args.min_price)
        prof = outcomes(lines, args.budget)
        res.append({"et": et, "movie": r["movie"], "year": r["close_time"][:4], "weak": weak,
                    "shift": fit["shift"], "n": fit["n"], "spend": sum(l["cost"] for l in lines),
                    "pnl": float(prof[int(final)]), "exp": float(pmf @ prof), "lines": lines,
                    "final": final, "bet": bool(lines)})
    if not res:
        sys.exit("No backtest data: run kalshi_pull.py and market_analysis.py first.")

    def summary(label, rs):
        if not rs:
            return
        bets = [x for x in rs if x["bet"]]
        p = np.array([x["pnl"] for x in rs])
        sp = sum(x["spend"] for x in rs)
        se = p.std(ddof=1) / math.sqrt(len(p)) if len(p) > 1 else float("nan")
        print(f"  {label:<26}{len(rs):>6}{len(bets):>6}{money(sp):>13}{money(p.sum(), True):>13}"
              f"{(100 * p.sum() / sp if sp else 0):>+8.1f}%{money(p.mean(), True):>11}"
              f"  [{money(p.mean() - 1.96 * se, True)}, {money(p.mean() + 1.96 * se, True)}]")

    cap = "unlimited" if args.bt_size <= 0 else f"{args.bt_size:,.0f} contracts per strike and side"
    print(f"\nWALK-FORWARD BACKTEST: Monday 10 AM a week out, pot {money(args.budget)} per film, "
          f"{args.kelly:g} x Kelly, size on offer {cap}, half-life {args.half_life:g} days.")
    print("Each film learns only from films settled before its Monday. Prices are the hour's "
          "closing bid/ask (one level; real books have more).")
    print(f"\n  {'films':<26}{'sized':>6}{'bets':>6}{'spent':>13}{'result':>13}{'of spend':>9}"
          f"{'per film':>11}  95% range per film")
    summary("all", res)
    for y in sorted({x["year"] for x in res}):
        summary(y, [x for x in res if x["year"] == y])
    summary("weak (expect < 60)", [x for x in res if x["weak"]])
    summary("not weak", [x for x in res if not x["weak"]])
    summary("since 2025", [x for x in res if x["year"] >= "2025"])
    summary("since 2025, weak", [x for x in res if x["year"] >= "2025" and x["weak"]])
    bets = [x for x in res if x["bet"]]
    print(f"\n  Films with a bet: {len(bets)} of {len(res)} "
          f"(weak {sum(x['weak'] for x in bets)} of {sum(x['weak'] for x in res)}, "
          f"not weak {sum(not x['weak'] for x in bets)} of {sum(not x['weak'] for x in res)})")
    if bets:
        sp = np.array([x["spend"] for x in bets])
        print(f"  Spend per film bet: median {money(float(np.median(sp)))}, "
              f"largest {money(float(sp.max()))}; worst film {money(min(x['pnl'] for x in bets), True)}, "
              f"best {money(max(x['pnl'] for x in bets), True)}")
        print(f"  Expected (model) vs actual per film bet: {money(float(np.mean([x['exp'] for x in bets])), True)}"
              f" vs {money(float(np.mean([x['pnl'] for x in bets])), True)}")
        cum = np.cumsum([x["pnl"] for x in res])
        print(f"  Largest drop from a running high: {money(float((np.maximum.accumulate(cum) - cum).max()))}")
        bins = defaultdict(lambda: [0, 0.0, 0.0])
        for x in bets:
            for l in x["lines"]:
                won = (x["final"] > l["strike"]) == (l["side"] == "yes")
                b = bins[min(9, int(l["p_win_model"] * 10))]
                b[0] += 1
                b[1] += l["p_win_model"]
                b[2] += won
        print("  Calibration of purchases (model P(win) vs how often they won):")
        for k in sorted(bins):
            n, pm, w = bins[k]
            print(f"    {k / 10:.1f}-{(k + 1) / 10:.1f}: {n:>4} purchases, model {pm / n:.2f}, won {w / n:.2f}")
        sides = defaultdict(int)
        for x in bets:
            for l in x["lines"]:
                sides[l["side"]] += 1
        print(f"  Purchases by side: {dict(sides)}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--budget", type=float, default=1000, help="pot per film in dollars (default 1000)")
    ap.add_argument("--kelly", type=float, default=0.5, help="share of full Kelly to bet (default 0.5)")
    ap.add_argument("--half-life", type=float, default=365, help="days for a film's weight to halve (default 365)")
    ap.add_argument("--caution", type=float, default=1.0,
                    help="use the learned shift only if it is this many standard errors from 0 (default 1)")
    ap.add_argument("--blur", action="store_true",
                    help="also spread the distribution by the shift's uncertainty (off: it inflates long shots)")
    ap.add_argument("--min-price", type=float, default=0.02, help="cheapest contract it will buy")
    ap.add_argument("--max-book-age", type=float, default=90, help="minutes before an order book counts as stale")
    ap.add_argument("--refresh", action="store_true", help="fetch the film list and order books first")
    ap.add_argument("--log", action="store_true", help="record recommendations in data/watchlist/")
    ap.add_argument("--score", action="store_true", help="how logged recommendations turned out")
    ap.add_argument("--backtest", action="store_true", help="walk-forward test on past films")
    ap.add_argument("--bt-size", type=float, default=500, help="backtest: contracts on offer per strike and side (0 = unlimited)")
    ap.add_argument("--rebuild-history", action="store_true", help="rebuild data/model/sizing_history.csv")
    args = ap.parse_args()
    if args.rebuild_history:
        rebuild_history(args)
    elif args.score:
        score(args)
    elif args.backtest:
        backtest(args)
    else:
        run_live(args)


if __name__ == "__main__":
    main()
