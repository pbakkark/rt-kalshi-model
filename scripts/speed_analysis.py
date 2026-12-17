#!/usr/bin/env python3
"""
Is Kalshi slow to catch up with the Rotten Tomatoes page? (the speed test)

    python3 scripts/speed_analysis.py

Run after wayback_rt.py (past RT readings) and kalshi_pull.py (prices).
Needs pandas and numpy. Works on a partial Wayback download too.

For every past reading of a film's RT page (time t, X fresh out of N), a
simple "RT-now" model says where Monday's score will land:
    Monday's score ~ normal(mean, sd)
    mean from today's exact RT share, hours left, and review count;
    sd shrinks as reviews pile up and settlement nears.
The model is fitted only on films that settled earlier (walk-forward), so
it never sees the film it is predicting.

Then, at the same moment t, it is compared with Kalshi's price for each
strike:
  1. Accuracy: Brier score of the model vs the market (and both averaged).
  2. Catch-up: after a reading, does Kalshi's price move toward the model
     over the next 1, 3 and 6 hours? (If Kalshi lags RT, it should.)
  3. Trading: buy when the model beats Kalshi's price by an edge, using the
     price an hour after the reading (so the market had time to react),
     with the spread and fee, held to settlement. First signal per strike.

Writes data/wayback/analysis/: readings.csv, pairs.csv, trades.csv, summary.txt
"""

import sys
from math import erf, sqrt
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from market_analysis import load_film, snapshot  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
K = ROOT / "data" / "kalshi"
W = ROOT / "data" / "wayback"
OUT = W / "analysis"
MIN_REVIEWS = 5
MIN_TRAIN_FILMS = 20
MAX_STALE_H = 3
BUCKETS = [(96, 400, "4+ days out"), (48, 96, "2-4 days"), (24, 48, "1-2 days"),
           (4, 24, "4-24 hours"), (0, 4, "last 4 hours")]
EDGES = [0.03, 0.05, 0.10]
RNG = np.random.default_rng(31)


def phi(z):
    return 0.5 * (1 + np.vectorize(erf)(z / sqrt(2)))


def fee(p):
    return 0.07 * p * (1 - p)


def boot(v, stat=np.mean, n=4000):
    v = np.asarray(v, float)
    if len(v) < 5:
        return np.nan, np.nan
    b = [stat(RNG.choice(v, len(v))) for _ in range(n)]
    return np.percentile(b, 2.5), np.percentile(b, 97.5)


def ci(lo, hi, f="+.2f"):
    return "(too few films)" if np.isnan(lo) else f"[{lo:{f}}, {hi:{f}}]"


def design(r):
    x = r.exact.to_numpy(float)
    return np.column_stack([np.ones(len(r)), x, np.log1p(r.hours.to_numpy(float)),
                            (x - 50) / np.sqrt(r.n.to_numpy(float)),
                            1 / np.sqrt(r.n.to_numpy(float))])


def fit_predict(train, test):
    """Weighted least squares for the mean (each film counts once), then a
    model of the spread: log(residual^2) on log(reviews) and log(hours)."""
    w = 1 / train.groupby("event_ticker").event_ticker.transform("size").to_numpy(float)
    X, y = design(train), train.final.to_numpy(float)
    sw = np.sqrt(w)
    beta = np.linalg.lstsq(X * sw[:, None], y * sw, rcond=None)[0]
    res = y - X @ beta
    Z = np.column_stack([np.ones(len(train)), np.log(train.n), np.log1p(train.hours)])
    g = np.linalg.lstsq(Z * sw[:, None], np.log(res ** 2 + 0.25) * sw, rcond=None)[0]
    Xt = design(test)
    Zt = np.column_stack([np.ones(len(test)), np.log(test.n), np.log1p(test.hours)])
    mean = np.clip(Xt @ beta, 0, 100)
    sd = np.sqrt(np.exp(Zt @ g + 1.27)).clip(0.7, 25)
    return mean, sd


