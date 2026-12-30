---
name: data-agent-repo-audit
description: >-
  Run a fast, zero-LLM-token static repository health and anti-hardcoding audit
  (real scale, AST circular imports, src/ hardcoding scan, prompt caps, secret/path leak scan,
  latest live eval scorecard, and FULL_LIVE_NEEDED recommendation).
  Use before submitting work, when verifying external/Cursor audit claims, or when deciding
  whether a full 105-case live Golden Eval is worth running.
---

# Data Agent Zero-Token Static Repo Audit

Never burn 15–20 exploratory `Select-String` / `read_file` calls or paste 3,000-word external audits into long threads to verify repo health. Run the single deterministic local script first (**0 external LLM tokens, ~3–5 seconds**):

```powershell
python .agents/skills/data-agent-repo-audit/scripts/repo_audit.py
```

## What It Checks

1. **Real coexistence scale**: counts systems, tables, and `known` vs `candidate` YAMLs in `warehouse/catalog_coexist.json` and `models/`.
2. **Architecture & layering**: AST static circular-dependency scan across `src/enterprise_data_agent/`, largest modules, and timeline-named test hygiene (`test_phase*` / `test_combo_*`).
3. **Anti-hardcoding & runtime scan inventory**: checks `src/` for hardcoded business system names (`bird_*`, `rms`, etc.) and lists active runtime safety/question-scan sites so claims can be verified directly against code.
4. **Prompt & safety config bounds**: checks `native_tool_prompt` (<1000), `tool_prompt` (<1600), `model.enabled=false`, `embedding.enabled=false`, and `run_sql` ban.
5. **Secret & personal path hygiene**: scans `config/default.json`, `models/`, `warehouse/`, and `scripts/` for plaintext credentials or `C:\Users\` paths.
6. **Live eval freshness & `FULL_LIVE_NEEDED` decision**: summarizes the newest `out/golden_eval_v2_live_*.json` artifact and checks whether high-impact runtime files changed since that artifact was created. Remember: even if `FULL_LIVE_NEEDED=YES`, **NEVER launch full live eval without explicit user approval**.
