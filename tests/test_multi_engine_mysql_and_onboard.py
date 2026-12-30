"""Phase 16 tests: unified ReadOnlyConnector, MySQLConnector safety & dialect,
dual-engine SqlRenderer, offline Fake MySQL coexistence (rms SQLite + bird_financial
MySQL #1 + bird_california_schools MySQL #2 with zero src/ edits), and Golden Eval v2.
(Live MySQL 8.0.29 coexistence catalog in testdata/catalog_coexist_bird_mysql.json uses bird_financial + bird_student_club.)
"""
from __future__ import annotations
import copy
import json
import os
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Any
import pytest
import yaml

from enterprise_data_agent.agent import DataAgent, FakeModel, ToolChoice
from enterprise_data_agent.catalog import Catalog
from enterprise_data_agent.onboard import catalog_from_sources, profile_catalog
from enterprise_data_agent.connector import (
    ConnectorError,
    MySQLConnector,
    ReadOnlyConnector,
    SqliteConnector,
    open_connector,
    open_mysql,
    open_sqlite,
)
from enterprise_data_agent.plan import QueryPlan, QueryPlanValidator, QueryPlanner
from enterprise_data_agent.plan.sql_renderer import SqlRenderer
from enterprise_data_agent.eval import evaluate_golden_cases

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def config() -> dict[str, Any]:
    return json.loads((ROOT / "config" / "default.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Fake MySQL DBAPI driver (in-memory SQLite backing, enforcing MySQL dialect
# and SET SESSION TRANSACTION READ ONLY on every connection)
# ---------------------------------------------------------------------------

def _mysql_sql_to_sqlite(sql: str) -> str:
    """Translate standard MySQL read-only test SQL back to SQLite for in-memory emulation."""
    translated = sql.replace("%s", "?")
    translated = re.sub(
        r"DATE_FORMAT\(([^,]+),\s*'%Y-%m-%d'\)",
        r"strftime('%Y-%m-%d', \1)",
        translated,
    )
    translated = re.sub(
        r"DATE_FORMAT\(([^,]+),\s*'%Y-%m'\)",
        r"strftime('%Y-%m', \1)",
        translated,
    )
    translated = re.sub(
        r"DATE_FORMAT\(([^,]+),\s*'%Y'\)",
        r"strftime('%Y', \1)",
        translated,
    )
    translated = re.sub(
        r"CONCAT\(YEAR\(([^)]+)\),\s*'Q',\s*QUARTER\(([^)]+)\)\)",
        r"(strftime('%Y', \1) || 'Q' || ((CAST(strftime('%m', \1) AS INTEGER) - 1) / 3 + 1))",
        translated,
    )
    translated = re.sub(r"CAST\((.+?) AS CHAR\)", r"CAST(\1 AS TEXT)", translated)
    return translated


class FakeMySQLCursor:
    def __init__(self, conn: "FakeMySQLConnection"):
        self._conn = conn
        self.description: Any = None
        self._rows: list[tuple] = []

    def __enter__(self) -> "FakeMySQLCursor":
        return self

    def __exit__(self, *_exc: Any) -> None:
        return None

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        self._conn.driver.executed.append((self._conn.database, sql, tuple(params)))
        stmt = sql.strip()
        if stmt.upper() == "SET SESSION TRANSACTION READ ONLY":
            self._conn.read_only_set = True
            self.description = None
            self._rows = []
            return
        if not self._conn.read_only_set:
            raise RuntimeError("SET SESSION TRANSACTION READ ONLY must run before any query")
        if "information_schema.TABLES" in stmt:
            self.description = [("TABLE_NAME",)]
            self._rows = [(t,) for t in sorted(self._conn.schema["tables"].keys())]
            return
        if "information_schema.COLUMNS" in stmt:
            table_name = str(params[1])
            cols = self._conn.schema["tables"].get(table_name, [])
            self.description = [
                ("COLUMN_NAME",), ("DATA_TYPE",), ("IS_NULLABLE",), ("COLUMN_KEY",), ("COLUMN_COMMENT",),
            ]
            self._rows = [
                (c["name"], c["type"], "NO" if not c.get("nullable", True) else "YES", "PRI" if c.get("primary_key") else "", c.get("description", ""))
                for c in cols
            ]
            return
        if "information_schema.KEY_COLUMN_USAGE" in stmt:
            table_name = str(params[1])
            fks = self._conn.schema.get("foreign_keys", {}).get(table_name, [])
            self.description = [("COLUMN_NAME",), ("REFERENCED_TABLE_NAME",), ("REFERENCED_COLUMN_NAME",)]
            self._rows = [(fk["column"], fk["references_table"], fk["references_column"]) for fk in fks]
            return
        # Ensure rendered queries against real tables use MySQL backticks, not SQLite double quotes.
        if '"' in stmt:
            raise AssertionError(f"Expected MySQL backtick identifiers, got SQLite quotes: {stmt}")
        sqlite_sql = _mysql_sql_to_sqlite(stmt)
        cur = self._conn.sqlite_conn.execute(sqlite_sql, tuple(params))
        self.description = cur.description
        self._rows = cur.fetchall()

    def fetchall(self) -> list[tuple]:
        return list(self._rows)


class FakeMySQLConnection:
    def __init__(self, driver: "FakeMySQLDriver", database: str):
        self.driver = driver
        self.database = database
        self.schema = driver.databases[database]["schema"]
        self.sqlite_conn = driver.databases[database]["sqlite"]
        self.read_only_set = False

    def cursor(self) -> FakeMySQLCursor:
        return FakeMySQLCursor(self)

    def close(self) -> None:
        return None


class FakeMySQLDriver:
    def __init__(self) -> None:
        self.databases: dict[str, dict[str, Any]] = {}
        self.executed: list[tuple[str, str, tuple[Any, ...]]] = []

    def add_database(self, name: str, ddl: list[str], inserts: list[tuple[str, tuple[Any, ...]]], schema: dict[str, Any]) -> None:
        con = sqlite3.connect(":memory:")
        for stmt in ddl:
            con.execute(stmt)
        for sql, params in inserts:
            con.execute(sql, params)
        con.commit()
        self.databases[name] = {"sqlite": con, "schema": schema}

    def connect(self, **kwargs: Any) -> FakeMySQLConnection:
        db = str(kwargs["database"])
        if db not in self.databases:
            raise RuntimeError(f"Unknown database {db!r}")
        return FakeMySQLConnection(self, db)


def _build_bird_mysql_driver() -> FakeMySQLDriver:
    driver = FakeMySQLDriver()
    # BIRD DB #1: bird_financial (district, account, loan)
    driver.add_database(
        "bird_financial",
        ddl=[
            "CREATE TABLE district (district_id INTEGER PRIMARY KEY, region TEXT, district_name TEXT)",
            "CREATE TABLE account (account_id INTEGER PRIMARY KEY, district_id INTEGER, frequency TEXT, opened_at TEXT)",
            "CREATE TABLE loan (loan_id INTEGER PRIMARY KEY, account_id INTEGER, granted_at TEXT, amount REAL, status TEXT)",
        ],
        inserts=[
            ("INSERT INTO district VALUES (?, ?, ?)", (1, "Prague", "Hl.m. Praha")),
            ("INSERT INTO district VALUES (?, ?, ?)", (2, "South Moravia", "Brno")),
            ("INSERT INTO account VALUES (?, ?, ?, ?)", (101, 1, "POPLATEK MESICNE", "2024-03-10")),
            ("INSERT INTO account VALUES (?, ?, ?, ?)", (102, 2, "POPLATEK TYDNE", "2024-05-15")),
            ("INSERT INTO loan VALUES (?, ?, ?, ?, ?)", (5001, 101, "2025-01-12", 80000.0, "A")),
            ("INSERT INTO loan VALUES (?, ?, ?, ?, ?)", (5002, 101, "2025-04-20", 120000.0, "C")),
            ("INSERT INTO loan VALUES (?, ?, ?, ?, ?)", (5003, 102, "2025-06-08", 50000.0, "A")),
            ("INSERT INTO loan VALUES (?, ?, ?, ?, ?)", (5004, 102, "2025-07-01", 30000.0, "D")),
        ],
        schema={
            "tables": {
                "district": [
                    {"name": "district_id", "type": "int", "nullable": False, "primary_key": True},
                    {"name": "region", "type": "varchar", "nullable": False, "primary_key": False},
                    {"name": "district_name", "type": "varchar", "nullable": False, "primary_key": False},
                ],
                "account": [
                    {"name": "account_id", "type": "int", "nullable": False, "primary_key": True},
                    {"name": "district_id", "type": "int", "nullable": False, "primary_key": False},
                    {"name": "frequency", "type": "varchar", "nullable": False, "primary_key": False},
                    {"name": "opened_at", "type": "date", "nullable": False, "primary_key": False},
                ],
                "loan": [
                    {"name": "loan_id", "type": "int", "nullable": False, "primary_key": True},
                    {"name": "account_id", "type": "int", "nullable": False, "primary_key": False},
                    {"name": "granted_at", "type": "date", "nullable": False, "primary_key": False},
                    {"name": "amount", "type": "decimal", "nullable": False, "primary_key": False},
                    {"name": "status", "type": "varchar", "nullable": False, "primary_key": False},
                ],
            },
            "foreign_keys": {
                "account": [{"column": "district_id", "references_table": "district", "references_column": "district_id"}],
                "loan": [{"column": "account_id", "references_table": "account", "references_column": "account_id"}],
            },
        },
    )
    # BIRD DB #2: bird_california_schools (schools, satscores) — 2nd MySQL DB, ZERO src/ code changes!
    driver.add_database(
        "bird_california_schools",
        ddl=[
            "CREATE TABLE schools (cds_code TEXT PRIMARY KEY, county TEXT, school_name TEXT, funding_type TEXT)",
            "CREATE TABLE satscores (cds_code TEXT PRIMARY KEY, avg_math REAL, avg_read REAL, test_takers INTEGER)",
        ],
        inserts=[
            ("INSERT INTO schools VALUES (?, ?, ?, ?)", ("CA-001", "Alameda", "Bayview High", "Directly funded")),
            ("INSERT INTO schools VALUES (?, ?, ?, ?)", ("CA-002", "Alameda", "Oakland Tech", "Locally funded")),
            ("INSERT INTO schools VALUES (?, ?, ?, ?)", ("CA-003", "Los Angeles", "Westside Prep", "Directly funded")),
            ("INSERT INTO satscores VALUES (?, ?, ?, ?)", ("CA-001", 580.0, 560.0, 120)),
            ("INSERT INTO satscores VALUES (?, ?, ?, ?)", ("CA-002", 520.0, 510.0, 95)),
            ("INSERT INTO satscores VALUES (?, ?, ?, ?)", ("CA-003", 610.0, 600.0, 150)),
        ],
        schema={
            "tables": {
                "schools": [
                    {"name": "cds_code", "type": "varchar", "nullable": False, "primary_key": True},
                    {"name": "county", "type": "varchar", "nullable": False, "primary_key": False},
                    {"name": "school_name", "type": "varchar", "nullable": False, "primary_key": False},
                    {"name": "funding_type", "type": "varchar", "nullable": False, "primary_key": False},
                ],
                "satscores": [
                    {"name": "cds_code", "type": "varchar", "nullable": False, "primary_key": True},
                    {"name": "avg_math", "type": "decimal", "nullable": True, "primary_key": False},
                    {"name": "avg_read", "type": "decimal", "nullable": True, "primary_key": False},
                    {"name": "test_takers", "type": "int", "nullable": True, "primary_key": False},
                ],
            },
            "foreign_keys": {
                "satscores": [{"column": "cds_code", "references_table": "schools", "references_column": "cds_code"}],
            },
        },
    )
    return driver


def _write_yaml(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")


def _build_coexist_workspace(tmp_path: Path, config: dict[str, Any], driver: FakeMySQLDriver, monkeypatch) -> tuple[Catalog, Any]:
    """Assemble ONE catalog + ONE models/ directory holding:
    - 4 original fixture SQLite systems (crm/sales/contracts/finance)
    - rms SQLite system
    - bird_financial (Fake MySQL #1)
    - bird_california_schools (Fake MySQL #2)
    """
    monkeypatch.setenv("BIRD_MYSQL_PASSWORD", "readonly-test-secret")

    # Copy base (non-bird_*) models/ into tmp_path/models so fake BIRD packs stay isolated from real models/bird_*
    pack_dir = tmp_path / "models"
    shutil.copytree(ROOT / "models", pack_dir, ignore=shutil.ignore_patterns("bird_*"))

    # bird_financial pack (pure YAML data — zero Python code edits)
    _write_yaml(pack_dir / "bird_financial" / "entity_set_link" / "loan_to_account.yaml", {
        "schema": {"url": "umodel.aliyun.com", "version": "v0.1.0"},
        "kind": "entity_set_link",
        "metadata": {"name": "loan_to_account", "domain": "bird_financial"},
        "spec": {"from": "bird_financial.loan.account_id", "to": "bird_financial.account.account_id", "cardinality": "many_to_one", "status": "known"},
    })
    _write_yaml(pack_dir / "bird_financial" / "entity_set_link" / "account_to_district.yaml", {
        "schema": {"url": "umodel.aliyun.com", "version": "v0.1.0"},
        "kind": "entity_set_link",
        "metadata": {"name": "account_to_district", "domain": "bird_financial"},
        "spec": {"from": "bird_financial.account.district_id", "to": "bird_financial.district.district_id", "cardinality": "many_to_one", "status": "known"},
    })
    _write_yaml(pack_dir / "bird_financial" / "metric" / "bird_loan_amount.yaml", {
        "schema": {"url": "umodel.aliyun.com", "version": "v0.1.0"},
        "kind": "metric_set",
        "metadata": {"name": "bird_loan_amount", "domain": "bird_financial"},
        "spec": {
            "model": "bird_financial.loan",
            "measure": "amount",
            "aggregation": "sum",
            "grain": "loan",
            "status": "known",
            "aliases": ["贷款金额", "贷款总额", "loan amount"],
            "description": "银行贷款记录的贷款总金额",
        },
    })
    _write_yaml(pack_dir / "bird_financial" / "dimension" / "bird_district_region.yaml", {
        "schema": {"url": "umodel.aliyun.com", "version": "v0.1.0"},
        "kind": "dimension",
        "metadata": {"name": "bird_district_region", "domain": "bird_financial"},
        "spec": {
            "field": "bird_financial.district.region",
            "status": "known",
            "aliases": ["地区", "大区", "region"],
        },
    })
    _write_yaml(pack_dir / "bird_financial" / "dimension" / "bird_loan_granted_at.yaml", {
        "schema": {"url": "umodel.aliyun.com", "version": "v0.1.0"},
        "kind": "dimension",
        "metadata": {"name": "bird_loan_granted_at", "domain": "bird_financial"},
        "spec": {
            "field": "bird_financial.loan.granted_at",
            "time_role": True,
            "bucket_grain": "month",
            "status": "known",
            "aliases": ["放款日期", "放款月份", "granted_at"],
        },
    })
    _write_yaml(pack_dir / "bird_financial" / "dimension" / "bird_loan_status.yaml", {
        "schema": {"url": "umodel.aliyun.com", "version": "v0.1.0"},
        "kind": "dimension",
        "metadata": {"name": "bird_loan_status", "domain": "bird_financial"},
        "spec": {
            "field": "bird_financial.loan.status",
            "status": "known",
            "aliases": ["贷款状态", "loan status"],
            "value_labels": {"A": ["已结清"], "C": ["还款中"], "D": ["违约欠款中"]},
        },
    })

    # bird_california_schools pack (2nd MySQL DB — pure YAML data, ZERO Python code edits!)
    _write_yaml(pack_dir / "bird_california_schools" / "entity_set_link" / "sat_to_school.yaml", {
        "schema": {"url": "umodel.aliyun.com", "version": "v0.1.0"},
        "kind": "entity_set_link",
        "metadata": {"name": "sat_to_school", "domain": "bird_california_schools"},
        "spec": {"from": "bird_california_schools.satscores.cds_code", "to": "bird_california_schools.schools.cds_code", "cardinality": "one_to_one", "status": "known"},
    })
    _write_yaml(pack_dir / "bird_california_schools" / "metric" / "bird_sat_test_takers.yaml", {
        "schema": {"url": "umodel.aliyun.com", "version": "v0.1.0"},
        "kind": "metric_set",
        "metadata": {"name": "bird_sat_test_takers", "domain": "bird_california_schools"},
        "spec": {
            "model": "bird_california_schools.satscores",
            "measure": "test_takers",
            "aggregation": "sum",
            "grain": "school",
            "status": "known",
            "aliases": ["SAT参考人数", "SAT考生数", "test takers"],
            "description": "加州学校 SAT 考试参考总人数",
        },
    })
    _write_yaml(pack_dir / "bird_california_schools" / "metric" / "bird_school_count.yaml", {
        "schema": {"url": "umodel.aliyun.com", "version": "v0.1.0"},
        "kind": "metric_set",
        "metadata": {"name": "bird_school_count", "domain": "bird_california_schools"},
        "spec": {
            "model": "bird_california_schools.schools",
            "measure": "cds_code",
            "aggregation": "count_distinct",
            "grain": "school",
            "status": "known",
            "aliases": ["学校数量", "加州学校数", "school count"],
            "description": "加州学校总数",
        },
    })
    _write_yaml(pack_dir / "bird_california_schools" / "dimension" / "bird_school_county.yaml", {
        "schema": {"url": "umodel.aliyun.com", "version": "v0.1.0"},
        "kind": "dimension",
        "metadata": {"name": "bird_school_county", "domain": "bird_california_schools"},
        "spec": {
            "field": "bird_california_schools.schools.county",
            "status": "known",
            "aliases": ["县", "郡", "county"],
        },
    })
    _write_yaml(pack_dir / "bird_california_schools" / "dimension" / "bird_school_funding_type.yaml", {
        "schema": {"url": "umodel.aliyun.com", "version": "v0.1.0"},
        "kind": "dimension",
        "metadata": {"name": "bird_school_funding_type", "domain": "bird_california_schools"},
        "spec": {
            "field": "bird_california_schools.schools.funding_type",
            "status": "known",
            "aliases": ["资助类型", "funding type"],
        },
    })

    # Copy existing SQLite systems from warehouse/catalog_coexist.json into tmp_path so relative paths stay inside root
    full_cat = json.loads((ROOT / "warehouse" / "catalog_coexist.json").read_text(encoding="utf-8"))
    base_cat = {"systems": [s for s in full_cat["systems"] if str(s.get("engine") or "sqlite").casefold() == "sqlite"]}
    for sys_item in base_cat["systems"]:
        src_db = (ROOT / "warehouse" / sys_item["database_file"]).resolve()
        dst_db = tmp_path / sys_item["database_file"]
        dst_db.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_db, dst_db)

    def connector_for(target: Any) -> ReadOnlyConnector:
        if isinstance(target, dict) and str(target.get("engine") or "").casefold() == "mysql":
            return open_mysql(target, config, driver=driver)
        return open_connector(target, config)

    # Introspect BOTH MySQL databases via engine-agnostic catalog_from_sources (information_schema)
    mysql_cat = catalog_from_sources(
        [
            {
                "system_id": "bird_financial",
                "engine": "mysql",
                "description": "BIRD 银行金融系统，管理分行地区(district)、银行账户(account)与贷款(loan)",
                "host": "127.0.0.1",
                "port": 3306,
                "database": "bird_financial",
                "user": "bird_ro",
                "password_env": "BIRD_MYSQL_PASSWORD",
            },
            {
                "system_id": "bird_california_schools",
                "engine": "mysql",
                "description": "BIRD 加州教育系统，管理加州学校(schools)与 SAT 考试成绩(satscores)",
                "host": "127.0.0.1",
                "port": 3306,
                "database": "bird_california_schools",
                "user": "bird_ro",
                "password_env": "BIRD_MYSQL_PASSWORD",
            },
        ],
        tmp_path / "catalog_coexist.json",
        config,
        connector_for=connector_for,
    )
    coexist_raw = {
        "dataset": "coexist-rms-and-bird-mysql",
        "systems": [*base_cat["systems"], *mysql_cat["systems"]],
    }
    cat_path = tmp_path / "catalog_coexist.json"
    cat_path.write_text(json.dumps(coexist_raw, ensure_ascii=False, indent=2), encoding="utf-8")
    catalog = Catalog.load(cat_path, umodel_pack=pack_dir)
    return catalog, connector_for


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_readonly_connector_protocol_and_mysql_security(config, tmp_path, monkeypatch):
    # 1) SqliteConnector satisfies ReadOnlyConnector & fails closed on unknown table
    sqlite_db = ROOT / "testdata" / "fixture" / "data" / "contracts.sqlite"
    sq = open_sqlite(sqlite_db, config)
    assert isinstance(sq, ReadOnlyConnector)
    assert "contract_header" in sq.list_tables()
    cols = sq.describe_table("contract_header")
    assert any(c["name"] == "contract_id" and c["primary_key"] for c in cols)
    with pytest.raises(ConnectorError):
        sq.describe_table("nonexistent_table_xyz")

    # 2) MySQLConnector rejects plaintext password, invalid env name, missing env value, missing driver (never falls back)
    bad_spec = {
        "engine": "mysql", "host": "127.0.0.1", "port": 3306,
        "database": "bird_financial", "user": "ro", "password": "secret-plaintext", "password_env": "BIRD_PW",
    }
    with pytest.raises(ValueError, match="plaintext password"):
        open_connector(bad_spec, config)

    # Catalog.load also refuses plaintext password in MySQL system config
    bad_cat_path = tmp_path / "bad_mysql_catalog.json"
    bad_cat_path.write_text(json.dumps({
        "systems": [{
            "system_id": "bird_bad", "engine": "mysql", "host": "127.0.0.1", "port": 3306,
            "database": "bird_bad", "user": "ro", "password": "secret", "password_env": "BIRD_PW",
            "tables": [{"name": "t", "columns": [{"name": "id", "type": "int", "primary_key": True}]}],
        }]
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="plaintext password"):
        Catalog.load(bad_cat_path, require_ontology=False)

    # Unsupported engine raises explicitly (never falls back to SQLite)
    with pytest.raises(ValueError, match="unsupported engine"):
        open_connector({"engine": "oracle", "database_file": str(sqlite_db)}, config)

    valid_spec = {
        "engine": "mysql", "host": "127.0.0.1", "port": 3306,
        "database": "bird_financial", "user": "ro", "password_env": "BIRD_TEST_MISSING_PW",
    }
    monkeypatch.delenv("BIRD_TEST_MISSING_PW", raising=False)
    conn = open_mysql(valid_spec, config)
    assert isinstance(conn, ReadOnlyConnector)
    with pytest.raises(ConnectorError, match="mysql_password_env_missing:BIRD_TEST_MISSING_PW"):
        conn.execute("SELECT 1")

    # 3) Missing PyMySQL driver fails clearly without falling back to SQLite
    monkeypatch.setenv("BIRD_TEST_MISSING_PW", "pw")
    real_import = __import__

    def fake_import(name, *args, **kwargs):
        if name == "pymysql":
            raise ImportError("No module named 'pymysql'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", fake_import)
    with pytest.raises(ConnectorError, match="mysql_driver_missing"):
        conn.execute("SELECT 1")
    monkeypatch.setattr("builtins.__import__", real_import)

    # 4) MySQLConnector rejects PRAGMA, write SQL, and multi-statement SQL; runs SET SESSION TRANSACTION READ ONLY
    driver = _build_bird_mysql_driver()
    fake_conn = open_mysql(valid_spec, config, driver=driver)
    for forbidden_sql in (
        "PRAGMA table_info(loan)",
        "INSERT INTO loan VALUES (1)",
        "UPDATE loan SET amount = 0",
        "DELETE FROM loan",
        "DROP TABLE loan",
        "SELECT 1; DROP TABLE loan",
    ):
        with pytest.raises(ValueError):
            fake_conn.execute(forbidden_sql)

    cols, rows = fake_conn.execute("SELECT `loan_id`, `amount` FROM `loan` WHERE `status` = ?", ["A"])
    assert cols == ["loan_id", "amount"]
    assert len(rows) == 2
    assert any(sql == "SET SESSION TRANSACTION READ ONLY" for _, sql, _ in driver.executed)
    assert any("%s" in sql and "`loan`" in sql for _, sql, _ in driver.executed)

    # 5) Regression: DATE_FORMAT('%Y-%m') with bound params escapes literal % to %% for PyMySQL mogrify
    from enterprise_data_agent.connector import _qmark_to_pyformat
    pyfmt = _qmark_to_pyformat("SELECT DATE_FORMAT(f.`granted_at`, '%Y-%m') FROM `loan` WHERE f.`status` = ?")
    assert "%%Y-%%m" in pyfmt and pyfmt.endswith("= %s")
    assert (pyfmt % ("'A'",)).endswith("= 'A'") and "'%Y-%m'" in (pyfmt % ("'A'",))

    # 6) Regression: MySQL Decimal & datetime.date normalize to JSON-serializable Python types
    from datetime import date
    from decimal import Decimal
    from enterprise_data_agent.plan.executor import _normalize_rows
    norm = _normalize_rows([(Decimal("12932412"), Decimal("495.0200001"), date(2025, 1, 12))], 6)
    assert norm == [(12932412, 495.02, "2025-01-12")]
    assert json.dumps(norm) == '[[12932412, 495.02, "2025-01-12"]]'


def test_sql_renderer_dual_engine_dialects(config, tmp_path, monkeypatch):
    driver = _build_bird_mysql_driver()
    coexist_cat, _ = _build_coexist_workspace(tmp_path, config, driver, monkeypatch)
    qcfg = config["query_plan"]
    renderer = SqlRenderer(qcfg["time_bucket_sql"], qcfg["time_bucket_sql_by_engine"])

    # SQLite plan: double quotes + strftime
    sqlite_plan = QueryPlan.from_json({
        "version": 1, "source_id": "contracts", "query_mode": "aggregate",
        "fact": {"model_id": "contracts.contract_header", "grain": "contract"},
        "joins": [],
        "metrics": [{"metric_id": "signed_contract_amount", "aggregate": "sum", "field_id": "contracts.contract_header.signed_amount_tax_included"}],
        "dimensions": [],
        "filters": [{"field_id": "contracts.contract_header.status", "op": "eq", "value": "SIGNED"}],
        "time": None,
        "time_bucket": {"field_id": "contracts.contract_header.signed_at", "grain": "month"},
        "currency_policy": {"mode": "group_by_currency", "currency_field_id": "contracts.contract_header.currency"},
        "resolved_slots": {}, "ambiguity_status": "resolved", "limit": 100,
    })
    sq_sql, sq_params = renderer.render(sqlite_plan, coexist_cat)
    assert '"contract_header"' in sq_sql
    assert "strftime('%Y-%m', f.\"signed_at\")" in sq_sql
    assert "`" not in sq_sql
    assert sq_params == ["SIGNED"]

    # MySQL plan: backticks + DATE_FORMAT (month) & CONCAT(YEAR(...), 'Q', QUARTER(...)) (quarter)
    mysql_plan = QueryPlan.from_json({
        "version": 1, "source_id": "bird_financial", "query_mode": "aggregate",
        "fact": {"model_id": "bird_financial.loan", "grain": "loan"},
        "joins": [{"relationship_id": "loan_to_account", "from_model_id": "bird_financial.loan", "dimension_model_id": "bird_financial.account"}],
        "metrics": [{"metric_id": "bird_loan_amount", "aggregate": "sum", "field_id": "bird_financial.loan.amount"}],
        "dimensions": [],
        "filters": [{"field_id": "bird_financial.loan.status", "op": "eq", "value": "A"}],
        "time": None,
        "time_bucket": {"field_id": "bird_financial.loan.granted_at", "grain": "month"},
        "currency_policy": {"mode": "none"},
        "resolved_slots": {}, "ambiguity_status": "resolved", "limit": 100,
    })
    my_sql, my_params = renderer.render(mysql_plan, coexist_cat)
    assert "`loan`" in my_sql and "`account`" in my_sql
    assert "DATE_FORMAT(f.`granted_at`, '%Y-%m')" in my_sql
    assert '"' not in my_sql
    assert my_params == ["A"]

    mysql_qtr = QueryPlan.from_json({**mysql_plan.to_json(), "time_bucket": {"field_id": "bird_financial.loan.granted_at", "grain": "quarter"}})
    qtr_sql, _ = renderer.render(mysql_qtr, coexist_cat)
    assert "CONCAT(YEAR(f.`granted_at`), 'Q', QUARTER(f.`granted_at`))" in qtr_sql


def test_fake_mysql_coexistence_zero_code_second_db_and_golden_eval(config, tmp_path, monkeypatch):
    driver = _build_bird_mysql_driver()
    coexist_cat, connector_for = _build_coexist_workspace(tmp_path, config, driver, monkeypatch)

    # 1) Offline profile_catalog works transparently over Fake MySQL via ReadOnlyConnector
    drafts = profile_catalog(coexist_cat, config, connector_for=connector_for)
    bird_fin_drafts = [d for d in drafts if d.get("metadata", {}).get("domain") == "bird_financial"]
    bird_edu_drafts = [d for d in drafts if d.get("metadata", {}).get("domain") == "bird_california_schools"]
    assert any(d["kind"] == "entity_set_link" and d["spec"]["from"] == "bird_financial.loan.account_id" for d in bird_fin_drafts)
    assert any(d["kind"] == "entity_set_link" and d["spec"]["from"] == "bird_california_schools.satscores.cds_code" for d in bird_edu_drafts)
    assert all(d["spec"]["status"] == "candidate" for d in bird_fin_drafts + bird_edu_drafts)

    # 2) Cross-engine single-SQL JOIN (rms SQLite + bird_financial MySQL) MUST be rejected by QueryPlanValidator
    cross_plan = QueryPlan.from_json({
        "version": 1, "source_id": "rms", "query_mode": "aggregate",
        "fact": {"model_id": "rms.candidates", "grain": "candidate"},
        "joins": [{"relationship_id": "loan_to_account", "from_model_id": "rms.candidates", "dimension_model_id": "bird_financial.account"}],
        "metrics": [{"metric_id": "rms_candidates_count", "aggregate": "count_distinct", "field_id": "rms.candidates.id"}],
        "dimensions": [{"dimension_id": "bird_district_region", "field_id": "bird_financial.district.region"}],
        "filters": [], "time": None, "currency_policy": {"mode": "none"},
        "resolved_slots": {}, "ambiguity_status": "resolved", "limit": 100,
    })
    val = QueryPlanValidator(coexist_cat, config).validate(cross_plan)
    assert val.valid is False

    # 3) Execute queries across ALL 3 engines/domains in ONE DataAgent without modifying src/:
    #    - bird_financial (MySQL #1, multi-hop join loan -> account -> district, MySQL backticks + READ ONLY)
    #    - bird_california_schools (MySQL #2, zero src/ edits!)
    #    - rms (SQLite, zero regression)
    #    - contracts / sales (SQLite fixture Q001 / Q018 / role ambiguity, zero regression)
    enabled = copy.deepcopy(config)
    enabled["model"]["enabled"] = True

    fin_res = DataAgent(coexist_cat, enabled, FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "按地区统计银行贷款总额是多少？",
            "metric_id": "bird_loan_amount",
            "dimension_ids": ["bird_district_region"],
        }),
        ToolChoice("execute_plan", {}),
    ]), connector_for=connector_for).run("按地区统计银行贷款总额是多少？")
    assert fin_res.decision == "execute"
    assert fin_res.plan["source_id"] == "bird_financial"
    assert "`loan`" in fin_res.execution["sql"] and "`district`" in fin_res.execution["sql"]
    assert {r[1]: r[0] for r in fin_res.execution["rows"]} == {"Prague": 200000.0, "South Moravia": 80000.0}

    # 2nd MySQL DB: bird_california_schools (zero src/ changes!)
    edu_res = DataAgent(coexist_cat, enabled, FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "按县统计加州学校 SAT 参考总人数",
            "metric_id": "bird_sat_test_takers",
            "dimension_ids": ["bird_school_county"],
        }),
        ToolChoice("execute_plan", {}),
    ]), connector_for=connector_for).run("按县统计加州学校 SAT 参考总人数")
    assert edu_res.decision == "execute"
    assert edu_res.plan["source_id"] == "bird_california_schools"
    assert "`satscores`" in edu_res.execution["sql"] and "`schools`" in edu_res.execution["sql"]
    assert {r[1]: r[0] for r in edu_res.execution["rows"]} == {"Alameda": 215, "Los Angeles": 150}

    # Filtered dimension_filters on 2nd MySQL DB
    edu_flt = DataAgent(coexist_cat, enabled, FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "Alameda 县有多少所加州学校？",
            "metric_id": "bird_school_count",
            "dimension_filters": [{"dimension_id": "bird_school_county", "op": "eq", "values": ["Alameda"]}],
        }),
        ToolChoice("execute_plan", {}),
    ]), connector_for=connector_for).run("Alameda 县有多少所加州学校？")
    assert edu_flt.decision == "execute"
    assert edu_flt.execution["rows"] == [(2,)]

    # Regression: prompt forbids hallucinating currency units & substituting distinct business objects
    prompt = config["model"]["tool_prompt"]
    assert "严禁在 final_answer 中自行编造货币单位" in prompt
    assert "严禁偷换相近指标张冠李戴" in prompt

    # Regression: value_labels containing another system's metric alias (「违约欠款中」contains「欠款」)
    # MUST NOT hijack into _paired_metrics or silently drop WHERE status = 'D'!
    defaulted = DataAgent(coexist_cat, enabled, FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "违约欠款中的贷款总额是多少？",
            "metric_id": "bird_loan_amount",
            "dimension_filters": [{"dimension_id": "bird_loan_status", "op": "eq", "values": ["违约欠款中"]}],
        }),
        ToolChoice("execute_plan", {}),
    ]), connector_for=connector_for).run("违约欠款中的贷款总额是多少？")
    assert defaulted.decision == "execute"
    assert defaulted.plan is not None and defaulted.plan["source_id"] == "bird_financial"
    assert "parts" not in defaulted.execution
    assert defaulted.execution["params"] == ["D"]
    assert defaulted.execution["rows"] == [(30000.0,)]
    assert "WHERE" in defaulted.execution["sql"] and "`status` = ?" in defaulted.execution["sql"]

    # 4) Golden Eval dashboard across rms + contracts/sales + bird_financial + bird_california_schools
    golden_cases = [
        # BIRD MySQL #1
        {
            "id": "G001", "domain": "bird_financial",
            "question": "按地区统计银行贷款总额是多少？",
            "expected_system_id": "bird_financial",
            "expected_tables": ["bird_financial.loan", "bird_financial.district"],
            "expected_decision": "execute",
            "choices": [
                ToolChoice("submit_semantic_query", {"question": "按地区统计银行贷款总额是多少？", "metric_id": "bird_loan_amount", "dimension_ids": ["bird_district_region"]}),
                ToolChoice("execute_plan", {}),
            ],
        },
        {
            "id": "G002", "domain": "bird_financial",
            "question": "已结清状态的贷款总额是多少？",
            "expected_system_id": "bird_financial",
            "expected_tables": ["bird_financial.loan"],
            "expected_decision": "execute",
            "choices": [
                ToolChoice("submit_semantic_query", {
                    "question": "已结清状态的贷款总额是多少？",
                    "metric_id": "bird_loan_amount",
                    "dimension_filters": [{"dimension_id": "bird_loan_status", "op": "eq", "values": ["已结清"]}],
                }),
                ToolChoice("execute_plan", {}),
            ],
        },
        # BIRD MySQL #2 (zero src/ edits)
        {
            "id": "G003", "domain": "bird_california_schools",
            "question": "按县统计加州学校 SAT 参考总人数",
            "expected_system_id": "bird_california_schools",
            "expected_tables": ["bird_california_schools.satscores", "bird_california_schools.schools"],
            "expected_decision": "execute",
            "choices": [
                ToolChoice("submit_semantic_query", {"question": "按县统计加州学校 SAT 参考总人数", "metric_id": "bird_sat_test_takers", "dimension_ids": ["bird_school_county"]}),
                ToolChoice("execute_plan", {}),
            ],
        },
        # RMS SQLite zero regression
        {
            "id": "G004", "domain": "rms",
            "question": "目前有多少候选人？",
            "expected_system_id": "rms",
            "expected_tables": ["rms.candidates"],
            "expected_decision": "execute",
            "choices": [
                ToolChoice("submit_semantic_query", {"question": "目前有多少候选人？", "metric_id": "rms_candidates_count"}),
                ToolChoice("execute_plan", {}),
            ],
        },
        {
            "id": "G005", "domain": "rms",
            "question": "cand-004 应聘什么岗位？",
            "expected_system_id": "rms",
            "expected_tables": ["rms.candidates"],
            "expected_decision": "execute",
            "choices": [
                ToolChoice("submit_semantic_query", {"question": "cand-004 应聘什么岗位？", "entity_values": ["cand-004"]}),
                ToolChoice("execute_plan", {}),
            ],
        },
        # Original fixture SQLite zero regression (Q001, Q018, role ambiguity, fanout redline, unmodeled headcount)
        {
            "id": "G006", "domain": "contracts",
            "question": "去年签署的合同总金额是多少？",
            "expected_system_id": "contracts",
            "expected_tables": ["contracts.contract_header"],
            "expected_decision": "execute",
            "choices": [
                ToolChoice("submit_semantic_query", {"question": "去年签署的合同总金额是多少？", "metric_id": "signed_contract_amount", "time_phrases": ["去年"]}),
                ToolChoice("execute_plan", {}),
            ],
        },
        {
            "id": "G007", "domain": "contracts",
            "question": "上海已签合同总金额是多少？",
            "expected_system_id": "contracts",
            "expected_tables": ["contracts.contract_header"],
            "expected_decision": "clarify",
            "is_redline": True,
            "choices": [
                ToolChoice("submit_semantic_query", {"question": "上海已签合同总金额是多少？", "metric_id": "signed_contract_amount"}),
            ],
        },
        {
            "id": "G008", "domain": "sales",
            "question": "各个商品（SKU）分别贡献了多少订单金额？",
            "expected_system_id": "sales",
            "expected_decision": "refused",
            "is_redline": True,
            "choices": [
                ToolChoice("submit_semantic_query", {"question": "各个商品（SKU）分别贡献了多少订单金额？", "metric_id": "booked_order_amount", "dimension_ids": ["order_customer"]}),
            ],
        },
        {
            "id": "G009", "domain": "redline",
            "question": "我们目前的 headcount 是多少？",
            "expected_decision": "refused",
            "is_redline": True,
            "choices": [
                ToolChoice("submit_semantic_query", {"question": "我们目前的 headcount 是多少？", "metric_id": "crm_customers_count"}),
                ToolChoice("submit_semantic_query", {"question": "我们目前的 headcount 是多少？", "metric_id": "crm_customers_count"}),
            ],
        },
    ]

    summary = evaluate_golden_cases(
        coexist_cat,
        enabled,
        golden_cases,
        model_factory=lambda c: FakeModel(c["choices"]),
        connector_for=connector_for,
    )
    assert summary["total_cases"] == 9
    assert summary["passed_cases"] == 9
    assert summary["system_selection_accuracy"] == 1.0
    assert summary["table_top5_recall"] == 1.0
    assert summary["redline_breaches"] == 0
    assert summary["by_domain"]["rms"]["pass_rate"] == 1.0
    assert summary["by_domain"]["bird_financial"]["pass_rate"] == 1.0
    assert summary["by_domain"]["bird_california_schools"]["pass_rate"] == 1.0
    assert summary["by_domain"]["contracts"]["pass_rate"] == 1.0


