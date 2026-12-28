# 预检流水线：先路由，再检索候选表、精确匹配实体、检测歧义，并整理成下一阶段可用的 JSON。
from __future__ import annotations
import re
from pathlib import Path
from typing import Any, Callable
from .ambiguity import AmbiguityDetector
from ..catalog import Catalog, sample_distinct_values
from ..connector import open_connector, open_sqlite, quote_identifier
from .linking import EntityMatch, ExactEntityLinker
from .retrieval import Candidate, SemanticRetriever
from .routing import IntentRouter, merged_data_signals

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_EQ = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*'([^']*)'\s*$")


class Preflight:
    def __init__(
        self,
        catalog: Catalog,
        config: dict[str, Any] | None = None,
        *,
        embedder: Any = None,
        connector_for: Callable[[Any], Any] | None = None,
    ):
        self.catalog = catalog
        cfg = config or {}
        retrieval = cfg.get("retrieval", {})
        routing = cfg.get("routing", {})
        sqlite_cfg = cfg.get("sqlite", {})
        self.retriever = SemanticRetriever(catalog, retrieval, embedder=embedder)
        self.router = IntentRouter(routing.get("supported_external_tools", []), routing.get("mutation_verbs", []), routing.get("greetings", []), routing.get("external_tool_signals", {}), merged_data_signals(cfg, catalog.ontology), routing.get("confidence", {}), identifier_patterns=catalog.ontology.get("identifier_patterns", []), deny_phrases=routing.get("deny_phrases", []), greeting_max_extra_chars=int(routing.get("greeting_max_extra_chars", 16)))
        self.linker = ExactEntityLinker(
            catalog, int(sqlite_cfg["max_identifier_matches"]), config=cfg, connector_for=connector_for,
        )
        clarification = cfg.get("clarification")
        if not isinstance(clarification, dict):
            raise ValueError("config.clarification is required")
        self.ambiguity = AmbiguityDetector(
            catalog.ontology,
            clarification,
            lambda: _concept_value_samples(catalog, cfg, connector_for=connector_for),
        )
        self.top_tables = int(retrieval["top_tables"])
        self.top_systems = int(retrieval["top_systems"])

    def inspect(
        self,
        question: str,
        *,
        cached_systems: list[dict[str, Any]] | None = None,
        cached_candidates: list[Candidate] | None = None,
        cached_matches: list[EntityMatch] | None = None,
        allow_unclassified: bool = False,
    ) -> dict[str, Any]:
        route = self.router.classify(question)
        result: dict[str, Any] = {"question": question, "route": route.__dict__, "decision": route.intent}
        can_retrieve_unclassified = allow_unclassified or self.retriever._emb.active()
        allowed_intents = {"data_query", "data_exploration", "needs_classification"} if can_retrieve_unclassified else {"data_query", "data_exploration"}
        if route.intent not in allowed_intents:
            result["candidates"] = {"systems": [], "tables": []}
            result["entity_matches"] = []
            result["clarification"] = None
            return result
        if cached_systems is not None and cached_candidates is not None:
            systems, candidates = cached_systems, cached_candidates
        else:
            systems, candidates = self.retriever.retrieve(question)
        result["candidates"] = {
            "systems": systems,
            "tables": [c.__dict__ for c in candidates],
        }
        refs = {c.ref for c in candidates}
        if cached_matches is not None:
            entity_matches = cached_matches
        else:
            entity_matches = self.linker.link(question, refs)
        result["entity_matches"] = [m.__dict__ for m in entity_matches]
        clarification = self.ambiguity.detect(question)
        result["clarification"] = clarification
        if clarification:
            result["decision"] = "clarify"
        elif not candidates:
            result["decision"] = "insufficient_catalog_evidence"
        else:
            result["decision"] = "retrieval_ready"
        result["intent"] = route.intent
        result["selected_system"] = (
            str(systems[0]["system_id"]) if systems else (candidates[0].system_id if candidates else None)
        )
        tables_by_ref = {t.ref: t for t in self.catalog.tables}
        result["candidate_tables"] = [
            {"table": c.ref, "score": c.score, "grain": tables_by_ref[c.ref].grain}
            for c in candidates
        ]
        result["resolved_metric"] = self._resolve_metric(question) if result["decision"] == "retrieval_ready" else None
        result["resolved_entities"] = [
            {"entity_type": m.entity_type, "table": m.table, "column": m.column, "value": m.value, "match_type": "exact", "rows": m.rows}
            for m in entity_matches
        ]
        return result

    def _resolve_metric(self, question: str) -> dict[str, Any] | None:
        q = (question or "").casefold()
        matches = []
        for metric in self.catalog.ontology.get("metrics", []):
            aliases = [str(a) for a in metric.get("aliases", [])]
            if any(alias.casefold() in q for alias in aliases if alias):
                matches.append(metric)
        if len(matches) != 1:
            return None
        metric = matches[0]
        model = str(metric.get("model") or "")
        measure = str(metric.get("measure") or "")
        table = next((t for t in self.catalog.tables if t.ref == model), None)
        physical_column = measure if table and any(c.name == measure for c in table.columns) else None
        return {
            "canonical": str(metric.get("id") or ""),
            "physical_column": f"{model}.{physical_column}" if physical_column else None,
            "model": model,
            "measure": measure,
            "aggregation": str(metric.get("aggregation") or ""),
            "grain": str(metric.get("grain") or ""),
            "filters": list(metric.get("filters") or []),
            "authority": metric.get("authority"),
        }


def _concept_value_samples(
    catalog: Catalog,
    config: dict[str, Any],
    *,
    connector_for: Callable[[Any], Any] | None = None,
) -> dict[tuple[str, str], tuple[str, ...]]:
    """同一 concept 有多个维时，读各列的取值。上限用 ontology_profile.max_distinct_labels。"""
    profile = config.get("ontology_profile")
    if not isinstance(profile, dict):
        return {}
    limit = profile.get("max_distinct_labels")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
        return {}
    groups: dict[str, list] = {}
    for dim in catalog.ontology.get("dimensions") or []:
        concept = str(dim.get("concept") or "").strip()
        if concept:
            groups.setdefault(concept, []).append(dim)
    wanted = []
    for dims in groups.values():
        if len(dims) < 2:
            continue
        for dim in dims:
            field = str(dim.get("field") or "")
            if field:
                wanted.append((field, str(dim.get("role_filter") or "")))
    if not wanted:
        return {}
    out: dict[tuple[str, str], tuple[str, ...]] = {}
    for field, predicate in dict.fromkeys(wanted):
        values = _sample_column(catalog, config, field, predicate, limit, connector_for=connector_for)
        if values:
            out[(field, predicate)] = tuple(values)
    return out


def _sample_column(
    catalog: Catalog,
    config: dict[str, Any],
    field_id: str,
    predicate: str,
    limit: int,
    *,
    connector_for: Callable[[Any], Any] | None = None,
) -> list[str] | None:
    table_ref, _, column = str(field_id).rpartition(".")
    table = next((item for item in catalog.tables if item.ref == table_ref), None)
    if table is None:
        return None
    where = ""
    params: list[Any] = []
    parsed = _EQ.fullmatch(str(predicate or "").strip())
    if parsed:
        pred = parsed.group(1)
        if not _IDENT.fullmatch(pred):
            return None
        where = f" WHERE {quote_identifier(pred, table.engine)} = ?"
        params.append(parsed.group(2))
    open_fn = connector_for or (
        lambda target: open_sqlite(target, config) if isinstance(target, Path) else open_connector(target, config)
    )
    return sample_distinct_values(
        open_fn,
        table, column, limit, where=where, params=params,
    )
