#!/usr/bin/env bash
# Verify that a pull request description contains a valid, current OAN review receipt.
# Needs no secrets and no AI. Safe to run on fork pull requests.
#
# Usage:
#   verify-receipt.sh [--base <ref>] [--head <sha>] [--body-file <path>] [--version-file <path>]
#
# PR body lookup order:
#   1. --body-file <path>
#   2. $GITHUB_EVENT_PATH (reads .pull_request.body JSON field via python3 or jq)
#   3. $PR_BODY environment variable
#
# Exact diff hash definition (identical on macOS, Linux, and CI):
#   BASE="$(git merge-base <base-ref> <head-sha>)"
#   LC_ALL=C git diff --no-ext-diff --no-color --binary "$BASE..$HEAD" | sha256sum (or shasum -a 256)

set -euo pipefail

BASE_REF="${BASE_REF:-}"
HEAD_SHA="${HEAD_SHA:-}"
BODY_FILE=""
VERSION_FILE=".agents/code-review-agent/VERSION"

while [ "$#" -gt 0 ]; do
  case "$1" in
    --base) BASE_REF="${2:-}"; shift 2 ;;
    --head) HEAD_SHA="${2:-}"; shift 2 ;;
    --body-file) BODY_FILE="${2:-}"; shift 2 ;;
    --version-file) VERSION_FILE="${2:-}"; shift 2 ;;
    -h|--help)
      sed -n '2,16p' "$0"
      exit 0
      ;;
    *)
      echo "ERROR: Unknown argument: $1" >&2
      exit 2
      ;;
  esac
done

# Resolve HEAD SHA
if [ -z "$HEAD_SHA" ]; then
  HEAD_SHA="$(git rev-parse HEAD)"
fi

# Resolve BASE ref (GitHub Actions base ref if present, else origin/develop, origin/main, HEAD~1)
if [ -z "$BASE_REF" ]; then
  if [ -n "${GITHUB_BASE_REF:-}" ]; then
    if git rev-parse --verify "origin/${GITHUB_BASE_REF}" >/dev/null 2>&1; then
      BASE_REF="origin/${GITHUB_BASE_REF}"
    else
      BASE_REF="${GITHUB_BASE_REF}"
    fi
  elif git rev-parse --verify "origin/develop" >/dev/null 2>&1; then
    BASE_REF="origin/develop"
  elif git rev-parse --verify "origin/main" >/dev/null 2>&1; then
    BASE_REF="origin/main"
  else
    echo "ERROR: Could not determine base ref. Pass --base <ref>." >&2
    exit 2
  fi
fi

# Resolve PR body text
BODY_TEXT=""
if [ -n "$BODY_FILE" ]; then
  if [ ! -f "$BODY_FILE" ]; then
    echo "ERROR: Body file not found: $BODY_FILE" >&2
    exit 2
  fi
  BODY_TEXT="$(cat "$BODY_FILE")"
elif [ -n "${GITHUB_EVENT_PATH:-}" ] && [ -f "$GITHUB_EVENT_PATH" ]; then
  if command -v python3 >/dev/null 2>&1; then
    BODY_TEXT="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print((d.get("pull_request") or {}).get("body") or "")' "$GITHUB_EVENT_PATH")"
  elif command -v jq >/dev/null 2>&1; then
    BODY_TEXT="$(jq -r '.pull_request.body // ""' "$GITHUB_EVENT_PATH")"
  else
    echo "ERROR: Need python3 or jq to read GITHUB_EVENT_PATH." >&2
    exit 2
  fi
elif [ -n "${PR_BODY:-}" ]; then
  BODY_TEXT="$PR_BODY"
else
  echo "ERROR: Provide --body-file <path>, GITHUB_EVENT_PATH, or PR_BODY." >&2
  exit 2
fi