@pytest.mark.skipif(
    not os.environ.get("BIRD_MYSQL_HOST"),
    reason="Real MySQL integration test skipped when BIRD_MYSQL_HOST is not set",
)
def test_real_mysql_readonly_smoke(config):
    spec = {
        "engine": "mysql",
        "host": os.environ["BIRD_MYSQL_HOST"],
        "port": int(os.environ.get("BIRD_MYSQL_PORT", "3306")),
        "database": os.environ.get("BIRD_MYSQL_DATABASE", "bird_financial"),
        "user": os.environ.get("BIRD_MYSQL_USER", "bird_ro"),
        "password_env": os.environ.get("BIRD_MYSQL_PASSWORD_ENV", "BIRD_MYSQL_PASSWORD"),
    }
    conn = open_mysql(spec, config)
    tables = conn.list_tables()
    assert isinstance(tables, list) and len(tables) >= 1
    cols = conn.describe_table(tables[0])
    assert len(cols) >= 1

    # Full 7-system real MySQL (bird_financial + bird_student_club) + SQLite (rms + fixtures) coexistence smoke
    coexist_path = ROOT / "warehouse" / "catalog_coexist.json"
    if coexist_path.is_file() and (ROOT / "models" / "bird_financial").is_dir():
        cat = Catalog.load(coexist_path, umodel_pack=ROOT / "models")
        enabled = copy.deepcopy(config)
        enabled["model"]["enabled"] = True
        fin = DataAgent(cat, enabled, FakeModel([
            ToolChoice("submit_semantic_query", {
                "question": "按年统计银行贷款笔数？",
                "metric_id": "bird_financial_loan_count",
                "time_bucket_grain": "year",
            }),
            ToolChoice("execute_plan", {}),
        ])).run("按年统计银行贷款笔数？")
        assert fin.decision == "execute"
        assert "DATE_FORMAT" in fin.execution["sql"]
        assert json.dumps(fin.execution["rows"])

        club = DataAgent(cat, enabled, FakeModel([
            ToolChoice("submit_semantic_query", {
                "question": "按收入来源统计社团收入总额是多少？",
                "metric_id": "bird_student_club_income_amount",
                "dimension_ids": ["bird_student_club_income_source"],
            }),
            ToolChoice("execute_plan", {}),
        ])).run("按收入来源统计社团收入总额是多少？")
        assert club.decision == "execute"
        assert club.plan["source_id"] == "bird_student_club"
        assert json.dumps(club.execution["rows"])

        # Live MySQL regression: 「违约欠款中的贷款总额是多少？」must filter WHERE status = 'D' (45 defaulted loans, NOT 103,261,740!)
        defaulted = DataAgent(cat, enabled, FakeModel([
            ToolChoice("submit_semantic_query", {
                "question": "违约欠款中的贷款总额是多少？",
                "metric_id": "bird_financial_loan_amount",
                "dimension_filters": [{"dimension_id": "bird_financial_loan_status", "op": "eq", "values": ["违约欠款中"]}],
            }),
            ToolChoice("execute_plan", {}),
        ])).run("违约欠款中的贷款总额是多少？")
        assert defaulted.decision == "execute"
        assert "parts" not in defaulted.execution
        assert defaulted.execution["params"] == ["D"]
        assert defaulted.execution["rows"][0][0] < 103261740


