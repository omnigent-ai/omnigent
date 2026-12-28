# Runtime data directory layout

Omnigent resolves its per-user directories in `omnigent/state_layout.py`. There
are two layouts.

**XDG layout**, for installs that start without `~/.omnigent` on Linux and macOS:

| Category | Directory | Holds |
|----------|-----------|-------|
| Config | `$XDG_CONFIG_HOME/omnigent` (`~/.config/omnigent`) | `config.yaml`, `secrets.json` and other files next to `config.yaml` |
| Data | `$XDG_DATA_HOME/omnigent` (`~/.local/share/omnigent`) | Everything below that is not listed in another row |
| State | `$XDG_STATE_HOME/omnigent` (`~/.local/state/omnigent`) | `logs/`, `crashes/`, `debug/`, `profiles/`, `telemetry.json`, REPL input history |
| Cache | `$XDG_CACHE_HOME/omnigent` (`~/.cache/omnigent`) | `.update_check.json`, `model-catalogs/`, `codex-model-probe/` |

Pidfiles and the daemon registry stay with the data because `$XDG_RUNTIME_DIR` is
not available everywhere. Downloaded dictation models do too: the server does not
download them again by itself.

**Single tree**, where everything is in `~/.omnigent`. It is used when that
directory (or a pre-rename `~/.omnigents` or `~/.omniagents`) already exists, when
`OMNIGENT_DATA_DIR` points at `~/.omnigent`, and always on Windows. Existing installs are not migrated.

If `$XDG_DATA_HOME/omnigent` or `$XDG_CONFIG_HOME/omnigent/config.yaml` exists, the
XDG layout stays in use even if `~/.omnigent` appears later. The data directory does
not count when `OMNIGENT_DATA_DIR` points at it. Project config is
written to `<cwd>/.omnigent`, so working in the home directory can create it.

Two variables override either layout:

- `OMNIGENT_DATA_DIR` puts data, state and cache in one directory, with cache files
  under `cache/`. It does not move config. Tests and sandboxed runs use it so they
  never touch your real files, and it is the knob for giving a worktree its own
  runtime DB.
- `OMNIGENT_CONFIG_HOME` moves the config directory.

The server resolves its operator-editable files via `resolve_data_dir()` in
`omnigent/server/admin_list.py`. It honors `OMNIGENT_ADMIN_CREDENTIALS_PATH` (its
parent directory anchors the data dir on a mounted volume), otherwise it uses the
default data directory and ignores `OMNIGENT_DATA_DIR`.

### Moving an existing install to the XDG layout

1. Stop Omnigent: `omnigent stop`, and quit the desktop app.
2. Move `config.yaml` and `secrets.json` to `~/.config/omnigent/`, and the state and
   cache entries from the table to their directories.
3. Move the rest of `~/.omnigent` to `~/.local/share/omnigent/`.
4. Remove the empty `~/.omnigent`.

The sections below write paths relative to these directories. The path examples
with `~/.omnigent` elsewhere in the docs are for the single tree.

## Top-level files

| Path | Purpose | Defined in |
|------|---------|------------|
| `config.yaml` | User-level config: harness auth references, settings. Overridable with `OMNIGENT_CONFIG_HOME`. | `omnigent/config.py` |
| `chat.db` (+ `-shm`, `-wal`) | Main SQLite runtime DB — conversations, sessions, messages. Machine-global unless a project-local `.omnigent/` is used. | `omnigent/cli.py`, `omnigent/host/local_server.py` |
| `auth_tokens.json` / `auth_tokens.lock` | Per-server OIDC/session tokens keyed by server URL, written with user-only permissions, plus its lock file (`.json` is replaced by `.lock`, so it is `auth_tokens.lock`, not `auth_tokens.json.lock`). | `omnigent/cli_auth.py` |
| `local_server.pid` / `local_server.sig` | Recorded pid/port and signature of the running local server. | `omnigent/host/local_server.py` |
| `host.pid` | Recorded pid of the local host process. | `omnigent/cli.py` |
| `telemetry.json` | Telemetry state, including the persistent `installation_id`. | `omnigent/telemetry/installation_id.py` |
| `.update_check.json` | Cached result of the (potentially slow) update check. | `omnigent/update_check.py` |
| `install_ledger.json` | Record of what the installer wrote, used by uninstall/purge. | `omnigent/install_ledger.py` |
| `admins`, `allowed_domains` | OSS server operator state: admin list and OIDC allowed-domains, co-located so operator-editable files live together. Operator-managed input files — the cited modules read them. A listed identity is promoted to the database admin flag on login (OIDC, accounts) or on first page load (header auth); removing it from `admins` does not revoke that flag, which must be cleared separately. | Read by `omnigent/server/admin_list.py`, `omnigent/server/oidc_access.py` |
| `sharing_mode`, `public_sharing`, `default_public_sessions` | Server-side sharing settings, written from Settings > Sharing. Each overrides its boot default: `OMNIGENT_SHARING_MODE`, `OMNIGENT_PUBLIC_SHARING` and `OMNIGENT_DEFAULT_PUBLIC_SESSIONS` (`off` / `sandbox` / `all`, which new sessions start with public read access). | `omnigent/server/sharing_settings.py` |

