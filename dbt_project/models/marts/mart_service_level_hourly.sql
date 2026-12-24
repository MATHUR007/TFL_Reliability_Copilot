-- Arrival-prediction based service level. Only lines that were OPEN at the time are counted,
-- so overnight zeros do not look like an outage. Arrivals are polled less often than status
-- (default every 2nd poll), hence n_arrival_polls.
-- "vehicles tracked" = distinct vehicles with at least one live prediction - a proxy for how
-- many trains are running, NOT an official timetable comparison.
select
    a.line_id,
    d.line_name,
    d.mode_name,
    cast({{ to_london('a.polled_at_utc') }} as date)             as local_date,
    extract('hour' from {{ to_london('a.polled_at_utc') }})::int as local_hour,
    count(*)                       as n_arrival_polls,
    avg(a.n_vehicles)              as avg_vehicles_tracked,
    max(a.n_vehicles)              as max_vehicles_tracked,
    avg(a.n_predictions)           as avg_predictions
from {{ ref('int_arrivals_per_poll') }} a
join {{ ref('dim_line') }} d using (line_id)
where a.is_open
group by all
