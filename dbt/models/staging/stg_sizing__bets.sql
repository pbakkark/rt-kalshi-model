-- Bet-sizing purchases (scripts/sizing.py --log): one row per strike and side per
-- run. A row can cover several price levels of the order book: avg_price is what
-- it pays on average, limit_price the highest level used, cost includes the fee.
select
    run_utc || '|' || ticker || '|' || upper(side)  as sizing_bet_id,
    event_ticker || '|' || run_utc             as sizing_film_id,
    {{ to_ts('run_utc') }}                     as run_at,
    event_ticker,
    movie,
    ticker                                     as market_ticker,
    try_to_double(strike)                      as strike,
    upper(side)                                as side,
    try_to_number(contracts)                   as contracts,
    try_to_double(avg_price)                   as avg_price,
    try_to_double(limit_price)                 as limit_price,
    try_to_double(cost)                        as cost,
    try_to_double(p_win_model)                 as p_win_model,
    try_to_double(p_win_market)                as p_win_market,
    try_to_double(exp_profit)                  as exp_profit,
    {{ to_ts('book_utc') }}                    as book_at
from {{ source('raw', 'sizing_bets') }}
where ticker is not null and run_utc is not null
{{ latest('run_utc, ticker, upper(side)') }}
