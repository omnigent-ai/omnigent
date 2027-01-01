# React 19 migration

- Status: step 0 passed on 2026-12-15 (F9, F10); PRs 1–4 and 6 merged, PR 5 dropped, PR 7 in this change.
- Scope: OSS web app (`web/`), the embed build consumed by the managed host, and
  the Electron/iOS/Android shells that load the served SPA.
- Line numbers below are as of `ad752576f4`. Prefer the named symbol when a line
  has moved.

## Decisions

Each decision is final unless a later PR revises this doc.

| ID | Decision | Reason |
|---|---|---|
| D1 | **Runtime default is React 18.** If any toggle mechanism fails (a missing alias, shim or loader, a failed chunk load, a bad flag or storage value, an early React import), the app runs on 18. | 18 is known-good. There is no evidence yet that the app works on 19. |
| D2 | **Unit tests run on React 19 only.** No test support for both versions. | 19 is the target. A 19-only suite is simpler. D9 and E2E guard 18 at runtime. |
| D3 | **Installed `react`/`react-dom` stay 18** (catalog). 19 comes only through the aliases `react-19` / `react-dom-19`. | Whatever `react` resolves to with no extra plumbing is the runtime fallback (D1). Installing 19 and pinning the runtime back with an alias fails toward 19. |
| D4 | **Toggle mechanism: shims + globals + a loader that runs before the app** ("approach C"). Every `react*` specifier resolves to a CJS shim exporting `globalThis.<override> ??= require("react-18…")`. When 19 is selected, a separate React 19 entry loads 19 into the globals before the app entry starts (D14). | One build; only React exists twice. Works in every browser. Plain bundler aliasing, so dev and prod behave the same. The managed host already runs this pattern in production. |
| D5 | The toggle works in the **prod build and the Vite dev server**. Switching is a page reload; no server restart, no rebuild. | Developers need to flip versions locally. |
| D6 | **Rejected: approach A** (two full builds, server picks `index.html`). | +42% raw dist. 362 of the 364 changed JS files differ only in hashed import names. Needs server, packaging and mixed-fleet asset changes. The dev toggle needs a restart. |
| D7 | **Rejected: approach B** (one build with React external, an import map picks vendor ESM files). | Import maps need Safari/iOS 16.4; the build targets `safari15`/`ios15` (`web/vite.config.ts:411`). Dev needed workarounds: fake `https://…invalid` specifiers, and removing React from `@vitejs/plugin-react`'s `optimizeDeps`. Needs four vendor builds ({18,19} × {dev,prod}). It worked headlessly but is not needed, because C passed step 0. |
| D8 | **The embed has no OSS-side toggle.** The host decides which React the embed runs on. | The embed imports bare `react*` (externals), which the host resolves through its own shims. |
| D9 | **While 18 is the runtime default, lint bans 19-only APIs.** | No unit test runs on 18 after PR 6. |
| D10 | **An escape hatch back to 18 that does not depend on the app working**: `?react=18`, and a "Reload on React 18" action in the top-level error boundary. | If the app crashes on 19, the ⌘K toggle is unreachable. |
| D11 | **Pin 19 exactly** (`19.3.1`). | Matches the managed host's aliases: one React 19 across OSS tests and the host runtime. |
| D12 | Removing 18 is a separate, later PR. PR 8 names the target removal version in a deprecation note. | Repo deprecation rule. |
| D13 | Step 0 prototype first, in a throwaway worktree. PRs 6–8 start only after its acceptance criteria pass. | PRs 6–7 rested on mechanics that had not been demonstrated. Passed 2026-12-15. |
| D14 | **Hold the app back in `index.html`, not in a lazily loaded `main`.** `main.tsx` stays the Vite entry. React 19 is its own build input (`react19Entry.ts`). A post-build `transformIndexHtml` step replaces the entry `<script>` with a small loader in its own hashed file, so the app needs no inline script. On 18 it imports the entry at once; on 19 it imports the React 19 entry first. | An async entry (`await setup(); await import("./main")`) re-split the app: +44 startup JS files, and +328 ms p50 to transcript visible at 50 ms latency (F9). The HTML hold keeps today's 365 startup files and shows no measurable change; the loader file adds one. |
| D15 | **The React 19 entry exports its setup promise; no top-level `await`.** Build with `preserveEntrySignatures: "allow-extension"`. | A second entry with top-level `await` re-splits the app to 408 startup files (F9). |
| D16 | **Two 19-internal proxies are accepted.** `react19-internal.cjs` / `react19-dom-internal.cjs` read only the 19 global and have no 18 fallback. A `resolveId` hook uses them only for importers inside the `react-19`/`react-dom-19` packages, and the build check enforces that. | In dev, Vite's optimizer evaluates the regular `react` shim as soon as the 19 loader is imported, which pins 18 too early. The proxies run only after the loader has committed and checked React 19. |
| D17 | **`react-is` is not shimmed.** Every production use is version-safe or unreachable (F6). | The markers it checks are the same in 18 and 19, rc-util returns early on 19 elements, and the one `isFragment` path needs `<Bar>` children this app never passes. |
| D18 | **Tests need Node ≥ 22.15** (`module.registerHooks`, still experimental). | The PR 6 test redirect depends on it (F10). |

## Current state

