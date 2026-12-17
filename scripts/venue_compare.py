#!/usr/bin/env python3
"""
Compare Kalshi and Polymarket on the same films (backlog #3).

    python3 scripts/venue_compare.py

Run after kalshi_pull.py and polymarket_pull.py. Needs pandas and numpy.

Only films where both venues read Rotten Tomatoes on the same morning are
compared. Polymarket's "at least X" is matched to Kalshi's "Above X-1".
Older Polymarket events used brackets ("<60", "60-69", ..., "90+"); those are
turned into "at least X" odds by adding up the brackets at or above X.

Questions answered (in summary.txt):
  1. How far apart were the two venues' prices?
  2. Which venue was closer to the final score?
  3. When they disagreed, which one moved toward the other?
  4. Would buying on Kalshi whenever Polymarket disagreed have made money?
  5. Were there gaps big enough to buy on one venue and sell on the other?

Polymarket's price history has no bid/ask, only a price (roughly the middle).
So anything that buys on Polymarket assumes a spread, shown in the output.

Writes data/polymarket/analysis/:
    pairs.csv          film x checkpoint x strike: both prices and the outcome
    film_checkpoints.csv  film x checkpoint: both venues' expected score
    hourly_pairs.csv   the same strike pairs every hour of the final 7 days
    follow_trades.csv  every simulated Kalshi trade from section 4
    summary.txt        the headline numbers (also printed)
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from market_analysis import implied_stats, load_film, snapshot  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
K = ROOT / "data" / "kalshi"
PM = ROOT / "data" / "polymarket"
OUT = PM / "analysis"

CHECKPOINTS = [("T-7d", 168), ("Thu", 96), ("Fri", 72), ("Sat", 48),
               ("Sun", 24), ("Mon 6am", 4)]
PM_MAX_AGE_H = 12        # ignore a Polymarket price older than this
K_MAX_AGE_H = 24         # same for Kalshi
EDGES = [0.0, 0.03, 0.05, 0.10]
PM_HALF_SPREADS = [0.01, 0.02, 0.03]
RNG = np.random.default_rng(7)


def kfee(p):
    return 0.07 * p * (1 - p)


def ci_txt(lo, hi, fmt="+.2f"):
    if np.isnan(lo):
        return "(too few films)"
    return f"({lo:{fmt}} to {hi:{fmt}})"


def boot_ci(values, stat=np.mean, n=4000):
    v = np.asarray(values, float)
    v = v[~np.isnan(v)]
    if len(v) < 3:
        return np.nan, np.nan
    b = [stat(RNG.choice(v, len(v))) for _ in range(n)]
    return np.percentile(b, 2.5), np.percentile(b, 97.5)


# --------------------------------------------------------------------------
# Polymarket
# --------------------------------------------------------------------------

def load_pm_film(ket, mk, resolve_ts):
    p = PM / "prices" / f"{ket}.csv"
    if not p.exists():
        return None
    d = pd.read_csv(p)
    if d.empty:
        return None
    d = d[d.pm_market_id.isin(mk.pm_market_id)]
    d = d[d.timestamp < resolve_ts - 60]                     # drop the settlement point
    d["obs_end"] = d.timestamp + d.resolution_seconds.clip(lower=0).fillna(0)
    series = {}
    for (mid, b), g in d.sort_values("obs_end").groupby(["pm_market_id", "bucket"]):
        series.setdefault(mid, {})[int(b)] = (g.obs_end.to_numpy(), g.price.to_numpy(float))
    return series


def pm_price(ser, t):
    """Latest price whose observation window closed by t; prefer 30-minute data."""
    best = None
    for b in sorted(ser):                        # 1800 before 10800
        ends, prices = ser[b]
        i = np.searchsorted(ends, t, side="right") - 1
        if i >= 0 and (best is None or ends[i] > best[1]):
            best = (prices[i], ends[i], b)
    if best is None or t - best[1] > PM_MAX_AGE_H * 3600:
        return None
    return best


def pm_ladder(series, mk, t):
    """Kalshi-equivalent ladder: {strike k: P(score > k)} from all of a film's events.
    Also returns {k: is_single_market} (False for summed brackets) and
    {k: age in hours of the oldest Polymarket price used}."""
    out, single, age = {}, {}, {}
    for ev, g in mk.groupby("pm_event_id"):
        prices, ages = {}, {}
        for _, m in g.iterrows():
            ser = series.get(m.pm_market_id)
            got = pm_price(ser, t) if ser else None
            prices[m.pm_market_id] = got[0] if got else None
            ages[m.pm_market_id] = (t - got[1]) / 3600 if got else None
        if g.layout.iloc[0] == "brackets":
            if any(v is None for v in prices.values()):
                continue                          # need every bracket to add them up
            lows = []
            for _, m in g.iterrows():
                lo = 0 if m.kind == "lt" else int(m.lo) + (1 if m.kind == "gt" else 0)
                lows.append((lo, prices[m.pm_market_id]))
            total = sum(p for _, p in lows)
            if not 0.7 <= total <= 1.3:
                continue
            for L in sorted({lo for lo, _ in lows if lo > 0}):
                k = L - 1
                out.setdefault(k, []).append(sum(p for lo, p in lows if lo >= L) / total)
                single.setdefault(k, []).append(any(m.kind == "ge" and int(m.lo) == L
                                                    for _, m in g.iterrows()))
                age.setdefault(k, []).append(max(ages.values()))
        else:
            for _, m in g.iterrows():
                p = prices[m.pm_market_id]
                if p is None or m.kind not in ("ge", "gt", "lt"):
                    continue
                k = int(m.kalshi_equiv_strike)
                out.setdefault(k, []).append(1 - p if m.kind == "lt" else p)
                single.setdefault(k, []).append(m.kind in ("ge", "gt"))
                age.setdefault(k, []).append(ages[m.pm_market_id])
    return ({k: float(np.mean(v)) for k, v in out.items()},
            {k: all(v) for k, v in single.items()},
            {k: float(max(v)) for k, v in age.items()})


# --------------------------------------------------------------------------
# Kalshi
# --------------------------------------------------------------------------

def k_ladder(fc, t):
    snap = snapshot(fc, t)
    if snap is None:
        return None
    s = snap.dropna(subset=["mid"])
    s = s[s.stale_s <= K_MAX_AGE_H * 3600]
    if s.empty:
        return None
    s = s.groupby("strike", as_index=False).agg(mid=("mid", "mean"), spread=("spread", "mean"))
    s["bid"] = (s.mid - s.spread / 2).clip(0, 1)
    s["ask"] = (s.mid + s.spread / 2).clip(0, 1)
    return s.set_index("strike")


def expected(ladder):
    if len(ladder) < 2:
        return np.nan
    ks = np.array(sorted(ladder), float)
    return implied_stats(ks, [ladder[k] for k in ks])["implied_mean"]


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def main():
    OUT.mkdir(parents=True, exist_ok=True)
    lines = []

    def P(s=""):
        print(s)
        lines.append(s)

    films = pd.read_csv(K / "training_films.csv")
    if "usable" in films:
        films = films[films.usable.astype(str).str.lower().isin(["true", "1", "1.0"])]
    kmk = pd.read_csv(K / "markets.csv")
    strikes_by_ticker = dict(zip(kmk.ticker, kmk.floor_strike))
    ev = pd.read_csv(PM / "events.csv")
    mk = pd.read_csv(PM / "markets.csv")
    ev = ev[(ev.event_type == "critics") & ev.same_settle.astype(str).eq("True")
            & ev.kalshi_event.isin(films.event_ticker)]
    mk = mk[mk.pm_event_id.isin(ev.pm_event_id) & mk.kind.notna()].copy()
    mk["layout"] = mk.pm_event_id.map(dict(zip(ev.pm_event_id, ev.layout)))
    other = pd.read_csv(PM / "events.csv")
    n_diff = other[(other.event_type == "critics") & other.kalshi_event.notna()
                   & ~other.same_settle.astype(str).eq("True")].kalshi_event.nunique()

    pair_rows, film_rows, hourly_rows, check_rows = [], [], [], []
    for _, f in films[films.event_ticker.isin(ev.kalshi_event)].iterrows():
        et, final = f.event_ticker, float(f.final_score)
        close = int(pd.Timestamp(f.close_time).timestamp())
        fmk = mk[mk.kalshi_event == et]
        series = load_pm_film(et, fmk, close)
        fc, _ = load_film(et, strikes_by_ticker)
        if not series or not fc:
            continue
        has_fine = any(1800 in s for s in series.values())
        layout = "brackets" if (fmk.layout == "brackets").all() else \
            "cumulative" if (fmk.layout == "cumulative").all() else "mixed"
        # settlement agreement check
        for _, m in fmk[fmk.kind.isin(["ge", "gt"]) & fmk.final_yes.notna()].iterrows():
            check_rows.append(int(m.final_yes) == int(final > m.kalshi_equiv_strike))

        def compare(t, label, hours):
            pl, single, age = pm_ladder(series, fmk, t)
            kl = k_ladder(fc, t)
            if not pl or kl is None:
                return
            km = dict(zip(kl.index, kl.mid))
            common = [k for k in pl if k in km]
            fr = {"event_ticker": et, "movie": f.movie, "checkpoint": label, "hours_before": hours,
                  "final_score": final, "layout": layout, "pm_30min": has_fine,
                  "k_mean": expected(km), "pm_mean": expected(pl),
                  "k_mean_common": expected({k: km[k] for k in common}),
                  "pm_mean_common": expected({k: pl[k] for k in common}),
                  "k_strikes": len(km), "pm_strikes": len(pl), "common_strikes": len(common)}
            rows = []
            for k, p in pl.items():
                if k not in kl.index:
                    continue
                r = kl.loc[k]
                rows.append({"event_ticker": et, "movie": f.movie, "checkpoint": label,
                             "hours_before": hours, "strike": k, "pm": round(p, 4),
                             "k_mid": r.mid, "k_bid": r.bid, "k_ask": r.ask,
                             "gap": round(p - r.mid, 4), "pm_single_market": single[k],
                             "pm_age_h": round(age[k], 2),
                             "outcome": int(final > k), "layout": layout, "pm_30min": has_fine})
            return fr, rows

        for label, h in CHECKPOINTS:
            got = compare(close - h * 3600, label, h)
            if got:
                film_rows.append(got[0])
                pair_rows += got[1]
        for h in range(168, 0, -1):
            got = compare(close - h * 3600, f"T-{h}h", h)
            if got:
                hourly_rows += got[1]

    pairs, fcp, hourly = pd.DataFrame(pair_rows), pd.DataFrame(film_rows), pd.DataFrame(hourly_rows)
    pairs.to_csv(OUT / "pairs.csv", index=False)
    fcp.to_csv(OUT / "film_checkpoints.csv", index=False)
    hourly.to_csv(OUT / "hourly_pairs.csv", index=False)

    P("KALSHI vs POLYMARKET (backlog #3)")
    P("=" * 72)
    n_f = fcp.event_ticker.nunique() if len(fcp) else 0
    P(f"Films compared: {n_f} (both venues read RT the same morning). "
      f"{n_diff} more films matched but Polymarket settled on a different day, so left out.")
    if not n_f:
        P("Nothing to compare - check that polymarket_pull.py downloaded prices.")
        (OUT / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return
    lay = fcp.drop_duplicates("event_ticker")
    P(f"  Polymarket layout: {(lay.layout == 'cumulative').sum()} 'at least X' ladders, "
      f"{(lay.layout == 'brackets').sum()} bracket sets, {(lay.layout == 'mixed').sum()} both")
    P(f"  Polymarket 30-minute prices for {lay.pm_30min.sum()} films; the rest have 3-hour prices")
    if check_rows:
        P(f"  Settlement check: Polymarket's resolution matches Kalshi's final score on "
          f"{np.mean(check_rows):.0%} of {len(check_rows)} 'at least X' markets")

    # ---------------------------------------------------------------- 1
    P("\n1. HOW FAR APART (same strike, Polymarket price minus Kalshi mid, in cents)")
    P(f"   {'checkpoint':<10}{'films':>6}{'pairs':>7}{'median |gap|':>14}{'>=5c apart':>12}"
      f"{'>=10c apart':>13}{'avg gap':>9}")
    for label, _ in CHECKPOINTS:
        x = pairs[(pairs.checkpoint == label) & pairs.k_mid.between(0.03, 0.97)]
        if x.empty:
            continue
        g = x.gap.abs() * 100
        P(f"   {label:<10}{x.event_ticker.nunique():>6}{len(x):>7}{g.median():>13.1f}c"
          f"{(g >= 5).mean():>11.0%}{(g >= 10).mean():>12.0%}{x.gap.mean() * 100:>+8.1f}c")
    P("   (pairs where Kalshi was 3-97c; 'avg gap' > 0 means Polymarket priced Yes higher)")

    # ---------------------------------------------------------------- 2
    P("\n2. WHO WAS CLOSER")
    P("   a) Expected score vs the final score (average miss, points). Both venues are read on")
    P("      the same strikes only, so neither gains from having a denser ladder.")
    P(f"   {'checkpoint':<10}{'films':>6}{'Kalshi':>8}{'Polymkt':>9}{'avg of both':>13}"
      f"{'Poly minus Kalshi (95% CI)':>30}")
    for label, _ in CHECKPOINTS:
        x = fcp[(fcp.checkpoint == label) & (fcp.common_strikes >= 3)].dropna(
            subset=["k_mean_common", "pm_mean_common"])
        if len(x) < 5:
            continue
        ek = (x.k_mean_common - x.final_score).abs()
        ep = (x.pm_mean_common - x.final_score).abs()
        eb = ((x.k_mean_common + x.pm_mean_common) / 2 - x.final_score).abs()
        lo, hi = boot_ci(ep.values - ek.values)
        P(f"   {label:<10}{len(x):>6}{ek.mean():>8.2f}{ep.mean():>9.2f}{eb.mean():>13.2f}"
          f"{(ep - ek).mean():>+12.2f}  {ci_txt(lo, hi)}")
    P("   b) Strike-by-strike accuracy (Brier score: lower is better; same strikes only)")
    P(f"   {'checkpoint':<10}{'pairs':>7}{'Kalshi':>9}{'Polymkt':>9}{'avg of both':>13}"
      f"{'Poly minus Kalshi (95% CI, by film)':>38}")
    for label, _ in CHECKPOINTS:
        x = pairs[pairs.checkpoint == label]
        if len(x) < 10:
            continue
        bk = (x.k_mid - x.outcome) ** 2
        bp = (x.pm - x.outcome) ** 2
        bb = ((x.k_mid + x.pm) / 2 - x.outcome) ** 2
        per = (bp - bk).groupby(x.event_ticker).mean()
        lo, hi = boot_ci(per.values)
        P(f"   {label:<10}{len(x):>7}{bk.mean():>9.4f}{bp.mean():>9.4f}{bb.mean():>13.4f}"
          f"{(bp - bk).mean():>+14.4f}  {ci_txt(lo, hi, '+.4f')}")
    P("   c) When they disagreed by 5c or more, whose side did the outcome land on?")
    for label, _ in CHECKPOINTS:
        x = pairs[(pairs.checkpoint == label) & (pairs.gap.abs() >= 0.05)]
        if len(x) < 10:
            continue
        pm_right = ((x.gap > 0) & (x.outcome == 1)) | ((x.gap < 0) & (x.outcome == 0))
        P(f"   {label:<10} {len(x):>4} disagreements on {x.event_ticker.nunique():>3} films: "
          f"outcome on Polymarket's side {pm_right.mean():.0%}")

    # ---------------------------------------------------------------- 3
    P("\n3. WHEN THEY DISAGREED, WHO MOVED? (gap of 5c+, final 7 days; next 6 hours)")
    if len(hourly):
        h = hourly.sort_values(["event_ticker", "strike", "hours_before"], ascending=[True, True, False])
        h["k_next"] = h.groupby(["event_ticker", "strike"]).k_mid.shift(-6)
        h["pm_next"] = h.groupby(["event_ticker", "strike"]).pm.shift(-6)
        h["h_next"] = h.groupby(["event_ticker", "strike"]).hours_before.shift(-6)
        x = h[(h.gap.abs() >= 0.05) & (h.h_next == h.hours_before - 6) & h.k_mid.between(0.03, 0.97)]
        if len(x):
            sgn = np.sign(x.gap)
            k_toward = ((x.k_next - x.k_mid) * sgn).mean() * 100
            p_toward = -((x.pm_next - x.pm) * sgn).mean() * 100
            gap_left = ((x.pm_next - x.k_next) * sgn).mean() * 100
            P(f"   {len(x)} film-strike-hours on {x.event_ticker.nunique()} films; average gap "
              f"{x.gap.abs().mean() * 100:.1f}c")
            P(f"   Kalshi moved {k_toward:+.1f}c toward Polymarket, Polymarket moved {p_toward:+.1f}c "
              f"toward Kalshi; gap after 6h: {gap_left:.1f}c")
            h["age_next"] = h.groupby(["event_ticker", "strike"]).pm_age_h.shift(-6)
            fine = h.loc[x.index]
            fine = fine[(fine.pm_age_h <= 1) & (fine.age_next <= 1)]
            if len(fine) >= 20:
                sg = np.sign(fine.gap)
                P(f"   Fresh Polymarket prices only (under 1h old, {fine.event_ticker.nunique()} films, "
                  f"{len(fine)} hours): Kalshi {((fine.k_next - fine.k_mid) * sg).mean() * 100:+.1f}c, "
                  f"Polymarket {-((fine.pm_next - fine.pm) * sg).mean() * 100:+.1f}c")

    # ---------------------------------------------------------------- 4
    P("\n4. FOLLOW POLYMARKET ON KALSHI ($1 contracts, Kalshi ask/bid and fee, held to settlement)")
    P("   Buy Kalshi Yes when Polymarket's price beats Kalshi's ask + fee by the edge; buy No")
    P("   when Polymarket's No beats Kalshi's No cost + fee by the edge.")
    trades = []
    for label, _ in CHECKPOINTS:
        x = pairs[pairs.checkpoint == label]
        for edge in EDGES:
            yes = x[x.pm - x.k_ask - kfee(x.k_ask) > edge]
            no = x[(1 - x.pm) - (1 - x.k_bid) - kfee(1 - x.k_bid) > edge]
            for side, sub in (("yes", yes), ("no", no)):
                for _, r in sub.iterrows():
                    cost = r.k_ask if side == "yes" else 1 - r.k_bid
                    win = r.outcome if side == "yes" else 1 - r.outcome
                    trades.append({"checkpoint": label, "edge": edge, "event_ticker": r.event_ticker,
                                   "movie": r.movie, "strike": r.strike, "side": side, "pm": r.pm,
                                   "cost": round(cost, 4), "fee": round(kfee(cost), 4), "won": int(win),
                                   "pnl": round(win - cost - kfee(cost), 4)})
    tr = pd.DataFrame(trades)
    tr.to_csv(OUT / "follow_trades.csv", index=False)
    P(f"   {'checkpoint':<10}{'edge':>6}{'trades':>8}{'films':>7}{'won':>6}{'P&L':>9}"
      f"{'per trade':>11}{'95% CI (by film)':>22}")
    for label, _ in CHECKPOINTS:
        for edge in EDGES:
            x = tr[(tr.checkpoint == label) & (tr.edge == edge)] if len(tr) else tr
            if len(x) < 5:
                continue
            per = x.groupby("event_ticker").pnl.sum()
            lo, hi = boot_ci(per.values, stat=np.sum)
            P(f"   {label:<10}{edge * 100:>5.0f}c{len(x):>8}{x.event_ticker.nunique():>7}"
              f"{x.won.mean():>6.0%}{x.pnl.sum():>+9.2f}{x.pnl.mean():>+11.3f}"
              f"   {ci_txt(lo, hi)}")

    # ---------------------------------------------------------------- 5
    P("\n5. BUY ON ONE VENUE, SELL ON THE OTHER (single Polymarket 'at least X' markets only)")
    P("   Locked-in profit per $1 pair = 1 - Polymarket cost - Kalshi cost - Kalshi fee,")
    P("   with an assumed Polymarket half-spread (no bid/ask history there). Final 7 days, hourly.")
    if len(hourly):
        x = hourly[hourly.pm_single_market.astype(bool) & (hourly.pm_age_h <= 1)].copy()
        P(f"   Only hours with a Polymarket price under 1 hour old ({x.event_ticker.nunique()} films).")
        for hs in PM_HALF_SPREADS:
            a = 1 - (x.pm + hs) - (1 - x.k_bid) - kfee(1 - x.k_bid)       # PM Yes + Kalshi No
            b = 1 - (1 - x.pm + hs) - x.k_ask - kfee(x.k_ask)             # Kalshi Yes + PM No
            x["arb"] = np.maximum(a, b)
            hit = x[x.arb > 0]
            first = hit.sort_values("hours_before", ascending=False).drop_duplicates(["event_ticker", "strike"])
            P(f"   Polymarket spread +/-{hs * 100:.0f}c: {len(hit)} of {len(x)} strike-hours "
              f"({len(hit) / max(len(x), 1):.1%}) on {hit.event_ticker.nunique()} films; "
              f"median {hit.arb.median() * 100 if len(hit) else 0:.1f}c, "
              f"best {hit.arb.max() * 100 if len(hit) else 0:.1f}c")
            if hs == PM_HALF_SPREADS[1] and len(first):
                top = first.sort_values("arb", ascending=False).head(8)
                for _, r in top.iterrows():
                    P(f"      {r.movie[:28]:<28} Above {int(r.strike):<3} {int(r.hours_before):>4}h before: "
                      f"Poly {r.pm * 100:4.1f}c  Kalshi {r.k_bid * 100:4.1f}/{r.k_ask * 100:4.1f}c  "
                      f"-> {r.arb * 100:4.1f}c")
    P("   Polymarket volumes are much smaller; a price there may not have been available in size.")

    # ---------------------------------------------------------------- 6
    P("\n6. THE OTHER DIRECTION: FOLLOW KALSHI ON POLYMARKET (paper only, $1 contracts)")
    P("   Buy Polymarket Yes at its price + half-spread when Kalshi's mid is higher by the edge,")
    P("   or Polymarket No when Kalshi's mid is lower. No Polymarket fee assumed. Polymarket's")
    P("   history has no bid/ask, so these fills are assumptions, not quotes.")
    P(f"   {'prices':<7}{'spread':>7}{'edge':>6}{'trades':>8}{'films':>7}{'won':>6}{'P&L':>9}"
      f"{'per trade':>11}{'95% CI (by film)':>22}")
    for name, d0 in (("all", pairs), ("<1h old", pairs[pairs.pm_age_h <= 1])):
        for hs in PM_HALF_SPREADS:
            for edge in (0.05, 0.10):
                buy_yes = d0.k_mid - (d0.pm + hs) > edge
                buy_no = ~buy_yes & ((1 - d0.k_mid) - (1 - d0.pm + hs) > edge)
                pnl = pd.concat([d0[buy_yes].outcome - (d0[buy_yes].pm + hs),
                                 (1 - d0[buy_no].outcome) - (1 - d0[buy_no].pm + hs)])
                if len(pnl) < 5:
                    continue
                films_ = d0.loc[pnl.index, "event_ticker"]
                per = pnl.groupby(films_).sum()
                lo, hi = boot_ci(per.values, stat=np.sum)
                P(f"   {name:<7}{hs * 100:>6.0f}c{edge * 100:>5.0f}c{len(pnl):>8}{films_.nunique():>7}"
                  f"{(pnl > 0).mean():>6.0%}{pnl.sum():>+9.2f}{pnl.mean():>+11.3f}   {ci_txt(lo, hi)}")
    P("   These prices are from Polymarket's international exchange, which is closed to US users;")
    P("   Polymarket US is a separate exchange with its own order book.")

    (OUT / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\nFiles are in {OUT}")


if __name__ == "__main__":
    main()
