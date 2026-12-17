-- Live Metacritic readings, taken right after each RT snapshot.
select
    event_ticker || '|' || fetched_utc         as snapshot_id,
    {{ to_ts('fetched_utc') }}                 as fetched_at,
    event_ticker,
    try_to_number(metascore)                   as metascore,
    try_to_number(mc_reviews)                  as mc_reviews,
    try_to_number(mc_positive)                 as mc_positive,
    try_to_number(mc_mixed)                    as mc_mixed,
    try_to_number(mc_negative)                 as mc_negative,
    error
from {{ source('raw', 'mc_snapshots') }}
where event_ticker is not null
{{ latest('event_ticker, fetched_utc') }}
