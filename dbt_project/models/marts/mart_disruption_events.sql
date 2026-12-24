-- A disruption EVENT = an unbroken run of polls where a line's worst status was "disrupted".
-- An event ends when the line returns to non-disrupted OR when polling stops for longer than
-- max_gap_minutes (we will not pretend to know what happened in the gap).
-- duration_minutes counts observed minutes only, so it is a lower bound if the event ended
-- inside a gap.
with flagged as (
    select
        *,
        lag(status_class) over w as prev_class,
        lag(polled_at_utc) over w as prev_polled_at,
        max(polled_at_utc) over (partition by line_id) as line_last_poll
    from {{ ref('int_line_poll_intervals') }}
    window w as (partition by line_id order by polled_at_utc)
),
starts as (
    select
        *,
        case when status_class = 'disrupted'
              and (prev_class is distinct from 'disrupted'
                   or date_diff('millisecond', prev_polled_at, polled_at_utc) / 60000.0
                      > {{ var('max_gap_minutes') }})
             then 1 else 0 end as is_start
    from flagged
),
numbered as (
    select *, sum(is_start) over (partition by line_id order by polled_at_utc
                                  rows between unbounded preceding and current row) as event_seq
    from starts
),
events as (
    select
        line_id,
        any_value(line_name) as line_name,
        any_value(mode_name) as mode_name,
        event_seq,
        min(polled_at_utc)                                   as start_utc,
        max(polled_at_utc + to_seconds(cast(round(observed_minutes * 60) as bigint))) as end_utc,
        sum(observed_minutes)                                as duration_minutes,
        count(*)                                             as n_polls,
        max(disruption_level)                                as peak_disruption_level,
        arg_max(status_severity_description, disruption_level) as worst_status,
        arg_max(reason, disruption_level)                    as reason,
        bool_or(polled_at_utc = line_last_poll)              as is_ongoing
    from numbered
    where status_class = 'disrupted'
    group by line_id, event_seq
)
select
    md5(line_id || '|' || cast(start_utc as varchar)) as event_id,
    line_id,
    line_name,
    mode_name,
    start_utc,
    end_utc,
    {{ to_london('start_utc') }}                          as start_london,
    cast({{ to_london('start_utc') }} as date)            as start_local_date,
    extract('hour' from {{ to_london('start_utc') }})::int as start_local_hour,
    isodow({{ to_london('start_utc') }})::int             as start_day_of_week,
    duration_minutes,
    n_polls,
    peak_disruption_level,
    worst_status,
    reason,
    is_ongoing
from events
