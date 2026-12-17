-- Monday watchlist paper trades (one No contract per flagged strike) and how
-- they turned out once the film settled. Kalshi fee = 0.07 x P x (1 - P).
select
    p.*,
    e.status                                            as film_status,
    e.final_score,
    case when e.final_score is null then null
         when e.final_score <= p.strike then 1 else 0 end as won,
    case when e.final_score is null then null
         else iff(e.final_score <= p.strike, 1, 0) - p.no_cost - 0.07 * p.no_cost * (1 - p.no_cost)
    end                                                  as pnl
from {{ ref('stg_paper_trades') }} p
left join {{ ref('stg_kalshi__events') }} e on e.event_ticker = p.event_ticker
