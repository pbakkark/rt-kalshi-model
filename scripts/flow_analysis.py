#!/usr/bin/env python3
"""
Does trading activity before a checkpoint predict where the score settles
relative to the price? (backlog #1)

    python3 scripts/flow_analysis.py

Run after kalshi_trades.py, market_analysis.py and build_features.py.
Needs pandas and numpy.

For each film and checkpoint (7 days out, Thu, Fri, Sat, Sun) it measures,
over the previous 24h and 72h:
    flow        net contracts bought by aggressive traders on the Yes side,
                as a share of all contracts traded (-1 = all selling, +1 = all buying)
    big_flow    the same for large trades only (1,000+ contracts)
    activity    contracts traded (log scale)
    move        change in the market's implied score
and compares them with the market's miss at that checkpoint (settled score
minus implied score). If buying pressure predicts a positive miss, the market
under-reacts to its own order flow; if negative, it over-reacts.

Then: a walk-forward model (each film predicted only from earlier films) with
and without these features, and simple follow-the-flow / fade-the-flow
backtests after fees and spread, split into earlier and later films.

Writes data/model/flow_features.csv, flow_tests.csv, flow_summary.txt.
"""

from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
K = ROOT / "data" / "kalshi"
M = ROOT / "data" / "model"

CHECKPOINTS = {"7d": ("T-7d", 168), "thu": ("Thu (T-4d)", 96), "fri": ("Fri (T-3d)", 72),
               "sat": ("Sat (T-2d)", 48), "sun": ("Sun (T-1d)", 24)}
WINDOWS = [24, 72]
BIG = 1000          # contracts; roughly the top 1% of trades
MIN_CONTRACTS = 100  # below this a window's flow is treated as unknown (0)
FIRST_TEST = 100
ALPHA = 300          # same order as the penalty chosen in first_model.py


def fee(p):
    return 0.07 * p * (1 - p)


def ridge_fit(X, y, alpha):
    mu, sd = X.mean(0), X.std(0)
    sd[sd == 0] = 1
    Z = (X - mu) / sd
    ym = y.mean()
    beta = np.linalg.solve(Z.T @ Z + alpha * np.eye(Z.shape[1]), Z.T @ (y - ym))
    return mu, sd, ym, beta


def ridge_predict(m, X):
    mu, sd, ym, beta = m
    return ym + ((X - mu) / sd) @ beta


def corr_ci(x, y):
    x, y = np.asarray(x, float), np.asarray(y, float)
    ok = ~(np.isnan(x) | np.isnan(y))
    x, y = x[ok], y[ok]
    if len(x) < 15 or x.std() == 0:
        return np.nan, np.nan, np.nan, len(x)
    r = np.corrcoef(x, y)[0, 1]
    se = 1 / np.sqrt(len(x) - 3)
    return r, np.tanh(np.arctanh(r) - 1.96 * se), np.tanh(np.arctanh(r) + 1.96 * se), len(x)


