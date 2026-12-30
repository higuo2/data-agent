# 候选检索：先缩到少数系统，再在系统内做词重叠、字段、指标别名和编号的混合召回。
from __future__ import annotations
import re
from dataclasses import dataclass
from typing import Any, Callable
from ..catalog import Catalog, Table, resolve_identifier_table
from .ambiguity import lexical_form, term_in_question
from .embedding import _EmbeddingIndex, _embedding_missing_reason, _embedding_settings, _http_embedder

_TOKEN = re.compile(r"[\w\u4e00-\u9fff]+", re.UNICODE)
_ASCII_STOPWORDS = frozenset({
    "a", "an", "the", "of", "in", "on", "at", "to", "for", "by", "from", "with",
    "as", "is", "are", "was", "were", "be", "been", "and", "or", "not", "that",
    "this", "these", "those", "who", "what", "which", "how", "have", "has", "had",
    "do", "does", "did", "all", "each", "per",
})
_METRIC_GENERIC_TOKENS = frozenset({
    "average", "avg", "sum", "count", "total", "min", "max", "number", "amount",
})
_BOOL_LABEL_STOPWORDS = frozenset({"yes", "no", "true", "false"})


def tokens(text: str) -> set[str]:
    return {x.casefold() for x in _TOKEN.findall(text or "") if len(x) > 1}


def _ascii_stem_tokens(text: str) -> set[str]:
    """轻量英文复数归一化（仅对纯 ASCII 词去尾 s，过滤英语虚词），解决 account/accounts 词形对齐并避免 of/the 污染。"""
    raw = tokens(text)
    out: set[str] = set()
    for tok in raw:
        if tok.isascii() and tok in _ASCII_STOPWORDS:
            continue
        out.add(tok)
        if tok.isascii() and len(tok) > 3 and tok.endswith("s") and not tok.endswith(("ss", "us", "is")):
            stem = tok[:-1]
            if stem not in _ASCII_STOPWORDS:
                out.add(stem)
    return out


