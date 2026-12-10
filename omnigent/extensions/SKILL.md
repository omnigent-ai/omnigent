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

Print this guide with `omni extensions skill`.

## What a page can and can't do

It can render any UI with bundled code (plain DOM or a bundled framework),
inline styles, `data:` and `blob:` images, follow the host's light or dark
theme, keep up to 256 KB of per-user state, read the user's sessions and
projects, create projects, and open pages, sessions, the composer and pull
request links.

It can't reach the network: the iframe's CSP blocks `fetch`, WebSockets,
forms, remote images and fonts. It has no cookies, `localStorage`, parent DOM
or authenticated transport. All data comes from the SDK, so check that the
SDK offers what the page needs before you design it.

## Where to work

The SDK is a private workspace package (`sdks/web-extension`) and isn't on
npm, so build pages from a checkout of the Omnigent repository. Start from the
reference extension:

```sh
cp -R examples/extensions/hello-page examples/extensions/<name>
```

Then, in the copy:

- Rename the import package under `src/`, the distribution in
  `pyproject.toml`, the entry-point name and target, the `package-data` key
  and the npm package name in `web/package.json`.
- Add `examples/extensions/<name>/web` to `pnpm-workspace.yaml`.
- If the project lives at another depth, fix the relative SDK paths in
  `web/vite.config.ts` (alias) and `web/tsconfig.json` (`paths`), and Vite's
  `build.outDir`, which must be the import package's `dist/` folder.

## The manifest

`pyproject.toml` registers a factory under the `omnigent.extensions`
entry-point group. The factory returns an `ExtensionManifest` from
`omnigent.extensions` and imports nothing heavier. Read the copied
`plugin.py` for a complete one. The server rejects the whole extension over
any one invalid field:

- `id` is lowercase, dotted and publisher-qualified (`acme.reviews`) and
  never changes. Every page and navigation `id` starts with it.
- `distribution` and `version` match `pyproject.toml`, and the installed
  package once installed.
- `requires_omnigent` is a PEP 440 range (`">=0.25,<1"`), and
  `extension_api=EXTENSION_API_VERSION`.
- `entrypoints.browser` is `"dist/extension.js"`; the optional
  `browser_css` is `"dist/extension.css"`. Both live inside the entry point's
  own import package and are listed in `package-data`. Each is at most 4 MB,
  with no source maps, extra assets or runtime imports.
- A page `route` is one lowercase segment (`reviews`). `view` is a name the
  bundle reads from `context.view`, so one bundle can serve several pages.
- A navigation link points at a page `id`. `icon` is one of `dashboard`,
  `panels-top-left`, `puzzle` or `search`; others show the puzzle icon.
  `order` sorts only among extension links.
- `permissions` lists only what the page calls (see below).
- `activation_events`, `when` and `commands` are reserved metadata. They
  validate but do nothing in V1, so don't build on them.

## The SDK

```ts
import { defineExtension } from "@omnigent/extension-sdk";

defineExtension({
  async activate(context) {
    // context.view picks the page; render into #root.
  },
  deactivate() {
    // dispose subscriptions
  },
});
```

| Call | Needs permission |
|---|---|
| `navigation.openPage(pageId, params?)`, `openSession(id)`, `openNewSession({projectId?})`, `openExternal(url)` | `navigation` |
| `theme.getCurrent()`, `theme.subscribe(listener)` | none |
| `storage.user.get/set/delete(key)` | `storage.user` |
| `sessions.listPage({after?, limit?})`, `sessions.listAll()`, `sessions.getCached()`, `sessions.pullRequest(id)` | `sessions.read` |
| `projects.list()` | `projects.read` |
| `projects.create({name})` | `projects.write` |

- `openExternal` only opens https URLs the host handed out, such as
  `pullRequest(id).url`.
- Sessions are the user's top-level, non-archived ones: ID, title, status,
  `unread`, `titleProvisional`, working directory, worktree branch, project
  ID and timestamps. `listPage` returns 25 rows by default, up to 1,000.
  `getCached` is a quick, possibly stale preview (or `null`). Show it while
  `listPage` loads, then merge rows by ID.
- Storage takes JSON values up to 32 KB each, 128 keys and 256 KB per
  extension. Writes are paced and quota errors are thrown, so catch them.
- Calls fail with `ExtensionApiError` (`code`, `message`). Show the message
  in the page; don't let a failed call leave it blank.
- Set `document.documentElement.dataset.theme` from `theme.getCurrent()`
  and the subscription, and style both themes. Dispose the subscription in
  `deactivate`.

## Build and check

```sh
pnpm install
pnpm --filter @omnigent/extension-sdk build
pnpm --filter <npm package name> build
omni extensions check examples/extensions/<name>
```

`check` imports the project's entry points from its source files, validates
each manifest against `pyproject.toml` and resolves the bundle as the server
does at startup, without installing anything. It exits nonzero with the
reason. Never call an extension done without a passing check.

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

- `omni extensions check` passes, and `doctor` passes once installed.
- The page renders in both themes, handles empty data and failed calls, and
  asks only for the permissions it uses.
- Tell the person how to open it: the sidebar link, or
  `/extensions/<extension id>/<route>`. Don't claim you saw it render unless
  you did.
