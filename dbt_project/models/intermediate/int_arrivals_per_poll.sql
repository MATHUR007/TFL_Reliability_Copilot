-- For every successful arrivals poll and every line: how many distinct vehicles had a
-- prediction. Lines with no predictions get an explicit 0 (e.g. closed overnight).
with arrival_polls as (
    select poll_id, polled_at_utc
    from {{ ref('stg_poll_log') }}
    where endpoint = 'arrivals' and ok
),
lines as (
    select distinct line_id from {{ ref('stg_line_status') }}
),
counts as (
    -- raw rows are counted; compacted rows (pre_* set, vehicle_id NULL) add their stored counts.
    -- A poll is either raw or compacted, never both, so the two parts never double count.
    select poll_id, line_id,
           (count(*) filter (where pre_n_predictions is null)
               + coalesce(sum(pre_n_predictions), 0))::bigint as n_predictions,
           (count(distinct vehicle_id) + coalesce(sum(pre_n_vehicles), 0))::bigint as n_vehicles
    from {{ ref('stg_arrivals') }}
    group by 1, 2
)
select
    p.poll_id,
    p.polled_at_utc,
    l.line_id,
    coalesce(c.n_predictions, 0) as n_predictions,
    coalesce(c.n_vehicles, 0)    as n_vehicles,
    s.status_class,
    s.is_open
from arrival_polls p
cross join lines l
left join counts c on c.poll_id = p.poll_id and c.line_id = l.line_id
left join {{ ref('int_line_poll_status') }} s on s.poll_id = p.poll_id and s.line_id = l.line_id
