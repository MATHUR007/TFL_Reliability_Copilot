-- Typical pattern: one row per line x weekday/weekend x London hour of day, across ALL days
-- observed. n_days tells you how much history stands behind each cell - treat small n_days
-- as anecdote, not pattern.
select
    line_id,
    line_name,
    mode_name,
    is_weekend,
    local_hour,
    count(distinct local_date)               as n_days,
    count(*) filter (where piece = 1)        as n_polls,
    sum(observed_minutes)                    as observed_minutes,
    coalesce(sum(observed_minutes) filter (where status_class <> 'closed'), 0) as open_minutes,
    coalesce(sum(observed_minutes) filter (where status_class = 'disrupted'), 0)
                                             as disrupted_minutes,
    100.0 * coalesce(sum(observed_minutes) filter (where status_class = 'disrupted'), 0)
        / nullif(sum(observed_minutes) filter (where status_class <> 'closed'), 0)
                                             as pct_disrupted
from {{ ref('int_line_hour_pieces') }}
group by all
