-- Paper trades logged by the Monday watchlist (buy No on flagged strikes).
-- One row per rule per strike: rule A = weak + late/unannounced reviews,
-- rule B = every weak film. Rows logged before rule B existed have no rule: A.
select
    coalesce(rule, 'A') || '|' || ticker || '|' || left(checked_utc, 10)  as paper_trade_id,
    coalesce(rule, 'A')                       as rule_version,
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
    try_to_double(expected_at_check)           as expected_at_check,
    -- order book taken just before the decision: contracts on offer at the No price
    {{ to_ts('book_utc') }}                    as book_at,
    try_to_double(book_yes_bid)                as book_yes_bid,
    try_to_double(book_bid_size)               as book_bid_size,
    try_to_double(book_bid_depth_5c)           as book_bid_depth_5c,
    code_version                               -- git commit the decision ran on
from {{ source('raw', 'paper_trades') }}
where ticker is not null
{{ latest("coalesce(rule, 'A'), ticker, left(checked_utc, 10)") }}
