from __future__ import annotations
import json
import sqlite3
from pathlib import Path
import pytest
from enterprise_data_agent.catalog import Catalog
from enterprise_data_agent.connector import open_sqlite
from enterprise_data_agent.plan import QueryExecutor
from enterprise_data_agent.retrieve import ExactEntityLinker
from enterprise_data_agent.plan import QueryPlan

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "testdata" / "fixture"
SRC = ROOT / "src" / "enterprise_data_agent"


@pytest.fixture(scope="module")
def config() -> dict:
    return json.loads((ROOT / "config/default.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    return Catalog.load(FIXTURE / "catalog.json", umodel_pack=ROOT / "models")


def _signed_plan() -> QueryPlan:
    return QueryPlan.from_json({
        "version": 1, "source_id": "contracts", "query_mode": "aggregate",
        "fact": {"model_id": "contracts.contract_header", "grain": "one row per contract"},
        "joins": [{"relationship_id": "contract_to_party", "dimension_model_id": "contracts.contract_party",
                   "cardinality_from_fact": "one_to_one_after_role_filter",
                   "role_filter": {"field_id": "contracts.contract_party.party_role", "op": "eq", "value": "BUYER"}}],
        "metrics": [{"metric_id": "signed_contract_amount", "aggregate": "sum",
                     "field_id": "contracts.contract_header.signed_amount_tax_included"}],
        "dimensions": [{"dimension_id": "buyer_city", "field_id": "contracts.contract_party.city"}],
        "filters": [{"field_id": "contracts.contract_header.status", "op": "eq", "value": "SIGNED"}],
        "time": None,
        "currency_policy": {"mode": "group_by_currency", "currency_field_id": "contracts.contract_header.currency"},
        "resolved_slots": {"metric": {"value": "signed_contract_amount", "resolution": "certified_definition", "evidence_id": "m:v1"}},
        "ambiguity_status": "resolved", "limit": 100,
    })


def test_executor_runs_signed_contract_aggregate(catalog, config):
    res = QueryExecutor(catalog, config).execute(_signed_plan())
    assert res["ok"] is True
    assert res["row_count"] > 0
    assert any(row[1] == "香港" for row in res["rows"])


def test_connector_rejects_insert_without_changing_rows(tmp_path, config):
    db = tmp_path / "t.sqlite"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE t (id INTEGER)")
        con.execute("INSERT INTO t VALUES (1)")
    with pytest.raises(ValueError, match="not allowed"):
        open_sqlite(db, config).execute("INSERT INTO t VALUES (2)", [])
    with sqlite3.connect(db) as con:
        assert con.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 1


def test_busy_timeout_comes_from_config(tmp_path, monkeypatch):
    db = tmp_path / "t.sqlite"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE t (id INTEGER)")
    seen: dict[str, float] = {}
    real_connect = sqlite3.connect

    def wrapped(*args, **kwargs):
        seen["timeout"] = kwargs["timeout"]
        return real_connect(*args, **kwargs)

    monkeypatch.setattr("enterprise_data_agent.connector.sqlite3.connect", wrapped)
    cfg = {"sqlite": {"query_only": True, "busy_timeout_ms": 1500}}
    open_sqlite(db, cfg).execute("SELECT 1", [])
    assert seen["timeout"] == 1.5


def test_executor_and_linker_accept_a_fake_connector(catalog, config):
    class Recording:
        def __init__(self):
            self.calls: list[tuple[str, list]] = []

        def execute(self, sql, params=()):
            self.calls.append((sql, list(params)))
            if "HAVING COUNT(*) > 1" in sql:
                return ["1"], []
            return ["metric_0"], [(7,)]

    recorder = Recording()
    res = QueryExecutor(catalog, config, connector_for=lambda _path: recorder).execute(_signed_plan())
    assert res["ok"] is True
    assert res["rows"] == [(7,)]
    assert recorder.calls[0][0].lstrip().upper().startswith("SELECT")

    linker_log = Recording()
    matches = ExactEntityLinker(
        catalog, config=config, connector_for=lambda _path: linker_log,
    ).link("SK-0001 的合同金额", {"contracts.contract_header"})
    assert matches
    sql, params = linker_log.calls[0]
    assert "SELECT 1" in sql and "LIMIT 2" in sql and "CAST(" not in sql
    assert params == ["SK-0001"]
    for name in ("plan/executor.py", "retrieve/linking.py"):
        assert "import sqlite3" not in (SRC / name).read_text(encoding="utf-8")


def test_sqlite_connect_only_in_connector():
    offenders = []
    for path in SRC.rglob("*.py"):
        if path.name == "connector.py":
            continue
        if "sqlite3.connect" in path.read_text(encoding="utf-8"):
            offenders.append(path.name)
    assert offenders == []
