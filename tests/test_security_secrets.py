from __future__ import annotations
import json
import re
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[1]
_MARKERS = ("BEGIN PRIVATE KEY", "AKIA")
_SECRET_KEYS = {"api_key", "apikey", "secret", "password"}
_ENV_NAME = re.compile(r"^[A-Z0-9_]+$")


def find_secrets(path: Path) -> list[str]:
    text = path.read_text(encoding="utf-8")
    found = [marker for marker in _MARKERS if marker in text]
    try:
        document = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
    except (json.JSONDecodeError, yaml.YAMLError) as exc:
        return found + [f"unreadable: {exc}"]
    found.extend(_secret_fields(document))
    return found


def _secret_fields(node) -> list[str]:
    if isinstance(node, dict):
        found: list[str] = []
        for key, value in node.items():
            if str(key).casefold() in _SECRET_KEYS and not _allowed(value):
                found.append(str(key))
            found.extend(_secret_fields(value))
        return found
    if isinstance(node, list):
        found = []
        for child in node:
            found.extend(_secret_fields(child))
        return found
    return []


def _allowed(value) -> bool:
    if value is None or value == "":
        return True
    return isinstance(value, str) and _ENV_NAME.fullmatch(value) is not None


def test_checked_in_config_and_models_have_no_secrets():
    assert find_secrets(ROOT / "config" / "default.json") == []
    for path in (ROOT / "models").rglob("*.yaml"):
        assert find_secrets(path) == [], path


def test_secret_value_fails_and_env_name_passes(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"api_key": "sk-live-abc"}), encoding="utf-8")
    assert find_secrets(path) == ["api_key"]
    path.write_text(json.dumps({"api_key": "DATA_AGENT_API_KEY"}), encoding="utf-8")
    assert find_secrets(path) == []
    path.write_text(json.dumps({"password": ""}), encoding="utf-8")
    assert find_secrets(path) == []


def test_private_key_and_cloud_prefix_fail(tmp_path):
    key = tmp_path / "leak.yaml"
    key.write_text("note: -----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    assert "BEGIN PRIVATE KEY" in find_secrets(key)
    cloud = tmp_path / "cloud.json"
    cloud.write_text(json.dumps({"token": "AKIAIOSFODNN7EXAMPLE"}), encoding="utf-8")
    assert "AKIA" in find_secrets(cloud)


def test_sk_identifier_is_not_a_secret():
    assert find_secrets(ROOT / "models" / "contracts" / "entity_set" / "contract.yaml") == []
    assert find_secrets(ROOT / "models" / "contracts" / "identifier" / "sk_contract_number.yaml") == []


def test_local_config_is_gitignored_and_ci_does_not_call_a_model():
    ignore = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "config/local.json" in ignore
    assert ".env" in ignore
    example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assignments = []
    for line in example.splitlines():
        body = line.strip()
        if not body or body.startswith("#") or "=" not in body:
            continue
        key, _, value = body.partition("=")
        assignments.append((key.strip(), value.strip()))
    assert [key for key, _ in assignments] == [
        "DATA_AGENT_MODEL_ENABLED",
        "OPENAI_BASE_URL",
        "OPENAI_MODEL",
        "OPENAI_API_KEY",
        "DATA_AGENT_TIMEOUT_SECONDS",
        "DATA_AGENT_MAX_TOKENS",
        "DATA_AGENT_EMBEDDING_ENABLED",
        "OPENAI_EMBEDDING_BASE_URL",
        "OPENAI_EMBEDDING_API_KEY",
        "OPENAI_EMBEDDING_MODEL",
        "BIRD_MYSQL_HOST",
        "BIRD_MYSQL_PASSWORD",
    ]
    assert all(value == "" for _, value in assignments)
    committed = (ROOT / "config" / "default.json").read_text(encoding="utf-8")
    assert "api.openai.com" not in committed
    assert "gpt-4o" not in committed
    workflow = (ROOT / ".github" / "workflows" / "test.yml").read_text(encoding="utf-8")
    assert "push" in workflow and "pull_request" in workflow
    assert 'pip install -e ".[dev]"' in workflow
    assert "python -m pytest" in workflow
    lowered = workflow.casefold()
    assert "mysql" not in lowered
    assert "workflow_dispatch" not in lowered