- `react`/`react-dom` are `^18.2.0` (resolved 18.3.1) in three places: `web/package.json:99-100`, `pnpm-workspace.yaml` `catalog:` (`:33-34`), and the global `overrides: react/react-dom: "catalog:"` (`:74-75`).
- `@types/react` / `@types/react-dom` are already 19.2.x. TypeScript uses the `react-jsx` transform. Build: Vite 8 (rolldown) with `@vitejs/plugin-react` 6. No React Compiler.
- Legacy APIs: none. No `ReactDOM.render`, `findDOMNode`, `defaultProps`, `propTypes`, string refs, legacy context, `react-dom/test-utils` or `react-test-renderer`. The root uses `createRoot` (`web/src/main.tsx`).
- The ~45 `forwardRef` calls and `<Ctx.Provider>` usages are valid on 18 and 19; keep them while 18 is supported. `web/src/components/ui/button.tsx` and `input.tsx` document why `forwardRef` is needed on 18.
- React-coupled deps: every upstream peer range allows 19, except `@emoji-mart/react@1.1.1` (`^16.8 || ^17 || ^18`, no newer release). Its code is 19-safe, and it also remains transitively via `@lobehub/icons` → `@lobehub/ui` (not bundled; the app imports deep icon paths). `@lobehub/icons` / `@lobehub/fluent-emoji` declare 19 only and run on 18 today; the global override hides this.
- Shells: Electron's main window and the iOS (`WKWebView`) and Android (`WebView`) apps load the served SPA, so they follow its toggle.
  - Electron's update-overlay and server-selector pages are separate builds (`web/vite.update-overlay.config.ts`, `web/vite.server-selector-v2.config.ts`). They use the installed React (18) and get no toggle.
- Embed: `web/vite.embed.config.ts` `SHARED_EXTERNALS` (`:344`) is `react`, `react-dom`, `react/jsx-runtime`, `react-router`, `react-router-dom`.
  - These are exact-match externals, so subpaths like `react-dom/client` are bundled.
  - `resolveExternalCjsRequire` (`:130`, wired at `:365`) rewrites rolldown's `__require` of externals to the statically imported ESM namespaces.
- The SPA server rewrites `index.html` once at startup (`_rewrite_web_ui_index`, `omnigent/server/app.py:815`; served by `_SPAStaticFiles`, `:7208`). It injects `window.__OMNIGENT_BASE_PATH__` for non-root mounts. `web/index.html` already has an inline script (`:72`) before the module script (`:89`).

## Findings

### F1: pnpm overrides and aliases (reproduced in the repo and in an isolated repo)

- A global `overrides: react: X` does **not** rewrite an aliased dependency key (`react-19: npm:react@19.2.9` stays 19.2.9).
- It **does** rewrite the alias package's own `react` dependency. With 18 installed, `react-dom-19` gets linked to `react@18.3.1`, and the reverse holds when 19 is installed.
- Loading the mismatched pair directly throws. With `react-dom-19/client` + React 18: `Cannot read properties of undefined (reading 'S')`. With `react-dom-18/client` + React 19: `… (reading 'ReactCurrentBatchConfig')`.
- pnpm gives no warning because `strictPeerDependencies: false`. `check_npm_peers.py` reads the rewritten lock metadata, so it can't catch this.
- Consequence: never let the 19 DOM package resolve `react` through `node_modules`.
  - In bundles, the shim aliases intercept `react-dom-19`'s internal `require("react")`.
  - In tests, the Node resolve hook does (PR 6).
  - Tried in PR 6 (19.3.1): a parent-scoped override `'react-dom@19>react'` only rewrites react-dom-19's peer range; the peer still resolves to the importer's React 18. `packageExtensions` adding `react` as a dependency of `react-dom@19` is relinked to 18 by the global override too. So react-dom-19 always links React 18 in `node_modules`, and loading it outside the redirect fails; the test hook (PR 6) and the 19-internal proxies (D16, PR 7) cover every load.
- Catalog entries with `npm:` aliases are accepted.

### F2: The embed bundles `react-dom/client` (a live managed bug when the host runs 19)

- `react-dom/client` isn't in `SHARED_EXTERNALS`, so the embed bundles React 18's `react-dom/client.js`. That file is a wrapper: `var m = require('react-dom'); exports.createRoot = m.createRoot`.
- The host supplies `react-dom`. React DOM 19's main entry has no `createRoot` (it moved to `react-dom/client`).
- So on a host running 19, `createRoot` from the embed's bundled `react-dom/client` is `undefined`, and `web/src/lib/copyMarkdown.tsx:2` breaks.
- If the installed version were ever 19, the embed would bundle a whole private React DOM 19 client (~180 KB) next to the host's renderer.
- Fix: PR 4.

### F3: Unit-suite blast radius

React swapped at the pnpm level. 8 workers, `CI=true`, Node 22.

| | React 18.3.1 | React 19.2.9 |
|---|---|---|
| Files passed / failed | 1,783 / 0 | 1,773 / 10 |
| Tests passed / failed | 37,847 / 0 | 37,833 / 14 |
| Wall time | 713 s | 751 s |

- 13 tests fail only on 19; each one was rerun alone on both versions. The causes:
  - React-generated ID format changed from `:r…:` to `_r_…_` (3 tests). Test-only.
  - Callback-ref cleanup calls `dispose()` a second time (3 parameterized cases). `TerminalSession.dispose()` is idempotent, so this is test-only.
  - **Real bug (2 tests):** `SpacePendingInputPopover`'s MutationObserver re-arms on React 19's transient `name`/`type` rewrites of controlled radios. Diagnostic: 18 → 1 re-arm; 19 → 11 re-arms and 30 input mutations in 1.3 s.
  - React Query notification / `act` / fake-timer timing (5 tests in 4 areas). Not proven to share one fix.
