-- One row per Kalshi film listing (event): latest known status and result.
select
    event_ticker,
    series_ticker,
    movie,
    kind,
    status,
    {{ to_ts('open_time') }}                   as open_time,
    {{ to_ts('close_time') }}                  as close_time,
    {{ to_ts('settle_time') }}                 as settle_time,
    try_to_number(final_score)                 as final_score,
    try_to_number(score_lower_bound)           as score_lower_bound,
    try_to_number(score_upper_bound)           as score_upper_bound,
    try_to_number(n_strikes)                   as n_strikes,
    try_to_double(total_volume)                as total_volume,
    _loaded_at
from {{ source('raw', 'kalshi_events') }}
where event_ticker is not null
{{ latest('event_ticker') }}
