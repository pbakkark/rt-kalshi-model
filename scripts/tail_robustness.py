#!/usr/bin/env python3
"""
Does the "weak film" lead depend on how the market's score distribution is filled
in beyond its outermost strikes?  (Feedback point 3, December 18, 2026.)

    python3 scripts/tail_robustness.py      -> data/model/tail_robustness.txt

The market only prices "Above X" for the strikes Kalshi lists, so the expected
score a week out (the number that decides "weak" = under 60) needs an assumption
about the scores below the lowest strike and above the highest. The current
method (market_analysis.py) spreads that mass evenly down to 0 and up to 100.
This script recomputes the expected score with tighter tails, a fitted normal
curve, and the median instead of the mean, then reports, for each:
  - how many films change between weak and not weak,
  - the gap (settled score minus expected score) for weak films,
  - rule B's result: one No contract on every strike priced 10-90c, after spread and fee.
It then measures what doesn't depend on the expected score at all: how often each
10-90c strike of a weak film actually paid out compared with its price, with
ranges from resampling whole films (strikes on one film move together).
Locked rules are not changed; this is a check on the evidence behind them.

Reads data/kalshi/analysis/strike_probs.csv and checkpoints.csv (market_analysis.py).
Needs numpy and scipy.
"""

import csv
import math
from collections import defaultdict
from pathlib import Path

import numpy as np
from scipy.optimize import least_squares
from scipy.stats import norm

ROOT = Path(__file__).resolve().parent.parent
A = ROOT / "data" / "kalshi" / "analysis"
OUT = ROOT / "data" / "model" / "tail_robustness.txt"
GRID = np.arange(100)
WEAK_BELOW = 60
RNG = np.random.default_rng(7)


def pav_decreasing(y):
    blocks = []
    for v in y[::-1]:
        blocks.append([v, 1])
        while len(blocks) > 1 and blocks[-2][0] > blocks[-1][0]:
            v2, w2 = blocks.pop()
            v1, w1 = blocks.pop()
            blocks.append([(v1 * w1 + v2 * w2) / (w1 + w2), w1 + w2])
    out = []
    for v, w in blocks:
        out += [v] * w
    return np.array(out[::-1])


def surv_linear(k, s, lo_w=None, hi_w=None):
    """P(score > g), g = 0..99: linear between strikes; below the lowest strike the
    curve reaches 1 within lo_w points (None = at -1, the current method), above the
    highest it reaches 0 within hi_w points (None = at 100)."""
    lo = -1.0 if lo_w is None else max(-1.0, k[0] - lo_w)
    hi = 100.0 if hi_w is None else min(100.0, k[-1] + hi_w)
    x = np.concatenate([[lo], k, [hi]])
    y = np.concatenate([[1.0], s, [0.0]])
    return np.interp(GRID, x, y)


def fitted_normal(k, s):
    """Normal score distribution fitted to the strike prices (least squares)."""
    def resid(p):
        mu, log_sd = p
        return norm.sf(k + 0.5, mu, math.exp(log_sd)) - s
    mu0 = float(np.interp(0.5, s[::-1], k[::-1])) if s.min() < 0.5 < s.max() else float(np.mean(k))
    r = least_squares(resid, [mu0, math.log(10.0)])
    mu, sd = r.x[0], math.exp(r.x[1])
    return norm.sf(GRID + 0.5, mu, sd)


def median_of(surv):
    cdf = 1 - surv
    hit = np.nonzero(cdf >= 0.5)[0]
    return float(hit[0]) if len(hit) else 100.0


def fee(p):
    return 0.07 * p * (1 - p)


