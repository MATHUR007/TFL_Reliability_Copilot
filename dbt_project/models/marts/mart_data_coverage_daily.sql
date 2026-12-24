-- How much of each London day (inside the observed span) we actually watched.
--   coverage_pct = covered_minutes / (covered_minutes + unobserved_minutes)
-- Observed minutes are split at midnight; gap minutes go to the day the gap STARTED.
-- failed_status_calls comes from the collector's own poll log (API errors it recorded).
with t as (
    select
        cast({{ to_london('bucket_start_utc') }} as date) as local_date,
        count(*) filter (where piece = 1) as n_status_polls,
        sum(int_poll_pieces.covered_minutes) as covered_minutes,
        sum(int_poll_pieces.unobserved_minutes) as unobserved_minutes,
        max(tl.gap_to_next_minutes) as longest_gap_minutes,
        min(tl.polled_at_utc)   as first_poll_utc,
        max(tl.polled_at_utc)   as last_poll_utc
    from {{ ref('int_poll_pieces') }}
    join {{ ref('int_poll_timeline') }} tl using (poll_id)
    group by 1
),
failed as (
    select cast({{ to_london('polled_at_utc') }} as date) as local_date,
           count(*) filter (where not ok and endpoint = 'status') as failed_status_calls,
           count(*) filter (where not ok and endpoint = 'arrivals') as failed_arrival_calls
    from {{ ref('stg_poll_log') }}
    group by 1
)
select
    t.local_date,
    dayname(t.local_date) as day_name,
    t.n_status_polls,
    t.covered_minutes,
    t.unobserved_minutes,
    100.0 * t.covered_minutes / nullif(t.covered_minutes + t.unobserved_minutes, 0) as coverage_pct,
    t.longest_gap_minutes,
    coalesce(f.failed_status_calls, 0)  as failed_status_calls,
    coalesce(f.failed_arrival_calls, 0) as failed_arrival_calls,
    t.first_poll_utc,
    t.last_poll_utc
from t
left join failed f using (local_date)
