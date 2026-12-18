-- Fail (so the daily run turns red and GitHub emails you) if no live RT snapshot
-- has arrived in the last 6 hours while a film is within a week of settling: the
-- hourly job is failing, blocked, or not being started. Nothing depends on this
-- test, so the tables still build.
{{ config(severity='error') }}
with open_soon as (
    select count(*) as n from {{ ref('dim_film') }}
    where status = 'open' and settle_time < dateadd('day', 7, current_timestamp())
),
latest as (
    select max(observed_at) as last_seen from {{ ref('fct_rt_readings') }} where source = 'live'
)
select * from open_soon, latest
where n > 0 and (last_seen is null or last_seen < dateadd('hour', -6, current_timestamp()))