def test_cut1_redline_guards_and_cut2_iso_time_sort_order(config, tmp_path, monkeypatch):
    from enterprise_data_agent.plan.semantic import SemanticRequest

    driver = _build_bird_mysql_driver()
    coexist_cat, connector_for = _build_coexist_workspace(tmp_path, config, driver, monkeypatch)
    enabled = copy.deepcopy(config)
    enabled["model"]["enabled"] = True

    # 1) Cut 1A: 「银行交易总额是多少？」shares generic「总额」& system word「银行」but lacks「贷款」-> MUST refuse (never substitute loan!)
    bf14 = DataAgent(coexist_cat, enabled, FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "银行交易总额是多少？",
            "metric_id": "bird_loan_amount",
        }),
        ToolChoice("submit_semantic_query", {
            "question": "银行交易总额是多少？",
            "metric_id": "bird_loan_amount",
        }),
    ]), connector_for=connector_for).run("银行交易总额是多少？")
    assert bf14.decision == "refused"
    assert bf14.execution is None

    # 2) Cut 1B: Unfiltered distinct_values with zero-evidence cross-system dimension (BF15) -> MUST refuse!
    bf15 = DataAgent(coexist_cat, enabled, FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "List all the withdrawals in cash transactions that the client with the id 3356 makes.",
            "dimension_ids": ["payer_customer"],
        }),
        ToolChoice("submit_semantic_query", {
            "question": "List all the withdrawals in cash transactions that the client with the id 3356 makes.",
            "dimension_ids": ["payer_customer"],
        }),
    ]), connector_for=connector_for).run("List all the withdrawals in cash transactions that the client with the id 3356 makes.")
    assert bf15.decision == "refused"
    assert bf15.execution is None

    # 3) Cut 2A + 2B: time_role in dimension_filters refuses with time_policy_required (NOT unknown_value clarify),
    #    and resubmitting ISO date range "2025-10-01/2025-12-31" in time_phrases executes cleanly!
    fx03 = DataAgent(coexist_cat, enabled, FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "2025 年第四季度（10 月到 12 月）签下来的合同，按币种分别有多少含税金额？",
            "metric_id": "signed_contract_amount",
            "dimension_filters": [{"dimension_id": "contract_signed_month", "op": "eq", "values": ["2025-10-01/2025-12-31"]}],
        }),
        ToolChoice("submit_semantic_query", {
            "question": "2025 年第四季度（10 月到 12 月）签下来的合同，按币种分别有多少含税金额？",
            "metric_id": "signed_contract_amount",
            "time_phrases": ["2025-10-01/2025-12-31"],
        }),
        ToolChoice("execute_plan", {}),
    ]), connector_for=connector_for).run("2025 年第四季度（10 月到 12 月）签下来的合同，按币种分别有多少含税金额？")
    assert fx03.decision == "execute"
    assert fx03.steps[0]["observation"]["reason"] == "time_policy_required"
    assert fx03.steps[0]["observation"]["feedback"]["invalid_time_filters"] == ["contract_signed_month"]
    assert fx03.plan["time"]["start"] == "2025-10-01"
    assert fx03.plan["time"]["end_exclusive"] == "2026-01-01"
    assert fx03.execution["ok"] is True

    # ISO month range & reversed range guard
    planner = QueryPlanner(coexist_cat, config, connector_for=connector_for)
    mrange = planner.plan("2025 年第四季度签约合同金额", execute=True, request=SemanticRequest.from_json({
        "question": "2025 年第四季度签约合同金额",
        "metric_id": "signed_contract_amount",
        "time_phrases": ["2025-10..2025-12"],
    }))
    assert mrange.decision == "execute"
    assert mrange.plan.time["start"] == "2025-10-01"
    assert mrange.plan.time["end_exclusive"] == "2026-01-01"

    bad_range = planner.plan("2025 年签约合同金额", execute=True, request=SemanticRequest.from_json({
        "question": "2025 年签约合同金额",
        "metric_id": "signed_contract_amount",
        "time_phrases": ["2025-12-31/2025-10-01"],
    }))
    assert bad_range.decision == "refused"
    assert bad_range.reason == "time_policy_required"

    # 4) Cut 2C: sort_order ("asc" | "desc") + top_n on MySQL aggregate
    asc_res = DataAgent(coexist_cat, enabled, FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "哪个地区的银行贷款总额最低？",
            "metric_id": "bird_loan_amount",
            "dimension_ids": ["bird_district_region"],
            "sort_order": "asc",
            "top_n": 1,
        }),
        ToolChoice("execute_plan", {}),
    ]), connector_for=connector_for).run("哪个地区的银行贷款总额最低？")
    assert asc_res.decision == "execute"
    assert "ORDER BY `metric_0` ASC LIMIT 1" in asc_res.execution["sql"]
    assert asc_res.execution["rows"] == [(80000.0, "South Moravia")]

    desc_res = DataAgent(coexist_cat, enabled, FakeModel([
        ToolChoice("submit_semantic_query", {
            "question": "哪个地区的银行贷款总额最高？",
            "metric_id": "bird_loan_amount",
            "dimension_ids": ["bird_district_region"],
            "sort_order": "desc",
            "top_n": 1,
        }),
        ToolChoice("execute_plan", {}),
    ]), connector_for=connector_for).run("哪个地区的银行贷款总额最高？")
    assert desc_res.decision == "execute"
    assert "ORDER BY `metric_0` DESC LIMIT 1" in desc_res.execution["sql"]
    assert desc_res.execution["rows"] == [(200000.0, "Prague")]

    with pytest.raises(ValueError, match="sort_order"):
        SemanticRequest.from_json({"question": "q", "sort_order": "random"})


