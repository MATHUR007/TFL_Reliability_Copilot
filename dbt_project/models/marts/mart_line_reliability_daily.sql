-- Grain: one row per line x London local date. Computed from the polls (not from the hourly
-- mart) so percentages are exact. See mart_line_reliability_hourly for column meanings.
select
    line_id,
    line_name,
    mode_name,
    local_date,
    day_of_week,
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
