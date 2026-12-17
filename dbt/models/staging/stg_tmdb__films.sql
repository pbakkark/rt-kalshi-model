-- One row per film: pre-release facts from TMDB.
select
    event_ticker,
    try_to_number(tmdb_id)                     as tmdb_id,
    original_language,
    nullif(try_to_double(budget), 0)           as budget,
    try_to_number(runtime)                     as runtime,
    genres_tmdb,
    collection,
    try_to_number(collection_prior_films)      as collection_prior_films,
    try_to_date(first_release_any)             as first_release_any,
    try_to_number(days_first_release_before_wide) as days_first_release_before_wide,
    us_certification,
    companies,
    try_to_double(director_prior_vote_mean)    as director_prior_vote_mean,
    try_to_double(cast_prior_vote_mean)        as cast_prior_vote_mean
from {{ source('raw', 'tmdb_films') }}
where event_ticker is not null
{{ latest('event_ticker') }}
