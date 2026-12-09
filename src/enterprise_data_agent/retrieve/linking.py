# 实体链接：从问题里抽出编号，只在声明的表和列上做只读、参数绑定的精确查找。
from __future__ import annotations
import re
from dataclasses import dataclass
from typing import Any, Callable
from ..catalog import Catalog, Table
from ..connector import ConnectorError, SqliteConnector, open_sqlite

_SQL_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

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
        connector_for: Callable[[Any], SqliteConnector] | None = None,
    ):
        self.catalog = catalog
        self.max_matches = max_matches
        self.config = config or {}
        self._connector_for = connector_for or (lambda path: open_sqlite(path, self.config))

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
            binding = item if item.get("table") and item.get("column") else None
            if binding:
                bound_table = str(binding["table"])
                if "." not in bound_table:
                    bound_table = f"{binding.get('system_id', '')}.{bound_table}".strip(".")
                tables = [table for table in self.catalog.tables if table.ref == bound_table and table.ref in candidate_refs]
            else:
                tables = [table for table in self.catalog.tables if table.ref in candidate_refs]
            for table in tables:
                for column in table.columns:
                    if binding:
                        bound_table = str(binding["table"])
                        if "." not in bound_table:
                            bound_table = f"{binding.get('system_id', '')}.{bound_table}".strip(".")
                        if table.ref != bound_table or column.name != str(binding["column"]):
                            continue
                    if not (_SQL_IDENTIFIER.fullmatch(table.name) and _SQL_IDENTIFIER.fullmatch(column.name)):
                        continue
                    if column.primary_key or column.data_type.upper() in {"TEXT", "VARCHAR", "CHAR"}:
                        try:
                            _, rows = self._connector_for(table.database_file).execute(
                                f'SELECT COUNT(*) FROM "{table.name}" WHERE CAST("{column.name}" AS TEXT) = ?',
                                [value],
                            )
                            count = int(rows[0][0] or 0) if rows else 0
                        except (ConnectorError, ValueError, OSError):
                            continue
                        if count:
                            matches.append(EntityMatch(value, table.ref, column.name, count, entity_type))
                            if len(matches) >= self.max_matches:
                                return matches
        return matches

