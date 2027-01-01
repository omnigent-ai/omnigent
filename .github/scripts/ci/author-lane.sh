#!/usr/bin/env bash
# Emits `lane=<group>` on $GITHUB_OUTPUT when the author of this pull request run
# already has LIMIT older runs of this workflow unfinished, otherwise an empty lane.
# Test jobs put the lane in their concurrency group, so an author's further runs
# take turns in LIMIT lanes and leave runners for everyone else.
#
# Env in: ACTOR, EVENT_NAME, GH_TOKEN, REPO, RUN_ID, WORKFLOW (file name).

set -euo pipefail

LIMIT=5
lane=""
if [[ "$EVENT_NAME" == "pull_request" ]]; then
  # Without a count, run unlimited rather than block the pull request.
  older=$(gh api -X GET "repos/$REPO/actions/workflows/$WORKFLOW/runs" \
    -f actor="$ACTOR" -f event=pull_request -F per_page=100 \
    --jq "[.workflow_runs[] | select(.status != \"completed\" and .id < $RUN_ID)] | length") || older=0
  if ((older >= LIMIT)); then
    lane="$WORKFLOW-$ACTOR-$((older % LIMIT))"
  fi
  echo "$ACTOR has $older older unfinished runs of $WORKFLOW; lane: ${lane:-none}"
fi
echo "lane=$lane" >> "$GITHUB_OUTPUT"
