-- Live Rotten Tomatoes readings (hourly during release week).
select
    event_ticker || '|' || fetched_utc         as snapshot_id,
    {{ to_ts('fetched_utc') }}                 as fetched_at,
    event_ticker,
    rt_url,
    try_to_double(critics_pct)                 as critics_pct,
    try_to_number(critics_fresh)               as critics_fresh,
    try_to_number(critics_rotten)              as critics_rotten,
    try_to_number(critics_reviews)             as critics_reviews,
    try_to_double(critics_exact_pct)           as critics_exact_pct,
    try_to_double(critics_avg_rating)          as critics_avg_rating,
    try_to_number(top_fresh)                   as top_fresh,
    try_to_number(top_reviews)                 as top_reviews,
    try_to_double(audience_pct)                as audience_pct,
    try_to_number(http_status)                 as http_status,
    error
from {{ source('raw', 'rt_snapshots') }}
where event_ticker is not null
{{ latest('event_ticker, fetched_utc') }}