# Compute deterministic merge-base and diff SHA-256
MERGE_BASE="$(git merge-base "$BASE_REF" "$HEAD_SHA")"
sha256_stdin() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 | awk '{print $1}'
  else
    echo "ERROR: Need sha256sum or shasum." >&2
    exit 2
  fi
}
EXPECTED_DIFF_HASH="$(LC_ALL=C git diff --no-ext-diff --no-color --binary "${MERGE_BASE}..${HEAD_SHA}" | sha256_stdin)"

# Expected rules version from repo VERSION file
EXPECTED_RULES=""
if [ -f "$VERSION_FILE" ]; then
  EXPECTED_RULES="$(head -n 1 "$VERSION_FILE" | tr -d '[:space:]')"
else
  echo "ERROR: Missing rules version file: $VERSION_FILE" >&2
  exit 2
fi

# Extract <!-- oan-review-receipt v1 ... --> block
RECEIPT_BLOCK="$(printf '%s\n' "$BODY_TEXT" | awk '/<!-- oan-review-receipt v1/{flag=1; next} /-->/{if(flag){flag=0; exit}} flag')"

if [ -z "$RECEIPT_BLOCK" ]; then
  cat >&2 <<EOF
FAIL: Missing OAN review receipt in PR description.
Expected a <!-- oan-review-receipt v1 ... --> block covering:
  rules:       $EXPECTED_RULES
  head:        $HEAD_SHA
  diff-sha256: $EXPECTED_DIFF_HASH

Run the OAN code review agent locally with your AI tool (Claude Code, Gemini,
Codex, Copilot, or other) against REVIEW.md, then paste the printed receipt block
into the PR description and re-push or re-run this check.
Note: a receipt proves a review was run for this exact diff, not that all findings were correct.
EOF
  exit 1
fi

get_field() {
  printf '%s\n' "$RECEIPT_BLOCK" | sed -n "s/^[[:space:]]*$1:[[:space:]]*//p" | head -n 1 | tr -d '\r' | sed 's/[[:space:]]*$//'
}

GOT_RULES="$(get_field rules)"
GOT_HEAD="$(get_field head)"
GOT_HASH="$(get_field diff-sha256)"
GOT_CAT="$(get_field category)"
GOT_AGENT="$(get_field agent)"

FAIL=0
if [ "$GOT_RULES" != "$EXPECTED_RULES" ]; then
  echo "FAIL: Stale or mismatched rules version: got '${GOT_RULES:-<empty>}', expected '${EXPECTED_RULES}' (from ${VERSION_FILE})." >&2
  FAIL=1
fi
if [ "$GOT_HEAD" != "$HEAD_SHA" ]; then
  echo "FAIL: Stale or mismatched head SHA: got '${GOT_HEAD:-<empty>}', expected '${HEAD_SHA}'." >&2
  FAIL=1
fi
if [ "$GOT_HASH" != "$EXPECTED_DIFF_HASH" ]; then
  echo "FAIL: Stale or mismatched diff-sha256: got '${GOT_HASH:-<empty>}', expected '${EXPECTED_DIFF_HASH}'." >&2
  FAIL=1
fi
if [ -z "$GOT_CAT" ] || [ -z "$GOT_AGENT" ]; then
  echo "FAIL: Receipt missing required 'category' or 'agent' field." >&2
  FAIL=1
fi

if [ "$FAIL" -ne 0 ]; then
  cat >&2 <<EOF

Re-run the OAN code review agent on the current PR head ($HEAD_SHA) with rules $EXPECTED_RULES
and replace the receipt block in the PR description.
Expected values:
  rules:       $EXPECTED_RULES
  head:        $HEAD_SHA
  diff-sha256: $EXPECTED_DIFF_HASH
  merge-base:  $MERGE_BASE ($BASE_REF)
EOF
  exit 1
fi

echo "PASS: OAN review receipt matches current PR head, diff-sha256, and rules version."
echo "  category:    $GOT_CAT"
echo "  rules:       $GOT_RULES"
echo "  head:        $GOT_HEAD"
echo "  diff-sha256: $GOT_HASH"
echo "  agent:       $GOT_AGENT"
echo "  note: receipt confirms a review run was recorded for this exact diff, not that all findings were correct."
