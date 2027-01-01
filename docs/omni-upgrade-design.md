# Upgrade experience: `omni upgrade` + release-available notices

How Omnigent keeps a user's CLI — and the local processes it spawns — current
across PyPI releases. Three pieces ship together:

1. A **version-aware server signature** so a running local server is cycled
   onto new code automatically after any upgrade.
2. An **`omni upgrade`** command that upgrades the CLI and gracefully cycles
   the local server / daemon / runners.
3. A **"release available" notice** that fires only when a newer release is
   actually on PyPI, and points at `omni upgrade`.

## Background

- The CLI ships as `omnigent` / `omni` → `omnigent.cli:main()`; the installed
  version comes from `importlib.metadata.version("omnigent")`.
- Releases publish three lockstep packages (`omnigent`, `omnigent-client`,
  `omnigent-ui-sdk`) to PyPI via `.github/workflows/release-omnigent.yml`.
  **No GitHub Releases are cut**, so the source of truth for "latest version"
  is the PyPI JSON API: `https://pypi.org/pypi/omnigent/json` → `info.version`.
- The local server is a detached process on `:6767`, tracked by
  `~/.omnigent/local_server.pid` plus a config-signature sidecar
  (`local_server.sig`). `ensure_local_omnigent_server()` reuses a healthy
  server **iff its recorded signature matches**; otherwise it stops it and
  respawns. All durable state lives in sqlite (`~/.omnigent/chat.db`), not in
  process memory — which is what makes cycling a server safe.
- PR #172 removed an earlier startup check that nagged on *install age* (it
  fired even when you were already on the latest version) and did a synchronous
  `git fetch` on the hot path. The module (`omnigent/update_check.py`) stayed in
  the tree, dormant. This work rewires it correctly.

## Key constraint

You cannot hot-patch a running Python process. "Upgrade running
servers/daemons/runners gracefully" really means **cycle them**:

- **Server / daemon** — safe to stop and respawn; they rehydrate from sqlite.
- **Runners** — an in-flight runner *is* a running agent loop and cannot adopt
  new code mid-run. The honest options are **drain** (let it finish; new
  sessions get new code) or **stop** (lose in-flight work).

## 1. Version-aware server signature

`server_config_signature()` (`omnigent/host/local_server.py`) now folds the
installed package version into the signature alongside the resolved auth source:

```python
payload = json.dumps({"auth": resolve_auth_source(), "version": version}, sort_keys=True)
```

Effect: after *any* upgrade — `omni upgrade` **or** a manual `uv tool upgrade` —
the next CLI command sees the running server's recorded signature no longer
match and respawns it on the new code through the **existing** config-drift
respawn path. This is the keystone: "running servers get upgraded" works even
when the user never runs the dedicated command. (Running from a source tree with
no registered distribution contributes an empty version and is unaffected.)

## 2. `omni upgrade`

`omnigent/cli.py`, command `upgrade`. Flow:

1. Bail on a source checkout / editable install (`_find_repo_root()` /
   `is_editable`) → tell the user to `git pull`.
2. Read the install shape (`_read_installed_wheel_info`) and compare the
   installed version with the latest on the configured index
   (`fetch_latest_version`, PEP 440 compare).
   - Already current → report and exit 0.
   - `--check` → print the available delta and exit non-zero (scriptable).
3. **Drain and wait** (default): poll the local server's *connected* sessions
   until idle so an upgrade never yanks a running agent turn. `--force` stops
   immediately (SIGTERM→SIGKILL). `Ctrl-C` aborts the wait.
4. Stop the server + daemon (`_stop_local_server_and_daemon`) — *before*
   swapping code, so the live process never serves half-upgraded modules.
5. Run the installer-appropriate command (`_build_upgrade_suggestion` +
   `_run_upgrade_command`): `uv tool upgrade omnigent`, `pip install -U
   omnigent`, `pipx upgrade omnigent`, `--reinstall <vcs_url>`, etc.
