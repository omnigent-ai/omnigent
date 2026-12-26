# Code map

A quick guide to where things live in this repository, for people and agents
who need to find code without re-exploring the tree. It points to the docs
that own each topic rather than repeating them:

- [README.md](README.md): what Omnigent is, install and quick start.
- [AGENTS.md](AGENTS.md): rules for agents working here (tests, commits,
  feature flags, verification).
- [CONTRIBUTING.md](CONTRIBUTING.md): dev setup, running locally, tests, PRs.
- [tests/README.md](tests/README.md): which test directory a test belongs in.
- [feature-map/README.md](feature-map/README.md): user-facing behavior and how
  to drive it.

## How the pieces connect

```
 web/ (React SPA, Electron, mobile)   omnigent CLI   editors/vscode   integrations/slack
                 \                         |               /               /
                  +------ HTTP + WebSocket /v1 API -------+---------------+
                                           |
                            omnigent/server  (FastAPI; DB via omnigent/db, omnigent/stores)
                                           |
                       WebSocket tunnel (hosts and runners connect outward)
                                           |
                 omnigent/host  (`omnigent host` daemon on the user's machine)
                                           |
                 omnigent/runner (FastAPI app; owns harness subprocesses, MCP, tools)
                                           |
        harnesses: omnigent/harnesses/*_native (vendor CLIs in tmux), omnigent/inner/*_harness.py,
                   omnigent/runtime (in-process agent loop) -> omnigent/llms (model providers)
```

- The **server** stores agents, sessions and conversations and serves the API
  and the built web UI. It can run as one process or split into a session
  plane and a project plane; see [designs/PLANES.md](designs/PLANES.md).
- A **host** is a machine registered with the server. It keeps code and model
  keys local and starts **runners**, which run the agent harnesses and report
  back through the tunnel.
- The **web UI** is built by Vite into a `web-ui/` folder under
  `omnigent/server/static/` (see `outDir` in `web/vite.config.ts`) and served
  by the server.

## Entry points

| What | Where |
| --- | --- |
| CLI (`omnigent` and `omni`) | `omnigent/cli.py` (`main`), declared in `pyproject.toml` `[project.scripts]`; `python -m omnigent` via `omnigent/__main__.py` |
| Native harness commands (`omnigent claude`, `omnigent codex`, …) | `omnigent/cli_native.py` |
| `omnigent chat` | `omnigent/chat.py` |
| Server app | `create_app` in `omnigent/server/app.py`; routes in `omnigent/server/routes/` |
| Host daemon | `omnigent/host/` (`service.py`, `connect.py`, `_daemon_entry.py`) |
| Runner process | `omnigent/runner/_entry.py` -> `create_runner_app` in `omnigent/runner/app.py` |
| Web app | `web/src/main.tsx`, `web/src/App.tsx`; config in `web/vite.config.ts` |
| Desktop app (Electron) | `web/electron/` (has its own `AGENTS.md`) |
| Mobile apps | `web/ios/`, `web/android/` |
| VS Code extension | `editors/vscode/src/` |
| Slack bot | `integrations/slack/src/` |

## Top-level layout

| Path | What it holds |
| --- | --- |
| `omnigent/` | The Python package: CLI, server, host, runner, runtime and harnesses. See below. |
| `web/` | Web UI (Vite, React, TypeScript, Tailwind), plus the Electron shell and iOS/Android wrappers. See [web/README.md](web/README.md). |
| `sdks/` | `python-client/` (headless HTTP/SSE client), `ui/` (terminal UI layer), `web-extension/` (TypeScript extension SDK). See [sdks/README.md](sdks/README.md). |
| `tests/` | Python and browser tests, laid out by component. See [tests/README.md](tests/README.md) and [tests/_helpers/README.md](tests/_helpers/README.md). |
| `docs/` | Topic docs: agent YAML spec, policies, automations, git providers, native harness notes, and `extending/` for extensions, tools and sandbox providers. |
| `designs/` | Design docs and proposals, e.g. `PLANES.md`, `FEATURE_FLAGS.md`, `SPACES.md`, `CLI_CONTRACT.md`, `REACT_19_MIGRATION.md`. |
| `specs/` | Feature specs (`specs/features/`). |
| `feature-map/` | User-facing feature recipes and the `verify-omnigent` skill. See [feature-map/README.md](feature-map/README.md). |
| `deploy/` | Server deployment targets (Docker, Kubernetes, Render, Railway, Fly, Modal, Cloudflare, sandbox providers, …). See [deploy/README.md](deploy/README.md). |
| `dev/` | Developer tooling: `omnidev/` (Rust dev-pod supervisor), `lint/` (custom lints, reference policy), `loadtest/`, `benchmarks/`, `repro-agent/`, `resolve-agent/`, `feature-agent/`, `dogfood/`. |
| `scripts/` | One-off build and release scripts: protobuf and OpenAPI generation, version sync, install/uninstall, smoke tests. |
| `integrations/` | `slack/`: Slack bot mapping one thread to one session. See [integrations/slack/README.md](integrations/slack/README.md). |
| `editors/` | `vscode/`: VS Code extension that embeds the local server's UI. |
| `examples/` | Example agents and configs (`polly/`, `debby/`, `deep-research/`, …) and an example extension (`extensions/hello-page/`). |
| `patches/` | pnpm dependency patches. See [patches/README.md](patches/README.md). |
| `.github/` | CI workflows (`workflows/`), shared actions (`actions/`), PR template, CODEOWNERS, triage config. |
| `.claude/skills/`, `.agents/skills/` | Agent skills for developing this repo (harness E2E dev, dogfooding, load tests, release notes). |
| `.oss-scanner/` | Security scanner image and threat model. |

