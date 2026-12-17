-- Every Kalshi trade with its film, strike and time to settlement.
select
    t.trade_id,
    m.event_ticker,
    t.market_ticker,
    coalesce(t.strike, m.strike)                           as strike,
    t.traded_at,
    datediff('minute', t.traded_at, e.settle_time) / 60.0  as hours_to_settle,
    t.contracts,
    t.yes_price,
    t.taker_side,
    t.is_block_trade,
    e.final_score
from {{ ref('stg_kalshi__trades') }} t
left join {{ ref('stg_kalshi__markets') }} m on m.market_ticker = t.market_ticker
left join {{ ref('stg_kalshi__events') }} e on e.event_ticker = m.event_ticker
