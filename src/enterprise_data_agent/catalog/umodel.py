# UModel pack 加载：把 YAML 模型包转成现有 ontology dict，不执行 SPL。
# 对象图计划生成读的是合并后的 ontology relationship 边。
from __future__ import annotations
import copy
import hashlib
import json
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError as exc:  # pragma: no cover - exercised when PyYAML is missing
    raise ImportError("PyYAML is required to load UModel packs") from exc

_KIND_BUCKET = {
    "entity_set": "canonical_entities",
    "entity_set_link": "relationships",
    "metric_set": "metrics",
    "dimension": "dimensions",
    "ambiguity_case": "ambiguity_cases",
    "identifier_pattern": "identifier_patterns",
}
_SKIP_SPEC = {"src", "dest"}
_LIST_KEYS = (
    "canonical_entities",
    "relationships",
    "metrics",
    "dimensions",
    "ambiguity_cases",
    "identifier_patterns",
)


def load_pack(pack_dir: Path) -> dict[str, list[dict[str, Any]]]:
    root = Path(pack_dir)
    if not root.is_dir():
        raise ValueError(f"UModel pack is not a directory: {pack_dir}")
    buckets: dict[str, list[dict[str, Any]]] = {key: [] for key in _LIST_KEYS}
    paths = sorted(root.rglob("*.yaml")) + sorted(root.rglob("*.yml"))
    if not paths:
        raise ValueError(f"UModel pack contains no YAML files: {pack_dir}")
    seen: set[Path] = set()
    for path in paths:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        obj = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(obj, dict):
            raise ValueError(f"{path}: pack object must be a mapping")
        kind = obj.get("kind")
        if kind not in _KIND_BUCKET:
            raise ValueError(f"{path}: unsupported kind {kind!r}")
        metadata = obj.get("metadata")
        if not isinstance(metadata, dict) or not str(metadata.get("name") or "").strip():
            raise ValueError(f"{path}: metadata.name is required")
        spec = obj.get("spec")
        if spec is None:
            spec = {}
        if not isinstance(spec, dict):
            raise ValueError(f"{path}: spec must be a mapping")
        buckets[_KIND_BUCKET[str(kind)]].append(_to_ontology_item(str(kind), metadata, spec))
    _validate_metric_choices(buckets["ambiguity_cases"], buckets["metrics"])
    return buckets


def _validate_metric_choices(cases, metrics):
    known = {m["id"] for m in metrics if m.get("status") == "known"}
    assigned = set()
    for case in cases:
        if "metric_choices" not in case:
            continue
        groups = case["metric_choices"]
        if (case.get("status") != "known" or not isinstance(groups, dict)
                or len(groups) < 2 or not str(case.get("term") or "").strip()):
            raise ValueError("metric_choices requires a known named group of at least two metrics")
        seen = set()
        for mid, labels in groups.items():
            if mid not in known or mid in assigned:
                raise ValueError(f"metric_choices: unknown, uncertified or repeated metric {mid}")
            if not isinstance(labels, list) or not labels:
                raise ValueError(f"metric_choices: missing labels for {mid}")
            for label in labels:
                if not isinstance(label, str) or not label.strip() or label.strip().casefold() in seen:
                    raise ValueError(f"metric_choices: empty or duplicate label for {mid}")
                seen.add(label.strip().casefold())
            assigned.add(mid)


