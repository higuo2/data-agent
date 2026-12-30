# 实体链接：从问题里抽出编号，只在声明的表和列上做只读、参数绑定的精确查找。
from __future__ import annotations
import re
from dataclasses import dataclass
from typing import Any, Callable
from ..catalog import Catalog, resolve_identifier_table
from ..connector import ConnectorError, ReadOnlyConnector, cast_text_expr, is_safe_identifier, open_connector, quote_identifier

@dataclass(frozen=True)
class EntityMatch:
    value: str
    table: str
    column: str
    rows: int
    entity_type: str


class ExactEntityLinker:
    """Exact-only value lookup over candidate text/key fields; values are bound params."""
    def __init__(
        self,
        catalog: Catalog,
        max_matches: int = 10,
        config: dict[str, Any] | None = None,
        connector_for: Callable[[Any], ReadOnlyConnector] | None = None,
    ):
        self.catalog = catalog
        self.max_matches = max_matches
        self.config = config or {}
        self._connector_for = connector_for or (lambda target: open_connector(target, self.config))

    def link(self, question: str, candidate_refs: set[str]) -> list[EntityMatch]:
        patterns = self.catalog.ontology.get("identifier_patterns", [])
        values: list[tuple[str, str, dict]] = []
        seen: set[tuple[str, str]] = set()
        for item in patterns:
            try:
                pattern = re.compile(str(item["regex"]), re.I)
            except (KeyError, re.error):
                continue
            for match in pattern.finditer(question or ""):
                pair = (match.group(0), str(item.get("entity_type") or "unknown"))
                if pair in seen:
                    continue
                seen.add(pair)
                values.append((pair[0], pair[1], item))
        matches: list[EntityMatch] = []
        for value, entity_type, item in values:
            # 这条模式自己声明了表和列，就只查那一列，不扫候选表上的其它文本列。
            bound_table = resolve_identifier_table(item) if item.get("table") and item.get("column") else ""
            if bound_table:
                tables = [table for table in self.catalog.tables if table.ref == bound_table and table.ref in candidate_refs]
            else:
                tables = [table for table in self.catalog.tables if table.ref in candidate_refs]
            for table in tables:
                if not is_safe_identifier(table.name):
                    continue
                col_allowlist = {c.name for c in table.columns}
                for column in table.columns:
                    if bound_table and column.name != str(item["column"]):
                        continue
                    if not is_safe_identifier(column.name):
                        continue
                    dt = column.data_type.upper()
                    is_text = dt in {"TEXT", "VARCHAR", "CHAR"} or dt.startswith(("VARCHAR(", "CHAR("))
                    if column.primary_key or is_text:
                        try:
                            qtbl = quote_identifier(table.name, table.engine, allowlist={table.name})
                            qcol = quote_identifier(column.name, table.engine, allowlist=col_allowlist)
                            lhs = qcol if is_text else cast_text_expr(qcol, table.engine)
                            _, rows = self._connector_for(table.target).execute(
                                f"SELECT 1 FROM {qtbl} WHERE {lhs} = ? LIMIT 2",
                                [value],
                            )
                            count = len(rows) if rows else 0
                        except (ConnectorError, ValueError, OSError):
                            continue
                        if count:
                            matches.append(EntityMatch(value, table.ref, column.name, count, entity_type))
                            if len(matches) >= self.max_matches:
                                return matches
        return matches

