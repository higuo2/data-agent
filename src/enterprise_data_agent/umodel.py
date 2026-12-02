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
