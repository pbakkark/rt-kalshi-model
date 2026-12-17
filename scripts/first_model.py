#!/usr/bin/env python3
"""
First look at whether anything beats the Kalshi market.

    python3 scripts/first_model.py

Needs pandas and numpy. Reads data/model/films.csv (build_features.py) and
data/kalshi/analysis/strike_probs.csv (market_analysis.py).

1. Signal tests: does the market's miss (settled score minus implied score)
   differ by genre, rating, season, crowding, franchise, etc.?
2. Walk-forward model: a ridge regression predicts the market's miss from
   those features. Each film is predicted using ONLY films that settled
   before it, exactly as if trading live. Compared with (a) the market as is
   and (b) the market plus its average historical bias.
3. Strike pricing: shifts the market's own probability curve by the model's
   correction and scores both against outcomes (Brier score).
4. Rough backtest: buys a strike when the model's probability beats the ask
   (or bid, for No) by an edge, after Kalshi's fee (0.07 x P x (1-P)).
5. The one lead so far: fading films the market already expects to be weak
   a week before settlement.

Writes data/model/: signal_tests.csv, predictions.csv, backtest_trades.csv,
summary.txt.
"""

from math import erf, sqrt
from pathlib import Path
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
M = ROOT / "data" / "model"
K = ROOT / "data" / "kalshi"

CHECKPOINT_NAMES = {"7d": "T-7d", "thu": "Thu (T-4d)", "fri": "Fri (T-3d)"}
FIRST_TEST = 100        # first ~100 films (by settlement date) are only ever training data
ALPHA_TUNE_FROM = 60    # films 60-99 pick the ridge penalty
ALPHAS = [1, 3, 10, 30, 100, 300, 1000]
EDGES = [0.03, 0.05, 0.10]

BINARY = ["g_mystery_thriller", "g_comedy", "g_drama", "g_adventure", "g_action", "g_horror",
          "g_fantasy", "g_kids_family", "g_sci_fi", "g_animation", "g_crime", "g_romance",
          "g_biography", "g_holiday", "rating_r", "rating_pg_13", "rating_pg",
          "season_jan_feb", "season_spring", "season_summer", "season_fall", "season_nov_dec",
          "hol_any", "early_premiere", "is_sequel", "has_subtitle"]


def norm_p(z):
    return 0.5 * (1 + erf(z / sqrt(2)))


# --------------------------------------------------------------------------
# Features
# --------------------------------------------------------------------------

def add_derived(df, w):
    d = df.copy()
    d["x_mkt_mean"] = d[f"mkt_mean_{w}"]
    d["x_mkt_width"] = d[f"mkt_width_{w}"]
    d["x_log_mkt_volume"] = np.log10(1 + d[f"mkt_volume_{w}"].fillna(0))
    d["x_mkt_spread"] = d[f"mkt_spread_{w}"]
    prev = {"7d": "14d", "thu": "7d", "fri": "7d"}[w]
    d["x_mkt_move"] = (d[f"mkt_mean_{w}"] - d[f"mkt_mean_{prev}"]).fillna(0)
    d["x_listed_days"] = d["listed_days_before"]
    d["x_crowd_same_monday"] = d["crowd_same_monday"]
    d["x_crowd_7d"] = d["crowd_within_7d"]
    for who in ["director", "cast"]:
        dev = d[f"{who}_prior_mean"] - d[f"mkt_mean_{w}"]
        d[f"x_{who}_vs_mkt"] = dev.fillna(0)
        d[f"x_has_{who}_record"] = d[f"{who}_prior_mean"].notna().astype(int)
    return d


def feature_cols(d):
    return [c for c in d.columns if c.startswith("x_")] + BINARY


def ridge_fit(X, y, alpha):
    mu, sd = X.mean(0), X.std(0)
    sd[sd == 0] = 1
    Z = (X - mu) / sd
    ym = y.mean()
    A = Z.T @ Z + alpha * np.eye(Z.shape[1])
    beta = np.linalg.solve(A, Z.T @ (y - ym))
    return mu, sd, ym, beta


def ridge_predict(model, X):
    mu, sd, ym, beta = model
    return ym + ((X - mu) / sd) @ beta


