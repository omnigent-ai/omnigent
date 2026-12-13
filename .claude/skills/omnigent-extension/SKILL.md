---
name: omnigent-extension
description: Build, check and install an Omnigent extension, a Python package that adds a sandboxed page and a sidebar link to the Omnigent web app. Use when asked for a new Omnigent page or panel ("a page of my open PRs", "a board of sessions by project"), or to change, debug or package an existing extension.
---

# Building an Omnigent extension

An extension is a Python distribution the operator installs next to the
Omnigent server. Its manifest adds **pages** (one route each under
`/extensions/<extension id>/<route>`) and **primary navigation** links in the
sidebar slot between Inbox and Usage. A page is a self-contained JavaScript
bundle that runs in a sandboxed iframe and talks to Omnigent only through the
permission-checked `@omnigent/extension-sdk`.

This is the whole V1 surface. Extensions can't add React components to the
shell, FastAPI routes, runner tools or commands that run, and can't change how
sessions or chats render. They're also not Pi extensions, Claude Code plugins
or agent skills. When a request needs more than a page plus the SDK, say which
part V1 can't do before building the rest.

## Where to work

The SDK is a private workspace package (`sdks/web-extension`) and isn't on
npm, so build pages from a checkout of the Omnigent repository. Before
designing anything, read these in that checkout. They are the reference for
every rule and limit, and this guide doesn't repeat them:

- `docs/extending/extension_manifest.md`: the entry point, the manifest and
  its validation rules, compatibility.
- `docs/extending/browser_extensions.md`: what the sandbox blocks (all
  network access among other things), the SDK methods and the permission each
  needs, and the sessions and storage limits.
- `sdks/web-extension/src/index.ts`: the exact SDK types.

A page gets all its data from the SDK, so check that the SDK offers what the
request needs before you design the page. If it doesn't, say so.

Start from the reference extension:

```sh
cp -R examples/extensions/hello-page examples/extensions/<name>
```

Then, in the copy:

- Rename the import package under `src/` and every place that names it: the
  entry-point target and the `package-data` key in `pyproject.toml`,
  `build.outDir` in `web/vite.config.ts` and the path in
  `web/scripts/ensure-newline.mjs`.
- Change the distribution name in `pyproject.toml`, the npm package name in
  `web/package.json`, and the extension, page and navigation IDs in the
  manifest and in `web/src/main.ts`.
- Add `examples/extensions/<name>/web` to `pnpm-workspace.yaml`.
- If the project lives at another depth, fix the relative SDK paths in
  `web/vite.config.ts` (alias) and `web/tsconfig.json` (`paths`).
- `grep -rn hello examples/extensions/<name>` should then find nothing you
  meant to rename. A missed `build.outDir` writes the bundle into the old
  package, and `check` still passes on the copied Hello bundle.

Request only the permissions the page calls. Set
`document.documentElement.dataset.theme` from `context.theme` and style both
themes. Show an `ExtensionApiError`'s message in the page instead of leaving
it blank, and dispose subscriptions in `deactivate`.

## Build and check

```sh
pnpm install
pnpm --filter @omnigent/extension-sdk build
pnpm --filter <npm package name> build
omni extensions check examples/extensions/<name>
```

`check` loads the project's entry points from its source files the way the
server loads installed ones, validates each manifest against `pyproject.toml`
and resolves its bundle, without installing anything. It exits nonzero with
the reason. Never call an extension done without a passing check.

`check` reads the source tree, not the built package. It can't tell whether
`package-data` actually puts `dist/` into the wheel, and it can't see other
installed extensions, so a missing bundle or a collision shows up only in
`doctor` after installing. Run both.

Commit the built `dist/` files so the package installs without Node.js. For
the package's own tests, `check_extension_package(manifest, project_root=...,
package_root=...)` from `omnigent.extensions` runs the same checks.

## Install and try it

Installing runs the package's Python inside the server process: full code
trust. Only install into a server you started yourself, such as a local
development server. For a shared or production server, hand the operator the
package and the commands instead of installing it.

```sh
uv pip install -e examples/extensions/<name>   # in the server's environment
# restart the server: it discovers extensions and hashes bundles at startup
omni extensions list
omni extensions doctor <extension id>
```

`doctor` reports why an installed extension was rejected or its bundle didn't
resolve. A rejected extension doesn't stop the server or other extensions; it
just doesn't appear.

For a faster loop on a local server, point the development override at the
import package and restart after each rebuild:

```sh
export OMNIGENT_EXTENSION_DEV_BUNDLES='{"<extension id>":"/absolute/path/to/src/<package>"}'
```

It trusts local files and logs a warning. Never set it from user-provided
configuration.

## Done means

- `omni extensions check` passes, and `omni extensions doctor` passes after installing.
- The page renders in both themes, handles empty data and failed calls, and
  asks only for the permissions it uses.
- Tell the person how to open it: the sidebar link, or
  `/extensions/<extension id>/<route>`. Don't claim you saw it render unless
  you did.
