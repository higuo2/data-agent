# 槽位：只提出指标、维度、时间和过滤值。不能带 SQL、连接或字段引用。
from __future__ import annotations
import copy
import re
from dataclasses import dataclass, field
from typing import Any
from ..catalog import merge_lexical_legacy
from ..retrieve.ambiguity import term_in_question
from ..retrieve.retrieval import _char_ngrams
from .semantic import SemanticRequest

_ANSWER_SPLIT = re.compile(r"[\s,，。；;、]+")
_EVIDENCE_TOKEN = re.compile(r"[A-Za-z0-9\u4e00-\u9fff]+")
_ALIAS_MODES = frozenset({"exact", "ngram", "subsequence"})

# 向后兼容别名：统一收口到 SemanticRequest，不再维护平行 SlotProposal 类。
SlotProposal = SemanticRequest


@dataclass
class SessionState:
    original_question: str = ""
    answers: list[str] = field(default_factory=list)
    pending_clarification: dict[str, Any] | None = None
    resolved_choices: dict[str, str] = field(default_factory=dict)
    resolved_choice_values: dict[str, str] = field(default_factory=dict)
    partial_plan: dict[str, Any] | None = None
    closed: bool = False
    semantic_request: dict[str, Any] | None = None
    history: list[dict[str, Any]] = field(default_factory=list)

    def working_question(self) -> str:
        parts = [self.original_question, *self.answers]
        return " ".join(part for part in parts if part).strip()

    def reset_for_new_question(self, question: str) -> None:
        # 新问题清空单轮澄清暂存，但保留已完成轮次的 history 以支持多轮追问下钻。
        self.original_question = question
        self.answers = []
        self.resolved_choices = {}
        self.resolved_choice_values = {}
        self.partial_plan = None
        self.semantic_request = None

    def record_turn(self, entry: dict[str, Any], *, max_turns: int = 5) -> None:
        if max_turns <= 0:
            self.history = []
            return
        self.history.append(copy.deepcopy(entry))
        if len(self.history) > max_turns:
            self.history = self.history[-max_turns:]

    def recent_metric_ids(self) -> set[str]:
        found: set[str] = set()
        for turn in self.history:
            for q in turn.get("queries") or []:
                for mid in q.get("metric_ids") or []:
                    if mid:
                        found.add(str(mid))
        return found

    def recent_system_ids(self) -> set[str]:
        found: set[str] = set()
        for turn in self.history:
            for q in turn.get("queries") or []:
                sid = str(q.get("source_id") or "").strip()
                if sid:
                    found.add(sid)
        return found

    def snapshot(self) -> "SessionState":
        return copy.deepcopy(self)

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "original_question": self.original_question,
            "answers": list(self.answers),
            "pending_clarification": dict(self.pending_clarification) if self.pending_clarification else None,
            "resolved_choices": dict(self.resolved_choices),
            "partial_plan": dict(self.partial_plan) if self.partial_plan else None,
            "closed": self.closed,
            "semantic_request": dict(self.semantic_request) if self.semantic_request else None,
        }
        if self.resolved_choice_values:
            payload["resolved_choice_values"] = dict(self.resolved_choice_values)
        if self.history:
            payload["history"] = copy.deepcopy(self.history)
        return payload


def record_clarification_choice(session: SessionState, chosen: str, answer: str) -> None:
    """记录澄清选定的指标/维角色；若澄清本身绑定了具体值（如城市「上海」），一并保留供恢复过滤。"""
    pending = session.pending_clarification or {}
    kind = clarification_kind_key(pending)
    session.resolved_choices[kind] = chosen
    val = str(pending.get("value") or "").strip()
    if val:
        session.resolved_choice_values[kind] = val
    session.answers.append(answer)
    session.pending_clarification = None
    session.partial_plan = None