def main():
    lines = []

    def P(s=""):
        print(s)
        lines.append(s)

    OUT.mkdir(parents=True, exist_ok=True)
    h = pd.read_csv(W / "rt_history.csv")
    films = pd.read_csv(K / "training_films.csv")
    films = films[films.usable.astype(str).str.lower().isin(["1", "1.0", "true"])]
    mk = pd.read_csv(K / "markets.csv")
    strikes_by_ticker = dict(zip(mk.ticker, mk.floor_strike))

    h = h.dropna(subset=["critics_reviews", "critics_fresh"])
    h["n"] = h.critics_reviews.astype(float)
    h = h[h.n >= MIN_REVIEWS].copy()
    h["exact"] = 100 * h.critics_fresh.astype(float) / h.n
    h["hours"] = h.hours_to_settle.astype(float).clip(lower=0)
    h["t"] = pd.to_datetime(h.capture_utc, utc=True).astype("int64") // 10 ** 9
    h = h.merge(films[["event_ticker", "final_score", "close_time"]], on="event_ticker")
    h = h.rename(columns={"final_score": "final"})
    h["settle"] = pd.to_datetime(h.close_time, utc=True)
    h = h.sort_values(["settle", "t"]).reset_index(drop=True)

    # ---------------------------------------------------------------- model, walk-forward
    order = h.drop_duplicates("event_ticker")[["event_ticker", "settle"]].reset_index(drop=True)
    h["mean"], h["sd"] = np.nan, np.nan
    for i, row in order.iterrows():
        if i < MIN_TRAIN_FILMS:
            continue
        train = h[h.settle < row.settle]
        if train.event_ticker.nunique() < MIN_TRAIN_FILMS:
            continue
        idx = h.index[h.event_ticker == row.event_ticker]
        m, s = fit_predict(train, h.loc[idx])
        h.loc[idx, "mean"], h.loc[idx, "sd"] = m, s
    h.to_csv(OUT / "readings.csv", index=False)
    test = h.dropna(subset=["mean"])

    P("SPEED TEST: does Kalshi lag the Rotten Tomatoes page?")
    P("=" * 76)
    P(f"Past RT readings with {MIN_REVIEWS}+ reviews: {len(h)} on {h.event_ticker.nunique()} films. "
      f"Model tested on {len(test)} readings of {test.event_ticker.nunique()} films "
      f"(the first {MIN_TRAIN_FILMS} films by date only train it).")
    if test.empty:
        P("Not enough films yet - let wayback_rt.py run longer.")
        (OUT / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return

    # ---------------------------------------------------------------- pair with Kalshi
    rows = []
    for et, g in test.groupby("event_ticker"):
        fc, _ = load_film(et, strikes_by_ticker)
        if not fc:
            continue
        for _, r in g.iterrows():
            now = snapshot(fc, r.t)
            if now is None:
                continue
            later = {H: snapshot(fc, r.t + H * 3600) for H in (1, 3, 6)}
            for _, s in now.iterrows():
                if pd.isna(s.mid) or s.stale_s > MAX_STALE_H * 3600:
                    continue
                k = s.strike
                p_model = float(np.clip(1 - phi((k + 0.5 - r["mean"]) / r.sd), 0.005, 0.995))
                rec = {"event_ticker": et, "movie": r.movie, "t": r.t, "hours": r.hours, "n": r.n,
                       "exact": round(r.exact, 2), "model_mean": round(r["mean"], 2), "model_sd": round(r.sd, 2),
                       "strike": k, "mid": s.mid, "spread": s.spread, "p_model": round(p_model, 4),
                       "outcome": int(r.final > k)}
                for H, snap in later.items():
                    v = snap[snap.strike == k] if snap is not None else None
                    rec[f"mid_{H}h"] = float(v.mid.iloc[0]) if v is not None and len(v) else np.nan
                    rec[f"spread_{H}h"] = float(v.spread.iloc[0]) if v is not None and len(v) else np.nan
                rows.append(rec)
    pairs = pd.DataFrame(rows)
    pairs.to_csv(OUT / "pairs.csv", index=False)
    if pairs.empty:
        P("No readings line up with Kalshi prices yet.")
        (OUT / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return
    live = pairs[pairs.mid.between(0.03, 0.97)].copy()

    # ---------------------------------------------------------------- 1. accuracy
    P("\n1. WHO PRICES THE STRIKES BETTER AT THE SAME MOMENT? (Brier score, lower is better;")
    P("   strikes Kalshi priced 3-97c; interval for 'model minus market' resamples films)")
    P(f"   {'time to settle':<15}{'films':>6}{'pairs':>7}{'market':>9}{'RT model':>10}{'average':>9}"
      f"{'model minus market':>32}")
    for lo, hi, lab in BUCKETS:
        x = live[(live.hours >= lo) & (live.hours < hi)]
        if len(x) < 10:
            continue
        bm, bp = (x.mid - x.outcome) ** 2, (x.p_model - x.outcome) ** 2
        ba = ((x.mid + x.p_model) / 2 - x.outcome) ** 2
        per = (bp - bm).groupby(x.event_ticker).mean()
        l, u = boot(per.values)
        P(f"   {lab:<15}{x.event_ticker.nunique():>6}{len(x):>7}{bm.mean():>9.4f}{bp.mean():>10.4f}"
          f"{ba.mean():>9.4f}{(bp - bm).mean():>+18.4f} {ci(l, u, '+.4f')}")
    x = test.drop_duplicates("event_ticker", keep="last")
    P(f"   Last reading before settlement: RT page {np.mean(np.abs(x.exact - x.final)):.2f} pts from the final score, "
      f"model {np.mean(np.abs(x['mean'] - x.final)):.2f}")

    # ---------------------------------------------------------------- 2. catch-up
    P("\n2. DOES KALSHI CATCH UP? Price change after a reading, when the model and the market disagree")
    P("   (cents moved toward the model; + means Kalshi was behind and moved the model's way)")
    for gap in (0.05, 0.10):
        x = live[(live.p_model - live.mid).abs() >= gap]
        if len(x) < 10:
            continue
        sgn = np.sign(x.p_model - x.mid)
        parts = []
        for H in (1, 3, 6):
            mv = ((x[f"mid_{H}h"] - x.mid) * sgn).dropna()
            per = mv.groupby(x.loc[mv.index, "event_ticker"]).mean()
            l, u = boot(per.values)
            parts.append(f"{H}h {mv.mean() * 100:+.1f}c {ci(l * 100, u * 100, '+.1f')}")
        won = (((x.p_model > x.mid) & (x.outcome == 1)) | ((x.p_model < x.mid) & (x.outcome == 0))).mean()
        P(f"   gap {gap * 100:.0f}c+: {len(x)} strike-readings on {x.event_ticker.nunique()} films; "
          + ", ".join(parts) + f"; outcome on the model's side {won:.0%}")

    # ---------------------------------------------------------------- 3. trading
    P("\n3. TRADING ON IT (price 1 hour after the reading, bid/ask and fee; first signal per strike;")
    P("   held to settlement; $1 contracts)")
    trades = []
    x = pairs.dropna(subset=["mid_1h"]).copy()
    x["ask"] = (x.mid_1h + x.spread_1h.fillna(0.02) / 2).clip(0.01, 0.99)
    x["bid"] = (x.mid_1h - x.spread_1h.fillna(0.02) / 2).clip(0.01, 0.99)
    x = x[x.mid_1h.between(0.03, 0.97)]
    for edge in EDGES:
        yes = x[x.p_model - x.ask - fee(x.ask) > edge].assign(side="yes")
        no = x[(1 - x.p_model) - (1 - x.bid) - fee(1 - x.bid) > edge].assign(side="no")
        t = pd.concat([yes, no]).sort_values("t").drop_duplicates(["event_ticker", "strike"])
        t["cost"] = np.where(t.side == "yes", t.ask, 1 - t.bid)
        t["won"] = np.where(t.side == "yes", t.outcome, 1 - t.outcome)
        t["pnl"] = t.won - t.cost - fee(t.cost)
        t["edge"] = edge
        trades.append(t)
    tr = pd.concat(trades) if trades else pd.DataFrame()
    tr.to_csv(OUT / "trades.csv", index=False)
    P(f"   {'edge':>6}{'trades':>8}{'films':>7}{'won':>6}{'P&L':>9}{'per trade':>11}{'95% CI (by film)':>22}"
      f"{'  by time to settle (P&L)':<40}")
    for edge in EDGES:
        t = tr[tr.edge == edge] if len(tr) else tr
        if len(t) < 5:
            P(f"   {edge * 100:>5.0f}c  too few trades")
            continue
        per = t.groupby("event_ticker").pnl.sum()
        l, u = boot(per.values, stat=np.sum)
        by = "  ".join(f"{lab.split()[0]}{'' if lab.startswith('last') else ' ' + lab.split()[1]}: "
                       f"{t[(t.hours >= lo) & (t.hours < hi)].pnl.sum():+.1f}" for lo, hi, lab in BUCKETS)
        P(f"   {edge * 100:>5.0f}c{len(t):>8}{t.event_ticker.nunique():>7}{t.won.mean():>6.0%}{t.pnl.sum():>+9.2f}"
          f"{t.pnl.mean():>+11.3f}{ci(l, u):>22}  {by}")

    (OUT / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nFiles are in {OUT}")


if __name__ == "__main__":
    main()
