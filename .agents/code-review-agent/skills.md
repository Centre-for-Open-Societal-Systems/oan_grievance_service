# Skills — Frappe Backend Detection Techniques

Each domain pairs cheap Tier 2 **Signals** with targeted Tier 3 **Deep analysis**. Rule IDs link to `rules.md` (`F*`) and `.agents/shared/oan-shared-rules.md` (`S*`).

Review code as code that ships unchanged to several separate deployments, so any value that belongs to one deployment should be configuration, not hardcoded.

## Cross-domain techniques

- **Source-to-sink tracing:** Follow `form_dict` / JSON body / query params / headers from route entry to `frappe.db.sql`, `frappe.get_doc`, `frappe.render_template`, `requests.*`, file paths, logs, and responses.
- **Transaction boundary mapping:** Mark where the HTTP request transaction starts, where `frappe.db.commit()` / `after_commit` / `enqueue` occur, and what state remains if step `k` throws.
- **Interleaving analysis:** Step two concurrent copies of the same endpoint/job against the same DocType row to catch lost updates, duplicate records, and check-then-act races.
- **Scale projection:** Estimate query count and rows scanned per request at N=10k and N=1M rows.

## Domain Signals & Deep Analysis

1. **API Contract & Decorator Pipeline (`F1.*`, `S6.1`)**

   - _Signals:_ `@frappe.whitelist()` without `@route`; `@validate_request` above `@handle_api_errors`; `prefixed("/v1/...")`; missing `@api_doc`; new route without `openapi/` or `apisix/` diff; HTTP 200 returning `{"error": ...}`.
   - _Deep:_ Compare handler request/response models to `openapi/openapi_v1.public.yaml` and `apisix/` tier config.

2. **Request Boundary & Validation (`F2.*`)**

   - _Signals:_ raw `frappe.form_dict` passed to services or `doc.update(...)`; missing Pydantic schema; file upload without MIME/content/size check; invariants only in API layer.
   - _Deep:_ Enumerate writable vs. server-controlled fields (status, owner, role, bank, fee).

3. **Authentication & Session (`F3.*`)**

   - _Signals:_ `allow_guest=True`; missing `@frappe.rate_limit`; manual JWT decode without `algorithms=`, `audience`, or `issuer`; user/role read from body or custom header.
   - _Deep:_ Check auth/recovery error messages for account enumeration.

4. **Authorization & Permissions (`F4.*`, `S1.*`)**

   - _Signals:_ `in frappe.get_roles()`; `frappe.only_for(`; `user_type` column/field; new DocType with no data fields (placeholder); `frappe.get_all(` / `frappe.db.get_all(` in `api/`; `ignore_permissions=True`; `ignore_user_permissions`; `frappe.set_user("Administrator")`; `permission_query_conditions` returning `""`.
   - _Deep:_ Trace every `name` parameter to `has_permission`/`check_permission` on the real DocType and record. Confirm non-DocPerm rules derive from source-of-truth records and flow through `/v1/auth/me`.

5. **Security Hardening (`F5.*`, `S3.*`)**

   - _Signals:_ `frappe.db.sql` with f-string/`.format()`/`+`/`%`; `eval`/`exec`/`pickle`/`yaml.load`; `requests.get(user_url)`; `|safe` in Jinja; `frappe.render_template` with DB/user strings; `hmac` compared with `==`.
   - _Deep:_ Check SSRF redirect handling and file path canonicalization.

6. **Data Modeling & Naming (`F6.*`, `S2.1`)**

   - _Signals:_ unprefixed DocType/Role/custom field/cache key/RQ queue; `field:email` or phone as `autoname`; child table updated independently; `frappe.db.exists` uniqueness without `unique: 1`; hardcoded status strings/lists (`status in ("Closed", "Resolved")`); `desk_access: 1` on app role.
   - _Deep:_ Confirm terminal-status helpers (`terminal_lead_statuses()`, `terminal_states()`) are used instead of literals.

