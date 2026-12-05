# Agent guidance

Guidance for AI agents (Claude Code, Copilot, Cursor, etc.) working in this
repository. See `CONTRIBUTING.md` for the full contributor workflow.

## Reuse and design

- Search for and reuse existing helpers before adding code. Refactor an existing
  implementation if that avoids duplication.
- Use descriptive names; avoid unexplained abbreviations and single-letter names.

## Test changes

Before adding test setup, read [the test guide](tests/README.md) and
[primitive catalog](tests/_helpers/README.md), then inspect the nearest scenario.
Reuse sufficient coverage unchanged or extend a compatible scenario. Keep input
matrices at the lowest reliable layer; retain E2E for distinct process, transport
or browser boundaries. Reuse primitives with explicit caller inputs and keep
faults and assertions in the test. Explain new setup or a separate E2E in the
PR's Test Plan (Repro uses `evidence`; Resolve uses `test_audit`). Count helper changes in
test LOC; fewer lines alone do not establish adequate coverage.

- Add a unit test for non-trivial functions, methods, and exported APIs. Add
  coverage when changed behavior needs it.
- Standalone local tests are optional, not a prerequisite for every commit or
  push. When a behavior change needs an additional local check, use only the
  smallest directly relevant non-browser test. Follow the proportional rules
  below for styling changes and document unrelated failures in the PR.

## Stay focused and keep verification proportional

- Complete the requested change directly. Do not add unsolicited cleanup,
  unrelated refactors, documentation edits, audits, or adjacent behavior work.
- For small, reversible UI styling changes (colors, opacity, blur, radius,
  spacing, and shadows), do not automatically add or run tests, type checks,
  builds, linters, browser checks, or other proactive verification.
- For behavior changes that need verification, use the smallest directly
  relevant local check. Do not expand into broad suites, viewport/scroll
  investigations, or unrelated regression checks without a concrete need.
- Do not repeat checks for successive styling tweaks after the shared
  implementation has already been validated.
- Follow explicit requests to stop or skip checks immediately. Required commit
  and push hooks still run when committing or pushing; never bypass them.
- During authorized PR fixes, commit and push each completed fix promptly after
  the required hooks pass. Do not hold fixes locally while waiting for other CI
  results or run extra local tests solely as a prerequisite to pushing.

## Dependency changes

The `young-dependency-floor` lint rejects a floor that only a release inside
the uv cooldown can satisfy. Keep that floor below the embargoed release and
pin the newer one in `uv.lock`; `just check-internal-mirror` is the check when
you can reach the internal package proxy. Do not point installs at a local or
temporary index. Never add the `dependency-floor-approved` label yourself; a
human maintainer adds it after checking the mirror.

## Committing

New text and filenames must follow `dev/lint/lint_reference_policy.py`: generic
names, reserved example domains, and no deployment-specific identifiers or
access instructions, including in tests and fixtures. Do not add suppressions
or expand exemptions to make a change pass. The hook checks staged changes and
pushed commits; a push with no complete revision range fails.

Install the hooks once per clone with `just ensure` or `just hooks`. They run
on commit and again on push. Never pass `--no-verify`. A hook failure is a
finding to fix. `just lint` checks staged files and `just lint-all` checks the
tree. Formatting hooks rewrite files the next time they run; read a manual
check's exit code rather than grepping its output.

## Local development shortcuts

Use `just` for common tasks. `just --list` is the recipe list, including
`dev ui` (`--server`, `--prod`, `--https`).

### Local development database

- Always use the shared `~/.omnigent/chat.db` when starting or reusing a local
  Omnigent development backend, unless the user explicitly requests isolated data.
- Reuse a healthy backend using that database when available. Otherwise pass
  `--database-uri "sqlite:///$HOME/.omnigent/chat.db"` explicitly to
  `uv run --no-sync omnigent server`; do not let worktree-specific state or the
  default `omnidev` pod select a separate database.
- For `server --background`, set
  `OMNIGENT_DATABASE_URI="sqlite:///$HOME/.omnigent/chat.db"` in the environment;
  the background launcher does not forward the `--database-uri` option.
- Point the frontend and host at the same backend, and verify the backend's
  resolved database URI before reporting that the development servers are ready.
- Automated tests retain their isolated databases.

### No proactive browser-based verification