def merge_ontology(base: dict[str, Any], overlay: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key in _LIST_KEYS:
        merged[key] = _merge_list(list(merged.get(key) or []), list(overlay.get(key) or []), key)
    return merged


_PACK_SCHEMA = {"url": "umodel.aliyun.com", "version": "v0.1.0"}
_EXPORT_KIND = {
    "canonical_entities": "entity_set",
    "relationships": "entity_set_link",
    "metrics": "metric_set",
    "dimensions": "dimension",
    "ambiguity_cases": "ambiguity_case",
    "identifier_patterns": "identifier_pattern",
}
_KIND_DIR = {
    "entity_set": "entity_set",
    "entity_set_link": "link",
    "metric_set": "metric",
    "dimension": "dimension",
    "ambiguity_case": "constraint",
    "identifier_pattern": "identifier",
}


def export_missing(ontology: dict[str, Any], pack_dir: Path) -> list[Path]:
    """把 JSON 里还没有的对象写成 YAML。已有文件不覆盖。"""
    root = Path(pack_dir)
    root.mkdir(parents=True, exist_ok=True)
    existing = load_pack(root) if any(root.rglob("*.yaml")) or any(root.rglob("*.yml")) else {key: [] for key in _LIST_KEYS}
    written: list[Path] = []
    for bucket, kind in _EXPORT_KIND.items():
        have = {_item_key(bucket, item) for item in existing.get(bucket) or []}
        for item in ontology.get(bucket) or []:
            if not isinstance(item, dict):
                continue
            key = _item_key(bucket, item)
            if not key or key in have:
                continue
            path = _export_path(root, kind, item, key)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(_dump_pack_object(kind, item, key), encoding="utf-8")
            written.append(path)
            have.add(key)
    return written


def _export_path(root: Path, kind: str, item: dict[str, Any], key: str) -> Path:
    domain = _domain_of(item) or "shared"
    stem = _safe_stem(_export_stem(item, key))
    return root / domain / _KIND_DIR[kind] / f"{stem}.yaml"


def _export_stem(item: dict[str, Any], key: str) -> str:
    if item.get("id"):
        return str(item["id"])
    if item.get("value"):
        return str(item["value"])
    if item.get("term"):
        return str(item["term"])
    entity = str(item.get("entity_type") or "").strip()
    column = str(item.get("column") or "").strip()
    regex = str(item.get("regex") or "").strip()
    base = f"{entity}_{column}" if (entity and column and entity != column) else (entity or column or key)
    if regex:
        digest = hashlib.sha1(regex.encode("utf-8")).hexdigest()[:6]
        return f"{base}_{digest}"
    return base


def _domain_of(item: dict[str, Any]) -> str:
    for field in ("model", "field", "from", "canonical_key", "table"):
        text = str(item.get(field) or "")
        if "." in text:
            return text.split(".", 1)[0]
    return ""


def _safe_stem(name: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in name.strip())
    cleaned = cleaned.strip("_")
    if not cleaned:
        raise ValueError("pack object name is empty")
    return cleaned[:80]


def _dump_pack_object(kind: str, item: dict[str, Any], key: str) -> str:
    spec = {k: copy.deepcopy(v) for k, v in item.items() if k != "id"}
    name = str(item.get("id") or "").strip() or _safe_stem(key)
    domain = _domain_of(item) or "shared"
    doc = {
        "kind": kind,
        "schema": dict(_PACK_SCHEMA),
        "metadata": {"name": name, "domain": domain},
        "spec": spec,
    }
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False)


def _to_ontology_item(kind: str, metadata: dict[str, Any], spec: dict[str, Any]) -> dict[str, Any]:
    body = {k: copy.deepcopy(v) for k, v in spec.items() if k not in _SKIP_SPEC}
    if kind in {"ambiguity_case", "identifier_pattern"}:
        return body
    item = {"id": str(metadata["name"]).strip(), **body}
    return item


def _item_key(bucket: str, item: dict[str, Any]) -> str:
    if bucket == "identifier_patterns":
        return str(item.get("regex") or "")
    if bucket == "ambiguity_cases":
        return str(item.get("value") or item.get("term") or "")
    return str(item.get("id") or "")


def _merge_list(base: list[dict[str, Any]], overlay: list[dict[str, Any]], bucket: str) -> list[dict[str, Any]]:
    index = {_item_key(bucket, item): i for i, item in enumerate(base) if _item_key(bucket, item)}
    out = [copy.deepcopy(item) for item in base]
    for item in overlay:
        key = _item_key(bucket, item)
        if not key:
            raise ValueError(f"{bucket} item is missing a merge key")
        copied = copy.deepcopy(item)
        if key in index:
            out[index[key]] = copied
        else:
            out.append(copied)
    return out


_GRAIN_GUARD = ("current_filter", "role_filter", "role_filter_required")


