# Extensions

Omnigent extensions are operator-installed Python distributions that contribute
validated application metadata. V1 supports namespaced browser pages and links
in the primary sidebar.

Components built into the web app itself use a separate interface. See
[UI slots](ui_slots.md).

## Trust model

Installing a Python distribution is a full-code-trust operation: Python entry
points execute in the Omnigent server process while their manifests are loaded.
Only administrators should install extension packages.

Browser UI receives a separate boundary. It runs in an opaque-origin sandboxed
iframe, cannot access the parent React tree, cookies, authenticated transport,
or native bridges, and has no network egress. Privileged actions use the
versioned, permission-checked browser SDK.

```text
trusted Python package -> validated manifest -> server catalog
                                                |
                                      sandboxed browser page
                                                |
                                      checked MessageChannel API
```

## V1 contribution points

- `pages`: one-segment routes under `/extensions/{extension_id}/{route}`.
- `primary_navigation`: links rendered in the extension-owned slot between
  Inbox and Usage. `order` sorts only within that slot.
- `automation_templates`: suggested automation cards shown on the Automations
  page that prefill the create-automation dialog (no browser bundle required).
- `hidden_automation_templates`: built-in suggested automation template IDs
  (`jira`, `slack`, `github`, `linear`, `pagerduty`, `google_calendar`) to hide
  from the Suggested gallery.

Command metadata, activation events, and `when` expressions are validated and
reserved but are not executed or evaluated in V1. Arbitrary React components,
DOM selectors, FastAPI routers, runner tools, and user-installed marketplace
packages are not supported.

## Installation and diagnostics

Declare an `omnigent.extensions` entry point, install the wheel in the server's
Python environment, and restart the server. Installation implies enablement for
V1; there is no separate enable switch.

```bash
omni extensions check path/to/project   # before installing: source tree only
omni extensions list
omni extensions doctor publisher.extension
```

`check` loads the entry points a project's `pyproject.toml` declares from its
own source files, as the server loads installed ones, and runs the server's
per-extension manifest, metadata and bundle checks, so an author can validate
a change without installing it or restarting. It reads the source tree, not a
built distribution: a bundle left out by `package-data`, or a collision with
another installed extension, shows up only in `doctor` after installing.

A broken extension does not stop healthy extensions or the server. Public
catalog entries omit rejected extensions. Administrators can inspect concise
load and asset errors through `doctor` or `/v1/extensions/diagnostics`.

![Hello Page reference extension](../demo/extensions-hello-page.png)

## Building with an agent

The agent skill at
[`.claude/skills/omnigent-extension/SKILL.md`](../../.claude/skills/omnigent-extension/SKILL.md)
covers the whole loop: starting from the reference extension, where the rules
and SDK are documented, building, `check`, and installing. Claude Code loads
it in a checkout of this repository. For another coding agent, copy that
folder into the agent's skills folder.

See [Extension manifest](extension_manifest.md),
[Browser extensions](browser_extensions.md), and the
[Hello Page example](../../examples/extensions/hello-page/README.md).

Host-local background services use a separate interface. See
[Host process extensions](host_extensions.md).
