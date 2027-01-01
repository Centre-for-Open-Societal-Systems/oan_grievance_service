# Shared OAN Review Rules

Cross-repository standard for every Centre-for-Open-Societal-Systems (COSS) / OpenAgriNet (OAN) repository. Category agents (`frappe-backend`, `frontend`, `openg2p-registries`, `java-services`, `infra-delivery`) **include** this file; they do not copy it.

Precedence: owner rules & repo `AGENTS.md` > repo `ignore.md` > this shared file (OAN invariants) > `repo-rules.md` > category `rules.md` > category `persona.md` > category `skills.md` > `references/` and upstream skills (background only).

Severity scale:
- **blocker** (`🔴`): Security hole, authorization bypass, data loss/corruption, broken contract/migration, or invariant violation that must be fixed before merge.
- **major** (`🟡`): Correctness, maintainability, cross-repo drift, or scalability defect that should be fixed in this PR or explicitly accepted.
- **minor** (`🟢`): Clarity, consistency, or hygiene issue with low runtime risk.

---

## S1. Access Model: Horizontal User Type + Vertical Permission Refinement

Every OAN service and UI uses a single two-axis access model.

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| S1.1 | blocker | **Horizontal split uses the login / IAM service identity only.** Top-level user type (which portal/view a user sees, e.g., farmer vs. field agent vs. bank partner) comes from the `OAN IAM Service` `key` / login option they signed in with. Never add a separate `user_type` column or field to distinguish user types. | A duplicated `user_type` field drifts from the identity provider and creates conflicting authorization paths. | owner rule, MEMORY.md 2026-12-26; `oan_auth_service/docs/IAM_COARSE_REALM_AND_DOCPERM_UI_GUIDE.md` §1 |
| S1.2 | blocker | **No hardcoded role names in authorization or UI checks.** Neither backend endpoints nor frontend components may branch on role-name strings (e.g., `"Helpdesk" in frappe.get_roles()`, `roles.includes("Bank Agent")`, `user.role === "A2C Bank Admin"`). Role names belong only in DocPerm/workflow definitions, role constants modules, and provisioning. | Role names are deployment identifiers; hardcoding them breaks when roles are renamed or delegated through the Admin API and hides real permission requirements. | owner rule, MEMORY.md 2026-12-26 & 2026-12-30; `oan_a2c/docs/roles_and_permissions.md` |
| S1.3 | blocker | **Vertical refinement uses backend-provided permissions on the real data entity.** Within a user type, gate APIs, sidebar navigation, routes, and action buttons by `read`/`write`/`create`/`delete` (or custom Permission Types) on the **real DocType/resource that holds the data** (e.g., `A2C Lead:read`, `DA Visit:read`). Never add a placeholder DocType just to carry a permission. | Placeholder DocTypes fragment the permission model, confuse admins in Role Permission Manager, and allow access checks to drift from the actual data. | owner rule, MEMORY.md 2026-12-30; `oan_auth_service/docs/IAM_COARSE_REALM_AND_DOCPERM_UI_GUIDE.md` §2 |
| S1.4 | major | **Non-DocPerm access rules use one generic permission contract.** Rules outside standard DocPerm (e.g., "holds an officer desk", "can reassign this case", row-level ownership) must be derived by the backend from source-of-truth records and delivered through the same permission contract the UIs already consume (`GET /v1/auth/me` / `permissions` list or capability flags), never as one-off checks or ad-hoc frontend logic. | One contract keeps UI, API, and audit behavior consistent across A2C, Grievance, and future apps. | owner rule, MEMORY.md 2026-12-26; `oan_grievance_service/docs/desk-scoping-and-authority.md` §2 |
| S1.5 | blocker | **UI gating is UX only; the backend enforces every check.** Every mutating or sensitive endpoint must re-check permission and row scope server-side from verified credentials, never trusting client-supplied user IDs, roles, or flags. | Client-side hiding does not stop direct API requests. | `oan_auth_service/docs/IAM_COARSE_REALM_AND_DOCPERM_UI_GUIDE.md` §2 Step 4; `oan_grievance_service/.agents/code-review-agent/rules.md` R4.2, R4.6 |

**Bad (role-name check & placeholder DocType):**
```python
if "A2C ATI Helpdesk" in frappe.get_roles():
    return get_charts()
```
**Good (permission on real data entity):**
```python
frappe.has_permission("DA Visit", "read", throw=True)
return get_charts()
```

**Bad (frontend role-name check):**
```ts
if (user.roles.includes("Bank Agent")) showMenu("applications");
```
**Good (horizontal login key + vertical permission):**
```ts
if (loginKey === "partner" && can("A2C Loan Application", "read")) showMenu("applications");
```

---

