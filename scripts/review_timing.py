#!/usr/bin/env python3
"""
When did each film's reviews arrive, and does a late arrival mean the market
was too optimistic? (backlog #2, historical part)

    python3 scripts/review_timing.py

Run after kalshi_pull.py, market_analysis.py and build_features.py.
Needs pandas and numpy.

There's no archive of review embargo times, but the market shows them: when
full reviews publish, uncertainty about the score collapses. For each film
this rebuilds the market's 80% range (10th-90th percentile of the implied
score) hour by hour over the final 10 days and takes the first hour it falls
to half its earlier width (days 7-10 before settlement) as the review arrival.
Checked against reported embargo times: Superman, Thunderbolts and Kraven
within an hour, A Minecraft Movie and Weapons on the right day, Borderlands a
day early (its social reactions moved the market first).

Writes data/model/review_timing.csv and review_timing_summary.txt.
"""

from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
K = ROOT / "data" / "kalshi"
M = ROOT / "data" / "model"
GRID = np.arange(0, 100)
HOURS = 240
RELEASE_H = 72       # Friday 10 AM ET = 72h before the Monday 10 AM snapshot
CUT = 0.5            # "reviews arrived" = 80% range at or below half its baseline


def width_and_mean(k, p):
    ok = ~np.isnan(p)
    if ok.sum() < 2:
        return np.nan, np.nan
    k, p = k[ok], np.minimum.accumulate(np.clip(p[ok], 0, 1))
    x = np.concatenate([[-1.0], k, [100.0]])
    y = np.concatenate([[1.0], p, [0.0]])
    surv = np.interp(GRID, x, y)
    cdf = 1 - surv
    q = lambda a: GRID[np.argmax(cdf >= a)] if (cdf >= a).any() else 100
    return q(0.9) - q(0.1), surv.sum()


def hourly(et, settle_ts):
    c = pd.read_csv(K / "candles" / f"{et}.csv",
                    usecols=["strike", "end_period_ts", "yes_bid_close", "yes_ask_close"])
    c["mid"] = (c.yes_bid_close + c.yes_ask_close) / 2
    piv = c.pivot_table(index="end_period_ts", columns="strike", values="mid", aggfunc="last").sort_index()
    grid = np.arange(settle_ts - HOURS * 3600, settle_ts + 1, 3600)
    piv = piv.reindex(piv.index.union(grid)).ffill().reindex(grid)
    k = np.array(piv.columns, float)
    o = np.argsort(k)
    rows = [width_and_mean(k[o], r) for r in piv.to_numpy()[:, o]]
    h = ((settle_ts - grid) // 3600).astype(int)
    return pd.DataFrame(rows, columns=["width", "mean"], index=h)


def main():
    films = pd.read_csv(M / "films.csv")
    films["settle"] = pd.to_datetime(films.settle_time, utc=True)
    out = []
    for _, f in films.iterrows():
        s = int(f.settle.timestamp())
        try:
            d = hourly(f.event_ticker, s)
        except (FileNotFoundError, ValueError):
            continue
        base = d.width[(d.index >= 168) & (d.index <= HOURS)].median()
        hit = d[(d.index < 168 + 24) & (d.width <= CUT * base)]
        arrival_h = int(hit.index.max()) if len(hit) else np.nan
        when = (f.settle - pd.Timedelta(hours=arrival_h)).tz_convert("America/New_York") if len(hit) else None
        out.append({
            "event_ticker": f.event_ticker, "movie": f.movie, "settle_time": f.settle_time,
            "final_score": f.final_score, "mkt_mean_7d": f.mkt_mean_7d, "err_7d": f.err_7d,
            "mkt_mean_thu": f.mkt_mean_thu, "err_thu": f.err_thu, "err_fri": f.err_fri,
            "baseline_width": base,
            "arrival_hours_before_settle": arrival_h,
            "arrival_days_before_release": round((arrival_h - RELEASE_H) / 24, 2) if len(hit) else np.nan,
            "arrival_et": when.strftime("%a %Y-%m-%d %H:00") if when is not None else "",
            "already_settled_view": int(base < 15),   # market already confident 7-10 days out
        })
    rt = pd.DataFrame(out)

    def bucket(r):
        if r.already_settled_view:
            return "before the final week"
        h = r.arrival_hours_before_settle
        if np.isnan(h):
            return "no clear arrival"
        if h >= 120:   # 120h before the Monday 10am ET reading = Wednesday 10am ET
            return "by Wed 10am ET"
        if h >= 90:
            return "Wed 10am-Thu 4pm ET"
        return "after Thu 4pm ET"
    rt["arrival_group"] = rt.apply(bucket, axis=1)
    rt["weak_7d"] = (rt.mkt_mean_7d < 60).astype(int)
    rt = rt.sort_values("settle_time")
    rt.to_csv(M / "review_timing.csv", index=False)

    lines = []
    P = lines.append
    P("WHEN REVIEWS ARRIVED (from the market's uncertainty collapse) AND THE MARKET'S MISS")
    P("miss = settled score minus implied score; + = market too low\n")
    order = ["before the final week", "by Wed 10am ET", "Wed 10am-Thu 4pm ET", "after Thu 4pm ET", "no clear arrival"]
    P(f"{'reviews arrived':<26}{'films':>6}{'miss 7d out':>13}{'miss Thu':>10}{'miss Fri':>10}{'weak films':>12}")
    for g in order:
        x = rt[rt.arrival_group == g]
        if x.empty:
            continue
        ci = lambda s: f"{s.mean():+5.1f}±{1.96 * s.std() / np.sqrt(max(len(s.dropna()), 1)):.1f}"
        P(f"{g:<26}{len(x):>6}{ci(x.err_7d):>13}{ci(x.err_thu):>10}{ci(x.err_fri):>10}{int(x.weak_7d.sum()):>12}")

    P("\nWEAK FILMS (market expects < 60 a week out): miss 7 days out by review timing")
    for g in order:
        x = rt[(rt.arrival_group == g) & (rt.weak_7d == 1)]
        y = rt[(rt.arrival_group == g) & (rt.weak_7d == 0)]
        if len(x) + len(y) == 0:
            continue
        P(f"  {g:<26} weak n={len(x):>3} {x.err_7d.mean():+5.1f}   others n={len(y):>3} {y.err_7d.mean():+5.1f}")

    late = rt[rt.arrival_group.isin(["Wed 10am-Thu 4pm ET", "after Thu 4pm ET"])]
    P(f"\nCORRELATION: hours of warning before release vs miss 7d out: "
      f"r = {rt[['arrival_days_before_release', 'err_7d']].dropna().corr().iloc[0, 1]:+.2f} "
      f"(n={rt[['arrival_days_before_release', 'err_7d']].dropna().shape[0]})")
    P(f"Late-review films (after Wed 10am ET): {len(late)}; share that were weak a week out: "
      f"{late.weak_7d.mean():.0%} vs {rt.weak_7d.mean():.0%} overall")

    text = "\n".join(lines)
    (M / "review_timing_summary.txt").write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