def apply_session_slots(slots: SemanticRequest, session: SessionState) -> SemanticRequest:
    """把澄清选定的指标/维角色与对应被澄清值写回请求，避免角色澄清后丢失原值过滤。"""
    from dataclasses import replace

    metric_ids = list(slots.metric_ids)
    dimension_ids = list(slots.dimension_ids)
    dimension_filters = list(slots.dimension_filters)
    in_values = list(slots.in_values)
    chosen_metric = session.resolved_choices.get("metric")
    if chosen_metric:
        metric_ids = [chosen_metric]
    chosen_dim = session.resolved_choices.get("dimension_role")
    if chosen_dim and chosen_dim not in dimension_ids:
        dimension_ids.append(chosen_dim)
    clarified_val = str(session.resolved_choice_values.get("dimension_role") or "").strip()
    if chosen_dim and clarified_val:
        if slots.source == "model":
            already = any(
                str(df.get("dimension_id") or "") == chosen_dim and clarified_val in (df.get("values") or [])
                for df in dimension_filters
            )
            if not already:
                dimension_filters.append({"dimension_id": chosen_dim, "op": "eq", "values": [clarified_val]})
        elif clarified_val not in in_values:
            in_values.append(clarified_val)
    return replace(
        slots,
        metric_ids=tuple(metric_ids),
        dimension_ids=tuple(dimension_ids),
        dimension_filters=tuple(dimension_filters),
        in_values=tuple(in_values),
    )


def extract_slots(question: str, ontology: dict[str, Any], config: dict[str, Any]) -> SemanticRequest:
    config = merge_lexical_legacy(config)
    cfg = _slot_config(config)
    folded_q = fold_text(question or "", config)
    q = folded_q.casefold()
    usable = [item for item in ontology.get("metrics", []) if not _is_candidate(item)]
    metrics = _ranked_ids(q, usable, cfg)
    if not metrics and cfg["alias_match"] != "exact":
        metrics = _ngram_ranked_ids(q, usable, cfg)
    # 只有候选指标对上时仍记下，计划阶段拒绝执行，避免没口径就汇总。
    if not metrics:
        exact, _fuzzy = _partition_hits(q, [item for item in ontology.get("metrics", []) if _is_candidate(item)], cfg)
        metrics = tuple(exact[:1]) if len(exact) == 1 else ()
    dimensions = _all_ids(q, ontology.get("dimensions", []), cfg)
    time_phrases = matched_time_phrases(q, config)
    currency_codes = tuple(dict.fromkeys(
        str(item.get("code") or "")
        for item in config.get("planner", {}).get("currency_mentions", [])
        if str(item.get("phrase") or "").casefold() in q and item.get("code")
    ))
    grain, grain_conflict = _time_bucket_grain(q, config)
    comparisons = _comparisons(question or "", config)
    top_n, top_conflict = _top_n(question or "", config)
    in_values = _in_values(question or "", ontology, config, metrics, dimensions)
    extracted = list(time_phrases)
    extracted.extend(currency_codes)
    extracted.extend(metrics)
    extracted.extend(dimensions)
    if grain:
        extracted.append(f"time_bucket:{grain}")
    if comparisons:
        extracted.append("comparison")
    if in_values:
        extracted.append("in_values")
    if top_n:
        extracted.append(f"top_n:{top_n}")
    unmatched = []
    if grain_conflict:
        unmatched.append("time_bucket")
    if top_conflict:
        unmatched.append("top_n")
    for signal in cfg["unsupported_constraint_signals"]:
        phrases = [str(p) for p in signal.get("phrases") or [] if p]
        if any(phrase.casefold() in q for phrase in phrases):
            unmatched.append(str(signal.get("id") or "unsupported_constraint"))
            extracted.append(str(signal.get("id") or "unsupported_constraint"))
    return SemanticRequest(
        question=question or "",
        metric_ids=metrics,
        dimension_ids=dimensions,
        time_phrases=time_phrases,
        currency_codes=currency_codes,
        extracted_constraints=tuple(dict.fromkeys(extracted)),
        unmatched_constraints=tuple(dict.fromkeys(unmatched)),
        source="lexical",
        time_bucket_grain=grain,
        comparisons=comparisons,
        in_values=in_values,
        top_n=top_n,
    )


def fold_text(text: str, config: dict[str, Any] | None) -> str:
    """按 config.slot_filling.char_fold 做可配置字符折疊（如繁簡統一），零硬編碼。"""
    raw = text or ""
    if not raw or not config:
        return raw
    mapping = _slot_config(config).get("char_fold") or {}
    if not mapping:
        return raw
    return raw.translate(str.maketrans(mapping))


