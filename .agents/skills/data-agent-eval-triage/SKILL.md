---
name: data-agent-eval-triage
description: >-
  Run cost-gated Golden Eval v2 verification, inspect or diff out/golden_eval_*.json
  four-ledger results without terminal paste bloat, and enforce explicit user approval
  before any full 105-case live LLM evaluation. Use when running Golden Eval, triaging
  failed eval cases, comparing two eval runs, or deciding whether a full live eval is warranted.
---

# Data Agent Eval Triage (Cost-Gated Pyramid)

Follow the 4-tier escalation ladder so external LLM tokens are spent strictly on high-value verification:

- **L0 (0 LLM tokens, ~10s)**: Reproduce bugs via model-free `QueryPlanner` / `FakeModel` unit tests first. Never use the live LLM as a debugger.
- **L1 (0 LLM tokens, ~35s)**: Run offline pure-lexical retrieval regression (`python -m enterprise_data_agent.eval --mode retrieval`) when touching retrieval, packs, or catalog.
- **L2 (Targeted sniper live, 1–15 cases)**: Verify live LLM fixes ONLY on affected cases using `--case`, `--domain`, `--failed-from`, or `--bucket`:
  - Single/multi bug fix: `python -m enterprise_data_agent.eval --mode live --case F105,SH05,CC03 --out out/eval_targeted.json`
  - Re-test only previous failures: `python -m enterprise_data_agent.eval --mode live --failed-from out/golden_eval_v2_live_16db.json --out out/eval_failed_retry.json`
  - New DB spot check: `python -m enterprise_data_agent.eval --mode live --domain bird_card_games --out out/eval_domain.json`
  - Always label L2 results as targeted subsets; NEVER splice L2 pass counts into a full L3 baseline.
- **L3 (Full 105-case Live — HARD APPROVAL GATE)**:
  - **NON-NEGOTIABLE RULE**: NEVER automatically start a full live eval (or any live run exceeding 15 cases) without **explicit user approval first**.
  - Before proposing L3, run preflight: `python .agents/skills/data-agent-eval-triage/scripts/triage_eval.py --preflight-full` (add `--probe-api` only if you want a 1-request gateway liveness check).
  - Present the preflight results, estimated case count/runtime, and exact command to the user, then STOP and wait for confirmation.

## Standard Commands

1. **Inspect any eval JSON (compact <40-line 4-ledger + failed-case summary, zero truncation)**:
   ```powershell
   python .agents/skills/data-agent-eval-triage/scripts/triage_eval.py --report out/golden_eval_v2_live_16db.json
   ```
2. **Diff two eval runs (fixed / regressed / ledger deltas)**:
   ```powershell
   python .agents/skills/data-agent-eval-triage/scripts/triage_eval.py --diff out/golden_eval_v2_live_11db_phase6.json out/golden_eval_v2_live_16db.json
   ```
3. **Pre-flight gate before requesting user approval for L3 full live**:
   ```powershell
   python .agents/skills/data-agent-eval-triage/scripts/triage_eval.py --preflight-full
   ```

## Triage Discipline

Before editing code for any failed case returned by `triage_eval.py`, classify each failure into its ledger (`Discovery`, `Decision`, `Outcome`, or `Redline`) and root-cause mechanism per `agent-build-workflow`. Never patch single questions with prompt wording or pack question-phrasing aliases.
