-- One row per film: its RT page and details, from the latest reading.
select
    event_ticker,
    rt_url,
    rt_title,
    try_to_date(left(release_date, 10))        as rt_release_date,
    content_rating,
    genres,
    directors,
    actors,
    try_to_double(critics_pct)                 as critics_pct,
    try_to_number(critics_reviews)             as critics_reviews,
    try_to_double(critics_avg_rating)          as critics_avg_rating,
    {{ to_ts('fetched_utc') }}                 as fetched_at
from {{ source('raw', 'rt_films') }}
where event_ticker is not null
{{ latest('event_ticker') }}
