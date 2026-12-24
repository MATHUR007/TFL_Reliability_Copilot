"""Prepared questions are vetted SQL: guard + read-only executor, no model."""

from __future__ import annotations

import pytest

from tfl_copilot.agent.prepared import PREPARED, run_prepared
from tfl_copilot.agent.sql_guard import validate_sql


@pytest.mark.parametrize("item", PREPARED, ids=lambda i: i.id)
def test_every_prepared_query_passes_the_guard(item):
    assert validate_sql(item.sql).ok


@pytest.mark.parametrize("item", PREPARED, ids=lambda i: i.id)
def test_every_prepared_query_runs_on_the_fixture(synth, item):
    res = run_prepared(synth.db_path, item)
    assert res.status == "answered", (item.id, res.status, res.reason)
    assert res.rows and res.llm_calls == 0 and "no AI" in res.provider
    assert res.sql


@pytest.mark.parametrize("item", PREPARED, ids=lambda i: i.id)
def test_every_prepared_query_runs_on_the_published_cloud_db(cloud_published, item, tmp_path):
    client, cfg, _ = cloud_published
    p = tmp_path / "d.duckdb"
    p.write_bytes(client.objects[cfg.db_key])
    assert run_prepared(p, item).status == "answered"


def test_prepared_ids_are_unique():
    assert len({i.id for i in PREPARED}) == len(PREPARED)