- 1 test is a pre-existing order-dependent race that also fails alone on 18: Mermaid in `message.test.tsx`.
- Install: exactly one `react@19.2.9` and one `react-dom@19.2.9`. `scheduler` moves from 0.23.2 to 0.27.0.
- No new warning types. The 18-only "ref callback returned a value" warning (301 occurrences) disappears on 19. No global fail-on-console policy exists.
- Not covered by the suite:
  - the emoji picker (mocked);
  - Lobehub icons (mocked in `web/src/test-setup.ts`);
  - forwarded-ref cleanups. Three merge helpers drop a callback ref's returned cleanup:
    - `web/src/hooks/useInertRef.ts:64`;
    - `web/src/components/composer/ChatComposer.tsx:601`;
    - `web/src/components/composer/ComposerContextRing.tsx:84`.

### F4: Dist size

- **A (two builds, measured):**
  - 535 of 900 files are byte-identical: all CSS, fonts, images and workers, plus every chunk that doesn't transitively reach React.
  - 364 JS files differ; only 2 contain React code.
  - Shared `assets/` growth: +16.4 MB raw (+42%), about +45% zipped.
- **B (measured):**
  - Both vendor sets add ~111 KB gzip on disk. Per client: React 18 prod set ~48 KB gzip, React 19 ~63 KB.
  - The app chunks are the same files for both versions.
  - The main entry gets ~54 KB smaller once React is external.
- **C (measured, final D14 design):**
  - React 18 startup: 365 JS files, the same as the baseline, +203 B gzip.
  - The React 19 entry is one extra file, 60 KB gzip, fetched only on the 19 path.
  - Whole dist: 926 files vs 925.

### F5: CommonJS deps that `require("react")`

- With React external or shimmed, rolldown emits a `__require("react")` stub that throws in the browser.
- Direct CJS importers in the prod graph: `ansi-to-react` and `use-sync-external-store` (`shim`, `shim/with-selector`, `with-selector`; v1.6.0 and v1.7.0).
- `resolveExternalCjsRequire` fixes this. B used it in both prod and dev pre-bundling, and it worked.
- For C, shims are aliased, not external, so rolldown bundles them normally. Step 0 confirmed there are no `__require("react")` stubs in either the prod or the dev output.

### F6: `react-is`

- Recharts 3.10.1 bundles `react-is@19.3.0` next to React 18. `isFragment(<React 18 Fragment>)` returns `false`, a pre-existing mismatch that main keeps.
- Production users, from the lockfile and their source:
  - `rc-util` 5.44.4 (`react-is` 18.3.1) uses `ForwardRef` and `isMemo`. `supportRef` returns early for React 19 elements, before `isMemo(element)` runs.
  - `@rc-component/util` 1.13.0 (`react-is` 19.3.0) uses the same code. On 18 its `isMemo(element)` misses memo elements, as on main.
  - `hoist-non-react-statics` 3.3.2 (`react-is` 16.13.1) uses `ForwardRef`, `Memo` and `isMemo`.
  - `prop-types` 15.8.1 (`react-is` 16.13.1) uses `isElement` in development only. React 19 runs no propTypes checks.
  - Recharts uses `isFragment` only in `toArray`, reached only from `findAllByType(props.children, Cell)` in Bar, Funnel, RadialBar, Scatter and Pie. The app's four `<Bar … />` elements are self-closing and it never renders `Cell`, so `isFragment` never runs.
- `ForwardRef` and `Memo` markers (`react.forward_ref`, `react.memo`) are the same in 18 and 19. Element checks differ: react-is 18 doesn't recognize React 19 elements.
- Test-only: `pretty-format` 27.5.1 (`react-is` 17) via `@testing-library/dom`.
- The app never imports `react-is`, and the unit-test hook leaves it unredirected. Dropping the shim returns the 18 path to main's behavior.

### F7: Vitest dependency externalization

- Vitest loads `node_modules` dependencies with Node, without Vite transforms.
- `resolve.alias` / `test.alias` only reach inlined modules, and are not applied to `require`.
- So aliasing alone leaves `@testing-library/react` on the installed React, two Reacts in one test.
- `module.registerHooks` (sync resolve hooks; available in local Node 22.19 and 24) covers both `require` and `import`. Step 0 confirmed it in Vitest workers (F10).
- Node 22 gap: `require.resolve("react")` skips the hook and returns the installed React 18 path, so `require()` of that path would load 18 silently. Node 24 doesn't have this gap. The PR 6 hook closes it (F10).

### F8: The managed host's existing opt-in (the pattern D4 copies)

- Package aliases `react-19` / `react-dom-19`. The installed React stays 18.
- A bundler alias sends every `react`, `react/jsx-runtime`, `react/jsx-dev-runtime`, `react-dom`, `react-dom/client` and `react-dom/server` to a ≤9-line CJS shim: `globalThis.<OVERRIDE> ??= require('react-18'); module.exports = globalThis.<OVERRIDE>`.
  - `react-18*` is a bundler alias to the installed package's resolved path.
  - The host's shim **throws** if 19 was requested and the override isn't set yet. OSS falls back to 18 instead (D1).
- An inline `index.html` script sets a version global: a `localStorage` override, then the server-injected flag (default off), defaulting to 18.
- The entry awaits a setup step that `import()`s the 19 packages in dependency order into the globals: `react` first, then the jsx runtimes and `react-dom`, then `react-dom/client` and `server`. They sit in one preloaded chunk. 18 stays eager.
- Libraries are not duplicated; they must work on both versions. Lint rules keep source code 19-clean. Browser E2E runs on both versions; unit tests use one.
- Since the embed's bare externals go through these shims, **the host's flag flips the embed to 19 with no embed rebuild.**
- Known host-side risks:
  - The host's react-router (6.4.1) was never officially validated on 19.
  - The embed route has no dual-version E2E coverage.
