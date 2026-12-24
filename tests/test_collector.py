import gzip
import json
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
import requests

from fakes import FakeResponse, FakeSession
from tfl_copilot.collector.collect import flatten_arrivals, flatten_status, poll_once, run_loop
from tfl_copilot.collector.storage import LocalStore, S3Store, partition_key
from tfl_copilot.collector.tfl_client import TflClient, TflError

STATUS = [
    {"id": "victoria", "name": "Victoria", "modeName": "tube", "modified": "2026-01-01T00:00:00Z",
     "lineStatuses": [{"statusSeverity": 20, "statusSeverityDescription": "Service Closed",
                       "reason": "Service will resume", "validityPeriods": [
                           {"fromDate": "2026-12-21T00:45:13Z", "toDate": "2026-12-21T05:30:26Z",
                            "isNow": True}],
                       "disruption": {"category": "RealTime"}}]},
    {"id": "central", "name": "Central", "modeName": "tube",
     "lineStatuses": [{"statusSeverity": 9, "statusSeverityDescription": "Minor Delays"},
                      {"statusSeverity": 5, "statusSeverityDescription": "Part Closure"}]},
]
ARRIVALS = [{"id": "1", "lineId": "victoria", "vehicleId": "221", "naptanId": "X",
             "stationName": "S", "expectedArrival": "2026-12-21T02:40:00Z", "timeToStation": 120}]
T0 = datetime(2026, 12, 21, 2, 34, 40, tzinfo=UTC)


def client(queue, **kw):
    sleeps = []
    c = TflClient(session=FakeSession(queue), sleep=sleeps.append, min_request_gap_s=0,
                  backoff_base_s=1.0, **kw)
    return c, sleeps


# ---- HTTP client ------------------------------------------------------------------------
def test_success_first_try():
    c, sleeps = client([FakeResponse(200, [1])])
    r = c.get_json("/x")
    assert r.data == [1] and r.attempts == 1 and sleeps == []


def test_retries_on_503_then_succeeds_with_backoff():
    c, sleeps = client([FakeResponse(503), FakeResponse(503), FakeResponse(200, ["ok"])])
    r = c.get_json("/x")
    assert r.attempts == 3 and len(sleeps) == 2
    assert sleeps[1] > sleeps[0] * 0.9  # grows (jitter allows a little slack)


def test_429_honours_retry_after():
    c, sleeps = client([FakeResponse(429, headers={"Retry-After": "7"}),
                        FakeResponse(200, [])])
    c.get_json("/x")
    assert sleeps == [7.0]


def test_gives_up_after_max_retries():
    c, sleeps = client([FakeResponse(500)] * 3, max_retries=2)
    with pytest.raises(TflError) as e:
        c.get_json("/x")
    assert e.value.http_status == 500 and e.value.attempts == 3 and len(sleeps) == 2


def test_4xx_is_not_retried():
    c, sleeps = client([FakeResponse(404)])
    with pytest.raises(TflError) as e:
        c.get_json("/x")
    assert e.value.attempts == 1 and sleeps == []


def test_timeout_and_connection_errors_are_retried():
    c, _ = client([requests.Timeout("boom"), requests.ConnectionError("x"),
                   FakeResponse(200, [])])
    assert c.get_json("/x").attempts == 3


def test_invalid_json_is_retried():
    c, _ = client([FakeResponse(200, ValueError), FakeResponse(200, [])])
    assert c.get_json("/x").attempts == 2


def test_app_key_sent_but_never_in_error_message():
    sess = FakeSession([requests.ConnectionError("https://api?app_key=SECRET")] * 2)
    c = TflClient(session=sess, app_key="SECRET", sleep=lambda s: None, min_request_gap_s=0,
                  max_retries=1)
    with pytest.raises(TflError) as e:
        c.get_json("/x")
    assert "SECRET" not in str(e.value)
    assert sess.calls[0][1]["app_key"] == "SECRET"


def test_timeouts_are_set():
    c, _ = client([FakeResponse(200, [])])
    c.get_json("/x")
    assert c.session.calls[0][2] == (5.0, 20.0)


# ---- flattening -------------------------------------------------------------------------
def test_flatten_status_keeps_every_status_entry():
    rows = flatten_status(STATUS, "p1", T0)
    assert len(rows) == 3
    assert rows[0]["status_severity"] == 20 and rows[0]["valid_to_utc"].startswith("2026-12-21")
    assert [r["status_index"] for r in rows if r["line_id"] == "central"] == [0, 1]
    assert rows[0]["polled_at_utc"] == "2026-12-21T02:34:40.000Z"


