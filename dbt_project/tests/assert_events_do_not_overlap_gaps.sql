-- An event must never be longer than the wall-clock time between its start and end.
select * from {{ ref('mart_disruption_events') }}
where duration_minutes > date_diff('millisecond', start_utc, end_utc) / 60000.0 + 0.01
