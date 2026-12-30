# 在线模型客户端。只选已注册工具、只润色澄清问句。不写 SQL。
# provider 表示 HTTP 协议（OpenAI 兼容的 chat/completions），不是供应商。
# 地址、模型名、密钥由环境变量给出，测试注入 FakeModel，不访问网络。
from __future__ import annotations
import json
import os
import random
import re
import time
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}
_RETRYABLE_HTTP_CODES = frozenset({429, 502, 503, 504})
_TOOL_CALLING_MODES = frozenset({"auto", "native", "json"})


class ModelOutputError(ValueError):
    """模型没有返回工具调用。"""


@dataclass(frozen=True)
class ToolChoice:
    name: str
    arguments: dict[str, Any]


def model_config(config: dict[str, Any]) -> dict[str, Any]:
    """校验协议和上限。地址、模型名、密钥、开关从配置点名的环境变量读。"""
    raw = config.get("model")
    if not isinstance(raw, dict):
        raise ValueError("config.model is required")
    fields = (
        "enabled", "provider", "enabled_env", "base_url_env", "model_env",
        "timeout_env", "max_tokens_env", "api_key_env", "completions_path",
        "timeout_seconds", "max_tokens", "timeout_seconds_min", "timeout_seconds_max",
        "max_tokens_min", "max_tokens_max", "tool_prompt", "phrase_prompt",
    )
    for key in fields:
        if key not in raw:
            raise ValueError(f"config.model.{key} is required")
    if not isinstance(raw["enabled"], bool):
        raise ValueError("config.model.enabled must be a boolean")
    if str(raw["provider"]) != "openai":
        raise ValueError("config.model.provider must be openai")
    names = {key: _env_name(raw, key) for key in (
        "enabled_env", "base_url_env", "model_env", "timeout_env", "max_tokens_env", "api_key_env",
    )}
    enabled = _env_bool(names["enabled_env"])
    if enabled is None:
        enabled = raw["enabled"]
    timeout_min, timeout_max = _span(raw, "timeout_seconds_min", "timeout_seconds_max")
    token_min, token_max = _span(raw, "max_tokens_min", "max_tokens_max")
    timeout = _env_int(names["timeout_env"], int(raw["timeout_seconds"]), timeout_min, timeout_max, "timeout_seconds")
    tokens = _env_int(names["max_tokens_env"], int(raw["max_tokens"]), token_min, token_max, "max_tokens")
    path = str(raw["completions_path"] or "").strip()
    tool_prompt = str(raw["tool_prompt"] or "").strip()
    phrase_prompt = str(raw["phrase_prompt"] or "").strip()
    if not path.startswith("/") or any(ch.isspace() for ch in path):
        raise ValueError("config.model.completions_path must be an absolute path")
    if not tool_prompt or not phrase_prompt:
        raise ValueError("config.model tool_prompt and phrase_prompt are required")
    retry_attempts = int(raw.get("retry_max_attempts", 3))
    retry_base = float(raw.get("retry_base_seconds", 2.0))
    if not 0 <= retry_attempts <= 10:
        raise ValueError("config.model.retry_max_attempts must be between 0 and 10")
    if not 0.1 <= retry_base <= 30.0:
        raise ValueError("config.model.retry_base_seconds must be between 0.1 and 30.0")
    tool_calling = str(raw.get("tool_calling", "auto") or "auto").strip().casefold()
    if tool_calling not in _TOOL_CALLING_MODES:
        raise ValueError("config.model.tool_calling must be one of auto, native, json")
    native_prompt = str(raw.get("native_tool_prompt") or "").strip() or tool_prompt
    return {
        "enabled": enabled,
        "provider": "openai",
        "base_url": (_env_text(names["base_url_env"]) or str(raw.get("base_url") or "")).strip().rstrip("/"),
        "name": _env_text(names["model_env"]) or str(raw.get("name") or "").strip(),
        "timeout_seconds": timeout,
        "max_tokens": tokens,
        "retry_max_attempts": retry_attempts,
        "retry_base_seconds": retry_base,
        "tool_calling": tool_calling,
        "api_key_env": names["api_key_env"],
        "completions_path": path,
        "tool_prompt": tool_prompt,
        "native_tool_prompt": native_prompt,
        "phrase_prompt": phrase_prompt,
    }