## Directories

| Directory | Purpose | Defined in |
|-----------|---------|------------|
| `logs/` | Process logs split by role: `cli/`, `host/`, `runner/`, `server/`. | `logs_root()` / `process_log_dir()` in `omnigent/process_logging.py` |
| `artifacts/` | Stored artifacts, one directory per artifact ID; paired with `chat.db`. | `omnigent/chat.py`, `omnigent/host/local_server.py` |
| `attachments/` | Native harness attachment copies, grouped by an opaque session cache key. The original uploads remain in the server's configured artifact store. | `attachment_cache_dir()` in `omnigent/inner/native_attachments.py` |
| `omnigent-terminal-files/` | Files sent to an unsandboxed terminal from another computer, when the `terminal_file_upload` flag is on: `<terminal instance>/<random drop id>/<filename>`, owner-only (dirs `0700`, files `0600`). A sandboxed terminal's files go under its own private directory instead. Removed when the terminal closes or exits, and by an hourly sweep once a terminal is gone or 24 hours after its last file. | `omnigent/terminals/file_staging.py` |
| `runners/` | Runner identity: `runner_id` (stable per-machine id), created by `identity.py`. Also holds per-runner workspace subdirs — `runner_<id>/` and, for token-bound remote `run --server` runners, `runner_token_<hash>/` — each with a `pending-tokens/` dir; those are created by the host/runner launch path, not `identity.py`. | `omnigent/runner/identity.py` (`runner_id`) |
| `daemons/` | Daemon lifecycle registry, one JSON record per target. | `daemon_registry_dir()` in `omnigent/host/daemon_lifecycle.py` |
| `session-env/` | Transient owner-only files carrying the variables a launching CLI forwarded with `OMNIGENT_SESSION_ENV_PASSTHROUGH`. Each is keyed by the session and a per-launch handoff ID; only the launch request carrying that ID consumes it. A file older than five minutes is never consumed and is deleted by the next launch that sweeps the directory, not on a timer. Not used on Windows. | `omnigent/host/session_env.py` |
| `crashes/` | Crash reports, `crash-<timestamp>.md`. | `omnigent/crash_handler.py` |
| `cache/` | Derived caches: `model-catalogs/` (per-harness model lists) and `codex-model-probe/`. | `omnigent/models/model_catalog_store.py`, `omnigent/harnesses/codex_native/app_server.py` |
| `models/` | Downloaded models, e.g. `dictation/asr` and `dictation/punct`. | `omnigent/server/dictation.py` |
| `agents/` | User-level agent directory (`_global_agents_dir()`). | `omnigent/cli.py` |
| `profiles/` | cProfile output when CLI profiling is enabled. | `omnigent/cli.py` |
| `debug/` | Per-session JSONL event tapes, `events-<session_id>.jsonl`. | `omnigent/repl/_event_tape.py` |

### Agent cache staging and recovery

The server CLI places the extracted agent cache at `<artifact_dir>/.cache/`;
`AgentCache` can also be constructed with another cache root. Each published
bundle lives at `<cache_root>/<agent_id>/`. The reserved `.staging/` directory
holds private `bundle-*` extractions and `backup-*/previous` directories used
while replacing a bundle. These stay on the cache filesystem for `rename()`.

Normal operations remove their scratch directories. If replacement and rollback
both fail, the exception names the retained backup and the memory cache is
invalidated so a later load can retry from the ArtifactStore. Cleanup errors
emit a warning with the directory path instead of hiding the failure or
changing the outcome of publication. A process crash can also leave scratch
files without a warning.

Retained backups and crash remnants are **not automatically reaped**. Monitor
`.staging` disk usage, especially after storage or permission failures. To
clean it up:

1. Stop every process using that cache root, including any other server sharing
   the volume. Age alone does not establish that a staging directory is unused.
