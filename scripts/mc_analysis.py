#!/usr/bin/env python3
"""
Does Metacritic tell us something the Kalshi price is missing? (backlog #5)

    python3 scripts/mc_analysis.py

Run after mc_pull.py --backfill, build_features.py and market_analysis.py.
Needs pandas and numpy.

The idea: Rotten Tomatoes only counts each review as fresh or rotten, while
Metacritic averages how good the reviews are. A film with a healthy
Tomatometer but a low Metascore has lots of lukewarm "fresh" reviews, and the
next batch of lukewarm reviews can easily land rotten. If the market reads
only the Tomatometer, it would be too high on those films.

How it's tested:
  - "Metacritic's view of the RT score": each film's Metascore and positive /
    mixed / negative split, turned into an expected RT score by a line fitted
    only on films that settled earlier.
  - gap = market's expected RT score - Metacritic's view, at Thursday,
    Friday, Saturday and Sunday (10 AM ET).
  - If the idea is right, a big positive gap means the RT score drifts down
    by Monday (the market's miss is negative).

Caveat: Metacritic only shows today's score, not the score on that Thursday.
Most Metacritic reviews arrive at the review embargo, before release, so the
two are usually close. To check, the 10 dated reviews per film tell us how
many were already out; "clean" rows are films where at least 9 of the 10
were dated before the checkpoint day.

Writes data/model/: mc_tests.csv, mc_trades.csv, mc_summary.txt
"""

from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
M = ROOT / "data" / "model"
K = ROOT / "data" / "kalshi"
MC = ROOT / "data" / "mc"
RT = ROOT / "data" / "rt"
CHECKS = [("thu", "Thu (T-4d)", 4), ("fri", "Fri (T-3d)", 3), ("sat", "Sat (T-2d)", 2), ("sun", "Sun (T-1d)", 1)]
MIN_TRAIN = 30
GAPS = [5, 10, 15]
RNG = np.random.default_rng(21)


def fee(p):
    return 0.07 * p * (1 - p)


def boot(values, stat=np.mean, n=4000):
    v = np.asarray(values, float)
    v = v[~np.isnan(v)]
    if len(v) < 5:
        return np.nan, np.nan
    b = [stat(RNG.choice(v, len(v))) for _ in range(n)]
    return np.percentile(b, 2.5), np.percentile(b, 97.5)


def ci(lo, hi, f="+.2f"):
    return "(too few)" if np.isnan(lo) else f"[{lo:{f}}, {hi:{f}}]"


def mc_view(df):
    """Expected RT score from Metacritic, fitted only on films that settled earlier."""
    X = np.column_stack([np.ones(len(df)), df.metascore, df.pos_share, df.mixed_share])
    y = df.final_score.to_numpy(float)
    t = df.settle_time.to_numpy()
    out = np.full(len(df), np.nan)
    for i in range(len(df)):
        tr = t < t[i]
        if tr.sum() < MIN_TRAIN:
            continue
        beta = np.linalg.lstsq(X[tr], y[tr], rcond=None)[0]
        out[i] = np.clip(X[i] @ beta, 0, 100)
    return out


