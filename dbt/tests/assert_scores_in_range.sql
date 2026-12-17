-- Tomatometer readings and settled scores must be between 0 and 100.
{{ config(severity='error') }}
select 'final_score' as what, event_ticker, final_score as value
from {{ ref('stg_kalshi__events') }}
where final_score not between 0 and 100
union all
select 'rt reading', event_ticker, critics_exact_pct
from {{ ref('fct_rt_readings') }}
where critics_exact_pct not between 0 and 100
