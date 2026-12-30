---
name: data-agent-onboard-db
description: >-
  Onboard a new SQLite or MySQL database into warehouse/catalog_coexist.json and models/
  using the incremental Auto-Ontology pipeline (ensure local MySQL, cli catalog --enrich,
  cli profile --enrich --existing-pack models, candidate health check, cli promote --safe-only,
  cli validate, L1 offline retrieval regression, and L2 domain-only verification).
  Use when adding new BIRD or business databases or restarting the local portable MySQL 8.0.29 daemon.
---

# Data Agent Database Onboarding Pipeline

Onboard new databases **without editing `src/`** and **without wasting full-catalog LLM tokens**:

## Standard 5-Step SOP

1. **Ensure local MySQL 8.0.29 is running (MySQL sources only)**:
   ```powershell
   powershell -ExecutionPolicy Bypass -File .agents/skills/data-agent-onboard-db/scripts/ensure_mysql.ps1
   ```
   Set `BIRD_MYSQL_HOST=127.0.0.1` and `BIRD_MYSQL_PASSWORD` via environment variables only (never write plaintext passwords into catalog JSON or CLI args).

2. **Introspect catalog (`cli catalog`)**:
   ```powershell
   python -m enterprise_data_agent.cli catalog --config config/default.json --out out/catalog_<sys>.json --mysql "<sys>=bird_ro@127.0.0.1:3306/<db>?password_env=BIRD_MYSQL_PASSWORD" --descriptions "<sys>=<csv_dir>" --enrich
   ```
   Review the auto-drafted system description before merging into `warehouse/catalog_coexist.json`.

3. **Incremental profile (`cli profile --enrich --existing-pack models`)**:
   ALWAYS pass `--existing-pack models` so already-certified systems are skipped (saving 80–90% offline LLM tokens):
   ```powershell
   python -m enterprise_data_agent.cli profile --catalog out/catalog_<sys>.json --config config/default.json --out out/proposals_<sys> --enrich --existing-pack models
   ```

4. **Inspect candidate health BEFORE promoting**:
   ```powershell
   python .agents/skills/data-agent-onboard-db/scripts/onboard_summary.py --dir out/proposals_<sys>
   ```
   Verify `AVG` vs `SUM` measure classifications, auto-tagged `sensitive_columns`, and `parallel_role_conflict` links safely held as `candidate`.

5. **Safe promote, validate, and cost-gated verification**:
   ```powershell
   python -m enterprise_data_agent.cli promote --path out/proposals_<sys>/<sys> --reviewer "<reviewer>" --accept-suggested --safe-only --dest models
   python -m enterprise_data_agent.cli validate --pack models --catalog warehouse/catalog_coexist.json
   python -m enterprise_data_agent.eval --mode retrieval
   ```
   - Verify **0 errors** in `cli validate` and **zero regression** on existing systems in offline `--mode retrieval` (0 LLM tokens).
   - For live spot-checking the new database after adding real-risk cases, run **L2 domain-only**:
     `python -m enterprise_data_agent.eval --mode live --domain <sys> --out out/eval_domain_<sys>.json`
   - **NEVER launch a full L3 live eval automatically**; ask the user for explicit approval first (see `data-agent-eval-triage`).
