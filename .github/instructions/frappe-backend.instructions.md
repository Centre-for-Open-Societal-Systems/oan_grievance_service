---
applyTo: "**/*.py,**/doctype/**/*.json,**/patches.txt,**/hooks.py"
---
Review against the OAN Frappe backend standard (full rules in `.agents/shared/oan-shared-rules.md` and `.agents/code-review-agent/rules.md`). Flag every breach on the exact line.

1. **No hardcoded role names.** Gate APIs with read/write permission on the real DocType that holds the data (e.g., `frappe.has_permission("DA Visit", "read")`), never `"Helpdesk" in frappe.get_roles()`.
2. **No placeholder DocTypes** created just to carry a permission.
3. **No separate `user_type` field.** Horizontal user type comes from the `OAN IAM Service` key/id.
4. **No hardcoded status names or lists.** Use existing terminal-status helpers (e.g., `terminal_lead_statuses()`, `terminal_states()`) or active-record checks.
5. **No `frappe.get_all` leaks.** User-facing reads use `frappe.get_list` or explicit scope filters + `# <scope>-exempt: <reason>`. Never return `""` from `permission_query_conditions`.
6. **No mid-request `frappe.db.commit()`.** External calls (DA Services, SMS/email, webhooks) and `frappe.enqueue` reading uncommitted writes must run after commit (`after_commit` / `enqueue_after_commit=True`).
7. **Decorator order:** `@route` -> `@handle_api_errors` -> guard -> `@validate_request` -> `@api_doc`. Routes stay under `/api/v1/...` (gateway rewrites `/v1/...`).
8. **No raw SQL in `api/`, no N+1 queries, explicit `timeout=` on outbound HTTP.**
9. **Sync contracts:** route/schema changes regenerate `openapi/`, `apisix/`, and `postman/` in the same PR. `patches.txt` is append-only.
10. **i18n & security:** user-facing strings go through `_()` without f-strings inside `_()`. Never log secrets, OTPs, tokens, or unredacted PII.
11. **App CI:** `OAN_HELM_REF` in `ci/package_chart.py` must track `main`, never a pinned old commit.
