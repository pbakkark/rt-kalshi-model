-- Bet sizing, one row per film per run: what the model expected (spend, expected
-- profit, chance of losing) next to what happened. Films it didn't bet on show a
-- P&L of 0 once settled, with the reason it gave. Compare exp_profit with pnl to
-- judge the model; count by film, since strikes on one film win or lose together.
with bets as (
    select
        sizing_film_id,
        count(*)                                       as purchases,
        sum(contracts)                                 as contracts,
        sum(pnl)                                       as pnl
    from {{ ref('fct_sizing_bets') }}
    group by sizing_film_id
)
select
    f.*,
    e.status                                           as film_status,
    e.final_score,
    coalesce(b.purchases, 0)                           as purchases,
    coalesce(b.contracts, 0)                           as contracts,
    case when e.final_score is null then null
         else coalesce(b.pnl, 0) end                   as pnl,
    case when e.final_score is null or f.spend = 0 then null
         else coalesce(b.pnl, 0) / f.spend end         as return_on_spend
from {{ ref('stg_sizing__films') }} f
left join bets b on b.sizing_film_id = f.sizing_film_id
left join {{ ref('stg_kalshi__events') }} e on e.event_ticker = f.event_ticker
