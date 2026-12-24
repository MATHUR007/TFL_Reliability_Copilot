"""Compaction, the local-data import, collector cloud flags, and equality with the raw path."""

from __future__ import annotations

import gzip
import json
from datetime import UTC, date, datetime
from pathlib import Path

import duckdb
import pytest

from fakes import FakeResponse, FakeSession
from tfl_copilot.cloud.compact import COMPACTED, SOURCES, compact_days, read_rows
from tfl_copilot.cloud.import_local import import_local_raw, is_finished_raw
from tfl_copilot.collector import cli as collector_cli
from tfl_copilot.collector.collect import aggregate_arrivals, arrivals_due, poll_once
from tfl_copilot.collector.storage import LocalStore, S3Store
from tfl_copilot.collector.tfl_client import TflClient


def put(raw: Path, ds, day, hour, name, rows, gz=True):
    p = raw / ds / f"dt={day}" / f"hour={hour}" / f"part-{name}.jsonl{'.gz' if gz else ''}"
    p.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(json.dumps(r) + "\n" for r in rows).encode()
    p.write_bytes(gzip.compress(body) if gz else body)
    return p


def arr(poll, line, veh):
    return {"poll_id": poll, "polled_at_utc": "2026-12-01T08:00:00Z", "line_id": line,
            "vehicle_id": veh, "station_name": "X"}


@pytest.fixture
def raw(tmp_path):
    r = tmp_path / "raw"
    for day in ("2026-12-01", "2026-12-02", "2026-12-03"):
        for h in ("08", "09"):
            put(r, "line_status", day, h, f"{day}-{h}", [{"poll_id": f"{day}{h}", "h": h}])
            put(r, "poll_log", day, h, f"{day}-{h}", [{"poll_id": f"{day}{h}"}])
        put(r, "arrivals", day, "08", f"{day}-08",
            [arr("p1", "victoria", "v1"), arr("p1", "victoria", "v2"), arr("p1", "victoria", "v2"),
             arr("p2", "central", None)])
    return r


def tree(raw: Path) -> set[str]:
    return {p.relative_to(raw).as_posix() for p in raw.rglob("*") if p.is_file()}


# ---- aggregation -------------------------------------------------------------------------
def test_aggregate_arrivals_counts_predictions_and_distinct_vehicles():
    rows = aggregate_arrivals([arr("p1", "victoria", "v1"), arr("p1", "victoria", "v2"),
                               arr("p1", "victoria", "v2"), arr("p1", "central", "v9"),
                               arr("p2", "central", None)])
    got = {(r["poll_id"], r["line_id"]): (r["pre_n_predictions"], r["pre_n_vehicles"])
           for r in rows}
    assert got == {("p1", "victoria"): (3, 2), ("p1", "central"): (1, 1),
                   ("p2", "central"): (1, 0)}
    assert aggregate_arrivals(rows) == rows  # idempotent


# ---- compaction --------------------------------------------------------------------------
def test_compacts_complete_days_only_never_today(raw):
    st = compact_days(raw, today=date(2026, 12, 3))
    assert len(st.days_compacted) == 6 and st.skipped_today == 3
    assert (raw / "line_status/dt=2026-12-01" / COMPACTED).exists()
    assert not (raw / "line_status/dt=2026-12-03" / COMPACTED).exists()
    # a complete day is now ONE file (+ the sources note); today's files are untouched
    assert tree(raw) >= {f"line_status/dt=2026-12-01/{COMPACTED}",
                         f"line_status/dt=2026-12-01/{SOURCES}"}
    assert not [t for t in tree(raw) if "dt=2026-12-01/hour=" in t]
    assert len([t for t in tree(raw) if "line_status/dt=2026-12-03/hour=" in t]) == 2
    assert not list(raw.glob("*/dt=2026-12-01/hour=*"))  # empty hour folders are removed


def test_compaction_is_idempotent_and_keeps_all_rows(raw):
    compact_days(raw, today=date(2026, 12, 3))
    before = tree(raw)
    bytes_before = (raw / "line_status/dt=2026-12-01" / COMPACTED).read_bytes()
    st = compact_days(raw, today=date(2026, 12, 3))
    assert st.days_compacted == [] and tree(raw) == before
    assert (raw / "line_status/dt=2026-12-01" / COMPACTED).read_bytes() == bytes_before
    rows = read_rows(raw / "line_status/dt=2026-12-01" / COMPACTED)
    assert [r["h"] for r in rows] == ["08", "09"]


