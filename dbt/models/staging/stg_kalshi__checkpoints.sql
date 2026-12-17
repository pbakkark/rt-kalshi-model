-- Market-implied score at fixed times before settlement (market_analysis.py).
select
    event_ticker || '|' || checkpoint          as checkpoint_id,
    event_ticker,
    checkpoint,
    try_to_double(hours_before)                as hours_before,
    try_to_double(implied_mean)                as implied_mean,
    try_to_double(implied_median)              as implied_median,
    try_to_double(implied_p10)                 as implied_p10,
    try_to_double(implied_p90)                 as implied_p90,
    try_to_double(median_spread)               as median_spread,
    try_to_double(volume_to_date)              as volume_to_date
from {{ source('raw', 'kalshi_checkpoints') }}
where event_ticker is not null
{{ latest('event_ticker, checkpoint') }}
