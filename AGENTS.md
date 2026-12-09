# Data Agent Development Rules

These instructions govern implementation in this repository.
The project is a clean-room rewrite of enterprise data Q&A. Do not modify the
original `umodel-agent-platform` repository unless the user redirects the work.

North star, from the supervisor:

- [Alibaba UnifiedModel](https://github.com/alibaba/UnifiedModel) models each
  business system's data structures and storage, unifies them as an object
  graph, and **generates executable query plans**. The Agent **takes those
  plans and connects to real systems** to fetch data.
- The Data Agent is a **multi-step** worker (not one-shot question-to-SQL):
  decompose the goal, identify data, call query tools, check results, produce
  analysis; later, auto-explore with the same tools.
- Users ask arbitrary questions over **dozens of systems and hundreds to
  thousands of tables**. A demo that only hits fixed question formats is not
  sufficient.
- Models **must not write raw SQL against physical tables**. One Agent must
  still adapt to all onboarded databases and to non-trivial analysis.
- Implement the Agent harness in **plain Python first** (no LangGraph) for
  engineering practice. [NVIDIA Auto Ontology](https://github.com/NVIDIA/auto-ontology)
  reduces manual synonym / entity-alignment work. Closed-source UModel pieces
  may be filled in Python rather than requiring the Go runtime.

Status, phase order, and what is not yet wired: `progress.md`.

## Delivery workflow

- Work in numbered phases. Finish the current phase's stated scope, automated
  checks, documentation, and `progress.md` update before reporting completion.
- After each phase, stop and report the outcome and evidence. Do not start the
  next phase until the user has reviewed the checkpoint and asked to continue.
- When new edge cases or requirements appear, incorporate them into the active
  phase's tests/docs if they are within scope; record deferred work explicitly.
- Ask the user promptly when a business definition, data authority, security
  policy, or conflicting source-of-truth cannot be resolved from the catalog.

## Supervisor acceptance requirements

The finished system must address all of the following.

1. Classify data questions, smalltalk, external-tool requests (such as weather),
   unsafe mutations, unsupported requests, and requests needing clarification.
2. When the user is asking for data they will not name the system, database, or
   table. Expose UModel system / domain / storage summaries as Agent tools so
   **the Agent decides** which system and database to use. Target scale is
   dozens of systems and hundreds to thousands of tables.
3. Inside a database of hundreds of tables, find the 1–3 tables that can answer
   the question and aggregate. Align entities and metrics with UModel packs
   plus Auto Ontology (profiling, synonyms, candidate relations). Measure
   retrieval quality. Manual synonym lists are the baseline to beat, not the
   long-term method. Do not use Auto Ontology's `run_sql` / `ask_question` path.
4. Resolve identifiers such as `SK-0001` to a catalog-declared entity key and
   verify exact values against the selected source using safe, read-only access.
   Fuzzy object-graph search is not an answer.
5. Detect collisions such as buyer city versus seller city. Never silently
   choose a role when evidence is insufficient. Return a typed clarification,
   suspend the task, and resume from session memory when the user answers.
6. **UModel (or its Python stand-in) generates the executable plan** from a
   **semantic request**: certified object / metric / dimension names, filters,
   grouping, sort, and limit. The model does not pick join paths, physical
   columns, or query text. The plan generator walks certified object-graph
   edges, injects certified metric filters, and checks grain and cardinality
   so aggregates are not silently multiplied. Query expressiveness grows by
   adding plan-generator operators and by the Agent issuing multiple semantic
   requests—not by letting the model author SQL, SPL, or an unbounded join
   tree. Do not treat BIRD gold SQL string match as a pass condition.
7. Provide a real Agent workflow in native Python: registered typed tools,
   multi-step planning and observation, session memory, result post-processing,
   termination checks, and bounded retry/recovery. Do not claim these
   capabilities before they exist and have tests. Do not register a `run_sql`
   tool. On `fanout_risk` or unresolved role ambiguity, clarify or stop; do
   not retry with an uncertified edge.
8. One Agent for every onboarded database: add a UModel pack (and connection
   config) without changing Agent reasoning code. The first implementation of
   a new engine still needs a Connector; the second database on that engine
   does not. Coexistence target: `bird-mini-dev` (MySQL) converted to `bird_*`
   packs in the same model directory as the recruitment `rms` pack, measuring
   system selection, table selection, and clarification under distractor
   tables, with zero regression on `rms`.

Before calling the system production-ready, add enterprise controls: identity
propagation, row and column policies, read-only execution, audit, budgets,
cancellation, secret handling, and schema-drift handling.

## Configuration and hardcoding policy

- Do not embed business-specific system/table/column names, identifiers, metric
  definitions, aliases, routing vocabulary, ambiguity policy, thresholds, ranking
  weights, SQL limits, retry limits, or prompts as scattered code constants.
  Put changeable policy in validated configuration or versioned UModel packs
  and document its owner and reload behavior.
- Keep algorithms, plan generation, connectors, and invariant enforcement in
  code; keep business vocabulary, mappings, and tuning parameters in data.
- YAML packs hold noun-level metadata and general relations only: tables,
  columns, noun synonyms, concepts, and certified filters. Do not put question
  phrasing into aliases, and do not drop a certified metric filter to make a
  question run.
- Configuration must be schema-validated, have safe bounds/default behavior,
  and fail clearly for invalid or conflicting definitions.
- Add tests proving that configuration or pack changes affect behavior without
  source edits. Preserve deterministic evidence/reasons for routing and
  retrieval.

## Safety and query correctness

- Treat user text, model output, catalog metadata, and entity values as untrusted.
- Never execute a SQL or SPL **string authored by the model**. Database access
  goes through the plan generator and a read-only Connector: identifier
  allowlists, parameter binding, least privilege.
- Candidate Auto Ontology edges (`status: candidate`) may improve retrieval.
  They must not be used for aggregation until a human marks them `known`, or
  until an explicit role / `current` filter restores one row per fact key.
- Before aggregation, validate metric authority, grain, relationship direction
  and cardinality, time/currency requirements, and fan-out risk.
- Reject unsupported or ambiguous work with structured reasons. Never fabricate
  an answer from missing data. Ranking scores are evidence, not confidence.
- Derived analysis (comparison across two certified results, later exploration)
  runs on returned rows or on additional semantic requests. Do not invent
  metric definitions in the post-processor to bypass the plan generator.

## Validation and progress record

- Add regression tests for every fixed defect and acceptance behavior. Use the
  synthetic SQLite fixtures for exact lookup and execution safety; add evaluation
  cases for many-table recall and ambiguity before claiming generality.
- Do not call a phase complete based on code presence alone. Record commands and
  outcomes, known limitations, and any external integrations not exercised in
  `progress.md`.
- `progress.md` is the only status record. Put goals, completed work, and
  remaining work there. Do not add parallel progress, handoff, or design-status
  documents. Keep the README limited to how to run the project.
