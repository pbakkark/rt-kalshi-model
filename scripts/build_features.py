#!/usr/bin/env python3
"""
Combine Kalshi and Rotten Tomatoes data into one modeling table:
one row per settled film.

Run after kalshi_pull.py, market_analysis.py and rt_snapshot.py --backfill:
    python3 scripts/build_features.py

Writes data/model/films.csv. Needs pandas and numpy.

Only information available BEFORE settlement is used as a feature. The
Rotten Tomatoes numbers read during the backfill (today's score, review
counts) are from after settlement, so they are left out on purpose.

Column groups:
    target              final_score (what Kalshi settled on)
    mkt_*_<when>        market's implied score, 80% range, spread, volume at
                        14d, 7d, Thu, Fri, Sat, Sun before settlement
    err_<when>          settled score minus market's implied score (+ = market too low)
    g_*                 genre flags (Rotten Tomatoes genres)
    rating_*            MPAA rating
    timing              year, month, season, holiday weekend flags
    crowding            Kalshi films settling the same Monday / within a week
    film                sequel/franchise flags, early premiere, director and
                        lead-cast track record (earlier films in this dataset only)
"""

from pathlib import Path
import re
import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
K = ROOT / "data" / "kalshi"
RT = ROOT / "data" / "rt"
OUT = ROOT / "data" / "model"

CHECKPOINTS = {"T-14d": "14d", "T-7d": "7d", "Thu (T-4d)": "thu", "Fri (T-3d)": "fri",
               "Sat (T-2d)": "sat", "Sun (T-1d)": "sun"}
GENRES = ["Mystery & Thriller", "Comedy", "Drama", "Adventure", "Action", "Horror",
          "Fantasy", "Kids & Family", "Sci-Fi", "Animation", "Crime", "Romance",
          "Biography", "Holiday"]


def slug(s):
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def thanksgiving(year):
    d = pd.Timestamp(year=year, month=11, day=1)
    first_thu = d + pd.Timedelta(days=(3 - d.weekday()) % 7)
    return first_thu + pd.Timedelta(weeks=3)


def memorial_day(year):
    d = pd.Timestamp(year=year, month=5, day=31)
    return d - pd.Timedelta(days=d.weekday())


def labor_day(year):
    d = pd.Timestamp(year=year, month=9, day=1)
    return d + pd.Timedelta(days=(0 - d.weekday()) % 7)


def holiday_flags(release_fri):
    y = release_fri.year
    fri = release_fri.normalize()
    near = lambda day, before=3, after=3: (fri >= day - pd.Timedelta(days=before)) and (fri <= day + pd.Timedelta(days=after))
    return {
        "hol_thanksgiving": int(near(thanksgiving(y), 3, 2)),
        "hol_christmas": int((fri.month == 12 and fri.day >= 17) or (fri.month == 1 and fri.day <= 2)),
        "hol_memorial": int(near(memorial_day(y), 4, 1)),
        "hol_july4": int(fri.month in (6, 7) and abs((fri - pd.Timestamp(year=y, month=7, day=4)).days) <= 4),
        "hol_labor": int(near(labor_day(y), 4, 1)),
    }


def season(month):
    return {1: "jan_feb", 2: "jan_feb", 3: "spring", 4: "spring", 5: "summer", 6: "summer",
            7: "summer", 8: "summer", 9: "fall", 10: "fall", 11: "nov_dec", 12: "nov_dec"}[month]


