# 歧义检测：角色或指标口径不明确时返回澄清问题，不擅自选定字段。
from __future__ import annotations
import re
from functools import lru_cache
from opencc import OpenCC
from typing import Any, Callable


# 默认分组词（可由 config.clarification.group_marks 覆盖）：剥掉之后「每个客户」才对得上名词「客户」。
_DEFAULT_GROUP_MARKS = ("每个", "各个", "按", "各")


@lru_cache(maxsize=1)
def _converter() -> OpenCC:
    return OpenCC("t2s")


def lexical_form(text: str) -> str:
    """Normalize Chinese script for lexical comparison only, never for stored values."""
    return _converter().convert(text) if text and not text.isascii() else text


def _without_group_marks(text: str, group_marks: tuple[str, ...] = _DEFAULT_GROUP_MARKS) -> str:
    for mark in group_marks:
        text = text.replace(mark, "")
    return text


def term_in_question(question: str, term: str, *, group_marks: tuple[str, ...] = _DEFAULT_GROUP_MARKS) -> bool:
    """中文按子串；英文按整词，避免 signed 命中 signed_amount。"""
    folded = str(term or "").casefold()
    if not folded:
        return False
    if not folded.isascii():
        haystack = question if folded in question else _without_group_marks(question, group_marks)
        return folded in haystack
    return re.search(r"(?<![A-Za-z0-9_])" + re.escape(folded) + r"(?![A-Za-z0-9_])", question) is not None


class AmbiguityDetector:
    def __init__(
        self,
        ontology: dict[str, Any],
        questions: dict[str, str] | None = None,
        samples: dict[tuple[str, str], tuple[str, ...]] | Callable[[], dict[tuple[str, str], tuple[str, ...]]] | None = None,
    ):
        self.cases = ontology.get("ambiguity_cases", [])
        self.dimensions = ontology.get("dimensions", [])
        self.metrics = {str(m.get("id") or ""): m for m in ontology.get("metrics", [])}
        self.questions = questions or {}
        raw_marks = self.questions.get("group_marks")
        self.group_marks: tuple[str, ...] = (
            tuple(str(m) for m in raw_marks if str(m))
            if isinstance(raw_marks, list)
            else _DEFAULT_GROUP_MARKS
        )
        # (field, role_filter) -> 该列在库里的取值。按需懒加载，避免 __init__ 期触发 DB I/O。
        if callable(samples):
            self._sample_loader: Callable[[], dict[tuple[str, str], tuple[str, ...]]] | None = samples
            self._samples_cache: dict[tuple[str, str], tuple[str, ...]] | None = None
        else:
            self._sample_loader = None
            self._samples_cache = samples or {}

    @property
    def samples(self) -> dict[tuple[str, str], tuple[str, ...]]:
        if self._samples_cache is None:
            self._samples_cache = self._sample_loader() if self._sample_loader is not None else {}
        return self._samples_cache

    def detect(self, question: str) -> dict[str, Any] | None:
        q = lexical_form(question or "").casefold()
        for case in self.cases:
            value = case.get("value")
            roles = [str(role) for role in case.get("candidate_roles") or []]
            if value and term_in_question(q, str(value), group_marks=self.group_marks):
                if len(roles) > 1 and not _one_explicit_role(q, roles, self.dimensions):
                    prompt = _clarification_text(case, self.questions, "role_question", value=value)
                    return {"kind": "dimension_role", "value": value, "options": roles, "question": prompt}
            term = case.get("term")
            term_aliases = case.get("terms") or (str(term).split("/") if term else [])
            matched_term = next((str(alias) for alias in term_aliases if term_in_question(q, str(alias), group_marks=self.group_marks)), None)
            if matched_term and len(roles) > 1 and not _one_explicit_role(q, roles, self.dimensions):
                prompt = _clarification_text(case, self.questions, "role_question", value=matched_term, term=matched_term)
                return {"kind": "dimension_role", "term": matched_term, "options": roles, "question": prompt}
            if matched_term:
                options = case.get("candidate_metrics", [])
                if len(options) > 1:
                    # Explicit cues are ontology data, not domain rules in code.
                    explicit_terms = [str(term) for term in case.get("disambiguating_terms", [])]
                    if not any(term and term_in_question(q, term) for term in explicit_terms):
                        prompt = _clarification_text(case, self.questions, "metric_question", term=matched_term)
                        return {
                            "kind": "metric",
                            "term": matched_term,
                            "options": options,
                            "option_labels": self._metric_option_labels(options),
                            "question": prompt,
                        }
        found = _concept_conflict(q, self.dimensions, self.questions)
        if found:
            return found
        return _sampled_value_conflict(q, self.dimensions, self.samples, self.questions)

    def _metric_option_labels(self, options: list) -> list[dict[str, Any]]:
        """澄清选项带上口径描述和所在模型，用户挑的是业务定义，不是裸 id。"""
        return metric_option_labels(options, self.metrics)


