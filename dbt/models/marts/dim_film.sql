-- One row per Kalshi film market: when it settles, how it settled, and what
-- RT, Metacritic and TMDB say about the film.
with events as (
    select * from {{ ref('stg_kalshi__events') }}
    where kind = 'film' and status in ('settled', 'open')
),
candles as (
    select event_ticker, min(period_end) as first_price_at, max(period_end) as last_price_at,
           count(*) as candle_rows
    from {{ ref('stg_kalshi__candles') }}
    group by 1
)
select
    e.event_ticker,
    e.movie,
    e.status,
    e.settle_time,
    e.final_score,
    e.score_lower_bound,
    e.score_upper_bound,
    e.n_strikes,
    e.total_volume,
    c.first_price_at,
    c.last_price_at,
    coalesce(c.candle_rows, 0) > 0                         as has_price_history,
    e.status = 'settled' and e.final_score is not null
        and coalesce(c.candle_rows, 0) > 0                 as usable_for_training,
    rt.rt_url,
    rt.rt_title,
    rt.rt_release_date,
    rt.content_rating,
    rt.genres,
    rt.directors,
    rt.critics_pct                                         as rt_critics_pct_latest,
    rt.critics_reviews                                     as rt_reviews_latest,
    rt.critics_avg_rating                                  as rt_avg_rating_latest,
    mc.metascore,
    mc.mc_reviews,
    mc.mc_positive,
    mc.mc_mixed,
    mc.mc_negative,
    t.tmdb_id,
    t.budget,
    t.runtime,
    t.collection,
    t.collection_prior_films,
    t.days_first_release_before_wide,
    t.director_prior_vote_mean,
    t.cast_prior_vote_mean,
    em.review_embargo_et,
    em.status                                              as embargo_status
from events e
left join candles c on c.event_ticker = e.event_ticker
left join {{ ref('stg_rt__films') }} rt on rt.event_ticker = e.event_ticker
left join {{ ref('stg_mc__films') }} mc on mc.event_ticker = e.event_ticker
left join {{ ref('stg_tmdb__films') }} t on t.event_ticker = e.event_ticker
left join {{ ref('stg_embargoes') }} em on em.event_ticker = e.event_ticker