6. **Restart what was stopped**: relaunch what step 4 actually terminated (the
   recorded server process and/or a daemon this user owns — stale or recycled
   records never count; the server's base path is carried over), through a
   fresh `sys.executable -m omnigent.cli start`
   (or `server --background` when no daemon was hosting; a supervised pair is
   relaunched first with `server --background --two-process`) so the new code
   is imported — this process still holds the old package. A foreground
   `omnigent host` comes back as a background daemon. The restart also runs
   after a failed or no-op install, so the machine keeps hosting on whatever
   install it has. `--no-restart` skips it; the signature change above still
   spawns a fresh new-code server on the next `omni` command, but nothing
   respawns the host daemon lazily.

Most of steps 2/5 reuse helpers that already existed in `update_check.py`.

## 3. "Release available" notice (the PR #172 redo)

`omnigent/update_check.py`, installed-wheel path; wired into `main()` behind
`_should_skip_update_check(argv)` and a `sys.stderr.isatty()` gate.

- **Only when newer**: compares installed vs. the cached latest version;
  notifies only when `latest > current`.
- **Configured-index aware**: `fetch_latest_version` queries the resolved
  index's Simple Repository API (PEP 691 JSON, PEP 503 HTML fallback), not
  PyPI's Warehouse-only JSON API. `_resolve_index_url()` checks
  `OMNIGENT_INDEX_URL` / `UV_INDEX_URL` / `PIP_INDEX_URL`, then the uv/pip
  **config files** (`uv.toml`'s `index-url` or default `[[index]]`; `pip.conf`'s
  `[global] index-url`), default `pypi.org/simple`. So it works on corporate
  mirrors / air-gapped networks even when the mirror lives in a config file
  (the common case), and matches what `omni upgrade` pulls.
- **Fire once per release**: the cache tracks `last_notified_version`; the
  notice shows once per new version, never on every invocation.
- **Never on the hot path**: the foreground only reads the cache (instant). The
  network lookup runs in a **detached** background process
  (`refresh_update_cache`, spawned via `python -c` so it can't recurse into the
  CLI) that refreshes the cache for next time.
- **Quiet + opt-out**: TTY-only, skipped for `--help` / `version` / internal TUI
  commands / `upgrade` itself, and silenced by `OMNIGENT_NO_UPDATE_CHECK`.
- Dev clones keep the existing git "commits behind origin/main" notice
  (pointing at `git pull`), unchanged.

The notice points at `omni upgrade`; it no longer runs an interactive upgrade
itself (that responsibility moved to the command).

## Decisions

- **Source of truth**: the configured package index's Simple Repository API
  (default `pypi.org/simple`; honors `OMNIGENT_INDEX_URL` / `UV_INDEX_URL` /
  `PIP_INDEX_URL` and the uv/pip config files). Picks the latest
  non-pre-release. No GitHub Releases are cut.
- **Drain posture**: drain-and-wait by default, `--force` to stop now.
- **Restart**: bring back exactly what the upgrade stopped (server and/or local
  host daemon) by default; `--no-restart` opts out. Lazy respawn alone covered
  the server but never the host daemon, so `omnigent start` users were left
  un-hosted after every upgrade.
- **Notice cadence**: once per new release.

## Not in scope (possible follow-ups)

- True rolling drain (new server on a new port, old one finishes) — unnecessary
  for a local single-user server.
- Pre-release / channel opt-in (the probe filters pre-releases today).
- Project-local `uv.toml` / `pyproject [tool.uv]` index URLs (only the user/
  system uv config and pip.conf are read — matching how `uv tool install`
  resolves a global tool; use `OMNIGENT_INDEX_URL` for anything else).
- A `/api/version` drift warning when attaching to a server you didn't spawn.
- A `config` toggle mirroring `OMNIGENT_NO_UPDATE_CHECK`.
