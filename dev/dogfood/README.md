# Dogfood environment

Run your Omnigent host and the web UI from the latest `main`, and keep them current.

`dev/dogfood/dogfood.py` (also `just dogfood …`) uses only the Python standard library.
It keeps its own clone and builds under `~/.omnigent/dogfood`, so your working
checkout is never what the host runs, and moving the tracked branch never changes
code under a running host.

```
~/.omnigent/dogfood/
  repo/                 dedicated clone of OMNIGENT_DOGFOOD_REMOTE
  releases/<sha12>/     one worktree per commit, with its own .venv and web-dist/
  current -> releases/… what the host and UI services run
  previous -> releases/… the rollback target
  config.env            settings saved by setup; the environment overrides them
  state.json            current release, last update, sessions interrupted by it
  backup/               your own host service, restored by `uninstall`
  logs/                 one log per setup, update and rollback
  bin/dogfood.py        the copy detached updates run from
```

## Services

- **Host**: the stock per-user service from `omnigent host enable` (systemd
  `omnigent-host.service` or launchd `ai.omnigent.host`). It runs
  `~/.omnigent/dogfood/current/.venv/bin/python -m omnigent.host.service_entry`.
  There is one host service per user, so setup replaces your own host. It backs
  yours up first and asks before replacing it.
- **Web UI**: `omnigent-dogfood-ui.service` (launchd `ai.omnigent.dogfood-ui`)
  runs `vite preview` on the current release's production build. This is the same
  build and proxy `just dev ui --prod --server <url>` uses.

A host from a CLI wrapper runs the wrapper's own omnigent, so the dogfood host
runs without one. Set `OMNIGENT_DOGFOOD_WRAPPER_COMMAND` only for a wrapper that
can run a given checkout's code. Where an operator sets `OMNIGENT_REQUIRE_WRAPPER`,
setup stops and explains what a host run from source drops. Set
`OMNIGENT_DOGFOOD_ALLOW_UNWRAPPED=1` to go ahead anyway. The script then passes
`OMNIGENT_WRAPPER_BYPASS=1` to its own omnigent commands only; it never exports it.

## Commands

| Command | What it does |
|---|---|
| `setup [--replace-existing]` | Check, then (detached) clone, build the latest commit and start the host and UI. |
| `login` | Sign the release's omnigent in to the server. Interactive, so run it yourself. |
| `update [--force]` | Move to the latest commit (detached; returns at once). `--force` re-activates the latest release even if it is current. |
| `rollback` | Go back to the previous release (detached). |
| `status [--fetch]` | Releases, service states, last update; `--fetch` adds commits behind. |
| `logs [-n N]` | Tail the latest setup, update or rollback log. |
| `settings` | List the settings below with their current values. |
| `uninstall [--purge]` | Remove the dogfood services and restore your own host service (detached). With `--purge` its log goes next to the deleted home, at the path it prints. |

`setup`, `update`, `rollback` and `uninstall` start themselves in a transient
`systemd-run --user` unit (macOS: a new session) and return at once; add
`--foreground` to run one in place. That way stopping or restarting the host can't
kill them, or the agent and terminal that started them, and the starting agent's
turn can finish instead of holding up the drain. Setup checks its inputs before it
detaches, so refusals still show up where you ran it.

Setup passes `omnigent host enable` only the variables it can keep in the host
unit: the allowlist below, `DATABRICKS_*`, the `OMNIGENT_*` names the host's own
runner allowlist and identity use (plus `OMNIGENT_OTEL_*`), and the names listed in
`OMNIGENT_RUNNER_ENV_PASSTHROUGH`. Other `OMNIGENT_*` variables and provider keys
reach the host only if you name them in `OMNIGENT_DOGFOOD_PASS_ENV` when you run
setup. Variables whose names
aren't valid identifiers, such as exported shell functions, are skipped. Updates
and rollbacks don't rewrite the unit: its ExecStart goes through `current`, so they
only restart it and keep the environment setup installed. Run setup again to change
it. Updates and rollbacks inherit only an allowlist of variable names (paths,
locale, proxies, CA bundles, package indexes, `OMNIGENT_DOGFOOD_*` and the
Databricks profile name), never tokens. Add other names with
`OMNIGENT_DOGFOOD_PASS_ENV`. Logs are readable only by you, and `user:password@` in
URLs is hidden from them. Each update:

1. Fetches, and stops if the commit is already current.
2. Builds `releases/<sha>`: `uv sync`, then `pnpm install` and `vite build` for the UI.
   It checks that the new venv imports the host entry point. A failed build leaves
   the running release alone.
3. Waits up to `OMNIGENT_DOGFOOD_DRAIN_TIMEOUT` for running turns to finish.
4. Points `current` at the new release and `previous` at the old one, then
   restarts the host and the UI.
5. Waits for a new host process that the server reports online for
   `OMNIGENT_DOGFOOD_SERVER`; hosts for other servers don't count. If none
   appears, or any step after switching `current` fails (including file and
   process errors), it puts `current` and `previous` back and restarts the old
   release. If that restart fails too, `status` shows `rollback failed`: the host
   may be down.
6. Deletes releases beyond `OMNIGENT_DOGFOOD_KEEP`, never `current` or `previous`.

## Restarts and running sessions

A host restart ends its runners and their terminals. With
`OMNIGENT_DOGFOOD_RESUME=1`, setup and update set
`host.recover_interrupted_sessions: true` in `~/.omnigent/config.yaml`. Turns that
were cut off are then resumed after the restart, on servers that allow recovery
(the stock `omnigent server` does). Idle sessions start a new runner on their
next message. `status` lists the sessions the last update interrupted and their
state afterwards. The setting also applies to any other host you run, so setup
records its previous value and `uninstall` puts it back. If putting it back fails,
`uninstall` says so and keeps the recorded value for the next try.

`state.json` records the host unit dogfood wrote (path and hash), so setup can tell
it from one you wrote yourself even when it runs through a wrapper. Setup backs up
your own unit before replacing it. An older, different backup is archived next to
it, never overwritten. `uninstall` restores the current backup, then retires it,
so a later setup backs up whatever you have installed by then.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `OMNIGENT_DOGFOOD_SERVER` | (required) | Server URL, e.g. `https://omnigent.example.com`. |
| `OMNIGENT_DOGFOOD_HOME` | `~/.omnigent/dogfood` | State root. |
| `OMNIGENT_DOGFOOD_REMOTE` | `https://github.com/omnigent-ai/omnigent.git` | Git remote to clone. |
| `OMNIGENT_DOGFOOD_REF` | `main` | Branch to track. |
| `OMNIGENT_DOGFOOD_KEEP` | `2` | Releases kept on disk (at least 2). |
| `OMNIGENT_DOGFOOD_UI` | `1` | Build and serve the web UI. |
| `OMNIGENT_DOGFOOD_UI_HOST` / `_UI_PORT` | `127.0.0.1` / `6790` | Where the UI listens. |
| `OMNIGENT_DOGFOOD_DATABRICKS_PROFILE` | unset | Databricks CLI profile the UI proxy mints tokens from. |
| `OMNIGENT_DOGFOOD_WRAPPER_COMMAND` | unset | Wrapper that can run a given checkout's code. |
| `OMNIGENT_DOGFOOD_UV_SYNC_ARGS` | `--frozen --extra all` | `uv sync` arguments. With a package mirror, drop `--frozen` and set `UV_INDEX_URL`. |
| `OMNIGENT_DOGFOOD_DRAIN_TIMEOUT` | `900` | Seconds to wait for running turns before restarting. |
| `OMNIGENT_DOGFOOD_HEALTH_TIMEOUT` | `120` | Seconds for the new host to come online before rolling back. |
| `OMNIGENT_DOGFOOD_RESUME` | `1` | Opt the host into interrupted-turn recovery. |
| `OMNIGENT_DOGFOOD_PASS_ENV` | unset | Extra variable names (comma-separated) a detached update inherits. |
| `OMNIGENT_DOGFOOD_ALLOW_UNWRAPPED` | `0` | Run the host from source where `OMNIGENT_REQUIRE_WRAPPER` is set. |

`OMNIGENT_DATABRICKS_ORG_PIN` and other variables `omnigent host enable` already
persists are taken from the environment you run `setup` or `update` in.

On Linux, run `loginctl enable-linger` so the services keep running after you log out.