def test_flatten_arrivals():
    rows = flatten_arrivals(ARRIVALS, "p1", T0)
    assert rows[0]["vehicle_id"] == "221" and rows[0]["time_to_station_s"] == 120


# ---- storage ----------------------------------------------------------------------------
def test_local_store_atomic_append_only(tmp_path):
    store = LocalStore(tmp_path)
    loc = store.write("line_status", [{"a": 1}], T0, "abc")
    assert loc.endswith(".jsonl")
    assert "dt=2026-12-21" in loc and "hour=02" in loc
    assert json.loads(Path(loc).read_text()) == {"a": 1}
    assert not list(tmp_path.rglob("*.partial"))  # no temp files left
    with pytest.raises(FileExistsError):  # never overwrite
        store.write("line_status", [{"a": 2}], T0, "abc")


def test_local_store_gzip_and_empty(tmp_path):
    store = LocalStore(tmp_path)
    assert store.write("arrivals", [], T0, "p") is None  # night-time [] writes no file
    loc = store.write("arrivals", [{"a": 1}], T0, "p", compress=True)
    assert json.loads(gzip.decompress(Path(loc).read_bytes())) == {"a": 1}


def test_s3_store_same_layout_with_fake_client():
    class FakeS3:
        def __init__(self):
            self.puts = []

        def put_object(self, **kw):
            self.puts.append(kw)

    fake = FakeS3()
    loc = S3Store("bkt", "pre", client=fake).write("poll_log", [{"x": 1}], T0, "abc")
    assert loc == "s3://bkt/pre/" + partition_key("poll_log", T0, "abc", False)
    assert fake.puts[0]["Bucket"] == "bkt"


# ---- poll_once / loop -------------------------------------------------------------------
def test_poll_once_writes_files_and_log(tmp_path):
    c, _ = client([FakeResponse(200, STATUS), FakeResponse(200, ARRIVALS)])
    res = poll_once(c, LocalStore(tmp_path), now=lambda: T0)
    assert res.ok and res.n_status_rows == 3 and res.n_arrival_rows == 1
    log = [json.loads(line) for f in tmp_path.rglob("poll_log/**/*.jsonl")
           for line in f.read_text().splitlines()]
    assert {r["endpoint"] for r in log} == {"status", "arrivals"} and all(r["ok"] for r in log)


def test_poll_once_records_failures_instead_of_hiding_them(tmp_path):
    c, _ = client([FakeResponse(503)] * 2, max_retries=1)
    res = poll_once(c, LocalStore(tmp_path), with_arrivals=False, now=lambda: T0)
    assert not res.ok
    assert not list(tmp_path.rglob("line_status/**/*.jsonl"))
    log = [json.loads(line) for f in tmp_path.rglob("poll_log/**/*.jsonl")
           for line in f.read_text().splitlines()]
    assert log[0]["ok"] is False and log[0]["http_status"] == 503


def test_poll_once_empty_arrivals_at_night(tmp_path):
    c, _ = client([FakeResponse(200, STATUS), FakeResponse(200, [])])
    res = poll_once(c, LocalStore(tmp_path), now=lambda: T0)
    assert res.ok and res.n_arrival_rows == 0
    assert not list(tmp_path.rglob("arrivals/**/*"))


def test_run_loop_cadence_and_max_polls(tmp_path):
    c, _ = client([FakeResponse(200, STATUS)] * 3)
    clock = {"t": 0.0}
    waits = []

    class Stop(threading.Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            clock["t"] += timeout
            return False

    results = run_loop(c, LocalStore(tmp_path), interval_s=300, max_polls=3, arrivals_every=0,
                       stop=Stop(), now=lambda: T0, monotonic=lambda: clock["t"])
    assert len(results) == 3
    assert waits == [300, 300]  # fixed schedule, no drift


@pytest.mark.network
def test_live_tfl_status_endpoint_shape():
    """Hits the real TfL API (skipped by default; run with `pytest -m network`)."""
    c = TflClient()
    r = c.get_json("/Line/Mode/tube,dlr,elizabeth-line,overground/Status")
    rows = flatten_status(r.data, "live-test", T0)
    assert len({x["line_id"] for x in rows}) >= 15 and all("status_severity" in x for x in rows)
