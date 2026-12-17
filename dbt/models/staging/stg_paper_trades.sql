-- Paper trades logged by the Monday watchlist (buy No on flagged strikes).
select
    ticker || '|' || left(checked_utc, 10)     as paper_trade_id,
    {{ to_ts('checked_utc') }}                 as checked_at,
    event_ticker,
    movie,
    ticker                                     as market_ticker,
    try_to_double(strike)                      as strike,
    try_to_double(yes_bid)                     as yes_bid,
    try_to_double(yes_ask)                     as yes_ask,
    try_to_double(no_cost)                     as no_cost,
    try_to_double(fee)                         as fee,
    try_to_double(p_no_market)                 as p_no_market,
    try_to_double(p_no_if_history)             as p_no_if_history,
    try_to_double(expected_at_check)           as expected_at_check
from {{ source('raw', 'paper_trades') }}
where ticker is not null
{{ latest("ticker, left(checked_utc, 10)") }}
