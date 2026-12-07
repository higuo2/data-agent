# UModel pack 加载：把 YAML 模型包转成现有 ontology dict，不执行 SPL。
# 对象图计划生成读的是合并后的 ontology relationship 边。
from __future__ import annotations
from pathlib import Path
from typing import Any
import copy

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
    return buckets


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
    entity = str(item.get("entity_type") or "")
    regex = str(item.get("regex") or "")
    marker = ""
    for token in ("SK-", "PTY-", "FIN-", "INV", "C\\d", "O\\d"):
        if token in regex:
            marker = token.strip("\\")
            break
    return f"{entity}_{marker}" if entity else key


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
