"""运维入口：扫候选、人审升格、检查 pack。问句循环仍走 __main__。"""
from __future__ import annotations
import argparse
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from .catalog import (
    Catalog,
    catalog_from_sources,
    enrich_catalog_descriptions,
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
    profile.add_argument("--enrich", action="store_true", help="Run SQL objective probe + per-table LLM semantic classifier and enrich remaining candidates (still candidate)")
    profile.add_argument("--existing-pack", type=Path, default=None, help="Optional existing pack directory (e.g. models); skips tables already certified as known")

    promote = sub.add_parser("promote")
    promote.add_argument("--path", type=Path, required=True, help="Candidate YAML file or directory")
    promote.add_argument("--reviewer", default="")
    promote.add_argument("--cardinality", default=None)
    promote.add_argument("--accept-suggested", action="store_true", help="Apply suggested_cardinality on promoted links")
    promote.add_argument(
        "--safe-only",
        action="store_true",
        help="When promoting a directory, skip candidate one_to_many links without role/current filter or fanout_warning",
    )
    promote.add_argument("--dest", type=Path, default=None, help="Optional target pack directory (e.g. models)")

    validate = sub.add_parser("validate")
    validate.add_argument("--pack", type=Path, required=True)
    validate.add_argument("--catalog", type=Path, required=True)

    discover = sub.add_parser("catalog")
    discover.add_argument("--config", type=Path, required=True)
    discover.add_argument("--out", type=Path, required=True)
    discover.add_argument("--system", action="append", default=[], dest="systems", help="SQLite source: system_id=path/to/db.sqlite")
    discover.add_argument(
        "--mysql",
        action="append",
        default=[],
        dest="mysql_systems",
        help="MySQL source: system_id=user@host:port/database?password_env=ENV_VAR (never pass plaintext password)",
    )
    discover.add_argument(
        "--description",
        action="append",
        default=[],
        dest="system_descriptions",
        help="Optional system description: system_id=text",
    )
    discover.add_argument(
        "--descriptions",
        action="append",
        default=[],
        dest="descriptions",
        help="External data-dictionary CSV file or directory (BIRD database_description/*.csv or generic CSV); supports path or system_id=path",
    )
    discover.add_argument(
        "--enrich",
        action="store_true",
        help="Optionally draft bilingual table descriptions/grains via configured LLM for tables without native comments",
    )

    if argv is None:
        from .agent.model import load_env_file

        load_env_file(Path.cwd() / ".env")
    args = parser.parse_args(argv)
    if args.command == "profile":
        return _profile(
            args.catalog,
            args.config,
            args.out,
            enrich=bool(args.enrich),
            existing_pack=args.existing_pack,
        )
    if args.command == "promote":
        return _promote(
            args.path,
            args.reviewer,
            args.cardinality,
            accept_suggested=bool(args.accept_suggested),
            safe_only=bool(args.safe_only),
            dest=args.dest,
        )
    if args.command == "catalog":
        return _catalog(
            args.config,
            args.out,
            args.systems,
            mysql_systems=args.mysql_systems,
            system_descriptions=args.system_descriptions,
            descriptions=args.descriptions,
            enrich=bool(args.enrich),
        )
    return _validate(args.pack, args.catalog)


def _catalog(
    config_path: Path,
    out: Path,
    systems: list[str],
    *,
    mysql_systems: list[str] | None = None,
    system_descriptions: list[str] | None = None,
    descriptions: list[str] | None = None,
    enrich: bool = False,
) -> int:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    try:
        sys_descs = _parse_kv_pairs(system_descriptions or [], "--description")
        desc_map = _parse_descriptions(descriptions or [])
        sources: list[dict] = []
        for sid, db_path in _parse_systems(systems):
            sources.append({
                "system_id": sid,
                "engine": "sqlite",
                "database_file": db_path,
                "description": sys_descs.get(sid, ""),
            })
        for spec in _parse_mysql_systems(mysql_systems or []):
            spec["description"] = sys_descs.get(spec["system_id"], "")
            sources.append(spec)
        if not sources:
            raise ValueError("provide at least one --system or --mysql source")
        document = catalog_from_sources(sources, out, config, descriptions_dir=desc_map or None)
        if enrich:
            client, err = _open_enrich_model(config)
            if err or client is None:
                print(err or "model_unavailable")
                return 1
            document = enrich_catalog_descriptions(document, client._complete)
    except Exception as exc:
        print(exc)
        return 1
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tables = sum(len(system["tables"]) for system in document["systems"])
    print(f"wrote {len(document['systems'])} systems, {tables} tables to {out}")
    return 0


def _parse_kv_pairs(items: list[str], flag: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in items:
        key, sep, val = str(item).partition("=")
        if not sep or not key.strip():
            raise ValueError(f"{flag} must be system_id=value, got {item!r}")
        parsed[key.strip()] = val.strip()
    return parsed


def _parse_descriptions(items: list[str]) -> dict[str, Path]:
    """解析 --descriptions：支持纯路径（作用于单系统或按 <dir>/<system_id>/ 自动匹配）或 system_id=path。"""
    out: dict[str, Path] = {}
    for item in items:
        text = str(item or "").strip()
        if not text:
            continue
        left, sep, right = text.partition("=")
        # Windows 盘符路径（如 C:\...）不含 '='，仅当左侧是合法 system_id 标识符且有 '=' 才拆分为 system_id=path。
        if sep and left.strip().isidentifier():
            out[left.strip()] = Path(right.strip())
        else:
            out["*"] = Path(text)
    return out


def _parse_mysql_systems(items: list[str]) -> list[dict]:
    """解析 --mysql：支持 system_id=user@host:port/database?password_env=ENV_VAR，严禁明文密码。"""
    parsed: list[dict] = []
    for item in items:
        system_id, sep, raw_spec = str(item).partition("=")
        if not sep or not system_id.strip() or not raw_spec.strip():
            raise ValueError(
                "--mysql must be system_id=user@host:port/database?password_env=ENV_VAR, "
                f"got {item!r}"
            )
        uri_str = raw_spec.strip()
        if "://" not in uri_str:
            uri_str = f"mysql://{uri_str}"
        u = urlparse(uri_str)
        if u.password is not None:
            raise ValueError("mysql CLI source must not contain plaintext password; use ?password_env=ENV_VAR")
        qs = parse_qs(u.query)
        if "password" in qs:
            raise ValueError("mysql CLI source must not contain plaintext password; use ?password_env=ENV_VAR")
        password_env = (qs.get("password_env") or [""])[0].strip()
        database = (u.path or "").lstrip("/").strip()
        if not (u.hostname and u.username and database and password_env):
            raise ValueError(
                "--mysql requires user, host, database, and ?password_env=ENV_VAR, "
                f"got {item!r}"
            )
        parsed.append({
            "system_id": system_id.strip(),
            "engine": "mysql",
            "host": u.hostname,
            "port": int(u.port or 3306),
            "database": database,
            "user": u.username,
            "password_env": password_env,
        })
    return parsed


def _parse_systems(items: list[str]) -> list[tuple[str, Path]]:
    parsed = []
    for item in items:
        system_id, sep, raw_path = str(item).partition("=")
        if not sep or not system_id or not raw_path:
            raise ValueError(f"--system must be system_id=path, got {item!r}")
        parsed.append((system_id, Path(raw_path)))
    return parsed


def _open_enrich_model(config: dict):
    """离线 --enrich 专用模型客户端：放宽输出 token 与超时上限（在配置边界内），避免批量 JSON 被 800 token 截断。"""
    from .agent.model import open_model

    enrich_cfg = json.loads(json.dumps(config))
    model_cfg = enrich_cfg.setdefault("model", {})
    model_cfg["enabled"] = True
    token_cap = int(model_cfg.get("max_tokens_max") or 4096)
    timeout_cap = int(model_cfg.get("timeout_seconds_max") or 120)
    enrich_tokens = int(model_cfg.get("enrich_max_tokens") or 2048)
    enrich_timeout = int(model_cfg.get("enrich_timeout_seconds") or 90)
    client, err = open_model(enrich_cfg)
    if err or client is None:
        return None, err or "model_unavailable"
    client.settings["max_tokens"] = max(int(client.settings.get("max_tokens") or 800), min(enrich_tokens, token_cap))
    client.settings["timeout_seconds"] = max(int(client.settings.get("timeout_seconds") or 30), min(enrich_timeout, timeout_cap))
    return client, None


def _profile(
    catalog_path: Path,
    config_path: Path,
    out: Path,
    *,
    enrich: bool = False,
    existing_pack: Path | None = None,
) -> int:
    if any(part.casefold() == "models" for part in out.parts):
        print(f"refusing to write proposals into {out}")
        return 1
    config = json.loads(config_path.read_text(encoding="utf-8"))
    catalog = Catalog.load(catalog_path, require_ontology=False)
    client = None
    if enrich:
        from .agent.model import load_env_file

        load_env_file(Path.cwd() / ".env")
        client, err = _open_enrich_model(config)
        if err or client is None:
            print(err or "model_unavailable")
            return 1
    classify_stats: dict[str, int] = {}
    try:
        docs = profile_catalog(
            catalog,
            config,
            complete_fn=client._complete if client is not None else None,
            existing_pack=existing_pack,
            classify_stats=classify_stats if client is not None else None,
        )
    except ValueError as exc:
        print(exc)
        return 1
    if client is not None:
        print(
            f"classified {classify_stats.get('classified', 0)}/{classify_stats.get('tables', 0)} tables"
            f" ({classify_stats.get('failed_batches', 0)} failed batches)"
        )
        stats: dict[str, int] = {}
        docs = enrich_proposals(docs, client._complete, catalog=catalog, stats=stats, skip_enriched=True)
        print(
            f"enriched {stats.get('enriched', 0)}/{stats.get('targets', 0)} remaining candidates"
            f" ({stats.get('failed_batches', 0)} failed batches)"
        )
    paths = write_proposals(docs, out)
    print(f"wrote {len(paths)} candidate files under {out}")
    return 0


def _promote(
    path: Path,
    reviewer: str,
    cardinality: str | None,
    *,
    accept_suggested: bool = False,
    safe_only: bool = False,
    dest: Path | None = None,
) -> int:
    try:
        if path.is_dir():
            promoted = promote_directory(
                path,
                reviewer,
                cardinality=cardinality or None,
                accept_suggested=accept_suggested,
                safe_only=safe_only,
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
    raise SystemExit(main())
