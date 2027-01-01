#!/usr/bin/env bash
# Emits `lane=<group>` on $GITHUB_OUTPUT. Pull request runs one person triggers (whoever
# wrote the PR) beyond their first LIMIT unfinished ones share LIMIT lanes per test job.
#
# Env in: ACTOR, EVENT_NAME, GH_TOKEN, REPO, RUN_ID, WORKFLOW (file name).

set -euo pipefail

LIMIT=5
lane=""
if [[ "$EVENT_NAME" == "pull_request" ]]; then
  # Without a count, run unlimited rather than block the pull request.
  older=$(gh api -X GET --paginate "repos/$REPO/actions/workflows/$WORKFLOW/runs" \
    -f actor="$ACTOR" -f event=pull_request -F per_page=100 \
    -f created=">=$(date -u -d '24 hours ago' +%Y-%m-%dT%H:%M:%SZ)" \
    --jq ".workflow_runs[] | select(.status != \"completed\" and .id < $RUN_ID) | .id" | wc -l) || {
    echo "::warning::Could not count unfinished runs; running without a lane."
    older=0
  }
  if ((older >= LIMIT)); then
    lane="$WORKFLOW-$ACTOR-$((older % LIMIT))"
  fi
  echo "$ACTOR has $older older unfinished runs of $WORKFLOW; lane: ${lane:-none}"
fi
echo "lane=$lane" >> "$GITHUB_OUTPUT"
