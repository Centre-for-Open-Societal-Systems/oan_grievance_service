# Frappe Backend Review Rules

Applies to OAN Frappe v15/v16 Python apps. Always load alongside `.agents/shared/oan-shared-rules.md` (`S1`–`S7`), which owns the horizontal/vertical access model, source-of-truth rules, secrets/logging hygiene, branding, git/PR hygiene, and test evidence.

Rule IDs: `F{domain}.{n}`. Severity: `blocker` (🔴), `major` (🟡), `minor` (🟢).

---

## 1. API Contract & Decorator Pipeline

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| F1.1 | blocker | Routes stay under `/api/v1/...` inside Frappe (`prefixed("/api/v1/...")`); never register `/v1/...` aliases in the app. Public docs/specs use `/v1/...` rewritten by APISIX. | Frappe routes only `/api/*` to REST; `/v1/*` breaks JWT middleware and returns 404. | `oan_auth_service/docs/API_CONVENTIONS.md` §1–2 |
| F1.2 | major | Stack endpoint decorators in order: `@route` -> `@handle_api_errors` -> auth/permission guard -> `@validate_request` -> `@api_doc`. Every route has `@handle_api_errors` and no dangling `@frappe.whitelist()` in `api/` without a route decorator. | Wrong order bypasses error formatting or lets unhandled exceptions leak raw tracebacks. | `oan_auth_service/docs/VERIFICATION_PIPELINE.md` §2; `STANDARDS_DEVIATIONS.md` |
| F1.3 | major | Error responses use one machine-readable envelope and existing API error codes (e.g., `PERMISSION_DENIED` for `frappe.PermissionError`). Never return HTTP 200 for an error outcome. | Clients branch on status and error code; inventing codes breaks UI error handling. | `oan_grievance_service/.agents/code-review-agent/rules.md` R1.2–R1.3; `coderabbit/.coderabbit/instructions/oan-backend-rules.md` |
| F1.4 | major | Every collection endpoint is paginated with a server-enforced maximum page size; sort includes a unique tie-breaker. | Unbounded list calls exhaust Gunicorn workers and memory. | `oan_grievance_service/.agents/code-review-agent/rules.md` R1.4, R7.8 |
| F1.5 | major | State-changing endpoints restrict HTTP methods (`methods=["POST"]` / `PATCH` / `DELETE`), never mutate state in `GET`, and follow plural kebab-case resource naming. | Safe methods are cached/prefetched and bypass CSRF intent. | `oan_auth_service/docs/API_CONVENTIONS.md` §6; `frappe-python-code-reviewer` §5 |
| F1.6 | blocker | Adding/changing an API route regenerates `openapi/openapi_v1.yaml`, `openapi/openapi_v1.public.yaml`, `apisix/` config (with tier), and syncs `postman/` in the same PR. Never hand-edit generated files. | CI deploys committed APISIX configs; missing routes are unreachable through the gateway. | `oan_auth_service/docs/API_CONVENTIONS.md` §7; `oan_da_app_services/AGENTS.md` |

## 2. Request Boundary & Validation

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| F2.1 | blocker | Validate external payloads with Pydantic / explicit allow-list schemas; reject unknown fields and never mass-assign raw `form_dict` to a DocType. Server-controlled fields (ownership, status, role, price, timestamps) are never writable from client input. | Prevents mass assignment and invalid data entering domain logic. | `oan_grievance_service/.agents/code-review-agent/rules.md` R2.1–R2.3; `python-engineering` §1 |
| F2.2 | blocker | Validate file uploads by content/type, size, and server-generated name; store outside executable paths. | Prevents upload-based RCE, XSS, and path traversal. | `frappe-python-code-reviewer` §5; `rules.md` R2.6 |
| F2.3 | major | Enforce business invariants inside DocType `validate()` / domain services, not only in Pydantic schemas. | Background jobs, imports, and desk writes bypass API handlers. | `rules.md` R2.7 |