- The host's first landing was reverted, then re-landed in the current form. The first landing used bundler externals backed by globals set at startup, so every React module loaded up front. It was reverted for two reasons:
  - A web worker that imported React read `window.<override>`; workers have no `window`, so it threw a `ReferenceError`. The re-land checks before merge that no worker bundle depends on React.
  - `react-dom/server` moved from a lazy chunk into the main chunk. The re-land uses aliased shims, so the bundler graph keeps lazy chunks lazy, and it sets the globals only on the 19 path.

### F9: Step 0 runtime prototype and startup benchmark

- Prototype at `1ca0b49d27`. Headless only (Node + jsdom, plus headless Chrome for the benchmark); Safari/iOS 15 and live dev-server HMR were not tested.
- Passed:
  - Prod: named imports through the CJS shims, one React per selected version, a real built app chunk, the CJS `use-sync-external-store` selector, Recharts' `react-is`.
  - Dev: source `.cjs` shims listed in `optimizeDeps.include`. `@vitejs/plugin-react`'s forced includes can stay. 18→19→18 on one dev server and one optimizer cache, with Fast Refresh keeping component state.
  - Failure injection, 19 cases per version (38 total): on 18, the React 19 entry is never fetched; on 19, every row of the fail-safe matrix behaves as specified.
  - A build without the HTML rewrite runs the ordinary entry on 18.
  - Base paths: the built `index.html`, passed through `_rewrite_web_ui_index(html, "/prefix")`, resolves both entry URLs from a deep link.
  - Workers: the six worker bundles are byte-identical to the baseline and contain no React or shims; the shims work with `window` undefined.
  - Build check: all seven rules (PR 7) fail on deliberately broken configs.
- Benchmark: harness at `perf/web-harness-v2` (`f1dfc9dbfc`). Cold load, 30 ABBA pairs per comparison, a mock server over HTTP/1.1 without compression, latency added with CDP `Network.emulateNetworkConditions`. p50 delta vs baseline, with a paired bootstrap 95% CI:

| Comparison | Transcript visible | LCP |
|---|---|---|
| A/A, 50 ms latency (noise) | +0.2 ms [−36, +41] | +4 ms [−32, +56] |
| Final (D14), React 18, 50 ms | −2 ms [−66, +58] | −16 ms [−72, +52] |
| Final (D14), React 18, loopback | −3 ms [−22, +9] | −4 ms [−28, +20] |
| Final (D14), React 19, 50 ms | +7 ms [−25, +65] | +28 ms; p75 +128 ms [+40, +192] |
| Rejected async entry, React 18, 50 ms | +328 ms [+281, +384] | +380 ms [+348, +420] |
| Async entry with no shims, 50 ms | +386 ms | +400 ms |

- The async entry's slowdown comes from the bundler re-split (+44 startup files over HTTP/1.1), not from the shims: shims alone measured −1 ms [−77, +76].
- Forcing the extra chunks back together was tried four ways. Each broke startup, pinned 18 before setup, created a large static import cycle, or added ~180 KB gzip to startup.

### F10: Step 0 test redirect

- On the same revision, the redirect and a pnpm-level swap to 19.2.9 give identical results: 1,823 files passed and 9 failed; 39,317 tests passed and 13 failed, with the same failing tests. The only name that differed embeds a timestamp.
- Vitest 4.1.12 runs the hook in every worker with `test.execArgv: ["--import", <absolute hook path>]`; the default pool is `forks`.
- The self-check fails test setup before collection if the hook, or only its absolute-path remap, is removed, and if React 18 was loaded before the hook.
- With the redirect wired in, `vite build` still contains only React 18.3.1. `tsc -b` passes. The lockfile changes by +28 lines.
- `dev/lint/lint_pnpm_override_consistency.py` passes but skips catalog overrides, so it can't detect F1. The hook guard and the setup self-check are what catch it.

## Fail-safe matrix (D1)

| Failure | Result |
|---|---|
| Whole alias/shim layer or React 19 entry missing, or a new entry that skips the loader | Installed React = 18 |
| HTML rewrite didn't run | The ordinary entry `<script>` stays and runs → 18. The rewrite removes it only in the same step that adds the loader |
| The loader file fails to load | No app at all, as when the entry script fails today. A CSP without inline scripts doesn't block it (Q7) |
| Missing `<meta>` URL, or the React 19 entry has no promise export | Not committed → the app starts on 18 |
| Importing the app entry fails after 19 was committed | Marker + reload (as below) |
| Some `react*` specifier not shimmed (partial alias layer, e.g. a new subpath) | Build fails (PR 7 build check). Not a runtime fallback: an unshimmed `react-dom/client` loads React 18's wrapper, which `require`s the shimmed `react-dom`, gets DOM 19 and has no `createRoot` (as in F2) |
| Selector input missing, invalid, or not exactly `"19"`/`true` | 18 |
| Stored `"18"` while the server default is 19 | 18 (an explicit choice beats the default) |
| `localStorage`/`sessionStorage` throws | 18 |
| Server doesn't inject the default (older server, mixed fleet) | 18 |
| `import()` of the 19 chunk rejects (network, 404, stale deploy) | Nothing from 19 evaluated → 18 |
| React was imported before the loader, or while the 19 chunk was being fetched (a shim already pinned 18) | Stay on 18, `console.warn`; throw in dev and tests. Checked both before and after the fetch |
| `react` version mismatch while loading 19 | Not committed → 18 |
| React DOM or client mismatch (checked after `react` is committed) | Marker + reload (as below) |
| Evaluation throws after the first 19 global is set | `sessionStorage["omnigent:react19-failed"]=1` + reload → 18 for the browser session. If writing the marker throws: `location.replace` with `?react=18`. Never reload without one of the two |
| App crashes on 19 | Error-boundary action or `?react=18` → 18, stored as `"18"` |
| React 19 code leaks into an eager chunk | Build fails (PR 7 build check) |
| App code imports `react-19*` directly | Lint fails (PR 7) |

