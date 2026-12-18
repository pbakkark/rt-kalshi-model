-- Bet-sizing runs (scripts/sizing.py --log): one row per film per run, including
-- films it chose not to bet on and why. The whole log is re-uploaded every
-- Monday, so keep one copy of each row.
select
    event_ticker || '|' || run_utc             as sizing_film_id,
    {{ to_ts('run_utc') }}                     as run_at,
    event_ticker,
    movie,
    {{ to_ts('close_time') }}                  as close_time,
    try_to_double(hours_left)                  as hours_left,
    try_to_double(market_mean)                 as market_mean,
    try_to_number(weak) = 1                    as weak,
    try_to_double(shift)                       as shift_used,
    try_to_double(shift_sd)                    as shift_sd,
    try_to_number(n_history)                   as n_history,
    try_to_double(model_mean)                  as model_mean,
    try_to_double(budget)                      as budget,
    try_to_double(kelly)                       as kelly_fraction,
    try_to_double(spend)                       as spend,
    try_to_double(exp_profit)                  as exp_profit,
    try_to_double(p_loss)                      as p_loss,
    try_to_double(worst_case)                  as worst_case,
    decision,
    nullif(reason, '')                         as reason,
    {{ to_ts('book_utc') }}                    as book_at,
    code_version                               -- git commit the decision ran on
from {{ source('raw', 'sizing_films') }}
where event_ticker is not null and run_utc is not null
{{ latest('event_ticker, run_utc') }}
