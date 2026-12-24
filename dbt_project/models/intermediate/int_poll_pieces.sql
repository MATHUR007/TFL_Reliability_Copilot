-- Split every poll's covered interval at UTC hour boundaries. UK offsets are whole hours,
-- so a UTC hour boundary is also a London hour/day boundary: piece 1 belongs to the hour the
-- poll started in, piece 2 (only if the interval crosses the boundary) to the next hour.
-- This makes hourly/daily minutes EXACT (an hour can never hold more than 60 observed minutes).
-- Unobserved (gap) minutes are attributed to piece 1.
with base as (
    select
        poll_id,
        polled_at_utc,
        covered_minutes,
        unobserved_minutes,
        polled_at_utc + to_microseconds(cast(round(covered_minutes * 60000000) as bigint))
            as interval_end,
        date_trunc('hour', polled_at_utc) + interval 1 hour as hour_end
    from {{ ref('int_poll_timeline') }}
)
select poll_id, 1 as piece, polled_at_utc as bucket_start_utc,
       date_diff('microsecond', polled_at_utc, least(interval_end, hour_end)) / 60000000.0
           as covered_minutes,
       unobserved_minutes
from base
union all
select poll_id, 2 as piece, hour_end as bucket_start_utc,
       date_diff('microsecond', hour_end, interval_end) / 60000000.0 as covered_minutes,
       0.0 as unobserved_minutes
from base
where interval_end > hour_end