## Step 0: prototype (throwaway worktree, not a PR)

Passed on 2026-12-15. Evidence is in F9 and F10. Every item below was demonstrated:

- [x] **Tests:** a Vitest worker `--import` of a `module.registerHooks` resolve hook, plus a `test.alias` mapping, puts both app code and `@testing-library/react` on one 19 instance.
  - The self-check in test setup fails when the hook is removed.
  - The full suite results match the pnpm-swap run in F3.
- [x] **Shims, prod build:**
  - named imports (`import { useState } from "react"`) work through the CJS shim;
  - no `__require("react")` stubs;
  - exactly one React per selected version.
- [x] **Shims, Vite dev server:**
  - named imports work through the shim, including in pre-bundled deps (`optimizeDeps`);
  - the shim form is decided: source `.cjs` files listed in `optimizeDeps.include`; no workspace package is needed;
  - React does not have to be removed from `@vitejs/plugin-react`'s forced `optimizeDeps` includes;
  - the React Refresh runtime works on 18 and 19 (exercised in jsdom; live HMR transport not tested).
- [x] **19 chunk:**
  - one `import()` fetches everything; a fetch failure evaluates nothing;
  - CJS-wrapped modules evaluate lazily and in order (react → runtimes/dom → client).
- [x] **Build check:** the seven rules in PR 7 each fail on a deliberately broken config.
- [x] `react-is` handling decided: no shim (F6, D17).
- [x] Sizes compared with baseline: React 18 startup is unchanged at 365 files (+203 B gzip); today's lazy chunks stay lazy (F4, F9).
- [x] Workers: the shim works with `window` undefined, and no worker bundle contains React or a shim.
- [x] Headless smoke (Node + jsdom, as B did): render with hooks, context, `forwardRef` and `flushSync` on each version, including one real built app chunk.
- [x] Startup benchmark: React 18 is not slower than the baseline beyond the A/A noise, on loopback or at 50 ms latency (F9).

## PR plan

All of PRs 1–4 must stay green on 18 (CI). Their Test Plans include a local full-suite run on 19: a throwaway worktree with the catalog set to `19.3.1`.

### PR 1: test fixes (test-only)

- ID normalization accepts `:r…:` and `_r_…_`; reuse one helper if one exists:
  - `web/src/pages/InboxPage.test.tsx` (flag-off markup equality cases);
  - `web/src/pages/TasksPage.test.tsx` (the same, list actions);
  - `web/src/components/composer/SessionHarnessPicker.test.tsx` ("without a ⌘K source … renders the same picker").
- `web/src/components/blocks/TerminalView.test.tsx`: in "redials a $kind bridge after external recovery…", assert one effective dispose (calling it twice is fine) instead of `toHaveBeenCalledTimes(1)`.
- Wait for React Query's observer notification (`waitFor`, or a flush under fake timers) instead of asserting synchronously:
  - `web/src/hooks/useScheduledTasks.test.tsx` ("keeps asking once the viewer's day has moved on…");
  - `web/src/newPullRequestPage/hooks/useSessionPullRequests.removalProgress.test.tsx` ("ends a batch that breaks off…");
  - `web/src/newPullRequestPage/shell/PullRequestPanel.test.tsx` ("says the machine isn't answering once retries run out…" and "…right after a resume"; shared fake-timer helper);
  - `web/src/projectHome/FactorySmokeJourneys.test.tsx` ("uses both header rows and preserves settings drafts (pending query \"\")").
  - A case that turns out to be a product bug moves to its own PR.
- `web/src/components/ai-elements/message.test.tsx` ("leaves Escape to the fullscreen diagram…", pre-existing race): wait for the `svg` inside `.chat-mermaid`, not anywhere in `document`.

### PR 2: popover re-arm fix (runtime bug on 19)

- `web/src/spaces/host/SpacePendingInputPopover.tsx` (the MutationObserver at `:175`): ignore attribute mutations that leave the value unchanged. Use `attributeOldValue: true` and compare, or skip `name`/`type` on `input`. Genuine content, size and structure changes still re-arm.
- Test: in `SpacePendingInputPopover.test.tsx`, re-render controlled radios and assert one re-arm. The existing "answers a tap on an option's text…" and "re-arms on any change inside it…" cases pass on 18 and 19.

### PR 3: forward ref-callback cleanups (runtime)

- `useInertRef.ts:64`, `ChatComposer.tsx:601`, `ComposerContextRing.tsx:84`: collect what each callback ref returns.
  - Return a cleanup that calls the collected cleanups, or calls `ref(null)` for refs that returned nothing.
  - On 18 the return is ignored and React calls the merged ref with `null`, which detaches each ref.
  - Use one shared helper for all three sites.
- Test: `web/src/hooks/useInertRef.test.tsx` gets a cleanup-returning callback case.

### PR 4: embed `react-dom/client` external (managed bug fix, F2; ship first)

