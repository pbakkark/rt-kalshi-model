-- Live Metacritic readings with time to settlement.
select
    m.*,
    datediff('minute', m.fetched_at, e.settle_time) / 60.0 as hours_to_settle,
    e.final_score
from {{ ref('stg_mc__snapshots') }} m
left join {{ ref('stg_kalshi__events') }} e on e.event_ticker = m.event_ticker