def test_late_file_for_a_compacted_day_is_merged_without_duplicates(raw):
    compact_days(raw, today=date(2026, 12, 3))
    put(raw, "line_status", "2026-12-02", "23", "late", [{"poll_id": "late", "h": "23"}])
    compact_days(raw, today=date(2026, 12, 3))
    rows = read_rows(raw / "line_status/dt=2026-12-02" / COMPACTED)
    assert sorted(r["poll_id"] for r in rows) == ["2026-12-0208", "2026-12-0209", "late"]


def test_crash_after_writing_compacted_file_does_not_double_count(raw):
    compact_days(raw, today=date(2026, 12, 3))
    # simulate a crash: the sources were merged and recorded but not deleted
    restored = put(raw, "line_status", "2026-12-01", "08", "2026-12-01-08",
                   [{"poll_id": "2026-12-0108", "h": "08"}])
    compact_days(raw, today=date(2026, 12, 3))
    rows = read_rows(raw / "line_status/dt=2026-12-01" / COMPACTED)
    assert len(rows) == 2 and not restored.exists()


def test_legacy_row_level_arrivals_are_aggregated_during_compaction(raw):
    compact_days(raw, today=date(2026, 12, 3))
    rows = read_rows(raw / "arrivals/dt=2026-12-01" / COMPACTED)
    assert {(r["line_id"], r["pre_n_predictions"], r["pre_n_vehicles"]) for r in rows} == {
        ("victoria", 3, 2), ("central", 1, 0)}


def test_compaction_never_touches_other_folders(raw, tmp_path):
    (tmp_path / "raw" / "notes.txt").write_text("keep")
    (raw / "line_status" / "dt=2026-12-01" / "hour=08" / "_tmp-x.partial").write_text("p")
    compact_days(raw, today=date(2026, 12, 3))
    assert (tmp_path / "raw" / "notes.txt").read_text() == "keep"


# ---- local import ------------------------------------------------------------------------
def make_local(tmp_path: Path) -> Path:
    local = tmp_path / "local_raw"
    put(local, "line_status", "2026-12-01", "08", "a", [{"poll_id": "a"}], gz=False)
    put(local, "poll_log", "2026-12-01", "08", "a", [{"poll_id": "a"}], gz=False)
    put(local, "arrivals", "2026-12-01", "08", "a",
        [arr("a", "victoria", "v1"), arr("a", "victoria", "v2")], gz=True)
    (local / "line_status/dt=2026-12-01/hour=08/_tmp-1.partial").write_text("half")
    return local


def test_import_writes_gzip_layout_aggregates_arrivals_and_is_read_only(tmp_path):
    local = make_local(tmp_path)
    before = {p: p.read_bytes() for p in local.rglob("*") if p.is_file()}
    out = tmp_path / "data_branch"
    st = import_local_raw(local, out)
    assert len(st.written) == 3 and st.skipped_non_raw == 1
    p = out / "raw/line_status/dt=2026-12-01/hour=08/part-a.jsonl.gz"
    assert json.loads(gzip.decompress(p.read_bytes())) == {"poll_id": "a"}
    arrivals = read_rows(out / "raw/arrivals/dt=2026-12-01/hour=08/part-a.jsonl.gz")
    assert arrivals[0]["pre_n_predictions"] == 2 and arrivals[0]["pre_n_vehicles"] == 2
    assert {p: p.read_bytes() for p in local.rglob("*") if p.is_file()} == before


def test_import_is_idempotent_also_after_compaction(tmp_path):
    local = make_local(tmp_path)
    out = tmp_path / "data_branch"
    import_local_raw(local, out)
    again = import_local_raw(local, out)
    assert again.written == [] and again.already_there == 3
    compact_days(out / "raw", today=date(2026, 12, 5))
    snapshot = {p.relative_to(out).as_posix(): p.read_bytes()
                for p in out.rglob("*") if p.is_file()}
    third = import_local_raw(local, out)  # source files were merged: must NOT come back
    assert third.written == []
    assert {p.relative_to(out).as_posix(): p.read_bytes()
            for p in out.rglob("*") if p.is_file()} == snapshot


