# Sources & Changes vs. `oan_grievance_service`

## Sources used

- Existing agent: `oan_grievance_service/.agents/code-review-agent/` (24-domain architecture, diagnostic persona, tiered workflow, escalation, ignore patterns, bibliography)
- Skill archive: `_sources/frappe-python-code-reviewer/frappe-python-code-reviewer/SKILL.md` (Frappe v13–v16 conventions, N+1, `get_all` vs `get_list`, transactions, negative-condition checklist)
- Skill archive: `_sources/python-engineering/python-engineering/SKILL.md` (typed Python, Decimal, timezone-aware UTC, testing strategy)
- Shared OAN docs: `oan_auth_service/docs/` (`ARCHITECTURE.md`, `API_CONVENTIONS.md`, `ADMIN_API_RULES.md`, `DATA_MODELLING.md`, `DEVELOPMENT_BEST_PRACTICES.md`, `GIT_WORKFLOW.md`, `IAM_COARSE_REALM_AND_DOCPERM_UI_GUIDE.md`, `IDEMPOTENCY.md`, `NOTIFICATIONS_RULES.md`, `OPERATIONAL_LOGGING.md`, `RUNTIME_ARCHITECTURE.md`, `VERIFICATION_PIPELINE.md`)
- Deviations: `frappe-bench/apps/STANDARDS_DEVIATIONS.md`
- Repo guides: `oan_a2c/docs/roles_and_permissions.md`, `oan_grievance_service/AGENTS.md`, `oan_grievance_service/docs/desk-scoping-and-authority.md`, `oan_da_app_services/AGENTS.md`
- CodeRabbit trial findings: `coderabbit/.coderabbit/instructions/oan-backend-rules.md` and `ai-pr-reviewer-plan.md`
- Owner rules: `~/.agents/AGENTS.md` and `~/.orca/bots/developer/MEMORY.md`

## What changed vs. `oan_grievance_service/.agents/code-review-agent/`

1. **Extracted shared OAN invariants** into `shared/oan-shared-rules.md` (included, not duplicated) so all 5 categories share one source of truth.
2. **Reduced `rules.md` size from 58 KB to < 20 KB** so it fits cleanly inside Claude Code Review's **30 KB per-file limit** and **150 KB total limit**.
3. **Condensed generic 24 domains to 17 baseline + 4 supplementary Frappe-specific domains** while adding concrete OAN/Frappe rules (`@handle_api_errors` decorator order, `/api/v1` vs `/v1` rewrite, `frappe.get_all` vs `get_list`, `after_commit` for external calls/enqueues, DB-backed `@idempotent`, append-only `patches.txt`, `DA Region`–`DA Kebele` User Permissions, Grievance invariants).
4. **Aligned severity labels** (`blocker` / `major` / `minor`) with `ai-pr-reviewer-plan.md` and owner rules.
5. **Added PR test evidence & cross-repo impact** sections to the report format.
6. **Added `REVIEW.md` and `.coderabbit.yaml` (V3)** for multi-tool adoption (no duplicate `.coderabbit/instructions/` files; CodeRabbit reads `.agents/` directly via `code_guidelines.filePatterns`).

## Full reference copies added (coverage audit)

- `references/frappe-python-code-reviewer.md` — copied verbatim from `frappe-python-code-reviewer.zip` (`frappe-python-code-reviewer/SKILL.md`).
- `references/Frappe.md` — copied verbatim from `oan_grievance_service/.agents/skills/Frappe.md` (background only; OAN rules win on conflict).
- Shared references (`../shared/references/`): `Backend.md`, `backend-24-domain-rules.md`, and `backend-24-domain-SOURCES.md` copied verbatim from `oan_grievance_service/.agents/`.
- **Removed (not vendored):** `code-style.md`, `quality-code-review.md`, and `frappe-app-dev/` were stale 2026-10 copies from `frappe/skills` (which has no `LICENSE` file). Install the current upstream skills locally instead: `npx skills add frappe/skills --skill frappe-code-review --skill frappe-app-dev` (background only; OAN rules win on conflict).