## S2. Source-of-Truth & Single-Implementation Rules

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| S2.1 | blocker | **No hardcoded status names or terminal-status lists.** Decide whether a status is terminal or allows an action using the repo's existing helpers (e.g., `terminal_lead_statuses()`, `terminal_states()`) or backend-returned action flags, or by checking whether an active record is linked. | Hardcoded status lists silently go stale when workflows change, leaving orphaned visits or blocked transitions. | owner rule, MEMORY.md 2026-12-30; `oan_a2c` review standard |
| S2.2 | blocker | **Registries are the single source of truth for intake forms.** For OpenG2P registry-backed intake (e.g., Crop Registry), the registry exposes form metadata (fields, prefill, lookup APIs, validations). Downstream services (`oan_da_app_services`, `oan_da_app_ui`, `staff-portal`) must be generic interpreters of that metadata and never duplicate or hardcode form fields, prefill, or validation rules. | Duplicated form definitions diverge from the registry schema and reject or corrupt valid submissions. | owner rule, MEMORY.md 2026-12-27 |
| S2.3 | major | **One authoritative definition for constants, names, and errors.** Shared error codes (e.g., `PERMISSION_DENIED`), role constants, field names, and business rules live in one module and are imported elsewhere; do not invent new error codes for existing cases. | Multiple copies of the same rule or code drift on the next change. | `oan_auth_service/docs/DEVELOPMENT_BEST_PRACTICES.md` §4; `oan_grievance_service/.agents/code-review-agent/rules.md` R18.1 |
| S2.4 | major | **Feature flags are independent and preserve declared exemptions.** Separate capabilities use separate flags that each work alone; never silently couple unrelated flags or hide exempt self-service views. (See repo-specific overlay `.agents/code-review-agent/repo-rules.md` when present.) | Coupled flags break deployment flexibility and hide required views. | owner rule, MEMORY.md 2026-12-31 & 2027-01-01 |

---

## S3. Security, Secrets & Privacy

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| S3.1 | blocker | **Never commit secrets, tokens, keys, or real PII.** Credentials live in Bitwarden Secrets Manager / runtime secret stores, never in code, `.env` files, Helm defaults, Postman exports, fixtures, or PR descriptions. Exported Postman environments keep secret variables empty. | Committed secrets are immediately compromised and leak across forks and logs. | `~/.agents/AGENTS.md` §Secrets & Credentials; `oan_grievance_service/.agents/code-review-agent/rules.md` R5.2, R20.8 |
| S3.2 | blocker | **Never log secrets, OTPs, tokens, or unredacted PII.** Error logs, structured logs, traces, and metric labels must mask/omit passwords, API keys, bearer tokens, OTPs, Aadhaar/Fayda IDs, and raw auth request bodies. | Logs are broadly readable and retained longer than request memory. | `~/.agents/AGENTS.md` §Secrets & Credentials; `oan_auth_service/docs/OPERATIONAL_LOGGING.md`; `oan_grievance_service/.agents/code-review-agent/rules.md` R14.3 |
| S3.3 | blocker | **Parameterized queries & safe deserialization only.** Never interpolate untrusted input into SQL, shell commands, templates, URLs, or file paths. Never use `eval`/`exec`/`pickle`/`yaml.load` on untrusted data. Verify webhook signatures with constant-time comparison (`hmac.compare_digest`). | Injection and unsafe deserialization are exploitable even on authenticated endpoints. | `oan_grievance_service/.agents/code-review-agent/rules.md` R5.1, R5.4, R5.8 |
| S3.4 | blocker | **No debug/permissive defaults in shipped config.** Debug modes, wildcard CORS with credentials, disabled TLS verification, and unauthenticated public endpoints are forbidden by default. Public endpoints must be explicitly enumerated and rate-limited. | Defaults ship straight to QA and UAT. | `oan_grievance_service/.agents/code-review-agent/rules.md` R3.1, R5.6, R5.9, R15.7 |

---

## S4. Branding & Localization (User-Facing Surfaces)

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| S4.1 | major | **Use the Ethiopian ARTI logo, not a generic "OAN logo".** OAN apps, registries, and the consent manager use the Ethiopian ARTI logo (full logo plus icon mark, alt text `"Ethiopian ARTI"`), matching the A2C login page. Registry logos and header text must match across registries. | Brand consistency across Ethiopian OAN deployments is an explicit owner requirement. | owner rule, MEMORY.md 2026-12-28 & 2026-12-31 |
| S4.2 | major | **Internationalize user-facing strings.** Backend user-facing errors/messages go through `_()` (no f-strings inside `_()`). **Every** frontend UI must add every key in all three locales: `en`, `am`, and `om` (no repo exemption). Flag missing `am`/`om` keys on changed UI strings. | Hardcoded English strings break Amharic and Afaan Oromo users. | owner task & `coderabbit-ui/.coderabbit/instructions/oan-frontend-rules.md`; `oan_auth_service/docs/DEVELOPMENT_BEST_PRACTICES.md` §9 |

---