def main():
    lines = []

    def P(s=""):
        print(s)
        lines.append(s)

    films = pd.read_csv(M / "films.csv")
    films["settle_time"] = pd.to_datetime(films.settle_time, utc=True)
    mc = pd.read_csv(MC / "films.csv")
    mc = mc[pd.to_numeric(mc.metascore, errors="coerce").notna()].copy()
    for c in ("metascore", "mc_reviews", "mc_positive", "mc_mixed", "mc_negative"):
        mc[c] = pd.to_numeric(mc[c], errors="coerce")
    mc["pos_share"] = mc.mc_positive / mc.mc_reviews
    mc["mixed_share"] = mc.mc_mixed / mc.mc_reviews
    df = films.merge(mc[["event_ticker", "metascore", "mc_reviews", "pos_share", "mixed_share"]],
                     on="event_ticker").sort_values("settle_time").reset_index(drop=True)
    rt = pd.read_csv(RT / "films.csv")[["event_ticker", "critics_avg_rating"]]
    df = df.merge(rt, on="event_ticker", how="left")

    # share of the sampled reviews already out before each checkpoint day
    rv = pd.read_csv(MC / "reviews.csv")
    rv["date"] = pd.to_datetime(rv.date, errors="coerce", utc=True)
    monday = df.set_index("event_ticker").settle_time.dt.normalize()
    for w, _, days in CHECKS:
        cut = rv.event_ticker.map(monday) - pd.Timedelta(days=days)
        rv[f"in_{w}"] = rv.date < cut
        share = rv.groupby("event_ticker")[f"in_{w}"].mean()
        df[f"in_{w}"] = df.event_ticker.map(share)
    df["mc_view"] = mc_view(df)

    P("METACRITIC vs THE KALSHI PRICE (backlog #5)")
    P("=" * 76)
    P(f"1. COVERAGE: {len(df)} of {len(films)} settled Kalshi films have a Metascore "
      f"(median {df.mc_reviews.median():.0f} Metacritic reviews)")
    r = np.corrcoef(df.metascore, df.final_score)[0, 1]
    P(f"   Metascore vs final RT score: correlation {r:.2f}. Metacritic's view of the RT score "
      f"(fitted on earlier films only) misses the final RT score by {np.nanmean(np.abs(df.mc_view - df.final_score)):.1f} pts on average")
    P("   Share of the dated Metacritic reviews already out before each checkpoint day "
      "(median film / films with 9+ of 10 out):")
    P("   " + "   ".join(f"{lab.split()[0]} {df[f'in_{w}'].median():.0%} / {(df[f'in_{w}'] >= 0.9).mean():.0%}"
                          for w, lab, _ in CHECKS))

    P("\n2. WHO IS CLOSER TO MONDAY'S SCORE: the market, or Metacritic's view? (average miss, pts)")
    P(f"   {'checkpoint':<12}{'films':>6}{'market':>8}{'Metacritic':>12}{'clean films':>13}{'market':>8}{'Metacritic':>12}")
    for w, lab, _ in CHECKS:
        x = df.dropna(subset=[f"mkt_mean_{w}", "mc_view"])
        c = x[x[f"in_{w}"] >= 0.9]
        P(f"   {lab:<12}{len(x):>6}{(x.final_score - x[f'mkt_mean_{w}']).abs().mean():>8.2f}"
          f"{(x.final_score - x.mc_view).abs().mean():>12.2f}{len(c):>13}"
          f"{(c.final_score - c[f'mkt_mean_{w}']).abs().mean():>8.2f}{(c.final_score - c.mc_view).abs().mean():>12.2f}")

    P("\n3. THE IDEA: when the market is above Metacritic's view, does RT drift down by Monday?")
    P("   gap = market's expected score minus Metacritic's view; miss = Monday's score minus market")
    rows = []
    for w, lab, _ in CHECKS:
        x = df.dropna(subset=[f"mkt_mean_{w}", "mc_view", f"err_{w}"]).copy()
        x["gap"] = x[f"mkt_mean_{w}"] - x.mc_view
        for subset, s in (("all", x), ("clean", x[x[f"in_{w}"] >= 0.9])):
            if len(s) < 15:
                continue
            rr = np.corrcoef(s.gap, s[f"err_{w}"])[0, 1]
            z = np.arctanh(rr) * np.sqrt(len(s) - 3)
            slope = np.polyfit(s.gap, s[f"err_{w}"], 1)[0]
            hi_gap = s[s.gap >= 10][f"err_{w}"]
            lo, hi = boot(hi_gap.values)
            rows.append({"checkpoint": lab, "subset": subset, "films": len(s), "corr": rr, "z": z,
                         "slope": slope, "n_gap10": len(hi_gap), "miss_gap10": hi_gap.mean(),
                         "ci_low": lo, "ci_high": hi, "miss_rest": s[s.gap < 10][f"err_{w}"].mean()})
            P(f"   {lab:<11} {subset:<6} {len(s):>3} films: correlation {rr:+.2f} (z={z:+.1f}); "
              f"market 10+ pts above Metacritic: {len(hi_gap)} films, "
              f"Monday {hi_gap.mean():+.2f} pts {ci(lo, hi)}; others {s[s.gap < 10][f'err_{w}'].mean():+.2f}")
    pd.DataFrame(rows).round(4).to_csv(M / "mc_tests.csv", index=False)

    P("\n   The original version of the idea: Metascore under 60 but the market expects 70+")
    for w, lab, _ in CHECKS:
        x = df.dropna(subset=[f"mkt_mean_{w}", f"err_{w}"])
        s = x[(x.metascore < 60) & (x[f"mkt_mean_{w}"] >= 70)][f"err_{w}"]
        o = x[~((x.metascore < 60) & (x[f"mkt_mean_{w}"] >= 70))][f"err_{w}"]
        lo, hi = boot(s.values)
        P(f"   {lab:<11} {len(s):>3} films: Monday {s.mean():+.2f} pts vs the market {ci(lo, hi)}; "
          f"other films {o.mean():+.2f}")

    P("\n   Rotten Tomatoes' own average rating (final value, same caveat), as a cross-check:")
    for w, lab, _ in CHECKS:
        x = df.dropna(subset=[f"mkt_mean_{w}", f"err_{w}", "critics_avg_rating"])
        if len(x) < 15:
            continue
        g = x[f"mkt_mean_{w}"] - 10 * x.critics_avg_rating
        rr = np.corrcoef(g, x[f"err_{w}"])[0, 1]
        P(f"   {lab:<11} market minus 10 x RT average rating vs Monday miss: correlation {rr:+.2f} "
          f"(z={np.arctanh(rr) * np.sqrt(len(x) - 3):+.1f}, {len(x)} films)")

    # ---------------------------------------------------------------- trades
    P("\n4. ROUGH BACKTEST: fade the market when it's above Metacritic's view")
    P("   Gap >= G: buy No on strikes priced 10-90c; gap <= -G: buy Yes. $1 contracts, bid/ask and fee.")
    sp = pd.read_csv(K / "analysis" / "strike_probs.csv")
    trades = []
    for w, lab, _ in CHECKS:
        x = df.dropna(subset=[f"mkt_mean_{w}", "mc_view"]).copy()
        x["gap"] = x[f"mkt_mean_{w}"] - x.mc_view
        s = sp[(sp.checkpoint == lab) & sp.price.between(0.10, 0.90)].merge(
            x[["event_ticker", "gap", f"in_{w}", "settle_time"]], on="event_ticker")
        s["bid"] = (s.price - s.spread.fillna(0.02) / 2).clip(0.01, 0.99)
        s["ask"] = (s.price + s.spread.fillna(0.02) / 2).clip(0.01, 0.99)
        for G in GAPS:
            no = s[s.gap >= G]
            yes = s[s.gap <= -G]
            for side, t in (("no", no), ("yes", yes)):
                cost = (1 - t.bid) if side == "no" else t.ask
                win = (1 - t.outcome) if side == "no" else t.outcome
                trades.append(pd.DataFrame({"checkpoint": lab, "G": G, "side": side,
                                            "event_ticker": t.event_ticker, "strike": t.strike,
                                            "clean": t[f"in_{w}"] >= 0.9, "settle_time": t.settle_time,
                                            "cost": cost, "pnl": win - cost - fee(cost)}))
    tr = pd.concat(trades) if trades else pd.DataFrame()
    tr.to_csv(M / "mc_trades.csv", index=False)
    P(f"   {'checkpoint':<11}{'G':>4}{'films':>7}{'trades':>8}{'P&L':>9}{'per trade':>11}"
      f"{'95% CI (by film)':>22}{'clean only':>13}{'earlier/later half':>22}")
    for w, lab, _ in CHECKS:
        for G in GAPS:
            t = tr[(tr.checkpoint == lab) & (tr.G == G)]
            if len(t) < 5:
                continue
            per = t.groupby("event_ticker").pnl.sum()
            lo, hi = boot(per.values, stat=np.sum)
            cl = t[t.clean].pnl.sum()
            mid = df.settle_time.iloc[len(df) // 2]
            h1, h2 = t[t.settle_time < mid].pnl.sum(), t[t.settle_time >= mid].pnl.sum()
            P(f"   {lab:<11}{G:>4}{t.event_ticker.nunique():>7}{len(t):>8}{t.pnl.sum():>+9.2f}"
              f"{t.pnl.mean():>+11.3f}{ci(lo, hi):>22}{cl:>+13.2f}{h1:>+11.2f} /{h2:>+8.2f}")

    (M / "mc_summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nFiles are in {M}")


if __name__ == "__main__":
    main()