def validate_pack(pack: Path, catalog_path: Path) -> list[str]:
    """只读 YAML 和 catalog.json。核对表/列存在性、安全边、粒度与组合引用；返回 `路径: 原因`，空列表表示通过。"""
    root = Path(pack)
    table_grains, table_columns = _catalog_schema(catalog_path)
    tables = set(table_grains)
    files = sorted(root.rglob("*.yaml")) + sorted(root.rglob("*.yml"))
    problems: list[str] = []
    metric_ids: set[str] = set()
    docs: list[tuple[Path, dict[str, Any]]] = []
    for path in files:
        obj = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(obj, dict):
            problems.append(f"{path}: pack object must be a mapping")
            continue
        kind = obj.get("kind")
        spec = obj.get("spec")
        if kind not in _KIND_BUCKET:
            problems.append(f"{path}: unsupported kind {kind!r}")
            continue
        if not isinstance(spec, dict):
            problems.append(f"{path}: spec is required")
            continue
        status = spec.get("status")
        if status is not None and str(status) != "known" and not str(status).startswith("candidate"):
            problems.append(f"{path}: status {status!r} is not candidate or known")
        name = str((obj.get("metadata") or {}).get("name") or "")
        if kind == "metric_set" and name:
            metric_ids.add(name)
        docs.append((path, obj))
    try:
        _validate_metric_choices(
            [obj["spec"] for _, obj in docs if obj["kind"] == "ambiguity_case"],
            [{**obj["spec"], "id": (obj.get("metadata") or {}).get("name")}
             for _, obj in docs if obj["kind"] == "metric_set"],
        )
    except ValueError as error:
        problems.append(str(error))
    known_link_pairs: dict[tuple[str, str], list[tuple[Path, dict[str, Any]]]] = {}
    for path, obj in docs:
        spec = obj["spec"]
        kind = obj["kind"]
        if kind == "entity_set_link":
            if _unsafe_known_link(spec):
                problems.append(f"{path}: known one_to_many link has no role or current filter")
            if str(spec.get("status") or "") == "known":
                ft = _pack_table_ref(str(spec.get("from") or ""))
                tt = _pack_table_ref(str(spec.get("to") or ""))
                if ft and tt:
                    known_link_pairs.setdefault((ft, tt), []).append((path, spec))
        for ref, label in _pack_refs(kind, spec):
            tref, col = _pack_table_and_col(ref)
            if tref not in tables:
                problems.append(f"{path}: {label} {ref!r} is not a catalog table")
            elif col and col not in table_columns[tref]:
                problems.append(f"{path}: {label} column {col!r} is not in catalog table {tref!r}")
        if kind == "entity_set":
            tref = _pack_table_ref(str(spec.get("canonical_key") or ""))
            if tref in table_columns:
                known_cols = table_columns[tref]
                for list_key in ("attributes", "sensitive_columns", "default_columns"):
                    raw_cols = spec.get(list_key)
                    if isinstance(raw_cols, list):
                        for item in raw_cols:
                            c = str(item.get("column") or "").strip() if isinstance(item, dict) else str(item or "").strip()
                            if c and c not in known_cols:
                                problems.append(
                                    f"{path}: {list_key} column {c!r} is not in catalog table {tref!r}"
                                )
            label_field = str(spec.get("label_field") or "").strip()
            if label_field:
                ltref, lcol = _pack_table_and_col(label_field)
                if ltref not in tables:
                    problems.append(f"{path}: label_field {label_field!r} is not a catalog table")
                elif lcol and lcol not in table_columns[ltref]:
                    problems.append(f"{path}: label_field column {lcol!r} is not in catalog table {ltref!r}")
            for sk in (spec.get("source_keys") or []):
                sk_str = str(sk or "").strip()
                if not sk_str:
                    continue
                stref, scol = _pack_table_and_col(sk_str)
                if stref not in tables:
                    problems.append(f"{path}: source_keys {sk_str!r} is not a catalog table")
                elif scol and scol not in table_columns[stref]:
                    problems.append(f"{path}: source_keys column {scol!r} is not in catalog table {stref!r}")
        if kind == "identifier_pattern":
            tbl = str(spec.get("table") or "").strip()
            col = str(spec.get("column") or "").strip()
            if tbl and "." not in tbl and spec.get("system_id"):
                tbl = f"{spec['system_id']}.{tbl}"
            if tbl:
                if tbl not in tables:
                    problems.append(f"{path}: table {tbl!r} is not a catalog table")
                elif col and col not in table_columns[tbl]:
                    problems.append(f"{path}: column {col!r} is not in catalog table {tbl!r}")
        if kind == "metric_set":
            model_ref = _pack_table_ref(str(spec.get("model") or ""))
            if model_ref in table_columns:
                for col_key in ("measure", "field", "time_field", "currency_field", "distinct_key"):
                    raw_val = str(spec.get(col_key) or "").strip()
                    if not raw_val or raw_val == "*":
                        continue
                    tref, col = _pack_table_and_col(raw_val)
                    if tref:
                        if tref not in tables:
                            problems.append(f"{path}: {col_key} {raw_val!r} is not a catalog table")
                        elif col and col not in table_columns[tref]:
                            problems.append(f"{path}: {col_key} column {col!r} is not in catalog table {tref!r}")
                    elif raw_val not in table_columns[model_ref]:
                        problems.append(f"{path}: {col_key} column {raw_val!r} is not in catalog table {model_ref!r}")
            mgrain = spec.get("grain")
            if model_ref in table_grains and mgrain and table_grains[model_ref]:
                if not grain_compatible(mgrain, table_grains[model_ref]):
                    problems.append(
                        f"{path}: metric grain {mgrain!r} conflicts with catalog table grain {table_grains[model_ref]!r}"
                    )
            composition = spec.get("composition")
            if isinstance(composition, dict):
                for key in ("numerator", "denominator", "minuend", "subtrahend"):
                    if key not in composition:
                        continue
                    metric_id = str(composition.get(key) or "")
                    if metric_id not in metric_ids:
                        problems.append(f"{path}: composition {key} {metric_id!r} is not a metric id")
    for (ft, tt), entries in known_link_pairs.items():
        if len(entries) <= 1:
            continue
        # Only row-level role_filter / role_filter_required is routed at runtime;
        # multi-column parallel FK role routing is not yet supported by ObjectGraph.
        unroled = [
            p for p, s in entries
            if not (s.get("role_filter") or s.get("role_filter_required"))
        ]
        if unroled:
            for p in unroled:
                problems.append(
                    f"{p}: parallel known links between {ft!r} and {tt!r} require role_filter or role_filter_required (multi-column FK role routing not supported)"
                )
    return problems


