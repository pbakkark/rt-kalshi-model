-- Every Rotten Tomatoes reading we have, live (our hourly snapshots) and
-- past (Wayback Machine copies), on one timeline per film.
with live as (
    select event_ticker, fetched_at as observed_at, 'live' as source,
           critics_pct, critics_fresh, critics_rotten, critics_reviews, critics_exact_pct,
           critics_avg_rating, top_fresh, top_reviews
    from {{ ref('stg_rt__snapshots') }}
    where critics_reviews is not null
),
wayback as (
    select event_ticker, captured_at as observed_at, 'wayback' as source,
           critics_pct, critics_fresh, critics_rotten, critics_reviews, critics_exact_pct,
           critics_avg_rating, top_fresh, top_reviews
    from {{ ref('stg_wayback__rt_history') }}
),
both_sources as (
    select * from live
    union all
    select * from wayback
)
select
    r.event_ticker || '|' || r.source || '|' || to_varchar(r.observed_at, 'YYYYMMDDHH24MISS') as reading_id,
    r.*,
    datediff('minute', r.observed_at, e.settle_time) / 60.0 as hours_to_settle,
    e.final_score,
    e.final_score - round(r.critics_exact_pct)               as points_to_final
from both_sources r
left join {{ ref('stg_kalshi__events') }} e on e.event_ticker = r.event_ticker
