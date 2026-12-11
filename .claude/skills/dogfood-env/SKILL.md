---
name: dogfood-env
description: Set up and maintain a dogfooding environment that runs the user's Omnigent host and web UI from the latest main (dev/dogfood/dogfood.py, `just dogfood`). Load when the user asks to dogfood Omnigent, run their host or web UI "off main" or "off the latest main", update or roll back that environment, or check its status. Not for one-off local dev stacks (`just dev`) or for running only this checkout's UI (`just dev ui`).
---

# Dogfood environment

`dev/dogfood/dogfood.py` keeps a dedicated clone and per-commit builds under
`~/.omnigent/dogfood` (or `OMNIGENT_DOGFOOD_HOME`). The user's per-user host service
and a web UI service run from it. Read `dev/dogfood/README.md` for the layout,
commands and settings before you start.

## Rules

- Never point the host at the user's working checkout. The script builds its own releases.
- Never read, copy or print credential files. Signing in (`just dogfood login`, or
  `omnigent login`) is interactive. Ask the user to run it themselves, for
  example with `! just dogfood login`.
- Run `update` and `rollback` without `--foreground`. They detach into their own
  transient unit, so the host restart can't kill them or your terminal. Follow
  them with `just dogfood logs` and `just dogfood status`.
- Don't edit the host unit or plist by hand. The script installs it through
  `omnigent host enable`.

## Setup

1. Ask for the server URL, and set `OMNIGENT_DOGFOOD_SERVER`. Ask about anything else the user wants
   to change from the defaults (`just dogfood settings` lists them): a workspace pin
   (`OMNIGENT_DATABRICKS_ORG_PIN`), a Databricks profile for the UI, a package
   mirror (`OMNIGENT_DOGFOOD_UV_SYNC_ARGS` without `--frozen`, plus `UV_INDEX_URL`).
2. Run `just dogfood setup`. If it stops because a host service exists:
   - Show the user the existing unit path and the command it runs. Setup prints both.
   - **If that command runs through a wrapper** (setup names it), tell the user
     plainly that the dogfood host will run without the wrapper. Explain what that
     drops: whatever the wrapper does before it starts omnigent, such as its own
     omnigent build, its server default, sign-in and harness tool setup. Ask whether
     to go ahead. Set `OMNIGENT_DOGFOOD_WRAPPER_COMMAND` only if the user says the
     wrapper can run a given checkout's code.
   - Re-run with `--replace-existing` only after the user agrees. Setup backs up
     their unit, and `just dogfood uninstall` restores it.
3. If setup stops on `OMNIGENT_REQUIRE_WRAPPER`, whoever manages the machine runs
   omnigent through a wrapper. Show the user setup's explanation: a host run from
   source drops what the wrapper sets up. Then ask whether to run it anyway. Set
   `OMNIGENT_DOGFOOD_ALLOW_UNWRAPPED=1` and re-run setup only if the user says yes.
   Setup saves it, so updates keep it. The script then passes
   `OMNIGENT_WRAPPER_BYPASS=1` to its own omnigent commands only. Never export the
   bypass, unset `OMNIGENT_REQUIRE_WRAPPER` globally, or edit `/etc/environment`.
4. If the host can't reach the server because it isn't signed in, ask the user to run
   `! just dogfood login`, then re-run setup.
5. Report the release, the host state and the UI URL (`just dogfood status`).

## Update, rollback, status

- "Update" / "move to latest main": `just dogfood update`, then follow the log until
  it ends. Report the new release, whether the drain timed out, and the
  `last_update.sessions` summary: sessions it interrupted and their state after.
- An update that fails to build changes nothing. An update whose host doesn't
  come online rolls back by itself. Report either from the log.
- "Roll back": `just dogfood rollback`.
- "Remove it" / "go back to my old host": `just dogfood uninstall` (add `--purge` to
  delete the builds too).

## Keeping it current

Only on request: schedule `just dogfood update` (for example a daily user timer, or
the user's scheduled-task feature). Run it with the same environment setup used.
