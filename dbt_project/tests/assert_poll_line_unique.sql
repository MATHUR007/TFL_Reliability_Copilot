select poll_id, line_id, count(*) as n
from {{ ref('int_line_poll_status') }}
group by 1, 2
having count(*) > 1
