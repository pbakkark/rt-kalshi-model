-- Monday watchlist paper trades (one No contract per flagged strike) and how
-- they turned out once the film settled. Kalshi taker fee = 0.07 x P x (1 - P),
-- rounded up to $0.0001 (fee schedule effective July 7, 2026).
select
    p.*,
    e.status                                            as film_status,
    e.final_score,
    case when e.final_score is null then null
         when e.final_score <= p.strike then 1 else 0 end as won,
    case when e.final_score is null then null
         else iff(e.final_score <= p.strike, 1, 0) - p.no_cost
              - ceil(round(0.07 * p.no_cost * (1 - p.no_cost) * 10000, 6)) / 10000
    end                                                  as pnl
from {{ ref('stg_paper_trades') }} p
left join {{ ref('stg_kalshi__events') }} e on e.event_ticker = p.event_ticker
