# Code Review Instructions — Frappe Backend

This repository uses the OAN **frappe-backend** code review standard. Comment only — never approve, request changes, fix, push, or merge.

<!-- Claude Code Review limits: <= 8 @ includes, <= 30 KB per file, <= 150 KB total. (6 includes below) -->

@.agents/code-review-agent/ignore.md
@.agents/shared/oan-shared-rules.md
@.agents/code-review-agent/agent.md
@.agents/code-review-agent/persona.md
@.agents/code-review-agent/rules.md
@.agents/code-review-agent/skills.md

## Repo-specific reminders

- Check `patches.txt` is strictly append-only.
- Verify `openapi/` + `apisix/` + `postman/` regeneration when any route or schema changes.
- Require PR test evidence (Postman response for API changes; dev proof for migrations/permissions).
- Never allow `OAN_HELM_REF` in `ci/package_chart.py` to pin an old commit (must track `main`).

- If `.agents/code-review-agent/repo-rules.md` exists in this repo, read and enforce it as well (repo-specific overlay).
- Optional upstream Frappe skills are **not vendored** here (no `LICENSE` file in `frappe/skills`). To install locally: `npx skills add frappe/skills --skill frappe-code-review --skill frappe-app-dev`. Treat them as background only — OAN rules win when they disagree.
- At the end of a local review run, print the visible summary line and `<!-- oan-review-receipt v1 ... -->` block defined in `.agents/code-review-agent/agent.md` (using `rules` from `.agents/code-review-agent/VERSION`, full `head` SHA, and SHA-256 of `LC_ALL=C git diff --no-ext-diff --no-color --binary $(git merge-base <base> HEAD)..HEAD`).