def test_import_dry_run_writes_nothing_and_missing_source_errors(tmp_path):
    local = make_local(tmp_path)
    st = import_local_raw(local, tmp_path / "out", dry_run=True)
    assert len(st.written) == 3 and not (tmp_path / "out").exists()
    with pytest.raises(FileNotFoundError):
        import_local_raw(tmp_path / "nope", tmp_path / "out")


def test_is_finished_raw():
    assert is_finished_raw(Path("part-1.jsonl")) and is_finished_raw(Path("part-1.jsonl.gz"))
    assert not is_finished_raw(Path("_tmp-1.partial"))


# ---- collector: cloud flags --------------------------------------------------------------
STATUS = [{"id": "victoria", "name": "Victoria", "modeName": "tube", "lineStatuses": [
    {"statusSeverity": 10, "statusSeverityDescription": "Good Service"}]}]
ARRIVALS = [{"id": "1", "lineId": "victoria", "vehicleId": "v1", "stationName": "A"},
            {"id": "2", "lineId": "victoria", "vehicleId": "v1", "stationName": "B"}]
T0 = datetime(2026, 12, 1, 8, 3, 5, tzinfo=UTC)


def test_localstore_gzip_all_compresses_every_dataset(tmp_path):
    loc = LocalStore(tmp_path, compress_all=True).write("line_status", [{"a": 1}], T0, "pid")
    assert loc.endswith(".jsonl.gz") and json.loads(gzip.decompress(Path(loc).read_bytes()))


def test_poll_once_can_store_arrivals_as_counts(tmp_path):
    c = TflClient(session=FakeSession([FakeResponse(200, STATUS), FakeResponse(200, ARRIVALS)]),
                  sleep=lambda s: None)
    res = poll_once(c, LocalStore(tmp_path, compress_all=True), now=lambda: T0, aggregate=True)
    assert res.ok and res.n_arrival_rows == 2  # raw count is still what was received
    (f,) = (tmp_path / "arrivals").rglob("*.jsonl.gz")
    (row,) = read_rows(f)
    assert row["pre_n_predictions"] == 2 and row["pre_n_vehicles"] == 1
    assert "station_name" not in row


def test_arrivals_slot_is_stateless_and_thins_to_about_one_in_three():
    hits = [arrivals_due(datetime(2026, 12, 1, 8, m, tzinfo=UTC), 30, 10) for m in range(0, 60, 10)]
    assert hits == [True, False, False, True, False, False]
    assert not arrivals_due(T0, 0)


def test_s3_endpoint_is_passed_to_boto3_and_is_optional(monkeypatch):
    import sys
    import types

    seen = {}
    fake = types.SimpleNamespace(client=lambda *a, **kw: seen.update(args=a, kw=kw) or object())
    monkeypatch.setitem(sys.modules, "boto3", fake)
    S3Store("b", endpoint_url="https://x.example")
    assert seen["kw"] == {"endpoint_url": "https://x.example"}
    S3Store("b")
    assert seen["kw"] == {}


def test_tfl_app_key_is_optional_everywhere(monkeypatch):
    from tfl_copilot.config import tfl_app_key

    monkeypatch.setenv("TFL_APP_KEY", "")  # an unset GitHub secret becomes an empty string
    assert tfl_app_key() is None
    sess = FakeSession([FakeResponse(200, STATUS)])
    TflClient(app_key=tfl_app_key(), session=sess).line_status(("tube",))
    assert "app_key" not in sess.calls[0][1]


def test_collector_cli_cloud_flags_write_gzip_into_the_data_dir(tmp_path, monkeypatch):
    sess = FakeSession([FakeResponse(200, STATUS), FakeResponse(200, ARRIVALS)])
    real = TflClient
    monkeypatch.setattr(collector_cli, "TflClient",
                        lambda app_key=None: real(app_key=app_key, session=sess,
                                                  sleep=lambda s: None))
    monkeypatch.setenv("TFL_APP_KEY", "")
    rc = collector_cli.main(["--once", "--out", str(tmp_path / "raw"), "--gzip-all",
                             "--aggregate-arrivals", "--arrivals-every-minutes", "1",
                             "--slot-minutes", "1", "--tolerate-api-errors"])
    assert rc == 0
    names = sorted(p.name.split("-")[0] + p.suffix for p in (tmp_path / "raw").rglob("part-*"))
    assert names and all(n.endswith(".gz") for n in names)
    assert {p.parts[-4] for p in (tmp_path / "raw").rglob("part-*")} == {
        "line_status", "poll_log", "arrivals"}