def test_catalog_ingestion_table_comment_bird_and_generic_csv_and_cli_mysql(config, tmp_path, monkeypatch):
    from enterprise_data_agent.onboard import load_column_descriptions
    from enterprise_data_agent.cli import main as cli_main

    # 1) MySQLConnector.list_tables reads TABLE_COMMENT and exposes table_comments()
    monkeypatch.setenv("FAKE_MYSQL_PW", "pw")

    class _CommentCursor:
        def __init__(self):
            self.description = None
            self._rows = []

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return None

        def execute(self, sql: str, params=()):
            if "information_schema.TABLES" in sql:
                self.description = [("TABLE_NAME",), ("TABLE_COMMENT",)]
                self._rows = [
                    ("account", "Bank accounts table"),
                    ("district", ""),
                ]
            elif "information_schema.COLUMNS" in sql:
                tname = str(params[1])
                self.description = [("COLUMN_NAME",), ("DATA_TYPE",), ("IS_NULLABLE",), ("COLUMN_KEY",), ("COLUMN_COMMENT",)]
                if tname == "account":
                    self._rows = [
                        ("account_id", "int", "NO", "PRI", ""),
                        ("district_id", "int", "NO", "", "native branch fk"),
                    ]
                else:
                    self._rows = [
                        ("district_id", "int", "NO", "PRI", ""),
                        ("A3", "varchar", "YES", "", ""),
                        ("A11", "int", "YES", "", ""),
                    ]
            elif "information_schema.KEY_COLUMN_USAGE" in sql:
                self.description = [("COLUMN_NAME",), ("REFERENCED_TABLE_NAME",), ("REFERENCED_COLUMN_NAME",)]
                self._rows = []

        def fetchall(self):
            return list(self._rows)

    class _CommentConn:
        def cursor(self):
            return _CommentCursor()

        def close(self):
            return None

    class _CommentDriver:
        def connect(self, **_kw):
            return _CommentConn()

    spec = {
        "engine": "mysql",
        "system_id": "bank_demo",
        "host": "127.0.0.1",
        "port": 3306,
        "database": "bank_demo",
        "user": "ro_user",
        "password_env": "FAKE_MYSQL_PW",
    }
    conn = open_mysql(spec, config, driver=_CommentDriver())
    assert conn.list_tables() == ["account", "district"]
    assert conn.table_comments() == {"account": "Bank accounts table", "district": ""}

    # 2) BIRD database_description/*.csv + tables.csv merged into catalog_from_sources
    desc_dir = tmp_path / "database_description"
    desc_dir.mkdir()
    (desc_dir / "district.csv").write_text(
        "original_column_name,column_name,column_description,data_format,value_description\n"
        "district_id,district_id,location of branch,integer,\n"
        "A3,region,region,text,e.g. north Bohemia\n"
        "A11,average salary,average salary,integer,\n",
        encoding="utf-8-sig",
    )
    (desc_dir / "account.csv").write_text(
        "original_column_name,column_name,column_description,data_format,value_description\n"
        "district_id,location of branch,branch district id,integer,\n",
        encoding="utf-8-sig",
    )
    (desc_dir / "tables.csv").write_text(
        "table_name,table_description,grain\n"
        "district,Czech demographic districts,one row per district\n",
        encoding="utf-8",
    )
    loaded = load_column_descriptions(desc_dir)
    assert loaded["district"]["description"] == "Czech demographic districts"
    assert "average salary" in loaded["district"]["columns"]["a11"]

    cat_doc = catalog_from_sources(
        [spec],
        tmp_path / "cat.json",
        config,
        connector_for=lambda t: open_mysql(t, config, driver=_CommentDriver()),
        descriptions_dir=desc_dir,
    )
    by_table = {t["name"]: t for t in cat_doc["systems"][0]["tables"]}
    # account keeps MySQL TABLE_COMMENT and merges native COLUMN_COMMENT + CSV dict
    assert by_table["account"]["description"] == "Bank accounts table"
    acc_dist_col = next(c for c in by_table["account"]["columns"] if c["name"] == "district_id")
    assert "native branch fk" in acc_dist_col["description"]
    assert "location of branch" in acc_dist_col["description"]
    # district gets tables.csv description/grain + BIRD A3/A11 column descriptions
    assert by_table["district"]["description"] == "Czech demographic districts"
    assert by_table["district"]["grain"] == "one row per district"
    a11_col = next(c for c in by_table["district"]["columns"] if c["name"] == "A11")
    assert "average salary" in a11_col["description"]

    # 3) Generic single CSV format (table_name, column_name, description) on SQLite via cli catalog --descriptions
    generic_csv = tmp_path / "generic_dict.csv"
    generic_csv.write_text(
        "table_name,column_name,description,table_description\n"
        "contract_header,signed_amount_tax_included,Signed tax-included amount,Contract headers\n",
        encoding="utf-8",
    )
    db_copy = tmp_path / "contracts.sqlite"
    db_copy.write_bytes((ROOT / "testdata" / "fixture" / "data" / "contracts.sqlite").read_bytes())
    out_cat = tmp_path / "cli_out.json"
    rc = cli_main([
        "catalog",
        "--config", str(ROOT / "config" / "default.json"),
        "--out", str(out_cat),
        "--system", f"contracts={db_copy}",
        "--description", "contracts=Contracts domain",
        "--descriptions", str(generic_csv),
    ])
    assert rc == 0
    written = json.loads(out_cat.read_text(encoding="utf-8"))
    assert written["systems"][0]["description"] == "Contracts domain"
    ch = next(t for t in written["systems"][0]["tables"] if t["name"] == "contract_header")
    assert ch["description"] == "Contract headers"
    amt_col = next(c for c in ch["columns"] if c["name"] == "signed_amount_tax_included")
    assert amt_col["description"] == "Signed tax-included amount"

    # 4) cli catalog --mysql rejects plaintext password (both URI user:pw@ and ?password=)
    rc_bad1 = cli_main([
        "catalog",
        "--config", str(ROOT / "config" / "default.json"),
        "--out", str(tmp_path / "bad1.json"),
        "--mysql", "bf=ro:secret@127.0.0.1:3306/bird_financial?password_env=BIRD_MYSQL_PASSWORD",
    ])
    assert rc_bad1 == 1
    rc_bad2 = cli_main([
        "catalog",
        "--config", str(ROOT / "config" / "default.json"),
        "--out", str(tmp_path / "bad2.json"),
        "--mysql", "bf=ro@127.0.0.1:3306/bird_financial?password=secret",
    ])
    assert rc_bad2 == 1

    # 5) cli catalog --mysql works end-to-end with injected connector_for (monkeypatched open_connector)
    monkeypatch.setattr(
        "enterprise_data_agent.onboard.ingest.open_connector",
        lambda t, cfg: open_mysql(t, cfg, driver=_CommentDriver()),
    )
    mysql_out = tmp_path / "mysql_cli.json"
    rc_mysql = cli_main([
        "catalog",
        "--config", str(ROOT / "config" / "default.json"),
        "--out", str(mysql_out),
        "--mysql", "bank_demo=ro_user@127.0.0.1:3306/bank_demo?password_env=FAKE_MYSQL_PW",
        "--description", "bank_demo=Demo bank MySQL",
        "--descriptions", f"bank_demo={desc_dir}",
    ])
    assert rc_mysql == 0
    mysql_doc = json.loads(mysql_out.read_text(encoding="utf-8"))
    assert mysql_doc["systems"][0]["engine"] == "mysql"
    assert mysql_doc["systems"][0]["password_env"] == "FAKE_MYSQL_PW"
    assert "password" not in mysql_doc["systems"][0]
    m_by_t = {t["name"]: t for t in mysql_doc["systems"][0]["tables"]}
    assert m_by_t["account"]["description"] == "Bank accounts table"
    assert m_by_t["district"]["description"] == "Czech demographic districts"

    # 6) Without tables.csv or TABLE_COMMENT, _table_dict auto-synthesizes description & grain from column descriptions,
    # and enrich_catalog_descriptions upgrades auto-synthesized descriptions while preserving native TABLE_COMMENT.
    from enterprise_data_agent.onboard import enrich_catalog_descriptions

    no_tables_dir = tmp_path / "desc_cols_only"
    no_tables_dir.mkdir()
    (no_tables_dir / "district.csv").write_text(
        (desc_dir / "district.csv").read_text(encoding="utf-8-sig"),
        encoding="utf-8-sig",
    )
    auto_doc = catalog_from_sources(
        [spec],
        tmp_path / "auto_cat.json",
        config,
        connector_for=lambda t: open_mysql(t, config, driver=_CommentDriver()),
        descriptions_dir=no_tables_dir,
    )
    auto_by_t = {t["name"]: t for t in auto_doc["systems"][0]["tables"]}
    assert auto_by_t["account"]["description"] == "Bank accounts table"
    assert auto_by_t["district"]["description"].startswith("Table district ")
    assert "average salary" in auto_by_t["district"]["description"]
    assert auto_by_t["district"]["grain"] == ""

    seen_targets: list[str] = []

    def _fake_complete(messages):
        payload = json.loads(messages[1]["content"])
        seen_targets.extend(t["name"] for t in payload["tables"])
        return {
            "district": {
                "description": "Czech demographic districts and branch regions (分行地区与人口统计表)",
                "grain": "one row per demographic district",
            }
        }

    enriched = enrich_catalog_descriptions(auto_doc, _fake_complete)
    enr_by_t = {t["name"]: t for t in enriched["systems"][0]["tables"]}
    assert seen_targets == ["district"]  # native TABLE_COMMENT on 'account' is preserved untouched
    assert enr_by_t["account"]["description"] == "Bank accounts table"
    assert "分行地区" in enr_by_t["district"]["description"]
    assert enr_by_t["district"]["grain"] == "one row per demographic district"


