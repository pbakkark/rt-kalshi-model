-- Every hourly Kalshi price for every strike, with how that strike settled.
-- outcome = 1 if the final score ended up above the strike.
select
    c.candle_id,
    c.event_ticker,
    c.market_ticker,
    c.strike,
    c.period_end,
    datediff('minute', c.period_end, e.settle_time) / 60.0  as hours_to_settle,
    c.yes_bid,
    c.yes_ask,
    c.mid,
    c.spread,
    c.last_price,
    c.volume,
    c.open_interest,
    e.final_score,
    iff(e.final_score is null, null, iff(e.final_score > c.strike, 1, 0)) as outcome
from {{ ref('stg_kalshi__candles') }} c
join {{ ref('stg_kalshi__events') }} e on e.event_ticker = c.event_ticker