def metric_option_labels(
    options: list[Any],
    metrics_by_id: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """统一构造口径澄清选项的标签/模型/说明，供 AmbiguityDetector 与 QueryPlanner 共用。"""
    labels = []
    for option in options:
        metric = metrics_by_id.get(str(option)) or {}
        label = str(metric.get("display_name") or "")
        if not label:
            aliases = [str(a) for a in metric.get("aliases") or [] if a]
            label = aliases[0] if aliases else str(option)
        entry = {"id": str(option), "label": label, "model": str(metric.get("model") or "")}
        description = str(metric.get("description") or "").strip()
        if description:
            entry["description"] = description
        labels.append(entry)
    return labels


def _concept_conflict(
    question: str,
    dimensions: list,
    questions: dict[str, str],
) -> dict[str, Any] | None:
    """同一 concept 有多个维，问句点到了它们的共同说法，又没点名一个角色。"""
    groups: dict[str, list] = {}
    for dim in dimensions:
        concept = str(dim.get("concept") or "").strip()
        if concept:
            groups.setdefault(concept, []).append(dim)
    for concept, dims in groups.items():
        roles = [str(dim.get("id") or "") for dim in dims if dim.get("id")]
        if len(roles) < 2 or _one_explicit_role(question, roles, dimensions):
            continue
        labels = _shared_alias_labels(dims)
        if term_in_question(question, concept):
            labels = [concept, *labels]
        mentioned = [label for label in labels if term_in_question(question, label)]
        if not mentioned:
            continue
        mentioned.sort(key=len, reverse=True)
        try:
            prompt = _clarification_text({}, questions, "role_question", value=mentioned[0])
        except ValueError:
            return None
        return {
            "kind": "dimension_role",
            "term": mentioned[0],
            "options": roles,
            "question": prompt,
        }
    return None


def _shared_alias_labels(dims: list) -> list[str]:
    groups = []
    for dim in dims:
        aliases = [str(alias) for alias in dim.get("aliases") or [] if len(str(alias)) >= 2]
        if not aliases:
            return []
        groups.append(aliases)
    found: list[str] = []
    seen: set[str] = set()
    for alias in groups[0]:
        for length in range(len(alias), 1, -1):
            for start in range(0, len(alias) - length + 1):
                piece = alias[start:start + length]
                if piece in seen:
                    continue
                if all(any(piece in other for other in group) for group in groups[1:]):
                    seen.add(piece)
                    found.append(piece)
    return found


def _sampled_value_conflict(
    question: str,
    dimensions: list,
    samples: dict[tuple[str, str], tuple[str, ...]],
    questions: dict[str, str],
) -> dict[str, Any] | None:
    """问句里的取值落在同一 concept 的多列上，又没点名一个角色。"""
    if not samples:
        return None
    groups: dict[str, list] = {}
    for dim in dimensions:
        concept = str(dim.get("concept") or "").strip()
        if concept:
            groups.setdefault(concept, []).append(dim)
    for dims in groups.values():
        roles = [str(dim.get("id") or "") for dim in dims if dim.get("id")]
        if len(roles) < 2 or _one_explicit_role(question, roles, dimensions):
            continue
        hits: dict[str, list[str]] = {}
        for dim in dims:
            key = (str(dim.get("field") or ""), str(dim.get("role_filter") or ""))
            dim_id = str(dim.get("id") or "")
            for value in samples.get(key, ()):
                text = str(value).strip()
                if len(text) >= 2 and term_in_question(question, text):
                    hits.setdefault(text, []).append(dim_id)
        mentioned = []
        for value, found_roles in hits.items():
            uniq = list(dict.fromkeys(found_roles))
            if len(uniq) > 1:
                mentioned.append((value, uniq))
        if not mentioned:
            continue
        mentioned.sort(key=lambda item: (-len(item[0]), question.find(item[0])))
        value, found_roles = mentioned[0]
        try:
            prompt = _clarification_text({}, questions, "role_question", value=value)
        except ValueError:
            return None
        return {
            "kind": "dimension_role",
            "value": value,
            "options": found_roles,
            "question": prompt,
        }
    return None


def _one_explicit_role(question: str, roles: list, dimensions: list) -> bool:
    """问句里恰好一个角色的别名。没有点名，或点了多个，都不能代选。"""
    aliases = {
        str(item.get("id")): [str(alias) for alias in item.get("aliases") or []]
        for item in dimensions
    }
    explicit = [
        role for role in roles
        if any(alias and term_in_question(question, alias) for alias in aliases.get(str(role), []))
    ]
    return len(set(explicit)) == 1


def _clarification_text(case: dict[str, Any], questions: dict[str, str], key: str, **fields: str) -> str:
    text = str(case.get("clarification_question") or "").strip() or str(questions.get(key) or "").strip()
    if not text:
        raise ValueError(f"clarification question {key} is required")
    return text.format(**fields)