def prior_record(df, col):
    """For each film, mean settled score of EARLIER films sharing any name in `col`."""
    seen, out = {}, {}
    # films settling the same Monday are scored together, so none sees another's result
    for _, group in df.sort_values("settle_time").groupby(df.settle_time.dt.normalize(), sort=True):
        for _, r in group.iterrows():
            names = [n for n in str(r[col] or "").split("|") if n and n != "nan"]
            prev = [s for n in names for s in seen.get(n, [])]
            out[r.event_ticker] = (np.mean(prev) if prev else np.nan, len(prev))
        for _, r in group.iterrows():
            for n in [n for n in str(r[col] or "").split("|") if n and n != "nan"]:
                seen.setdefault(n, []).append(r.final_score)
    return out


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    films = pd.read_csv(K / "training_films.csv")
    films["settle_time"] = pd.to_datetime(films["close_time"], utc=True)
    base = films[["event_ticker", "movie", "settle_time", "final_score", "total_volume",
                  "n_strikes"]].copy()

    # ---- market checkpoints (wide)
    cp = pd.read_csv(K / "analysis" / "checkpoints.csv")
    cp = cp[cp.checkpoint.isin(CHECKPOINTS)]
    cp["when"] = cp.checkpoint.map(CHECKPOINTS)
    wide = cp.pivot_table(index="event_ticker", columns="when",
                          values=["implied_mean", "implied_median", "implied_p10", "implied_p90",
                                  "median_spread", "volume_to_date", "strikes_quoted"])
    rename = {"implied_mean": "mkt_mean", "implied_median": "mkt_median", "implied_p10": "mkt_p10",
              "implied_p90": "mkt_p90", "median_spread": "mkt_spread",
              "volume_to_date": "mkt_volume", "strikes_quoted": "mkt_strikes"}
    wide.columns = [f"{rename[a]}_{b}" for a, b in wide.columns]
    df = base.merge(wide.reset_index(), on="event_ticker", how="left")
    for w in CHECKPOINTS.values():
        if f"mkt_mean_{w}" in df:
            df[f"err_{w}"] = df.final_score - df[f"mkt_mean_{w}"]
            df[f"mkt_width_{w}"] = df[f"mkt_p90_{w}"] - df[f"mkt_p10_{w}"]
    df["mkt_move_14d_7d"] = df["mkt_mean_7d"] - df["mkt_mean_14d"]

    # ---- market quality
    q = pd.read_csv(K / "analysis" / "quality.csv")
    df = df.merge(q[["event_ticker", "listed_days_before", "first_trade_days_before",
                     "share_volume_last_72h"]], on="event_ticker", how="left")
    df["log_total_volume"] = np.log10(df.total_volume.clip(lower=1))

    # ---- Rotten Tomatoes film details (pre-release facts only)
    rt = pd.read_csv(RT / "films.csv")
    rt = rt[["event_ticker", "rt_url", "release_date", "content_rating", "genres",
             "directors", "producers", "actors"]]
    df = df.merge(rt, on="event_ticker", how="left")
    for g in GENRES:
        df[f"g_{slug(g)}"] = df.genres.fillna("").str.split("|").apply(lambda xs: int(g in xs))
    df["n_genres"] = df.genres.fillna("").str.split("|").apply(lambda xs: len([x for x in xs if x]))
    for r in ["R", "PG-13", "PG"]:
        df[f"rating_{slug(r)}"] = (df.content_rating == r).astype(int)

    # ---- timing
    df["release_fri"] = (df.settle_time - pd.Timedelta(days=3)).dt.tz_localize(None).dt.normalize()
    df["year"] = df.release_fri.dt.year
    df["month"] = df.release_fri.dt.month
    df["season"] = df.month.map(season)
    for s in ["jan_feb", "spring", "summer", "fall", "nov_dec"]:
        df[f"season_{s}"] = (df.season == s).astype(int)
    hol = df.release_fri.apply(holiday_flags).apply(pd.Series)
    df = pd.concat([df, hol], axis=1)
    df["hol_any"] = hol.max(axis=1)

    # ---- early premiere: RT's release date well before the wide-release weekend
    rel = pd.to_datetime(df.release_date, errors="coerce")
    df["days_premiere_before_wide"] = (df.release_fri - rel).dt.days
    df["early_premiere"] = (df.days_premiere_before_wide > 10).astype(int)

    # ---- crowding (Kalshi-listed films, including open/void ones, settling nearby)
    allev = pd.read_csv(K / "events.csv")
    allev = allev[(allev.kind == "film") & allev.status.isin(["settled", "open"])]
    st = pd.to_datetime(allev.settle_time, utc=True).dt.normalize()
    day = df.settle_time.dt.normalize()
    df["crowd_same_monday"] = day.apply(lambda d: int((st == d).sum()) - 1)
    df["crowd_within_7d"] = day.apply(lambda d: int(((st - d).abs() <= pd.Timedelta(days=7)).sum()) - 1)

    # ---- title-based franchise flags
    t = df.movie.str.lower()
    df["is_sequel"] = t.str.contains(r"\b(?:2|3|4|5|ii|iii|part|chapter)\b|returns|reckoning|for good|fire and ash").astype(int)
    df["has_subtitle"] = df.movie.str.contains(r"[:–-]").astype(int)

    # ---- talent track record (earlier films in this dataset only, so no look-ahead)
    df["top_cast"] = df.actors.fillna("").str.split("|").apply(lambda xs: "|".join(xs[:3]))
    for col, name in [("directors", "director"), ("top_cast", "cast")]:
        rec = prior_record(df, col)
        df[f"{name}_prior_mean"] = df.event_ticker.map(lambda e: rec[e][0])
        df[f"{name}_prior_films"] = df.event_ticker.map(lambda e: rec[e][1])

    df = df.sort_values("settle_time").reset_index(drop=True)
    df.to_csv(OUT / "films.csv", index=False)

    print(f"Wrote {OUT / 'films.csv'}: {len(df)} films x {df.shape[1]} columns")
    print(f"  market at T-7d available for {df.mkt_mean_7d.notna().sum()} films, "
          f"Friday for {df.mkt_mean_fri.notna().sum()}")
    print(f"  genres for {df.genres.notna().sum()}, rating for {df.content_rating.notna().sum()}")
    print(f"  films with a director seen earlier: {(df.director_prior_films > 0).sum()}, "
          f"with lead cast seen earlier: {(df.cast_prior_films > 0).sum()}")
    print(f"  holiday-weekend releases: {int(df.hol_any.sum())}, early premieres: {int(df.early_premiere.sum())}, "
          f"sequel-titled: {int(df.is_sequel.sum())}")


if __name__ == "__main__":
    main()
