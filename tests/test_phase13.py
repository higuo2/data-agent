from __future__ import annotations
import json
import shutil
import sqlite3
from pathlib import Path
import yaml
from enterprise_data_agent.catalog import Catalog
from enterprise_data_agent.cli import main
from enterprise_data_agent.plan import QueryPlanner
from enterprise_data_agent.retrieve.linking import ExactEntityLinker

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "models"
CATALOG = ROOT / "testdata" / "fixture" / "catalog.json"
CONFIG = ROOT / "config" / "default.json"


def _write_catalog(path: Path, tables: list[str]) -> None:
    systems: dict[str, list[dict]] = {}
    for ref in tables:
        sid, name = ref.split(".")
        systems.setdefault(sid, []).append({
            "name": name,
            "columns": [{"name": "id", "type": "TEXT", "primary_key": True}],
        })
    path.write_text(json.dumps({
        "systems": [
            {"system_id": sid, "database_file": "data/unused.sqlite", "tables": items}
            for sid, items in systems.items()
        ]
    }), encoding="utf-8")


def _write_link(path: Path, *, status: str, cardinality: str = "one_to_many", extra: dict | None = None) -> None:
    spec = {
        "from": "sales.orders.order_id",
        "to": "sales.order_items.order_id",
        "cardinality": cardinality,
        "status": status,
    }
    spec.update(extra or {})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({
        "kind": "entity_set_link",
        "metadata": {"name": "sample_link", "domain": "sales"},
        "spec": spec,
    }, sort_keys=False), encoding="utf-8")


def test_profile_writes_only_candidates_outside_the_pack(tmp_path):
    before = {path: path.read_bytes() for path in PACK.rglob("*.yaml")}
    out = tmp_path / "proposals"
    code = main([
        "profile", "--catalog", str(CATALOG), "--config", str(CONFIG), "--out", str(out),
    ])
    assert code == 0
    assert {path: path.read_bytes() for path in PACK.rglob("*.yaml")} == before
    written = list(out.rglob("*.yaml"))
    assert written
    for path in written:
        assert yaml.safe_load(path.read_text(encoding="utf-8"))["spec"]["status"] == "candidate"
    assert main(["profile", "--catalog", str(CATALOG), "--config", str(CONFIG), "--out", str(tmp_path / "models")]) == 1


def test_promote_without_reviewer_leaves_the_file(tmp_path):
    path = tmp_path / "link.yaml"
    _write_link(path, status="candidate")
    original = path.read_text(encoding="utf-8")
    assert main(["promote", "--path", str(path), "--reviewer", "  "]) == 1
    assert path.read_text(encoding="utf-8") == original
    assert main(["promote", "--path", str(path), "--reviewer", "tester"]) == 0
    promoted = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert promoted["spec"]["status"] == "known"
    assert promoted["spec"]["cardinality"] == "one_to_many"
    assert promoted["metadata"]["reviewed_by"] == "tester"


def test_validate_accepts_the_fixture_pack():
    assert main(["validate", "--pack", str(PACK), "--catalog", str(CATALOG)]) == 0


def test_validate_rejects_a_bare_known_one_to_many(tmp_path, capsys):
    pack = tmp_path / "pack"
    link = pack / "sales" / "link" / "sample_link.yaml"
    catalog = tmp_path / "catalog.json"
    _write_catalog(catalog, ["sales.orders", "sales.order_items"])
    _write_link(link, status="known")
    assert main(["validate", "--pack", str(pack), "--catalog", str(catalog)]) == 1
    assert "sample_link.yaml" in capsys.readouterr().out

    _write_link(link, status="candidate")
    assert main(["validate", "--pack", str(pack), "--catalog", str(catalog)]) == 0


