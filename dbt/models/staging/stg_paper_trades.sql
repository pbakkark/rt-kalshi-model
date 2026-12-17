-- Paper trades logged by the Monday watchlist (buy No on flagged strikes).
-- One row per rule per strike: rule v1 = weak + late/unannounced reviews,
-- rule v2 = every weak film. Rows logged before v2 existed have no rule: v1.
select
    coalesce(rule, 'v1') || '|' || ticker || '|' || left(checked_utc, 10)  as paper_trade_id,
    coalesce(rule, 'v1')                       as rule_version,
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
{{ latest("coalesce(rule, 'v1'), ticker, left(checked_utc, 10)") }}