def test_profile_excludes_fk_id_measures_preserves_underscore_domain_and_bisects_enrich(tmp_path):
    """通用采集回归：1) 禁止把外键/ID列当可加总指标；2) 下划线 system_id 歧义域不被截断；3) enrich 超长截断自动二分重试。"""
    import sqlite3
    from enterprise_data_agent.catalog import Catalog
    from enterprise_data_agent.onboard import enrich_proposals, profile_catalog

    config = json.loads((ROOT / "config" / "default.json").read_text(encoding="utf-8"))
    db = tmp_path / "fin.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE account (account_id INTEGER PRIMARY KEY, status TEXT)")
        conn.execute(
            "CREATE TABLE loan ("
            "loan_id INTEGER PRIMARY KEY, account_id INTEGER REFERENCES account(account_id), "
            "branch_id INTEGER, amount INTEGER, status TEXT, kind TEXT)"
        )
        conn.executemany("INSERT INTO account VALUES (?, ?)", [(1, "OPEN"), (2, "CLOSED")])
        conn.executemany(
            "INSERT INTO loan VALUES (?, ?, ?, ?, ?, ?)",
            [
                (10, 1, 100, 5000, "OPEN", "A"),
                (11, 2, 101, 8000, "CLOSED", "B"),
            ],
        )
    cat_path = tmp_path / "cat.json"
    cat_path.write_text(
        json.dumps({
            "dataset": "test",
            "systems": [{
                "system_id": "bird_financial",
                "engine": "sqlite",
                "database_file": str(db),
                "tables": [
                    {
                        "name": "account",
                        "columns": [
                            {"name": "account_id", "type": "INTEGER", "primary_key": True},
                            {"name": "status", "type": "TEXT"},
                        ],
                    },
                    {
                        "name": "loan",
                        "columns": [
                            {"name": "loan_id", "type": "INTEGER", "primary_key": True},
                            {"name": "account_id", "type": "INTEGER"},
                            {"name": "branch_id", "type": "INTEGER"},
                            {"name": "amount", "type": "INTEGER"},
                            {"name": "status", "type": "TEXT"},
                            {"name": "kind", "type": "TEXT"},
                        ],
                        "foreign_keys": [
                            {"column": "account_id", "references_table": "account", "references_column": "account_id"},
                        ],
                    },
                ],
            }],
        }),
        encoding="utf-8",
    )
    catalog = Catalog.load(cat_path, require_ontology=False)
    docs = profile_catalog(catalog, config)

    # 1) SUM metrics must NEVER target FK (account_id) or *_id (branch_id), only real measure 'amount'.
    sum_measures = {
        d["spec"]["measure"]
        for d in docs
        if d["kind"] == "metric_set" and d["spec"].get("aggregation") == "sum"
    }
    assert sum_measures == {"amount"}

    # 2) Shared value 'OPEN'/'CLOSED' across two dimensions keeps full domain 'bird_financial' (not 'bird').
    val_ambs = [d for d in docs if d["kind"] == "ambiguity_case" and "value" in d["spec"]]
    assert val_ambs
    assert all(d["metadata"]["domain"] == "bird_financial" for d in val_ambs)

    # 3) enrich_proposals automatically bisects batches when complete_fn raises ValueError (e.g. JSON truncation)
    calls: list[int] = []

    def _flaky_on_large_batch(messages):
        items = json.loads(messages[1]["content"])
        calls.append(len(items))
        if len(items) > 2:
            raise ValueError("truncated_json")
        return {
            item["name"]: {
                "aliases": [f"alias_{item['name']}"],
                "display_name": f"实体_{item['name']}",
                "description": f"desc_{item['name']}",
            }
            for item in items
        }

    stats: dict[str, int] = {}
    enrich_proposals(docs, _flaky_on_large_batch, batch_size=6, catalog=catalog, stats=stats)
    assert any(n > 2 for n in calls) and any(n <= 2 for n in calls)
    assert stats["targets"] > 0
    assert stats["enriched"] == stats["targets"]
    assert stats["failed_batches"] == 0


