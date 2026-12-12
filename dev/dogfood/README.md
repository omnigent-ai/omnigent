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
  state.json            current release, the host unit setup wrote, last update
  logs/                 one log per setup, update and rollback (readable only by you)
  bin/dogfood.py        the copy detached updates run from
```

## Services

- **Host**: the stock per-user service from `omnigent host enable` (systemd
  `omnigent-host.service` or launchd `ai.omnigent.host`). It runs
  `~/.omnigent/dogfood/current/.venv/bin/python -m omnigent.host.service_entry`.
- **Web UI**: `omnigent-dogfood-ui.service` (launchd `ai.omnigent.dogfood-ui`)
  runs `vite preview` on the current release's production build. This is the same
  build and proxy `just dev ui --prod --server <url>` uses.

There is one host service per user. Setup never replaces a host service or a
running host it didn't start: it stops and prints the manual steps (see
[Switching from your own host](#switching-from-your-own-host)). `state.json` records
the path and hash of the unit setup wrote. Only that exact unit counts as dogfood's: if
you edit it, setup refuses it like any other unit.
Update and rollback refuse to restart any other unit.

A host started by a CLI wrapper runs the wrapper's own omnigent, so the dogfood host
runs without one. Where an operator sets `OMNIGENT_REQUIRE_WRAPPER`, every command
stops and explains what a host run from source drops. Set
`OMNIGENT_DOGFOOD_ALLOW_UNWRAPPED=1` to go ahead anyway. The script then passes
`OMNIGENT_WRAPPER_BYPASS=1` to its own omnigent commands only; it never exports it
or writes it to the unit.

## Commands

| Command | What it does |
|---|---|
| `setup` | Clone, build the latest commit, then install and start the host and UI. Runs in the foreground. |
| `update [--force]` | Move to the latest commit (detached; returns at once). `--force` re-activates the latest release even if it is current. |
| `rollback` | Go back to the previous release (detached). |
| `status` | Releases, service states, last update and rollback. |
| `logs [-n N]` | Tail the latest setup, update or rollback log. |

Run setup from a terminal that isn't a session on the host it installs. When setup
runs again over its own host, it waits up to `OMNIGENT_DOGFOOD_DRAIN_TIMEOUT` for
running turns, including the one that started setup, then replaces the host. If
setup fails or you stop it (Ctrl-C) after switching `current`, it rolls back the
same way an update does.

Setup passes `omnigent host enable` the environment you ran it in. `host enable`
keeps the variables it allows in the host unit, as when you run it yourself. The
script drops `PYTHON*` variables such as `PYTHONPATH` and `PYTHONHOME` (except
`PYTHON_KEYRING_BACKEND`) from every command it runs, so another checkout can't
stand in for the release.
Updates and rollbacks don't rewrite the unit: its ExecStart goes through `current`,
so they only restart it, and the environment setup installed stays. Run setup again
to change it.

`update` and `rollback` start themselves in a transient `systemd-run --user` unit
(macOS: a new session). Restarting the host can't kill them, or an agent or
terminal on that host, and the agent's turn can end instead of holding up the
drain. They inherit only an allowlist of variable names (paths, locale, proxies, CA
bundles, package indexes, `OMNIGENT_DOGFOOD_*` and the Databricks profile name),
passed with `--setenv=NAME`, never tokens. Add other names with
`OMNIGENT_DOGFOOD_PASS_ENV`. Logs hide `user:password@` in URLs, in the script's own
messages and in the output of the commands it runs, which is written once each
command finishes. Each update:

1. Fetches, and stops if the commit is already current.
2. Builds `releases/<sha>`: `uv sync`, then `pnpm install` and `vite build` for the UI.
   It checks that the new venv imports the host entry point. A failed build leaves
   the running release alone.
3. Waits up to `OMNIGENT_DOGFOOD_DRAIN_TIMEOUT` for running turns to finish.
4. Points `current` at the new release and `previous` at the old one, then
   restarts the host and the UI.
5. Waits for a new host process that the server reports online for
   `OMNIGENT_DOGFOOD_SERVER`; hosts for other servers don't count. If none
   appears, or any step after switching `current` fails (file and process errors
   included), it puts `current` and `previous` back and restarts the old release.
   If that restart fails too, `status` shows `rollback failed`: the host may be down.
   Ctrl-C or stopping the update's unit (`systemctl --user stop`, or logging out
   without linger) mid-switch rolls back too, links and host, and `status` shows
   `interrupted; rolled back`.
6. Deletes releases beyond `OMNIGENT_DOGFOOD_KEEP`, never `current` or `previous`.
   It deletes only the `releases/<sha12>` directories it built, nothing else there.

## Restarts and running sessions

A host restart ends its runners and their terminals. Idle sessions start a new
runner on their next message. To have turns cut off by a restart resumed after it,
on servers that allow recovery (the stock `omnigent server` does), add this to the
`host:` section of your omnigent `config.yaml`. It applies to any host you run.

```yaml
host:
  recover_interrupted_sessions: true