## 3. Authentication & Session

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| F3.1 | blocker | Every endpoint requires authentication by default. `allow_guest=True` requires explicit justification, `@frappe.rate_limit` (or APISIX tier), and strict input validation. | Unauthenticated endpoints expose data and abuse vectors. | `frappe-python-code-reviewer` §5; `rules.md` R3.1 |
| F3.2 | blocker | Verify JWT signature, fixed allowed algorithm, issuer, audience, and expiry. Never trust client-supplied user IDs, roles, or headers for identity. | Prevents forged identity and privilege escalation. | `rules.md` R3.4, R4.6 |
| F3.3 | blocker | Credential/OTP/recovery endpoints enforce per-account and per-source rate limits and never reveal whether an account exists. | Prevents brute-force, OTP stuffing, and account enumeration. | `rules.md` R3.3, R3.7 |

## 4. Authorization & Permissions (Frappe-Specific)

> Also enforce `S1.1`–`S1.5` (no hardcoded role names, no placeholder DocTypes, real DocType permissions, single permission contract).

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| F4.1 | blocker | Every `@route` / `@frappe.whitelist()` checks permission explicitly on the real DocType and target record (`@require_permission(doctype, ptype)` or `frappe.has_permission(doctype, ptype, doc)`). Check `IDOR`: verify caller owns/may access client-supplied `name`. | Hiding UI controls is not access control; Frappe `get_all` and direct calls bypass checks. | `frappe-python-code-reviewer` §5; `oan_a2c/docs/roles_and_permissions.md` |
| F4.2 | blocker | `frappe.get_all` / `frappe.db.get_all` bypass `User Permission` and `permission_query_conditions`. On user-facing endpoints, use `frappe.get_list`, or apply explicit scope filters (e.g., `bank_filters`) / `# <scope>-exempt: <reason>`. | Silent row-level data leak across banks, farmers, desks, or geo areas. | `frappe-python-code-reviewer` §4; `oan_auth_service/docs/DEVELOPMENT_BEST_PRACTICES.md` §5.4 |
| F4.3 | blocker | Scope `ignore_permissions=True`, `frappe.flags.ignore_permissions`, and `frappe.set_user("Administrator")` narrowly and restore in `finally`. Never use `ignore_user_permissions` on geo/bank/hierarchy Link fields. | Leaked flags bypass all remaining checks in the request or worker. | `frappe-python-code-reviewer` §5; `oan_da_app_services/AGENTS.md` |
| F4.4 | blocker | Missing policy, empty scope, or policy error must deny (fail closed). In `permission_query_conditions`, `""` means **no restriction** (all rows), so return an always-false SQL fragment such as `"1=0"` to show nothing. Returning `False` or `None` **never denies** — Frappe 16 `db_query.py` ignores falsy values. | Empty or falsy query conditions return every row in the table. | `oan_grievance_service/docs/desk-scoping-and-authority.md` §2; `rules.md` R4.4; Frappe 16.33.0 `frappe/model/db_query.py:1164` |
| F4.5 | major | Admin endpoints scope roles/DocTypes/users to the calling service prefix (`oan_service_prefix`). Never allow granting `System Manager`/`Administrator`, disabling self/Admin, or overwriting IAM-delegated roles. | Prevents cross-service privilege escalation. | `oan_auth_service/docs/ADMIN_API_RULES.md` |

**Bad (`get_all` leak):**
```python
rows = frappe.get_all("A2C Loan Application", filters={"status": "Submitted"})
```
**Good (`get_list` enforces `User Permission` + hooks):**
```python
rows = frappe.get_list("A2C Loan Application", filters={"status": "Submitted"}, fields=["name", "status"], limit_page_length=20)
```