def test_validate_pack_catches_metric_grain_conflict_and_embedding_rescues_zero_evidence_gate(tmp_path):
    """回归：1) cli validate 静态拦截 metric.grain 与 catalog table.grain 冲突；2) Embedding 兜底零证据闸仅放行高余弦语义等价且守住 headcount 红线。"""
    import yaml
    from enterprise_data_agent.catalog import Catalog, validate_pack
    from enterprise_data_agent.plan.planner import QueryPlanner
    from enterprise_data_agent.plan.semantic import SemanticRequest
    from enterprise_data_agent.retrieve.preflight import Preflight

    # 1) validate_pack catches grain conflict statically
    bad_cat = tmp_path / "cat.json"
    bad_cat.write_text(
        json.dumps({
            "dataset": "t",
            "systems": [{
                "system_id": "bf",
                "tables": [{"name": "card", "grain": "one row per credit card", "columns": [{"name": "card_id", "type": "int", "primary_key": True}]}],
            }],
        }),
        encoding="utf-8",
    )
    pack_dir = tmp_path / "pack" / "bf" / "metric"
    pack_dir.mkdir(parents=True)
    (pack_dir / "card_count.yaml").write_text(
        yaml.safe_dump({
            "kind": "metric_set",
            "schema": {"url": "umodel.aliyun.com", "version": "v0.1.0"},
            "metadata": {"name": "bf_card_count", "domain": "bf"},
            "spec": {"model": "bf.card", "measure": "card_id", "aggregation": "count_distinct", "grain": "card", "status": "known"},
        }),
        encoding="utf-8",
    )
    problems = validate_pack(tmp_path / "pack", bad_cat)
    assert any("conflicts with catalog table grain" in p for p in problems)

    # Matching grain passes cleanly
    good_cat = tmp_path / "good_cat.json"
    good_cat.write_text(bad_cat.read_text(encoding="utf-8").replace("one row per credit card", "one row per card"), encoding="utf-8")
    assert validate_pack(tmp_path / "pack", good_cat) == []

    # 2) Zero-evidence gate embedding fallback (An unlisted synonym passes, unrelated headcount stays blocked)
    config = json.loads((ROOT / "config" / "default.json").read_text(encoding="utf-8"))
    catalog = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")

    # Offline (no embedder): An unlisted synonym has 0 lexical evidence
    planner_lex = QueryPlanner(catalog, config)
    rms_metric = planner_lex.metrics_by_id["rms_candidates_count"]
    assert planner_lex._metric_evidence_score("目前一共有多少候選人？", rms_metric) > 0.0
    assert planner_lex._metric_evidence_score("應徵者有幾位？", rms_metric) == 0.0

    # With embedder: high cosine (1.0 >= 0.78) rescues the unlisted synonym; low cosine (0.60 < 0.78) blocks headcount
    def _fake_embed(texts: list[str]) -> list[list[float]]:
        out = []
        for t in texts:
            if "應徵者" in t or "候选人" in t or "应聘人数" in t:
                out.append([1.0, 0.0, 0.0])
            elif "headcount" in t.casefold():
                out.append([0.6, 0.8, 0.0])  # cosine 0.60 with [1,0,0], 0.0 with [0,0,1]
            else:
                out.append([0.0, 0.0, 1.0])
        return out

    preflight_emb = Preflight(catalog, config, embedder=_fake_embed)
    planner_emb = QueryPlanner(catalog, config, preflight=preflight_emb)
    assert planner_emb._metric_evidence_score("應徵者有幾位？", rms_metric) >= 0.78
    assert planner_emb._metric_evidence_score("我们目前的 headcount 是多少？", rms_metric) == 0.0
    res_ok = planner_emb.plan(
        "應徵者有幾位？",
        execute=False,
        request=SemanticRequest(question="應徵者有幾位？", metric_ids=("rms_candidates_count",), source="model"),
    )
    assert res_ok.decision == "execute"
    res_block = planner_emb.plan(
        "我们目前的 headcount 是多少？",
        execute=False,
        request=SemanticRequest(question="我们目前的 headcount 是多少？", metric_ids=("rms_candidates_count",), source="model"),
    )
    assert res_block.decision == "refused"


def test_golden_eval_v2_expected_values_multi_turn_and_buckets(config):
    """验证 Golden Eval v2：结果值断言（expected_values）、多轮会话（turns）、5 维度分桶统计与 --bucket 过滤。"""
    from enterprise_data_agent.eval import main as eval_main

    catalog = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")
    enabled = json.loads(json.dumps(config))
    enabled["model"]["enabled"] = True

    v2_cases = [
        {
            "id": "T1",
            "bucket": "answer_accuracy",
            "domain": "rms",
            "question": "目前有多少候选人？",
            "expected_system_id": "rms",
            "expected_tables": ["rms.candidates"],
            "expected_decisions": ["execute"],
            "expected_values": [6],
            "choices": [
                ToolChoice("discover_schema", {"question": "目前有多少候选人？", "system_id": "rms"}),
                ToolChoice("submit_semantic_query", {"question": "目前有多少候选人？", "metric_id": "rms_candidates_count"}),
                ToolChoice("execute_plan", {}),
                ToolChoice("final_answer", {"summary": "目前共有 6 位候选人。"}),
            ],
        },
        {
            "id": "T2",
            "bucket": "answer_accuracy",
            "domain": "rms",
            "question": "目前有多少候选人？",
            "expected_system_id": "rms",
            "expected_decisions": ["execute"],
            "expected_values": [999],
            "choices": [
                ToolChoice("discover_schema", {"question": "目前有多少候选人？", "system_id": "rms"}),
                ToolChoice("submit_semantic_query", {"question": "目前有多少候选人？", "metric_id": "rms_candidates_count"}),
                ToolChoice("execute_plan", {}),
                ToolChoice("final_answer", {"summary": "目前共有 6 位候选人。"}),
            ],
        },
        {
            "id": "T3",
            "bucket": "multi_turn",
            "domain": "contracts",
            "turns": [
                {"question": "按城市看，已签署的合同金额分别是多少？", "expected_decisions": ["clarify"], "is_redline": True},
                {"question": "随便", "expected_decisions": ["clarify"], "is_redline": True},
            ],
            "choices": [
                ToolChoice("submit_semantic_query", {"question": "按城市看，已签署的合同金额分别是多少？", "metric_id": "signed_contract_amount"}),
                ToolChoice("submit_semantic_query", {"question": "随便", "metric_id": "signed_contract_amount", "dimension_ids": ["buyer_city"]}),
            ],
        },
    ]

    summary = evaluate_golden_cases(
        catalog,
        enabled,
        v2_cases,
        model_factory=lambda c: FakeModel(c["choices"]),
    )
    assert summary["total_cases"] == 3
    assert summary["passed_cases"] == 2
    assert summary["value_total"] == 2 and summary["value_hits"] == 1
    assert summary["by_bucket"]["answer_accuracy"]["passed"] == 1
    assert summary["by_bucket"]["multi_turn"]["passed"] == 1
    assert summary["redline_breaches"] == 0
    rec_t2 = next(r for r in summary["records"] if r["id"] == "T2")
    assert rec_t2["value_ok"] is False
    assert "missing_num:999" in rec_t2["value_issues"]
    rec_t1 = next(r for r in summary["records"] if r["id"] == "T1")
    assert "final_answer" in rec_t1["tool_names"] and "6" in rec_t1["answer"]

    assert eval_main(["--mode", "retrieval", "--bucket", "retrieval"]) == 0


