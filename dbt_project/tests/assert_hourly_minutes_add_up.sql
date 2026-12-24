-- Every observed minute must land in exactly one bucket.
select *
from {{ ref('mart_line_reliability_hourly') }}
where abs(observed_minutes
          - (coalesce(good_minutes, 0) + disrupted_minutes + planned_closure_minutes
             + closed_minutes)) > 0.001
