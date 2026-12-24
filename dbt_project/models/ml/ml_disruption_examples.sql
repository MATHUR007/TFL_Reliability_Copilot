-- Training table for the disruption-ONSET model. One row per (line, poll) where the line is
-- open and NOT currently disrupted. Question being asked:
--     "Will this line become disrupted within the next 60 minutes?"
--
-- LEAKAGE RULES (enforced here, re-checked in Python):
--   * features only look at the current row and the PAST (RANGE ... PRECEDING)
--   * the label only looks at the FUTURE (RANGE ... FOLLOWING)
--   * label is NULL (row unusable) unless the next 60 minutes were genuinely observed,
--     so collection gaps never turn into fake "no disruption" labels
with base as (
    select
        line_id, mode_name, polled_at_utc, local_hour, day_of_week, is_weekend,
        status_class, is_disrupted, observed_minutes
    from {{ ref('int_line_poll_intervals') }}
),
windows as (
    select
        *,
        avg(is_disrupted::int) over (partition by line_id order by polled_at_utc
            range between interval 60 minute preceding and current row)   as disrupted_share_60m,
        avg(is_disrupted::int) over (partition by line_id order by polled_at_utc
            range between interval 360 minute preceding and current row)  as disrupted_share_6h,
        avg(is_disrupted::int) over (partition by line_id order by polled_at_utc
            range between interval 1440 minute preceding and current row) as disrupted_share_24h,
        max(is_disrupted::int) over (partition by line_id order by polled_at_utc
            range between interval 1 second following and interval 60 minute following)
                                                                          as disrupted_next_60m,
        sum(observed_minutes) over (partition by line_id order by polled_at_utc
            range between interval 1 second following and interval 60 minute following)
                                                                          as observed_next_60m
    from base
)
select
    line_id,
    mode_name,
    polled_at_utc,
    local_hour,
    day_of_week,
    is_weekend,
    status_class,
    disrupted_share_60m,
    disrupted_share_6h,
    disrupted_share_24h,
    case when observed_next_60m >= 50 then disrupted_next_60m end as label_onset_next_60m
from windows
where status_class in ('good', 'info')