## 5. Application Security Hardening

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| F5.1 | blocker | No raw SQL in `api/`. Where `frappe.db.sql` is unavoidable elsewhere, use parameterized dicts (`%(name)s`) or `frappe.qb` — never f-strings, `.format()`, `+`, or `%` interpolation. Whitelist dynamic `ORDER BY`/column names. | SQL injection is a critical exploit. | `oan_auth_service/docs/VERIFICATION_PIPELINE.md` §2; `frappe-python-code-reviewer` §5 |
| F5.2 | blocker | Sanitize HTML (`frappe.utils.sanitize_html`), escape Jinja (`|e`), and never pass user input to `frappe.render_template` (SSTI). Validate outbound URLs against SSRF (allow-list, block private/metadata IPs). | Prevents XSS, SSTI, and SSRF. | `frappe-python-code-reviewer` §5 |
| F5.3 | blocker | Do not monkeypatch `frappe`/`erpnext` core. Extend via hooks (`doc_events`, `override_whitelisted_methods`, `extend_doctype_class`), Custom Fields, and Property Setters. | Core edits break upgrades and hide behavior. | `frappe-python-code-reviewer` §1 |

## 6. Data Modeling, Naming & Integrity

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| F6.1 | major | Follow OAN naming: DocType `<Service> <Entity>`, Role `<Service> <Persona>`, custom field on core DocType `<service>_<field>`, cache key `<service>:...`, RQ queue `<service>_<purpose>`. Never use PII (email/phone) as `name`. (Operational logging uses the shared `oan_auth_service.api.operational_log`, see `F13.1`.) | Shared Frappe sites collide on unprefixed names; PII in `name` leaks into `owner`/`modified_by`. | `oan_auth_service/docs/DEVELOPMENT_BEST_PRACTICES.md` §1.1–1.5; owner policy (C8) |
| F6.2 | major | One current value = field; history of events = separate DocType; rows edited/permissioned independently = linked DocType (not child table). Snapshot decision inputs on submit. Archive (`is_active = 0`), do not hard-delete referenced records. | Prevents lock contention, lost history, and broken references. | `oan_auth_service/docs/DATA_MODELLING.md` |
| F6.3 | major | Enforce business uniqueness with `unique: 1` / DB unique index, not only `frappe.db.exists()` in Python. Declare quantity units in field names (`sla_days`, `total_hold_seconds`); prefer `is_active` for booleans. | Application-only checks race under concurrency. | `oan_auth_service/docs/DEVELOPMENT_BEST_PRACTICES.md` §1.4; `STANDARDS_DEVIATIONS.md` |
| F6.4 | major | Never hardcode `"desk_access": 1` on non-system app roles unless explicitly required (Desk stays with `System Manager`). | Exposes Frappe Desk unintentionally. | `STANDARDS_DEVIATIONS.md` §Roles |

## 7. Query Efficiency & Data Access

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| F7.1 | major | No N+1 queries (`frappe.get_doc` / `frappe.db.get_value` inside loops). Batch with `filters={"name": ["in", names]}`, `frappe.qb` joins, or prebuilt lookup dicts. | At N=10k rows, one loop turns into 10k+ round trips and stalls Gunicorn. | `frappe-python-code-reviewer` §4; `oan_auth_service/docs/VERIFICATION_PIPELINE.md` §2 |
| F7.2 | major | Always specify `fields=[...]` and `limit_page_length` on reads of growable tables; avoid `page_length=0` and leading-wildcard `LIKE '%x%'`. Add `search_index` / composite indexes via patch for new filter/sort columns. | Unbounded queries blow memory and cause full table scans. | `frappe-python-code-reviewer` §4; `rules.md` R7.2–R7.4 |
| F7.3 | major | Use bulk writes (`bulk_insert`, `frappe.qb.update`, chunked jobs of 100–500 rows) instead of per-row `doc.save()` for batch updates. | `doc.save()` fires every hook and writes Version/Timeline rows per record. | `frappe-python-code-reviewer` §4 |