def merge_clarification_answer(
    answer: str,
    clarification: dict[str, Any],
    ontology: dict[str, Any],
    config: dict[str, Any] | None = None,
) -> str | None:
    options = [str(item) for item in clarification.get("options") or []]
    if not options:
        return None
    text = fold_text((answer or "").strip(), config).casefold()
    if not text:
        return None
    exact = [item for item in options if item.casefold() == text]
    if len(exact) == 1:
        return exact[0]
    dims = {str(d.get("id") or ""): d for d in ontology.get("dimensions", [])}
    metrics = {str(m.get("id") or ""): m for m in ontology.get("metrics", [])}
    parts = [part for part in _ANSWER_SPLIT.split(text) if part]
    exact_alias_hits: list[str] = []
    hits: list[str] = []
    for option in options:
        labels = [option]
        record = dims.get(option) or metrics.get(option) or {}
        labels.extend(str(a) for a in record.get("aliases", []) if a)
        folded_labels = [fold_text(label, config).casefold() for label in labels if label]
        if any(text == label or any(part == label for part in parts) for label in folded_labels):
            exact_alias_hits.append(option)
        if any(_label_hit(text, label) or any(_label_hit(part, label) for part in parts) for label in folded_labels):
            hits.append(option)
    unique_exact = list(dict.fromkeys(exact_alias_hits))
    if len(unique_exact) == 1:
        return unique_exact[0]
    unique = list(dict.fromkeys(hits))
    if len(unique) == 1:
        return unique[0]
    return None


def _label_hit(text: str, label: str) -> bool:
    return bool(text) and (text == label or text in label or label in text)


def is_abandon(answer: str, config: dict[str, Any]) -> bool:
    phrases = {fold_text(str(p), config).casefold() for p in _slot_config(config)["abandon_phrases"] if p}
    return fold_text((answer or "").strip(), config).casefold() in phrases


def clarification_kind_key(clarification: dict[str, Any]) -> str:
    return str(clarification.get("kind") or "slot")


def _slot_config(config: dict[str, Any]) -> dict[str, Any]:
    config = merge_lexical_legacy(config)
    raw = dict(config.get("slot_filling") or {})
    mode = str(raw.get("alias_match") or "subsequence").casefold()
    if mode not in _ALIAS_MODES:
        raise ValueError(f"slot_filling.alias_match must be one of {sorted(_ALIAS_MODES)}")
    min_len = int(raw.get("min_alias_length") or 2)
    if min_len < 1:
        raise ValueError("slot_filling.min_alias_length must be >= 1")
    signals = raw.get("unsupported_constraint_signals") or []
    if not isinstance(signals, list):
        raise ValueError("slot_filling.unsupported_constraint_signals must be a list")
    abandon = raw.get("abandon_phrases") or []
    if not isinstance(abandon, list):
        raise ValueError("slot_filling.abandon_phrases must be a list")
    if "value_connectors" not in raw or not isinstance(raw["value_connectors"], list):
        raise ValueError("slot_filling.value_connectors must be a list")
    connectors = [str(item) for item in raw["value_connectors"] if str(item).strip()]
    strip_tokens = raw.get("strip_tokens") or []
    if not isinstance(strip_tokens, list):
        raise ValueError("slot_filling.strip_tokens must be a list")
    generic_terms = raw.get("generic_metric_terms") or []
    if not isinstance(generic_terms, list):
        raise ValueError("slot_filling.generic_metric_terms must be a list")
    reject_markers = raw.get("value_reject_markers") or []
    if not isinstance(reject_markers, list):
        raise ValueError("slot_filling.value_reject_markers must be a list")
    ngram_sizes = tuple(int(v) for v in (raw.get("metric_ngram_sizes") or []))
    if any(size < 1 for size in ngram_sizes):
        raise ValueError("slot_filling.metric_ngram_sizes must contain positive integers")
    overlap = raw.get("min_metric_ngram_overlap")
    overlap = 1.0 if overlap is None else float(overlap)
    if overlap <= 0 or overlap > 1:
        raise ValueError("slot_filling.min_metric_ngram_overlap must be in (0, 1]")
    raw_fold = raw.get("char_fold") or {}
    if not isinstance(raw_fold, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) or len(k) != 1 or len(v) != 1
        for k, v in raw_fold.items()
    ):
        raise ValueError("slot_filling.char_fold must be a mapping of single characters")
    return {
        "alias_match": mode,
        "min_alias_length": min_len,
        "unsupported_constraint_signals": signals,
        "abandon_phrases": abandon,
        "value_connectors": connectors,
        "strip_tokens": strip_tokens,
        "generic_metric_terms": [str(item).strip() for item in generic_terms if str(item).strip()],
        "value_reject_markers": [str(item) for item in reject_markers if str(item).strip()],
        "metric_ngram_sizes": ngram_sizes,
        "min_metric_ngram_overlap": overlap,
        "char_fold": dict(raw_fold),
    }