- `web/vite.embed.config.ts` `SHARED_EXTERNALS`: add `"react-dom/client"`. The `resolveExternalCjsRequire` table picks it up.
- `web/src/embed.tsx` header comment: list it.
- Check: the built `dist-embed` inlines no `react-dom/client` code, and its import of `react-dom/client` is bare.
- Host side: it already aliases `react-dom/client` to its shim, so nothing else is needed after sync.

### PR 5: dropped

- `@emoji-mart/react` is React-19-safe: the wrapper only uses `useRef`, `useEffect` and `createElement`. Only its declared peer range excludes 19.
- It stays in the graph transitively through `@lobehub/icons` → `@lobehub/ui` (not bundled: the app imports deep icon paths), so removing the direct dependency would not clear the peer mismatch.

### PR 6: `react-19` alias, tests on 19 only

- `web/package.json` devDependencies: `"react-19": "npm:react@19.3.1"`, `"react-dom-19": "npm:react-dom@19.3.1"`, unless PR 7 already added them. Tests don't need the `react-is` aliases. The installed `react`/`react-dom` stay `catalog:` 18.
- Node ≥ 22.15 (D18) for running the unit tests: stated in `CONTRIBUTING.md`. CI's `node-version: "22"` already resolves to a newer 22.x. The build and source-install floor (`setup.py`, 22.13) is unchanged; only the test hook needs 22.15.
- Run `dev/lint/lint_pnpm_override_consistency.py`; follow `CONTRIBUTING.md` dependency notes.
- New `web/test/react19-hooks.mjs`, using `module.registerHooks({ resolve })`:
  - Map `^react(-dom)?(?=/|$)` → `react$1-19`, resolved from the hook file, returning the realpath. `react-router*`, `react-is` and `react-markdown` must not match.
  - If a resolved URL is under the realpath of the **installed** `react`/`react-dom` (the Node 22 `require.resolve` gap, F7): when it's a top-level entry file that also exists in the 19 package, remap it to that file; otherwise throw, naming the parent URL.
  - Throw a clear error when `module.registerHooks` is missing (Node < 22.15). A named import would fail at link time with no explanation.
  - No check for React 18 already in the CJS cache: the setup check below catches every case where it matters.
- `web/vite.config.ts` `test` block (`:361`), in every Vitest mode (only Vitest reads it):
  - `execArgv: ["--import", path.resolve(__dirname, "./test/react19-hooks.mjs")]`;
  - `alias: [{ find: /^react(-dom)?(?=\/|$)/, replacement: "react$1-19" }]`. The hook alone also passes; the alias sends transformed modules straight to 19 instead of through the remap.
  - `setupFiles`: the new `./src/test/react19Setup.ts` first, then the unchanged `./src/test-setup.ts`.
- `web/src/test/react19Setup.ts` (runs before `test-setup.ts` imports Testing Library):
  - assert `React.version` and `ReactDOM.version` start with `19.`;
  - assert that `require(require.resolve("react"))` and Testing Library's `require("react")` are the test's `React`;
  - only then import `react-dom/client` (without the redirect, loading it crashes with no message), and assert the same for its `createRoot`;
  - render and unmount a `useState` component through RTL, which proves react-dom-19's own `react` import was redirected (F1).
- `web/.oxlintrc.json`: the React 19 exports missing from 18, from `react-19`/`react-dom-19` vs the installed packages.
  - `no-restricted-imports` (named and namespace imports, types allowed): `react`: `Activity`, `ViewTransition`, `addTransitionType`, `cache`, `cacheSignal`, `captureOwnerStack`, `unstable_useCacheRefresh`, `use`, `useActionState`, `useEffectEvent`, `useOptimistic`; `react-dom`: `preconnect`, `prefetchDNS`, `preinit`, `preinitModule`, `preload`, `preloadModule`, `requestFormReset`, `useFormState`, `useFormStatus`.
  - The same rule bans importing `react-19` / `react-dom-19` (and subpaths) from app code, which would bundle a second React.
  - `no-restricted-properties`: the same names as `React.<name>` / `ReactDOM.<name>`, for default imports.
  - `src/lib/routing.tsx`, `identity.ts` and `capabilities.ts` turn `no-restricted-imports` off for one unrelated import. A later override restores the React entries for them. `typescript/no-restricted-imports` is the same rule in oxlint, so it can't hold a second list.
  - Can't be linted: ref as a prop, `<Context>` used as a provider, ref callbacks that return a cleanup (18 ignores it), and `<title>`/`<meta>`/`<link>` hoisting and stylesheet `precedence`. Reviews and E2E (runtime 18) cover them. New subpaths such as `react-dom/static` fail the build, because the installed 18 lacks them.
- `AGENTS.md` "React versions (web)": tests run on 19 and the app on 18, and the cases lint can't catch.
- CI commands are unchanged; the suite now runs on 19.
- Test Plan: full suite green on 19. Removing the hook, or only its remap, fails setup before collection.

### PR 7: shims + HTML-held loader (runtime still always 18)

- Aliases: the `react-19`/`react-dom-19` aliases (as in PR 6) if PR 6 hasn't landed. No `react-is` alias (D17).
- Shims in `web/src/reactOverride/shims/` as source `.cjs` files, one global per specifier, using `globalThis` only, never `window` (F8):

  | Shim | Contents |
  |---|---|
  | `react.cjs` | `module.exports = globalThis.__OMNIGENT_REACT_OVERRIDE ??= require("react-18")` |
  | `jsx-runtime.cjs` | `… __OMNIGENT_JSX_RUNTIME_OVERRIDE ??= require("react-18/jsx-runtime")` |
  | `jsx-dev-runtime.cjs` | `… __OMNIGENT_JSX_DEV_RUNTIME_OVERRIDE ??= require("react-18/jsx-dev-runtime")` |
  | `react-dom.cjs` | `… __OMNIGENT_REACT_DOM_OVERRIDE ??= require("react-dom-18")` |
  | `react-dom-client.cjs` | `… __OMNIGENT_REACT_DOM_CLIENT_OVERRIDE ??= require("react-dom-18/client")` |
  | `react19-internal.cjs` (D16) | `module.exports = globalThis.__OMNIGENT_REACT_OVERRIDE` |
  | `react19-dom-internal.cjs` (D16) | `module.exports = globalThis.__OMNIGENT_REACT_DOM_OVERRIDE` |

