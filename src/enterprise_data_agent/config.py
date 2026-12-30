# 统一配置加载入口：负责读取 JSON 配置、深度合并 config/local.json、加载 .env 与顶层结构校验。
from __future__ import annotations
import json
import os
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path("config/default.json")
DEFAULT_LOCAL_CONFIG_PATH = Path("config/local.json")


def load_env_file(path: Path) -> None:
    """把 .env 里还没设置的变量放进环境。已有的环境变量保持不变。"""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def merge_config(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """本地配置盖住同名项；嵌套对象逐项合并，不整段覆盖。"""
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge_config(merged[key], value)
        else:
            merged[key] = value
    return merged


def _read_json_object(path: Path, label: str) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a JSON object: {path}")
    return raw


def load_config(
    path: Path = DEFAULT_CONFIG_PATH,
    *,
    merge_local: bool = True,
    local_path: Path | None = None,
) -> dict[str, Any]:
    """加载并校验配置 JSON；默认在同仓库存在 config/local.json 时做嵌套覆盖。"""
    cfg_path = Path(path)
    config = _read_json_object(cfg_path, "config")
    if merge_local:
        local = Path(local_path) if local_path is not None else DEFAULT_LOCAL_CONFIG_PATH
        if local.is_file() and local.resolve() != cfg_path.resolve():
            overlay = _read_json_object(local, "local config")
            config = merge_config(config, overlay)
    return config