def _char_ngrams(text: str, sizes: tuple[int, ...]) -> set[str]:
    """Character n-grams provide overlap evidence for unsegmented CJK text."""
    compact = "".join(ch.casefold() for ch in (text or "") if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
    return {compact[i:i + size] for size in sizes if len(compact) >= size for i in range(len(compact) - size + 1)}


def _cjk_ngrams(text: str, sizes: tuple[int, ...]) -> set[str]:
    """仅对连续汉字提取字符 n-gram，防止中英混写别名（如 拿offer / 抗CENTROMEA）靠 ASCII 2-gram 误撞英文句。"""
    out: set[str] = set()
    for run in re.findall(r"[\u4e00-\u9fff]+", text or ""):
        for size in sizes:
            if len(run) >= size:
                for i in range(len(run) - size + 1):
                    out.add(run[i:i + size])
    return out


@dataclass(frozen=True)
class Candidate:
    ref: str
    score: float
    reason: tuple[str, ...]
    system_id: str
    table_name: str


class SemanticRetriever:
    def __init__(
        self,
        catalog: Catalog,
        settings: dict,
        embedder: Callable[[list[str]], list[list[float]]] | None = None,
    ):
        self.catalog = catalog
        self.min_score = float(settings["minimum_lexical_score"])
        self.settings = settings
        self._emb_cfg = _embedding_settings(settings)
        missing_reason = None if embedder is not None else _embedding_missing_reason(self._emb_cfg)
        active_embedder = embedder if embedder is not None else _http_embedder(self._emb_cfg)
        self._emb = _EmbeddingIndex(
            active_embedder,
            model_key=str(self._emb_cfg.get("model") or ("injected" if embedder else "")),
            cache_path="" if embedder is not None else str(self._emb_cfg.get("cache_path") or ""),
            batch_size=int(self._emb_cfg.get("batch_size", 32)),
            max_chars=int(self._emb_cfg.get("max_chars", 1500)),
            requested=bool(embedder is not None or self._emb_cfg.get("enabled")),
            disabled_reason=missing_reason,
        )
        self._tables_by_system: dict[str, list[Table]] = {}
        for table in catalog.tables:
            self._tables_by_system.setdefault(table.system_id, []).append(table)
        self._metrics_by_id = {
            str(m.get("id") or ""): m for m in catalog.ontology.get("metrics", []) if m.get("id")
        }
        self._aliases_by_table: dict[str, str] = {}
        self._aliases_by_system: dict[str, str] = {}
        self._descriptions_by_table: dict[str, str] = {}
        self._descriptions_by_system: dict[str, str] = {}
        for metric in catalog.ontology.get("metrics", []):
            blob = " ".join(str(a) for a in metric.get("aliases", []) if a)
            desc_blob = " ".join(
                str(x).strip() for x in (metric.get("display_name"), metric.get("description")) if str(x or "").strip()
            )
            for model in self._models_for_metric(metric):
                sid = model.split(".", 1)[0] if "." in model else ""
                if blob:
                    self._aliases_by_table[model] = (self._aliases_by_table.get(model, "") + " " + blob).strip()
                    if sid:
                        self._aliases_by_system[sid] = (self._aliases_by_system.get(sid, "") + " " + blob).strip()
                if desc_blob:
                    self._descriptions_by_table[model] = (self._descriptions_by_table.get(model, "") + " " + desc_blob).strip()
                    if sid:
                        self._descriptions_by_system[sid] = (self._descriptions_by_system.get(sid, "") + " " + desc_blob).strip()
        for dim in catalog.ontology.get("dimensions", []):
            dim_terms = [str(a) for a in dim.get("aliases", []) if a]
            dim_terms.extend(_dim_value_labels(dim))
            blob = " ".join(dim_terms)
            desc_blob = " ".join(
                str(x).strip() for x in (dim.get("display_name"), dim.get("description")) if str(x or "").strip()
            )
            field = str(dim.get("field") or "")
            table_ref = field.rpartition(".")[0]
            if table_ref:
                sid = table_ref.split(".", 1)[0]
                if blob:
                    self._aliases_by_table[table_ref] = (self._aliases_by_table.get(table_ref, "") + " " + blob).strip()
                    self._aliases_by_system[sid] = (self._aliases_by_system.get(sid, "") + " " + blob).strip()
                if desc_blob:
                    self._descriptions_by_table[table_ref] = (self._descriptions_by_table.get(table_ref, "") + " " + desc_blob).strip()
                    self._descriptions_by_system[sid] = (self._descriptions_by_system.get(sid, "") + " " + desc_blob).strip()
        for ent in catalog.ontology.get("canonical_entities", []):
            noun_blob = " ".join(
                str(x).strip()
                for x in (ent.get("display_name"), *(ent.get("aliases") or []))
                if str(x or "").strip()
            )
            desc_blob = str(ent.get("description") or "").strip()
            if not noun_blob and not desc_blob:
                continue
            ent_tables = {
                str(ent.get(k) or "").rpartition(".")[0]
                for k in ("canonical_key", "business_identifier")
                if ent.get(k)
            }
            if ent.get("mapping_table"):
                ent_tables.add(str(ent["mapping_table"]))
            for table_ref in (ent_tables - {""}):
                sid = table_ref.split(".", 1)[0] if "." in table_ref else ""
                if noun_blob:
                    self._aliases_by_table[table_ref] = (self._aliases_by_table.get(table_ref, "") + " " + noun_blob).strip()
                    if sid:
                        self._aliases_by_system[sid] = (self._aliases_by_system.get(sid, "") + " " + noun_blob).strip()
                if desc_blob:
                    self._descriptions_by_table[table_ref] = (self._descriptions_by_table.get(table_ref, "") + " " + desc_blob).strip()
                    if sid:
                        self._descriptions_by_system[sid] = (self._descriptions_by_system.get(sid, "") + " " + desc_blob).strip()
        for rel in catalog.ontology.get("relationships", []):
            blob = " ".join(str(a) for a in rel.get("aliases", []) if a)
            desc_blob = str(rel.get("description") or "").strip()
            if not blob and not desc_blob:
                continue
            for end in ("from", "to"):
                table_ref = str(rel.get(end) or "").rpartition(".")[0]
                if not table_ref:
                    continue
                sid = table_ref.split(".", 1)[0]
                if blob:
                    self._aliases_by_table[table_ref] = (self._aliases_by_table.get(table_ref, "") + " " + blob).strip()
                    self._aliases_by_system[sid] = (self._aliases_by_system.get(sid, "") + " " + blob).strip()
                if desc_blob:
                    self._descriptions_by_table[table_ref] = (self._descriptions_by_table.get(table_ref, "") + " " + desc_blob).strip()
                    self._descriptions_by_system[sid] = (self._descriptions_by_system.get(sid, "") + " " + desc_blob).strip()

    def retrieval_status(self) -> dict[str, Any]:
        """显式返回当前检索通道状态（hybrid / lexical_disabled / lexical_fallback）与回退原因。"""
        return self._emb.status()

    def _weight(self, name: str, default: float | None = None) -> float:
        if name in self.settings:
            return float(self.settings[name])
        if default is not None:
            return default
        raise KeyError(name)

    def metric_semantic_evidence(self, question: str, metric: dict[str, Any]) -> float:
        """向量语义兜底证据：仅在开启 Embedding 且纯词法 0 命中时用于跨语言/繁简/同义表达放行，仍受高阈值约束。"""
        if not self._emb.active():
            return 0.0
        labels = [
            str(x).strip()
            for x in [metric.get("display_name"), *(metric.get("aliases") or []), metric.get("description")]
            if str(x or "").strip()
        ]
        if not labels:
            return 0.0
        cos = self._emb.max_similarity(question, labels)
        threshold = float(self._emb_cfg.get("metric_evidence_min_cosine", 0.78))
        return cos if cos >= threshold else 0.0

    def _ngram_sizes(self) -> tuple[int, ...]:
        values = self.settings["character_ngram_sizes"]
        sizes = tuple(int(v) for v in values if int(v) > 0)
        if not sizes:
            raise ValueError("character_ngram_sizes must contain a positive integer")
        return sizes

    def retrieve(self, question: str) -> tuple[list[dict[str, float | str]], list[Candidate]]:
        top_systems = int(self.settings["top_systems"])
        top_tables = int(self.settings["top_tables"])
        systems = self.rank_systems(question, top_systems)
        if not systems:
            return [], []
        allowed = {str(item["system_id"]) for item in systems}
        tables = self.search(question, top_tables, allowed)
        return systems, tables

    def rank_systems(self, question: str, limit: int = 3) -> list[dict[str, float | str]]:
        question = lexical_form(question)
        qtokens = _ascii_stem_tokens(question)
        q = (question or "").casefold()
        ngram_sizes = self._ngram_sizes()
        qgrams = _char_ngrams(question, ngram_sizes)
        id_targets = self._identifier_targets(question)
        linked_targets = self._linked_identifier_targets(id_targets)
        identifier_systems = {ref.split(".", 1)[0] for ref in id_targets if "." in ref}
        linked_systems = {ref.split(".", 1)[0] for ref in linked_targets if "." in ref} - identifier_systems
        metric_weights = self._metric_system_weights(question)
        dim_rel_weights = self._scoped_system_alias_weights(q, qgrams, ngram_sizes)
        token_w = self._weight("token_overlap_weight")
        gram_w = self._weight("character_ngram_weight")
        alias_w = self._weight("metric_alias_boost")
        scored: list[tuple[str, float]] = []
        sys_docs: dict[str, str] = {}
        emb_sys_docs: dict[str, str] = {}
        for system in self.catalog.systems:
            sid = str(system.get("system_id") or "")
            base_parts = [
                sid,
                str(system.get("description") or ""),
                str(system.get("domain") or ""),
                self._aliases_by_system.get(sid, ""),
            ]
            for table in self._tables_by_system.get(sid, []):
                base_parts.append(table.name)
                base_parts.append(table.description)
                if table.domain:
                    base_parts.append(table.domain)
            sys_docs[sid] = " ".join(p for p in base_parts if p)
            rich_desc = self._descriptions_by_system.get(sid, "")
            emb_sys_docs[sid] = (sys_docs[sid] + " " + rich_desc).strip() if rich_desc else sys_docs[sid]
        emb_scores = self._emb.scores(question, emb_sys_docs, self._emb_cfg["min_cosine"]) if self._emb.active() else {}
        emb_w = float(self._emb_cfg["weight"])
        for system in self.catalog.systems:
            sid = str(system.get("system_id") or "")
            text = sys_docs[sid]
            ttokens = _ascii_stem_tokens(text)
            token_overlap = len(qtokens & ttokens) / max(1, len(qtokens))
            gram_overlap = len(qgrams & _char_ngrams(text, ngram_sizes)) / max(1, len(qgrams))
            score = token_w * token_overlap + gram_w * gram_overlap
            if sid.casefold() in q:
                score += self._weight("exact_table_name_boost")
            if sid in identifier_systems:
                score += self._weight("identifier_target_boost")
            elif sid in linked_systems:
                ratio = float(self.settings.get("identifier_related_ratio", 0.5))
                score += ratio * self._weight("identifier_target_boost")
            if sid in metric_weights:
                score += alias_w * metric_weights[sid]
            score += alias_w * dim_rel_weights.get(sid, 0.0)
            if sid in emb_scores:
                score += emb_w * emb_scores[sid]
            rounded = round(score, 4)
            if rounded > 0.0:
                scored.append((sid, rounded))
        ranked = sorted(scored, key=lambda item: (-item[1], item[0]))[:limit]
        return [{"system_id": sid, "score": score} for sid, score in ranked]

    def search(
        self,
        question: str,
        limit: int = 8,
        system_ids: set[str] | None = None,
    ) -> list[Candidate]:
        question = lexical_form(question)
        qtokens = _ascii_stem_tokens(question)
        q = (question or "").casefold()
        ngram_sizes = self._ngram_sizes()
        qgrams = _char_ngrams(question, ngram_sizes)
        identifier_targets = self._identifier_targets(question)
        linked_targets = self._linked_identifier_targets(identifier_targets) - identifier_targets
        table_alias_weights = self._scoped_table_alias_weights(q, qgrams, ngram_sizes)
        scored: list[Candidate] = []
        scoped_tables = [t for t in self.catalog.tables if system_ids is None or t.system_id in system_ids]
        table_docs = {
            t.ref: " ".join(
                p for p in (
                    [
                        t.system_id, t.name, t.description, t.grain, t.domain,
                        self._aliases_by_table.get(t.ref, ""),
                    ]
                    + [c.name + " " + c.description for c in t.columns]
                )
                if p
            )
            for t in scoped_tables
        }
        emb_table_docs = {
            ref: (doc + " " + self._descriptions_by_table.get(ref, "")).strip()
            if self._descriptions_by_table.get(ref)
            else doc
            for ref, doc in table_docs.items()
        }
        emb_scores = self._emb.scores(question, emb_table_docs, self._emb_cfg["min_cosine"]) if self._emb.active() else {}
        emb_w = float(self._emb_cfg["weight"])
        for table in scoped_tables:
            evidence: list[str] = []
            text = table_docs[table.ref]
            ttokens = _ascii_stem_tokens(text)
            token_overlap = len(qtokens & ttokens) / max(1, len(qtokens))
            tgrams = _char_ngrams(text, ngram_sizes)
            gram_overlap = len(qgrams & tgrams) / max(1, len(qgrams))
            overlap = self._weight("token_overlap_weight") * token_overlap + self._weight("character_ngram_weight") * gram_overlap
            score = overlap
            if table.name.casefold() in q:
                score += self._weight("exact_table_name_boost"); evidence.append("exact table name")
            min_col_len = max(1, int(self.settings.get("min_column_token_length", 4)))
            field_hits = [c.name for c in table.columns if c.name.casefold() in q and len(c.name) >= min_col_len]
            if field_hits:
                score += min(self._weight("field_match_cap"), self._weight("field_match_boost") * len(field_hits)); evidence.append("field tokens: " + ", ".join(field_hits[:4]))
            if token_overlap:
                evidence.append(f"metadata token overlap {token_overlap:.2f}")
            if gram_overlap:
                evidence.append(f"metadata character n-gram overlap {gram_overlap:.2f}")
            if table.ref in identifier_targets:
                score += self._weight("identifier_target_boost")
                evidence.append("identifier pattern target")
            elif table.ref in linked_targets:
                ratio = float(self.settings.get("identifier_related_ratio", 0.5))
                score += ratio * self._weight("identifier_target_boost")
                evidence.append("entity source key target")
            for metric in self.catalog.ontology.get("metrics", []):
                if table.ref not in self._models_for_metric(metric):
                    continue
                aliases = [str(a) for a in metric.get("aliases", [])]
                alias_hit = self._alias_hit(q, qgrams, ngram_sizes, aliases)
                if alias_hit:
                    score += self._weight("metric_alias_boost"); evidence.append(f"metric alias: {alias_hit}")
                metric_text = " ".join(aliases + [str(metric.get("id") or "")])
                if qtokens & _ascii_stem_tokens(metric_text):
                    score += self._weight("metric_semantic_boost"); evidence.append("metric semantic match")
            extra_weight = table_alias_weights.get(table.ref, 0.0)
            if extra_weight > 0.0:
                score += self._weight("metric_alias_boost") * extra_weight
                evidence.append("dimension or link alias match")
            alias_grams = _char_ngrams(self._aliases_by_table.get(table.ref, ""), ngram_sizes)
            shared = qgrams & alias_grams
            if alias_grams and self._alias_grams_relevant(shared, alias_grams):
                score += self._weight("metric_semantic_boost")
                evidence.append("ontology alias n-grams")
            if table.ref in emb_scores:
                score += emb_w * emb_scores[table.ref]
                evidence.append(f"semantic embedding {emb_scores[table.ref]:.2f}")
            if table.deprecated:
                score -= self._weight("deprecated_penalty", 0.0)
                evidence.append("deprecated table penalty")
            if score >= self.min_score:
                scored.append(Candidate(table.ref, round(score, 4), tuple(dict.fromkeys(evidence)), table.system_id, table.name))
        scored = self._cap_per_system(scored)
        return sorted(scored, key=lambda x: (-x.score, x.ref))[:limit]

    def _cap_per_system(self, scored: list[Candidate]) -> list[Candidate]:
        per = int(self.settings.get("per_system_tables") or 0)
        if per <= 0 or not scored:
            return scored
        grouped: dict[str, list[Candidate]] = {}
        for item in sorted(scored, key=lambda x: (-x.score, x.ref)):
            bucket = grouped.setdefault(item.system_id, [])
            if len(bucket) < per:
                bucket.append(item)
        return [item for group in grouped.values() for item in group]

    def _linked_identifier_targets(self, identifier_targets: set[str]) -> set[str]:
        """当编号命中的表是某主实体的规范/业务键表时，顺带召回其 source_keys 目标表。"""
        linked: set[str] = set()
        if not identifier_targets:
            return linked
        for ent in self.catalog.ontology.get("canonical_entities", []):
            key_tables = {
                str(ent.get(k) or "").rpartition(".")[0]
                for k in ("canonical_key", "business_identifier")
                if ent.get(k)
            }
            if not (key_tables & identifier_targets):
                continue
            for sk in ent.get("source_keys") or []:
                ref = str(sk or "").rpartition(".")[0]
                if ref:
                    linked.add(ref)
        return linked

    def _alias_records_with_tables(self) -> list[tuple[list[str], set[str], bool]]:
        """返回 (aliases, tables, is_direct)：实体集/维度归属本表记 is_direct=True，关系边端点记 is_direct=False。"""
        records: list[tuple[list[str], set[str], bool]] = []
        for ent in self.catalog.ontology.get("canonical_entities", []):
            table = str(ent.get("canonical_key") or ent.get("business_identifier") or "").rpartition(".")[0]
            aliases = [str(a).strip() for a in (ent.get("aliases") or []) if len(str(a or "").strip()) >= 2]
            disp = str(ent.get("display_name") or "").strip()
            if len(disp) >= 2 and disp not in aliases:
                aliases.append(disp)
            if table and aliases:
                records.append((aliases, {table}, True))
        for dim in self.catalog.ontology.get("dimensions", []):
            table = str(dim.get("field") or "").rpartition(".")[0]
            aliases = [str(a).strip() for a in dim.get("aliases", []) if len(str(a or "").strip()) >= 2]
            aliases.extend(_dim_value_labels(dim))
            if table and aliases:
                records.append((aliases, {table}, True))
        for rel in self.catalog.ontology.get("relationships", []):
            aliases = [str(a).strip() for a in rel.get("aliases", []) if len(str(a or "").strip()) >= 2]
            tables = {
                str(rel.get(end) or "").rpartition(".")[0]
                for end in ("from", "to")
                if rel.get(end)
            } - {""}
            if tables and aliases:
                records.append((aliases, tables, False))
        return records

    def _scoped_table_alias_weights(self, q: str, qgrams: set[str], ngram_sizes: tuple[int, ...]) -> dict[str, float]:
        """对命中问句的实体/维度/关系别名按覆盖表数做 IDF 稀释：
        本表直接实体/维度按直接表数稀释（不被外键边稀释）；关系边按全局表数（直接+关系）稀释且折半，绝不倒挂压过直接实体表。"""
        direct_tables: dict[str, set[str]] = {}
        global_tables: dict[str, set[str]] = {}
        matched_aliases: list[tuple[str, set[str], bool]] = []
        for aliases, tables, is_direct in self._alias_records_with_tables():
            for alias in aliases:
                key = alias.casefold()
                if key:
                    global_tables.setdefault(key, set()).update(tables)
                    if is_direct:
                        direct_tables.setdefault(key, set()).update(tables)
            hit = self._alias_hit(q, qgrams, ngram_sizes, aliases)
            if hit:
                matched_aliases.append((hit.casefold(), tables, is_direct))
        weights: dict[str, float] = {}
        for key, tables, is_direct in matched_aliases:
            pool = (direct_tables if is_direct else global_tables).get(key) or tables
            w = (1.0 if is_direct else 0.5) / max(1, len(pool))
            for table in tables:
                weights[table] = max(weights.get(table, 0.0), w)
        return weights

    def _scoped_system_alias_weights(self, q: str, qgrams: set[str], ngram_sizes: tuple[int, ...]) -> dict[str, float]:
        table_weights = self._scoped_table_alias_weights(q, qgrams, ngram_sizes)
        weights: dict[str, float] = {}
        for table, w in table_weights.items():
            sid = table.split(".", 1)[0] if "." in table else ""
            if sid:
                weights[sid] = max(weights.get(sid, 0.0), w)
        return weights

    def _metric_system_weights(self, question: str) -> dict[str, float]:
        """对命中问句的指标别名/词元按跨系统出现频次做 IDF 稀释，避免通用词（如 number/count）给无关系统满分。"""
        q = (question or "").casefold()
        question = lexical_form(question)
        qtokens = _ascii_stem_tokens(question)
        ngram_sizes = self._ngram_sizes()
        qgrams = _char_ngrams(question, ngram_sizes)
        tok_systems: dict[str, set[str]] = {}
        alias_systems: dict[str, set[str]] = {}
        metric_entries: list[tuple[set[str], list[str], set[str]]] = []
        for metric in self.catalog.ontology.get("metrics", []):
            sids = {model.split(".", 1)[0] for model in self._models_for_metric(metric) if "." in model}
            if not sids:
                continue
            aliases = [str(a) for a in metric.get("aliases", []) if a]
            for a in aliases:
                alias_systems.setdefault(a.casefold(), set()).update(sids)
            mtoks = {
                t for t in _ascii_stem_tokens(" ".join(aliases + [str(metric.get("id") or "")]))
                if not t.isdigit() and t not in _METRIC_GENERIC_TOKENS
            }
            for t in mtoks:
                tok_systems.setdefault(t, set()).update(sids)
            metric_entries.append((sids, aliases, mtoks))
        weights: dict[str, float] = {}
        for sids, aliases, mtoks in metric_entries:
            alias_hit = self._alias_hit(q, qgrams, ngram_sizes, aliases)
            if alias_hit:
                w = 1.0 / max(1, len(alias_systems.get(alias_hit.casefold()) or sids))
                for sid in sids:
                    weights[sid] = max(weights.get(sid, 0.0), w)
                continue
            shared_toks = qtokens & mtoks
            if shared_toks:
                w = max(1.0 / max(1, len(tok_systems.get(t) or sids)) for t in shared_toks)
                for sid in sids:
                    weights[sid] = max(weights.get(sid, 0.0), w)
        return weights

    def _alias_grams_relevant(self, shared: set[str], alias_grams: set[str]) -> bool:
        if not shared:
            return False
        if any(any("\u4e00" <= ch <= "\u9fff" for ch in gram) for gram in shared):
            return True
        return len(shared) / max(1, len(alias_grams)) >= self._weight("min_metric_ngram_overlap", 0.5)

    def _alias_hit(self, question: str, qgrams: set[str], ngram_sizes: tuple[int, ...], aliases: list[str]) -> str | None:
        threshold = self._weight("min_metric_ngram_overlap", 0.5)
        q_stems = _ascii_stem_tokens(question)
        q_cjk_grams = _cjk_ngrams(question, ngram_sizes)
        for alias in aliases:
            if not alias:
                continue
            folded = alias.casefold()
            if term_in_question(question, folded):
                return alias
            # 字符 n-gram 回退仅对含连续汉字（>=2 字）的 CJK 片段生效；纯英文或中英短缀按整词/复数对齐，防止 ASCII 2-gram 误撞。
            cjk_grams = _cjk_ngrams(folded, ngram_sizes)
            if not cjk_grams:
                if any("\u4e00" <= ch <= "\u9fff" for ch in folded):
                    continue
                words = [w for w in re.split(r"[^a-z0-9]+", folded) if len(w) >= 2 and w not in _ASCII_STOPWORDS]
                if words and all((w in q_stems or (len(w) > 3 and w.endswith("s") and w[:-1] in q_stems)) for w in words):
                    return alias
                continue
            if q_cjk_grams and len(q_cjk_grams & cjk_grams) / len(cjk_grams) >= threshold:
                return alias
        return None

    def _models_for_metric(self, metric: dict) -> set[str]:
        model = str(metric.get("model") or "")
        if model:
            return {model}
        spec = metric.get("composition") or {}
        found: set[str] = set()
        for side in ("minuend", "subtrahend", "numerator", "denominator"):
            child = self._metrics_by_id.get(str(spec.get(side) or ""))
            if child:
                found.update(self._models_for_metric(child))
        return found

    def _identifier_targets(self, question: str) -> set[str]:
        targets: set[str] = set()
        for item in self.catalog.ontology.get("identifier_patterns", []):
            try:
                found = re.search(str(item["regex"]), question or "", re.I)
            except (KeyError, re.error):
                continue
            if found:
                target = resolve_identifier_table(item)
                if target:
                    targets.add(target)
        return targets


def _dim_value_labels(dim: dict[str, Any]) -> list[str]:
    vmap = dim.get("value_labels")
    if not isinstance(vmap, dict):
        return []
    out: list[str] = []
    for labels in vmap.values():
        if isinstance(labels, list):
            for lbl in labels:
                text = str(lbl or "").strip()
                # 单字标签（如 是/否/Y/N）与纯布尔词绝不当作检索别名，避免「是多少」命中所有布尔维度。
                if len(text) >= 2 and text.casefold() not in _BOOL_LABEL_STOPWORDS:
                    out.append(text)
    return out
