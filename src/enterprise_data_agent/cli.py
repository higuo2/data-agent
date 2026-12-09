"""运维入口：扫候选、人审升格、检查 pack。问句循环仍走 __main__。"""
from __future__ import annotations
import argparse
import json
from pathlib import Path
from typing import Any
import yaml
from .catalog import Catalog, catalog_from_sqlite, profile_catalog, promote_candidate, write_proposals
from .catalog.umodel import _KIND_BUCKET

_GRAIN_GUARD = ("current_filter", "role_filter", "role_filter_required")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Maintain a UModel pack")
    sub = parser.add_subparsers(dest="command", required=True)

    profile = sub.add_parser("profile")
    profile.add_argument("--catalog", type=Path, required=True)
    profile.add_argument("--config", type=Path, required=True)
    profile.add_argument("--out", type=Path, required=True)

    promote = sub.add_parser("promote")
    promote.add_argument("--path", type=Path, required=True)
    promote.add_argument("--reviewer", default="")
    promote.add_argument("--cardinality", default=None)

    validate = sub.add_parser("validate")
    validate.add_argument("--pack", type=Path, required=True)
    validate.add_argument("--catalog", type=Path, required=True)

    discover = sub.add_parser("catalog")
    discover.add_argument("--config", type=Path, required=True)
    discover.add_argument("--out", type=Path, required=True)
    discover.add_argument("--system", action="append", required=True, dest="systems")

    args = parser.parse_args(argv)
    if args.command == "profile":
        return _profile(args.catalog, args.config, args.out)
    if args.command == "promote":
        return _promote(args.path, args.reviewer, args.cardinality)
    if args.command == "catalog":
        return _catalog(args.config, args.out, args.systems)
    return _validate(args.pack, args.catalog)


def _catalog(config_path: Path, out: Path, systems: list[str]) -> int:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    try:
        document = catalog_from_sqlite(_parse_systems(systems), out, config)
    except ValueError as exc:
        print(exc)
        return 1
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tables = sum(len(system["tables"]) for system in document["systems"])
    print(f"wrote {len(document['systems'])} systems, {tables} tables to {out}")
    return 0


def _parse_systems(items: list[str]) -> list[tuple[str, Path]]:
    parsed = []
    for item in items:
        system_id, sep, raw_path = str(item).partition("=")
        if not sep or not system_id or not raw_path:
            raise ValueError(f"--system must be system_id=path, got {item!r}")
        parsed.append((system_id, Path(raw_path)))
    return parsed


def _profile(catalog_path: Path, config_path: Path, out: Path) -> int:
    if any(part.casefold() == "models" for part in out.parts):
        print(f"refusing to write proposals into {out}")
        return 1
    config = json.loads(config_path.read_text(encoding="utf-8"))
    catalog = Catalog.load(catalog_path, require_ontology=False)
    try:
        docs = profile_catalog(catalog, config)
    except ValueError as exc:
        print(exc)
        return 1
    paths = write_proposals(docs, out)
    print(f"wrote {len(paths)} candidate files under {out}")
    return 0


def _promote(path: Path, reviewer: str, cardinality: str | None) -> int:
    try:
        promote_candidate(path, reviewer, cardinality=cardinality or None)
    except ValueError as exc:
        print(exc)
        return 1
    print(path)
    return 0


def _validate(pack: Path, catalog_path: Path) -> int:
    problems = validate_pack(pack, catalog_path)
    for line in problems:
        print(line)
    return 1 if problems else 0


def validate_pack(pack: Path, catalog_path: Path) -> list[str]:
    """只读 YAML 和 catalog.json。返回 `路径: 原因`，空列表表示通过。"""
    root = Path(pack)
    tables = _catalog_tables(catalog_path)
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
    for path, obj in docs:
        spec = obj["spec"]
        kind = obj["kind"]
        if kind == "entity_set_link" and _unsafe_known_link(spec):
            problems.append(f"{path}: known one_to_many link has no role or current filter")
        for ref, label in _refs(kind, spec):
            table = _table_ref(ref)
            if table not in tables:
                problems.append(f"{path}: {label} {ref!r} is not a catalog table")
        if kind == "metric_set":
            composition = spec.get("composition")
            if isinstance(composition, dict):
                for key in ("numerator", "denominator", "minuend", "subtrahend"):
                    if key not in composition:
                        continue
                    metric_id = str(composition.get(key) or "")
                    if metric_id not in metric_ids:
                        problems.append(f"{path}: composition {key} {metric_id!r} is not a metric id")
    return problems


def _unsafe_known_link(spec: dict[str, Any]) -> bool:
    """known 的 1:N，又没有 role/current，也没有 fanout_warning。

    已写 fanout_warning 的边留给查询校验拒绝，不在这里再判失败。
    """
    if str(spec.get("status") or "") != "known":
        return False
    if str(spec.get("cardinality") or "") != "one_to_many":
        return False
    if any(spec.get(key) for key in _GRAIN_GUARD):
        return False
    if str(spec.get("fanout_warning") or "").strip():
        return False
    return True


def _refs(kind: str, spec: dict[str, Any]) -> list[tuple[str, str]]:
    if kind == "metric_set" and spec.get("model"):
        return [(str(spec["model"]), "model")]
    if kind == "entity_set_link":
        return [(str(spec.get("from") or ""), "from"), (str(spec.get("to") or ""), "to")]
    if kind == "dimension" and spec.get("field"):
        return [(str(spec["field"]), "field")]
    if kind == "entity_set":
        return [(str(spec.get("canonical_key") or ""), "canonical_key")]
    return []


def _table_ref(value: str) -> str:
    parts = [part for part in str(value).split(".") if part]
    if len(parts) >= 3:
        return ".".join(parts[:2])
    if len(parts) == 2:
        return ".".join(parts)
    return ""


def _catalog_tables(catalog_path: Path) -> set[str]:
    raw = json.loads(Path(catalog_path).read_text(encoding="utf-8"))
    tables: set[str] = set()
    for system in raw.get("systems") or []:
        sid = str(system.get("system_id") or "")
        for table in system.get("tables") or []:
            name = str(table.get("name") or "")
            if sid and name:
                tables.add(f"{sid}.{name}")
    return tables


if __name__ == "__main__":
    raise SystemExit(main())
