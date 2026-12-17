#!/usr/bin/env python3
"""
Turn Kalshi price history into what the market expected each film's score to
be at fixed times before settlement, check data quality, and measure how
accurate the market has been.

Run after kalshi_pull.py:
    python3 scripts/market_analysis.py

Needs pandas and numpy (pip3 install pandas numpy).

Writes data/kalshi/analysis/:
    quality.csv        one row per film: coverage, liquidity, flags
    checkpoints.csv    one row per film x checkpoint: implied score and range
    curve.csv          market error every 6 hours over the final 14 days
    strike_probs.csv   one row per film x checkpoint x strike: price vs outcome
    summary.txt        the headline numbers (also printed)

How the implied score is built: every strike "Above k" is a bet on
P(score > k). At a given moment we take each strike's mid price (halfway
between best bid and best ask), force the ladder to be consistent (higher
strikes can't be more likely than lower ones), and read off the expected
score, the median, and an 80% range (10th-90th percentile).
"""

from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
K = ROOT / "data" / "kalshi"
OUT = K / "analysis"

# Hours before the Monday 10 AM ET snapshot
CHECKPOINTS = [
    ("T-14d", 336),
    ("T-7d", 168),
    ("Thu (T-4d)", 96),
    ("Fri (T-3d)", 72),
    ("Sat (T-2d)", 48),
    ("Sun (T-1d)", 24),
    ("Mon 6am (T-4h)", 4),
    ("Final hour", 1),
]
CURVE_HOURS = list(range(336, -1, -6))
WIDE_SPREAD = 0.15
THIN_VOLUME = 100_000


# --------------------------------------------------------------------------
# Implied distribution
# --------------------------------------------------------------------------

def monotone_decreasing(y):
    """Pool-adjacent-violators: closest non-increasing sequence to y."""
    blocks = []
    for v in y[::-1]:  # build non-decreasing on the reversed sequence
        blocks.append([v, 1])
        while len(blocks) > 1 and blocks[-2][0] > blocks[-1][0]:
            v2, w2 = blocks.pop()
            v1, w1 = blocks.pop()
            blocks.append([(v1 * w1 + v2 * w2) / (w1 + w2), w1 + w2])
    out = []
    for v, w in blocks:
        out += [v] * w
    return np.array(out[::-1])


GRID = np.arange(0, 100)  # P(score > g) for g = 0..99


def implied_stats(strikes, probs):
    """strikes ascending (unique), probs = P(score > strike)."""
    s = np.clip(monotone_decreasing(np.asarray(probs, float)), 0, 1)
    x = np.concatenate([[-1.0], strikes, [100.0]])
    y = np.concatenate([[1.0], s, [0.0]])
    surv = np.interp(GRID, x, y)
    cdf = 1 - surv

    def q(p):
        hit = np.nonzero(cdf >= p)[0]
        return int(GRID[hit[0]]) if len(hit) else 100

    # The bracket the market favours, using only the strikes themselves
    # (no interpolation): score is more likely than not above every strike
    # below `lo` and more likely than not at/below `hi`.
    above = [k for k, p in zip(strikes, s) if p >= 0.5]
    below = [k for k, p in zip(strikes, s) if p < 0.5]
    lo = int(max(above)) + 1 if above else 0
    hi = int(min(below)) if below else 100
    return {"implied_mean": round(float(surv.sum()), 2),
            "implied_median": q(0.5), "implied_p10": q(0.1), "implied_p90": q(0.9),
            "bracket_lo": lo, "bracket_hi": hi}


def snapshot(film_candles, t):
    """Each strike's latest quote at or before time t."""
    rows = []
    for strike, g in film_candles:
        i = np.searchsorted(g["ts"], t, side="right") - 1
        if i < 0:
            continue  # strike not listed yet
        rows.append((strike, g["mid"][i], g["spread"][i], t - g["ts"][i],
                     g["cumvol"][i]))
    if not rows:
        return None
    df = pd.DataFrame(rows, columns=["strike", "mid", "spread", "stale_s", "cumvol"])
    return df


