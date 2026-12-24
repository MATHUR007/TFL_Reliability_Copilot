-- Grain: one row per line x London local date x London local hour.
-- All minute columns are OBSERVED minutes (gap-aware). Percentages are 0-100.
--   open_minutes   = observed minutes when the line was not "Service Closed"
--   pct_disrupted  = disrupted_minutes / open_minutes     (closed hours never count)
--   pct_good       = good_minutes / open_minutes          (good + informational statuses)
-- To aggregate further, SUM the minute columns and divide - never average the percentages.
select
    line_id,
    line_name,
    mode_name,
    local_date,
    local_hour,
    day_of_week,                                           -- 1 = Monday ... 7 = Sunday
    dayname(local_date)                      as day_name,
    is_weekend,
    count(*) filter (where piece = 1)        as n_polls,
    sum(observed_minutes)                    as observed_minutes,
    coalesce(sum(observed_minutes) filter (where status_class <> 'closed'), 0) as open_minutes,
    coalesce(sum(observed_minutes) filter (where status_class in ('good', 'info')), 0)
                                             as good_minutes,
    coalesce(sum(observed_minutes) filter (where status_class = 'disrupted'), 0)
                                             as disrupted_minutes,
    coalesce(sum(observed_minutes) filter (where status_class = 'planned_closure'), 0)
                                             as planned_closure_minutes,
    coalesce(sum(observed_minutes) filter (where status_class = 'closed'), 0)
                                             as closed_minutes,
    sum(unobserved_minutes)                  as unobserved_minutes,
    100.0 * coalesce(sum(observed_minutes) filter (where status_class = 'disrupted'), 0)
        / nullif(sum(observed_minutes) filter (where status_class <> 'closed'), 0)
                                             as pct_disrupted,
    100.0 * coalesce(sum(observed_minutes) filter (where status_class in ('good', 'info')), 0)
        / nullif(sum(observed_minutes) filter (where status_class <> 'closed'), 0)
                                             as pct_good,
    max(disruption_level)                    as worst_disruption_level
from {{ ref('int_line_hour_pieces') }}
group by all
