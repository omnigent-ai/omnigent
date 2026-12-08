---
name: deploy-test-app
description: Deploy a worktree or branch of this repo to the project's personal test Databricks App `daniel-omni-test-app`, then verify it (status, /health, /v1/info flags, web assets, projects API). Use when a ticket needs its change live on the test app, to health-check the test app, or to redo its first-time setup. Every other app and every other app's Lakebase project, volume and bundle state is refused.
---

# Deploy to the test app

`deploy_test_app.py` (next to this file) does what the shared CI deploy
workflow does, but locally and for exactly one app:

1. Copy a clean tree: a worktree as it is on disk (tracked plus untracked,
   non-ignored files), or a committed ref through `git archive`.
2. Overlay `deploy/databricks/` from the committed `HEAD` of
   `~/omnigent-internal` (read with `git archive`; that checkout is never
   modified, and its local bundle cache is never copied).
3. Strip `*.whl` rules from the copy's `.gitignore` so the wheels sync.
4. `uv sync --extra databricks` with `OMNIGENT_SKIP_WEB_UI=true`.
5. `deploy.py` with this app's Lakebase branch and database, its volume,
   `--target prod --no-otel --allow-dirty`, `--features usage_page,workflows`
   and MEDIUM compute. `deploy.py` builds the web UI and wheels, binds the
   bundle, runs `bundle deploy` + `bundle run`, grants the app's service
   principal `USE` on the volume's parents and polls `/health`.
   It runs unmodified through `run_deploy.py`, which rewrites the app's
   generated `uv.lock` to PyPI file URLs (see Troubleshooting).
6. The `verify` checks below.

Each deploy stages into a fresh
`~/.cache/omnigent-test-app-deploys/daniel-omni-test-app/stage-<UTC time>/`
(the two newest are kept) and records what went live in `last-deploy.json`
in that directory. A full deploy takes 4–6 minutes, mostly the web UI build.

## Test-app host (check or restart)

A persistent host for the test app runs in tmux session `omni-test-app`
(`tmux attach -t omni-test-app`; detach with Ctrl-b d) and follows
`daniellok/kanban-team-ux` (details below).

On each merge, within about a minute it redeploys the app from the new tip,
waits for `verify` to pass, then restarts the host on that commit; a sync takes
about two minutes. If the deploy fails, the host stays on the last good commit
and the sync is retried after 15 minutes. A failed, rate-limited or hung fetch
is logged and retried on the next poll without touching the host.

Log: `~/.cache/omnigent-test-app-deploys/daniel-omni-test-app/watch/watch.log`
(one line per event, with UTC time and SHA). To check, stop or restart it:

```bash
python3 .claude/skills/deploy-test-app/deploy_test_app.py watch-status   # synced SHA, host online?
tail -n 20 ~/.cache/omnigent-test-app-deploys/daniel-omni-test-app/watch/watch.log
python3 .claude/skills/deploy-test-app/deploy_test_app.py watch-stop     # stops watcher + host
python3 .claude/skills/deploy-test-app/deploy_test_app.py watch-start    # run from any checkout
```

Restart = `watch-stop` then `watch-start`. A merged change to these scripts
needs no restart; the watcher reloads itself after syncing it.

Don't deploy by hand while it runs unless you mean to: its next sync puts the
app back on the branch tip.

## What it targets (pinned in the script)

| Thing | Value |
|---|---|
| App | `daniel-omni-test-app` (workspace ID `3272836215725701`) |
| CLI profile | `ai-oss-ecosystem-integration-testing`, always passed explicitly |
| Lakebase project | `projects/daniel-omni-test-app` |
| Lakebase branch / database | `.../branches/production`, `.../databases/databricks-postgres` |
| UC schema / volume | `omnigents.daniel_omni_test_app`, `omnigents.daniel_omni_test_app.artifacts` |
| Bundle state | `/Workspace/Users/<you>/.bundle/omnigents/daniel-omni-test-app` (direct engine, `state/resources.json`, written by CLI v1.30) |
| Features | `usage_page,workflows` (Projects and the ticket board are on by default) |

## Safety: why it can only hit this app

- The target is constants, not inputs. `--app-name`, `--profile`,
  `--lakebase-branch`, `--lakebase-database` and `--volume-name` exist only
  as assertions: any value other than the pinned one exits non-zero with
  `REFUSED:`, and the ticket-board, prod and repro apps' names and resources
  get a "belongs to another app" message.