- Do not run browser-based verification: no manual browser interaction,
  Playwright or other browser E2E runs, browser screenshots, or recordings.
  Only an explicit user request for browser verification in the current task
  authorizes an exception. This prohibition takes precedence over browser-drive
  guidance in feature maps and other repository documentation.
- Standalone local tests, type checks, builds, and linters are optional. Prefer
  required Git hooks and GitHub CI; use a focused non-browser local check only
  when it is needed to diagnose or validate the requested change.
- Reading CI logs and artifacts or updating existing browser-test source does
  not authorize launching a local browser or rerunning browser tests locally.

## Pull requests

When you open a pull request, follow `.github/pull_request_template.md`
(lowercase path). `.github/scripts/pr-template/validate.py` checks the
mechanical rules: required sections and checkbox rows, a Demo for a UI change,
Coverage notes when verification is manual or not applicable, exactly one
Release notes choice, and a Changelog line when that choice is Yes or the
change is breaking.

Choose Release notes Yes only for an outstanding user-facing feature, bug fix,
UX change, or breaking change. A feature behind a flag qualifies only once the
flag is enabled for users. Choose No for a small fix, a disabled flag, or an
internal change. That choice is the author's recommendation; maintainers curate
the notes. Write the description from the diff: the motivation, then the change.

### Demo media

Do not commit screenshots or recordings created only as PR or issue evidence.
Upload them as GitHub attachments and embed the attachment URLs in the PR's
Demo section or issue comments. Keep local captures outside the tracked tree,
and redact private data before uploading.

Commit media only when it serves maintained documentation, product assets, or
test baselines, not merely to obtain a public demo URL. If attachment upload is
unavailable, explain the limitation and ask for help instead of committing the
files as a workaround.

## Finishing a task

When you finish a task, print instructions to the user on how to test it: the
commands to run, the inputs to provide, or the steps to reproduce so they can
verify the result themselves. Prefer verification that is best performed by a
human, such as concrete manual behavior checks, rather than only listing unit
test commands. Don't leave the user guessing how to confirm the work — tell
them exactly what to do.

For web UI changes, give the user these commands to run themselves, from the
checkout or worktree that has the change:

- `just dev ui` (or `just dev ui --server <url>`) when only `web/` changed: it
  runs this checkout's UI against a server they already use. Use `just dev`
  when the server or host changed too. Add `--prod` when the behavior depends on
  the production build (bundling, load performance) and `--https` when it
  depends on HTTP/2 (for example, many streams to one origin).
- For a flag listed in `OVERRIDABLE_UI_FEATURES`
  (`web/src/lib/uiFeatureOverrides.ts`), tell them to turn it on for their
  browser: ⌘K (Ctrl+K) → **Override UI feature flag…** → the flag → On. If that
  command is missing, search ⌘K for **Enable feature preview: new QuickPick
  command palette** first. Other flags need `OMNIGENT_FEATURES` on the server
  (see `designs/FEATURE_FLAGS.md`).

Use `feature-map/README.md` and the relevant maps as references for user-facing
behavior, following the local-code-only verification preference above.

## Deprecating features

The `deprecated-version` lint requires every `@deprecated` comment to name the
release that removes the API. Name that same release in the PR description.

## Code comments

Keep comments short and about the scenario the code handles, not the change
history. Prefer one or two lines; a longer note usually wants a docstring. The
`no-ticket-ref` lint rejects tracker ids in comments.

## Database query names

The `named-session-maker` lint rejects a raw `sessionmaker()` outside
`omnigent/db/utils.py`. Name the session for the caller's intent, not the SQL.
Use a nested `query_name_scope` only when one transaction needs distinct names
for important subqueries. Don't add `flush()` only to make a query name
observable; the named session already covers implicit flush and commit.

## Framework-owned instructions

Keep runtime lifecycle and metadata instructions separate from portable agent
instructions:

- Agent-spec and per-request instructions are user-authored. Framework-owned
  instructions are additive runtime behavior and are appended after them in
  `omnigent/runtime/prompt.py`.
- Keep the canonical instruction text and lifecycle gate in the owning framework
  module. Harness adapters should only transport the composed instructions; do
  not duplicate policy across adapters or add lifecycle metadata to `AgentSpec`.
- If framework instructions grow beyond a small ordered list, introduce a
  structured `FrameworkInstructions` value at the prompt-composition boundary.
