select
    poll_id,
    {{ parse_utc('polled_at_utc') }}          as polled_at_utc,
    prediction_id,
    line_id,
    vehicle_id,
    naptan_id,
    station_name,
    platform_name,
    direction,
    destination_name,
    {{ parse_utc('expected_arrival_utc') }}   as expected_arrival_utc,
    time_to_station_s,
    pre_n_predictions,   -- only set on compacted (pre-aggregated) rows
    pre_n_vehicles
from {{ source('raw', 'arrivals') }}
