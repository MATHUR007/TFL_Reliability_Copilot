-- One row per (poll, line): the WORST status the line had in that poll.
-- A line can carry several statuses at once (e.g. "Minor Delays" + "Part Closure").
with joined as (
    select
        s.poll_id,
        s.polled_at_utc,
        s.line_id,
        s.line_name,
        s.mode_name,
        s.status_index,
        s.status_severity,
        s.status_severity_description,
        s.reason,
        m.status_class,
        m.disruption_level,
        m.severity_rank
    from {{ ref('stg_line_status') }} s
    left join {{ ref('status_severity_map') }} m using (status_severity)
),
ranked as (
    select
        *,
        row_number() over (
            partition by poll_id, line_id order by severity_rank desc, status_index
        ) as rn,
        count(*) over (partition by poll_id, line_id) as n_statuses
    from joined
)
select
    poll_id,
    polled_at_utc,
    line_id,
    line_name,
    mode_name,
    status_severity,
    status_severity_description,
    reason,
    status_class,
    disruption_level,
    n_statuses,
    (status_class = 'disrupted') as is_disrupted,
    (status_class <> 'closed')   as is_open
from ranked
where rn = 1