def test_validate_rejects_a_missing_table_and_a_missing_metric(tmp_path, capsys):
    pack = tmp_path / "pack"
    shutil.copytree(PACK, pack)
    metric = pack / "contracts" / "metric" / "signed_contract_amount.yaml"
    text = metric.read_text(encoding="utf-8")
    metric.write_text(text.replace("model: contracts.contract_header", "model: contracts.missing_table"), encoding="utf-8")
    assert main(["validate", "--pack", str(pack), "--catalog", str(CATALOG)]) == 1
    assert "signed_contract_amount.yaml" in capsys.readouterr().out

    metric.write_text(text, encoding="utf-8")
    rate = pack / "shared" / "metric" / "order_payment_rate.yaml"
    rate_text = rate.read_text(encoding="utf-8")
    rate.write_text(rate_text.replace("numerator: paid_order_amount", "numerator: missing_metric"), encoding="utf-8")
    assert main(["validate", "--pack", str(pack), "--catalog", str(CATALOG)]) == 1
    assert "order_payment_rate.yaml" in capsys.readouterr().out


def test_catalog_command_reads_sqlite_master(tmp_path):
    db = tmp_path / "data" / "warehouse.sqlite"
    db.parent.mkdir()
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE sku (sku_id TEXT PRIMARY KEY, name TEXT)")
        con.execute(
            "CREATE TABLE inventory (id INTEGER PRIMARY KEY AUTOINCREMENT, sku_id TEXT REFERENCES sku(sku_id))"
        )
    out = tmp_path / "catalog.json"
    code = main([
        "catalog",
        "--config", str(CONFIG),
        "--out", str(out),
        "--system", f"warehouse={db}",
    ])
    assert code == 0
    catalog = Catalog.load(out, require_ontology=False)
    assert [system["system_id"] for system in catalog.systems] == ["warehouse"]
    refs = {table.ref for table in catalog.tables}
    assert refs == {"warehouse.sku", "warehouse.inventory"}
    inventory = next(table for table in catalog.tables if table.name == "inventory")
    assert any(
        fk["column"] == "sku_id" and fk["references_table"] == "sku"
        for fk in inventory.foreign_keys
    )
    assert "sqlite_sequence" not in refs
    outside = tmp_path / "elsewhere" / "catalog.json"
    assert main([
        "catalog", "--config", str(CONFIG), "--out", str(outside), "--system", f"warehouse={db}",
    ]) == 1


def test_profile_drafts_metrics_roles_and_identifiers_without_executing(tmp_path):
    db = tmp_path / "data" / "deals.sqlite"
    db.parent.mkdir()
    with sqlite3.connect(db) as con:
        con.execute(
            "CREATE TABLE deals ("
            "id TEXT PRIMARY KEY, contract_number TEXT, status TEXT, "
            "signed_amount REAL, buyer_city TEXT, seller_city TEXT)"
        )
        con.executemany(
            "INSERT INTO deals VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("1", "SK-0001", "SIGNED", 10, "香港", "上海"),
                ("2", "SK-0002", "VOID", 5, "北京", "香港"),
            ],
        )
    catalog_path = tmp_path / "catalog.json"
    proposals = tmp_path / "proposals"
    assert main(["catalog", "--config", str(CONFIG), "--out", str(catalog_path), "--system", f"deals={db}"]) == 0
    assert main(["profile", "--catalog", str(catalog_path), "--config", str(CONFIG), "--out", str(proposals)]) == 0
    texts = [path.read_text(encoding="utf-8") for path in proposals.rglob("*.yaml")]
    joined = "\n".join(texts)
    assert "status='SIGNED'" in joined and "status='VOID'" in joined
    assert "value: 香港" in joined
    assert "SK\\-" in joined or "SK-" in joined
    assert all("status: candidate" in text for text in texts)

    catalog = Catalog.load(catalog_path, umodel_pack=proposals)
    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    planner = QueryPlanner(catalog, config)
    named = planner.plan("signed_amount 的金额是多少", execute=True)
    assert named.decision == "clarify" and named.execution is None
    signed = planner.plan("SIGNED 的金额是多少", execute=True)
    assert signed.decision == "refused" and signed.reason == "metric_not_certified"
    assert signed.execution is None
    city = planner.plan("香港的金额", execute=True)
    assert city.decision == "clarify" and city.execution is None
    hits = ExactEntityLinker(catalog, config=config).link("查 SK-0001", {"deals.deals"})
    assert hits and hits[0].value == "SK-0001" and hits[0].column == "contract_number"


