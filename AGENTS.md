# Agent guidance

Guidance for AI agents (Claude Code, Copilot, Cursor, etc.) working in this
repository. See `CONTRIBUTING.md` for the full contributor workflow.

## Reuse and design

- Search for and reuse existing helpers before adding code. Refactor an existing
  implementation if that avoids duplication.
- Use descriptive names; avoid unexplained abbreviations and single-letter names.

## Claude harness parity

`claude-sdk` (the Claude Agent SDK in the harness process) and `claude-native`
(the Claude Code CLI in a terminal) run the same agent, so users expect a Claude
feature to work on both.

- When you add or change a user-visible Claude feature, cover both harnesses in
  the same change. The other harness is part of the requested work, not adjacent
  cleanup. If it cannot be done yet, open an issue naming the gap and reference
  it in the PR.
- Share one implementation. Put logic both harnesses need in a module the SDK
  can import in process, as `omnigent/inner/hook_scripts/subagent_router.py`
  does for the native hook and the SDK's `PreToolUse` callback.
- Update the `claude-sdk` and `claude-native` entries in `_BUILTIN_CAPABILITIES`
  (`omnigent/harness_plugins.py`) in the same change, so `/v1/harnesses` and the
  harness bench report what each harness does.
- Gate web UI on the capability `/v1/harnesses` declares (as
  `web/src/lib/agentLabels.ts` does for `workspace_file_mentions`), not on a
  harness name or the native wrapper label.
- Cover each harness in its own tests: `tests/inner/test_claude_sdk_executor.py`
  for the SDK and `tests/harnesses/claude_native/` for native.
- Some native behavior has no SDK equivalent, such as attaching to the terminal
  or adding input to a turn that is already running. State that gap in the PR
  instead of leaving it implicit.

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

## React versions (web)

- Web unit tests run on React 19; the app still ships React 18. Code must work on both.
- Lint blocks React-19-only exports. It can't catch these, which pass unit tests and break
  on 18: `ref` as a plain prop (use `forwardRef`), `<Context value>` as a provider (use
  `.Provider`), and ref callbacks that return a cleanup (18 ignores it).
- Plan and status: `designs/REACT_19_MIGRATION.md`.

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

## Feature flags

When adding or changing a feature flag, authors and reviewers must check that it:

- Turns on and off live, without a restart. Read the flag at the point of use,
  never cache it at startup, and stop background work when it turns off.
  Work may start at the next natural trigger after it turns on.
- Is safe in a mixed fleet of servers, runners and hosts on older and newer code.
  No rollout or rollback step may assume every process has the new code.
- For a default-off gate, adds no load while off: no new loops, timers, polling,
  work on every request, connect or message of a hot path, or work that fans out
  to everything a runner, host or user owns; no pool, executor, concurrency or
  connection sizing, or unbounded reads. The off path adds none of that load and
  keeps existing protections. A bounded primary-key read on a path that already
  queries isn't new load.
- Is described in the PR body: say which kind of change this is and why, name each
  flag and its default, what runs when it is on (including frequency and queries
  per pass), and how the off path and mixed-fleet behavior were checked.

A safe change can be validated locally. An unsafe change has a production effect
tests cannot fully show: more database load, more connections, or new or repeated
calls to other services. Adding a column of a like kind to an indexed query is
safe; adding a join to a table that grows at a different rate, or making the same
call twice on most requests, is unsafe. Choose among three kinds:

- A small safe change needs no gate: in-memory or text changes, or validation;
  error or status codes, or one-off startup queries; per-process client code;
  tests, docs or CI; or code that already does nothing while its feature is off.
- A larger safe change, built over several PRs or likely to interact with later
  work, may use one default-on check in a single central place, so the whole
  feature can be turned off later without reverting other changes. Its off path
  must still work and be tested.
- An unsafe change needs one default-off check at a single choke point before
  any new load runs. Code behind an existing live default-off check before any
  I/O is already gated; a check that only says the feature might be on is not
  enough.

Keep one gate per feature, reusing an existing flag where one fits. Deployments
may group gates under one runtime switch, but upstream code must not depend on
that grouping. The live on/off, mixed-fleet and PR-body rules apply to every gate.
Schema changes roll out separately and need approval. State their deploy order;
migrations cannot be flagged, but code using the new schema must be gated.

## Dependency changes

When raising a dependency floor or adding a dependency, keep it installable from
package mirrors that embargo new releases (see the dependency notes in
`CONTRIBUTING.md`) and run `just check-internal-mirror` when you can reach the
Databricks PyPI proxy. If a mirror lacks the version you need, keep the floor
below it and pin the newer release only in `uv.lock`; do not work around the
mirror with a local or temporary index. Never add the `dependency-floor-approved`
label yourself; a human maintainer adds it after checking the mirror.

## Committing

