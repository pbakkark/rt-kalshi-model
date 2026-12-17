#!/usr/bin/env python3
"""
Does TMDB data explain where Kalshi's price ends up wrong? (backlog #4)

    python3 scripts/tmdb_analysis.py

Run after tmdb_pull.py, build_features.py and market_analysis.py.
Needs pandas and numpy.

1. Summary: what the TMDB data looks like for our films.
2. Does it carry information at all? Each feature against the final score.
3. Does the market already use it? Each feature against the market's miss
   (settled score minus the market's expected score) at T-7d and Friday.
4. Weak films only (market expects < 60 a week out): does anything tell
   apart the ones that fall further?
5. Walk-forward model: the first model's features with and without TMDB
   features. Each film is predicted only from films that settled before it.
6. Strike pricing and a rough backtest for the TMDB model.

Writes data/model/: tmdb_tests.csv, tmdb_predictions.csv, tmdb_summary.txt
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from first_model import (ALPHAS, ALPHA_TUNE_FROM, CHECKPOINT_NAMES, FIRST_TEST,  # noqa: E402
                         add_derived, feature_cols, fee, ridge_fit, survival_fn, walk_forward)

ROOT = Path(__file__).resolve().parent.parent
M = ROOT / "data" / "model"
K = ROOT / "data" / "kalshi"
T = ROOT / "data" / "tmdb"
MIN_GROUP = 10
EDGES = [0.03, 0.05, 0.10]
RNG = np.random.default_rng(11)

COMPANIES = {  # flag: substrings of TMDB production company names
    "co_disney": ["Walt Disney Pictures", "Walt Disney Animation"], "co_marvel": ["Marvel Studios"],
    "co_pixar": ["Pixar"], "co_dreamworks_anim": ["DreamWorks Animation"],
    "co_blumhouse": ["Blumhouse"], "co_a24": ["A24"], "co_neon": ["NEON"],
    "co_universal": ["Universal Pictures"], "co_warner": ["Warner Bros"], "co_columbia_sony": ["Columbia Pictures", "Sony Pictures"],
    "co_paramount": ["Paramount"], "co_lionsgate": ["Lionsgate"], "co_legendary": ["Legendary"],
    "co_searchlight": ["Searchlight"], "co_focus": ["Focus Features"], "co_amazon_mgm": ["Amazon MGM", "Metro-Goldwyn-Mayer"],
    "co_netflix": ["Netflix"], "co_apple": ["Apple Studios", "Apple Original"], "co_20th": ["20th Century"],
}
KEYWORDS = {  # flag: any of these TMDB keywords
    "kw_remake": ["remake"], "kw_live_action_remake": ["live action remake", "live action and animation"],
    "kw_based_on_novel": ["based on novel or book", "based on young adult novel"],
    "kw_based_on_comic": ["based on comic", "superhero", "based on graphic novel"],
    "kw_based_on_game": ["based on video game"], "kw_true_story": ["based on true story", "biography"],
    "kw_sequel": ["sequel"], "kw_reboot": ["reboot"], "kw_prequel": ["prequel"],
    "kw_musical": ["musical"], "kw_slasher": ["slasher"], "kw_supernatural": ["supernatural", "supernatural horror"],
    "kw_woman_director": ["woman director"], "kw_duringcreditsstinger": ["duringcreditsstinger", "aftercreditsstinger"],
}


def tmdb_features():
    tf = pd.read_csv(T / "films.csv")
    ids = pd.read_csv(T / "ids.csv")
    bad = ids[ids.check.fillna("").isin(["director differs", "not found"])].event_ticker
    tf = tf[~tf.event_ticker.isin(bad)].copy()
    x = pd.DataFrame({"event_ticker": tf.event_ticker})
    b = pd.to_numeric(tf.budget, errors="coerce")
    x["t_has_budget"] = (b > 1e5).astype(int)
    x["t_log_budget"] = np.where(b > 1e5, np.log10(b.where(b > 1e5)), np.nan)
    x["t_runtime"] = pd.to_numeric(tf.runtime, errors="coerce").where(lambda r: r > 40)
    x["t_foreign_language"] = (tf.original_language.fillna("en") != "en").astype(int)
    x["t_non_us_production"] = (~tf.countries.fillna("US").str.contains("US")).astype(int)
    x["t_franchise"] = tf.collection.notna().astype(int)
    x["t_installment"] = pd.to_numeric(tf.collection_prior_films, errors="coerce").fillna(0)
    x["t_franchise_prior_vote"] = pd.to_numeric(tf.get("collection_prior_vote_mean"), errors="coerce")
    days = pd.to_numeric(tf.days_first_release_before_wide, errors="coerce")
    x["t_days_out_before_wide"] = days.clip(lower=0)
    x["t_out_30d_before_wide"] = (days > 30).astype(int)
    x["t_us_limited_first"] = (tf.us_limited.notna() & (pd.to_datetime(tf.us_limited, errors="coerce")
                                                        < pd.to_datetime(tf.wide_release, errors="coerce"))).astype(int)
    for who in ("director", "writer", "cast"):
        x[f"t_{who}_prior_vote"] = pd.to_numeric(tf[f"{who}_prior_vote_mean"], errors="coerce")
        x[f"t_{who}_prior_last3"] = pd.to_numeric(tf[f"{who}_prior_last3_mean"], errors="coerce")
        x[f"t_{who}_prior_rated"] = pd.to_numeric(tf[f"{who}_prior_rated"], errors="coerce").fillna(0)
    x["t_director_debut"] = (pd.to_numeric(tf.director_prior_films, errors="coerce").fillna(0) == 0).astype(int)
    comp = tf.companies.fillna("")
    for k, subs in COMPANIES.items():
        x[k] = comp.apply(lambda c: int(any(s.lower() in c.lower() for s in subs)))
    kws = tf.keywords.fillna("").str.lower().str.split("|")
    for k, words in KEYWORDS.items():
        x[k] = kws.apply(lambda ws: int(any(w in ws for w in words)))
    return x, tf


def corr_ci(x, y):
    ok = x.notna() & y.notna()
    x, y = x[ok], y[ok]
    if len(x) < 15 or x.std() == 0:
        return None
    r = np.corrcoef(x, y)[0, 1]
    z = np.arctanh(np.clip(r, -0.999, 0.999))
    se = 1 / np.sqrt(len(x) - 3)
    return len(x), r, np.tanh(z - 1.96 * se), np.tanh(z + 1.96 * se), z / se


def group_ci(flag, y):
    ok = y.notna()
    a, b = y[ok & (flag == 1)], y[ok & (flag == 0)]
    if len(a) < MIN_GROUP or len(b) < MIN_GROUP:
        return None
    diff = a.mean() - b.mean()
    se = np.sqrt(a.var() / len(a) + b.var() / len(b))
    return len(a), diff, diff - 1.96 * se, diff + 1.96 * se, diff / se


def test_all(d, feats, target):
    rows = []
    for c in feats:
        v = d[c]
        binary = set(v.dropna().unique()) <= {0, 1}
        res = group_ci(v, d[target]) if binary else corr_ci(v, d[target])
        if res:
            n, eff, lo, hi, z = res
            rows.append({"target": target, "feature": c, "kind": "group" if binary else "correlation",
                         "n": n, "effect": eff, "ci_low": lo, "ci_high": hi, "z": z})
    return pd.DataFrame(rows)


def show(P, df, top=8, label=""):
    if df.empty:
        P("     (nothing testable)")
        return
    df = df.reindex(df.z.abs().sort_values(ascending=False).index)
    P(f"     {len(df)} features tested{label}; about {max(1, round(len(df) * 0.05))} would clear |z|>2 by chance alone")
    for _, r in df.head(top).iterrows():
        unit = "pts vs the rest" if r.kind == "group" else "correlation"
        P(f"     {r.feature:<26} n={int(r.n):>3}  {r.effect:+6.2f} {unit:<15} "
          f"[{r.ci_low:+.2f}, {r.ci_high:+.2f}]  z={r.z:+.1f}")


def model_inputs(d, feats):
    """Ridge needs no gaps: centre continuous features, fill gaps with 0, add has_ flags."""
    out = []
    for c in feats:
        v = d[c]
        if set(v.dropna().unique()) <= {0, 1}:
            d[c] = v.fillna(0)
            out.append(c)
            continue
        if v.isna().any():
            d[f"{c}_has"] = v.notna().astype(int)
            out.append(f"{c}_has")
        d[c] = (v - v.median()).fillna(0)
        out.append(c)
    return out


def main():
    lines = []

    def P(s=""):
        print(s)
        lines.append(s)

    films = pd.read_csv(M / "films.csv")
    films["settle_time"] = pd.to_datetime(films["settle_time"], utc=True)
    films = films.sort_values("settle_time").reset_index(drop=True)
    tx, tf = tmdb_features()
    films = films.merge(tx, on="event_ticker", how="left")
    have = films.t_franchise.notna()
    flags = [c for c in tx.columns if c.startswith(("co_", "kw_"))]
    flags = [c for c in flags if films.loc[have, c].sum() >= MIN_GROUP]
    cont = [c for c in tx.columns if c.startswith("t_")]
    feats = cont + flags

    # ------------------------------------------------------------------ 1
    P("TMDB FEATURES vs THE KALSHI PRICE (backlog #4)")
    P("=" * 76)
    f = films[have]
    P(f"1. SUMMARY: {have.sum()} of {len(films)} settled Kalshi films have TMDB data")
    P(f"   budget known {f.t_has_budget.mean():.0%} (median ${10 ** f.t_log_budget.median() / 1e6:.0f}M); "
      f"median runtime {f.t_runtime.median():.0f} min; not in English {f.t_foreign_language.mean():.0%}")
    P(f"   part of a franchise {f.t_franchise.mean():.0%}; out somewhere 30+ days before US wide release "
      f"{f.t_out_30d_before_wide.mean():.0%}; US limited release first {f.t_us_limited_first.mean():.0%}")
    P(f"   track record (earlier films with {50}+ TMDB votes): director {f.t_director_prior_vote.notna().mean():.0%}, "
      f"writers {f.t_writer_prior_vote.notna().mean():.0%}, top cast {f.t_cast_prior_vote.notna().mean():.0%}; "
      f"first-time director {f.t_director_debut.mean():.0%}")
    P("   studio flags with 10+ films: " + ", ".join(f"{c[3:]} {int(f[c].sum())}" for c in flags if c.startswith("co_")))
    P("   keyword flags with 10+ films: " + ", ".join(f"{c[3:]} {int(f[c].sum())}" for c in flags if c.startswith("kw_")))

    # ------------------------------------------------------------------ 2-4
    tests = []
    P("\n2. DOES TMDB DATA CARRY INFORMATION? Feature vs the final RT score")
    t2 = test_all(f, feats, "final_score")
    show(P, t2)
    tests.append(t2)
    for w in ("7d", "fri"):
        P(f"\n3. DOES THE MARKET ALREADY PRICE IT? Feature vs the market's miss at {CHECKPOINT_NAMES[w]}")
        P("   (miss = settled minus the market's expected score; + = market too low)")
        t3 = test_all(f, feats, f"err_{w}")
        show(P, t3)
        tests.append(t3.assign(target=f"err_{w}"))
    P("\n4. WEAK FILMS ONLY (market expects < 60 at T-7d): which ones fall further?")
    weak = f[f.mkt_mean_7d < 60]
    P(f"   {len(weak)} films; average miss {weak.err_7d.mean():+.1f} pts")
    t4 = test_all(weak, feats, "err_7d")
    show(P, t4, top=6)
    tests.append(t4.assign(target="err_7d_weak"))
    pd.concat(tests).round(4).to_csv(M / "tmdb_tests.csv", index=False)

    # ------------------------------------------------------------------ 5
    P("\n5. WALK-FORWARD MODEL: first model's features, without vs with TMDB")
    sp = pd.read_csv(K / "analysis" / "strike_probs.csv")
    all_preds = []
    for w in ("7d", "thu", "fri"):
        d = add_derived(films, w).dropna(subset=[f"err_{w}", f"mkt_mean_{w}"]).reset_index(drop=True)
        base = feature_cols(d)
        d[base] = d[base].fillna(0)
        tcols = model_inputs(d, feats)
        target = f"err_{w}"
        res = {}
        for name, cols in (("without", base), ("with", base + tcols)):
            best = None
            for a in ALPHAS:
                pr = walk_forward(d, cols, target, a, ALPHA_TUNE_FROM, FIRST_TEST)
                mae = np.mean([abs(d.loc[i, target] - p[0]) for i, p in pr.items()])
                if best is None or mae < best[1]:
                    best = (a, mae)
            pr = walk_forward(d, cols, target, best[0], FIRST_TEST)
            res[name] = (best[0], pr, cols)
        idx = sorted(set(res["without"][1]) & set(res["with"][1]))
        y = d.loc[idx, target].to_numpy()
        e_mkt = np.abs(y)
        e_wo = np.abs(y - np.array([res["without"][1][i][0] for i in idx]))
        e_w = np.abs(y - np.array([res["with"][1][i][0] for i in idx]))
        diff = e_wo - e_w
        boots = [RNG.choice(diff, len(diff)).mean() for _ in range(4000)]
        lo, hi = np.percentile(boots, [2.5, 97.5])
        diff_m = e_mkt - e_w
        boots_m = [RNG.choice(diff_m, len(diff_m)).mean() for _ in range(4000)]
        lo_m, hi_m = np.percentile(boots_m, [2.5, 97.5])
        P(f"\n   {CHECKPOINT_NAMES[w]}: {len(idx)} test films; penalty {res['without'][0]} without / {res['with'][0]} with")
        P(f"     average miss, market as is:          {e_mkt.mean():5.2f} pts")
        P(f"     average miss, model without TMDB:    {e_wo.mean():5.2f} pts")
        P(f"     average miss, model with TMDB:       {e_w.mean():5.2f} pts")
        P(f"     TMDB's contribution: {diff.mean():+.2f} pts (95% [{lo:+.2f}, {hi:+.2f}]); "
          f"with-TMDB model vs market: {diff_m.mean():+.2f} (95% [{lo_m:+.2f}, {hi_m:+.2f}])")
        cols = res["with"][2]
        full = ridge_fit(d[cols].to_numpy(float), d[target].to_numpy(float), res["with"][0])
        coefs = pd.Series(full[3], index=cols)
        tc = coefs[[c for c in cols if c in tcols]].sort_values(key=np.abs, ascending=False)
        P("     biggest TMDB weights (pts per 1 s.d.): " + ", ".join(f"{k} {v:+.2f}" for k, v in tc.head(5).items()))
        pw = d.loc[idx, ["event_ticker", "movie", "settle_time", "final_score", f"mkt_mean_{w}"]].rename(
            columns={f"mkt_mean_{w}": "mkt_mean"})
        pw["when"] = w
        pw["pred_with_tmdb"] = [res["with"][1][i][0] for i in idx]
        pw["pred_without"] = [res["without"][1][i][0] for i in idx]
        all_preds.append(pw)
    preds = pd.concat(all_preds)
    preds.to_csv(M / "tmdb_predictions.csv", index=False)

    # ------------------------------------------------------------------ 6
    P("\n6. STRIKES AND A ROUGH BACKTEST (test films; $1 contracts; spread and Kalshi fee)")
    for w in ("7d", "thu", "fri"):
        pw = preds[preds.when == w].set_index("event_ticker")
        s = sp[(sp.checkpoint == CHECKPOINT_NAMES[w]) & sp.event_ticker.isin(pw.index)]
        rows = []
        for et, g in s.groupby("event_ticker"):
            S = survival_fn(g.strike.to_numpy(), g.price.to_numpy())
            for _, r in g.iterrows():
                rows.append({"event_ticker": et, "price": r.price, "spread": r.spread, "outcome": r.outcome,
                             "p_with": float(S(r.strike - pw.loc[et, "pred_with_tmdb"])),
                             "p_without": float(S(r.strike - pw.loc[et, "pred_without"]))})
        x = pd.DataFrame(rows)
        mid = x[(x.price > 0.05) & (x.price < 0.95)]
        P(f"   {CHECKPOINT_NAMES[w]:<11} Brier on {len(mid)} strikes: market {((mid.price - mid.outcome) ** 2).mean():.4f}, "
          f"without TMDB {((mid.p_without - mid.outcome) ** 2).mean():.4f}, "
          f"with TMDB {((mid.p_with - mid.outcome) ** 2).mean():.4f}")
        x["bid"] = (x.price - x.spread.fillna(0.02) / 2).clip(0.01, 0.99)
        x["ask"] = (x.price + x.spread.fillna(0.02) / 2).clip(0.01, 0.99)
        for edge in EDGES:
            yes = x[x.p_with - x.ask - fee(x.ask) > edge]
            no = x[(1 - x.p_with) - (1 - x.bid) - fee(1 - x.bid) > edge]
            pnl = pd.concat([yes.outcome - yes.ask - fee(yes.ask),
                             (1 - no.outcome) - (1 - no.bid) - fee(1 - no.bid)])
            if pnl.empty:
                P(f"     edge {edge:.2f}: no trades")
                continue
            film = x.loc[pnl.index, "event_ticker"]
            per = pnl.groupby(film).sum()
            boots = [RNG.choice(per.values, len(per)).sum() for _ in range(4000)]
            lo, hi = np.percentile(boots, [2.5, 97.5])
            P(f"     edge {edge:.2f}: {len(pnl):>4} trades on {film.nunique():>3} films, won {(pnl > 0).mean():.0%}, "
              f"P&L ${pnl.sum():+7.2f} (${pnl.mean():+.3f}/trade; 95% [{lo:+.2f}, {hi:+.2f}])")

    (M / "tmdb_summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nFiles are in {M}")


if __name__ == "__main__":
    main()
