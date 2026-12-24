-- One row per status poll (all lines share a poll) with its gap-aware coverage.
--   covered_minutes    = time this poll is allowed to speak for (<= max_gap_minutes)
--   unobserved_minutes = the rest of the gap until the next poll (we know nothing about it)
-- The final poll has no successor, so it covers 0 minutes (we never invent time).
with polls as (
    select distinct poll_id, polled_at_utc from {{ ref('stg_line_status') }}
),
timed as (
    select
        poll_id,
        polled_at_utc,
        lead(polled_at_utc) over (order by polled_at_utc) as next_polled_at_utc
    from polls
)
select
    poll_id,
    polled_at_utc,
    next_polled_at_utc,
    date_diff('millisecond', polled_at_utc, next_polled_at_utc) / 60000.0 as gap_to_next_minutes,
    case when next_polled_at_utc is null then 0.0
         else least(date_diff('millisecond', polled_at_utc, next_polled_at_utc) / 60000.0,
                    {{ var('max_gap_minutes') }}) end as covered_minutes,
    case when next_polled_at_utc is null then 0.0
         else greatest(date_diff('millisecond', polled_at_utc, next_polled_at_utc) / 60000.0
                       - {{ var('max_gap_minutes') }}, 0.0) end as unobserved_minutes
from timed
