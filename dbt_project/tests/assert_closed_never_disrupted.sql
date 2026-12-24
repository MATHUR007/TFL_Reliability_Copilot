-- Business rule: "Service Closed" hours must never be counted as disruption.
select * from {{ ref('int_line_poll_intervals') }}
where status_class = 'closed' and is_disrupted
