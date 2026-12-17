-- Past RT readings from saved copies in the Wayback Machine.
select
    event_ticker || '|' || wayback_ts          as reading_id,
    event_ticker,
    try_to_timestamp_tz(wayback_ts || ' +0000', 'YYYYMMDDHH24MISS TZHTZM') as captured_at,
    try_to_double(critics_pct)                 as critics_pct,
    try_to_number(critics_fresh)               as critics_fresh,
    try_to_number(critics_rotten)              as critics_rotten,
    try_to_number(critics_reviews)             as critics_reviews,
    try_to_double(critics_exact_pct)           as critics_exact_pct,
    try_to_double(critics_avg_rating)          as critics_avg_rating,
    try_to_number(top_fresh)                   as top_fresh,
    try_to_number(top_reviews)                 as top_reviews
from {{ source('raw', 'wayback_rt_history') }}
where event_ticker is not null and critics_reviews is not null
{{ latest('event_ticker, wayback_ts') }}