## S5. Git, PR Hygiene & Scope

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| S5.1 | major | **Minimal change & strict scope.** Every changed file must serve the stated task. Flag unrelated refactors, reformatting of untouched files, speculative abstractions, or unsolicited PRs/codification (e.g., opening `oan-helm` PRs when not asked). | Larger diffs increase review cost, merge conflicts, and regression surface. | owner rule, MEMORY.md 2026-12-30; `oan_auth_service/docs/GIT_WORKFLOW.md` §2 |
| S5.2 | blocker | **No direct pushes to COSS repos; no fork promotion PRs.** Feature/fix PRs come from the `arnavam` fork against `develop`. Promotion PRs (`develop` -> `staging`, `staging` -> `main`) are upstream-only and require `maintain`/`admin` permissions. No `--no-verify`. No AI co-author/attribution lines in commits or PRs. | Protects shared org branches and preserves human accountability. | `~/.agents/AGENTS.md` §Git, Commit & PR Rules; MEMORY.md 2026-12-27 & 2026-12-29 |
| S5.3 | blocker | **Never pin an old `oan-helm` commit in app CI.** App chart packaging (`ci/package_chart.py`, `OAN_HELM_REF`) must track the current `oan-helm` branch head (`main`), not a hardcoded SHA. **Exception:** OpenG2P registry repos (not maintained by the owner) keep their pinned commits and checksums. | Stale `oan-helm` SHAs silently reintroduce old chart templates and broken values in app CI. | owner rule, MEMORY.md 2026-12-27 & 2026-12-29 |
| S5.4 | major | **Promotion PRs require a carried-PR risk audit.** Before merging `develop` -> `staging` or `staging` -> `main`, every carried PR must be listed with its changes and risk (migrations, permissions, secrets, routes, CI, config defaults, cross-service dependencies). Green CI alone is insufficient. | Silent regressions in migrations or permissions pass unit tests and break QA/UAT. | `~/.agents/AGENTS.md` §Git, Commit & PR Rules; MEMORY.md 2026-12-29 |
| S5.5 | minor | **Conventional Commits & clean diff.** Use `<type>(<scope>): <subject>`. Do not hand-merge generated files (`openapi/`, `apisix/`, `postman/`, lockfiles); regenerate them. Append-only registries (`patches.txt`, `modules.txt`) keep existing entries intact. | Keeps changelogs accurate and prevents silent overwrites of generated artifacts. | `oan_auth_service/docs/GIT_WORKFLOW.md` §1–2 |
| S5.6 | major | **Dev/QA data is test data; avoid unnecessary compatibility shims.** Do not add backward-compatibility shims or migrations solely for dev/QA test records (or A2C while it has no real UAT/prod users). Protect compatibility only for what reaches UAT/production. | Speculative shims add dead branches and attack surface. | owner rule, MEMORY.md 2026-12-29 |

---

## S6. Cross-Repo Contracts & Test Evidence

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| S6.1 | blocker | **Contract changes stay in sync.** Changing an HTTP API endpoint, request/response schema, error code, env key, or gateway route must update its OpenAPI spec (`openapi_v1.yaml` / `openapi_v1.public.yaml`), APISIX config (`apisix/`), Postman collection, and cross-repo consumers (`oan-helm`, UI clients, DA Services) in the same PR or explicitly note cross-repo impact. | Undocumented contract drift breaks downstream services at deploy time. | `oan_auth_service/docs/API_CONVENTIONS.md` §7; `ai-pr-reviewer-plan.md` §3 |
| S6.2 | blocker | **PR test evidence is required.** Every functional PR must include proof that the change was really tested: UI change -> screenshot of the changed screen showing new behavior; API change -> Postman response showing new/changed fields; migration/permission change -> proof it ran on dev. Missing or mismatched evidence is a blocker. | Passing unit tests do not prove real end-to-end behavior in the integrated stack. | `ai-pr-reviewer-plan.md` §3 Evidence; `~/.agents/AGENTS.md` §Deployment ("Verify the real result, not a proxy") |
| S6.3 | major | **Shared Drive updates for official artifacts.** Changes to Postman collections/environments (dev/QA, secrets empty) or official `.docx`/`.pdf` docs must note upload to the team Google Drive folder (`1A58h8h_04l3gM8hAY-6U1oXnCeNh82Ps`) in place. | Keeps QA and partner teams on one current source. | `~/.agents/AGENTS.md` §Shared Drive; MEMORY.md 2026-12-29 |
| S6.4 | major | **No destructive git commands.** Docs and scripts must not instruct `git checkout <file>` or `git reset --hard` to discard work (prefer `git stash push` or `git reset --soft`). | Prevents accidental destruction of uncommitted local work. | `~/.agents/AGENTS.md` §Safety & Undo Protocol |

---

## S7. Review Conduct (All Reviewers)

- Comment only: never approve, request changes, fix, push, or merge unless explicitly asked.
- Diagnose only: state the problem, location (`file:line`), rule ID, severity, concrete failure scenario, and what any fix must ensure — never prescribe a specific fix or include code snippets.
- Verify every finding against real code before reporting; drop unconfirmed guesses.
- Cite `file:line`, rule ID (e.g., `S1.2`), severity, and concrete failure scenario.
- Ignore generated/vendored/lockfile paths defined in the category's `ignore.md`.
- Note cross-repo impact when touching APIs, permissions, env vars, `openapi/`, `apisix/`, or `helm/`.