- `web/src/reactOverride/react19.cjs`: lazy loader functions, so nothing evaluates until it's called:
  - `react: () => require("react-19")`, plus `jsx`, `jsxDev`, `dom` and `client` (`react-dom-19/client`).
  - Aliased as `react-19-loader`.
- `web/src/reactOverride/react19Entry.ts`: `export default setupReactOverride(loaders)`. No top-level `await` (D15).
- `web/vite.config.ts`, for `build` and `serve` only, **never** `test`. `vite.reactOverride.ts` merges the override into the unchanged app config; test mode or `VITEST` returns that config without resolving unavailable aliases:
  - `resolve.alias`, as ordered exact regexes:
    - `^react$`, `^react/jsx-runtime$`, `^react/jsx-dev-runtime$`, `^react-dom$` and `^react-dom/client$` → the shims;
    - `^react-18…$` and `^react-dom-18…$` → `require.resolve` of the installed packages;
    - `^react-19-loader$` → `react19.cjs`.
    - Don't catch `react-router*`. `react-dom/server` is test-only, so it gets no shim.
  - A `resolveId` plugin (`enforce: "pre"`), also added to `optimizeDeps.rolldownOptions.plugins`. For importers inside the realpath of `react-19`/`react-dom-19`, it maps `react` → `react19-internal.cjs` and `react-dom` → `react19-dom-internal.cjs` (D16).
  - `optimizeDeps.include`: `react-19-loader`, `react`, `react/jsx-runtime`, `react/jsx-dev-runtime`, `react-dom`, `react-dom/client`.
  - `build.rollupOptions.input`: `{ index: "index.html", react19: "src/reactOverride/react19Entry.ts" }`, with `preserveEntrySignatures: "allow-extension"`.
- `transformIndexHtml` (`order: "post"`, build and dev) replaces exactly one canonical Vite entry `<script>` and fails closed on other markup or repeated entry URLs. It serializes the testable `inlineLoader.ts` and `reloadOnReact18.ts` functions into a content-hashed `assets/react-loader-<hash>.js`, so the tested logic is the shipped logic. The replacement contains:
  - `<link id="omnigent-app-entry" rel="modulepreload" crossorigin href="<entry>">`;
  - `<meta name="omnigent-react19-entry" content="<react19 entry>">`. It's a non-fetching carrier, and `_rewrite_web_ui_index` rewrites its `="./` URL for base paths like any other asset URL;
  - `<script type="module" crossorigin src="./assets/react-loader-<hash>.js">`. Its URL is built like the entry's, so the server rewrite and the `<base>` fallback treat it the same. Dev keeps it inline (no CSP there). The loader does this:
    - read both URLs from those elements, never from string literals. Resolve the `<meta>` URL against `document.baseURI`, not the loader's own URL;
    - if `window.__OMNIGENT_REACT_VERSION === 19`: import the 19 entry, check that its default export is a promise, and await it;
    - on error: if 19 is committed (`__OMNIGENT_REACT_OVERRIDE.version` starts with `19.`), reload on 18 and don't start the app; otherwise warn and continue on 18;
    - append a module script for the app entry and await both its load and `import(entry)`, so the document's load event waits for its graph. Both use the same URL and module map, so the app evaluates once; if either fails after commit, reload on 18.
    - Reload on 18 means writing the `sessionStorage["omnigent:react19-failed"]` marker and calling `location.reload()`. If the write throws, `location.replace` with `?react=18` instead.
  - In dev, the URLs are `/src/main.tsx` and `/src/reactOverride/react19Entry.ts`. The React Refresh preamble stays before the loader.
- `web/src/reactOverride/setupReactOverride.ts(loaders)`:
  - **Version selection:** if `window.__OMNIGENT_REACT_VERSION !== 19` → return.
  - **React already imported:** any override global already set → stay on 18 (warn; throw in dev). The HTML loader checks before fetching the entry; setup checks before and after awaiting its injected loaders.
  - **Loading `react`:** call `loaders.react()`, check `version.startsWith("19.")`, and commit its global.
  - **Loading the rest:** `jsx` must export `jsx`. `jsxDev` must export `jsxDEV` in dev; production React 19 has none. Both runtimes must share React's `Fragment`.
  - **Version checks after commit:** `dom.version` and `client.version` must equal `react.version`.
  - **Failure handling:** any throw before `react` is committed → return (18). After commit → the marker + reload path.
- Build check: a `generateBundle` plugin that fails the build if:
  1. a module under the realpath of `react-19`/`react-dom-19` lands outside the React 19 entry's graph;
  2. installed React 18 isn't in the app entry's static closure;
  3. a module of the installed `react`/`react-dom` is imported by anything other than a shim or a module of the same package. This catches any `react*` specifier without a shim;
  4. a 19-internal proxy is imported from outside the `react-19`/`react-dom-19` packages;
  5. the React 19 entry's graph contains React 18 code or a non-proxy shim;
  6. the React 19 entry's graph contains app modules;
  7. the React 19 entry is missing its `default` (setup promise) export.