## The `omnigent/` package

Most areas have a mirroring test directory under `tests/`; the table in
[CONTRIBUTING.md](CONTRIBUTING.md#tests) maps them.

**Serving and storage**

- `server/`: the FastAPI server. `app.py` builds the app, `routes/` holds the
  HTTP handlers, `API.md` and `DBSPEC.md` describe the API and schema.
- `planes/`: interfaces between the session plane and the project plane.
- `db/`: SQLAlchemy models (`db_models.py`) and Alembic migrations (`migrations/`).
- `stores/`: store interfaces and implementations (agents, conversations,
  credentials, files, policies, projects, spaces, …).
- `entities/`: domain types shared by runtime, server and stores.
- `api/`: protobuf schemas, one versioned package per API.
- `factory/`: project ticket boards, roles and sharing (behind the `factory` flag).
- `spaces/`: small web apps agents build beside sessions.
- `telemetry/`: product usage analytics.

**Execution**

- `host/`: the `omnigent host` daemon: server connection, workspaces, git
  worktrees, skills, browser, starting runners.
- `runner/`: the per-session execution side: harness subprocesses, MCP
  connections, tool resolution, GitHub/GitLab/Azure DevOps clients.
- `runtime/`: the in-process agent loop (LLM calls, tools, skills, compaction,
  prompt composition in `prompt.py`). See [omnigent/runtime/README.md](omnigent/runtime/README.md).
- `harnesses/`: native harness adapters, one directory per vendor CLI
  (`claude_native/`, `codex_native/`, `cursor_native/`, …).
- `native/`: infrastructure shared by native harnesses (terminal bridge,
  input delivery, policy hooks).
- `inner/`: older harness and executor implementations (SDK and ACP harnesses,
  sandboxes), still imported by newer code as `omnigent.inner.X`.
- `llms/`: multi-provider LLM client with an OpenAI Responses-style interface.
- `models/`: model catalog, metadata and resolution.
- `tools/`, `client_tools/`: built-in tools and client-side tool sets.
- `policies/`: policy evaluators used by agent specs and the server.
- `sandbox/`, `environments/`: canonical sandbox and OS-environment surfaces
  (re-export `inner/` implementations).
- `terminals/`: tmux terminal registry behind the `sys_terminal_*` tools.
- `spec/`: agent image spec parsing and validation.

**Clients, setup and support**

- `repl/`: interactive terminal chat.
- `onboarding/`: `omnigent setup`, harness install, login and provider config.
- `connections/`, `git_providers/`: provider connections and forge detection.
- `extensions/`, `community/`: extension API and optional community packages.
- `session_import/`: importing sessions from local coding harnesses.
- `resources/`: bundled assets (skills, scripts, example agents, Pi resources).
- `util/`: shared helpers (HTTP retry, backoff, TLS, watchdogs, …).
- `testing/`: guardrails that keep tests off real local resources.
- Top-level modules cover config (`config.py`), harness registration and
  capabilities (`harness_plugins.py`, `harness_capabilities.py`,
  `harness_aliases.py`) and CLI helpers (`cli_*.py`).

## Build, test, lint and deploy config

| Concern | Where |
| --- | --- |
| Python package, extras, dependency groups, pytest, ruff, coverage | `pyproject.toml`, `uv.lock`, `uv.toml`, `.python-version` |
| Python type checking | `pyrefly.toml` |
| JS workspace (web, electron, vscode, sdks, examples) | `package.json`, `pnpm-workspace.yaml`, `pnpm-lock.yaml`, `web/package.json` |
| Task runner | `justfile` (`just --list`; common recipes in [AGENTS.md](AGENTS.md#local-development-shortcuts)) |
| Pre-commit hooks | `.pre-commit-config.yaml`; custom lints in `dev/lint/` |
| Protobuf | `buf.yaml` (lint), `scripts/gen_protobuf.py` (codegen to `omnigent/api/` and `web/src/gen/`) |
| OpenAPI | `openapi.json`, generated by `scripts/dump_openapi.py` |
| Default test run | `uv run --no-sync pytest`; `pyproject.toml` excludes `tests/e2e`, `tests/e2e_ui`, `tests/browser_ui`, `tests/e2e_live`, `tests/integration` |
| Web tests and lint | `web/package.json` scripts (`test`, `lint`, `type-check`, `build`) |
| CI | `.github/workflows/` (`ci.yml`, `lint.yml`, `web-tests.yml`, `e2e.yml`, `e2e-ui.yml`, `integration.yml`, release workflows) |
| Container and PaaS deploy | `deploy/`, `render.yaml`, `railway.toml` |
