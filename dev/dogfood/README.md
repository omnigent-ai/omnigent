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
| `setup [--replace-existing]` | Clone, build the latest commit, then start the host and UI. |
| `login` | Sign the release's omnigent in to the server. Interactive, so run it yourself. |
| `update [--force]` | Move to the latest commit (detached; returns at once). `--force` re-activates the latest release even if it is current. |
| `rollback` | Go back to the previous release (detached). |
| `status [--fetch]` | Releases, service states, last update; `--fetch` adds commits behind. |
| `logs [-n N]` | Tail the latest setup, update or rollback log. |
| `settings` | List the settings below with their current values. |
| `uninstall [--purge]` | Remove the dogfood services and restore your own host service. |

`update` and `rollback` start themselves in a transient `systemd-run --user` unit
(macOS: a new session). That way restarting the host can't stop them, or the
terminal you ran them from if that terminal belongs to the host. They inherit only
an allowlist of variables (paths, locale, proxies, CA bundles, package indexes,
`OMNIGENT_DOGFOOD_*` and the Databricks profile name), never tokens. Credentials
must come from files the host already reads, such as your Databricks CLI profile or
`~/.omnigent`. Add other names with `OMNIGENT_DOGFOOD_PASS_ENV`. Each update:

1. Fetches, and stops if the commit is already current.
2. Builds `releases/<sha>`: `uv sync`, then `pnpm install` and `vite build` for the UI.
   It checks that the new venv imports the host entry point. A failed build leaves
   the running release alone.
3. Waits up to `OMNIGENT_DOGFOOD_DRAIN_TIMEOUT` for running turns to finish.
4. Points `current` at the new release and `previous` at the old one, runs
   `omnigent host enable` from it and restarts the UI.
5. Waits for a new host process that the server reports online. If none appears,
   or any step after switching `current` fails, it puts `current` and `previous`
   back and restarts the old release.
6. Deletes releases beyond `OMNIGENT_DOGFOOD_KEEP`, never `current` or `previous`.

## Restarts and running sessions

A host restart ends its runners and their terminals. With
`OMNIGENT_DOGFOOD_RESUME=1`, setup and update set
`host.recover_interrupted_sessions: true` in `~/.omnigent/config.yaml`. Turns that
were cut off are then resumed after the restart, on servers that allow recovery
(the stock `omnigent server` does). Idle sessions start a new runner on their
next message. `status` lists the sessions the last update interrupted and their
state afterwards. The setting also applies to any other host you run, so setup
records its previous value and `uninstall` puts it back.

`state.json` records the host unit dogfood wrote (path and hash), so setup can tell
it from one you wrote yourself even when it runs through a wrapper. A backup in
`backup/` is never overwritten.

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