- The exact `deploy.py` command line is re-checked before it runs.
- Before anything is built it checks that the app's URL carries the pinned
  workspace ID, that the app is wired only to its own Lakebase and volume,
  that the overlaid `databricks.yml` keys bundle state and the app name by
  `${var.app_name}`, and that existing bundle state tracks no other app.
- Ambient `DATABRICKS_*` credentials, `DATABRICKS_CONFIG_PROFILE` and
  `BUNDLE_VAR_*` are cleared. A lock file stops two local deploys at once.
- It never deletes cloud resources. `provision` looks before it creates.
- Never run `deploy.py` from `~/omnigent-internal` or with another app's
  values; use this script.

Guard tests: `python3 -m unittest discover -s .claude/skills/deploy-test-app`.

## Prerequisites

- `databricks auth login --profile ai-oss-ecosystem-integration-testing`
  has been done (OAuth U2M). If a token call fails, ask the owner to run it.
- `~/omnigent-internal` exists. Pass `--internal-repo` / `--internal-ref`
  to use another checkout or ref of the deploy scripts.
- `uv`, Node 22+, and `pnpm` (the script falls back to `corepack pnpm`).

## Redeploy (the common case)

From the worktree you want to deploy:

```bash
python3 .claude/skills/deploy-test-app/deploy_test_app.py deploy
```

Other sources:

```bash
# A specific worktree, as it is on disk (uncommitted edits included)
python3 .claude/skills/deploy-test-app/deploy_test_app.py deploy \
    --worktree ~/omnigent-worktrees/<ticket-worktree>

# A committed branch, tag or SHA from a repo
python3 .claude/skills/deploy-test-app/deploy_test_app.py deploy \
    --ref daniellok/kanban-team-ux --repo ~/omnigent-worktrees/kanban-team-ux

# Stage and check everything without deploying
python3 .claude/skills/deploy-test-app/deploy_test_app.py deploy --dry-run

# Redeploy the newest stage's wheels without rebuilding (about a minute);
# for retrying a failed app install, not for new code
python3 .claude/skills/deploy-test-app/deploy_test_app.py deploy --reuse-stage
```

Run it in the background and log to a file; it prints the full build.
`--features` replaces the feature list (keep `usage_page,workflows` unless the
ticket needs more). `--compute-size LARGE` resizes the app.
A redeploy restarts the app, which interrupts open sessions. Data in
Lakebase and the volume persists.

## Verify

`deploy` verifies automatically. To re-check any time:

```bash
python3 .claude/skills/deploy-test-app/deploy_test_app.py verify [--wait 180]
```

It prints PASS/FAIL per check and exits non-zero on any failure:
app `RUNNING`, compute `ACTIVE`, active deployment `SUCCEEDED` from this
app's bundle path, own resources attached, authenticated `GET /health`,
`GET /v1/info` with `features.workflows`, `features.usage_page`,
`features.project_kanban`, `workflows`, `session_journal`, `project_tickets`
and `project_ticket_stages` all true, `/` serving the SPA and its `/assets/`
files, and `GET /v1/projects`.

These are HTTP checks only. The project mandate's Evidence rule (which
overrides the repo's `CLAUDE.md` here) wants screenshots or a short demo of
each UX change recorded on the deployed test app, saved on its ticket.

The app URL is printed by `verify` and by
`databricks apps get daniel-omni-test-app --profile ai-oss-ecosystem-integration-testing`.

## Persistent host that tracks the integration branch

Runner-side changes (agent instructions, bundled skills, harness code) only
take effect on a host running that code. A watcher in tmux session
`omni-test-app` keeps one host for the test app on the latest commit of
`origin/daniellok/kanban-team-ux`, and redeploys the app to match:

```bash
# One-time: a dedicated, detached worktree with its own .venv
git -C ~/omnigent-worktrees/kanban-team-ux worktree add --detach \
    ~/omnigent-worktrees/kanban-team-ux-host origin/daniellok/kanban-team-ux
(cd ~/omnigent-worktrees/kanban-team-ux-host && OMNIGENT_SKIP_WEB_UI=true uv sync --extra all \
    && git checkout -- uv.lock)

python3 .claude/skills/deploy-test-app/deploy_test_app.py watch-start
python3 .claude/skills/deploy-test-app/deploy_test_app.py watch-status
python3 .claude/skills/deploy-test-app/deploy_test_app.py watch-stop
tmux attach -t omni-test-app        # watch it live; detach with Ctrl-b d
```