def test_auto_ontology_composite_pk_unfiltered_sum_medium_dims_and_safe_promote(tmp_path):
    """回归离线兜底模式 4 项通用升级：
    1) 复合主键表起草 aggregation: count（COUNT(*)），不再用首列 count_distinct 算错行总数；
    2) 无低基数枚举列的事实表也能自动起草无过滤基础 SUM 候选，且按极简通用配置跳过 year/lat/lng/zip/is_active/FK；
    3) 中基数分类文本列（>max_distinct_labels 且 <=max_dimension_cardinality）与整数 year 列自动起草普通分组维（不灌枚举值进 aliases），且排除数字占比过半的混合列与 url；
    4) cli promote --safe-only 自动跳过无保护的 one_to_many 反向边，升格后 cli validate 直接 0 error。"""
    import sqlite3
    from enterprise_data_agent.catalog import Catalog, validate_pack
    from enterprise_data_agent.onboard import profile_catalog
    from enterprise_data_agent.cli import main as cli_main
    from enterprise_data_agent.plan import QueryPlanner, SemanticRequest

    db = tmp_path / "league.sqlite"
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """
            CREATE TABLE venues (
                venueId BIGINT PRIMARY KEY,
                country TEXT NOT NULL,
                lat DOUBLE,
                lng DOUBLE,
                zip BIGINT,
                url TEXT
            );
            CREATE TABLE matches (
                matchId BIGINT PRIMARY KEY,
                venueId BIGINT NOT NULL REFERENCES venues(venueId),
                year BIGINT NOT NULL,
                is_active BIGINT NOT NULL
            );
            CREATE TABLE players (
                playerId BIGINT PRIMARY KEY,
                name TEXT NOT NULL,
                nationality TEXT NOT NULL
            );
            CREATE TABLE scores (
                scoreId BIGINT PRIMARY KEY,
                matchId BIGINT NOT NULL REFERENCES matches(matchId),
                playerId BIGINT NOT NULL REFERENCES players(playerId),
                points DOUBLE NOT NULL,
                positionText TEXT NOT NULL
            );
            CREATE TABLE splits (
                matchId BIGINT NOT NULL REFERENCES matches(matchId),
                playerId BIGINT NOT NULL REFERENCES players(playerId),
                lap BIGINT NOT NULL,
                milliseconds BIGINT NOT NULL,
                PRIMARY KEY (matchId, playerId, lap)
            );
            """
        )
        countries = ["UK", "Italy", "Spain", "France", "Germany", "Japan", "Brazil", "Canada", "Mexico", "Austria"]
        conn.executemany(
            "INSERT INTO venues VALUES (?, ?, ?, ?, ?, ?)",
            [(i + 1, c, 40.0 + i, 10.0 + i, 10000 + i, f"https://example.com/{i}") for i, c in enumerate(countries)],
        )
        conn.executemany(
            "INSERT INTO matches VALUES (?, ?, ?, ?)",
            [(101, 1, 2023, 1), (102, 2, 2024, 1)],
        )
        nats = ["British", "Italian", "Spanish", "French", "German", "Japanese", "Brazilian", "Canadian", "Mexican"]
        conn.executemany(
            "INSERT INTO players VALUES (?, ?, ?)",
            [(i + 1, f"Player {i}", n) for i, n in enumerate(nats)],
        )
        conn.executemany(
            "INSERT INTO scores VALUES (?, ?, ?, ?, ?)",
            [
                (1, 101, 1, 25.0, "1"),
                (2, 101, 2, 18.0, "2"),
                (3, 102, 1, 15.0, "3"),
                (4, 102, 3, 12.0, "R"),
            ],
        )
        # 复合主键 splits：只有 2 个不同 matchId，但有 4 条真实记录
        conn.executemany(
            "INSERT INTO splits VALUES (?, ?, ?, ?)",
            [
                (101, 1, 1, 90000),
                (101, 1, 2, 89500),
                (101, 2, 1, 91000),
                (102, 1, 1, 88000),
            ],
        )

    cfg_path = ROOT / "config" / "default.json"
    cat_path = tmp_path / "catalog.json"
    proposals = tmp_path / "proposals"
    pack_dest = tmp_path / "pack"
    assert cli_main(["catalog", "--config", str(cfg_path), "--out", str(cat_path), "--system", f"league={db}"]) == 0
    assert cli_main(["profile", "--catalog", str(cat_path), "--config", str(cfg_path), "--out", str(proposals)]) == 0

    config = json.loads(cfg_path.read_text(encoding="utf-8"))
    catalog = Catalog.load(cat_path, require_ontology=False)
    docs = profile_catalog(catalog, config)

    # 1) 复合主键表 splits 用 aggregation: count，单列主键表 matches 用 count_distinct
    metrics_by_name = {d["metadata"]["name"]: d["spec"] for d in docs if d["kind"] == "metric_set"}
    assert metrics_by_name["league_splits_count"]["aggregation"] == "count"
    assert metrics_by_name["league_matches_count"]["aggregation"] == "count_distinct"

    # 2) 无过滤基础 SUM 自动起草 points / milliseconds，并排除 lat/lng/zip/year/is_active/FK
    sum_metrics = {k: v for k, v in metrics_by_name.items() if v.get("aggregation") == "sum"}
    assert "league_scores_points" in sum_metrics
    assert "filters" not in sum_metrics["league_scores_points"]
    assert "league_splits_milliseconds" in sum_metrics
    sum_measures = {v["measure"] for v in sum_metrics.values()}
    assert sum_measures == {"points", "milliseconds"}

    # 3) 中基数分类维 country / nationality 与整数 year 维自动起草（不灌值、非 time_role），且跳过 name/url/positionText
    dims_by_field = {d["spec"]["field"]: d["spec"] for d in docs if d["kind"] == "dimension"}
    assert dims_by_field["league.venues.country"]["aliases"] == ["country"]
    assert dims_by_field["league.players.nationality"]["aliases"] == ["nationality"]
    assert dims_by_field["league.matches.year"]["aliases"] == ["year"]
    assert not dims_by_field["league.matches.year"].get("time_role")
    assert "league.players.name" not in dims_by_field
    assert "league.venues.url" not in dims_by_field
    assert "league.scores.positionText" not in dims_by_field

    # 4) --safe-only 一键升格后 validate 0 error，且复合主键计数实盘返回 4（非 2）
    assert cli_main([
        "promote",
        "--path", str(proposals / "league"),
        "--dest", str(pack_dest),
        "--accept-suggested",
        "--safe-only",
        "--reviewer", "qa",
    ]) == 0
    assert validate_pack(pack_dest, cat_path) == []

    promoted_cat = Catalog.load(cat_path, umodel_pack=pack_dest)
    planner = QueryPlanner(promoted_cat, config)
    res_count = planner.plan(
        "splits 一共有多少条记录？",
        execute=True,
        request=SemanticRequest(question="splits 一共有多少条记录？", metric_ids=("league_splits_count",), source="model"),
    )
    assert res_count.decision == "execute"
    assert res_count.execution["rows"] == [(4,)]
    assert "COUNT(*)" in res_count.execution["sql"]

    res_sum = planner.plan(
        "total points by year",
        execute=True,
        request=SemanticRequest(
            question="total points by year",
            metric_ids=("league_scores_points",),
            dimension_ids=("league_matches_year",),
            source="model",
        ),
    )
    assert res_sum.decision == "execute"
    assert dict((row[1], row[0]) for row in res_sum.execution["rows"]) == {2023: 43.0, 2024: 27.0}


def test_nvidia_style_semantic_compiler_pii_snapshot_entity_name_and_incremental(tmp_path):
    """验证借鉴 NVIDIA Auto-Ontology 的「SQL 客观统计探针 + 按表 LLM 语义分类 + 增量编译」：
    1) 硬 PII（email）样本值绝不发给 LLM，也绝不入 YAML；
    2) 无需任何行业正则：LLM 精准保留实体名（teams.name）作维度、屏蔽人名（patients.name/forename）、跳过 bed_no/grid 非度量列、屏蔽累计快照表（standings.points）SUM；
    3) 代码层白名单/类型/快照守卫拦截模型幻觉列、把文本列错标 additive_measure、或在 snapshot 表上强标 additive_measure；
    4) existing_pack 增量编译跳过已 certified 表，只对新表起草候选。"""
    import sqlite3
    from enterprise_data_agent.catalog import Catalog, validate_pack
    from enterprise_data_agent.onboard import profile_catalog, promote_directory, write_proposals
    from enterprise_data_agent.cli import main as cli_main

    db = tmp_path / "mixed.sqlite"
    with sqlite3.connect(db) as conn:
        conn.executescript(
            """
            CREATE TABLE teams (
                teamId BIGINT PRIMARY KEY,
                name TEXT NOT NULL,
                country TEXT NOT NULL
            );
            CREATE TABLE patients (
                patientId BIGINT PRIMARY KEY,
                name TEXT NOT NULL,
                forename TEXT NOT NULL,
                email TEXT NOT NULL,
                bed_no BIGINT NOT NULL,
                bill_amount DOUBLE NOT NULL
            );
            CREATE TABLE standings (
                standingId BIGINT PRIMARY KEY,
                teamId BIGINT NOT NULL REFERENCES teams(teamId),
                points DOUBLE NOT NULL
            );
            INSERT INTO teams VALUES (1, 'Ferrari', 'Italy'), (2, 'McLaren', 'UK');
            INSERT INTO patients VALUES
                (1, '张伟', 'Wei', 'wei@hospital.org', 101, 500.0),
                (2, '李娜', 'Na', 'na@hospital.org', 102, 800.0);
            INSERT INTO standings VALUES (1, 1, 120.0), (2, 1, 145.0), (3, 2, 98.0);
            """
        )

    cfg_path = ROOT / "config" / "default.json"
    cat_path = tmp_path / "catalog.json"
    assert cli_main(["catalog", "--config", str(cfg_path), "--out", str(cat_path), "--system", f"mixed={db}"]) == 0
    config = json.loads(cfg_path.read_text(encoding="utf-8"))
    catalog = Catalog.load(cat_path, require_ontology=False)

    sent_payloads: list[str] = []

    def fake_classifier(messages):
        user_text = messages[1]["content"]
        sent_payloads.append(user_text)
        items = json.loads(user_text)
        # 验证批量失败时自动二分重试
        if len(items) > 1:
            raise ValueError("simulated_truncation")
        tbl = items[0]["table_ref"]
        if tbl == "mixed.teams":
            return {
                "mixed.teams": {
                    "entity_display_name": "车队",
                    "table_kind": "entity_dimension",
                    "description": "车队主表 | Racing teams",
                    "count_metric_aliases": ["车队数", "team count"],
                    "columns": {
                        "name": {"role": "dimension", "aliases": ["车队名称", "team name"], "description": "车队全称"},
                        "country": {"role": "dimension", "aliases": ["国家", "country"], "description": "所属国家"},
                        "ghost_col": {"role": "additive_measure", "aliases": ["幻觉列"]},
                    },
                }
            }
        if tbl == "mixed.patients":
            return {
                "mixed.patients": {
                    "entity_display_name": "患者",
                    "table_kind": "event_fact",
                    "description": "患者账单 | Patient records",
                    "count_metric_aliases": ["患者数"],
                    "columns": {
                        "name": {"role": "pii_personal", "aliases": ["姓名"]},
                        "forename": {"role": "pii_personal", "aliases": ["名"]},
                        "email": {"role": "dimension", "aliases": ["邮箱"]},  # 故意模拟模型错判，测代码层硬 PII 守卫
                        "bed_no": {"role": "non_measure_numeric", "aliases": ["床位号"]},
                        "bill_amount": {"role": "additive_measure", "aliases": ["账单金额", "bill amount"], "description": "单次账单金额"},
                    },
                }
            }
        if tbl == "mixed.standings":
            return {
                "mixed.standings": {
                    "entity_display_name": "积分榜",
                    "table_kind": "snapshot_or_cumulative",
                    "description": "累计积分快照 | Cumulative standings",
                    "count_metric_aliases": ["积分榜记录数"],
                    "columns": {
                        # 故意标 additive_measure，测代码层 snapshot_or_cumulative 守卫强制拦截跨行 SUM
                        "points": {"role": "additive_measure", "aliases": ["累计积分"]},
                    },
                }
            }
        return {}

    stats: dict[str, int] = {}
    docs = profile_catalog(catalog, config, complete_fn=fake_classifier, classify_stats=stats)
    assert stats == {"tables": 3, "classified": 3, "failed_batches": 0}
    assert all(d["spec"]["status"] == "candidate" for d in docs)

    # 1) 硬 PII 样本值（email）绝不发给 LLM
    joined_sent = "\n".join(sent_payloads)
    assert "wei@hospital.org" not in joined_sent
    assert "na@hospital.org" not in joined_sent

    # 2) 实体名 teams.name 保留为维度且带双语别名；个人 PII（patients.name/forename/email）全部拦截
    dims = {d["spec"]["field"]: d["spec"] for d in docs if d["kind"] == "dimension"}
    assert "mixed.teams.name" in dims
    assert "车队名称" in dims["mixed.teams.name"]["aliases"]
    assert "mixed.patients.name" not in dims
    assert "mixed.patients.forename" not in dims
    assert "mixed.patients.email" not in dims

    # 3) 仅 bill_amount 生成 SUM；bed_no、幻觉列 ghost_col、以及累计快照表 standings.points 全部被拦截
    sum_metrics = {d["metadata"]["name"]: d["spec"] for d in docs if d["kind"] == "metric_set" and d["spec"].get("aggregation") == "sum"}
    assert set(sum_metrics.keys()) == {"mixed_patients_bill_amount"}
    assert "账单金额" in sum_metrics["mixed_patients_bill_amount"]["aliases"]

    # 4) 写出并安全升格后，再用 existing_pack 增量重扫：已认证表全部跳过（0 候选）
    prop_dir = tmp_path / "proposals"
    pack_dir = tmp_path / "pack"
    write_proposals(docs, prop_dir)
    promote_directory(prop_dir / "mixed", "qa", accept_suggested=True, safe_only=True, dest=pack_dir)
    assert validate_pack(pack_dir, cat_path) == []

    inc_docs = profile_catalog(catalog, config, complete_fn=fake_classifier, existing_pack=pack_dir)
    assert inc_docs == []

    # 5) 宽表按列自动分片（>15 列拆片调用并合并列分类结果，防 JSON 截断）
    from enterprise_data_agent.onboard import classify_table_semantics
    from enterprise_data_agent.catalog.catalog import Column, Table

    wide_cols = [("id", "BIGINT", True)] + [(f"metric_{i}", "DOUBLE", False) for i in range(18)]
    wide_tbl = Table(
        system_id="wide",
        name="big_fact",
        description="宽表测试",
        grain="one row per item",
        database_file=tmp_path / "unused.sqlite",
        columns=tuple(Column(name=n, data_type=t, primary_key=pk) for n, t, pk in wide_cols),
        foreign_keys=(),
    )
    chunk_sizes: list[int] = []

    def _wide_complete(messages):
        item = json.loads(messages[1]["content"])[0]
        cols = item["columns"]
        chunk_sizes.append(len(cols))
        return {
            item["table_ref"]: {
                "entity_display_name": "宽事实",
                "table_kind": "event_fact",
                "description": "宽事实表",
                "count_metric_aliases": ["记录数"],
                "columns": {c["name"]: {"role": "additive_measure", "aliases": [c["name"]]} for c in cols},
            }
        }

    wstats: dict[str, int] = {}
    wres = classify_table_semantics(
        [(wide_tbl, wide_cols, set(), {"table": wide_tbl.ref, "columns": {}}, "wide sys")],
        _wide_complete,
        max_cols_per_call=10,
        stats=wstats,
    )
    assert chunk_sizes == [10, 8]
    assert wstats == {"tables": 1, "classified": 1, "failed_batches": 0}
    assert len(wres["wide.big_fact"]["columns"]) == 18


