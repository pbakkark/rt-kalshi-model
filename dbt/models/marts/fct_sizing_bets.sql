-- Each bet-sizing purchase and how it turned out once the film settled.
-- Every contract pays $1 if its side wins: YES when the final score is above the
-- strike, NO when it is at or below it (a score equal to the strike loses for YES).
with scored as (
    select
        b.*,
        e.status                                       as film_status,
        e.final_score,
        case when e.final_score is null then null
             when b.side = 'YES' then iff(e.final_score > b.strike, 1, 0)
             else iff(e.final_score <= b.strike, 1, 0)
        end                                            as won
    from {{ ref('stg_sizing__bets') }} b
    left join {{ ref('stg_kalshi__events') }} e on e.event_ticker = b.event_ticker
)
select
    *,
    contracts * won - cost                             as pnl
from scored
