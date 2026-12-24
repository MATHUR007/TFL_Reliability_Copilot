-- Line x poll x hour-piece. The grain the reliability marts aggregate: observed_minutes here
-- always lies inside ONE London hour, with London local date/hour of that hour.
select
    s.poll_id,
    p.piece,
    p.bucket_start_utc,
    cast({{ to_london('p.bucket_start_utc') }} as date)             as local_date,
    extract('hour' from {{ to_london('p.bucket_start_utc') }})::int as local_hour,
    isodow({{ to_london('p.bucket_start_utc') }})::int              as day_of_week,
    isodow({{ to_london('p.bucket_start_utc') }}) >= 6              as is_weekend,
    s.line_id,
    s.line_name,
    s.mode_name,
    s.status_class,
    s.disruption_level,
    s.is_disrupted,
    p.covered_minutes   as observed_minutes,
    p.unobserved_minutes
from {{ ref('int_line_poll_status') }} s
join {{ ref('int_poll_pieces') }} p using (poll_id)