def main():
    films = pd.read_csv(M / "films.csv")
    films["settle_ts"] = pd.to_datetime(films.settle_time, utc=True).astype("int64") // 10**9
    films = films.sort_values("settle_ts").reset_index(drop=True)
    curve = pd.read_csv(K / "analysis" / "curve.csv").set_index(["event_ticker", "hours_before"]).implied_mean
    sp = pd.read_csv(K / "analysis" / "strike_probs.csv")

    # ------------------------------------------------------------ features
    rows = []
    for _, f in films.iterrows():
        p = K / "trades" / f"{f.event_ticker}.csv"
        if not p.exists():
            continue
        t = pd.read_csv(p, usecols=["ts", "count", "taker_side"])
        t["signed"] = np.where(t.taker_side == "yes", t["count"], -t["count"])
        ts = t.ts.to_numpy()
        for w, (name, h) in CHECKPOINTS.items():
            T = f.settle_ts - h * 3600
            r = {"event_ticker": f.event_ticker, "when": w, "settle_ts": f.settle_ts,
                 "final_score": f.final_score, "mkt_mean": f.get(f"mkt_mean_{w}"),
                 "err": f.get(f"err_{w}")}
            for L in WINDOWS:
                win = t[(ts > T - L * 3600) & (ts <= T)]
                tot = win["count"].sum()
                r[f"flow_{L}h"] = win.signed.sum() / tot if tot >= MIN_CONTRACTS else 0.0
                big = win[win["count"] >= BIG]
                r[f"big_flow_{L}h"] = big.signed.sum() / big["count"].sum() if len(big) else 0.0
                r[f"big_n_{L}h"] = len(big)
                r[f"activity_{L}h"] = np.log10(1 + tot)
                now, before = curve.get((f.event_ticker, h)), curve.get((f.event_ticker, h + L))
                r[f"move_{L}h"] = (now - before) if now is not None and before is not None else np.nan
            rows.append(r)
    ff = pd.DataFrame(rows).dropna(subset=["err", "mkt_mean"])
    ff.to_csv(M / "flow_features.csv", index=False)
    feats = [c for c in ff.columns if c.startswith(("flow_", "big_flow_", "activity_", "move_"))]

    lines = []
    P = lines.append
    P("ORDER FLOW vs THE MARKET'S MISS (settled minus implied; + = market too low)")
    P("Positive correlation = buying pressure / price rises are followed by MORE upside")
    P("(market under-reacts). Negative = they overshoot (market over-reacts).\n")

    # ------------------------------------------------------------ correlations
    tests = []
    for w in CHECKPOINTS:
        g = ff[ff.when == w]
        for c in feats:
            r, lo, hi, n = corr_ci(g[c], g.err)
            tests.append({"when": w, "feature": c, "n": n, "r": r, "lo": lo, "hi": hi})
    tests = pd.DataFrame(tests)
    tests.to_csv(M / "flow_tests.csv", index=False)
    P(f"{'feature':<16}" + "".join(f"{CHECKPOINTS[w][0]:>17}" for w in CHECKPOINTS))
    for c in feats:
        cells = []
        for w in CHECKPOINTS:
            x = tests[(tests.when == w) & (tests.feature == c)].iloc[0]
            star = "*" if (x.lo > 0 or x.hi < 0) else " "
            cells.append(f"{x.r:+.2f} [{x.lo:+.2f},{x.hi:+.2f}]{star}" if not np.isnan(x.r) else "n/a")
        P(f"{c:<16}" + "".join(f"{s:>17}" for s in cells))
    P(f"\n* = interval excludes zero. {len(tests)} tests, so ~{round(len(tests) * 0.05)} would by chance alone.")

    # ------------------------------------------------------------ quintiles of 72h flow
    P("\nMISS BY 72h FLOW QUINTILE (most selling -> most buying)")
    for w in ["7d", "fri"]:
        g = ff[ff.when == w].copy()
        g["q"] = pd.qcut(g.flow_72h.rank(method="first"), 5, labels=["Q1 sell", "Q2", "Q3", "Q4", "Q5 buy"])
        s = g.groupby("q", observed=True).err.agg(["count", "mean"])
        P(f"  {CHECKPOINTS[w][0]:<11} " + "  ".join(f"{q}: {m:+.1f} (n={int(n)})" for q, (n, m) in s.iterrows()))

    # ------------------------------------------------------------ walk-forward model
    P("\nWALK-FORWARD: does adding flow features beat the market? (each film predicted from earlier films)")
    preds = []
    for w in CHECKPOINTS:
        g = ff[ff.when == w].sort_values("settle_ts").reset_index(drop=True)
        X = g[feats].fillna(0).to_numpy(float)
        y = g.err.to_numpy(float)
        out = []
        for i in range(FIRST_TEST, len(g)):
            train = g.settle_ts.to_numpy() < g.settle_ts[i]
            if train.sum() < 50:
                continue
            m = ridge_fit(X[train], y[train], ALPHA)
            out.append((i, float(ridge_predict(m, X[i:i + 1])[0])))
        if not out:
            continue
        idx = [i for i, _ in out]
        pr = np.array([p for _, p in out])
        e_mkt = np.abs(y[idx])
        e_mod = np.abs(y[idx] - pr)
        d = e_mkt - e_mod
        rng = np.random.default_rng(0)
        b = [rng.choice(d, len(d)).mean() for _ in range(4000)]
        lo, hi = np.percentile(b, [2.5, 97.5])
        P(f"  {CHECKPOINTS[w][0]:<11} {len(idx)} test films: market miss {e_mkt.mean():.2f}, with flow {e_mod.mean():.2f}"
          f"  (improvement {d.mean():+.2f} [{lo:+.2f}, {hi:+.2f}])")
        preds.append(pd.DataFrame({"event_ticker": g.event_ticker[idx].values, "when": w, "pred": pr}))
    preds = pd.concat(preds) if preds else pd.DataFrame()

    # ------------------------------------------------------------ rule backtests
    P("\nRULE BACKTESTS ($1 contracts on every strike priced 10-90c, after fees and half the spread)")
    P("  follow: |72h flow| > threshold -> trade in the flow's direction; fade: the opposite")
    rng = np.random.default_rng(1)
    cut = films.settle_ts.iloc[FIRST_TEST]
    for w in ["7d", "thu", "fri"]:
        g = ff[ff.when == w].set_index("event_ticker")
        s = sp[(sp.checkpoint == CHECKPOINTS[w][0]) & sp.event_ticker.isin(g.index)
               & (sp.price > 0.10) & (sp.price < 0.90)].copy()
        s = s.join(g[["flow_72h", "settle_ts"]], on="event_ticker")
        s["bid"] = (s.price - s.spread.fillna(0.02) / 2).clip(0.01, 0.99)
        s["ask"] = (s.price + s.spread.fillna(0.02) / 2).clip(0.01, 0.99)
        for thr in [0.2, 0.4]:
            for mode in ["follow", "fade"]:
                direction = np.sign(s.flow_72h) * (1 if mode == "follow" else -1)
                act = s[s.flow_72h.abs() > thr].copy()
                d = direction[act.index]
                yes = d > 0
                cost = np.where(yes, act.ask, 1 - act.bid)
                win = np.where(yes, act.outcome, 1 - act.outcome)
                act["pnl"] = win - cost - fee(cost)
                parts = []
                for label, sub in [("earlier", act[act.settle_ts < cut]), ("later", act[act.settle_ts >= cut])]:
                    if sub.empty:
                        parts.append(f"{label}: none")
                        continue
                    pf = sub.groupby("event_ticker").pnl.sum()
                    bb = [rng.choice(pf.values, len(pf)).sum() for _ in range(3000)]
                    lo, hi = np.percentile(bb, [2.5, 97.5])
                    parts.append(f"{label}: {len(pf)} films ${sub.pnl.sum():+.1f} [{lo:+.1f},{hi:+.1f}]")
                P(f"  {CHECKPOINTS[w][0]:<11} {mode:<6} |flow|>{thr}:  " + "   ".join(parts))

    # ------------------------------------------------------------ model at strike level
    P("\nFLOW MODEL AT STRIKE LEVEL (test films; shifts the market's curve by the model's correction)")
    for w in ["fri", "sat"]:
        pw = preds[preds.when == w].set_index("event_ticker").pred if len(preds) else pd.Series(dtype=float)
        s = sp[(sp.checkpoint == CHECKPOINTS[w][0]) & sp.event_ticker.isin(pw.index)].copy()
        if s.empty:
            continue
        out = []
        for et, g in s.groupby("event_ticker"):
            o = np.argsort(g.strike.to_numpy())
            k = g.strike.to_numpy(float)[o]
            pr = np.minimum.accumulate(g.price.to_numpy(float)[o])  # simple monotone fix
            x = np.concatenate([[-1.0], k, [100.0]])
            yv = np.concatenate([[1.0], pr, [0.0]])
            for _, r in g.iterrows():
                out.append({"event_ticker": et, "price": r.price, "spread": r.spread, "outcome": r.outcome,
                            "p_model": float(np.interp(r.strike - pw[et], x, yv))})
        x = pd.DataFrame(out)
        mid = x[(x.price > 0.05) & (x.price < 0.95)]
        P(f"  {CHECKPOINTS[w][0]:<11} Brier on {len(mid)} strikes: market {((mid.price - mid.outcome) ** 2).mean():.4f}"
          f"  model {((mid.p_model - mid.outcome) ** 2).mean():.4f}")
        x["bid"] = (x.price - x.spread.fillna(0.02) / 2).clip(0.01, 0.99)
        x["ask"] = (x.price + x.spread.fillna(0.02) / 2).clip(0.01, 0.99)
        for edge in [0.03, 0.05, 0.10]:
            buy_yes = x.p_model - x.ask - fee(x.ask) > edge
            buy_no = (1 - x.p_model) - (1 - x.bid) - fee(1 - x.bid) > edge
            tr = pd.concat([
                x[buy_yes].assign(pnl=lambda d: d.outcome - d.ask - fee(d.ask)),
                x[buy_no].assign(pnl=lambda d: (1 - d.outcome) - (1 - d.bid) - fee(1 - d.bid))])
            if tr.empty:
                P(f"    edge {edge:.2f}: no trades")
                continue
            pf = tr.groupby("event_ticker").pnl.sum()
            bb = [rng.choice(pf.values, len(pf)).sum() for _ in range(3000)]
            lo, hi = np.percentile(bb, [2.5, 97.5])
            P(f"    edge {edge:.2f}: {len(tr)} trades on {len(pf)} films, P&L ${tr.pnl.sum():+.2f} "
              f"[{lo:+.2f}, {hi:+.2f}]")

    text = "\n".join(lines)
    (M / "flow_summary.txt").write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