def _span(raw: dict[str, Any], low_key: str, high_key: str) -> tuple[int, int]:
    low = int(raw[low_key])
    high = int(raw[high_key])
    if low < 1 or high < low:
        raise ValueError(f"config.model.{low_key} must be >= 1 and <= {high_key}")
    return low, high


def _env_name(raw: dict[str, Any], key: str) -> str:
    name = str(raw.get(key) or "").strip()
    if not _ENV_NAME.fullmatch(name):
        raise ValueError(f"config.model.{key} must be an environment variable name")
    return name


def _env_text(name: str) -> str:
    return os.environ.get(name, "").strip()


def _env_bool(name: str) -> bool | None:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    value = raw.strip().casefold()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ValueError(f"{name} must be true or false")


def _env_int(name: str, default: int, low: int, high: int, label: str) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        value = default
    else:
        try:
            value = int(raw.strip())
        except ValueError as exc:
            raise ValueError(f"{name} must be an integer") from exc
    if not low <= value <= high:
        raise ValueError(f"config.model.{label} must be between {low} and {high}")
    return value


class FakeModel:
    """按测试给的顺序吐出工具调用。phrase 只改问句文本。"""

    def __init__(self, choices: list[ToolChoice], phrase: str | None = None):
        self.choices = list(choices)
        self.phrase_text = phrase

    def pending(self) -> bool:
        return bool(self.choices)

    def choose(
        self,
        question: str,
        steps: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> ToolChoice:
        if not self.choices:
            raise ModelOutputError("model_output_rejected")
        return self.choices.pop(0)

    def phrase(self, question: str, options: list[str]) -> str:
        return self.phrase_text or question


class HttpModel:
    """OpenAI 兼容的 chat/completions。标准库发请求，导入时不联网。
    优先走原生 Function Calling（tools + JSON Schema），端點不支援時（auto 模式）透明降級回 JSON 文本模式。"""

    def __init__(self, settings: dict[str, Any], api_key: str):
        self.settings = settings
        self.api_key = api_key
        self._native_tools_supported = str(settings.get("tool_calling") or "auto") != "json"

    def pending(self) -> bool:
        return True

    def choose(
        self,
        question: str,
        steps: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> ToolChoice:
        mode = str(self.settings.get("tool_calling") or "auto")
        use_native = bool(tools) and self._native_tools_supported and mode in {"auto", "native"}
        if use_native:
            try:
                raw = self._request_completion(
                    choose_messages(self.settings, question, steps, native_tools=True),
                    tools=tools,
                )
                return _parse_native_or_json_choice(raw)
            except urllib.error.HTTPError as exc:
                if mode == "auto" and exc.code in {400, 422}:
                    # 端點不支援 OpenAI tools 參數：記住並無縫降級回 JSON 文本模式。
                    self._native_tools_supported = False
                else:
                    raise
        payload = self._complete(choose_messages(self.settings, question, steps, native_tools=False))
        if not isinstance(payload, dict) or "tool" not in payload:
            raise ModelOutputError("model_output_rejected")
        arguments = payload.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise ModelOutputError("model_output_rejected")
        return ToolChoice(str(payload["tool"]), arguments)

    def phrase(self, question: str, options: list[str]) -> str:
        payload = self._complete(phrase_messages(self.settings, question, options))
        if isinstance(payload, dict):
            return str(payload.get("question") or "")
        return str(payload or "")

    def _request_completion(
        self,
        messages: list[dict[str, str]],
        *,
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        payload_dict: dict[str, Any] = {
            "model": self.settings["name"],
            "messages": messages,
            "max_tokens": self.settings["max_tokens"],
        }
        if tools:
            payload_dict["tools"] = tools
            payload_dict["tool_choice"] = "auto"
        body = json.dumps(payload_dict).encode("utf-8")
        request = urllib.request.Request(
            self.settings["base_url"] + self.settings["completions_path"],
            data=body,
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        max_retries = int(self.settings.get("retry_max_attempts", 3))
        base_delay = float(self.settings.get("retry_base_seconds", 2.0))
        for attempt in range(max_retries + 1):
            try:
                with urllib.request.urlopen(request, timeout=self.settings["timeout_seconds"]) as response:
                    return json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                if exc.code not in _RETRYABLE_HTTP_CODES or attempt >= max_retries:
                    raise
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                wait = None
                if retry_after is not None:
                    try:
                        wait = max(0.1, min(60.0, float(str(retry_after).strip())))
                    except ValueError:
                        wait = None
                if wait is None:
                    wait = base_delay * (2 ** attempt) + random.uniform(0.0, 0.5 * base_delay)
                time.sleep(wait)
            except (TimeoutError, urllib.error.URLError) as exc:
                if isinstance(getattr(exc, "reason", None), ssl.SSLCertVerificationError):
                    raise
                if attempt >= max_retries:
                    raise
                time.sleep(base_delay * (2 ** attempt) + random.uniform(0.0, 0.5 * base_delay))
        raise ModelOutputError("model_output_rejected")

    def _complete(self, messages: list[dict[str, str]]) -> Any:
        raw = self._request_completion(messages)
        content = str(raw["choices"][0]["message"].get("content") or "").strip()
        return _parse_json_content(content)


def _parse_json_content(content: str) -> Any:
    text = (content or "").strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.S | re.I)
    if fenced:
        text = fenced.group(1).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ModelOutputError("model_output_rejected") from exc


def _parse_native_or_json_choice(raw: dict[str, Any]) -> ToolChoice:
    """解析原生 OpenAI tool_calls；若模型偶爾把 JSON 寫進 content，亦平滑兼容。"""
    msg = (raw.get("choices") or [{}])[0].get("message") or {}
    tool_calls = msg.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        first = tool_calls[0] if isinstance(tool_calls[0], dict) else {}
        fn = first.get("function") if isinstance(first.get("function"), dict) else {}
        name = str(fn.get("name") or "").strip()
        raw_args = fn.get("arguments")
        if isinstance(raw_args, dict):
            args = raw_args
        elif isinstance(raw_args, str):
            text = raw_args.strip()
            args = _parse_json_content(text) if text else {}
        elif raw_args is None:
            args = {}
        else:
            raise ModelOutputError("model_output_rejected")
        if not name or not isinstance(args, dict):
            raise ModelOutputError("model_output_rejected")
        return ToolChoice(name, args)
    content = str(msg.get("content") or "").strip()
    if content:
        payload = _parse_json_content(content)
        if isinstance(payload, dict) and "tool" in payload:
            arguments = payload.get("arguments") or {}
            if isinstance(arguments, dict):
                return ToolChoice(str(payload["tool"]), arguments)
    raise ModelOutputError("model_output_rejected")


def choose_messages(
    settings: dict[str, Any],
    question: str,
    steps: list[dict[str, Any]],
    *,
    native_tools: bool = False,
) -> list[dict[str, str]]:
    prompt = str(settings.get("native_tool_prompt") or settings["tool_prompt"]) if native_tools else str(settings["tool_prompt"])
    return [
        {"role": "system", "content": prompt},
        {"role": "user", "content": json.dumps({"question": question, "steps": steps}, ensure_ascii=False)},
    ]


def phrase_messages(settings: dict[str, Any], question: str, options: list[str]) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": str(settings["phrase_prompt"])},
        {"role": "user", "content": json.dumps({"question": question, "options": options}, ensure_ascii=False)},
    ]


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


def open_model(config: dict[str, Any]) -> tuple[HttpModel | None, str | None]:
    """enabled 为 false 时不连接。缺地址、模型名或密钥时返回原因，不改走词法。"""
    settings = model_config(config)
    if not settings["enabled"]:
        return None, None
    if not settings["base_url"]:
        return None, "model_base_url_missing"
    if not settings["name"]:
        return None, "model_name_missing"
    key = _env_text(settings["api_key_env"]) or str(config.get("model", {}).get("api_key") or "").strip()
    if not key:
        return None, "model_api_key_missing"
    return HttpModel(settings, key), None
