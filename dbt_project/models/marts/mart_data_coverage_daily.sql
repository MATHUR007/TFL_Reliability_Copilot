-- How much of each London day we actually watched.
--
-- One row for EVERY London day from the first poll to the latest one, including days with no
-- polls at all (0%). For each day:
--   window             = the day, cut to start at the first poll ever and end at the latest
--                        (so the first and the newest day are not blamed for time outside the
--                        collection). A normal day is 1440 minutes; clock changes give 1380/1500.
--   covered_minutes    = time the polls are allowed to speak for (<= max_gap_minutes each)
--   unobserved_minutes = the rest of the window
--   coverage_pct       = covered_minutes / window
-- failed_status_calls comes from the collector's own poll log (API errors it recorded).
with polls as (
    select * from {{ ref('int_poll_timeline') }}
),
span as (
    select min(polled_at_utc) as start_utc, max(polled_at_utc) as end_utc from polls
),
days as (
    select cast(unnest(generate_series(
               cast(cast({{ to_london('start_utc') }} as date) as timestamp),
               cast(cast({{ to_london('end_utc') }} as date) as timestamp),
               interval 1 day)) as date) as local_date
    from span
),
windows as (
    select
        d.local_date,
        greatest({{ london_to_utc('cast(d.local_date as timestamp)') }}, s.start_utc)
            as window_start_utc,
        least({{ london_to_utc('cast(d.local_date as timestamp) + interval 1 day') }}, s.end_utc)
            as window_end_utc
    from days d
    cross join span s
),
covered as (  -- pieces are split at every hour boundary, so none straddles midnight
    select cast({{ to_london('bucket_start_utc') }} as date) as local_date,
           sum(covered_minutes) as covered_minutes
    from {{ ref('int_poll_pieces') }}
    group by 1
),
per_day as (
    select cast({{ to_london('polled_at_utc') }} as date) as local_date,
           count(*) as n_status_polls,
           min(polled_at_utc) as first_poll_utc,
           max(polled_at_utc) as last_poll_utc
    from polls
    group by 1
),
longest as (  -- the longest wait between two polls that touches the day, wherever it began
    select w.local_date, max(p.gap_to_next_minutes) as longest_gap_minutes
    from windows w
    join polls p
      on p.polled_at_utc < w.window_end_utc and p.next_polled_at_utc > w.window_start_utc
    group by 1
),
failed as (
    select cast({{ to_london('polled_at_utc') }} as date) as local_date,
           count(*) filter (where not ok and endpoint = 'status') as failed_status_calls,
           count(*) filter (where not ok and endpoint = 'arrivals') as failed_arrival_calls
    from {{ ref('stg_poll_log') }}
    group by 1
),
joined as (
    select
        w.local_date,
        date_diff('microsecond', w.window_start_utc, w.window_end_utc) / 60000000.0
            as window_minutes,
        coalesce(c.covered_minutes, 0.0) as covered_minutes
    from windows w
    left join covered c using (local_date)
)
select
    j.local_date,
    dayname(j.local_date) as day_name,
    coalesce(d.n_status_polls, 0) as n_status_polls,
    j.covered_minutes,
    greatest(j.window_minutes - j.covered_minutes, 0.0) as unobserved_minutes,
    100.0 * least(j.covered_minutes / nullif(j.window_minutes, 0), 1.0) as coverage_pct,
    l.longest_gap_minutes,
    coalesce(f.failed_status_calls, 0)  as failed_status_calls,
    coalesce(f.failed_arrival_calls, 0) as failed_arrival_calls,
    d.first_poll_utc,
    d.last_poll_utc
from joined j
left join per_day d using (local_date)
left join longest l using (local_date)
left join failed f using (local_date)