2. Inspect the named backups and keep anything needed for recovery. Confirm the
   required agent bundles are available in the configured ArtifactStore.
3. Remove only the reviewed `bundle-*` and `backup-*` entries in `.staging`,
   repair disk-space or permission problems, and restart the server. Future
   cache misses re-extract bundles from the ArtifactStore.

### Attached files

Claude Code and Codex accept ZIP archives, Office documents (`.docx`, `.xlsx`,
`.pptx`), and SQLite files (`.db`, `.sqlite`, `.sqlite3`). The composer shows
ordinary file cards with an icon, filename, type, and size; images keep their
thumbnail and preview. There is no attachment storage selector or workspace
badge.

The server keeps the original upload in its configured artifact store and a
session-owned file record referenced by `file_id`. The runner materializes
files needed by native harnesses under
`attachments/<session-key>/<filename>` in the data directory. This path is on the execution host, which may differ from the server or browser's
machine. The harness receives an absolute path. Attaching a file adds no file,
directory, or symlink to the working checkout, and archives are not extracted.

The cache key derives from the session's native bridge path. Claude Code and
Codex can recreate copies from the artifact store when rebuilding session
history. Native session cleanup removes the corresponding cache; the cache
is not the durable copy of an upload. Other native harnesses use the same
cache for their existing supported attachment types. Claude Code sessions get a
`Read` allow rule for their own cache directory, so reading an attachment does
not ask for approval; Claude deny and ask rules still apply.

Custom sandbox and provider configurations must allow the runner to write
this cache and the harness's file-reading tools to read the emitted absolute
path. Permission to read the working directory, or an older bridge-local
`uploads/` directory, does not grant access to `attachments/`. If the harness
uses a separate filesystem namespace, expose the session cache at the same
absolute path. Scope any added access to the required cache, rather than the
whole data directory, which also contains credentials. Runtime capability
checks require an updated host/runner; they do not change sandbox access.

See [attachment admission controls](POLICIES.md#attachment-admission-controls)
for filename-based limits and their scope.

### Native harness state

Native TUI harnesses keep resumable session state in these roots:
`claude-native/`, `opencode-native/`, `codex-native/`, `pi-native/` and
`antigravity-native/`. All of them follow `OMNIGENT_DATA_DIR`; the bridge roots
resolve it once, at import time.

Each Codex-native session directory also contains a private `codex-home/` with
its `sessions/` and `archived_sessions/` rollout JSONL. Local session import
reads those transcript trees plus the matching home's `session_index.jsonl` and
`state_*.sqlite` for thread metadata; it does not scan the surrounding data
directory or read Codex credential files.

Within each, session state lives in a subdirectory named by a digest of the
conversation id (a leading `conv_` is normalized before hashing, and a legacy
prefixed digest is used when one is already present), holding e.g.
`launch.json` — how that native session was launched, so it can be resumed. See
`omnigent/harnesses/claude_native/state.py` and
`omnigent/harnesses/codex_native/state.py`.

`codex-native/` additionally holds `process-registry.json` (+ `.lock`) and
`process-owners/`, tracking spawned CLI processes
(`omnigent/harnesses/codex_native/process_registry.py`).
`opencode-native-processes/` holds the same files for runner-owned
`opencode serve` processes, so host maintenance can stop servers left by a
killed runner (`omnigent/harnesses/opencode_native/process_registry.py`). It
sits outside `opencode-native/` because bridge-directory pruning must never
remove a live owner lock.

Not every native harness lives here: `qwen-native`, `hermes-native`, and
`cursor-native` root their per-session bridge dirs in the system temp
directory (`$TMPDIR/omnigent-<uid>/<harness>-native/`), so they are outside the
data dir. See e.g. `omnigent/harnesses/qwen_native/bridge.py`.

## Notes

- The canonical source of truth is the code, not this document. Start at
  `data_dir()` in `omnigent/process_logging.py` and `bridge_root()` in
  `omnigent/harnesses/codex_native/bridge.py`, then follow their callers; each
  subsystem documents its own path in a docstring.
- An existing `~/.omnigent` may also contain files this document doesn't list:
  backups you created by hand (e.g. `chat.db.bak*`, `chat1.db`) and leftovers
  from older versions (e.g. `server.yaml`, `node-ca-bundle.pem`) that the
  current code no longer writes.
- To remove this state, `omnigent uninstall --purge` handles the tree; see
  `docs/UNINSTALL_DESIGN.md`.