def test_profile_drafts_count_time_attributes_fk_hint_and_enrich(tmp_path):
    from enterprise_data_agent.catalog import Catalog, enrich_proposals, profile_catalog
    from enterprise_data_agent.plan import QueryPlanner, SemanticRequest

    db = tmp_path / "billing.sqlite"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE accounts (
            account_id TEXT PRIMARY KEY,
            tier TEXT
        );
        CREATE TABLE bills (
            bill_id TEXT PRIMARY KEY,
            account_id TEXT REFERENCES accounts(account_id),
            issued_at DATE,
            as_of_date TEXT,
            amount REAL
        );
        INSERT INTO accounts VALUES ('A1', 'GOLD'), ('A2', 'SILVER'), ('A3', 'GOLD');
        INSERT INTO bills VALUES ('B1', 'A1', '2025-11-01', '2025-12-31', 100.0);
        INSERT INTO bills VALUES ('B2', 'A2', '2025-12-01', '2025-12-31', 200.0);
        """
    )
    conn.commit()
    conn.close()

    cat_path = tmp_path / "catalog.json"
    out_dir = tmp_path / "proposals"
    assert main(["catalog", "--config", str(CONFIG), "--out", str(cat_path), "--system", f"billing={db}"]) == 0
    assert main(["profile", "--catalog", str(cat_path), "--config", str(CONFIG), "--out", str(out_dir)]) == 0

    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    catalog = Catalog.load(cat_path, require_ontology=False)
    docs = profile_catalog(catalog, config)

    # 1) 主键 count_distinct 指标 + grain
    counts = {d["metadata"]["name"]: d["spec"] for d in docs if d["kind"] == "metric_set" and d["spec"].get("aggregation") == "count_distinct"}
    assert "billing_accounts_count" in counts
    assert counts["billing_accounts_count"]["measure"] == "account_id"
    assert counts["billing_accounts_count"]["grain"] == "one row per accounts"
    assert counts["billing_accounts_count"]["status"] == "candidate"

    # 2) 时间维（time_role）与快照维（snapshot_role）
    dims = {d["metadata"]["name"]: d["spec"] for d in docs if d["kind"] == "dimension"}
    assert dims["billing_bills_issued_at"].get("time_role") is True
    assert dims["billing_bills_as_of_date"].get("snapshot_role") is True

    # 3) 实体 attributes 与外键建议基数（仍保留安全默认 one_to_many）
    entities = {d["metadata"]["name"]: d["spec"] for d in docs if d["kind"] == "entity_set"}
    assert "tier" in entities["billing_accounts"]["attributes"]
    links = [d["spec"] for d in docs if d["kind"] == "entity_set_link"]
    assert links and links[0]["cardinality"] == "one_to_many"
    assert links[0]["suggested_cardinality"] == "many_to_one"

    # 4) 离线 enrich_proposals 只增别名与描述，绝不自动转正 status
    enriched = enrich_proposals(
        docs,
        lambda _msgs: {"billing_accounts_count": {"aliases": ["账户数"], "description": "独立账户总数"}},
    )
    acc_metric = next(d["spec"] for d in enriched if d["metadata"]["name"] == "billing_accounts_count")
    assert "账户数" in acc_metric["aliases"]
    assert acc_metric["description"] == "独立账户总数"
    assert acc_metric["status"] == "candidate"

    # 5) 未 promote 前拒绝聚合；promote 后立刻可执行并返回精确行数 3
    pack_cat = Catalog.load(cat_path, umodel_pack=out_dir)
    refused = QueryPlanner(pack_cat, config).plan(
        "有多少个 accounts？", execute=True,
        request=SemanticRequest.from_json({"question": "有多少个 accounts？", "metric_id": "billing_accounts_count"}),
    )
    assert refused.decision == "refused"
    assert refused.reason == "metric_not_certified"

    metric_yaml = out_dir / "billing" / "metric" / "billing_accounts_count.yaml"
    assert main(["promote", "--path", str(metric_yaml), "--reviewer", "tester"]) == 0
    promoted_cat = Catalog.load(cat_path, umodel_pack=out_dir)
    executed = QueryPlanner(promoted_cat, config).plan(
        "有多少个 accounts？", execute=True,
        request=SemanticRequest.from_json({"question": "有多少个 accounts？", "metric_id": "billing_accounts_count"}),
    )
    assert executed.decision == "execute"
    assert executed.execution["rows"] == [(3,)]