def main():
    year = {r["event_ticker"]: r["close_time"][:4] for r in csv.DictReader(open(A / "checkpoints.csv"))
            if r["checkpoint"] == "T-7d"}
    films = defaultdict(list)
    final = {}
    for r in csv.DictReader(open(A / "strike_probs.csv")):
        if r["checkpoint"] != "T-7d" or r["price"] in ("", "nan"):
            continue
        films[r["event_ticker"]].append((float(r["strike"]), float(r["price"]),
                                         float(r["spread"] or 0), int(float(r["outcome"]))))
        final[r["event_ticker"]] = float(r["final_score"])
    methods = {
        "current: tails spread to 0 and 100": lambda k, s: surv_linear(k, s).sum(),
        "tails within 10 points": lambda k, s: surv_linear(k, s, 10, 10).sum(),
        "tails within 3 points": lambda k, s: surv_linear(k, s, 3, 3).sum(),
        "fitted normal curve": lambda k, s: float(fitted_normal(k, s).sum()),
        "median, not mean": lambda k, s: median_of(surv_linear(k, s)),
    }
    est = defaultdict(dict)
    for et, rows in films.items():
        rows.sort()
        k = np.array([r[0] for r in rows])
        s = np.clip(pav_decreasing(np.array([r[1] for r in rows])), 0, 1)
        if len(k) < 2:
            continue
        for name, f in methods.items():
            est[name][et] = f(k, s)
    tickers = sorted(est["current: tails spread to 0 and 100"])

    def pnl(et):
        tot = 0.0
        for strike, mid, spr, outcome in films[et]:
            if 0.10 <= mid <= 0.90:
                nc = 1 - (mid - spr / 2)
                tot += (1 - outcome) - nc - fee(nc)
        return tot

    lines = []
    P = lines.append
    base = {et for et in tickers if est["current: tails spread to 0 and 100"][et] < WEAK_BELOW}
    P(f"TAIL ASSUMPTIONS: {len(tickers)} settled films, a week out (Monday 10 AM ET)\n")
    P(f"  {'method':<36}{'weak':>5}{'joined':>8}{'left':>6}{'gap mean':>10}{'median':>8}"
      f"{'rule B per film':>17}{'since 2025':>12}")
    summary = {}
    for name in methods:
        weak = {et for et in tickers if est[name][et] < WEAK_BELOW}
        gaps = np.array([final[et] - est[name][et] for et in weak])
        p_all = np.array([pnl(et) for et in weak])
        p_25 = np.array([pnl(et) for et in weak if year.get(et, "") >= "2025"])
        summary[name] = (weak, p_all)
        P(f"  {name:<36}{len(weak):>5}{len(weak - base):>8}{len(base - weak):>6}"
          f"{gaps.mean():>+10.1f}{np.median(gaps):>+8.1f}{p_all.mean():>+17.2f}{p_25.mean():>+12.2f}")
    P("\n  joined/left = films that become weak / stop being weak compared with the current method.")
    P("  gap = settled score minus that method's expected score (median gap for the median method).")
    P("  rule B per film = one No contract on each strike priced 10-90c, after spread and fee.\n")
    swing = set()
    for name, (weak, _) in summary.items():
        swing |= weak ^ base
    P(f"  Films whose label changes under at least one method: {len(swing)}")
    for et in sorted(swing, key=lambda e: est['current: tails spread to 0 and 100'][e]):
        vals = "  ".join(f"{est[m][et]:5.1f}" for m in methods)
        P(f"    {et:<20} final {final[et]:>4.0f}   expected: {vals}")
    P("    (columns in the order of the table above)\n")

    # Strike-level calibration for weak films (current definition) and for the rest
    P("STRIKE-LEVEL CHECK (doesn't use the expected score beyond picking the films)")
    P("  Each 10-90c strike a week out: its Yes price vs how often Yes paid out.")
    P("  Ranges resample whole films, since strikes on one film win or lose together.\n")
    for label, group in (("weak films", base), ("all other films", set(tickers) - base)):
        per_film = {}
        for et in group:
            rs = [(mid, o) for _, mid, _, o in films[et] if 0.10 <= mid <= 0.90]
            if rs:
                per_film[et] = rs
        ets = list(per_film)

        def stats(sample):
            pr = np.array([m for e in sample for m, _ in per_film[e]])
            wo = np.array([o for e in sample for _, o in per_film[e]])
            return pr.mean(), wo.mean()
        pr, wo = stats(ets)
        boots = np.array([np.subtract(*stats(RNG.choice(ets, len(ets))))[()] for _ in range(2000)])
        lo, hi = np.percentile(boots, [2.5, 97.5])
        n = sum(len(v) for v in per_film.values())
        P(f"  {label}: {len(ets)} films, {n} strikes; average Yes price {pr:.3f}, paid out {wo:.3f}; "
          f"Yes overpriced by {100 * (pr - wo):.1f}c (95% range {100 * lo:.1f} to {100 * hi:.1f}c)")
        P(f"    {'price band':<12}{'strikes':>8}{'films':>7}{'avg price':>11}{'paid out':>10}  95% range")
        for b0 in np.arange(0.1, 0.9, 0.2):
            band = {e: [(m, o) for m, o in per_film[e] if b0 <= m < b0 + 0.2 + (1e-9 if b0 > 0.69 else 0)]
                    for e in ets}
            band = {e: v for e, v in band.items() if v}
            if not band:
                continue
            be = list(band)
            def rate(sample):
                return np.mean([o for e in sample for _, o in band[e]])
            br = np.array([rate(RNG.choice(be, len(be))) for _ in range(1000)])
            avgp = np.mean([m for e in be for m, _ in band[e]])
            P(f"    {b0:.1f}-{b0 + 0.2:.1f}{'':<5}{sum(len(v) for v in band.values()):>8}{len(be):>7}"
              f"{avgp:>11.3f}{rate(be):>10.3f}  {np.percentile(br, 2.5):.2f}-{np.percentile(br, 97.5):.2f}")
        P("")
    OUT.write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    print(f"Saved {OUT}")


if __name__ == "__main__":
    main()
