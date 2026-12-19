# Omnigent Desktop (Electron)

A thin [Electron](https://www.electronjs.org) desktop shell around the
existing Omnigent web UI. It shows the **same** UI you get in a browser, but
adds native niceties:

- **OS-native desktop notifications** (via the main-process `Notification`
  API) when an agent finishes a turn (`running` → `idle`/`failed`), raises a
  new elicitation (asks for input), or a runner disconnects (`online` →
  `offline`). By default, a notification fires for any such event **except**
  the conversation you're actively viewing. On macOS, choose
  **Settings → Notifications → Always** to notify for that active
  conversation too. Sessions already settled at launch don't fire; only fresh
  transitions this client observes do. On a turn-end the notification body
  shows the **first few lines of the agent's final message** when they can be
  fetched (one best-effort `GET /items` call), falling back to a generic
  "Agent finished and is ready for your input." On macOS each notification can
  also **play a sound** — a system sound you pick in the **Settings → Notifications** page
  (see below). It's **off by default (opt-in)**: a fresh install stays silent
  until you turn it on, so the sound never surprises you.
  **Compatibility:** These controls require an updated macOS desktop app and
  web bundle. In developer mode the desktop app may connect to a server that
  serves an older web bundle; that bundle does not show these controls and keeps
  its existing focused-conversation suppression. Existing notification
  preferences are preserved.
- **Native attention cues.** Electron requests foreground presentation on
  macOS; whether a banner appears depends on macOS notification settings.
  The macOS dock icon only bounces while the app is unfocused; the taskbar frame
  on Windows/Linux only flashes for an unfocused window. When sound is enabled,
  the shell plays the chosen macOS sound via `afplay` in foreground and background.
  It explicitly silences the native toast to avoid duplicate audio.
- **Multiple windows** (**Server → New Window**, `Cmd/Ctrl+N`). Each window is
  an independent view, opening on the current window's URL so you can then
  navigate it to a different conversation and watch two side by side. A
  window can also be opened against a **different server** (see "Multiple
  servers" below). Notifications and the dock badge are app-wide (one badge
  for all windows); a notification click focuses the window that fired it.
- **macOS Managed Preferences for MDM-provided servers.** Administrators can
  publish an HTTPS `serverUrls` list in the `ai.omnigent.desktop` preference
  domain. The connect screen and in-app switcher show those choices under
  **Provided by your organization** without auto-connecting or preventing a
  manually entered server. See [Managed Preferences](docs/managed-preferences.md).
- **A dock / taskbar badge showing the number of unread sessions** at all
  times (macOS dock badge, Linux Unity launcher count, via
  `app.setBadgeCount`). A session becomes "unread" when it finishes a turn
  or asks for input while you're not actively viewing it, and is cleared the
  moment you view it. Runner disconnects notify but do **not** count toward
  the badge.
- **The standard native menu** (App / Edit / View / Window / Help) built from
  Electron's menu roles, so the usual text-editing shortcuts — Cmd/Ctrl-A,
  C, V, X, Z — work inside the webview's text fields. **Settings…** uses the
  native `Cmd+,` accelerator on macOS (`Ctrl+,` elsewhere) and routes the
  focused connected window through the SPA without reloading it. On macOS,
  **About Omnigent** opens a shell-owned modal showing the platform app and
  detected CLI versions; the CLI section points users to `omni update`.
  **Check for Updates…** in
  the Server menu opens the same modal and starts a check. **Update now** in the
  shell update prompt opens the modal, hides the prompt, and starts the download;
  the modal shows live progress and then offers **Restart to update**. Packaged macOS builds
  resolve the running app's native icon so the modal uses the current
  `Assets.car`/Liquid Glass appearance rather than the development PNG. Our other custom actions
  — **New Window**, **New Window on Different Server…**, and
  **Change Server…** — live in a dedicated **Server** submenu. On macOS a
  **Settings → Notifications** page controls when to notify, enables sound
  (off by default), and selects a macOS system sound. **Preview sound** plays
  the selection even when sounds are disabled. **Send test notification** requests
  a native notification; check visually whether macOS displays it.
  **Open macOS notification settings** opens the system
  settings for choosing banners or alerts. Preferences persist on this Mac and
  apply to all its windows.
- **Browser-style file drag-and-drop** works out of the box: Electron does
  not intercept file drops the way Tauri does by default, so dropping an
  image onto a text field reaches the web app's HTML5 drop handler with no
  extra configuration.
- **Microphone permission for voice dictation.** The composer's dictation
  button uses the Web Speech API plus a `getUserMedia` audio stream (the mic
  level meter). Both go through Chromium's permission layer, which in Electron
  asks the _embedder_ (us) rather than showing Chrome's prompt — with no
  handler wired, Chromium denies by default, so `recognition.start()` fails
  instantly with `not-allowed` and the button appears dead. The main process
  now wires `setPermissionRequestHandler` / `setPermissionCheckHandler` to
  grant the audio permissions, and on macOS calls
  `systemPreferences.askForMediaAccess("microphone")` lazily — on the first
  actual mic request (the user clicking dictate), not at app startup — so the
  OS-level mic gate is open too (packaged builds ship
  `NSMicrophoneUsageDescription`).

  > **Caveat — Web Speech does not transcribe in Electron.** Granting the
  > mic clears the _permission_ gate, but `SpeechRecognition` also depends on
  > Google's cloud speech backend keyed to official Google Chrome builds, which
  > Electron's bundled Chromium does **not** ship. Electron therefore uses the
  > **server-side dictation fallback** instead: when the connected server has
  > the `dictation` extra and models installed (`GET /v1/info` reports
  > `dictation_available`), a take streams audio to `WS /v1/dictation/stream`
  > and is transcribed on the server — no cloud, no Chrome dependency. See
  > `designs/server-dictation.md`. Without the server extra, macOS builds hand
  > the mic to macOS Dictation (the Edit > Start Dictation… action, via
  > `omnigent:start-system-dictation`), which types into the focused message
  > box. Windows and Linux builds offer no mic button at all: with no working
  > Web Speech backend, a button there could only fail with "Voice input isn't
  > available on this device."

## How it works (zero UI duplication)

The desktop app does **not** ship a copy of the server web UI. It bundles small
shell-owned pages for connecting to a server and native utilities such as the
About modal. On launch:

1. If no server URL is saved yet, it shows the setup page (one input +
   Connect). You enter your Omnigent server URL (default
   `http://localhost:8000`).
2. It persists that URL to the per-user app data dir (`settings.json` under
   Electron's `userData` path) and **loads the server's own origin**, where
   the server serves the real SPA (the production `web` build, the same
   bytes a browser would load).
3. On subsequent launches it skips the setup page and loads the saved server
   directly.

If the saved server fails to load (server down, DNS failure, TLS error), the
window falls back to the setup page with the error shown and the failed URL
pre-filled — the saved URL is kept, so Connect simply retries it.

Entering a plain-`http://` URL for a **non-local** host shows a warning first
(anyone on the network path can act as that server); a second Connect click
proceeds. `http://localhost:8000` connects with no friction.

Change the server later via the **Server → Change Server…** menu item, which
clears the saved URL and returns the focused window to the setup page.

Open another view with **Server → New Window** (`Cmd/Ctrl+N`). It clones the
focused window's current URL onto a new window against the same server, so two
conversations can be watched at once.

## Try the native browser on macOS

On macOS 26 or later with Xcode 27, Node.js development headers, CMake and mise installed, run these commands from the repository root:

```sh
bash web/electron/native/owl/build.sh
pnpm --dir web/electron dev --owl-browser
```

The development shell opens an AppKit browser window backed by the SDK's CEF host. Enter an HTTPS address or use **File → Open Current Page in Native Browser** from a user-owned browser pane. Each preview window has its own ephemeral profile. Closing the window shuts down its host. Conversation tabs and agent browsing continue to use Electron. The preview is available only in an unpackaged Mac build.

To use OWL inside the conversation pane, launch the same build with `--owl-browser-tabs`. Open a chat link or ask an agent to open a public HTTPS page. Both use the existing tab controls and share a temporary browser profile within the conversation. Conversations that need local-preview access or a system proxy use Electron when their first tab opens. Chrome cookie import and Design Mode are available in Electron tabs. To package the experimental backend, build the native host first and set `OMNIGENT_BUILD_OWL_TABS=1` when building the macOS Electron app. The launch flag defaults to off.

## Databricks sign-in and embedded-auth rollback

HTTPS Databricks workspace and account URLs use **system-browser OAuth** by
default. Databricks Apps (`*.databricksapps.com`), localhost, and other servers
keep their existing authentication behavior; the workspace session bridge is
not used for them.

The desktop completes browser sign-in and creates a DBAUTH cookie before loading
the workspace. It renews the cookie before its known expiry and on cookie removal.
If the workspace rejects the session, login requests are blocked while the shell
tries silent renewal. Missing credentials, failed renewal, unavailable OAuth,
and cancellation lead to the shell's connect/retry screen—not embedded workspace
SSO. Failed connections stay blocked through the selector handoff so a late login
redirect cannot replace it. Connect reuses stored credentials and opens the
system browser only when they can't sign in. Credentials are stored per
workspace, so an account URL that names its workspace (`?o=<workspace id>`)
reuses the credentials of the workspace it reached last time; without `?o=` it
runs the account sign-in and workspace picker. To use another account, choose
**Server → Sign Out of Server** (or **Sign out of <workspace>** in the server
picker at the bottom of the sidebar, on servers whose web app includes it): it
forgets the stored OAuth token, clears DBAUTH, and returns every window on that
workspace to the connect screen, so the next Connect signs in through the
browser. Saved-server launches, additional windows, server switches, and deep
links use stored credentials without opening a browser automatically.

When the workspace is briefly unreachable (a VPN reconnecting after wake, an IP
access list refusing this network, or HTTP 5xx/429), the window keeps its page
under a **Reconnecting to Databricks…** overlay and retries every 5s for a minute,
then every 10s for another. After that, an unreachable or IP-blocked workspace
keeps retrying every minute until it answers; HTTP 5xx/429 stops there. Attempts
wait while the Mac is offline without counting, and waking or unlocking the Mac
starts the 5s retries over. Cancel, or running out of retries, returns to the
setup page with the reason.

For the packaged macOS app, explicitly roll back to embedded Databricks sign-in:

```bash
# Quit Omnigent first, then set the preference and reopen it.
defaults write ai.omnigent.desktop DatabricksBrowserAuthEnabled -bool false
```

This selects the entire legacy lifecycle: no browser OAuth, no OAuth-based cookie
renewal, and the existing embedded login/return-banner behavior. It is not a
fallback after a browser-auth failure. The preference is read once per process;
restart the app after changing it. It does not delete saved credentials.

To restore browser authentication, quit Omnigent and remove the override:

```bash
defaults delete ai.omnigent.desktop DatabricksBrowserAuthEnabled
```

An explicit `-bool true` also enables browser authentication. Unset defaults and
non-macOS platforms use browser mode. Development Electron uses its own bundle's
NSUserDefaults domain, not the packaged app's `ai.omnigent.desktop` domain.

### Manual verification

The classic Connect screen shows a spinner with **Connecting…**, then
**Authenticating…** during browser OAuth. Its trailing **×** button cancels the
window's current attempt, closes the local callback listener/picker, and stops
pending authentication requests. The URL stays entered for retry; late responses
cannot navigate the window. The external browser tab may remain open—Cancel does
not sign you out of that browser. The experimental React selector is unchanged.

You can exercise the classic button states, cancel, and retry without Databricks
configuration:

```bash
node --test web/electron/test/setup_connect.test.js
node --test --test-name-pattern='interactive OAuth cancellation' web/electron/test/databricks-oauth.test.js
```

- Run `just electron-dev`, use **Server → Change Server…**, and connect to an
  OAuth-enabled Databricks test workspace. Complete system-browser sign-in and
  confirm the desktop opens Omnigent. Terminal output must include
  `databricks session: signed in to ...`; merely reaching a login page is not success.
- Before completing browser sign-in, click the trailing **×** beside
  **Authenticating…**. The form should immediately return to Connect with the
  same URL. Retry once and confirm that an old attempt cannot change the new
  attempt's loading state or navigate the window.
- Under **Debug → Authentication**, use **Simulate Session Expiry** to
  clear DBAUTH without forcing a page reload. The existing cookie lifecycle
  handles normal recovery in the background; it must not display workspace/IdP
  login or the return banner. Removal affects windows sharing that session.
- **Simulate OAuth Token Expiry** only marks the focused workspace's cached
  access token expired. It does not request a refresh or reload the page.
- **Invalidate Cached Refresh Token** removes the refresh token from that
  workspace's local cache. It leaves the access token intact, makes no request,
  and does not revoke the grant at Databricks.
- To exercise the sign-in-required path, invalidate the cached refresh token,
  expire the access token, then simulate session expiry. The first two actions
  do not force renewal; the last triggers normal recovery, which should return
  to the shell's Connect screen because no usable OAuth grant remains locally.
  Normal runtime renewal is unchanged. All three actions are dev-build-only;
  token actions require a connected Databricks workspace in browser-auth mode.
- Test unavailable OAuth and cancel the account workspace picker: the shell
  should offer Connect/retry without loading embedded SSO.
- Build with `just electron-build` and open the packaged app. Verify account-first
  sign-in shows a working workspace picker. Apply the macOS rollback preference,
  restart, and verify embedded sign-in works without opening the browser. Remove
  the preference and restart to verify browser-only behavior returns.

### Databricks authentication diagnostics

For a customer report, reproduce the problem and choose **Server → Export
Diagnostics…**. This works in packaged builds without Developer Mode or a
terminal. It saves a bounded JSON Lines file (current log plus two rotated
files, up to 3 MiB) from Electron's per-user logs directory, including desktop
connection and authentication milestones. On macOS the directory is under
`~/Library/Logs/Omnigent/` (or `Omnigent Dev` for development). This is an
application log, **not** the macOS Unified Log or a collection of system-wide
logs. The export excludes renderer console, CLI/server output, cookies and token
stores; it does not include server-side diagnostics. The native Server menu is
available even if the app is stuck on the connect screen.

For development, `just electron-dev` still prints `[omnigent] databricks`
lines in the terminal. Launching a packaged executable from a terminal also
shows its stdout/stderr. No extra logging flag is required.

The logs identify the selected mode, public OAuth client ID, requested scopes,
whether a client secret is configured (not its value), token-exchange status,
account/workspace routing, bridge redirects, final response phase/status, and
cookie counts. Backend error codes and request IDs are included when available.
Tokens, cookie values, client secrets, authorization codes, PKCE verifiers, full
callback URLs, and raw response bodies are not logged. Token and account-API
requests never follow redirects, so a 3xx from those endpoints is reported as a
failure rather than carrying the grant or bearer to another destination. Workspace and client IDs
are still deployment metadata; review and redact those before sharing logs
publicly. The exported file records only approved fields (origin, phase,
outcome, selected error codes, HTTP status and request ID), rather than copying
all terminal output. OIDC diagnostics distinguish existing sessions, silent
refresh, browser sign-in, token exchange and rejection/recovery. If an auth
failure needs server-side context, correlate its request ID with the server's
logs separately.

- `bridge response` with `phase: 'session-create'` means the status came from
  `/auth/session/create` itself, before following a redirect.
- `phase: 'workspace landing'` means the bridge redirected and the status came
  from the destination page; it is not a rejection from the session-create endpoint.
- For a direct `403 PERMISSION_DENIED`, give the request ID and custom client ID
  to the workspace administrator to check the denial reason (client enablement,
  token scope, or workspace permissions). Do not infer the cause from status alone.

## OIDC sign-in through the system browser

Omnigent servers that sign in with OIDC (`OMNIGENT_AUTH_PROVIDER=oidc`) open
their identity provider in your **system browser**, not inside the app window.
Google sign-in (which rejects embedded browsers), passkeys, password managers,
and the browser's existing IdP session all work there.

Before loading a server, the shell reads its unauthenticated
`/.well-known/omnigent.json` manifest. Only `auth.mode: "oidc"` switches to
browser sign-in:

| Server                                                     | Sign-in                                         |
| ---------------------------------------------------------- | ----------------------------------------------- |
| OIDC                                                       | System browser (below)                          |
| Accounts (username + password)                             | Unchanged: the server's own form, in the window |
| Header mode, custom providers, no auth                     | Unchanged                                       |
| No `auth` in the manifest (older servers, subpath proxies) | Unchanged: in the window                        |
| Databricks workspaces, accounts, and Apps                  | Unchanged: detected by URL, manifest not read   |

- **Connect** opens the browser at the server's `/auth/login` with an RFC 8252
  loopback redirect (`http://127.0.0.1:<random port>/callback`) and a PKCE
  challenge. After you sign in, the server sends the browser back to that
  loopback with a one-time code, and the shell exchanges the code and its
  verifier at `POST /auth/native-token`. The code only reaches this machine and
  is useless without the verifier. The shell installs the returned session as
  the server's own session cookie, confirms `/v1/me` accepts it, and brings the
  window to the front. If the existing session is still valid, or the stored
  refresh grant renews it, Connect doesn't open the browser at all.
- **Launch, New Window, deep links, and server switches** reuse the session or
  renew it silently from the refresh grant (`POST /oauth/token`). They never
  open the browser. If nothing can renew it, the window returns to the connect
  screen with the reason (session expired, ended by the server, sign-in
  required).
- **While connected,** the shell renews the cookie before it expires and when it
  is removed. The web app's own redirect to `/auth/login` is stopped before it
  can reach the IdP; the shell renews and reloads the page you were on.
- **Sign out** (the web app's `/auth/logout`, **Server → Sign Out of Server**,
  or **Sign out of <server>** in the sidebar server picker) is handled by the shell: it revokes the refresh
  grant, clears the session cookie, and shows the connect screen for every
  window on that server. Your browser stays signed in to the
  IdP, so the next Connect may finish without a prompt.
- **Cancel** (the × beside **Authenticating…**) stops the attempt and the
  loopback listener. A browser tab that finishes later reaches nothing.

The refresh grant is stored per server in `~/.omnigent/oidc_tokens.json`,
encrypted with the OS keychain (`safeStorage`). Development builds also offer
**Debug → Authentication → Simulate Session Expiry** (clears the session cookie;
the lifecycle renews it) and **Invalidate Cached Refresh Token** for OIDC
windows.

### Manual verification

Run an OIDC server (for example `deploy/docker` with Keycloak, or any IdP whose
sign-in has a passkey step), then `just electron-dev`:

1. **Server → Change Server…**, enter the server URL, and select **Connect**.
   The setup page shows **Authenticating…**, your browser opens the IdP, and
   after sign-in the browser tab says "Return to Omnigent". The app comes to the
   front, signed in. The IdP page never appears inside the app.
2. Select the × during **Authenticating…**: the form returns to Connect. Retry
   works.
3. Quit and relaunch: the app opens signed in without a browser.
4. **Debug → Authentication → Simulate Session Expiry**: the app keeps working
   (the cookie is renewed silently).
5. **Invalidate Cached Refresh Token**, then **Simulate Session Expiry**, then
   reload: the connect screen says "Sign in to <host> to continue."
6. Sign out from the app's settings: the connect screen opens without a message.
   Relaunching doesn't sign you back in.
7. An accounts-mode server and `http://localhost:6767` (header mode) still sign
   in exactly as before.

## Debugging a packaged macOS build

Developer Tools are disabled by default in the production app. To opt in, quit
Omnigent, set its macOS user default, and reopen it:

```bash
defaults write ai.omnigent.desktop DeveloperMode -bool true
```

The packaged app then exposes **Debug → Authentication** session/token
simulations, **Debug → Custom Request Headers…** and **Debug → Developer Tools**. To turn production debugging off
again, quit Omnigent and remove the override:

```bash
defaults delete ai.omnigent.desktop DeveloperMode
```

### Custom request headers

**Debug → Custom Request Headers…** adds headers of your choice to every request
the app's windows send to the server they are connected to, including WebSocket
handshakes. Use it when a deployment's ingress reads a header to pick the
instance that serves a request. The menu item shows how many headers are active.

- Only requests to a connected server carry the headers. Requests to other sites,
  and requests from the CLI, the host and its runners, do not. To add headers to
  those, set `OMNIGENT_DATABRICKS_EXTRA_HEADERS` for the CLI.
- The headers are saved in `settings.json` as `custom_request_headers` and are
  ignored whenever the Debug menu is off.
- `Authorization`, `Cookie` and the headers the network stack owns (such as
  `Host`, `Origin`, `Accept-Encoding`, and any `Sec-` or `Proxy-` header) cannot
  be used.
- A change applies to new requests. Reload the window to reconnect connections
  that are already open.

Development (`pnpm --dir web/electron dev`) builds keep Developer Tools enabled
without this preference. The override is intentionally macOS-only and does not
relax production update security checks. It covers the windows only: the
production app's main process accepts no debugger (see
[What a packaged app refuses to run](#what-a-packaged-app-refuses-to-run)).

The native enhancements live on the web side in
[`../src/lib/nativeBridge.ts`](../src/lib/nativeBridge.ts). It detects the
Electron shell at runtime (the preload exposes `window.omnigentDesktop`
with `kind: "electron"`) and routes notifications/badge through the IPC
bridge; in a plain browser it falls back to the Web Notifications path. So the
one `web` bundle works both in a browser and under Electron.

## Architecture

```
electron/
  package.json             # Electron + electron-builder deps and build config
  src/main.js              # main process: window, settings, menu, IPC, badge, notify
  src/preload.js           # contextBridge: window.omnigentDesktop + omnigentSetup
  src/about_window.js      # shell-owned About modal + guarded update IPC
  src/about_preload.js     # narrow contextBridge for the About modal
  src/managed_preferences.js # read/validate macOS MDM server choices
  src/find_preload.js      # contextBridge for the find bar: window.omnigentFind
  src/browserViewRegistry.js  # per-conversation WebContentsView registry (browser pane)
  src/browserViewBounds.js    # CSS-px → window-DIP bounds conversion (browser pane)
  src/browserIpc.js           # omnigent:browser-* IPC handlers (extracted from main.js)
  src/chromeCookieStore.js    # Chrome cookie import for the browser pane
  src/loopback-oauth.js       # RFC 8252 loopback listener shared by browser sign-ins
  src/oidc-credentials.js     # OIDC loopback sign-in, refresh, and revoke
  src/oidc-auth.js            # OIDC window session lifecycle (cookie, renewal, sign-out)
  setup/index.html         # the bundled "connect to server" setup page
  about/index.html         # bundled About UI opened from the macOS app menu
  find/index.html          # the bundled find-in-page bar (Cmd/Ctrl+F)
  icons/                   # app icons
  docs/managed-preferences.md # MDM configuration reference
```

Native niceties beyond notifications/badge: a right-click context menu
(cut/copy/paste, spelling suggestions + Add to Dictionary, Copy Link
Address), window size/position persistence across launches, and
find-in-page (**Edit → Find…**, `Cmd/Ctrl+F`) — a small bar anchored to the
window's top-right corner; Enter / Shift+Enter step through matches, Esc
dismisses.

- **Main process** (`src/main.js`) owns settings persistence, window
  creation, the application menu, permission handling (microphone), and IPC
  handlers for the badge and notifications (`normalize_url`, `change_server`,
  navigate-to-server, New Window).
- **Preload** (`src/preload.js`) is the only bridge between the remote
  (untrusted) SPA and the main process. It runs with `contextIsolation` and
  exposes a tiny, serialization-safe API via `contextBridge` — never raw
  `ipcRenderer` or Node.
- **Security posture**: `nodeIntegration: false`, `contextIsolation: true`.
  `window.open` / `target=_blank` links are opened in the user's real
  browser, not chromeless Electron windows — with one narrow exception,
  **OAuth sign-in popups** (next bullet). Non-web schemes (`vscode://`,
  `ssh://`, …) launch an OS protocol handler with page-controlled
  arguments, so they prompt for consent first — showing the requesting
  origin and the full URL — with an optional persisted "always allow this
  scheme from this server". Beyond that, each window is
  **pinned to the one server origin the user explicitly connected it to**,
  and that pin — not navigation — is the trust boundary:
  - Navigation is deliberately _not_ restricted: servers may sit behind
    auth that redirects through external identity providers, so a window
    can legitimately visit foreign origins mid-login.
  - Instead, every privileged IPC handler verifies its sender frame.
    `notify` / `setBadgeCount` only work when both the calling frame _and_
    the window's top-level page are on the pinned origin (so a pinned-origin
    iframe embedded in a hostile page gets nothing); the setup bridge
    (`omnigentSetup`) only works for the bundled setup page itself, so a
    server page can never read or silently re-point the saved server URL.
    Foreign pages get an inert bridge.
  - The microphone permission grant is likewise scoped: only the audio set,
    only for pages on an origin some window is pinned to, and only when the
    requesting page is the top-level page — everything else is denied.
- **OAuth sign-in popups**: the workspace UI's OAuth flows (connect an MCP
  service, Catalog Explorer connections) hand the authorization code back
  via `window.opener.postMessage` plus a nonce in the opener's
  `localStorage` — both exist only in a real, same-profile child window,
  so sending these popups to the external browser strands the code and the
  sign-in fails. A `window.open` is therefore allowed as a real child
  window only when **all** of these hold (`src/popupPolicy.js`): it is
  popup-shaped (explicit width/height features), the opener window is
  pinned and currently _on_ its pinned origin, and the target is `https`
  on the pinned origin itself, a well-known OAuth authorization host
  (github.com, accounts.google.com, slack.com, mcp.atlassian.com,
  auth.atlassian.com, login.microsoftonline.com, salesforce.com), or
  hand-listed in `settings.json` under `popup_allowed_origins`. The child
  is hardened (`hardenOauthPopup`): it never gets the shell preload (a
  no-op `popup_preload.js` instead), runs sandboxed, shows the **current
  host in its title** on every navigation (the page can't control the
  prefix), and cannot open popups of its own. It is never entered in the
  shell's window registry, so it gains none of that registry's privileges
  — its only grant is the auth-surface localhost trust described below
  (sign-in chains run IdP device-trust checks, e.g. Okta FastPass, inside
  the popup). The shell also strips `Cross-Origin-Opener-Policy` from
  main-frame responses inside these popups (and only there): a COOP:
  same-origin hop — slack.com's sign-in pages serve one — would sever
  `window.opener` mid-flow, which both kills the code hand-off and makes
  the opener misread the popup as closed, so first-time sign-ins fail
  while retries succeed. Custom providers on other domains fall back to
  the external browser; add their authorization origin to
  `popup_allowed_origins` to sign in without leaving the app:

  ```json
  { "popup_allowed_origins": ["https://sso.my-git-host.example.com"] }
  ```

## Embedded browser pane

The desktop shell hosts an **embedded browser pane**: a real Chromium page the
user can drive (URL bar + toolbar), point-and-prompt in design mode, and sign in
with cookies imported from the local Chrome profile. This PR
covers that user-facing pane plus the Electron/renderer plumbing; the
agent-facing builtin `browser_*` tools (navigate / snapshot / click / type /
screenshot) that can also drive the pane land in a separate PR. A
webview/iframe can't provide screenshots, arbitrary in-page JS, or cross-origin
navigation, so each browser is a native Electron **`WebContentsView`**
positioned over a placeholder `<div>` the SPA measures — not an in-page element.

```mermaid
sequenceDiagram
    participant A as Agent (runner — any host)
    participant S as Omnigent server
    participant R as Renderer / BrowserPane (this PR)
    participant V as WebContentsView (local Chromium)

    Note over A,S: browser_* tools ship in a separate PR
    A->>S: browser_navigate / click / snapshot …
    S->>R: browser.action_request (SSE, on the session stream)
    R->>R: claim the action (single-winner token)
    R->>V: drive via IPC (navigate / capture / …)
    V-->>R: result (URL, snapshot, screenshot)
    R-->>S: POST action result + claim token
    S-->>A: result JSON (or clean timeout)
```

### Browser previews on this machine

Sessions running on this desktop machine can open HTTP(S) `localhost`,
`127.0.0.1`, `[::1]`, and `*.localhost` subdomains such as
`spog.dev.localhost` through the address bar, opted-in chat/file links, and
the agent's browser tools. Start the app locally, open **+** > **Browser**,
and enter its URL. `localhost` and its subdomains always name the desktop
machine; the page still receives the subdomain in its `Host` header.

Main verifies this machine's current host identity and a live host daemon
record enrolled with the window's server. That enrollment is the trust boundary:
the server can already launch code here. The session host ID only routes the
request. Both an updated desktop and web bundle are required; older web bundles
remain public-only without destroying existing public views.

Eligibility is granted at navigation and re-checked at every navigation and agent
read/action. Local identity/enrollment results are cached per host/server pair for
at most one second measured with a monotonic clock, so these checks can use
enrollment information up to one second old. A failed check revokes access before
clearing the previous document; access stays revoked if clearing fails. Request
and redirect checks use the in-memory grant and window trust gates, keeping disk
reads off the request path.

Other remote and unknown sessions have public-only **document** access. Use a
public preview URL or your regular browser.

Eligibility is per view: a public page in an eligible view can frame loopback
documents too. A `*.localhost` request is sent only on a direct route and must
connect to a loopback address. Chromium already sends these names around
ordinary system and PAC proxies; a proxy rule that removes that bypass
(`<-loopback>`) leaves the page blank. Private networks,
link-local/metadata addresses, `0.0.0.0`, trailing-dot or empty-label forms
such as `app.localhost.`, and DNS aliases resolving to loopback remain blocked.
Normal TLS, CORS, authentication, and local-network permission rules still
apply.

Hide/reopen the Workspace or switch tabs to retain a page without reloading.
Closing the tab destroys it. User-created Browser tabs are separate from the
session's agent browser view and are not targeted by the agent relay.

### Previews from hosts reached over SSH

A session on a remote host can open localhost previews after the desktop
proves the host's SSH destination and the user grants access. Existing
destinations from **Connect over SSH** or token-checked file access can be
used directly. For a new destination, the web app supplies a route hint from
the host list, and the consent dialog explains the read-only SSH check.
Only after **Allow** does main run `omnigent host status --server ... --json`
over SSH. It requires one online daemon with the session's exact host ID and
selected server/workspace before recording the destination. It never starts
a daemon or signs in (`src/sshPreviewIdentity.js`, `src/sshPreviewHosts.js`).

When such a session first opens a localhost page (address bar, link, or
agent), a shell-owned dialog names the destination and asks whether its
sessions may access this computer's localhost ports, including forwarded ones.
**Allow** opens the page after any required verification; **Not now** keeps
that host's localhost pages blocked until Omnigent restarts. The answer lasts
for this app run and only while the host's recorded destination is unchanged
(`src/sshPreviewHosts.js`). Failed verification also stays blocked until restart.
Agent screenshots, snapshots, clicks, and typing revalidate the session host;
moving the session to a different host revokes the old page's privileged access.

`localhost` still names this computer, so forward the app's port first, for
example with `ssh -N -L 127.0.0.1:5173:127.0.0.1:5173 <destination>`.
This grants access to all permitted loopback ports, not only the forwarded
port; it does not establish forwarding or prove the local endpoint's owner.
The loopback rules above still apply. This path is available on macOS and
Linux. New web bundles check the optional `sshLocalhostPreview` capability;
older shells keep their existing behavior.

### Agent previews on Arca

The verified Arca exception also applies to the address bar and chat/file links.
The remote app's port must be forwarded to the desktop first.

On a managed server with the managed features enabled, an Arca session's agent
can open and inspect an app through a forwarded port using the existing browser
tools and tool approval or autoapproval policy.
Provide the actual forwarded URL to the agent; its local port may differ from
the app's remote port. Omnigent does not establish or verify forwarding or
prove that the local endpoint belongs to the Arca host.

The desktop captures the remote daemon's exact host ID during its existing
Arca connect flow, including when the daemon is already running. Only a
source session on that host, or a subagent inheriting that host, is eligible.
An older CLI or an unrecognized, failed, or missing identity leaves localhost
navigation denied; the remembered host-picker label alone does not grant it.
Eligibility is scoped to the selected server/workspace, not all sessions on
the server.

After restarting the desktop, launch-time auto-connect restores this identity
for users who opted into it. Otherwise, the first loopback preview request with
a remembered Arca host offers the shell-owned reconnect console and returns the
denial immediately; nothing runs until the user confirms, and the agent retries
after recovery finishes. Concurrent retries share the same prompt or run.
Opted-in recovery stays silent only when the remembered and source hosts match;
a mismatch requires consent and is offered only when the host list identifies
the source as Arca, so an incorrect remembered host can be recaptured and
corrected without prompting from sandbox sessions. Both paths verify that the
captured host ID matches the source session. Consent or auto-connect opt-in, the
captured identity check, and the agent-context gate remain the trust boundaries.
A decline briefly suppresses repeat prompts, while failed runs remain retryable.
**Run on Arca** is hidden for an online remembered host only when the desktop
advertises preview recovery; older shells keep the action visible.

The exception covers HTTP(S) `localhost`, `127.0.0.1`, `[::1]`, and
`*.localhost` subdomains, including redirects and links that would open a new
window (which stay in the same pane).
Other loopback addresses, private-network and metadata destinations, hostnames
that resolve to any of them, and non-web schemes remain restricted. Existing
tool approvals are unchanged; whether a tool call asks for approval depends on
the harness and its policy.

### Agent previews on trusted remote hosts

Sessions on a remote host can open localhost previews once the user explicitly
trusts that host. The first time such a preview is blocked, the desktop asks
in a native dialog whether to trust that host; trusting writes the entry and
retries the preview. A decline holds until the desktop restarts, so a retrying
agent cannot keep asking. Trusted hosts can also be listed, added, and removed
in Settings > General > Trusted remote hosts. Settings shows only the connected
server's entries, and adding a host there requires the same native confirmation.

Trust is stored as `trusted_remote_hosts` in the desktop's `settings.json`,
preserving any other settings:

```json
{
  "trusted_remote_hosts": [{ "server_url": "https://server.example.com", "host_id": "abc123" }]
}
```

The file lives in the desktop user-data directory: on macOS,
`~/Library/Application Support/Omnigent/settings.json`; on Linux,
`~/.config/Omnigent/settings.json`; on Windows, `%APPDATA%/Omnigent/settings.json`.
Development builds use `Omnigent Dev` instead of `Omnigent`. Hand-editing it
remains the fallback: save the file and retry the preview; restarting is
unnecessary. A denied agent loopback preview gives the exact entry to add.

`server_url` is the resolved server URL after sign-in and `host_id` is that session's
host ID. This grants sessions on that host access to permitted desktop localhost URLs across ports, including
agent inspection and interaction. Only add hosts you trust with that access.

Trust is scoped to one server and host ID. A host id is stable across restarts
and relaunches, so a grant normally needs no renewal; only a brand-new host
registration, a deleted host config, or a reset host id needs a new entry. If
the host identity does change, the old entry no longer matches and trust
lapses. Removing the entry blocks future requests and revokes agent access
to the loaded page on its next operation. Both the desktop and server's web app
must support this feature; older web apps cannot use the grant.
The remote app's port must already be forwarded to the desktop; Omnigent does
not establish or verify forwarding. The URL restrictions described above still
apply.

### SSH file access

The first time a server suggests an SSH destination for a host with no recorded
one, the native dialog asks before the desktop reads the host's files over SSH.
**Allow** covers every host and destination that server suggests from then on;
another server is asked for itself. Allowed servers are saved in
`ssh_file_access_servers` in the same `settings.json` as above. Remove a server
from that list to be asked again on its next new destination, with no restart
(if saving the Allow failed, it lasts until the app quits). Hosts whose
destination is already recorded keep it; to forget those too, quit the app and
delete `ssh-hosts.json` in the same folder.

### Local network permission

Sites in the embedded pane can ask for **local network access**, including
loopback services such as Okta Verify. A compact, Chrome-style popover beneath
the browser toolbar names the requesting origin and offers three choices:

- **Allow once** — for this site visit in this browser. Survives reloads and
  same-origin navigation; expires on leaving the site or closing the pane.
- **Always allow** — remembers this exact origin across all conversations and
  app restarts.
- **Deny** — blocks this permission for the origin across conversation browsers
  and app restarts.

Closing the popover, pressing Escape, or clicking outside dismisses the request
without saving a decision. The UI is a bundled, sandboxed child window, not
part of the visited page or server SPA; only its own main frame can submit a
choice. Only the visible, active pane can open a new prompt. Existing **Allow
once** and **Always allow** grants remain effective while the site is
backgrounded, matching Chrome's permission behavior. HTTPS sites and HTTP
loopback pages can request access; subframes cannot independently request it.

Electron's permission-check API returns only allowed/denied, not Chrome's
"prompt" state. For query-first sign-in flows, the popover includes a short
reload hint and either allow button reloads the page to retry. If a background
page already stopped its sign-in flow, bring its pane into view and reload.

Saved choices live in `settings.json` under `browser_local_network_permissions`
(origin → boolean). To reset a saved choice, quit the app, remove that origin's
entry, and reopen it. These choices do not change cookie/storage isolation or
the shell's own sign-in window policy. Camera, microphone, notifications, and
other browser permissions remain denied.

This controls Chromium's local-network permission answers, **not a network
firewall**: Electron versions may not gate every local-network fetch on this
permission. Approval does not bypass CORS, TLS certificate validation, or the
browser navigation policy. A helper that rejects this origin through its own CORS
policy must be configured to allow it; the pane does not rewrite those headers.

### Security keys

Electron draws no WebAuthn UI, so a sign-in page waiting on a security key
would otherwise sit with nothing on screen. On macOS and Linux, a preload in
each pane page reports its WebAuthn requests, and the same popover window then
tells the user to insert and touch their security key. It also says built-in
biometrics and saved passkeys are unavailable (see
[Passkeys](#passkeys-webauthn)). **Open in browser** hands the current page to
the default browser; on macOS the popover also points to the cookie button.
The popover closes when the request finishes or fails, or when the page navigates.
It waits until the pane is visible and returns if the pane is hidden or covered
while the request still waits. Clicking elsewhere leaves it open. Once the user
closes it or presses Escape, it stays closed until the page makes a new request.
Only requests from the top-level page are observed; requests inside iframes
do not open the notice. Conditional (autofill) requests do not open it.
Options with accessor-backed `publicKey` or `mediation` properties also bypass
observation so the preload does not evaluate page getters a second time. Those
requests still run through Chromium, but they do not open the notice.
For observed requests, tracking completion marks rejected promises as handled,
so the page does not receive an `unhandledrejection` event for them. Callers
still receive the original rejected promise.
Windows already shows its own WebAuthn dialog, so the shell skips this notice
there.

### Browser implementation

The browser runs on the user's machine (a native `WebContentsView`); the agent —
which may run on a different host — drives it purely by messages: an action
request fans out over the session stream, the renderer claims and executes it
against its local Chromium, and the result is posted back. Every renderer navigation,
including the address bar, chat links, and agent actions, enforces this policy.

**Pieces:**

- `src/browserViewRegistry.js` — a per-**conversation** `Map` of
  `WebContentsView`s (cap 20). `setActive` attaches one view to the host window
  and **detaches (does not destroy)** the previous one, so a background
  conversation's page keeps running when the user switches away; views are
  destroyed only on explicit close or window teardown. Each child view keeps
  `nodeIntegration:false, contextIsolation:true, sandbox:true`.
  Page-initiated `window.open` / `target=_blank` never spawns a window: an
  http(s) target navigates the same view in place (still allowlist-checked on
  a policy-enforced view). A Cmd/Ctrl- or middle-clicked link instead opens a
  new background Browser tab in the same session when the loaded UI declares
  support (`browser-open-tab`). Right-click offers "Open Link in Browser" /
  "Copy Link Address".
- `src/browserUrlPolicy.js` — the browser navigation policy: http(s) only, and
  no private, link-local, metadata, or other non-public address in
  any literal form, except loopback names for eligible views. A
  hostname is resolved through the view's Chromium session and refused if it
  does not resolve or any address is non-public. `main.js` also applies the
  policy to every HTTP(S) and WebSocket request of a policy-enforced view through
  `webRequest`, including frames, `<object>`/`<embed>`, scripts, styles, images,
  media, and fetch/XHR. Worker network requests use the owning view's policy;
  requests without a registered view use the most restrictive owner in the
  partition, or public-only access if no owners remain. A never-navigated blank
  tab makes sibling service-worker requests public-only until it navigates
  with an eligible context. Every guarded request to a named host resolves DNS
  through its partition before sending, including GET/HEAD subresources and
  WebSockets. IP literals use the URL check without DNS. Loopback names
  (`localhost`, `127.0.0.1`, `[::1]`, and `*.localhost`) remain available to
  eligible Arca and this-machine sessions without DNS. A `*.localhost` request
  is cancelled before sending unless the partition's proxy lookup returns
  `DIRECT` alone, and its response must come from a loopback address on a
  route that is still direct, since a local proxy also answers from loopback.
  Enforcement cancels requests and
  keeps the view open.
  Guarded HTTP requests skip cache reads to obtain connected-address metadata;
  a response whose address is missing
  or non-public (a DNS answer that changed after the check) is cancelled,
  unless that address belongs to a configured proxy. Skipping cache reads adds
  network round trips and may increase latency and bandwidth. WebSocket upgrades
  can omit the connected IP; those repeat the partition DNS check at the 101
  response. This is not connected-IP verification and cannot rule out a DNS
  change between check and connection. An IP-less `*.localhost` upgrade
  repeats the direct-route check instead, because Chromium pins those names to
  loopback and only a proxy could route them elsewhere. The route lookup uses
  the WebSocket's own `ws:`/`wss:` URL, because Chromium can pick a different
  proxy for it (an `https=` rule) than for plain HTTP. Limits: a DNS
  change between preflight and connection can still send a request to a private
  address; the HTTP response check prevents the page from reading its response.
  Pages restored from the back-forward cache and navigations answered by a service worker make no
  request these hooks see. Electron reports the connected IP but not its port
  or whether a proxy was used, so when an internal proxy with a `DIRECT`
  fallback is down and the destination rebinds to that proxy's IP, a direct
  connection to another port there is accepted; failing closed would block
  agent browsing through such proxies. For a proxied request, the reported IP
  belongs to the proxy, not the destination it fetched; destination enforcement
  therefore also depends on the proxy's own policy. Preflight still requires
  successful local destination DNS for every named host,
  so proxy-only DNS configurations are not supported. Classification conservatively excludes all of `2001::/23`,
  including the global exceptions recognized by the Python policy.
- `src/browserViewBounds.js` — converts the placeholder's renderer CSS pixels to
  window device-independent pixels (they diverge after `Cmd+/Cmd-` zoom).
- `src/main.js` — instantiates one registry **per shell window** and injects it
  (plus the `isPinnedOriginSender` trust gate) into `registerBrowserIpc(...)`.
- `src/browserIpc.js` — the whole `ipcMain.handle('omnigent:browser-*')` surface,
  extracted out of `main.js` so that file stays bounded:
  `open-or-navigate`, `set-active`, `resize`, `screenshot`
  (`capturePage().toPNG()` → base64), `perform-action`, `has-view`, `close`, plus the
  toolbar handlers `go-back`, `go-forward`, `reload`, and `open-devtools`
  (toggle, docked bottom), plus the design-mode handlers
  `enable-design-mode` / `disable-design-mode` / `signal-design-result`
  (inject / tear down the in-page element picker and paint result feedback).
  Every handler is gated on `isPinnedOriginSender` (only
  the connected server's own page may drive the views) and resolves the _sender
  window's own_ registry, so one window can never manipulate another's panes.
  On view creation it also wires `did-navigate` / `did-navigate-in-page`
  listeners that push `browser-url-changed` + `browser-nav-state` to the renderer
  so the toolbar's URL bar live-tracks the real URL (redirects, in-page link
  clicks, agent navigation) instead of going stale.
- `src/chromeCookieStore.js` — reads cookies out of a local Chrome profile, for
  every website or the current site, for the toolbar's **Import cookies from
  Chrome** action (below).
  Electron-free, so it is unit-tested with a stub session and a synthetic
  `Cookies` DB.
- `src/preload.js` — adds `browserOpenOrNavigate/SetActive/Resize/Screenshot/`
  `Execute/Close` + `browserHasView`, the toolbar methods
  `browserGoBack/GoForward/Reload` + `openBrowserDevTools`, the design-mode
  methods `browserEnableDesignMode/DisableDesignMode/SignalDesignResult`, the
  Chrome cookie methods `browserChromeCookiePreview/Import`, and the
  subscriptions `onBrowserViewCreated` / `onBrowserHostActiveChanged` /
  `onBrowserViewClosed` / `onBrowserUrlChanged` / `onBrowserNavState` +
  `onBrowserElementSelected` / `onBrowserElementPromptSubmit` /
  `onBrowserElementPromptDismiss` to `window.omnigentDesktop`, each a thin
  `ipcRenderer.invoke` / `ipcRenderer.on`.
- Renderer side (in `web/src`): `hooks/useBrowserAgentRelay.ts` receives the
  `browser.action_request` SSE event (emitted by the separate agent-tools PR),
  **claims** the action on the server
  (atomic check-and-set so two windows on one server can't double-execute),
  runs it via the preload bridge, and POSTs the result back with its claim
  token; `components/BrowserPane/BrowserPane.tsx` measures the placeholder and
  keeps the native view positioned over it. Both self-gate on
  `isElectronShell()`, so a plain browser tab is inert (the action times out on
  the server with a clean "is the desktop app open?" error).

**First-navigate activation.** The first `browser_navigate` on a conversation
creates the view **detached** (nothing is active yet), so no
`browser-host-active-changed` fires. The registry therefore also emits a
`browser-view-created` event on create; `BrowserPane` listens for it (and
probes `browserHasView` on remount), mounts its measuring placeholder, and
calls `browserSetActive(conversationId)` — which attaches the view and starts
bounds sync. Without this signal the pane would gate itself off forever and the
embedded browser would stay invisible. (`browserViewRegistry.test.js` locks the
create-signal → setActive → attached transition.)

**Toolbar.** Even before a page is opened, `BrowserPane` renders a user-facing
toolbar above the page: back / forward / reload, a DevTools toggle, and an
editable URL bar (Enter navigates; the typed value is normalized to add a
scheme — a dotless host like `localhost` gets `http://`, everything else
`https://`). The bar reflects the _real_ URL via `onBrowserUrlChanged`, but
never overwrites what the user is actively typing. The pane is a flex **column**:
the toolbar is a fixed-height row _above_ the measured container, because the
native `WebContentsView` paints over that container's rect — a toolbar inside it
would be hidden by the overlay. The URL bar reuses the existing
`browserOpenOrNavigate(..., {force:true})` path (the same one the relay uses), so
no separate navigation IPC exists for manual entry.

**Design mode (point-and-prompt).** A toolbar toggle (next to DevTools) injects
an in-page element picker into the `WebContentsView` via `executeJavaScript`:
hovering highlights the element under the cursor (overlay + `<Component>`/tag
label); clicking opens a popup anchored to that element with an input + Send.
On Send the popup emits a `console.log` marker (the injected script can't
`require('electron')`), which the per-view console-message listener in
`browserIpc.js` forwards to the SPA as `browser-element-prompt-submit`
(carrying the element info; a cropped element screenshot arrives on the earlier
`browser-element-selected` event). **There is no backend
design-edit route** — `AppShell` (where the relay is hoisted, so it's listening
even when the Browser tab isn't mounted) builds a `[Design Mode — …]` prompt,
attaches the screenshot as a `File`, and sends it through the _normal_ chat
path (`chatStore.send`, targeting the conversation's own bound agent). It then
calls `browserSignalDesignResult` so the popup paints green/red feedback. The
picker markers are `__omni_element_select__` / `__omni_element_prompt_submit__`
/ `__omni_element_dismiss__`, and the per-view
console listener is stored on the registry entry
(`designModeListener` / `designModeWebContents`) so `browserViewRegistry`'s
`close()` detaches it on teardown. Electron-only (needs `executeJavaScript` +
the native view); no server flag.

All renderer IPC navigation uses the same URL policy, including the URL bar.
A renderer's `agent: false` flag does not exempt a tab from address checks.
Main-owned eligibility for sessions on this machine and verified Arca sessions
applies to loopback names, including `*.localhost`. Other internal sites must
be opened in a separate browser; this also keeps later redirects in these tabs
under the same policy.

**Importing cookies from Chrome (macOS).** Sites that reject embedded browsers
(Google sign-in is the common one) can't be signed in from this pane, so the
toolbar's cookie button copies cookies out of a local Chrome profile into this
conversation's in-memory session and reloads the page. The dialog's _Site scope_
picks how much:

- **All websites** (the default) copies every unexpired, unpartitioned cookie in
  the chosen profile, so sign-ins that span several sites work without picking
  each one. Any profile holding cookies can be chosen. The scope is the literal
  `"*"`, which is not a hostname, and has its own store functions
  (`previewAllSitesCookies` / `importAllSitesCookies`), so a site import can
  never be widened into it. It is not tied to the tab's current site: main
  validates only the profile, against its own preview. The agent can then act
  as the user on every site that profile is signed in to; both prompts say so.
  The preview reports these profiles as `allSitesProfiles`, a field a pane or
  shell that predates it ignores, leaving the site scopes below.
- A site scope copies only cookies inside the page's own domain tree: its host,
  its subdomains, and the leading-dot parent domains that reach it
  (`.google.com` for `mail.google.com`). Nothing else in the jar is read into
  the app.
- When the host has parent domains the dialog offers them as _Site scope_, each
  labelled with its own count (`accounts.google.com (25)` vs `google.com (64)`, the
  wider scope being a superset because it covers every subdomain's cookies).
  Cookies for other subdomains stay bound to their own host in the cookie store,
  so they only apply once the tab visits them — which is what makes a sign-in
  flow that bounces across subdomains work. The choice is validated main-side
  against the ancestors of the view's current host, so the renderer can never
  name an unrelated site.
- A scope is only offered when that Chrome profile holds a `.<scope>` domain
  cookie for it. Chrome refuses domain cookies on public suffixes, so `co.uk` and
  `github.io` never appear in the picker; the page's own host is always offered.
  The cost is that a host-only cookie on an ancestor domain (`example.com` set
  for `example.com` exactly) can't widen the offer to `example.com` from
  `mail.example.com` — such a cookie would not have reached the page anyway.
- The page's own host always includes its subdomains, which is the point of a
  site tree. On a public suffix people can host under (`github.io`,
  `blogspot.com`) that reads every tenant's cookies for the suffix; the dialog
  names the scope before anything is read, and the user has to confirm.
- `browser-chrome-cookie-preview` reports only counts and profile names, and
  touches no Keychain, so the confirmation dialog opens without a system prompt.
  The import re-derives the host from the view's own URL main-side and refuses if
  the tab navigated away while the dialog was open — including after the Keychain
  prompt, before anything is written (navigation after the write starts is not
  re-checked; the cookies are already domain-scoped). The renderer's scope string
  is normalized main-side and must be one the profile offers, so a mixed-case or
  trailing-dot value can't dodge the count the dialog shows.
- The secret-copying step itself needs consent from the main process, not just
  the pane's dialog: the connected page holds the bridge and could call it
  directly, so `browser-chrome-cookie-import` runs a native
  `dialog.showMessageBox` naming the scope (or that it covers all websites), the
  tab's host (when an ancestor scope was picked), the Chrome profile and the
  count (that count comes from main's own preview, never from the renderer). Like the shell's other consent
  dialogs it is parented to the sender's window, so it can't be approved while
  the tab it describes is hidden behind another app, and Chrome's profile name —
  a plain file on disk — is flattened to one short line so it can't add its own
  text. Cancel is the default and a declined prompt returns
  `{ ok: false, cancelled: true }`.
- Values are decrypted with `v10`/`v11` (AES-128-CBC, key from the login
  Keychain's "Chrome Safe Storage" item) and never shown, logged, or persisted.
  App-bound `v20` values and non-macOS platforms are refused with a message, not
  guessed at. Partitioned (CHIPS) cookies are skipped rather than replayed
  unpartitioned, which would widen the site they were scoped to.
- The app reads that Keychain item in its own process, through the native
  `@napi-rs/keyring` binding, so the macOS prompt names the app and **Always
  Allow** is recorded against the app's signature. It never asks a helper such
  as `/usr/bin/security` for the key, and does not fall back to one when the
  binding can't load: a grant to a shared tool lets any local process run that
  tool and read the key without a prompt. That grant is only as narrow as the
  signed binary, so the packaged app restricts its main process to the app's
  own sealed code (see [What a packaged app refuses to run](#what-a-packaged-app-refuses-to-run)).
  Builds before this change did read the key through `security`; if
  you chose Always Allow in one, remove `security` from the "Chrome Safe
  Storage" item's Access Control list in Keychain Access.
- Reading never touches Chrome's live database: `Cookies` (plus any
  `Cookies-wal` / `Cookies-journal`) is copied into a private temp directory and
  `sqlite3` only opens that copy, so Chrome's file is never locked or rewritten.
  `sqlite3` is spawned by absolute path (`/usr/bin/sqlite3`, the macOS system
  copy) instead of being resolved through `PATH`, so nothing on the user's path
  can intercept Chrome's jar. Failures surface as a fixed message, never the
  command line.
- Cookies land in the conversation's existing in-memory partition, so they
  disappear when the app quits; nothing is written back to Chrome, and there is
  no background sync.
- Cookies alone don't always reproduce a sign-in (localStorage, device checks,
  `HttpOnly` site state), and an agent-controlled tab means the agent can act as
  you on the imported sites while they're loaded — the dialog says so. For real SSO use
  system-browser sign-in above.

**JS trust boundary:** `omnigent:browser-perform-action` accepts only snapshot,
click and type requests. Main validates their arguments and builds fixed scripts,
without granting a synthetic user gesture. Clipboard, popup and other
gesture-gated page APIs still require native user interaction.

**Desktop/UI transition (through v0.20).** Desktop and the served UI can upgrade
in either order. An updated UI prefers `browserPerformAction`; on a pre-typed
v0.18 desktop it sends only the fixed v0.18 action templates through the existing
`browserExecute` bridge. Older desktops retain their existing execution behavior
until upgraded. An updated desktop also accepts a v0.18 UI: its legacy adapter
recognizes the complete snapshot/click/type templates, extracts only JSON data,
validates the same argument limits, and reconstructs the action in main. It never
evaluates the submitted script. Other scripts are rejected with an update message.

Both adapters are deprecated for removal in v0.21. Update desktop and server UI
before that release. The supported combinations during this transition are:

| Desktop | Served UI | Action transport                                         |
| ------- | --------- | -------------------------------------------------------- |
| Updated | Updated   | Typed actions                                            |
| Updated | v0.18     | Validated legacy templates → typed actions in main       |
| v0.18   | Updated   | Fixed v0.18 templates through the older desktop's bridge |

**Availability.** The pane is always on in this build — this shell machinery
activates the moment a `browser.action_request` arrives (the agent-side
`browser_*` tools that emit it ship in the separate tools PR). No flag to enable
it. Outside the Electron shell (a plain browser tab)
the renderer half is inert, so the tools fail cleanly with a "is the desktop
app open?" error rather than hanging.

## Prerequisites

- **Node** 22.x + pnpm (already used by `web`).
- Electron ships its own Chromium/Node, so no system webview libs are needed
  on Linux for _running_ the built app, though packaging tools may pull a few
  build deps.

## Run it (development)

From the `web/electron/` directory:

```bash
pnpm install     # installs electron + electron-builder
pnpm start        # launches the Electron shell
```

The shell opens on the bundled setup page. Point it at a running Omnigent
server (see below), Connect, and you're in.

> Note: this loads the UI from whatever server URL you give it — it does
> **not** run the Vite dev server. To develop the web UI itself with hot
> reload, run `pnpm run dev` (plain Vite in a browser) from `web/` as usual.

### Close shortcut

Cmd/Ctrl+W closes what has focus: the focused workspace tab (a file confirms
unsaved edits first), or the open session, which returns to the new-session
page. On the new-session page it asks in an in-app dialog before closing the
window. The page reports which menu commands it can act on (see
`src/desktopCommands.js`); until it does, or while it is unresponsive, Cmd/Ctrl+W
closes the window directly. Cmd/Ctrl+Shift+W always closes the window.

Verify on each supported desktop OS with focus inside an embedded browser:
Cmd/Ctrl+W must close only its tab, and Cmd/Ctrl+Shift+W must close the window.

### Test desktop updates

To override the current version used by development update checks, launch the
unpackaged app with a valid semantic version:

```bash
OMNIGENT_DESKTOP_VERSION_OVERRIDE=0.9.0 pnpm start
```

The override controls both the **Current version** shown in update prompts and
the baseline `electron-updater` uses to decide whether a production release is
newer. It does not change Electron's real app/package version. Packaged builds
ignore it. `pnpm start` rebuilds the shell-owned update overlay before launching
it. Unpackaged runs read `dev-app-update.yml`, which intentionally checks the
same production HTTPS update server as packaged builds.

## Build a distributable

From `web/electron/`:

```bash
pnpm run build             # current platform
pnpm run build:mac         # .dmg + .zip (signed if an identity is available, not notarized)
pnpm run build:mac:release # .dmg + .zip; app and DMG signed + notarized (see below)
pnpm run build:linux       # AppImage + .deb
pnpm run build:win         # NSIS installer
```

Local packages use the `ai.omnigent.desktop-dev` app ID and the **Omnigent Dev**
name; output lands in `electron/dist-dev/` (the DMG is named
`Omnigent Dev-<version>-<arch>.dmg`). They keep their own app data and do not
install production desktop updates. `build:mac:release` retains
`ai.omnigent.desktop`, **Omnigent**, and `electron/dist/`. For the full
cross-platform publishing and update-feed checklist, see [the desktop release
runbook](RELEASING.md).

### What a packaged app refuses to run

macOS records a Keychain **Always Allow** against the app's signature, not
against the code that asked. A packaged app therefore turns off, through
Electron fuses (`build.electronFuses` in `package.json`), the ways to run other
JavaScript in the signed binary:

| Fuse                                          | Effect in a packaged app                                                                                       |
| --------------------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| `runAsNode: false`                            | `ELECTRON_RUN_AS_NODE` is ignored, so the binary can't be used as a plain Node.js to run someone's script.     |
| `enableNodeCliInspectArguments: false`        | `--inspect` and `SIGUSR1` don't open a debugger on the main process.                                           |
| `enableNodeOptionsEnvironmentVariable: false` | `NODE_OPTIONS` and `NODE_EXTRA_CA_CERTS` are ignored.                                                          |
| `enableEmbeddedAsarIntegrityValidation: true` | On macOS and Windows the app checks `app.asar` against the hash sealed at build time, and exits if it differs. |
| `onlyLoadAppFromAsar: true`                   | The app loads its code from `app.asar` only, never from an `app/` folder placed beside it.                     |

Two consequences to know about:

- `NODE_EXTRA_CA_CERTS` no longer adds a certificate authority to the main
  process's own requests (sign-in, server checks). Pages in the app's windows
  never used that variable.
- Local **Omnigent Dev** packages (`pnpm run build`, `build:mac`, `build:linux`,
  `build:win`) keep `--inspect`, which Playwright needs to drive a packaged
  binary. They are a different app (`ai.omnigent.desktop-dev`), so a grant made
  to the release app never covers them. A grant made to Omnigent Dev itself is
  open to anyone who can attach that debugger, so choose **Allow**, not
  **Always Allow**, in Omnigent Dev. Every other fuse is the same.

Unpackaged development (`pnpm start`) runs the stock Electron binary and is not
affected.

macOS apps, including unpackaged development, default to V2 onboarding for both
new and existing profiles. Windows/Linux keep the legacy default. The setup-page
switch still persists an explicit choice on every platform, and
`OMNIGENT_SERVER_SELECTOR_V2=1` forces V2 regardless of the saved choice. A
saved server still reconnects on launch.

Unpackaged `pnpm start` / `just electron-dev` runs inside Electron's own macOS
bundle, but reads local preferences from `ai.omnigent.desktop-dev` explicitly
and stores settings in **Omnigent Dev** app data. To try a managed preference,
use the packaged local build instead (see `docs/managed-preferences.md`).

## macOS code signing & notarization

The mac build is configured for Apple's **hardened runtime** with the
entitlements Electron needs (`build/entitlements.mac.plist`: V8 JIT plus
microphone for dictation). Signing is driven entirely by what credentials
are present — there are no code changes between a dev build and a release
build:

| Credentials present                                                | Result                                                               |
| ------------------------------------------------------------------ | -------------------------------------------------------------------- |
| none                                                               | ad-hoc–signed app; runs locally, other Macs see a Gatekeeper warning |
| Developer ID cert                                                  | signed app; downloads still warn until notarized                     |
| Developer ID cert + Apple notarization creds (`build:mac:release`) | app and DMG signed + notarized; installs cleanly everywhere          |

### 1. Get a signing certificate

You need a **Developer ID Application** certificate from an Apple Developer
Program account (the kind used for distribution _outside_ the App Store).
Create it at <https://developer.apple.com/account/resources/certificates>
(or via Xcode → Settings → Accounts → Manage Certificates), then either:

- **Keychain (local builds):** install the cert + private key into your
  login keychain. electron-builder auto-discovers it — `pnpm run build:mac`
  just works. Verify with
  `security find-identity -v -p codesigning` (you should see
  `Developer ID Application: <Your Name> (<TEAMID>)`).
- **Env vars (CI):** export the cert + key as a password-protected `.p12`
  and set:

  ```bash
  export CSC_LINK=/path/to/developer-id.p12   # or a base64 string / https URL
  export CSC_KEY_PASSWORD='the p12 password'
  ```

To force an **unsigned** build even when a cert is present (faster dev
iteration): `CSC_IDENTITY_AUTO_DISCOVERY=false pnpm run build:mac`.

### 2. Notarize (release builds)

Notarization uploads the signed app to Apple for malware scanning;
without it, macOS warns on first launch of a downloaded app. It needs
network access and Apple credentials — either an App Store Connect API
key (preferred for CI):

```bash
export APPLE_API_KEY=/path/to/AuthKey_XXXXXXXXXX.p8
export APPLE_API_KEY_ID=XXXXXXXXXX
export APPLE_API_ISSUER=<issuer-uuid>
```

or your Apple ID with an [app-specific password](https://support.apple.com/102654):

```bash
export APPLE_ID=you@example.com
export APPLE_APP_SPECIFIC_PASSWORD=xxxx-xxxx-xxxx-xxxx
export APPLE_TEAM_ID=<TEAMID>
```

then:

```bash
pnpm run build:mac:release
```

This release build signs and notarizes the app first so both the DMG and ZIP
contain a trusted app. It then signs each finished DMG, submits it to Apple,
and staples and validates the resulting ticket. Expect the notarization steps
to add a few minutes per architecture (Apple-side processing). Verify the
result with:

```bash
spctl -a -vv dist/mac-arm64/Omnigent.app   # → "accepted, source=Notarized Developer ID"
codesign --verify --verbose=2 dist/Omnigent-*-arm64.dmg
xcrun stapler validate -v dist/Omnigent-*-arm64.dmg
```

`build:mac:release` **fails loudly** if signing or notarization credentials
are missing, if Apple rejects a DMG, or if stapling fails. That's intentional,
so a release artifact can't silently ship unsigned or unnotarized.

## Getting a server to point at

Any reachable Omnigent server works. For a quick local target, run the
server from this repo:

```bash
# from the repo root, with the project venv:
.venv/bin/python -m omnigent.server   # serves on http://localhost:8000
```

Then enter `http://localhost:8000` in the setup page.

## Managing servers and hosting

Beyond pointing at an already-running server, the shell can drive the local
`omnigent` CLI to start a server and register this machine as a **host** (a
machine that runs the agent work a server dispatches). Two concepts stay
deliberately separate:

- **Server** — the backend the webview talks to (local or remote).
- **Host** — _this machine_ executing agent work for a server. Because hosting
  runs agent code, it is **opt-in** and **explicit**: the shell never connects
  this machine as a runner on its own — not on connect, not on launch. You
  connect it from the **host selection menu** inside the app (when starting a
  chat, pick this machine), which drives `controlHost` over the bridge. That
  request alone isn't trusted to authorize hosting: the SPA is served by the
  server, so `start`/`restart` additionally require a **native, main-process
  confirmation** the page can't forge or auto-dismiss (persisted per server
  origin, so a trusted server is asked only once).

### Detecting the CLI and customizing its path

The CLI ships under two names that resolve to the same entry point — `omnigent`
(canonical) and `omni` (short alias) — and the shell probes **both**:
`settings.omnigent_path` first, then `PATH` (`omnigent` then `omni`), then the
well-known install locations (`~/.local/bin`, `~/.cargo/bin`, Homebrew,
`/usr/local/bin`, each tried under both names). A GUI-launched app inherits a
minimal `PATH`, which is why the install locations are probed directly. The path
is resolved once at startup and cached in-memory for the session.

You can see and change which binary is used in two places:

- **Setup page** — hidden by default behind a **gear icon** (top-right) that
  opens a small modal. The resolved/auto-detected path shows as the field's
  **placeholder** (the value stays empty until you type an override); set it via
  free-text or a native file picker. When nothing is found the gear gets an
  accent dot and the modal shows the install one-liner
  ```bash
  curl -fsSL https://raw.githubusercontent.com/omnigent-ai/omnigent/main/scripts/install_oss.sh | sh
  ```
- **In-app** — **Settings → Local CLI** (desktop only): shows the resolved path
  and version, a **Change…** button (native file picker) and **Reset to
  auto-detected**. For safety the in-app surface exposes **no free-text setter**
  — a connected server must not be able to silently repoint the CLI at an
  arbitrary binary, so changing it requires a user-driven OS dialog.

A configured path is saved to `settings.json` (`omnigent_path`) only once it
validates as a runnable CLI; clearing it reverts to auto-detection. Connecting
to a **remote** server never needs the CLI — only "Start locally" and hosting do.

### Start locally

**"Start a server on this machine"** runs `omnigent server --background` (idempotent —
reuses a healthy one) and then connects this window to its
`http://127.0.0.1:<port>` URL through the normal connect flow. It does not
connect this machine as a runner — that stays an explicit step in the app.

### Connecting this machine as a runner

There is **no** connect-time toggle and no sidebar status row: the shell never
connects a runner automatically. Inside the connected app, the host selection
menu (when starting a chat) tags this machine and offers to connect it. Choosing
it calls `controlHost("start")` over the bridge. Because that call originates in
server-served code, the main process does not treat it as the user's consent: on
the first `start`/`restart` for a server origin it shows a **native confirmation
dialog** ("Allow _host_ to manage Omnigent on this machine?") with **Don't Allow**
(default) / **Allow Once** / **Always Allow**. Only after approval does it — once
the CLI is authenticated for the server (remote only; local needs none) — either
adopt a daemon already serving that server (one you started by hand) or spawn
`omnigent host --server <url>`. **Allow Once** connects this time and re-prompts
next time; **Always Allow** records the origin in `settings.json`
(`allowed_hosting_origins`) so later connects skip the prompt. `stop` is
fail-safe and needs no confirmation. The same bridge exposes `stop` / `restart`.

Status is read live (host connected = a live daemon process **and** an online
host tunnel; the shell never caches it). The host surface goes through the JS
bridge — `window.omnigentDesktop` → `getHostStatus` / `getHostIdentity` /
`onHostStatusChanged` (read + live) and `controlHost` (start/stop/restart),
typed in [`../src/lib/nativeBridge.ts`](../src/lib/nativeBridge.ts) and gated to
the window's **pinned origin** like the badge/notification bridge.

### Lifecycle

The desktop **owns the host processes it starts**: quitting the app SIGTERMs
them (and stops a local server it started), so closing the app disconnects this
machine. A daemon the shell merely _adopted_ (you started it in a terminal) is
left running on quit. Hosting is **not** restored on the next launch — you
reconnect this machine explicitly from the host menu when you want it.

## Passkeys (WebAuthn)

External security keys (e.g. a YubiKey) work out of the box: Chromium's
content layer speaks CTAP to the key directly. Electron doesn't ship the passkey
sheet you see in Chrome/Safari, so touching the key completes the ceremony with
no Chromium UI. The embedded browser pane shows its own
[security-key notice](#security-keys) while the request waits.

The shell intentionally does **not** enable Electron's Touch ID platform
authenticator (`app.configureWebAuthn`). Doing so routes the entire WebAuthn
ceremony through Apple's AuthenticationServices provider, which cannot
complete a roaming USB security-key request (e.g. YubiKey) against a
third-party SSO relying party — the ceremony dies with an opaque
`NotAllowedError` ("The operation either timed out or was not allowed").
Leaving it off keeps security keys on Chromium's built-in CTAP path, which
handles both roaming keys and Touch-ID-as-security-key. The native Touch ID
platform passkey served no supported sign-in path: Databricks Touch ID
sign-in goes through Okta FastPass (Okta Verify over the localhost loopback),
not WebAuthn, and browser-registered passkeys are invisible to the app's
keychain-access group anyway.

Because no restricted entitlements are used, a Developer ID certificate
alone is sufficient for signing — no embedded provisioning profile is
needed.

## Localhost access (auth flows)

Trusted pages may call services on the user's own machine
(`http://localhost:<port>`, `127.0.0.1`, `[::1]`) even when those
services don't send CORS headers — authentication flows use this to
reach local auth helpers/token brokers. The shell injects the CORS (and
preflight) response headers itself, scoped to requests _from_ a trusted
page origin _to_ a loopback host; see `src/localhost_cors.js`. Trusted
means:

- a window's **pinned server origin**, or
- the **current top-level page of a pinned window** — auth flows
  redirect the main frame through SSO/IdP origins that can't be known in
  advance (server → SSO domain → localhost helper probe), and those
  pages get localhost access while the user is actually on them.
  In-window navigation only starts from the pinned server (links open in
  the external browser), which keeps this from extending to arbitrary
  sites; iframes never match (main-frame origin only). The **current
  top-level page of a live OAuth sign-in popup** gets the same trust for
  the same reason — the IdP device-trust checks (Okta FastPass) run
  _inside_ the popup and fail closed without it — bounded the same way:
  popups only ever start on allowlisted sign-in hosts, and a closed popup
  confers nothing. Popups gain no other shell-window privileges.

Anything else stays blocked by normal CORS, and a localhost service that
sends its own `Access-Control-Allow-Origin` keeps enforcing its own
policy untouched.

If a page needs localhost while _not_ being the visible top-level page,
hand-add its origin to `settings.json`:

```json
{ "localhost_allowed_origins": ["https://login.example.com"] }
```

(`settings.json` lives in Electron's per-user `userData` dir — on macOS,
`~/Library/Application Support/Omnigent/settings.json`.)

## Multiple servers

One server URL is saved as the default, but extra windows can be opened
against _different_ servers via **Server → New Window on Different
Server…**. It opens a setup page in **per-window** mode: the URL you connect
applies to that window only and is never saved, so the default server is
untouched and the extra connection ends when the window closes. These
windows get the same per-window origin pinning as regular ones. With windows
on more than one server, the dock badge shows the sum of each server's unread
count and notification titles are prefixed with the firing server's hostname.

## Deep links

An `omnigent://<hostname>/c/<session_id>` URL opens that session on that
server in the desktop app — the way a browser deep link opens a page:

```
omnigent://localhost:8000/c/conv_abc              → http://localhost:8000/c/conv_abc
omnigent://my-workspace.cloud.databricks.com/c/x → https://…/omnigent/c/x
```

The link names a server by **host** (with port if non-default) and carries no
`http`/`https` — the shell infers the scheme with the same rule the setup page
uses (`http` for loopback, `https` for a remote host), so a deep link and a
pasted URL can never disagree. The Databricks workspace mount (`/omnigent`)
is **not** in the link; it is server-determined and discovered the same way a
pasted workspace URL is. v1 accepts `/c/<session_id>` and the server-home root
`/`; other paths are ignored. `omnigent start --open-in-desktop` emits these
links only for URLs without mount paths, query parameters, or fragments; other
URLs stay in the browser. The CLI adds a one-time `desktop_ack=port:nonce` query
parameter and listens on IPv4 loopback for up to five seconds. Before navigation
or consent, the desktop POSTs to `/desktop-open/<nonce>` on that port and proceeds
only on HTTP 204. An old app or failed dispatch cannot acknowledge, so the CLI
opens the original browser URL. A late desktop request is discarded when the
listener has expired. Acknowledgment accepts responsibility for the request; it
does not claim sign-in or page loading completed, and cancelling desktop consent
does not open a browser. Ordinary links without the parameter work as before.

**Window handling** (the careful part):

- A window already open on that server and currently on its page is **reused
  in place** — the shell tells the SPA's router to navigate to the conversation
  without a reload, so the in-flight stream isn't dropped. (Same basename-less
  `/c/<id>` path a notification click routes.)
- A window pinned to that server but mid-SSO-redirect (off the server origin)
  is **reused with a reload** to the conversation, since the SPA's listener
  isn't reliably mounted on a foreign IdP page.
- A server you've **previously connected to** (in the recent-servers list or
  the saved default) but have no live window for opens in a **new window** —
  no prompt, the way a second tab for a known site would.
- A server you have **never connected to** prompts with a native confirmation
  dialog (Cancel is the default). Pinning a new origin is a privilege grant
  (notifications, badge, mic), so a clicked link never silently pins an
  attacker-chosen origin; once you allow it, the server is remembered so the
  next link is frictionless.

**Cold start vs warm start.** On macOS, `open-url` fires for the link and can
arrive **before** the app is ready, so pre-ready links are queued and drained
once the windows exist. On Windows/Linux, a second launch carrying the URL is
funneled to the running instance by the single-instance lock. Links are
handled one at a time, so two arriving together can't race two consent
dialogs. At cold start the deep link replaces the default launch window; if you
cancel an unknown-server prompt, a normal launch window opens instead.

**Registration.** The scheme is registered two ways: the build manifest
(`build.protocols` in `package.json`, which writes `CFBundleURLSchemes` on
macOS, a `.desktop` `MimeType` on Linux, and registry entries on Windows) for
packaged installs, plus a runtime `app.setAsDefaultProtocolClient("omnigent")`
call so `electron .` dev clicks route to the running dev instance.

The decision logic (parse + window selection) is pure and unit-tested in
`src/deepLink.js`; the orchestration lives in `src/main.js`.

## Opening a conversation from the browser

When a conversation link opens in an ordinary browser while the desktop app is
running, the page hands the conversation to the app instead of leaving the user
in the browser. This is the same idea as a deep link, without the browser's
"Open Omnigent?" prompt and without guessing whether the app is installed.

**How it works.** The app listens on `127.0.0.1`, on the first free port of
`28417`, `28418`, `28419` (several, so a taken port or a development build beside
the release build still gets one). The page sends
`POST /open-conversation` with `{"conversationId": "<id>"}` to each port in turn
until one answers; `GET /status` on the same port lets the page learn the app
is running without opening anything. Every answer carries an
`X-Omnigent-Desktop` header: an answer without it is another program holding
that port, and the page moves on to the next. The app turns an accepted request into the
`omnigent://<host>/c/<id>` link for the page's own server and queues it like any
other deep link, so window selection is exactly as described above. The app
answers only once the page in one of its windows reports that the conversation
is on screen (its details and its messages both loaded, for its signed-in
user): `204` then, or `504` when none does
within eight seconds (the window needed a sign-in, or failed to load). The
address alone doesn't count, since a signed-out page sits on the conversation's
address before it goes to sign-in. The page says the conversation moved only after a `204`;
otherwise it stays in the browser.

**What the app accepts.** Any website can send a request to a loopback port, so
the listener trusts nothing in the request body:

- The server is taken from the browser-set `Origin` header, and it must be a
  server this app is **already connected to** (a recent server, the saved
  default, or a window's current one). Every other origin gets a bare `403`
  with no CORS headers, so an unknown site can never make the app connect
  somewhere or show the unknown-server prompt, and can't read the answer.
- The body carries the conversation id, which must be a plain id, and, when
  the page's address names a workspace, that page's origin and workspace id. A
  page can therefore only open conversations on its own server.
- A Databricks account can serve its workspaces' pages from one shared host,
  while the app is connected to each workspace on that workspace's own host.
  Such a page is accepted only when all of these hold: its `Origin` is an
  `https` Databricks host; that host's `/.well-known/databricks-config` says it
  is the shared host of an account; a server the app is connected to says, in
  its own copy of that document, that it is a workspace of the same account;
  and the page's address names that workspace (`?o=<workspace id>`). The app
  then opens the conversation on the connected workspace. A page that names no
  workspace, or one the app isn't connected to, gets `409` and stays in the
  browser. The documents are public, are fetched without credentials or
  redirects, and are only ever requested from Databricks hosts.
- The `Host` header must be `127.0.0.1:<port>`, which rules out DNS rebinding.
- At most one request per second is accepted, so a page can't keep raising the
  app's window.
- The response has no body. Nothing about the user, the app or its sessions
  leaves the listener. For a page on a shared host the app says only that it
  knows the server by another host, never which, so the page drops its own
  `omnigent://` link.
- Pages inside the app's own embedded browser panes can't reach the listener:
  the shell cancels their requests to these ports, so a page an agent opens
  never steers the main window.

**In the browser.** The first time a conversation link opens in a browser while
the app is running, the page asks: a toast with an **Open in app** button.
Accepting turns on **Settings → General → Conversation links → Open
conversations in the desktop app** (off until then, shown only in a browser)
and opens that conversation; ignoring the toast leaves it off, and the question
isn't repeated. From then on the hand-off is automatic. Only the address a tab
was opened with is handed over, once per tab, so the user can carry on in the
browser afterwards. A link to a file (`?file=`) or to Canvas stays in the
browser, because the app would open the plain conversation instead.

Once the app takes the conversation, it comes to the front and the page is
replaced by "Opening this conversation in the desktop app" with two buttons:
**Open the desktop app** follows the conversation's `omnigent://` link, and
**Use the browser instead** shows the conversation in the tab.

Chrome additionally asks the user before a public website may contact this
device (its Local Network Access permission). The page reads that permission's
state and never triggers Chrome's prompt on its own: while Chrome would still
ask, the page can't look for the app either, so it shows its toast and lets the
user's click bring the prompt up. A server running on this machine isn't subject to that permission. A browser
that blocks loopback requests from `https` pages keeps today's behaviour.

The listener is in `src/desktopOpenServer.js` and the shared-host check in
`src/databricksFrontDoor.js` (both unit-tested without Electron);
the page's side is `web/src/lib/desktopAppHandoff.ts`.

## Implementation notes

- **Runtime:** bundled Chromium (so the build is ~100+ MB, but the renderer
  matches Chrome's behavior exactly — no OS-webview quirks).
- **Native bridge detection:** `window.omnigentDesktop` (`kind: "electron"`),
  exposed by the preload. The web-side `nativeBridge.ts` routes the badge to
  `app.setBadgeCount` and notifications to the main-process `Notification` API
  via IPC; in a plain browser it falls back to the Web Notifications path.
- **File drag-drop** works by default (Electron doesn't intercept HTML5 file
  drops).
- **Toolchain:** Node only — no Rust or platform webview libraries.

> Historical note: an earlier Tauri-based shell lived in `web/src-tauri`.
> It was removed in favor of shipping Electron only; `nativeBridge.ts` no
> longer carries a Tauri code path.
