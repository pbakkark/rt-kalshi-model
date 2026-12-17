-- One row per film: latest Metacritic reading.
select
    event_ticker,
    mc_url,
    mc_imdb_id,
    try_to_number(metascore)                   as metascore,
    try_to_number(mc_reviews)                  as mc_reviews,
    try_to_number(mc_positive)                 as mc_positive,
    try_to_number(mc_mixed)                    as mc_mixed,
    try_to_number(mc_negative)                 as mc_negative,
    {{ to_ts('fetched_utc') }}                 as fetched_at
from {{ source('raw', 'mc_films') }}
where event_ticker is not null
{{ latest('event_ticker') }}
