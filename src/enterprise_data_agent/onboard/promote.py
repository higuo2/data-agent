"""候选包落地与人审升格：写出 status=candidate 的 YAML，并在 reviewer 签字与安全校验后升格为 known。"""
from __future__ import annotations
from pathlib import Path
from typing import Any
import yaml
from ..catalog.umodel import _unsafe_known_link

_KIND_FOLDERS = {
    "entity_set": "entity_set",
    "entity_set_link": "link",
    "dimension": "dimension",
    "metric_set": "metric",
    "ambiguity_case": "constraint",
    "identifier_pattern": "identifier",
}


def write_proposals(docs: list[dict[str, Any]], dest: Path) -> list[Path]:
    root = Path(dest)
    root.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for doc in docs:
        domain = str(doc["metadata"]["domain"])
        kind = str(doc["kind"])
        name = str(doc["metadata"]["name"])
        folder = _KIND_FOLDERS[kind]
        path = root / domain / folder / f"{name}.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
        paths.append(path)
    return paths


def promote_candidate(
    path: Path,
    reviewer: str,
    *,
    cardinality: str | None = None,
    accept_suggested: bool = False,
    dest: Path | None = None,
) -> dict[str, Any]:
    """人审：只有带 reviewer 才能把 candidate 升成 known。基数仅在显式指定或 accept_suggested 时采用。"""
    who = str(reviewer or "").strip()
    if not who:
        raise ValueError("reviewer is required to promote a candidate")
    obj = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(obj, dict) or not isinstance(obj.get("spec"), dict):
        raise ValueError(f"{path}: pack object must be a mapping")
    status = str(obj["spec"].get("status") or "")
    if status != "candidate":
        raise ValueError(f"{path}: only status=candidate can be promoted")
    obj["spec"]["status"] = "known"
    if cardinality:
        obj["spec"]["cardinality"] = str(cardinality)
    elif accept_suggested and obj["spec"].get("suggested_cardinality"):
        obj["spec"]["cardinality"] = str(obj["spec"]["suggested_cardinality"])
    metadata = obj.setdefault("metadata", {})
    if not isinstance(metadata, dict):
        raise ValueError(f"{path}: metadata must be a mapping")
    metadata["reviewed_by"] = who
    dumped = yaml.safe_dump(obj, allow_unicode=True, sort_keys=False)
    Path(path).write_text(dumped, encoding="utf-8")
    if dest is not None:
        domain = str(metadata.get("domain") or "shared")
        kind = str(obj.get("kind") or "")
        name = str(metadata.get("name") or Path(path).stem)
        folder = _KIND_FOLDERS.get(kind, "misc")
        target = Path(dest) / domain / folder / f"{name}.yaml"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(dumped, encoding="utf-8")
    return obj


def promote_directory(
    directory: Path,
    reviewer: str,
    *,
    cardinality: str | None = None,
    accept_suggested: bool = False,
    safe_only: bool = False,
    dest: Path | None = None,
) -> list[Path]:
    """批量升格目录下全部 status=candidate 的 YAML（跳过已是 known 的文件），可选仅升格通过安全校验的边并同步归位到 dest。"""
    who = str(reviewer or "").strip()
    if not who:
        raise ValueError("reviewer is required to promote a candidate")
    loaded: list[tuple[Path, dict[str, Any]]] = []
    link_pair_counts: dict[tuple[str, str], int] = {}
    for file_path in sorted(Path(directory).rglob("*.yaml")):
        obj = yaml.safe_load(file_path.read_text(encoding="utf-8"))
        if not isinstance(obj, dict):
            continue
        spec = obj.get("spec") if isinstance(obj.get("spec"), dict) else {}
        if str(obj.get("kind") or "") == "entity_set_link":
            pair = (
                str(spec.get("from") or "").rpartition(".")[0],
                str(spec.get("to") or "").rpartition(".")[0],
            )
            if pair[0] and pair[1]:
                link_pair_counts[pair] = link_pair_counts.get(pair, 0) + 1
        if str(spec.get("status") or "") == "candidate":
            loaded.append((file_path, obj))

    promoted: list[Path] = []
    for file_path, obj in loaded:
        if safe_only and str(obj.get("kind") or "") == "entity_set_link":
            effective = dict(obj.get("spec") or {})
            effective["status"] = "known"
            if cardinality:
                effective["cardinality"] = str(cardinality)
            elif accept_suggested and effective.get("suggested_cardinality"):
                effective["cardinality"] = str(effective["suggested_cardinality"])
            if _unsafe_known_link(effective):
                continue
            # 平行多角色外键（同一 from_table -> to_table 存在多条边且无显式 role/role_filter）禁止 --safe-only 自动转正
            pair = (
                str(effective.get("from") or "").rpartition(".")[0],
                str(effective.get("to") or "").rpartition(".")[0],
            )
            has_role = bool(effective.get("role") or effective.get("role_filter") or effective.get("role_filter_required"))
            if (effective.get("parallel_role_conflict") or link_pair_counts.get(pair, 0) > 1) and not has_role:
                continue
        promote_candidate(
            file_path, who, cardinality=cardinality, accept_suggested=accept_suggested, dest=dest,
        )
        promoted.append(file_path)
    if not promoted:
        raise ValueError(f"{directory}: no status=candidate YAML files found")
    return promoted
