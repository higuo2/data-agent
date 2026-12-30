---
name: data-agent-release-gate
description: >-
  Run diff-aware fast or full dual-mode release verification (prompt caps, cli validate,
  architecture/security guards, targeted or full pytest, and clean git status check)
  before updating progress.md and committing/pushing. Never triggers paid live LLM evals.
  Use when verifying code changes, preparing a commit/push, or checking release readiness.
---

# Data Agent Release Gate

Always run the cheapest gate that matches the scope of change (**0 external LLM tokens**):

1. **Daily / bug-fix verification (`--changed`, ~10–25s)**:
   Automatically inspects `git status` / `git diff` and runs ONLY the affected capability-domain tests plus `cli validate`, prompt length caps, and architecture/security/hygiene guards:
   ```powershell
   python .agents/skills/data-agent-release-gate/scripts/release_gate.py --changed
   ```
2. **Pre-milestone lock-in (`--full`, dual-mode pytest, 0 LLM tokens)**:
   Runs `cli validate`, prompt length caps, untracked/secret cleanliness check, and full `pytest` (automatically runs Live MySQL + Offline CI when `127.0.0.1:3306` is listening and `BIRD_MYSQL_PASSWORD` is set, otherwise Offline CI):
   ```powershell
   python .agents/skills/data-agent-release-gate/scripts/release_gate.py --full
   ```
3. **Update `progress.md` and commit/push**:
   - Never stage files under `out/`, `.cache/`, `.env`, or `config/local.json`.
   - Never run a full live Golden Eval automatically inside a release gate; if a milestone live eval is warranted, invoke `data-agent-eval-triage` preflight and ask the user for explicit approval first.
