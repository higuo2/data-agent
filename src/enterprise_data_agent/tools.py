# 工具注册表：Agent 只能按名字调用已注册的函数，不能临时发明 run_sql。
from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Callable

# 模型写物理 SQL 的入口永远不开放。名字在这里硬拒绝，避免以后误注册。
_FORBIDDEN = frozenset({"run_sql"})


@dataclass(frozen=True)
class ToolSpec:
    """一份工具说明书。handler 只收/返回 dict，方便写进 steps 轨迹。"""

    name: str
    description: str
    required: tuple[str, ...]  # call() 时这些键必须出现在 arguments 里
    handler: Callable[[dict[str, Any]], dict[str, Any]]


class ToolRegistry:
    """名字 → ToolSpec。DataAgent 在启动时 register 七个工具，之后只走 call()。"""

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
