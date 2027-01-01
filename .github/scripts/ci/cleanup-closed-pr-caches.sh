#!/usr/bin/env bash
# Delete Actions caches whose pull request is closed or merged.
set -euo pipefail

declare -A pr_state=()

lookup_pr_state() {
  local pr_number="$1"
  local err state
  err="$(mktemp)"
  if state="$(gh pr view "$pr_number" --json state --jq .state 2>"$err")"; then
    rm -f "$err"
    printf '%s\n' "$state"
    return 0
  fi
  if grep -qiE 'not found|HTTP 404|Could not resolve to a PullRequest' "$err"; then
    rm -f "$err"
    printf 'CLOSED\n'
    return 0
  fi
  echo "::warning::skipping PR ${pr_number}: $(tr '\n' ' ' < "$err")" >&2
  rm -f "$err"
  printf 'UNKNOWN\n'
}

while IFS=$'\t' read -r cache_id ref; do
  [[ "$ref" =~ ^refs/pull/([0-9]+)/merge$ ]] || continue
  pr_number="${BASH_REMATCH[1]}"
  if [ -z "${pr_state[$pr_number]+x}" ]; then
    pr_state[$pr_number]="$(lookup_pr_state "$pr_number")"
  fi
  case "${pr_state[$pr_number]}" in
    CLOSED | MERGED) ;;
    *) continue ;;
  esac
  if ! gh cache delete "$cache_id"; then
    echo "::warning::failed to delete cache ${cache_id}" >&2
  fi
done < <(
  gh cache list --limit 5000 --sort last_accessed_at --order asc --json id,ref \
    --jq '.[] | select(.ref | startswith("refs/pull/")) | [.id, .ref] | @tsv'
)
