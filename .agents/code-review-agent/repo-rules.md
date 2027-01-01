# Repo-Specific Review Rules — `oan_grievance_service`

Overlay for `Centre-for-Open-Societal-Systems/oan_grievance_service`. Synced into `.agents/code-review-agent/repo-rules.md` **only for this repo** (not synced to other `frappe-backend` repos).

Always load alongside `.agents/shared/oan-shared-rules.md` (`S1`–`S7`) and `.agents/code-review-agent/rules.md` (`F*`).

| ID | Sev | Rule | Why | Source |
| --- | --- | --- | --- | --- |
| GR1 | major | Notification logs record `Skipped` (not `Sent`) when Frappe drops an email (e.g., unsubscribed recipients). | Prevents false audit/delivery status. | owner rule, MEMORY.md 2026-12-27 (`oan_grievance_service`) |
| GR2 | minor | Sensitive flag follows current grievance type (cleared when moved to non-sensitive); submitter gets SMS + email on every reassignment; reassignment shows only adjacent role level (next level only if adjacent is empty); kebele reassignment shows only kebele officers tied to the grievance's kebele; voice duplicate-skip is request flag only (no Settings/DocType field); DA may be both assisted submitter and resolver only at the lower level; User Management stats support dynamic active role levels (no hardcoded `Literal["L1","L2"]`) and exclude rejected/resolved/closed. | Explicit owner-confirmed grievance domain invariants. | owner rules, MEMORY.md 2026-12-25 to 2026-12-27 |
| GR3 | major | **Grievance officer onboarding:** no registry-to-grievance sync (no first-sign-in seating, no hourly job); officers are added manually via Add Officer from DA/Staff registers. | Explicit owner decision (STG-527). | owner rule, MEMORY.md 2026-12-29 |
| GR4 | minor | **Grievance write responses:** endpoints writing a grievance return `current_state` (and `timeline_event` when adding one). | Contract required by `oan_grievance_ui`. | `oan_grievance_service/AGENTS.md` §3 |
| GR5 | major | **Field-level access for sensitive grievance data:** where fields of a grievance differ in sensitivity (e.g., sensitive grievances, submitter identity/contact PII), enforce read and write permission per field/role rather than exposing all fields on the base record. | Prevents unauthorized disclosure of sensitive complaints and submitter PII. | original `oan_grievance_service` `R4.5` |
| GR6 | major | **Audit trail integrity & atomicity:** security- and workflow-significant actions (reassignment, status transition, permission change, sensitive-grievance access, deletion) emit append-only, immutable audit/timeline records with actor, action, target, instant, and outcome; commit them atomically with the action, keep them separate from operational logs, and reference sensitive values rather than copying them. | Preserves provable, tamper-resistant case history without leaking PII into audit stores. | original `oan_grievance_service` `R24.1`–`R24.4`, `R24.7` |
| GR7 | major | **SLA & calendar deadline semantics:** persist SLA and statutory deadlines as zoned due instants with automated tracking/escalation (not computed on read), and compute business-day/working-hour deadlines in the governing named IANA time zone (never a fixed offset or host server zone). | Prevents silent SLA drift across DST/zone boundaries and inconsistent read-time calculations. | original `oan_grievance_service` `R24.5`, `R19.2` |
| GR8 | major | **Bulk mutation scoping & sargable queries:** restrict bulk updates/deletes with an explicit predicate (never unscoped mass mutation), and avoid wrapping indexed columns in SQL functions or conversions that prevent index use. | Prevents accidental mass corruption and full table scans at scale. | original `oan_grievance_service` `R8.10`, `R7.4` |
| GR9 | major | **Cache headers & explicit output models:** responses containing personal or authorization-dependent data must forbid storage by shared caches (`private`/`no-store`), and API responses must use explicit output models rather than serializing raw DocType documents. | Prevents shared-cache PII leaks and accidental exposure of internal fields. | original `oan_grievance_service` `R12.3`, `R1.7` |
| GR10 | minor | **API evolution & error disclosure hygiene:** within one API version (`/api/v1`), changes must be additive only (no removed/renamed fields, tightened validation, or new required inputs without deprecation metadata). Error responses must not expose stack traces, SQL text, internal hostnames, file paths, or raw dependency errors. | Protects `oan_grievance_ui` and external callers from breaking changes and internal info leaks. | original `oan_grievance_service` `R16.5`, `R5.7` |

## Detection Signals
- Notification log marking dropped/unsubscribed email as `Sent`.
- Registry-to-grievance officer sync jobs or first-sign-in seating logic.
- Hardcoded `Literal["L1","L2"]` in officer stats.
- Grievance write endpoint omitting `current_state` (or `timeline_event` when adding one).
- Duplicate-skip stored on Grievance Settings or Grievance DocType instead of request flag.
- Sensitive grievance or submitter PII fields returned without field-level permission filtering.
- Workflow/reassignment/permission action missing an atomic append-only audit/timeline entry, or copying raw PII into audit records.
- SLA due dates computed on read, or business-day arithmetic using host zone / fixed UTC offset instead of a named IANA zone.
- Unscoped bulk update/delete without a `WHERE`/filter predicate, or SQL predicates wrapping indexed columns in functions.
- Raw `doc.as_dict()` returned directly from an API handler, or missing `private`/`no-store` cache headers on personal/auth responses.
- Breaking field removal/rename/new required field inside `/api/v1`, or error response echoing SQL, paths, hostnames, or raw dependency text.