7. **Query Efficiency (`F7.*`)**

   - _Signals:_ `get_doc`/`get_value`/`db.exists` inside `for` loops; `get_all` without `fields=` or `limit_page_length`; `page_length=0`; `LIKE '%...'`; per-row `doc.save()` in batch loops.
   - _Deep:_ Express query count as `f(N)`; verify indexes exist for new filter/sort columns.

8. **Transactions & Concurrency (`F8.*`)**

   - _Signals:_ `frappe.db.commit()` in controllers/hooks/APIs; bare `except:` / `except Exception: pass`; swallowing `ValidationError`; `requests.*` / `send_mail` / `frappe.enqueue(` without `after_commit` / `enqueue_after_commit=True`; read-modify-write without `for_update=True`.
   - _Deep:_ Simulate rollback right after the external call or enqueue.

9. **Idempotency & Retry Safety (`F9.*`)**

   - _Signals:_ `@idempotent` paired with `frappe.db.commit()`; non-idempotent POST without dedupe key; scheduler job without lock/overlap guard.
   - _Deep:_ Simulate duplicate delivery and crash mid-batch.

10. **Resilience (`F10.*`)**

    - _Signals:_ `requests.*` / `httpx.*` without `timeout=`; unbounded retry loop; swallowed exception returning `{}` or `True`; notification failure aborting business write.
    - _Deep:_ Check worst-case latency sum against Gunicorn worker timeout.

11. **Background Jobs & Runtime (`F11.*`)**

    - _Signals:_ heavy work synchronous in API handler; module-level mutable dict/list cache; `frappe.local` used across requests; local filesystem writes for persistent uploads.
    - _Deep:_ Verify behavior with 2+ web pods and 1 scheduler.

12. **Caching (`F12.*`)**

    - _Signals:_ `frappe.cache.set_value` without TTL or missing user/tenant/locale in key; auth or balance read from cache without DB revalidation.
    - _Deep:_ Map every write path to cache invalidation.

13. **Observability (`F13.*`)**

    - _Signals:_ `frappe.logger(`; `frappe.log_error(`; a second custom logger or log file instead of `oan_auth_service.api.operational_log` (`oplog.emit` / `oplog.log_error`); `print(`; `logging.basicConfig`; `log_error` inside loop; passwords/OTPs/tokens/Fayda IDs/full `form_dict` in logs.

14. **Migrations & Fixtures (`F14.*`)**

    - _Signals:_ deleted/reordered lines in `patches.txt`; non-idempotent patch; `doc.save()` over whole table in patch; `frappe.db.sql("ALTER TABLE ...")`; unfiltered `fixtures` in `hooks.py`; dropping column in same PR as code removal.

15. **Architecture & Layer Boundaries (`F15.*`, `S2.2`)**

    - _Signals:_ DB queries inside `api/v1/`; business logic duplicated across handlers; hardcoded registry intake form fields duplicated in a downstream service. (Check `.agents/code-review-agent/repo-rules.md` for repo-specific signals if present.)

16. **Time, Money & i18n (`F16.*`, `S4.2`)**

    - _Signals:_ `datetime.now()` (naive); float equality `a == b` on amounts; `_("... " + x)` or `_(f"...")`; hardcoded user-facing error string.

17. **Testing (`F17.*`, `S6.2`)**
    - _Signals:_ `unittest.TestCase` or deprecated `FrappeTestCase` (`minor`) in new/changed tests instead of `frappe.tests.IntegrationTestCase` / `UnitTestCase`; `frappe.db.commit()` in `tests/`; `if not frappe.db.exists` fixture reuse; missing coverage on new/changed high-regression-risk behavior (prefer extending an existing generic/parametrized test before adding a new file); tests asserting mock call counts, exact message/HTML text, or private helpers; unordered assertions without explicit `order_by`; `time.sleep` / timing checks; real network calls; copied setup instead of shared fixtures; one test per small variant instead of parametrization; missing Postman evidence in PR description.
