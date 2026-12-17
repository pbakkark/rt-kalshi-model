-- Kalshi order book per strike, recorded alongside each RT snapshot.
select
    ticker || '|' || fetched_utc               as book_id,
    {{ to_ts('fetched_utc') }}                 as fetched_at,
    event_ticker,
    ticker                                     as market_ticker,
    try_to_double(strike)                      as strike,
    try_to_double(yes_bid)                     as yes_bid,
    try_to_double(yes_ask)                     as yes_ask,
    try_to_double(yes_bid_size)                as yes_bid_size,
    try_to_double(yes_ask_size)                as yes_ask_size,
    try_to_double(yes_depth_5c)                as yes_depth_5c,
    try_to_double(no_depth_5c)                 as no_depth_5c,
    yes_levels,
    no_levels
from {{ source('raw', 'kalshi_orderbooks') }}
where ticker is not null
{{ latest('ticker, fetched_utc') }}
