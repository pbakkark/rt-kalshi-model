-- Every Kalshi trade. taker_side 'yes' = someone bought Yes.
select
    trade_id,
    ticker                                     as market_ticker,
    try_to_double(strike)                      as strike,
    {{ to_ts('created_time') }}                as traded_at,
    try_to_double("COUNT")                     as contracts,
    try_to_double(yes_price)                   as yes_price,
    taker_side,
    try_to_boolean(is_block_trade)             as is_block_trade
from {{ source('raw', 'kalshi_trades') }}
where trade_id is not null
{{ latest('trade_id') }}