New text and filenames must follow the reference policy in
`dev/lint/lint_reference_policy.py`. Use generic names and reserved example
domains, including in tests and fixtures; do not add deployment-specific
identifiers or access instructions. The local `reference-policy` hook checks
staged changes and pushed commits; CI checks the branch diff. Push checks require
a complete revision range and fail if it is unavailable. Do not add suppressions
or expand exemptions to make a change pass.

The `pre-commit` hooks are the local gate, and CI runs the same checks. They
run on `git commit` and again on `git push` only after they are installed:
`just ensure` does that (or `just hooks` on its own), once per clone. Worktrees
share the clone's `.git`, so one install covers them all.

- Never pass `--no-verify`. A hook failure is a finding to fix, not a gate to
  skip; the push hook will fail on the same commits anyway.
- Files written through shell heredocs or scripts are unformatted until a hook
  or `just lint` touches them. Let the required formatting hooks validate them;
  a duplicate standalone Prettier run is not required before pushing. If a
  manual check is needed, read its exit code rather than grepping hook output.
- To check by hand, `just lint` runs the hooks over staged files and
  `just lint-all` over the whole tree. Fix what they report, re-stage, commit.

## Local development shortcuts

Use `just` for common tasks; run `just --list` for grouped recipes.

- `just ensure` — install/check prerequisites, including the git hooks
- `just run-ios` / `just run-android` — build/run mobile apps
- `just dev` / `just dev-mobile` — start the omnigent dev pod
- `just dev ui` — run only this checkout's UI against an existing server
  (`--server <url>`, `--prod` for the production build, `--https` for HTTP/2)
- `just electron-dev` / `just electron-build` — Electron desktop shell
- `just lint` / `just lint-all` — run pre-commit; `just hooks` — install the git hooks
- `just normalize-locks` — rewrite lockfile registries to PyPI/npmjs.org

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

When you open a pull request, fill in the repo's PR template at
`.github/pull_request_template.md` (case-sensitive on Linux — note the lowercase
filename). Keep every section and checkbox row so reviewers can skim them,
except the optional Changelog section as described below.

- **Related issue** — before opening a PR that fixes a bug, adds a feature, or
  changes the UI, find an existing issue or create one (`gh issue create`), then
  reference it with `Closes #123` (or `Part of #123` for a partial step). A bare
  `#123` or a link to another PR doesn't count. Pure Refactor / chore, Docs, or
  Test / CI PRs are exempt; see
  [CONTRIBUTING.md](CONTRIBUTING.md#every-pr-needs-an-issue).
- **Summary** — what changed and why.
- **Test Plan** — how you verified it.
- **Demo** — a **video or images** showing the change. Expected on contributor
  PRs for UI / frontend changes (check the "UI / frontend change" box under
  *Type of change*) so reviewers can see the new behaviour without checking out
  the branch. Use `N/A` for non-visual changes.
- **Type of change** / **Test coverage** — check all that apply (at least one
  each).
- **Coverage notes** — required if you checked "Manual verification completed"
  or "Not applicable".
- **Release notes** — choose exactly one Yes/No checkbox and keep both rows.
  Choose Yes only for outstanding user-facing features, bug fixes, UX changes,
  and breaking changes. Breaking changes must choose Yes. Features behind a
  feature flag are eligible only once the flag is enabled for users. Choose No
  for small fixes or improvements, features behind disabled flags, and internal
  changes with no user impact. This is the author's recommendation for
  maintainers curating the release notes.
- **Changelog** — if Release notes is Yes, write one line describing the change
  for users, including compatibility impact for breaking changes. If No, delete
  this section; the complete changelog still credits the PR using its title.

Generate the description from the actual diff and this session's context — lead
with the motivation, then the change. Don't pass a `--body` that skips these
sections.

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

When deprecating a feature, note the version in which it is expected to be
removed so we can clean it up when that version ships. Call out the deprecation
version in code (e.g. a `@deprecated` tag or comment naming the target release)
and in the PR/commit description, so there's a clear marker to act on later.

## Code comments

Keep comments short and focused on the code, not on the change history.

- **Keep them brief** — prefer one or two lines. Avoid comments longer than
  three lines; if you need more, the code likely needs refactoring or a doc
  string, not a wall of inline commentary.
- **Describe the scenario, not the PR** — explain *what* the code handles or
  *why* it exists, in terms a future reader needs. Don't reference PR numbers,
  issue numbers, or ticket IDs (e.g. `#1646`, `fixes JIRA-123`); the scenario
  should be clear without chasing external links.

## Database query names

Application stores use `make_named_managed_session_maker` and give every
session a stable semantic operation name. The session-level name must describe
the caller's intent rather than repeat SQL syntax; use a nested
`query_name_scope` only when one transaction needs distinct names for important
subqueries. Because the named session covers implicit flush and commit, don't
add an explicit `flush()` only to make a query name observable.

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