- Lint: imports of `react-19*` and the proxies are allowed only in `web/src/reactOverride/**`.
- Unchanged: `web/src/main.tsx`, the embed (externals, D8), and the Electron overlay and server-selector builds (installed 18).
- Production code in PR 7 has no `REACT_PROBE_BREAK`-style diagnostic switches; the broken-config demos become test fixtures.
- Tests:
  - unit tests for `setupReactOverride` with injected loaders: fetch rejection, `react` mismatch, early import before and during the fetch, evaluation throw, DOM/client mismatch, and a throwing `sessionStorage` (→ `?react=18`);
  - a unit test of the inline loader (missing meta, missing export, app-entry failure before and after commit);
  - shims with `window` undefined;
  - the build check runs on every `vite build`, with a fixture test per rule.
  - a real build runs the emitted loader file on 18 and on 19 under a `<base>` prefix, and an E2E test starts the served app under `script-src 'self'`.

### PR 8: toggle (default 18)

- New `web/src/reactOverride/selectReactVersion.js`, a pure function inlined into `index.html` before module scripts via `transformIndexHtml`:
  - `?react=18` or the `sessionStorage` failure marker → 18. `?react=18` also stores `localStorage["omnigent:react-version"]="18"`.
  - `?react=19` → 19, and stores `"19"`.
  - Stored `"18"` → 18; stored `"19"` → 19. Both are checked before the server default.
  - `window.__OMNIGENT_REACT19_DEFAULT === true` (server-injected) → 19.
  - Storage writes are best-effort: if one throws, the URL parameter still decides that load.
  - Anything else, including exceptions → 18.
  - It sets `window.__OMNIGENT_REACT_VERSION`.
- Server default:
  - a frontend-visible flag `react19` (default off) in `omnigent/server/feature_flags.py`;
  - when on, `_SPAStaticFiles` / `_rewrite_web_ui_index` inject `window.__OMNIGENT_REACT19_DEFAULT=true`;
  - it must follow the repo feature-flag rules: read at the point of use (per HTML request), choosing between two precomputed `index.html` variants, not cached at startup;
  - this is a small in-memory/text change, so it needs no load gate;
  - mixed fleet: a missing injection means 18.
  - The server default can move to PR 9 if PR 8 should stay client-only.
- UI:
  - a ⌘K command "Use React 19 / Use React 18 (reload)" that stores `"19"` or `"18"`;
  - `web/src/components/RenderErrorBoundary.tsx` shows "Reload on React 18" when running on 19 (navigates with `?react=18`).
- Hold the document `load` event on the 19 path too. PR 7's loader appends the app module script only after the React 19 entry and setup resolve, so on 19 `load` can fire first (the default 18 path appends at once). Insert the React 19 entry as a module script as well, or record that `load` doesn't wait on 19.
- Deprecation note: name the release in which the 18 path is removed (D12).
- Tests:
  - a unit test of `selectReactVersion` over the input matrix (including stored `"18"` with the server default on), a throwing storage, and garbage values;
  - `tests/server/integration/test_app.py` and `test_base_path.py`: the injection with the flag on and off, and under a base path.

### PR 9 (later): default to 19

- Turn on the server default or the selector default, after running on 19 shows no problems.

### PR 10 (later): remove 18

- The installed `react`/`react-dom` move to 19.
- Delete the aliases, shims, proxies, React 19 entry and loader, HTML rewrite, build check, selector, error-boundary action, lint bans, the `react19` flag, the test hook and the `AGENTS.md` React versions section.
- Revisit `forwardRef` / `<Ctx.Provider>` usage.

## Order

```text
step 0 (done) ─┐
PR 4 (urgent, independent)
PR 1, PR 2, PR 3 (any order); PR 5 dropped
        └─> PR 6, PR 7 (either order) ─> PR 8 ─> … PR 9 ─> PR 10
```

- PR 6 and PR 7 can land in either order. Whichever lands first adds the `react-19`/`react-dom-19` aliases (D11).
- PR 6 needs PR 1–3 merged, so the suite is green on 19.

## Managed host follow-ups (outside this repo)

- After PR 4 syncs: no change needed for the host's React 19 opt-in.
- Recommended: browser E2E of the embed route with the host's opt-in on and off.
- Check whether the host's sync of `web/` carries PR 6's alias and test hook into its package manager setup, or needs a rewrite rule.
- Risk: the host's react-router (6.4.1) has never been validated on 19.

## Open questions

- Q1 (answered): `test.execArgv: ["--import", <absolute hook path>]`, default pool `forks` (F10).
- Q2 (answered): source `.cjs` files listed in `optimizeDeps.include`; no workspace package (F9).
- Q3 (answered): no `react-is` shim (D17, F6).
- Q4: Whether the four timing failures in PR 1 hide a product behaviour change.
- Q5: Whether the server default in PR 8 lands in PR 8 or PR 9.
- Q6: The removal version for D12.
- Q7 (code checked): the SPA server and iOS/Android shells do not set a script CSP or nonce; the server's auth `frame-ancestors` policy and extension-asset sandbox apply to other routes. Electron's local auxiliary pages have their own CSPs, not the served SPA. A deployment proxy may still impose a restrictive CSP. The loader is an external file, so `script-src 'self'` still starts the app (PR 7 E2E). Only the cosmetic `quiet-boot` script and the base-path injection stay inline; under such a CSP the base path needs a nonce or hash.
- Q8: Safari/iOS 15 and live dev-server HMR transport, not tested in step 0. Check them in PR 7's manual verification.
