# Ignore — Frappe Backend Scope Exclusions

Read this file first. Excluded items are never read, flagged, counted, or mentioned.

## Paths — do not review

### Generated artifacts (skip formatting/style; still check regeneration & semantic contract diff)

- `openapi/openapi_v1.yaml` and `openapi/openapi_v1.public.yaml` (check regeneration and semantic contract changes when routes change; skip formatting/style inside generated YAML)
- `apisix/adc.yaml`, `apisix/k8s/templates/**` (generated; check regeneration and semantic route/tier changes when routes change; never ask to hand-edit)
- `**/generated/**`, `**/__generated__/**`, `**/*.min.*`, `**/*.map`

### Build, cache, vendored, and lock files

- `**/build/**`, `**/dist/**`, `**/__pycache__/**`, `**/.pytest_cache/**`, `**/.ruff_cache/**`
- `**/node_modules/**`, `**/vendor/**`, `**/htmlcov/**`, `**/coverage/**`
- `uv.lock`, `poetry.lock`, `package-lock.json`, `pnpm-lock.yaml`, `**/Chart.lock`
- `helm/*/charts/*.tgz`

### Non-source assets

- Binary files, images, fonts, audio, video, archives, IDE/OS metadata (`.DS_Store`, `.vscode/`, `.idea/`).

## Always in scope (never exclude)

- `*/patches.txt`, `*/patches/**`
- `*/doctype/*/*.json` (DocType schemas and DocPerm arrays)
- `*/hooks.py`, `*/permissions.py`
- `openapi/generate_openapi_spec.py`, `apisix/generate_apisix_config*.py`
- `Jenkinsfile`, `ci/**`, `.github/workflows/**`
- `*/tests/**` and `tests/**`

## Methods — do not use

- Do not report formatting/lint issues enforced by `ruff`, `prettier`, or `gitleaks`.
- Do not run code, tests, builds, or migrations.
- Do not infer author intent from git blame or commit history.
- If nothing reviewable is in scope, output: `"No reviewable content in scope."`
