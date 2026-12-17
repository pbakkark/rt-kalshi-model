-- Order-book readings per strike, with time to settlement and the outcome.
select
    b.*,
    datediff('minute', b.fetched_at, e.settle_time) / 60.0 as hours_to_settle,
    e.final_score,
    iff(e.final_score is null, null, iff(e.final_score > b.strike, 1, 0)) as outcome
from {{ ref('stg_kalshi__orderbooks') }} b
left join {{ ref('stg_kalshi__events') }} e on e.event_ticker = b.event_ticker