def _unsafe_known_link(spec: dict[str, Any]) -> bool:
    """known 的 1:N，又没有 role/current，也没有 fanout_warning。"""
    if str(spec.get("status") or "") != "known":
        return False
    if str(spec.get("cardinality") or "") != "one_to_many":
        return False
    if any(spec.get(key) for key in _GRAIN_GUARD):
        return False
    if str(spec.get("fanout_warning") or "").strip():
        return False
    return True


def _pack_refs(kind: str, spec: dict[str, Any]) -> list[tuple[str, str]]:
    if kind == "metric_set" and spec.get("model"):
        return [(str(spec["model"]), "model")]
    if kind == "entity_set_link":
        return [(str(spec.get("from") or ""), "from"), (str(spec.get("to") or ""), "to")]
    if kind == "dimension" and spec.get("field"):
        return [(str(spec["field"]), "field")]
    if kind == "entity_set":
        refs = [(str(spec.get("canonical_key") or ""), "canonical_key")]
        if spec.get("business_identifier"):
            refs.append((str(spec["business_identifier"]), "business_identifier"))
        return refs
    return []


def _pack_table_and_col(value: str) -> tuple[str, str]:
    parts = [part for part in str(value).split(".") if part]
    if len(parts) >= 3:
        return ".".join(parts[:2]), ".".join(parts[2:])
    if len(parts) == 2:
        return ".".join(parts), ""
    return "", ""


def _pack_table_ref(value: str) -> str:
    return _pack_table_and_col(value)[0]


def _catalog_schema(catalog_path: Path) -> tuple[dict[str, str], dict[str, set[str]]]:
    raw = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
    grains: dict[str, str] = {}
    columns: dict[str, set[str]] = {}
    for system in raw.get("systems") or []:
        sid = str(system.get("system_id") or "")
        for table in system.get("tables") or []:
            name = str(table.get("name") or "")
            if sid and name:
                ref = f"{sid}.{name}"
                grains[ref] = str(table.get("grain") or "")
                columns[ref] = {
                    str(col.get("name") or "")
                    for col in (table.get("columns") or [])
                    if isinstance(col, dict) and col.get("name")
                }
    return grains, columns


_GRAIN_STOP_WORDS = frozenset({"one", "row", "per", "the", "a", "an", "of", "for"})


def grain_compatible(declared: Any, catalog_grain: str) -> bool:
    """粒度词序列等价检查（供 catalog 静态校验与 plan 运行时校验共用，保持依赖严格向下）。"""
    if declared is None or str(declared or "") == "":
        return True
    if isinstance(declared, list):
        return True
    s = str(declared)
    if "_id" in s or s.endswith("_id") or "." in s:
        return True
    a = [w for w in " ".join(s.casefold().split()).replace(",", " ").split() if w and w not in _GRAIN_STOP_WORDS]
    b = [w for w in " ".join(str(catalog_grain).casefold().split()).replace(",", " ").split() if w and w not in _GRAIN_STOP_WORDS]
    if not a or not b:
        return True
    return a == b
