-- One row per strike contract ("Above X").
select
    ticker                                     as market_ticker,
    event_ticker,
    status,
    result,
    strike_type,
    try_to_double(coalesce(floor_strike, cap_strike)) as strike,
    {{ to_ts('open_time') }}                   as open_time,
    {{ to_ts('close_time') }}                  as close_time,
    try_to_double(expiration_value)            as expiration_value,
    try_to_double(volume_fp)                   as volume,
    _loaded_at
from {{ source('raw', 'kalshi_markets') }}
where ticker is not null
{{ latest('ticker') }}
