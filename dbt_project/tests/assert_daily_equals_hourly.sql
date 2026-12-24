-- Rolling hourly up to daily must reproduce the daily mart (consistency between marts).
with h as (
    select line_id, local_date, sum(disrupted_minutes) as dm, sum(observed_minutes) as om
    from {{ ref('mart_line_reliability_hourly') }} group by 1, 2
)
select d.line_id, d.local_date
from {{ ref('mart_line_reliability_daily') }} d
join h using (line_id, local_date)
where abs(d.disrupted_minutes - h.dm) > 0.001 or abs(d.observed_minutes - h.om) > 0.001
