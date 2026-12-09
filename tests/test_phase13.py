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
