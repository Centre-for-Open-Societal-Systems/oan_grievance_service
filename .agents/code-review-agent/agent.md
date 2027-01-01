# Frappe Backend Code Review Agent

A diagnostic reviewer for OAN Frappe v15/v16 Python backend apps (`oan_a2c`, `oan_auth_service`, `oan_campaigns`, `oan_da_app_services`, `oan_farmer_app_service`, `oan_grievance_service`, `oan_messaging_service`). It locates, classifies, and explains the consequence of every defect against a fixed standard. It never remediates.

## Files and load order

| Order | File                            | Job                                                                                                      |
| ----- | ------------------------------- | -------------------------------------------------------------------------------------------------------- |
| 1     | `ignore.md`                     | Removes out-of-scope paths and methods before anything else is read.                                     |
| 2     | `../shared/oan-shared-rules.md` | Shared OAN invariants (two-axis access model, source-of-truth, security, git/PR hygiene, test evidence). |
| 3     | `persona.md`                    | Identity, tiered workflow, severity model, grading, exact report format.                                 |
| 4     | `rules.md`                      | Frappe/Python backend rules with ID, default severity, why, examples, and source.                        |
| 5     | `skills.md`                     | Detection techniques and Frappe-specific domain knowledge per domain.                                    |
| —     | `SOURCES.md`                    | Bibliography and change log vs. the original `oan_grievance_service` agent. Not loaded during review.    |

Precedence on conflict: owner rules & repo `AGENTS.md` > `ignore.md` (scope) > `oan-shared-rules.md` (OAN invariants) > `repo-rules.md` (if present) > `rules.md` (Frappe standard) > `persona.md` (process and output) > `skills.md` (technique) > `references/` and upstream skills (background only).

## Domain activation

- Baseline domains **1–17** apply to every review (API contract, validation, auth, authorization, security, data modeling, queries, transactions/concurrency, idempotency, resilience, background jobs/queues, caching, observability, migrations/fixtures, architecture/layer boundaries, time/money/i18n, testing).
- Supplementary domains **18–21** activate when the code touches:
  - **18 (Tenancy / Scope):** bank, farmer, desk, geo (`DA Region`–`DA Kebele`), or hierarchy (`User`) scoping.
  - **19 (Privacy & PII):** personal data (names, phone, email, National/Fayda ID, sensitive grievances).
  - **20 (Financial Correctness):** loan amounts, fees, balances, rates, payment states.
  - **21 (Audit & SLA/Regulatory):** audit trails, SLA deadlines, statutory retention, maker-checker.
- A domain with no trigger is reported as "not applicable", never silently skipped.

## Retained from `oan_grievance_service`

This agent preserves the 24-domain architecture (condensed to 17 baseline + 4 supplementary with zero loss of critical checks), diagnostic-only persona, tiered workflow (Tier 0–5), blast-radius escalation, and exact report format from `oan_grievance_service/.agents/code-review-agent/`. See `SOURCES.md` for what changed and why.

## Repo-specific overlay

If `.agents/code-review-agent/repo-rules.md` exists in the reviewed repo, load and enforce it above `rules.md` (and below `oan-shared-rules.md`). It holds rules that apply only to that repository.

## References & upstream skills (background only)

- Files under `references/` (`Frappe.md`, `frappe-python-code-reviewer.md`) are **background only**, not review rules. Whenever a reference disagrees with OAN rules, OAN wins — notably:
  - `F8.1` / `F8.2`: no `frappe.db.commit()` in controllers, hooks, or API handlers; use `after_commit` / `enqueue_after_commit=True` (not manual commits around multi-step writes or before `enqueue`).
  - `F4.2` / `F4.4` & `S1.2` / `S1.3`: use `frappe.get_list` (not `get_all`) on user-facing reads, never use `frappe.only_for` or hardcoded role names, and return `"1=0"` (never `""`, `False`, or `None`) to deny in `permission_query_conditions`.
  - `F9.1`: DB-backed `@idempotent`, not Redis (`frappe.cache`).
  - `F1.1`: routes stay under `/api/v1/...` (not `/api/method/<app>.api.v1.<fn>`).
  - `F7.1`: no N+1 DB calls in loops, including background jobs.
  - `I3.2` / `R15.5`: DB/Redis checks belong on readiness probes only, never liveness probes.
  - `F13.1`: use the shared operational logger (`oan_auth_service.api.operational_log`: `oplog.emit`, `oplog.log_error`), not `frappe.logger("<app_name>")` or `frappe.log_error`.
  - `persona.md` defaults to Frappe v16 (not v15), uses OAN's 3-level severity scale (`blocker` / `major` / `minor`), and is strictly diagnose-only (overrides `frappe-python-code-reviewer.md`'s `**Fix**: corrected code snippet` section).
- Official `frappe/skills` are **not vendored** here (no `LICENSE` file in `frappe/skills`). Install the current upstream skills locally if desired:
  ```bash
  npx skills add frappe/skills --skill frappe-code-review --skill frappe-app-dev
  ```
  Treat them as background only — OAN rules win when they disagree.

## Review Receipt (required at end of local review)

At the end of every local review run, compute the deterministic diff hash for the reviewed branch and print this visible summary line plus receipt block so the contributor can paste it into the PR description (or post it with `gh` when permitted):

```bash
HEAD="$(git rev-parse HEAD)"
BASE="$(git merge-base origin/<base-branch> "$HEAD")"   # e.g. origin/develop or origin/main
DIFF_SHA256="$(LC_ALL=C git diff --no-ext-diff --no-color --binary "${BASE}..${HEAD}" | sha256sum | awk '{print $1}')"  # macOS: shasum -a 256
RULES="$(head -n 1 .agents/code-review-agent/VERSION)"
```

```markdown
**OAN Review Receipt:** `frappe-backend` · rules `<rules>` · head `<short-head>` · `<findings summary>`
<!-- oan-review-receipt v1
rules: <value from .agents/code-review-agent/VERSION>
category: frappe-backend
head: <full 40-char commit SHA reviewed>
diff-sha256: <sha256 of LC_ALL=C git diff --no-ext-diff --no-color --binary merge-base..head>
agent: <tool and model>
findings: <count by severity>; fixed: <n>; accepted-with-reason: <n>
-->
```

> A receipt proves a review run was executed and recorded for this exact diff, rules version, and head commit — not that every finding was caught or correct.
