"""运维入口：扫候选、人审升格、检查 pack。问句循环仍走 __main__。"""
from __future__ import annotations
import argparse
import json
from pathlib import Path
from .catalog import (
    Catalog,
    catalog_from_sqlite,
    enrich_proposals,
    profile_catalog,
    promote_candidate,
    promote_directory,
    validate_pack,
    write_proposals,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Maintain a UModel pack")
    sub = parser.add_subparsers(dest="command", required=True)

    profile = sub.add_parser("profile")
    profile.add_argument("--catalog", type=Path, required=True)
    profile.add_argument("--config", type=Path, required=True)
    profile.add_argument("--out", type=Path, required=True)
    profile.add_argument("--enrich", action="store_true", help="Optionally draft aliases/descriptions via configured LLM (still candidate)")

    promote = sub.add_parser("promote")
    promote.add_argument("--path", type=Path, required=True, help="Candidate YAML file or directory")
    promote.add_argument("--reviewer", default="")
    promote.add_argument("--cardinality", default=None)
    promote.add_argument("--accept-suggested", action="store_true", help="Apply suggested_cardinality on promoted links")
    promote.add_argument("--dest", type=Path, default=None, help="Optional target pack directory (e.g. models)")

    validate = sub.add_parser("validate")
    validate.add_argument("--pack", type=Path, required=True)
    validate.add_argument("--catalog", type=Path, required=True)

    discover = sub.add_parser("catalog")
    discover.add_argument("--config", type=Path, required=True)
    discover.add_argument("--out", type=Path, required=True)
    discover.add_argument("--system", action="append", required=True, dest="systems")

    args = parser.parse_args(argv)
    if args.command == "profile":
        return _profile(args.catalog, args.config, args.out, enrich=bool(args.enrich))
    if args.command == "promote":
        return _promote(
            args.path,
            args.reviewer,
            args.cardinality,
            accept_suggested=bool(args.accept_suggested),
            dest=args.dest,
        )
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


def _profile(catalog_path: Path, config_path: Path, out: Path, *, enrich: bool = False) -> int:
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
    if enrich:
        from .agent.model import load_env_file, open_model

        load_env_file(Path.cwd() / ".env")
        enrich_cfg = json.loads(json.dumps(config))
        enrich_cfg.setdefault("model", {})["enabled"] = True
        client, err = open_model(enrich_cfg)
        if err or client is None:
            print(err or "model_unavailable")
            return 1
        docs = enrich_proposals(docs, client._complete, catalog=catalog)
    paths = write_proposals(docs, out)
    print(f"wrote {len(paths)} candidate files under {out}")
    return 0


def _promote(
    path: Path,
    reviewer: str,
    cardinality: str | None,
    *,
    accept_suggested: bool = False,
    dest: Path | None = None,
) -> int:
    try:
        if path.is_dir():
            promoted = promote_directory(
                path,
                reviewer,
                cardinality=cardinality or None,
                accept_suggested=accept_suggested,
                dest=dest,
            )
            print(f"promoted {len(promoted)} candidate files from {path}")
            return 0
        promote_candidate(
            path,
            reviewer,
            cardinality=cardinality or None,
            accept_suggested=accept_suggested,
            dest=dest,
        )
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


if __name__ == "__main__":
    main()
