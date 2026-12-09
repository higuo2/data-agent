# 对象图计划生成：从认证 relationship 走边，得到 JOIN。模型不选路径。
#
# 邻接表按边的 from 表建；只走 approved 状态、无 fanout_warning、
# 基数安全（N:1 / 1:1，或带 role/current 的 1:N）的边。
# 规划器只调 PlanGenerator.joins_to，不要直接拼 JOIN。
from __future__ import annotations
from collections import deque
from typing import Any
from ..catalog import Catalog
from .queryplan import parse_declared_filter


class ObjectGraph:
    """认证对象图。聚合路径从不走 candidate 边。"""

    def __init__(self, catalog: Catalog, config: dict[str, Any] | None = None):
        self.catalog = catalog
        planner_cfg = (config or {}).get("planner") or {}
        self.approved = {
            str(item).casefold()
            for item in planner_cfg.get("approved_relationship_statuses", ["known"])
        }
        if "max_join_hops" not in planner_cfg:
            self.max_hops = 3
        else:
            self.max_hops = int(planner_cfg["max_join_hops"])
        if self.max_hops < 0:
            raise ValueError("planner.max_join_hops must be >= 0")
        self.relationships = [
            rel for rel in catalog.ontology.get("relationships", []) if rel.get("id")
        ]
        # from 字段是 "table.column"；邻接键是表 ref。
        self._out: dict[str, list[dict[str, Any]]] = {}
        for rel in self.relationships:
            src = str(rel.get("from") or "").rpartition(".")[0]
            if src:
                self._out.setdefault(src, []).append(rel)

    def walk(
        self,
        fact_ref: str,
        target_ref: str,
        dim: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """事实表 → 目标表。三种结果：安全 hops / fanout_risk / dimension_not_reachable。

        dim 只在 1:N 且需要 role_filter 时用（维上声明的角色，如 buyer）。
        """
        fact_ref = str(fact_ref or "")
        target_ref = str(target_ref or "")
        if not fact_ref or not target_ref:
            return [], "dimension_not_reachable"
        if fact_ref == target_ref:
            return [], None
        safe = self._bfs_safe(fact_ref, target_ref, dim)
        if safe is not None:
            return safe, None
        # 有边能到，但都不安全（candidate / 扇出 / 缺 role）→ 扇出，不要当「找不到」。
        if self._reachable(fact_ref, target_ref):
            return [], "fanout_risk"
        return [], "dimension_not_reachable"

    def _bfs_safe(
        self,
        start: str,
        goal: str,
        dim: dict[str, Any] | None,
    ) -> list[dict[str, Any]] | None:
        """只沿 _as_join 通过的边 BFS。超过 max_hops 的路径直接丢掉。"""
        queue: deque[tuple[str, list[dict[str, Any]]]] = deque([(start, [])])
        seen = {start}
        while queue:
            table, hops = queue.popleft()
            if len(hops) >= self.max_hops:
                continue
            for rel in self._out.get(table, []):
                dest = str(rel.get("to") or "").rpartition(".")[0]
                if not dest or dest in seen:
                    continue
                join, reason = self._as_join(rel, table, dest, start, dim)
                if reason or join is None:
                    continue
                seen.add(dest)
                next_hops = hops + [join]
                if dest == goal:
                    return next_hops
                queue.append((dest, next_hops))
        return None

    def _reachable(self, start: str, goal: str) -> bool:
        """忽略认证/基数，只问「跳数内有没有边」。用来区分扇出 vs 真的不可达。"""
        queue: deque[tuple[str, int]] = deque([(start, 0)])
        seen = {start}
        while queue:
            table, depth = queue.popleft()
            if depth >= self.max_hops:
                continue
            for rel in self._out.get(table, []):
                dest = str(rel.get("to") or "").rpartition(".")[0]
                if not dest or dest in seen:
                    continue
                if dest == goal:
                    return True
                seen.add(dest)
                queue.append((dest, depth + 1))
        return False

    def _as_join(
        self,
        rel: dict[str, Any],
        source: str,
        dest: str,
        fact_ref: str,
        dim: dict[str, Any] | None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """一条 relationship → 一条 JOIN，或标 fanout_risk。

        from_model_id：第二跳及以后，JOIN 左表不是事实表（执行器按这个拼 ON）。
        1:N 必须有 current_filter（版本表取当前行）或维上的 role_filter（buyer/seller）。
        """
        if str(rel.get("status") or "").casefold() not in self.approved:
            return None, "fanout_risk"
        if rel.get("fanout_warning"):
            return None, "fanout_risk"
        cardinality = str(rel.get("cardinality") or "").casefold()
        join: dict[str, Any] = {
            "relationship_id": str(rel.get("id") or ""),
            "dimension_model_id": dest,
            "cardinality_from_fact": cardinality,
        }
        if source != fact_ref:
            join["from_model_id"] = source
        if cardinality in {"one_to_one", "many_to_one"}:
            return join, None
        if cardinality != "one_to_many":
            return None, "fanout_risk"
        current = parse_declared_filter(str(rel.get("current_filter") or ""))
        if current is not None:
            join["current_filter"] = {
                "field_id": f"{dest}.{current['column']}",
                "op": current["op"],
                "value": current["value"],
            }
            return join, None
        if not rel.get("role_filter_required"):
            return None, "fanout_risk"
        dim_table = str((dim or {}).get("field") or "").rpartition(".")[0]
        if dim_table != dest:
            return None, "fanout_risk"
        parsed = parse_declared_filter(str((dim or {}).get("role_filter") or "").strip())
        if parsed is None or parsed["op"] != "eq":
            return None, "fanout_risk"
        value = str(parsed["value"])
        if not value or "," in value:
            return None, "fanout_risk"
        join["role_filter"] = {
            "field_id": f"{dest}.{parsed['column']}",
            "op": "eq",
            "value": value,
        }
        return join, None


class PlanGenerator:
    """从事实对象走到需要的表；从不发明 JOIN。规划器只应调用 joins_to。"""

    def __init__(self, catalog: Catalog, config: dict[str, Any] | None = None):
        self.catalog = catalog
        self.config = config or {}
        self.graph = ObjectGraph(catalog, self.config)

    def joins_to(
        self,
        fact_ref: str,
        target_ref: str,
        dim: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        return self.graph.walk(fact_ref, target_ref, dim)
