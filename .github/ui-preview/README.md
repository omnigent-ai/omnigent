# UI Preview

Deploy a live, per-PR preview of the Omnigent web UI as a
[Databricks App](https://docs.databricks.com/aws/en/dev-tools/databricks-apps/)
when a PR changes the frontend (`web/`).

## How it works

1. A maintainer requests a preview by adding the `ui-preview` label to a PR.
   Applying the label requires Triage access or higher.
2. For a labelled, non-draft PR, [UI Preview Build](../workflows/ui-preview-build.yml)
   runs the security gate, builds the SPA and wheels at the PR head SHA, and
   uploads an app artifact.
3. [UI Preview](../workflows/ui-preview.yml) deploys that build to an ephemeral
   Databricks App (`omnigent-ui-preview-pr-<N>`) and updates the PR comment
   with its URL. Each push starts a new build.
4. Closing the PR deletes the app even if the label has been removed.

## Provisioning retries

Initial compute provisioning gets up to three attempts, each polling for about
10 minutes. The logs include the compute state and Databricks' status message.
If compute stays `STARTING` or enters `ERROR` / `STOPPED`, the workflow can
delete the undeployed app and recreate it with the **same name**. It confirms
deletion first, then backs off for 15 seconds before the second attempt and
30 seconds before the third. An undeployed app left by an earlier failed run
can also be recovered this way.

Recreation is restricted to the same app ID, deployment principal, and preview
description, with no deployments, source path, resources, or pending updates.
Existing deployed previews are reused, never deleted by provisioning retries.
API/authentication errors, identity changes, and unconfirmed deletions fail the
step instead of triggering recreation. The final failed app is left for
inspection; closing the PR still cleans it up.

To verify the retry behavior without touching Databricks, run
`uv run --no-sync python -m pytest tests/test_ui_preview_workflow.py`.
These tests execute the workflow's shell with a fake CLI and no real sleeps.
After a live deployment, check the `Create or update app` log for the attempt
number and confirm the preview URL posted on the PR opens successfully.

## Fork PR safety

PR code runs under `pull_request` with a read-only token, no repository secrets
and uv and pnpm caching disabled. GitHub scopes any cache writes from that run
to the PR. The `pull_request_target` jobs only post status and clean up closed PRs.

After a successful build, the default branch's `workflow_run` handler looks up
the open, labelled PR by source repository, branch and head SHA. Outside
contributors' forks require approval in the `ui-preview-fork` environment for
each deployment. Same-repository PRs and forks authored by owners, members or
collaborators skip this approval.

Before downloading the artifact, the deploy job checks that the PR is still
eligible and the commit is current. It takes the artifact from that run and
attempt only. The deploy runner never checks out or executes PR code.

## What it is

Unlike Omnigent's production Databricks deploy (`deploy/databricks/`, backed by
Lakebase Postgres + UC Volumes), the preview is intentionally ephemeral and
self-contained: a **SQLite** database + local-disk artifact store, thrown away
on teardown.

There is **no LLM or runner baked into the preview** -- Omnigent runs agent
turns on a runner the user connects from their own machine or sandbox
(`omnigent host --server <preview-url>`), where the model credentials live. So
the preview is for reviewing the UI's look-and-feel and navigation; to drive a
real session, connect your own host to the preview URL.

## Access

Preview apps are only accessible to maintainers with Databricks workspace
access (the Apps proxy injects `X-Forwarded-Email`, so the app runs in header
auth mode).

## Setup (one-time, by a maintainer)

Add these repo secrets:

- `DATABRICKS_HOST`
- `DATABRICKS_CLIENT_ID`
- `DATABRICKS_CLIENT_SECRET`

Create a `ui-preview` label. If the workspace IP-allowlists, register a
static-IP runner and point the `deploy`/`cleanup` jobs at it.

Create a protected Environment named `ui-preview-fork` (Settings ->
Environments) with **Required reviewers** set to the maintainer team. This is
what enforces per-commit re-approval for fork PR deploys; without it the
`environment:` reference on the `deploy` job is a no-op and fork deploys run
unattended. (Required reviewers must be users or teams — a GitHub App / bot
identity can't be a reviewer, which is intentional here: fork code must be
approved by a human, not auto-approved by the bot.)