def _is_candidate(record: dict[str, Any]) -> bool:
    return str(record.get("status") or "").casefold() == "candidate"


def matched_time_phrases(text: str, config: dict[str, Any]) -> tuple[str, ...]:
    """配置里的「去年」，以及绝对年份正则（如 2025 年）在问句里的原文。"""
    found: list[str] = []
    haystack = text or ""
    for item in (config.get("planner") or {}).get("time_phrases") or []:
        regex = str(item.get("regex") or "").strip()
        if regex:
            try:
                found.extend(match.group(0) for match in re.finditer(regex, haystack))
            except re.error:
                continue
            continue
        phrase = str(item.get("phrase") or "")
        if phrase and phrase.casefold() in haystack.casefold():
            found.append(phrase)
    unique = list(dict.fromkeys(found))
    # 丢掉被更长命中包含的嵌套短语（例如「2025 年」被「2025 年第四季度」包含）。
    kept = [
        item for item in unique
        if not any(other != item and item.casefold() in other.casefold() for other in unique)
    ]
    return tuple(kept)


def _ranked_ids(question: str, records: list[dict[str, Any]], cfg: dict[str, Any]) -> tuple[str, ...]:
    exact, fuzzy = _partition_hits(question, records, cfg)
    chosen = exact or fuzzy
    return tuple(chosen[:1]) if len(chosen) == 1 else ()


def _ngram_ranked_ids(question: str, records: list[dict[str, Any]], cfg: dict[str, Any]) -> tuple[str, ...]:
    sizes = cfg["metric_ngram_sizes"]
    if not sizes:
        return ()
    qgrams = _char_ngrams(question, sizes)
    if not qgrams:
        return ()
    threshold = cfg["min_metric_ngram_overlap"]
    best_ids: list[str] = []
    best_score = 0.0
    for record in records:
        ident = str(record.get("id") or "")
        if not ident:
            continue
        scores = []
        for alias in record.get("aliases", []) or []:
            grams = _char_ngrams(str(alias), sizes)
            if grams:
                scores.append(len(grams & qgrams) / len(grams))
        score = max(scores) if scores else 0.0
        if score < threshold:
            continue
        if score > best_score:
            best_ids = [ident]
            best_score = score
        elif score == best_score and ident not in best_ids:
            best_ids.append(ident)
    return tuple(best_ids[:1]) if len(best_ids) == 1 else ()


def _all_ids(question: str, records: list[dict[str, Any]], cfg: dict[str, Any]) -> tuple[str, ...]:
    exact, fuzzy = _partition_hits(question, records, cfg)
    return tuple(exact or fuzzy)


def _partition_hits(question: str, records: list[dict[str, Any]], cfg: dict[str, Any]) -> tuple[list[str], list[str]]:
    exact: list[str] = []
    fuzzy: list[str] = []
    for record in records:
        ident = str(record.get("id") or "")
        if not ident:
            continue
        aliases = [str(a) for a in record.get("aliases", []) if a]
        kind = _best_alias_hit(question, aliases, cfg)
        if kind == "exact":
            exact.append(ident)
        elif kind == "subsequence":
            fuzzy.append(ident)
    return exact, fuzzy


def _best_alias_hit(question: str, aliases: list[str], cfg: dict[str, Any]) -> str | None:
    """精确子串/整词别名命中（停用容易误撞短中文别名的子序列匹配）。"""
    for alias in aliases:
        folded = alias.casefold()
        if folded and term_in_question(question, folded):
            return "exact"
    return None


def normalize_bucket_grain(grain: str, pcfg: dict[str, Any]) -> str:
    raw = str(grain or "").strip().casefold()
    aliases = {
        "daily": "day",
        "monthly": "month",
        "quarterly": "quarter",
        "yearly": "year",
        "annually": "year",
        "annual": "year",
    }
    if raw in aliases:
        return aliases[raw]
    for item in pcfg.get("time_bucket_phrases") or []:
        phrase = str(item.get("phrase") or "").strip().casefold()
        mapped = str(item.get("grain") or "").strip().casefold()
        if phrase and mapped and phrase == raw:
            return mapped
    return raw


