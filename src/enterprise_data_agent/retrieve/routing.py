# 意图路由：用规则区分数据问题、闲聊、外部工具、写操作和暂不支持的请求。
from __future__ import annotations
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Route:
    intent: str
    confidence: float
    reason: str
    tool: str | None = None


def ontology_data_signals(ontology: dict) -> list[str]:
    """业务词从实体显示名和指标/维别名来，不写进路由配置。"""
    terms: list[str] = []
    for entity in ontology.get("canonical_entities") or []:
        label = str(entity.get("display_name") or "").strip()
        if label:
            terms.append(label)
    for bucket in ("metrics", "dimensions"):
        for item in ontology.get(bucket) or []:
            for alias in item.get("aliases") or []:
                text = str(alias).strip()
                if text:
                    terms.append(text)
            vmap = item.get("value_labels")
            if isinstance(vmap, dict):
                for labels in vmap.values():
                    if isinstance(labels, list):
                        for lbl in labels:
                            text = str(lbl).strip()
                            if text:
                                terms.append(text)
    return list(dict.fromkeys(terms))


def merged_data_signals(config: dict, ontology: dict | None = None) -> list[str]:
    generic = [str(item) for item in (config.get("routing") or {}).get("data_signals") or [] if str(item).strip()]
    extra = ontology_data_signals(ontology or {})
    return list(dict.fromkeys([*generic, *extra]))


_SQL_MUTATION_RE = re.compile(
    r"\b(?:drop\s+(?:table|database|schema|index|view)|delete\s+from|truncate\s+(?:table\s+)?|insert\s+into|update\s+[a-z_][a-z0-9_]*\s+set|alter\s+table)\b",
    re.I,
)


def _is_mutation_request(low: str, verbs: list[str]) -> bool:
    """仅拦截明确的 SQL 写指令/DDL 与配置中的显式删除指令；自然语言改数据交由只读工具集与 Connector 兜底。"""
    if any(v.isascii() for v in verbs if v) and _SQL_MUTATION_RE.search(low):
        return True
    return any((not v.isascii()) and v in low for v in verbs if v)


class IntentRouter:
    """High-precision pre-router. Long-tail classification will be model-backed later."""
    def __init__(self, supported_external_tools: list[str] | None = None, mutation_verbs: list[str] | None = None, greetings: list[str] | None = None, external_tool_signals: dict[str, list[str]] | None = None, data_signals: list[str] | None = None, confidence: dict[str, float] | None = None, identifier_patterns: list | None = None, deny_phrases: list[str] | None = None, char_fold: dict[str, str] | None = None):
        self._fold_table = str.maketrans(char_fold) if isinstance(char_fold, dict) and char_fold else None
        self.external_tools = set(supported_external_tools or [])
        self.mutation_verbs = [v.casefold() for v in (mutation_verbs or [])]
        self.greetings = [v.casefold() for v in (greetings or [])]
        self.external_tool_signals = {
            tool: [str(v).casefold() for v in signals]
            for tool, signals in (external_tool_signals or {}).items()
        }
        self.data_signals = [
            (v.translate(self._fold_table) if self._fold_table else v).casefold()
            for v in (data_signals or [])
        ]
        self.deny_phrases = [v.casefold() for v in (deny_phrases or []) if str(v).strip()]
        self.confidence = confidence or {}
        self.identifier_patterns = []
        for item in identifier_patterns or []:
            raw = str(item.get("regex") or "") if isinstance(item, dict) else ""
            if not raw:
                continue
            try:
                self.identifier_patterns.append(re.compile(raw, re.I))
            except re.error:
                continue

    def _confidence(self, key: str) -> float:
        return float(self.confidence[key])

    def classify(self, question: str) -> Route:
        q = (question or "").strip()
        folded = q.translate(self._fold_table) if self._fold_table else q
        low = folded.casefold()
        if not q:
            return Route("unsupported", self._confidence("unsupported_empty"), "empty question")
        if _is_mutation_request(low, self.mutation_verbs):
            return Route("unsafe", self._confidence("unsafe"), "mutation request; connector is read-only")
        if low in self.greetings:
            return Route("smalltalk", self._confidence("smalltalk"), "greeting or social reply")
        for tool, signals in self.external_tool_signals.items():
            if any(signal in low for signal in signals):
                if tool in self.external_tools:
                    return Route("external_tool", self._confidence("external_tool"), "external tool signal detected", tool)
                return Route("unsupported", self._confidence("unsupported_tool"), "required external tool is not configured")
        if any(term in low for term in self.deny_phrases):
            return Route("denied", self._confidence("denied"), "sensitive request denied")
        if any(x in low for x in self.data_signals):
            return Route("data_query", self._confidence("data_query"), "business/data signal detected")
        if any(pattern.search(q) for pattern in self.identifier_patterns):
            return Route("data_query", self._confidence("identifier"), "identifier pattern matched")
        return Route("needs_classification", self._confidence("needs_classification"), "ambiguous request; model router required")