def test_tolerate_api_errors_exits_zero_but_still_writes_the_failure_to_the_log(tmp_path,
                                                                                 monkeypatch):
    sess = FakeSession([FakeResponse(503)] * 4)
    real = TflClient
    monkeypatch.setattr(collector_cli, "TflClient",
                        lambda app_key=None: real(app_key=app_key, session=sess,
                                                  max_retries=1, sleep=lambda s: None))
    args = ["--once", "--out", str(tmp_path / "raw"), "--gzip-all", "--arrivals-every", "0"]
    assert collector_cli.main(args + ["--tolerate-api-errors"]) == 0
    log = [json.loads(line) for f in (tmp_path / "raw/poll_log").rglob("*.gz")
           for line in gzip.decompress(f.read_bytes()).decode().splitlines()]
    assert log and log[0]["ok"] is False and log[0]["http_status"] == 503
    sess.queue[:] = [FakeResponse(503)] * 4
    assert collector_cli.main(args) == 1  # without the flag a TfL failure still fails the run


# ---- the important one: the cloud path does not change a single number -------------------
def _rows(con, table):
    return con.execute(f'select * from marts."{table}" order by all').fetchall()


def _assert_same(a, b, label):
    """Equal, except floats may differ by up to 1e-6: marts round to 6 decimals, and summing
    the same numbers in a different order (raw files vs one compacted file) can flip the
    last digit."""
    assert len(a) == len(b), label
    for ra, rb in zip(a, b, strict=True):
        for va, vb in zip(ra, rb, strict=True):
            if isinstance(va, float) and isinstance(vb, float):
                assert va == pytest.approx(vb, rel=1e-9, abs=1e-6), (label, ra, rb)
            else:
                assert va == vb, (label, ra, rb)


def test_marts_from_compacted_cloud_build_equal_marts_from_raw(synth, cloud_published, tmp_path):
    cloud = duckdb.connect(str(cloud_published["release_dir"] / "dashboard.duckdb"),
                           read_only=True)
    local = duckdb.connect(str(synth.db_path), read_only=True)
    try:
        tables = [r[0] for r in cloud.execute(
            "select table_name from information_schema.tables where table_schema='marts'"
        ).fetchall()]
        assert len(tables) >= 9
        for t in tables:
            _assert_same(_rows(cloud, t), _rows(local, t), t)
    finally:
        cloud.close()
        local.close()


def test_cloud_data_tree_is_compacted_except_the_last_day(cloud_published):
    raw = cloud_published["data_dir"] / "raw"
    last = str(cloud_published["last_day"])
    assert (raw / "line_status" / f"dt={last}").exists()
    first = sorted((raw / "line_status").glob("dt=*"))[0]
    assert (first / COMPACTED).exists() and not list(first.glob("hour=*"))


def test_published_db_contains_only_what_the_app_needs(cloud_published, tmp_path):
    rel = cloud_published["release_dir"]
    con = duckdb.connect(str(rel / "dashboard.duckdb"), read_only=True)
    try:
        schemas = {r[0] for r in con.execute(
            "select distinct table_schema from information_schema.tables").fetchall()}
        assert schemas == {"main", "marts"}
        main = {r[0] for r in con.execute(
            "select table_name from information_schema.tables where table_schema='main'"
        ).fetchall()}
        assert main == {"data_origin", "build_info", "model_status"}
        assert con.execute("select source from main.data_origin").fetchone()[0] == "real"
    finally:
        con.close()
    latest = json.loads((rel / "latest.json").read_text())
    assert latest["bytes"] == (rel / "dashboard.duckdb").stat().st_size
    assert len(latest["sha256"]) == 64 and latest["bytes"] < 5_000_000