def _time_bucket_grain(question: str, config: dict[str, Any]) -> tuple[str | None, bool]:
    grains = []
    for item in config.get("planner", {}).get("time_bucket_phrases", []):
        phrase = str(item.get("phrase") or "")
        grain = str(item.get("grain") or "").casefold()
        if phrase and grain and phrase.casefold() in question:
            grains.append(grain)
    unique = list(dict.fromkeys(grains))
    if len(unique) == 1:
        return unique[0], False
    if len(unique) > 1:
        return None, True
    return None, False


def _comparisons(question: str, config: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    patterns = sorted(
        list(config.get("planner", {}).get("comparison_patterns") or []),
        key=lambda item: len(str(item.get("phrase") or "")),
        reverse=True,
    )
    used: list[tuple[int, int]] = []
    found: list[dict[str, Any]] = []
    for item in patterns:
        phrase = str(item.get("phrase") or "")
        op = str(item.get("op") or "").casefold()
        if not phrase or not op:
            continue
        for match in re.finditer(re.escape(phrase) + r"\s*(\d+(?:\.\d+)?)", question):
            span = match.span()
            if any(span[0] < end and span[1] > start for start, end in used):
                continue
            used.append(span)
            raw = match.group(1)
            value: int | float = int(raw) if re.fullmatch(r"\d+", raw) else float(raw)
            found.append({"op": op, "value": value})
    return tuple(found)


def _top_n(question: str, config: dict[str, Any]) -> tuple[int | None, bool]:
    regex_ns: list[int] = []
    phrase_ns: list[int] = []
    for item in config.get("planner", {}).get("top_n_patterns") or []:
        regex = item.get("regex")
        if regex:
            match = re.search(str(regex), question)
            if match:
                regex_ns.append(int(match.group(1)))
            continue
        phrase = str(item.get("phrase") or "")
        if phrase and phrase.casefold() in question.casefold() and item.get("n") is not None:
            phrase_ns.append(int(item["n"]))
    ns = regex_ns or phrase_ns
    unique = list(dict.fromkeys(ns))
    if len(unique) == 1:
        return unique[0], False
    if len(unique) > 1:
        return None, True
    return None, False


def _in_values(
    question: str,
    ontology: dict[str, Any],
    config: dict[str, Any],
    metric_ids: tuple[str, ...],
    dimension_ids: tuple[str, ...],
) -> tuple[str, ...]:
    cfg = _slot_config(config)
    time_ids = {
        str(dim.get("id") or "")
        for dim in ontology.get("dimensions", [])
        if dim.get("time_role")
    }
    role_dims = [ident for ident in dimension_ids if ident not in time_ids]
    if len(role_dims) != 1:
        return ()
    values = []
    for case in ontology.get("ambiguity_cases", []):
        value = str(case.get("value") or "").strip()
        if value and value.casefold() in question.casefold():
            values.append(value)
    leftover = question
    removals: list[str] = [str(t) for t in cfg["strip_tokens"] if t]
    records = {str(item.get("id") or ""): item for item in ontology.get("metrics", [])}
    records.update({str(item.get("id") or ""): item for item in ontology.get("dimensions", [])})
    for ident in (*metric_ids, *dimension_ids):
        removals.extend(str(a) for a in (records.get(ident) or {}).get("aliases", []) if a)
    for rel in ontology.get("relationships", []):
        removals.extend(str(a) for a in rel.get("aliases", []) or [] if a)
    for entity in ontology.get("canonical_entities", []):
        name = str(entity.get("display_name") or "").strip()
        if name:
            removals.append(name)
    for item in config.get("planner", {}).get("time_phrases", []):
        removals.append(str(item.get("phrase") or ""))
    for item in config.get("planner", {}).get("currency_mentions", []):
        removals.append(str(item.get("phrase") or ""))
    for item in config.get("planner", {}).get("time_bucket_phrases", []):
        removals.append(str(item.get("phrase") or ""))
    for item in config.get("planner", {}).get("comparison_patterns", []):
        removals.append(str(item.get("phrase") or ""))
    removals = [item for item in removals if item]
    removals.sort(key=len, reverse=True)
    for token in removals:
        leftover = re.sub(re.escape(token), " ", leftover, flags=re.I)
    if not any(connector in question for connector in cfg["value_connectors"]):
        return tuple(values)
    leftover = re.sub(r"[？?。！!；;]", " ", leftover)
    leftover = re.sub(r"\d+(?:\.\d+)?", " ", leftover)
    split_pat = "|".join(re.escape(c) for c in cfg["value_connectors"] + [" ", ",", "，"])
    parts = [part.strip() for part in re.split(split_pat, leftover) if part.strip()]
    markers = [str(item) for item in cfg["value_reject_markers"] if item]
    for part in parts:
        if len(part) < 2 or len(part) > 10 or part in values:
            continue
        if any(ch in part for ch in "()（）[]【】"):
            continue
        folded = part.casefold()
        if any(marker.casefold() in folded for marker in markers):
            continue
        if any(
            alias.casefold().startswith(part.casefold()) or part.casefold() in alias.casefold()
            for alias in removals if alias
        ):
            continue
        values.append(part)
    return tuple(values)


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _evidence_tokens(text: str) -> set[str]:
    return {x.casefold() for x in _EVIDENCE_TOKEN.findall(text or "") if len(x) > 1}


def _strip_generic_terms(text: str, generics: list[str]) -> str:
    cleaned = text
    for term in sorted(generics, key=len, reverse=True):
        if not term:
            continue
        low = term.casefold()
        if low.isascii():
            cleaned = re.sub(r"(?<![a-z0-9_])" + re.escape(low) + r"(?![a-z0-9_])", " ", cleaned)
        else:
            cleaned = cleaned.replace(low, " ")
    return cleaned


def _term_evidence_score(
    question: str,
    aliases: list[str],
    extra_terms: list[str],
    config: dict[str, Any],
    *,
    strip_generic: bool = False,
) -> float:
    """评估模型提交的认证指标/维度与问句之间的词法/子串/ngram 重叠证据分。"""
    cfg = _slot_config(config)
    text = fold_text(question or "", config).casefold()
    hit = _best_alias_hit(text, aliases, cfg)
    if hit == "exact":
        return 1.0
    if hit == "subsequence":
        return 0.8
    generics = cfg.get("generic_metric_terms") or []
    q_eff = _strip_generic_terms(text, generics) if strip_generic and generics else text
    sizes = cfg["metric_ngram_sizes"]
    qgrams = _char_ngrams(q_eff, sizes) if sizes else set()
    qtokens = _evidence_tokens(q_eff)
    best = 0.0
    for term in (*aliases, *extra_terms):
        if not term:
            continue
        folded_term = fold_text(term, config).casefold()
        t_eff = _strip_generic_terms(folded_term, generics) if strip_generic and generics else folded_term
        if not t_eff.strip():
            continue
        if sizes and qgrams and _has_cjk(t_eff):
            grams = _char_ngrams(t_eff, sizes)
            if grams:
                best = max(best, len(grams & qgrams) / len(grams))
        ttokens = _evidence_tokens(t_eff)
        if qtokens and ttokens:
            best = max(best, len(qtokens & ttokens) / len(ttokens))
    return best


def is_explicit_group_by(
    question: str,
    dimension_ids: tuple[str, ...],
    in_values: tuple[str, ...],
    ontology: dict[str, Any],
    dimensions_by_id: dict[str, dict[str, Any]],
) -> bool:
    """用户显式「按<维>」分组、未传过滤值且问句不含歧义值时，跳过词法连接词取值见证。"""
    if in_values or len(dimension_ids) != 1:
        return False
    qfold = (question or "").casefold()
    if any(
        str(case.get("value") or "").strip().casefold() in qfold
        for case in ontology.get("ambiguity_cases", [])
        if str(case.get("value") or "").strip()
    ):
        return False
    aliases = (dimensions_by_id.get(dimension_ids[0]) or {}).get("aliases") or []
    return any(f"按{str(a).casefold()}" in qfold for a in aliases if a)


def dimension_evidence_score(
    question: str,
    dim: dict[str, Any],
    ontology: dict[str, Any],
    metrics_by_id: dict[str, dict[str, Any]],
    metric_ids: tuple[str, ...],
    config: dict[str, Any],
) -> float:
    """剥离已选指标别名后再评估维度与问句的语义/词法证据，拦截零证据幻觉分组维。"""
    text = fold_text(question or "", config).casefold()
    dim_id = str(dim.get("id") or "")
    for case in ontology.get("ambiguity_cases", []):
        val = str(case.get("value") or "").strip().casefold()
        roles = {str(r.get("dimension") or "") for r in case.get("roles", [])}
        if val and val in text and dim_id in roles:
            return 1.0
    aliases = [fold_text(str(alias), config) for alias in dim.get("aliases") or [] if alias]
    vmap = dim.get("value_labels")
    if isinstance(vmap, dict):
        for code, labels in vmap.items():
            raw_code = str(code or "").strip()
            if raw_code:
                aliases.append(raw_code)
            if isinstance(labels, list):
                aliases.extend(fold_text(str(lbl).strip(), config) for lbl in labels if str(lbl or "").strip())
    cfg = _slot_config(config)
    if _best_alias_hit(text, aliases, cfg) == "exact":
        return 1.0
    stripped = text
    metric_aliases = sorted(
        (
            str(a).casefold()
            for mid in metric_ids
            for a in (metrics_by_id.get(mid) or {}).get("aliases") or []
            if a
        ),
        key=len,
        reverse=True,
    )
    for alias in metric_aliases:
        stripped = stripped.replace(alias, " ")
    return _term_evidence_score(
        stripped, aliases,
        [str(dim.get("display_name") or ""), str(dim.get("concept") or ""), dim_id],
        config,
    )


def _dim_label_map(dim: dict[str, Any], config: dict[str, Any]) -> dict[str, str]:
    vmap = dim.get("value_labels")
    if not isinstance(vmap, dict):
        return {}
    out: dict[str, str] = {}
    for code, labels in vmap.items():
        raw_code = str(code or "").strip()
        if not raw_code or not isinstance(labels, list):
            continue
        for lbl in labels:
            key = fold_text(str(lbl or "").strip(), config).casefold()
            if key:
                out[key] = raw_code
    return out


def normalize_dimension_values(
    proposal: SemanticRequest,
    dimensions_by_id: dict[str, dict[str, Any]],
    config: dict[str, Any],
) -> SemanticRequest:
    """利用维度声明的 value_labels 将中文/口语过滤值归一为数据库真实枚举代码（支持 dimension_filters 与旧 in_values）。"""
    from dataclasses import replace

    updated = proposal
    if updated.dimension_filters:
        new_filters: list[dict[str, Any]] = []
        changed = False
        for flt in updated.dimension_filters:
            dim = dimensions_by_id.get(str(flt.get("dimension_id") or ""))
            lmap = _dim_label_map(dim, config) if dim else {}
            vals = list(flt.get("values") or [])
            mapped = list(dict.fromkeys(
                lmap.get(fold_text(str(v).strip(), config).casefold(), str(v))
                for v in vals
            )) if lmap else vals
            if mapped != vals:
                changed = True
            new_filters.append({"dimension_id": flt["dimension_id"], "op": flt["op"], "values": mapped})
        if changed:
            updated = replace(updated, dimension_filters=tuple(new_filters))
    dims = [dimensions_by_id[d] for d in updated.dimension_ids if d in dimensions_by_id]
    if dims and updated.in_values:
        label_to_code: dict[str, str] = {}
        for dim in dims:
            label_to_code.update(_dim_label_map(dim, config))
        if label_to_code:
            mapped = tuple(dict.fromkeys(
                label_to_code.get(fold_text(str(v).strip(), config).casefold(), str(v))
                for v in updated.in_values
            ))
            if mapped != updated.in_values:
                updated = replace(updated, in_values=mapped)
    return updated


def find_sibling_dimensions_for_values(
    dim: dict[str, Any],
    missing_values: list[str],
    dimensions_by_id: dict[str, dict[str, Any]],
    value_lookup: Any,
    limit: int,
    config: dict[str, Any],
) -> list[str]:
    """当过滤值不在指定维度中时，反查同表其他已认证维度是否含这些值，给出精确的改维建议。"""
    if not missing_values or value_lookup is None:
        return []
    dim_id = str(dim.get("id") or "")
    table_ref = str(dim.get("field") or "").rpartition(".")[0]
    if not table_ref:
        return []
    raw = tuple(str(v) for v in missing_values if str(v).strip())
    folded = tuple(fold_text(v, config) for v in raw)
    suggestions: list[str] = []
    for cand_id, cand in dimensions_by_id.items():
        if cand_id == dim_id or _is_candidate(cand):
            continue
        cfield = str(cand.get("field") or "")
        if cfield.rpartition(".")[0] != table_ref:
            continue
        hit = value_lookup(cfield, raw, limit)
        if hit is not None and not hit[0]:
            suggestions.append(cand_id)
            continue
        if folded != raw:
            hit2 = value_lookup(cfield, folded, limit)
            if hit2 is not None and not hit2[0]:
                suggestions.append(cand_id)
    return suggestions


def build_dimension_filter_clause(
    dim: dict[str, Any],
    df: dict[str, Any],
    *,
    value_lookup: Any = None,
    limit: int = 10,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """将结构化 dimension_filters 条目编译为标准 QueryPlan filter dict（支持繁简回退）。"""
    raw_vals = list(df.get("values") or [])
    if value_lookup is not None and config is not None:
        _, vals = bind_in_values_dimension([dim], tuple(raw_vals), value_lookup, limit, config)
    else:
        vals = raw_vals
    op = str(df.get("op") or ("eq" if len(vals) == 1 else "in")).casefold()
    return {"field_id": str(dim.get("field") or ""), "op": op, "value": vals[0] if op in {"eq", "ne"} and len(vals) == 1 else vals}


def check_unknown_value_filters(
    checks: list[tuple[dict[str, Any], tuple[str, ...]]],
    dimensions_by_id: dict[str, dict[str, Any]],
    value_lookup: Any,
    limit: int,
    config: dict[str, Any],
    template: str,
) -> dict[str, Any] | None:
    """校验维度过滤值域；未命中时反查同表兄弟维并给出精确改维建议。"""
    for dim, check_values in checks:
        if not check_values:
            continue
        found = value_lookup(str(dim.get("field") or ""), check_values, limit)
        if found is None:
            continue
        missing, sample = found
        if missing:
            folded = tuple(fold_text(v, config) for v in check_values)
            if folded != check_values:
                f2 = value_lookup(str(dim.get("field") or ""), folded, limit)
                if f2 is not None and not f2[0]:
                    missing = []
        if not missing:
            continue
        alias = next((str(item) for item in dim.get("aliases") or [] if item), str(dim.get("id") or ""))
        value = "、".join(missing)
        siblings = find_sibling_dimensions_for_values(dim, missing, dimensions_by_id, value_lookup, limit, config)
        out: dict[str, Any] = {
            "kind": "unknown_value", "dimension": str(dim.get("id") or ""),
            "value": value, "options": sample, "question": template.format(value=value, dimension=alias),
        }
        if siblings:
            out["suggested_dimensions"] = siblings
            out["hint"] = f"Value(s) {missing} not in {dim.get('id')}; found in sibling dimension(s) {siblings}. Switch dimension_id in dimension_filters."
        return out
    return None


def bind_in_values_dimension(
    dims: list[dict[str, Any]],
    values: tuple[str, ...],
    value_lookup: Any,
    limit: int,
    config: dict[str, Any],
) -> tuple[dict[str, Any] | None, list[str]]:
    """在无指标多维查询中把 in_values 绑定到唯一含该取值的维度，支持繁简回退；绝不静默丢弃过滤。"""
    raw = [str(v) for v in values if str(v).strip()]
    folded = [fold_text(v, config) for v in raw]
    if len(dims) == 1:
        dim = dims[0]
        field = str(dim.get("field") or "")
        if folded != raw and value_lookup is not None:
            hit_raw = value_lookup(field, tuple(raw), limit)
            if hit_raw is not None and hit_raw[0]:
                hit_fold = value_lookup(field, tuple(folded), limit)
                if hit_fold is not None and not hit_fold[0]:
                    return dim, folded
        return dim, raw
    matched: list[tuple[dict[str, Any], list[str]]] = []
    for dim in dims:
        field = str(dim.get("field") or "")
        if not field or value_lookup is None:
            continue
        hit_raw = value_lookup(field, tuple(raw), limit)
        if hit_raw is not None and not hit_raw[0]:
            matched.append((dim, raw))
            continue
        if folded != raw:
            hit_fold = value_lookup(field, tuple(folded), limit)
            if hit_fold is not None and not hit_fold[0]:
                matched.append((dim, folded))
    return matched[0] if len(matched) == 1 else (None, raw)