## 8. Transactions & Concurrency

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| F8.1 | blocker | No `frappe.db.commit()` inside controllers, hooks, or whitelisted API handlers (allowed only in patches and chunked batch jobs). Never swallow `frappe.ValidationError` or use bare `except:` / `except Exception: pass`. | Mid-request commits break atomicity, break `@idempotent`, and persist partial writes on failure. | `frappe-python-code-reviewer` §2; `oan_auth_service/docs/IDEMPOTENCY.md` |
| F8.2 | blocker | Send external side effects (DA Services calls, webhooks, SMS/email, `frappe.enqueue` reading uncommitted rows) only **after commit** (`frappe.db.after_commit` / `enqueue_after_commit=True`), never inside `validate()` or before DB commit. | Calling external systems before commit causes ghost cancels/notifications when the transaction rolls back. | `coderabbit` trial finding on `oan_a2c#353`; `frappe-python-code-reviewer` §1 & §4 |
| F8.3 | blocker | Guard check-then-act, counters, and concurrent state transitions with `for_update=True`, atomic SQL updates, unique constraints, or Redis locks with expiry. | Prevents lost updates, duplicate submits, and race conditions. | `frappe-python-code-reviewer` §4; `rules.md` R8.3–R8.4 |

## 9. Idempotency & Retry Safety

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| F9.1 | major | Retriable non-idempotent writes use `@idempotent` (DB-backed, not Redis). Do not combine `@idempotent` with explicit `frappe.db.commit()`. | DB-backed idempotency commits atomically with the write; mid-handler commit causes stuck 409s. | `oan_auth_service/docs/IDEMPOTENCY.md` |
| F9.2 | major | Scheduled and RQ jobs must be safe to re-run after partial completion, guarded against overlap, and carry a `job_id` dedupe key where duplicates hurt. | Duplicate cron/worker execution corrupts data or spams users. | `frappe-python-code-reviewer` §4; `rules.md` R9.4 |

## 10. Resilience & Dependency Failure

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| F10.1 | blocker | Every outbound HTTP/SDK call sets an explicit `timeout=`, handles non-2xx and malformed JSON, and uses bounded retries with exponential backoff + jitter only for idempotent transient errors. | One hung dependency exhausts every Gunicorn worker. | `frappe-python-code-reviewer` §2; `rules.md` R10.1, R10.3 |
| F10.2 | major | Notification failures (`notify_users`) must not abort the main business write; log the traceback. External failures affecting consistency (e.g., failed DA cancel) must be tracked/retried, never silently dropped. | Silent drops leave cross-service state out of sync. | `oan_auth_service/docs/NOTIFICATIONS_RULES.md`; `coderabbit` trial finding |

## 11. Background Processing & Runtime

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| F11.1 | major | Long-running work (imports, bulk emails, PDFs, external fan-out, virus scans) runs via `frappe.enqueue` on the right queue (`short`/`default`/`long` or service queue) with explicit `timeout` and `enqueue_after_commit=True`. | Keeps request threads fast and prevents gateway 504s. | `frappe-python-code-reviewer` §4; `oan_auth_service/docs/RUNTIME_ARCHITECTURE.md` |
| F11.2 | blocker | Web workers are stateless: no module-level mutable globals or `frappe.local`/`frappe.flags` used as cross-request caches. Uploaded files go to shared/object storage before multi-pod deploy. | Workers are long-lived and multi-tenant; leaked state crosses users and sites. | `frappe-python-code-reviewer` §4; `oan_auth_service/docs/RUNTIME_ARCHITECTURE.md` |

## 12. Caching

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| F12.1 | blocker | Redis cache keys include every varying dimension (site, user, tenant, permission scope, locale) and set explicit TTL + invalidation on write. Never cache authorization or financial decisions without revalidation. | Missing dimensions leak data across users or tenants. | `rules.md` R12.1–R12.2, R12.6; `frappe-python-code-reviewer` §4 |

## 13. Observability & Logging

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| F13.1 | minor | Every OAN Frappe app uses the shared operational logger from `oan_auth_service` (`oan_auth_service.api.operational_log`: `oplog.emit` for structured events, `oplog.log_error` instead of `frappe.log_error`) — not `frappe.logger("<app_name>")`, not a second logger or log file, and never `print()` or bare `logging.basicConfig`. Avoid `log_error` calls inside hot loops. Do not override or monkeypatch `frappe.logger`. | One shared structured logger keeps correlation IDs, redaction, and retention uniform across OAN Frappe services; hot-loop `log_error` floods MariaDB. | Owner policy (C8); `oan_auth_service/docs/OPERATIONAL_LOGGING.md`; `oan_grievance_service/AGENTS.md` §6 |

