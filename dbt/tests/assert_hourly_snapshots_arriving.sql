-- Warn if no live RT snapshot has arrived in the last 2 days while a film is
-- within a week of settling (the hourly job may be failing or blocked).
{{ config(severity='warn') }}
with open_soon as (
    select count(*) as n from {{ ref('dim_film') }}
    where status = 'open' and settle_time < dateadd('day', 7, current_timestamp())
),
latest as (
    select max(observed_at) as last_seen from {{ ref('fct_rt_readings') }} where source = 'live'
)
select * from open_soon, latest
where n > 0 and (last_seen is null or last_seen < dateadd('day', -2, current_timestamp()))