def walk_forward(d, cols, target, alpha, start, stop=None):
    """Predict each film from films that settled strictly earlier."""
    preds = {}
    X = d[cols].to_numpy(float)
    y = d[target].to_numpy(float)
    t = d["settle_time"].to_numpy()
    for i in range(start, stop or len(d)):
        train = t < t[i]
        if train.sum() < 30:
            continue
        m = ridge_fit(X[train], y[train], alpha)
        preds[i] = (float(ridge_predict(m, X[i:i + 1])[0]), float(y[train].mean()),
                    float(np.std(y[train] - ridge_predict(m, X[train]))))
    return preds


# --------------------------------------------------------------------------
# Strike curve helpers
# --------------------------------------------------------------------------

def monotone_decreasing(y):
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


def survival_fn(strikes, prices):
    o = np.argsort(strikes)
    k = np.asarray(strikes, float)[o]
    p = np.clip(monotone_decreasing(np.asarray(prices, float)[o]), 0, 1)
    x = np.concatenate([[-1.0], k, [100.0]])
    s = np.concatenate([[1.0], p, [0.0]])
    return lambda q: np.interp(q, x, s)


def fee(p):
    return 0.07 * p * (1 - p)


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    films = pd.read_csv(M / "films.csv")
    films["settle_time"] = pd.to_datetime(films["settle_time"], utc=True)
    films = films.sort_values("settle_time").reset_index(drop=True)
    sp = pd.read_csv(K / "analysis" / "strike_probs.csv")
    lines = []
    P = lines.append

    # ------------------------------------------------------------ 1. signals
    P("1. WHICH SIGNALS LINE UP WITH THE MARKET'S MISS?")
    P("   miss = settled score minus market's implied score (+ = market too low)")
    rows = []
    for w in ["7d", "fri"]:
        d = add_derived(films, w).dropna(subset=[f"err_{w}"])
        e = d[f"err_{w}"]
        for c in BINARY:
            a, b = e[d[c] == 1], e[d[c] == 0]
            if len(a) < 8 or len(b) < 8:
                continue
            diff = a.mean() - b.mean()
            se = np.sqrt(a.var() / len(a) + b.var() / len(b))
            rows.append({"when": w, "signal": c, "kind": "group", "n_group": len(a),
                         "effect": round(diff, 2), "ci_low": round(diff - 1.96 * se, 2),
                         "ci_high": round(diff + 1.96 * se, 2), "z": round(diff / se, 2)})
        for c in ["x_mkt_mean", "x_mkt_width", "x_log_mkt_volume", "x_mkt_spread", "x_mkt_move",
                  "x_listed_days", "x_crowd_same_monday", "x_crowd_7d",
                  "x_director_vs_mkt", "x_cast_vs_mkt"]:
            x = d[c]
            if c in ("x_director_vs_mkt", "x_cast_vs_mkt"):
                keep = d[c.replace("_vs_mkt", "").replace("x_", "x_has_") + "_record"] == 1
                x, ee = x[keep], e[keep]
            else:
                ee = e
            if len(x) < 15 or x.std() == 0:
                continue
            r = np.corrcoef(x, ee)[0, 1]
            zf = np.arctanh(r) * np.sqrt(len(x) - 3)
            lo, hi = np.tanh(np.arctanh(r) - 1.96 / np.sqrt(len(x) - 3)), np.tanh(np.arctanh(r) + 1.96 / np.sqrt(len(x) - 3))
            rows.append({"when": w, "signal": c, "kind": "correlation", "n_group": len(x),
                         "effect": round(r, 3), "ci_low": round(lo, 3), "ci_high": round(hi, 3),
                         "z": round(zf, 2)})
    sig = pd.DataFrame(rows)
    sig.to_csv(M / "signal_tests.csv", index=False)
    for w in ["7d", "fri"]:
        g = sig[sig.when == w].reindex(sig[sig.when == w].z.abs().sort_values(ascending=False).index)
        P(f"\n   {CHECKPOINT_NAMES[w]}: strongest of {len(g)} signals tested "
          f"(expect ~{max(1, round(len(g) * 0.05))} to clear |z|>2 by chance alone)")
        for _, r in g.head(8).iterrows():
            unit = "pts vs other films" if r.kind == "group" else "correlation"
            P(f"     {r.signal:<22} n={r.n_group:>3}  {r.effect:+.2f} {unit}  "
              f"[{r.ci_low:+.2f}, {r.ci_high:+.2f}]  z={r.z:+.1f}")

    # ------------------------------------------------------------ 2. model
    P("\n2. WALK-FORWARD MODEL (each film predicted only from films settled before it)")
    all_preds = []
    for w in ["7d", "thu", "fri"]:
        d = add_derived(films, w).dropna(subset=[f"err_{w}", f"mkt_mean_{w}"]).reset_index(drop=True)
        cols = feature_cols(d)
        d[cols] = d[cols].fillna(0)
        target = f"err_{w}"
        # choose the penalty on films 60-99 only
        best = None
        for a in ALPHAS:
            pr = walk_forward(d, cols, target, a, ALPHA_TUNE_FROM, FIRST_TEST)
            mae = np.mean([abs(d.loc[i, target] - p[0]) for i, p in pr.items()])
            if best is None or mae < best[1]:
                best = (a, mae)
        alpha = best[0]
        pr = walk_forward(d, cols, target, alpha, FIRST_TEST)
        idx = sorted(pr)
        test = d.loc[idx].copy()
        test["pred_resid"] = [pr[i][0] for i in idx]
        test["bias_resid"] = [pr[i][1] for i in idx]
        test["resid_sd"] = [pr[i][2] for i in idx]
        test["when"] = w
        err_mkt = test[target].abs()
        err_bias = (test[target] - test.bias_resid).abs()
        err_model = (test[target] - test.pred_resid).abs()
        rng = np.random.default_rng(0)
        diffs = (err_mkt - err_model).to_numpy()
        boots = [rng.choice(diffs, len(diffs)).mean() for _ in range(4000)]
        lo, hi = np.percentile(boots, [2.5, 97.5])
        P(f"\n   {CHECKPOINT_NAMES[w]}  test films: {len(test)} "
          f"({test.settle_time.min():%b %Y} to {test.settle_time.max():%b %Y}); ridge penalty {alpha}")
        P(f"     average miss, market as is:          {err_mkt.mean():5.2f} pts")
        P(f"     average miss, market + its avg bias: {err_bias.mean():5.2f} pts")
        P(f"     average miss, model:                 {err_model.mean():5.2f} pts   "
          f"(improvement {diffs.mean():+.2f}, 95% interval [{lo:+.2f}, {hi:+.2f}])")
        # what the model leans on most (fit on all films, for reading only)
        full = ridge_fit(d[cols].to_numpy(float), d[target].to_numpy(float), alpha)
        coefs = pd.Series(full[3], index=cols).sort_values(key=np.abs, ascending=False)
        P("     largest model weights (points per 1 s.d. of the feature): "
          + ", ".join(f"{k} {v:+.2f}" for k, v in coefs.head(6).items()))
        all_preds.append(test[["event_ticker", "movie", "settle_time", "when", "final_score",
                               f"mkt_mean_{w}", "pred_resid", "bias_resid", "resid_sd"]]
                         .rename(columns={f"mkt_mean_{w}": "mkt_mean"}))
    preds = pd.concat(all_preds)
    preds["model_score"] = preds.mkt_mean + preds.pred_resid
    preds.to_csv(M / "predictions.csv", index=False)

    # ------------------------------------------------------------ 3 & 4. strikes + backtest
    P("\n3. STRIKE PRICING ON TEST FILMS (Brier score, lower is better; strikes priced 5c-95c)")
    trades = []
    for w in ["7d", "thu", "fri"]:
        pw = preds[preds.when == w].set_index("event_ticker")
        s = sp[(sp.checkpoint == CHECKPOINT_NAMES[w]) & sp.event_ticker.isin(pw.index)].copy()
        rows = []
        for et, g in s.groupby("event_ticker"):
            S = survival_fn(g.strike.to_numpy(), g.price.to_numpy())
            shift_model = pw.loc[et, "pred_resid"]
            shift_bias = pw.loc[et, "bias_resid"]
            for _, r in g.iterrows():
                rows.append({"event_ticker": et, "strike": r.strike, "price": r.price,
                             "spread": r.spread, "outcome": r.outcome,
                             "p_model": float(S(r.strike - shift_model)),
                             "p_bias": float(S(r.strike - shift_bias))})
        x = pd.DataFrame(rows)
        mid = x[(x.price > 0.05) & (x.price < 0.95)]
        P(f"   {CHECKPOINT_NAMES[w]:<11} strikes {len(mid):>4}:  market {((mid.price - mid.outcome) ** 2).mean():.4f}"
          f"   market+bias {((mid.p_bias - mid.outcome) ** 2).mean():.4f}"
          f"   model {((mid.p_model - mid.outcome) ** 2).mean():.4f}")
        # backtest
        x["bid"] = (x.price - x.spread.fillna(0.02) / 2).clip(0.01, 0.99)
        x["ask"] = (x.price + x.spread.fillna(0.02) / 2).clip(0.01, 0.99)
        for strat in ["p_model", "p_bias"]:
            for edge in EDGES:
                yes = x[x[strat] - x.ask - fee(x.ask) > edge]
                no = x[(1 - x[strat]) - (1 - x.bid) - fee(1 - x.bid) > edge]
                for side, tt in [("YES", yes), ("NO", no)]:
                    for _, r in tt.iterrows():
                        cost = r.ask if side == "YES" else 1 - r.bid
                        win = r.outcome if side == "YES" else 1 - r.outcome
                        trades.append({"when": w, "strategy": strat, "edge": edge, "side": side,
                                       "event_ticker": r.event_ticker, "strike": r.strike,
                                       "cost": round(cost, 4), "fee": round(fee(cost), 4),
                                       "won": int(win), "pnl": round(win - cost - fee(cost), 4)})
    tr = pd.DataFrame(trades)
    tr.to_csv(M / "backtest_trades.csv", index=False)

    P("\n4. ROUGH BACKTEST ON TEST FILMS ($1 contracts, one per signal, after fees and the spread)")
    P("   per-film P&L interval comes from resampling films, since strikes on one film move together")
    rng = np.random.default_rng(1)
    for w in ["7d", "thu", "fri"]:
        for strat, label in [("p_model", "model"), ("p_bias", "market+bias")]:
            for edge in EDGES:
                t = tr[(tr.when == w) & (tr.strategy == strat) & (tr.edge == edge)] if len(tr) else tr
                if t.empty:
                    P(f"   {CHECKPOINT_NAMES[w]:<11} {label:<12} edge {edge:.2f}: no trades")
                    continue
                per_film = t.groupby("event_ticker").pnl.sum()
                boots = [rng.choice(per_film.values, len(per_film)).sum() for _ in range(4000)]
                lo, hi = np.percentile(boots, [2.5, 97.5])
                P(f"   {CHECKPOINT_NAMES[w]:<11} {label:<12} edge {edge:.2f}: {len(t):>4} trades on "
                  f"{len(per_film):>3} films, won {t.won.mean():.0%}, P&L ${t.pnl.sum():+7.2f} "
                  f"(${t.pnl.mean():+.3f}/trade; 95% [{lo:+.2f}, {hi:+.2f}])")

    # ------------------------------------------------------------ 5. lead to test live
    P("\n5. LEAD WORTH TESTING LIVE: films the market already expects to be weak, a week out")
    P("   (found by looking at all films, so the 'later films' half is not a clean test of it)")
    films["half"] = np.where(films.index < FIRST_TEST, "earlier films", "later films")
    rng = np.random.default_rng(2)
    for half in ["earlier films", "later films"]:
        h = films[films.half == half].dropna(subset=["err_7d"])
        weak, rest = h[h.mkt_mean_7d < 60].err_7d, h[h.mkt_mean_7d >= 60].err_7d
        sw = sp[(sp.checkpoint == "T-7d") & sp.event_ticker.isin(h[h.mkt_mean_7d < 60].event_ticker)
                & (sp.price > 0.10) & (sp.price < 0.90)].copy()
        sw["bid"] = (sw.price - sw.spread.fillna(0.02) / 2).clip(0.01, 0.99)
        cost = 1 - sw.bid
        sw["pnl"] = (1 - sw.outcome) - cost - fee(cost)
        pf = sw.groupby("event_ticker").pnl.sum()
        boots = [rng.choice(pf.values, len(pf)).sum() for _ in range(4000)]
        lo, hi = np.percentile(boots, [2.5, 97.5])
        P(f"   {half:<14} implied <60: n={len(weak):>3}, settled {weak.mean():+.1f} pts vs implied; "
          f"implied >=60: n={len(rest):>3}, {rest.mean():+.1f} pts")
        P(f"   {'':<14} buy NO on 10-90c strikes: {len(sw)} contracts, {len(pf)} films, "
          f"P&L ${sw.pnl.sum():+.2f} (${sw.pnl.mean():+.3f}/contract; 95% [{lo:+.2f}, {hi:+.2f}])")

    text = "\n".join(lines)
    (M / "summary.txt").write_text(text + "\n", encoding="utf-8")
    print(text)
    print(f"\nFiles are in {M}")


if __name__ == "__main__":
    main()