```

## Manual steps

The commands below run the release's omnigent directly. Where
`OMNIGENT_REQUIRE_WRAPPER` is set and you opted in with
`OMNIGENT_DOGFOOD_ALLOW_UNWRAPPED=1`, the wrapper guard refuses them: prefix each
one-off command with `OMNIGENT_WRAPPER_BYPASS=1`, and don't export it.

### Signing in

If setup stops because the host can't sign in to your server, the release is
already built and `current` points at it. Sign in with it, then run setup again:

```
~/.omnigent/dogfood/current/.venv/bin/python -m omnigent login https://omnigent.example.com
```

### Switching from your own host

Setup refuses while a host service it didn't write exists. It prints that unit and
the command it runs. If a wrapper starts it, the dogfood host won't: it drops
whatever the wrapper sets up before omnigent starts. To switch:

1. Keep a copy of the unit setup printed, e.g.
   `cp ~/.config/systemd/user/omnigent-host.service ~/omnigent-host.service.mine`
   (macOS: `~/Library/LaunchAgents/ai.omnigent.host.plist`).
2. Remove it the way you installed it, e.g. `omnigent host disable`.
3. Run `just dogfood setup`.

If a host for the same server runs that isn't the dogfood service's own process (for
example `omnigent host` in a terminal, even while the dogfood unit is installed but
stopped), setup refuses too. Stop it once its sessions are idle, e.g.
`omnigent host stop --server <url>`, then run setup again.

### Removing it

1. `host disable` stops the host at once, so first wait until no session is
   running (`~/.omnigent/dogfood/current/.venv/bin/python -m omnigent host status
   --sessions --server <url>`, or the web UI). Then run
   `~/.omnigent/dogfood/current/.venv/bin/python -m omnigent host disable`.
2. Remove the UI service. On Linux:
   `systemctl --user disable --now omnigent-dogfood-ui.service`, then
   `rm ~/.config/systemd/user/omnigent-dogfood-ui.service` and
   `systemctl --user daemon-reload`. On macOS:
   `launchctl bootout gui/$(id -u)/ai.omnigent.dogfood-ui`, then
   `rm ~/Library/LaunchAgents/ai.omnigent.dogfood-ui.plist`.
3. If you added `recover_interrupted_sessions` to your omnigent `config.yaml`,
   remove it unless you want it for your own host.
4. Put your own host back, or run your usual `omnigent host enable`. On Linux,
   copy your saved unit back and run
   `systemctl --user daemon-reload && systemctl --user enable --now omnigent-host`.
   On macOS, copy your saved plist back to
   `~/Library/LaunchAgents/ai.omnigent.host.plist` and run
   `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/ai.omnigent.host.plist`.
5. Delete the builds: `rm -rf ~/.omnigent/dogfood`. Check the path first if you
   set `OMNIGENT_DOGFOOD_HOME`.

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
| `OMNIGENT_DOGFOOD_UV_SYNC_ARGS` | `--frozen --extra all` | `uv sync` arguments. With a package mirror, drop `--frozen` and set `UV_INDEX_URL`. |
| `OMNIGENT_DOGFOOD_DRAIN_TIMEOUT` | `900` | Seconds to wait for running turns before restarting. |
| `OMNIGENT_DOGFOOD_HEALTH_TIMEOUT` | `120` | Seconds for the new host to come online before rolling back. |
| `OMNIGENT_DOGFOOD_PASS_ENV` | unset | Extra variable names (comma-separated) a detached update inherits. |
| `OMNIGENT_DOGFOOD_ALLOW_UNWRAPPED` | `0` | Run the host from source where `OMNIGENT_REQUIRE_WRAPPER` is set. |

On Linux, run `loginctl enable-linger` so the services keep running after you log out.
