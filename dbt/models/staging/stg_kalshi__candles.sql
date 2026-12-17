-- Hourly price candles per strike. Prices are dollars (0-1).
select
    market_ticker || '|' || end_period_ts      as candle_id,
    event_ticker,
    market_ticker,
    try_to_double(strike)                      as strike,
    {{ epoch_ts('end_period_ts') }}            as period_end,
    try_to_double(yes_bid_close)               as yes_bid,
    try_to_double(yes_ask_close)               as yes_ask,
    iff(try_to_double(yes_bid_close) is not null and try_to_double(yes_ask_close) >= try_to_double(yes_bid_close),
        (try_to_double(yes_bid_close) + try_to_double(yes_ask_close)) / 2, null) as mid,
    try_to_double(yes_ask_close) - try_to_double(yes_bid_close) as spread,
    try_to_double(price_close)                 as last_price,
    coalesce(try_to_double(volume), 0)         as volume,
    try_to_double(open_interest)               as open_interest
from {{ source('raw', 'kalshi_candles') }}
where market_ticker is not null and end_period_ts is not null
{{ latest('market_ticker, end_period_ts') }}
