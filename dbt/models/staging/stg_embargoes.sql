-- Review embargo log (kept by hand in data/embargo/embargoes.csv).
select
    event_ticker,
    movie,
    try_to_date(wide_release)                  as wide_release,
    review_embargo_et,
    status,
    watch_note,
    notes,
    source_url,
    try_to_date(checked_on)                    as checked_on
from {{ source('raw', 'embargoes') }}
where event_ticker is not null
{{ latest('event_ticker') }}
