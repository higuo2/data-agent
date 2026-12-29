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
            "columns": [
                {"name": "id", "type": "TEXT", "primary_key": True},
                {"name": "order_id", "type": "TEXT"},
            ],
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
    coexist_bird = ROOT / "testdata" / "catalog_coexist_bird_mysql.json"
    coexist_rms = ROOT / "testdata" / "catalog_with_rms.json"
    if (PACK / "bird_financial").is_dir() and coexist_bird.is_file():
        target = coexist_bird
    elif (PACK / "rms").is_dir() and coexist_rms.is_file():
        target = coexist_rms
    else:
        target = CATALOG
    assert main(["validate", "--pack", str(PACK), "--catalog", str(target)]) == 0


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
    from enterprise_data_agent.plan import SemanticRequest
    planner = QueryPlanner(catalog, config)
    named = planner.plan("signed_amount 的金额是多少", execute=True, request=SemanticRequest(question="signed_amount 的金额是多少", source="model"))
    assert named.decision == "clarify" and named.execution is None
    signed = planner.plan(
        "SIGNED 的金额是多少",
        execute=True,
        request=SemanticRequest(question="SIGNED 的金额是多少", metric_ids=("deals_deals_signed_amount_signed",), source="model"),
    )
    assert signed.decision == "refused" and signed.reason == "metric_not_certified"
    assert signed.execution is None
    city = planner.plan("香港的金额", execute=True, request=SemanticRequest(question="香港的金额", source="model"))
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


