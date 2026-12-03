# Omnigent iOS

Thin SwiftUI/WKWebView shell for Omnigent on iPhone and iPad. Like the Electron
app, this target loads the server-served web UI instead of shipping a duplicate
copy of the SPA.

## Development

Open `Omnigent.xcodeproj` in Xcode 26 or newer and run the `Omnigent` scheme on
an iOS 26 iPhone or iPad simulator.

Debug builds allow `http://` web content for local development by enabling
`NSAllowsArbitraryLoadsInWebContent`. Release builds keep App Transport
Security defaults and require remote servers to use `https://`.

## Scope

The first version provides native setup chrome, recent servers, WKWebView
loading, foreground local notifications, app badge updates, and notification
tap routing back into the SPA. Home-screen and Lock Screen widgets show a
summary the web app hands the app (see [Widgets](#widgets)). OIDC sign-in
happens outside the web view (see
[OIDC sign-in](#oidc-sign-in)), so providers such as Google that reject embedded
user agents work. It does not implement APNs, background polling, or localhost
proxy/CORS behavior.

## Databricks OAuth

Workspace connections use native OAuth, isolated persistent WebKit stores, bounded
session recovery, and local sign-out. Build-configurable client ID and HTTPS callback
setup are documented in [Databricks OAuth](docs/databricks-oauth.md). Databricks Apps
retain inline platform sign-in. Other servers follow [OIDC sign-in](#oidc-sign-in).

## OIDC sign-in

Omnigent servers that sign in with OIDC (`OMNIGENT_AUTH_PROVIDER=oidc`) open
their identity provider in Apple's sign-in sheet (`ASWebAuthenticationSession`),
never inside the web view. The sheet shares Safari's cookies, so an existing IdP
session, passkeys, and saved passwords work there.

Before loading a server that isn't a Databricks host, the app reads its
unauthenticated `/.well-known/omnigent.json` manifest. Native sign-in applies
only when `auth.mode` is `"oidc"`, `auth.native_redirect_uris` lists
`ai.omnigent.ios:/oauth/callback`, and `auth.session_cookie` is set:

| Server                                                     | Sign-in                                                 |
| ---------------------------------------------------------- | ------------------------------------------------------- |
| OIDC that lists the app's redirect                         | Sign-in sheet (below)                                   |
| OIDC without the app's redirect (older servers)            | Unchanged: ticket sign-in in Safari (deprecated, 0.5.0) |
| Accounts (username + password)                             | Unchanged: the server's own form, in the web view       |
| Header mode, custom providers, no auth                     | Unchanged                                               |
| No `auth` in the manifest (older servers, subpath proxies) | Unchanged                                               |
| Databricks workspaces and Apps                             | Unchanged: detected by URL, manifest not read           |

- **Connect, server switches, relaunch, deep links, and notification taps**
  reuse the session cookie if `GET <mount>/v1/me` accepts it, else renew it
  silently from the stored refresh grant (`POST <mount>/oauth/token`). Only when
  neither works does the sheet open at `<mount>/auth/login` with a PKCE challenge.
  The server redirects the sheet to `ai.omnigent.ios:/oauth/callback` with a
  one-time code, the sheet closes itself, and the app exchanges the code and its
  verifier at `POST <mount>/auth/native-token`. The callback scheme is not in
  `Info.plist`: only the sheet receives it.
- The app installs the session as the server's own cookie (HttpOnly, SameSite=Lax,
  Secure on https, expiring with the session) in the web view's cookie store,
  confirms `/v1/me` accepts it, then loads the page. **Signing in…** with
  **Cancel** shows while renewing or signing in; Cancel, or closing the sheet,
  returns to the connect screen with the URL kept. If the sheet opened because the
  saved sign-in had expired or been ended, closing it keeps that reason on the
  connect screen. A refused sign-in (for example a disallowed email domain) shows
  the server's reason there; the next launch shows the connect screen with that
  server prefilled instead of reopening it. A failure after the sheet returns
  (exchanging its code) just asks to try again. While the next server's manifest is read, the
  previous server's page is covered.
- **While connected,** the app renews the cookie before it expires and when it
  returns to the foreground with the session due. The web app's own navigation to
  `<mount>/auth/login`, or a redirect to the IdP, is stopped: the app renews and
  reloads the page you were on. If the page asks again within 15 seconds, or the
  renewal fails, **Sign in again?** names the cause (expired, ended by the server,
  sign-in required) and only **Sign In** opens the sheet. An unreachable server
  shows the connection error instead.
- **Sign out** (the web app's `<mount>/auth/logout`, **Sign Out** in the native
  server menu, or **Sign out of <server>** in the sidebar picker) forgets the
  grant, clears the session cookie, stops reopening that server on launch, and
  shows "You're signed out of <host>." The grant is revoked at
  `POST <mount>/oauth/revoke` as a best effort. Safari stays signed in to the
  IdP, so the next sign-in may finish without a prompt.

The refresh grant is stored per server origin in the Keychain (service
`ai.omnigent.ios.oidc`, this device only, never synced). Debug builds add a
floating **Debug** menu on these connections with **Clear Session Cookie** and
**Clear Refresh Token**.

### Manual verification

Run an OIDC server whose manifest lists the app's redirect (for example
`deploy/docker` with Keycloak, or Google), then `just run-ios`. Debug builds
allow `http://` servers.

1. Connect: a system alert asks to use the host to sign in, then the sheet shows
   the IdP and closes itself after sign-in, signed in. The IdP never appears in
   the web view.
2. Select **Cancel** during **Signing in…**, or close the sheet: the connect
   screen returns with the URL. Retry works.
3. Sign in with a disallowed account: the connect screen shows the server's
   reason, and relaunch shows the connect screen with the URL prefilled instead
   of the sheet.
4. Relaunch: signed in with no sheet. Revoke the grant first (or **Debug → Clear
   Refresh Token** and **Clear Session Cookie**), then relaunch: the sheet opens
   directly.
5. **Debug → Clear Session Cookie**, then leave and reopen the app (or wait past
   the cookie's expiry): the session renews silently.
6. **Debug → Clear Refresh Token**, then **Clear Session Cookie**, then reload:
   **Sign in again?** says "Sign in to <host> to continue."
7. Sign out from the web app's settings, the sidebar picker, or the native menu:
   "You're signed out of <host>.", and relaunch doesn't reconnect.
8. An accounts-mode server, `http://localhost:6767` (header mode), an older OIDC
   server (ticket sign-in), and a Databricks workspace behave as before.

## Managed app configuration

An administrator can preset the server URLs the app offers via a managed app
configuration, so managed users pick their organization's server from the connect
screen instead of typing a URL. See
[`docs/managed-app-configuration.md`](docs/managed-app-configuration.md) for the
published specification (keys, error codes, sample payload) — that document is
what administrators read, so keep it in sync with `ManagedConfiguration.swift`.

Two delivery channels are supported: a `com.apple.configuration.app.managed`
declaration (preferred — validated, with errors reported back to the admin) and
the classic `com.apple.configuration.managed` defaults key (any MDM, no error
reporting). The declarative one wins when both are present.

Preset servers are offered, not enforced: nothing connects automatically, the
user can still type any URL, and preset entries are never persisted into recent
servers, so withdrawing the configuration withdraws them from the app.

The real payload arrives over declarative device management, which the Simulator
cannot do at all — it has no MDM enrollment and `simctl` has no profile-install
command. To exercise the UI, pass the DEBUG-only launch argument:

```
--omnigent-managed-servers https://one.example.com,https://two.example.com
```

Set it in the scheme's arguments (Product › Scheme › Edit Scheme › Run ›
Arguments) for a manual run; `ManagedServersUITests` uses the same seam. To drive
it from the command line, ask `xcodebuild` where the app is rather than guessing
a DerivedData path — there are usually several, and installing a stale one looks
exactly like the feature not working:

````sh
cd web/ios
DEVICE='platform=iOS Simulator,name=iPhone 17,OS=26.5'
xcodebuild build -project Omnigent.xcodeproj -scheme Omnigent -destination "$DEVICE" -quiet
APP="$(xcodebuild -project Omnigent.xcodeproj -scheme Omnigent -destination "$DEVICE" \
  -showBuildSettings | awk -F' = ' '/ BUILT_PRODUCTS_DIR/{print $2; exit}')/Omnigent.app"

xcrun simctl boot 'iPhone 17' 2>/dev/null
xcrun simctl install booted "$APP"
xcrun simctl launch booted ai.omnigent.ios --omnigent-reset-state \
  --omnigent-managed-servers 'https://omnigent.corp.example.com,https://my-workspace.cloud.databricks.com/ml/omnigents'
```

To exercise the real configuration plumbing instead of a test seam, push a classic
configuration into the app's own defaults — this is the same key an MDM writes, so
nothing about the app's code path is faked:

```sh
xcrun simctl spawn booted defaults write ai.omnigent.ios com.apple.configuration.managed \
  '{ serverUrls = ("https://omnigent.corp.example.com", "https://my-workspace.cloud.databricks.com/ml/omnigents"); }'
xcrun simctl terminate booted ai.omnigent.ios
xcrun simctl launch booted ai.omnigent.ios

# Simulate an administrator changing it later: rewrite the key, then leave and
# re-enter the app. Out-of-process writes don't notify the app, so the list is
# re-read when it next becomes active.
xcrun simctl spawn booted defaults delete ai.omnigent.ios com.apple.configuration.managed
```

The declarative channel cannot be exercised this way; only a real enrolled device
can deliver a declaration. Decoding and validation are covered without any device management
by `ManagedConfigurationTests`. Verifying that a real configuration is delivered,
and that a bad value reports back to the admin console, requires a supervised
device enrolled in an MDM that supports declarative app configuration.

## Widgets

The `OmnigentWidgetsExtension` target adds home-screen, Lock Screen, StandBy and
Control Center widgets:

| Widget               | Sizes                                    | Shows                                                       | Tap opens                         |
| -------------------- | ---------------------------------------- | ----------------------------------------------------------- | --------------------------------- |
| Needs You            | small, Lock Screen circular/rectangular/inline | How many sessions wait for an answer or approval      | That session, or the inbox        |
| Agents at Work       | medium, large                            | Sessions by urgency, each with its current task and progress | The tapped session               |
| Task Plan            | medium, large, Lock Screen rectangular   | One session's plan, step by step (pick it, or follow the most urgent) | That session            |
| Next Automation      | small, medium, Lock Screen rectangular/inline | A countdown to the next scheduled run, failed last runs | That automation, or the list     |
| Omnigent Shortcuts   | small, medium                            | New session, Inbox, Tasks and Automations, each with its count | The page                       |
| New Session, Inbox   | Control Center, Lock Screen, Action Button | Controls                                                  | The page                          |

The same pages are App Shortcuts for Siri and Spotlight ("Open my Omnigent inbox").

**Where the data comes from.** Widgets run outside the web view and can't sign in,
so the web app builds a small summary (`web/src/lib/widgetSnapshot.ts`) from the
session list, automations and the journals of its four most urgent sessions, and
sends it over the bridge (`omnigentNative.setWidgetSnapshot`). It sends after
changes settle (5 s), at least every 5 minutes while open, and right away when the
app leaves the foreground. The app accepts it only from the saved server's page, stamps it with that page's pinned origin, caps
its size and text, and writes it to the `group.ai.omnigent.ios` App Group
(readable after first unlock); the widgets read only that file. Session, plan and
automation names are marked privacy-sensitive, so the system can redact them on a
locked device.

The summary is as fresh as the last time the app was open. Medium and large
widgets say when it was updated and ask you to open the app after 6 hours; small
and Lock Screen widgets have no room for that line. The automation countdown moves
on by itself when a run time passes. Signing out, from the
web app or the native menu, and switching to another server clear it. Widgets
can't approve prompts or run automations yet. A plan's progress comes from up to 500 of the session's
newest journal entries, so a step finished before a much later replan can show as
open.

**Widget links** use an `omnigent-widget://open/<page>` URL that the app does not
register, so only its own widgets can produce one. It names a page and an id but
never a server: the app opens the page on the server the summary came from, and
only if that server is still the current one or a recent one. The public
`omnigent://` deep links below are unchanged. Controls, App Shortcuts and the
Omnigent Shortcuts widget's buttons (a small widget can open only one link) run an
App Intent in the app's process instead of using a link. Controls and widget buttons
use one parameterless intent per page (`OpenInboxIntent` and so on), because an enum
parameter set in the widget extension arrives in the app as its default; App
Shortcuts, declared in the app, use `OpenOmnigentIntent`.

### Manual verification

1. Run the `Omnigent` scheme on an iOS 26 simulator, connect to a server and open a
   session or two; then add each widget from the home-screen gallery.
2. Start a turn that asks for approval: within about 5 seconds of the prompt, Needs
   You shows 1 and its title. Tap it: the session opens.
3. A session with a plan (`sys_journal_write_plan`) shows its steps in Task Plan;
   mark a step done and the widget updates after you return to the home screen.
4. An automation with a next run shows its countdown in Next Automation.
5. Add the **New Omnigent Session** control to Control Center and tap it.
6. Sign out from settings: every widget returns to "Open Omnigent to connect".

## Deep links

An `omnigent://<hostname>/c/<session_id>` URL opens that session on that server
in the app, mirroring the Electron desktop shell (see
`designs/desktop-deep-link.md` for the shared design):

````

omnigent://localhost:8000/c/conv_abc → http://localhost:8000/c/conv_abc
omnigent://my-workspace.cloud.databricks.com/c/x → https://…/ml/omnigents/c/x

```

The link names a server by **host** (with port if non-default) and carries no
`http`/`https`; the scheme is inferred with the same rule as the setup page
(`http` for loopback, `https` for a remote host), so a deep link and a pasted
URL never disagree. The Databricks workspace mount (`/ml/omnigents`) is **not**
in the link; it is discovered by `WorkspaceURLExpander`. v1 accepts only
`/c/<session_id>`.

**Handling** (single window, unlike the desktop's multi-window):

- If the app is already on the link's server, the SPA router navigates
  **in-place** (no reload) — the path is deferred until the page finishes
  loading, so a cold-start link to the saved server isn't lost.
- A **known** server (in recents or the saved default) the app isn't currently
  on is switched to, loading the conversation directly; no prompt.
- A **never-connected** server prompts with a native confirmation — pinning a
  new origin is a privilege grant (notifications, badge, mic), so a clicked
  link must not silently connect to an attacker-chosen server. The workspace
  probe runs only **after** consent, so a link to an unknown host makes no
  pre-consent network request.

The conversation path never enters the saved server URL or recents (only the
load URL carries it), so a later deep link resolves against a clean server
identity. The scheme is registered via `CFBundleURLSchemes` in both Info plists;
test from the simulator with `xcrun simctl openurl booted 'omnigent://...'`.
The web UI must be rebuilt (`pnpm --filter web run build`) for the SPA's `onOpenPath`
subscriber to be present in the served bundle.
```