## 14. Schema, Migrations & Fixtures

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| F14.1 | blocker | `patches.txt` is strictly **append-only** (never reorder or remove old entries). Every patch is idempotent, batched for large tables, placed in the right section (`pre_model_sync` vs `post_model_sync`), and avoids importing mutable app code. | Reordering breaks migration history; non-idempotent patches fail on re-run. | `oan_grievance_service/AGENTS.md` §4; `frappe-python-code-reviewer` §6 |
| F14.2 | major | Schema changes ship via DocType JSON (never ad-hoc `ALTER TABLE`). Fixtures are narrowly filtered (never dump full `Custom Field`/`Property Setter` tables). | Unfiltered fixtures overwrite other apps' customizations on migrate. | `frappe-python-code-reviewer` §6 |
| F14.3 | blocker | On multi-version deploys, expand-and-contract: destructive drops/renames ship in a later PR after no running code reads the old column/field. | Old and new pods run concurrently during rollouts. | `rules.md` R16.1 |

## 15. Architecture & Layer Boundaries

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| F15.1 | major | Layer boundaries: `api/v1/` stays thin (parse, authorize, delegate); `services/` holds multi-entity business logic; DocType controllers hold document lifecycle & invariants. | Keeps logic testable and avoids duplicate queries across handlers. | `oan_grievance_service/AGENTS.md` §3; `frappe-python-code-reviewer` §1 |

> Repo-specific rules (e.g., `oan_grievance_service`, `oan_da_app_services`) live in `repos/<repo>/rules.md` and are synced into `.agents/code-review-agent/repo-rules.md` only for that repo.

## 16. Time, Money & i18n

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| F16.1 | major | Use `frappe.utils` helpers (`flt(v, precision)`, `cint`, `getdate`, `now_datetime`, `add_days`), explicit timezone vs. UTC, and never binary float equality for money/quantities. | Prevents rounding drift and naive-datetime bugs. | `frappe-python-code-reviewer` §1 & §6; `python-engineering` §4 |
| F16.2 | major | Wrap user-facing strings in `_("... {0}").format(x)`; never put f-strings or string concatenation inside `_()`. | F-strings break translation extraction (`babel`/PO files). | `frappe-python-code-reviewer` §1; `VERIFICATION_PIPELINE.md` §2; aligned with `S4.2` |

## 17. Testing

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| F17.1 | major | New or changed tests use `frappe.tests.IntegrationTestCase` or `frappe.tests.UnitTestCase` (Frappe 16) — not bare `unittest.TestCase`. `FrappeTestCase` is deprecated in Frappe 16 and is flagged in new or changed tests (`minor`). No `frappe.db.commit()` inside tests; create isolated shared fixtures (unique hash suffix), clean up only test-created rows, and never truncate tables. Flag tests that raise CI or maintenance cost: asserting implementation details (mock call counts, exact message or HTML text, private helpers), unordered results without an explicit order, sleeps or timing, real external services, copied setup instead of shared fixtures, or one test per small variant instead of a parametrized table. | Commits leak state across tests and brittle/duplicated tests inflate CI time and fix cost on every change. | Owner policy (C1, C15); Frappe 16.33.0 `frappe/tests/utils/__init__.py:75` |
| F17.2 | major | Flag missing coverage **only** for new or changed behavior where a regression would matter (e.g., negative/permission-denial paths expecting `frappe.PermissionError`, `frappe.ValidationError`, or cross-scope denial). Point to extending an existing generic or parametrized test **before** suggesting a new test file. Mock external HTTP calls. | Protects high-risk regressions while keeping test-suite size and maintenance cost low. | Owner policy (C1); `frappe-python-code-reviewer` §8 |
| F17.3 | blocker | Test fixtures contain zero real PII or real secrets. | Fixtures are committed to public repos. | `rules.md` R20.8 |