def test_auto_ontology_upgrades_pk_identifier_pii_filter_bidirectional_and_batch_promote(tmp_path):
    """验证对标 NVIDIA auto-ontology 的 6 项升级：
    1) exclude_table_patterns 排除 _tmp/_bak 表；
    2) 主键列也能抽样识别 cand-001 编号正则；
    3) PII/非分类列（email/name）不生成维度；
    4) 外键（含无物理 FK 的隐式推断）起草双向边，子表 FK=PK 时精确建议 one_to_one；
    5) enrich_proposals 携带 catalog 注释并覆盖 entity_set 与 entity_set_link；
    6) cli promote 支持目录批量升格 + --accept-suggested + --dest 归位。"""
    from enterprise_data_agent.catalog import Catalog, enrich_proposals, profile_catalog

    db = tmp_path / "hr.sqlite"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE candidates (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            email TEXT NOT NULL,
            contact_info TEXT,
            position TEXT NOT NULL,
            status TEXT NOT NULL
        );
        CREATE TABLE resumes (
            candidate_id TEXT PRIMARY KEY REFERENCES candidates(id),
            resume_text TEXT NOT NULL
        );
        CREATE TABLE interviews (
            interview_id TEXT PRIMARY KEY,
            candidate_id TEXT NOT NULL,
            round TEXT NOT NULL
        );
        CREATE TABLE candidates_bak (id TEXT PRIMARY KEY);
        INSERT INTO candidates VALUES
            ('cand-001', '张伟', 'zw@example.com', 'a@corp.com', '前端工程师', 'APPLIED'),
            ('cand-002', '李娜', 'ln@example.com', 'b@corp.com', '后端工程师', 'HIRED');
        INSERT INTO resumes VALUES
            ('cand-001', 'React 5年'),
            ('cand-002', 'Java 8年');
        INSERT INTO interviews VALUES
            ('INT-001', 'cand-001', '一面'),
            ('INT-002', 'cand-002', '终面');
        """
    )
    conn.commit()
    conn.close()

    cat_path = tmp_path / "catalog.json"
    out_dir = tmp_path / "proposals"
    pack_dest = tmp_path / "target_models"
    assert main(["catalog", "--config", str(CONFIG), "--out", str(cat_path), "--system", f"hr={db}"]) == 0

    cat_doc = json.loads(cat_path.read_text(encoding="utf-8"))
    tbl_names = {t["name"] for t in cat_doc["systems"][0]["tables"]}
    assert "candidates_bak" not in tbl_names
    cat_doc["systems"][0]["description"] = "招聘管理系统"
    for tbl in cat_doc["systems"][0]["tables"]:
        if tbl["name"] == "candidates":
            tbl["description"] = "候选人主表"
            for col in tbl["columns"]:
                if col["name"] == "position":
                    col["description"] = "应聘职位"
    cat_path.write_text(json.dumps(cat_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    config = json.loads(CONFIG.read_text(encoding="utf-8"))
    catalog = Catalog.load(cat_path, require_ontology=False)
    docs = profile_catalog(catalog, config)

    # 1) 主键 cand-001 识别为 identifier_pattern；子表外键列（resumes/interviews.candidate_id）不重复产出编号正则
    id_pats = [d["spec"] for d in docs if d["kind"] == "identifier_pattern"]
    assert any(p["table"] == "hr.candidates" and p["column"] == "id" and "cand" in p["regex"] for p in id_pats)
    assert not any(p["column"] == "candidate_id" for p in id_pats)

    # 2) email / name / 含 @ 值的 contact_info 不生成维度；position / status 正常生成
    dim_fields = {d["spec"]["field"] for d in docs if d["kind"] == "dimension"}
    assert "hr.candidates.position" in dim_fields and "hr.candidates.status" in dim_fields
    assert "hr.candidates.email" not in dim_fields
    assert "hr.candidates.name" not in dim_fields
    assert "hr.candidates.contact_info" not in dim_fields

    # 3) 物理外键生成双向边且 resumes(PK=FK) 建议 one_to_one；无物理 FK 的 interviews.candidate_id 自动推断
    links = {(d["spec"]["from"], d["spec"]["to"]): d["spec"] for d in docs if d["kind"] == "entity_set_link"}
    assert links[("hr.resumes.candidate_id", "hr.candidates.id")]["suggested_cardinality"] == "one_to_one"
    assert links[("hr.candidates.id", "hr.resumes.candidate_id")]["suggested_cardinality"] == "one_to_one"
    assert links[("hr.interviews.candidate_id", "hr.candidates.id")]["inferred_fk"] is True
    assert links[("hr.interviews.candidate_id", "hr.candidates.id")]["suggested_cardinality"] == "many_to_one"
    assert ("hr.candidates.id", "hr.interviews.candidate_id") in links

    # 4) enrich_proposals 接收 catalog 描述并覆盖 entity_set 与 entity_set_link
    captured: list[str] = []

    def fake_complete(messages):
        captured.append(messages[1]["content"])
        return {
            "hr_candidates": {"display_name": "候选人", "description": "招聘候选人实体"},
            "hr_candidates_to_resumes": {"aliases": ["简历", "简历原文"], "description": "候选人关联简历"},
            "hr_candidates_position": {"aliases": ["应聘职位", "岗位"], "description": "候选人应聘职位"},
        }

    enriched = enrich_proposals(docs, fake_complete, catalog=catalog)
    assert any("应聘职位" in chunk and "招聘管理系统" in chunk for chunk in captured)
    cand_ent = next(d for d in enriched if d["metadata"]["name"] == "hr_candidates")
    assert cand_ent["spec"]["display_name"] == "候选人"
    assert cand_ent["spec"]["status"] == "candidate"
    rev_link = next(d for d in enriched if d["metadata"]["name"] == "hr_candidates_to_resumes")
    assert "简历" in rev_link["spec"]["aliases"]

    # 5) 写出草案后，目录批量 promote + --accept-suggested + --dest 一步归位并通过 validate
    assert main(["profile", "--catalog", str(cat_path), "--config", str(CONFIG), "--out", str(out_dir)]) == 0
    # 删除反向无 fanout_warning 的 one_to_many 边（interviews 为 1:N，人审按规则不盲目升格为裸 one_to_many）
    (out_dir / "hr" / "link" / "hr_candidates_to_interviews.yaml").unlink()
    assert main([
        "promote",
        "--path", str(out_dir / "hr"),
        "--dest", str(pack_dest),
        "--accept-suggested",
        "--reviewer", "qa",
    ]) == 0
    assert main(["validate", "--pack", str(pack_dest), "--catalog", str(cat_path)]) == 0
    promoted_rev = yaml.safe_load((pack_dest / "hr" / "link" / "hr_candidates_to_resumes.yaml").read_text(encoding="utf-8"))
    assert promoted_rev["spec"]["status"] == "known"
    assert promoted_rev["spec"]["cardinality"] == "one_to_one"
    assert promoted_rev["metadata"]["reviewed_by"] == "qa"
