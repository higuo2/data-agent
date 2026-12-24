# 工具注册表：Agent 只能按名字调用已注册的函数，不能临时发明 run_sql。
from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Callable

# 模型写物理 SQL 的入口永远不开放。名字在这里硬拒绝，避免以后误注册。
_FORBIDDEN = frozenset({"run_sql"})


@dataclass(frozen=True)
class ToolSpec:
    """一份工具说明书。handler 只收/返回 dict，方便写进 steps 轨迹。
    parameters 为可选的 JSON Schema（用于原生 Function Calling）；expose_to_model 控制是否暴露给 LLM。"""

    name: str
    description: str
    required: tuple[str, ...]  # call() 时这些键必须出现在 arguments 里
    handler: Callable[[dict[str, Any]], dict[str, Any]]
    parameters: dict[str, Any] | None = None
    expose_to_model: bool = True


class ToolRegistry:
    """名字 → ToolSpec。DataAgent 在启动时 register 已认证工具，之后只走 call()。"""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        if spec.name in _FORBIDDEN:
            raise ValueError(f"tool {spec.name!r} is not allowed")
        if spec.name in self._tools:
            raise ValueError(f"tool {spec.name!r} is already registered")
        self._tools[spec.name] = spec

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._tools))

    def openai_tools(self) -> list[dict[str, Any]]:
        """导出 OpenAI 兼容的原生 Function Calling tools 清单（仅含允许模型调用的已注册工具，永不含 run_sql）。"""
        schemas: list[dict[str, Any]] = []
        for spec in self._tools.values():
            if not spec.expose_to_model or spec.name in _FORBIDDEN:
                continue
            params = spec.parameters if isinstance(spec.parameters, dict) else {
                "type": "object",
                "properties": {k: {"type": "string"} for k in spec.required},
                "required": list(spec.required),
            }
            schemas.append({
                "type": "function",
                "function": {
                    "name": spec.name,
                    "description": spec.description,
                    "parameters": params,
                },
            })
        return schemas

    def call(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        # 未注册和 run_sql 都走同一条错误，避免「未知工具」被当成可以补注册。
        if name in _FORBIDDEN or name not in self._tools:
            raise ValueError(f"unknown or forbidden tool: {name}")
        spec = self._tools[name]
        args = dict(arguments or {})
        missing = [key for key in spec.required if key not in args]
        if missing:
            raise ValueError(f"{name} missing arguments: {missing}")
        return spec.handler(args)