def stats_at(film_candles, t):
    snap = snapshot(film_candles, t)
    if snap is None:
        return None, None
    ok = snap.dropna(subset=["mid"])
    if len(ok) < 2:
        return None, snap
    ladder = ok.groupby("strike", as_index=False)["mid"].mean().sort_values("strike")
    st = implied_stats(ladder["strike"].to_numpy(float), ladder["mid"].to_numpy(float))
    live = ok[(ok.mid > 0.05) & (ok.mid < 0.95)]
    st.update({
        "strikes_quoted": len(ladder),
        "median_spread": round(float((live if len(live) else ok)["spread"].median()), 3),
        "volume_to_date": round(float(snap["cumvol"].sum()), 0),
    })
    return st, snap


# --------------------------------------------------------------------------
# Load
# --------------------------------------------------------------------------

def load_film(et, strikes_by_ticker):
    p = K / "candles" / f"{et}.csv"
    c = pd.read_csv(p)
    if c.empty:
        return [], c
    bid, ask = c["yes_bid_close"], c["yes_ask_close"]
    c["mid"] = np.where(bid.notna() & ask.notna() & (ask >= bid), (bid + ask) / 2, np.nan)
    c["spread"] = ask - bid
    c["volume"] = pd.to_numeric(c["volume"], errors="coerce").fillna(0)
    c["strike"] = c["market_ticker"].map(strikes_by_ticker)
    c = c.dropna(subset=["strike"]).sort_values("end_period_ts")
    out = []
    for strike, g in c.groupby("market_ticker"):
        out.append((g["strike"].iloc[0], {
            "ts": g["end_period_ts"].to_numpy(),
            "mid": g["mid"].to_numpy(),
            "spread": g["spread"].to_numpy(),
            "cumvol": g["volume"].cumsum().to_numpy(),
        }))
    return out, c


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    films = pd.read_csv(K / "training_films.csv")
    mk = pd.read_csv(K / "markets.csv")
    mk = mk[mk.event_ticker.isin(films.event_ticker)]
    strikes_by_ticker = dict(zip(mk.ticker, mk.floor_strike))
    outcome_by_ticker = dict(zip(mk.ticker, (mk.result == "yes").astype(int)))

    quality, checkpoints, curve, strike_rows = [], [], [], []
    for _, f in films.iterrows():
        et = f.event_ticker
        close = int(pd.Timestamp(f.close_time).timestamp())
        fc, c = load_film(et, strikes_by_ticker)
        final = float(f.final_score)

        # ---- quality
        n_markets = int((mk.event_ticker == et).sum())
        q = {"event_ticker": et, "movie": f.movie, "close_time": f.close_time,
             "final_score": final, "total_volume": f.total_volume,
             "strikes_listed": n_markets, "strikes_with_history": len(fc)}
        if len(c):
            traded = c[c.volume > 0]
            q["listed_days_before"] = round((close - c.end_period_ts.min()) / 86400, 1)
            q["first_trade_days_before"] = (round((close - traded.end_period_ts.min()) / 86400, 1)
                                            if len(traded) else None)
            tot = c.volume.sum()
            q["share_volume_last_72h"] = (round(c.loc[c.end_period_ts > close - 72 * 3600,
                                                      "volume"].sum() / tot, 3) if tot else None)
            last7 = set(((c.end_period_ts[c.end_period_ts > close - 168 * 3600]
                          - (close - 168 * 3600)) // 3600).astype(int))
            q["hours_without_quotes_last_7d"] = 168 - len(last7)
        fri, _ = stats_at(fc, close - 72 * 3600) if fc else (None, None)
        q["spread_fri"] = fri["median_spread"] if fri else None
        flags = []
        if f.total_volume < THIN_VOLUME: flags.append("thin")
        if q.get("listed_days_before", 0) < 4: flags.append("listed late")
        if q["spread_fri"] is not None and q["spread_fri"] > WIDE_SPREAD: flags.append("wide spread")
        if len(fc) < n_markets: flags.append("strikes missing history")
        if fri is None: flags.append("no Friday quote")
        q["flags"] = "; ".join(flags)
        quality.append(q)

        if not fc:
            continue

        # ---- checkpoints and per-strike probabilities
        for name, h in CHECKPOINTS:
            st, snap = stats_at(fc, close - h * 3600)
            if st is None:
                continue
            checkpoints.append({"event_ticker": et, "movie": f.movie,
                                "close_time": f.close_time, "checkpoint": name,
                                "hours_before": h, "final_score": final, **st,
                                "error_mean": round(final - st["implied_mean"], 2),
                                "error_median": final - st["implied_median"],
                                "bracket_error": (st["bracket_lo"] - final if final < st["bracket_lo"]
                                                  else final - st["bracket_hi"] if final > st["bracket_hi"]
                                                  else 0),
                                "in_80pct_range": int(st["implied_p10"] <= final <= st["implied_p90"])})
            for _, r in snap.dropna(subset=["mid"]).iterrows():
                strike_rows.append({"event_ticker": et, "checkpoint": name,
                                    "strike": r.strike, "price": round(r.mid, 4),
                                    "spread": r.spread, "final_score": final,
                                    "outcome": int(final > r.strike)})

        for h in CURVE_HOURS:
            st, _ = stats_at(fc, close - h * 3600 - (1 if h == 0 else 0))
            if st:
                curve.append({"event_ticker": et, "hours_before": h,
                              "implied_mean": st["implied_mean"], "final_score": final,
                              "error": final - st["implied_mean"],
                              "in_bracket": int(st["bracket_lo"] <= final <= st["bracket_hi"])})

    quality = pd.DataFrame(quality)
    cp = pd.DataFrame(checkpoints)
    cv = pd.DataFrame(curve)
    sp = pd.DataFrame(strike_rows)
    quality.to_csv(OUT / "quality.csv", index=False)
    cp.to_csv(OUT / "checkpoints.csv", index=False)
    cv.to_csv(OUT / "curve.csv", index=False)
    sp.to_csv(OUT / "strike_probs.csv", index=False)

    # ---------------------------------------------------------------- summary
    lines = []
    P = lines.append
    P(f"Films analysed: {len(films)}")
    P("\nDATA QUALITY")
    flag_counts = quality["flags"].str.split("; ").explode().replace("", np.nan).dropna().value_counts()
    for k, v in flag_counts.items():
        P(f"  {k:<26} {v:>4} films")
    n_clean = int((quality["flags"] == "").sum())
    P(f"  no flags                   {n_clean:>4} films")
    P(f"  median days listed before settlement: {quality.listed_days_before.median():.0f}")
    P(f"  median share of volume in final 72h:   {quality.share_volume_last_72h.median():.0%}")

    P("\nMARKET ACCURACY BY CHECKPOINT")
    P("  in bracket  = settled score fell between the strikes where the market's odds crossed 50%")
    P("  miss        = average points outside that bracket (0 when inside)")
    P("  MAE / bias  = vs the implied expected score; bias is settled minus implied (+ = market too low)")
    P(f"  {'checkpoint':<16}{'films':>6}{'in bracket':>12}{'miss':>6}{'MAE':>7}{'bias':>7}{'80% range':>11}{'spread':>8}")
    for name, h in CHECKPOINTS:
        g = cp[cp.checkpoint == name]
        if g.empty:
            continue
        P(f"  {name:<16}{len(g):>6}{(g.bracket_error == 0).mean():>12.0%}{g.bracket_error.abs().mean():>6.1f}"
          f"{g.error_mean.abs().mean():>7.1f}{g.error_mean.mean():>+7.1f}"
          f"{g.in_80pct_range.mean():>11.0%}{g.median_spread.median():>8.3f}")

    P("\nPRICING BIAS BY CHECKPOINT, FILM BY FILM")
    P("  For each film: average of (contract price - outcome) over strikes priced 5c-95c.")
    P("  + = 'Yes' was overpriced (market too optimistic about the score). 95% interval across films.")
    rng = np.random.default_rng(0)
    for name, h in CHECKPOINTS:
        g = sp[(sp.checkpoint == name) & (sp.price > 0.05) & (sp.price < 0.95)]
        per_film = (g.price - g.outcome).groupby(g.event_ticker).mean()
        if len(per_film) < 10:
            continue
        boots = [rng.choice(per_film.values, len(per_film)).mean() for _ in range(2000)]
        lo_, hi_ = np.percentile(boots, [2.5, 97.5])
        P(f"  {name:<16} films={len(per_film):>3}  avg {per_film.mean():+.3f}  [{lo_:+.3f}, {hi_:+.3f}]")

    fri = cp[cp.checkpoint == "Fri (T-3d)"].copy()
    P("\nFRIDAY BIAS BY WHAT THE MARKET EXPECTED (settled minus implied; + = market too low)")
    fri["bucket"] = pd.cut(fri.implied_mean, [0, 40, 60, 75, 85, 101],
                           labels=["<40", "40-60", "60-75", "75-85", "85+"], right=False)
    for b, g in fri.groupby("bucket", observed=True):
        d = g.final_score - g.implied_mean
        P(f"  implied {b:<6} n={len(g):>3}  avg {d.mean():+5.1f}  (+/- {1.96 * d.std() / np.sqrt(len(g)):.1f})"
          f"  MAE {d.abs().mean():4.1f}")

    fri = fri.merge(films[["event_ticker", "total_volume"]], on="event_ticker")
    fri["vol_group"] = pd.qcut(fri.total_volume, 3, labels=["low volume", "mid volume", "high volume"])
    fri["year"] = fri.close_time.str[:4]
    P("\nFRIDAY ERROR BY VOLUME AND YEAR")
    for col in ["vol_group", "year"]:
        for b, g in fri.groupby(col, observed=True):
            d = g.final_score - g.implied_mean
            P(f"  {str(b):<12} n={len(g):>3}  MAE {d.abs().mean():4.1f}  bias {d.mean():+5.1f}")

    P("\nSTRIKE CALIBRATION (does a 30c contract win ~30% of the time?)")
    for name in ["T-7d", "Fri (T-3d)", "Sun (T-1d)"]:
        g = sp[sp.checkpoint == name].copy()
        g["bin"] = pd.cut(g.price, [0, .05, .15, .3, .5, .7, .85, .95, 1.0001], right=False)
        P(f"  {name}  (Brier {((g.price - g.outcome) ** 2).mean():.3f}, n={len(g)} strike prices"
          f" from {g.event_ticker.nunique()} films)")
        for b, gg in g.groupby("bin", observed=True):
            P(f"    priced {str(b):<14} n={len(gg):>4}  avg price {gg.price.mean():.2f}  won {gg.outcome.mean():.2f}")

    P("\nBIGGEST FRIDAY MISSES")
    big = fri.reindex((fri.final_score - fri.implied_mean).abs().sort_values(ascending=False).index).head(10)
    for _, r in big.iterrows():
        P(f"  {r.movie[:36]:<36} implied {r.implied_mean:5.1f}  settled {r.final_score:3.0f}"
          f"  ({r.final_score - r.implied_mean:+.0f})")

    text = "\n".join(lines)
    (OUT / "summary.txt").write_text(text + "\n", encoding="utf-8")
    print(text)
    print(f"\nFiles are in {OUT}")


if __name__ == "__main__":
    main()