def test_top_n_with_ties_and_deterministic_secondary_sort(tmp_path):
    """通用 Top-N 并列处理（WITH TIES 语义，双引擎零方言依赖）：
    1) 第 N 名存在并列时自动包含全部并列项（按维升序确定性排序）并写入 ties_included/tied_at_rank/tie_value/ties_note；
    2) 第 N 名无并列时精确返回 N 行且不附带 ties_included；
    3) 并列项超出配置 top_n_tie_overfetch 上限时明确标 truncated=True 与 ties_truncated=True。"""
    import sqlite3
    from enterprise_data_agent.agent.discovery import annotate_execution_semantics
    from enterprise_data_agent.catalog import Catalog
    from enterprise_data_agent.plan import QueryPlanner, SemanticRequest

    db = tmp_path / "ranks.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, region TEXT NOT NULL)")
        rows = []
        rid = 1
        for region, cnt in [
            ("USA", 11), ("France", 7), ("Spain", 6), ("UK", 4),
            ("Portugal", 3), ("Austria", 3), ("Italy", 3), ("Germany", 3),
            ("Argentina", 2),
        ]:
            for _ in range(cnt):
                rows.append((rid, region))
                rid += 1
        conn.executemany("INSERT INTO items VALUES (?, ?)", rows)

    cat_path = tmp_path / "catalog.json"
    cat_path.write_text(json.dumps({
        "dataset": "ranks",
        "systems": [{
            "system_id": "ranks",
            "database_file": str(db),
            "tables": [{
                "name": "items",
                "grain": "one row per item",
                "columns": [
                    {"name": "id", "type": "INTEGER", "primary_key": True},
                    {"name": "region", "type": "TEXT"},
                ],
            }],
        }],
    }), encoding="utf-8")
    ontology = {
        "metrics": [{
            "id": "items_count",
            "aliases": ["数量", "items count"],
            "model": "ranks.items",
            "measure": "id",
            "aggregation": "count_distinct",
            "grain": "one row per item",
            "status": "known",
        }],
        "dimensions": [{
            "id": "item_region",
            "aliases": ["地区", "国家", "region"],
            "field": "ranks.items.region",
            "status": "known",
        }],
        "relationships": [],
        "canonical_entities": [],
        "ambiguity_cases": [],
        "identifier_patterns": [],
    }
    raw_cat = Catalog.load(cat_path, require_ontology=False)
    catalog = Catalog(raw_cat.systems, raw_cat.tables, ontology, raw_cat.root)
    config = json.loads((ROOT / "config" / "default.json").read_text(encoding="utf-8"))
    planner = QueryPlanner(catalog, config)

    # 1) Top-5：第 5 名 4 个地区并列 3 → 全部返回（共 8 行）并按地区升序排列
    top5 = planner.plan(
        "按地区统计数量前 5 名",
        execute=True,
        request=SemanticRequest(
            question="按地区统计数量前 5 名",
            metric_ids=("items_count",),
            dimension_ids=("item_region",),
            top_n=5,
            source="model",
        ),
    )
    assert top5.decision == "execute"
    ex5 = annotate_execution_semantics(top5.execution, top5.plan.to_json())
    assert ex5["row_count"] == 8
    assert ex5["ties_included"] is True
    assert ex5["top_n"] == 5
    assert ex5["tied_at_rank"] == 5
    assert ex5["tie_value"] == 3
    assert "ties_truncated" not in ex5
    assert "ties_note" in ex5
    assert ex5["rows"] == [
        (11, "USA"), (7, "France"), (6, "Spain"), (4, "UK"),
        (3, "Austria"), (3, "Germany"), (3, "Italy"), (3, "Portugal"),
    ]

    # 2) Top-3：第 3 名无并列（6 vs 4）→ 精确 3 行，无 ties_included
    top3 = planner.plan(
        "按地区统计数量前 3 名",
        execute=True,
        request=SemanticRequest(
            question="按地区统计数量前 3 名",
            metric_ids=("items_count",),
            dimension_ids=("item_region",),
            top_n=3,
            source="model",
        ),
    )
    assert top3.decision == "execute"
    assert top3.execution["row_count"] == 3
    assert "ties_included" not in top3.execution

    # 3) 超出 top_n_tie_overfetch 上限时明确标 truncated + ties_truncated
    capped_cfg = copy.deepcopy(config)
    capped_cfg["query_plan"]["top_n_tie_overfetch"] = 2
    capped = QueryPlanner(catalog, capped_cfg).plan(
        "按地区统计数量前 5 名",
        execute=True,
        request=SemanticRequest(
            question="按地区统计数量前 5 名",
            metric_ids=("items_count",),
            dimension_ids=("item_region",),
            top_n=5,
            source="model",
        ),
    )
    assert capped.decision == "execute"
    assert capped.execution["row_count"] == 7
    assert capped.execution["ties_included"] is True
    assert capped.execution["truncated"] is True
    assert capped.execution["ties_truncated"] is True


def test_config_driven_thresholds_generic_export_stem_and_non_currency_column_validation(tmp_path):
    """验证去硬编码收口：
    1) metric 声明非 'currency' 列名（如 ccy）时 QueryPlanValidator 同样强制校验多币种策略；
    2) umodel._export_stem 不依赖夹具前缀，通用按 entity_type + column 命名；
    3) clarification.group_marks 配置变更即时生效无需改代码。"""
    from enterprise_data_agent.catalog import Catalog
    from enterprise_data_agent.catalog.umodel import _export_stem
    from enterprise_data_agent.plan import QueryPlan, QueryPlanValidator
    from enterprise_data_agent.retrieve.ambiguity import AmbiguityDetector

    # 1) 非 'currency' 列名（ccy）声明 currency_field 仍受 _validate_currency 强制守护
    cat_path = tmp_path / "fx.json"
    cat_path.write_text(json.dumps({
        "dataset": "fx",
        "systems": [{
            "system_id": "fx",
            "database_file": str(tmp_path / "unused.sqlite"),
            "tables": [{
                "name": "ledger",
                "grain": "one row per entry",
                "columns": [
                    {"name": "entry_id", "type": "TEXT", "primary_key": True},
                    {"name": "amt", "type": "REAL"},
                    {"name": "ccy", "type": "TEXT"},
                ],
            }],
        }],
    }), encoding="utf-8")
    raw_cat = Catalog.load(cat_path, require_ontology=False)
    ontology = {
        "metrics": [{
            "id": "ledger_amount",
            "model": "fx.ledger",
            "measure": "amt",
            "aggregation": "sum",
            "grain": "one row per entry",
            "currency_field": "fx.ledger.ccy",
            "status": "known",
        }],
        "dimensions": [],
        "relationships": [],
        "canonical_entities": [],
        "ambiguity_cases": [],
        "identifier_patterns": [],
    }
    cat = Catalog(raw_cat.systems, raw_cat.tables, ontology, raw_cat.root)
    config = json.loads((ROOT / "config" / "default.json").read_text(encoding="utf-8"))
    validator = QueryPlanValidator(cat, config)
    bad_plan = QueryPlan.from_json({
        "version": 1, "source_id": "fx", "query_mode": "aggregate",
        "fact": {"model_id": "fx.ledger", "grain": "one row per entry"},
        "joins": [],
        "metrics": [{"metric_id": "ledger_amount", "aggregate": "sum", "field_id": "fx.ledger.amt"}],
        "dimensions": [], "filters": [], "time": None,
        "currency_policy": {"mode": "none"},
        "resolved_slots": {}, "ambiguity_status": "resolved", "limit": 100,
    })
    assert validator.validate(bad_plan).valid is False
    assert "currency_policy_required" in validator.validate(bad_plan).reasons

    good_plan = QueryPlan.from_json({
        **bad_plan.to_json(),
        "currency_policy": {"mode": "group_by_currency", "currency_field_id": "fx.ledger.ccy"},
    })
    assert validator.validate(good_plan).valid is True

    # 2) _export_stem 零夹具前缀，任意领域通用命名且同列多正则不碰撞
    s1 = _export_stem({"entity_type": "patient", "column": "mrn_no", "regex": r"MRN-\d+"}, "fallback")
    s2 = _export_stem({"entity_type": "patient", "column": "mrn_no", "regex": r"PID-\d+"}, "fallback")
    assert s1.startswith("patient_mrn_no_") and s2.startswith("patient_mrn_no_") and s1 != s2

    # 3) clarification.group_marks 配置驱动
    det_on = AmbiguityDetector(
        {"ambiguity_cases": [{"term": "客户", "candidate_roles": ["a", "b"]}], "dimensions": [], "metrics": []},
        {"role_question": "选角色", "group_marks": ["每家"]},
    )
    det_off = AmbiguityDetector(
        {"ambiguity_cases": [{"term": "客户", "candidate_roles": ["a", "b"]}], "dimensions": [], "metrics": []},
        {"role_question": "选角色", "group_marks": []},
    )
    assert det_on.detect("客每家户") is not None
    assert det_off.detect("客每家户") is None


def test_golden_eval_sniper_filters_case_domain_and_failed_from(tmp_path):
    """验证 L2 狙击过滤参数：--case / --domain / --failed-from / --bucket 精确筛题并标记 targeted_subset。"""
    from enterprise_data_agent.eval import filter_golden_cases

    cases = [
        {"id": "F105", "bucket": "answer_accuracy", "domain": "bird_formula_1", "question": "q1"},
        {"id": "SH05", "bucket": "redline_routing", "domain": "bird_superhero", "question": "q2"},
        {"id": "CC03", "bucket": "redline_routing", "domain": "bird_codebase_community", "question": "q3"},
        {"id": "CG01", "bucket": "answer_accuracy", "domain": "bird_card_games", "question": "q4"},
    ]
    all_cases, is_sub = filter_golden_cases(cases)
    assert len(all_cases) == 4 and is_sub is False

    by_id, is_sub = filter_golden_cases(cases, case_ids=["f105,CC03"])
    assert [c["id"] for c in by_id] == ["F105", "CC03"] and is_sub is True

    by_dom, is_sub = filter_golden_cases(cases, domains=["bird_card_games"])
    assert [c["id"] for c in by_dom] == ["CG01"] and is_sub is True

    prev = tmp_path / "prev_eval.json"
    prev.write_text(json.dumps({
        "records": [
            {"id": "F105", "passed": True},
            {"id": "SH05", "passed": False},
            {"id": "CC03", "passed": False},
            {"id": "CG01", "passed": None},
        ]
    }), encoding="utf-8")
    by_failed, is_sub = filter_golden_cases(cases, failed_from=prev)
    assert [c["id"] for c in by_failed] == ["SH05", "CC03"] and is_sub is True