What the watcher does:

- Runs `OMNIGENT_WRAPPER_BYPASS=1 uv run --no-sync omni host --server <app URL>/`
  from `~/omnigent-worktrees/kanban-team-ux-host`, like the owner's other hosts:
  regular `~/.omnigent` state, so it signs in with the existing workspace
  grant and adds only a per-server auth entry. It never runs `omni login`, so
  the default server isn't changed; it logs an `ALERT` if the default server or
  another server's auth entry changes.
- Every 60 s fetches the branch. On a new commit it deploys the app from that
  commit (`deploy --ref`, under the deploy lock, including `verify`), then
  stops the host, checks the worktree out at the commit, runs `uv sync`, and
  starts the host. The host keeps running the old code until the new app
  build passes `verify`. A failed sync is logged and retried after 15 minutes.
- Restarts the host if it exits, with backoff up to 5 minutes.
- Logs each event with a UTC timestamp and SHA to
  `~/.cache/omnigent-test-app-deploys/daniel-omni-test-app/watch/watch.log`;
  each deploy's output goes to `watch/sync-logs/`.
- Runs from a copy of these scripts in `watch/bin`, so moving the worktree
  never changes its code mid-run. After a sync that changes these scripts, it
  checks that the new copy loads, stops the host and restarts itself on it.

Guards: the session must be `omni-test-app` (the owner's `omni`, `omni-app`
and `omni-app-2` are refused), the worktree must be the dedicated detached
one, the server is the app URL the pinned workspace reports, and the host's
environment drops `OMNIGENT_*` and `CLAUDE*` variables inherited from an
agent session; `watch-start` also runs it with the tmux server's environment. Never run `omni host enable` for it.

## First-time setup

The owner creates the app itself (Databricks UI, or
`databricks apps create daniel-omni-test-app`); agents don't create apps.
Then:

```bash
python3 .claude/skills/deploy-test-app/deploy_test_app.py provision
```

Idempotent, and it never deletes anything. It creates the Lakebase project
(which brings the `production` branch, `primary` endpoint and
`databricks_postgres` database), the schema and managed volume, attaches
both to the app with `apps create-update`, and runs the internal
`grant_sp_perms.py` for this app's service principal only. Then run
`deploy`. The first deploy binds the bundle to the existing app and creates
per-app bundle state. The database starts empty and the app's service
principal creates its tables on first boot.

## Recovery and troubleshooting

| Symptom | Fix |
|---|---|
| `REFUSED: ...` | Working as intended. Don't work around it; tell the Deploy Engineer. |
| App install fails: `Failed to download <pkg>`, 404 from the PyPI mirror | The lock pinned mirror URLs. When your uv config's default index is a mirror, `uv lock` uses it despite `deploy.py`'s `--index-url`, and the Apps runtime only gets mirror files the mirror already cached. `run_deploy.py` rewrites the lock to PyPI URLs (same paths and hashes); check the log says `pinned src/uv.lock file URLs to PyPI`. |
| App install fails: lockfile `needs to be updated, but --locked was provided` | The lock carries an option the runtime doesn't use, such as `exclude-newer` from `UV_EXCLUDE_NEWER`. The runtime uses no global `exclude-newer`; unset it and redeploy. |
| `cannot configure default credentials` in `deploy.py` | The script sets `DATABRICKS_CLI_PATH` because the SDK ignores a `databricks` wrapper under 1 MB on `PATH`. If it still fails, check `databricks auth token --profile ...`. |
| Token or auth errors | The owner runs `! databricks auth login --profile ai-oss-ecosystem-integration-testing`. |
| `another deploy of this app is running` | Wait, or confirm no deploy is running and delete `deploy.lock` in the cache dir. |
| Bundle "deployment lock" held | A previous deploy died mid-run, or one is running elsewhere. Don't force it; ask the Deploy Engineer. |
| Any app install or boot failure | `databricks apps logs daniel-omni-test-app --profile ai-oss-ecosystem-integration-testing --tail-lines 200`, then fix and `deploy --reuse-stage` if the wheels are fine. For `permission denied for schema public`, rerun `provision`. |
| Bad build is live | Redeploy a known-good ref with `--ref <sha>`. Check migrations first: an older build may not read a newer schema. |
| Plan shows a delete or replace of a `databricks_app` | Abort. It means state and app name disagree; the guards should prevent it. |

`last-deploy.json` in the cache dir names the commit, source, deploy-scripts
commit and deployment ID that went live.
