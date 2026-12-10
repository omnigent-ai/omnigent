# Chrome browser

A workspace tab that shows a Chrome running on the session's host as a live picture. Only the session's owner can see it, and they can click, type, scroll and navigate in it. It is off unless the server enables `chrome_browser` and the host's runner is given a Chrome DevTools address; see the [operator guide](../docs/chrome-browser.md).

## Sub-features

- `chrome-browser-open`: with the feature on, **+** > **Chrome browser** opens one closable tab per session, remembered on this device.
- `chrome-browser-view`: the page appears as a live picture sized to the pane, and follows pane resizes.
- `chrome-browser-input`: clicks, drags, wheel scrolling, typing and paste reach the page; the address bar, Back, Forward and Reload navigate it.
- `chrome-browser-host-owned`: with `host.chrome_browser: host` (or `omnigent host --chrome-browser`) the host runs headless Chrome itself on a saved loopback port, restarts it on exit, and the tab shows why when the port is taken.
- `chrome-browser-session-tabs`: with host-owned Chrome each session opens its own tab, lists only its own tabs, gets the pop-ups its tabs open, and its tabs close when the server stops its runner.
- `chrome-browser-tabs`: when Chrome has several tabs, a toolbar picker switches the picture between them. Tabs Chrome refuses to attach to (a managed extension's New Tab page) are left out until they show another page; with only those open, a blank tab is opened.
- `chrome-browser-profile-setup`: when a page needs a signed-in profile, the tab offers **Set up browser** and **Not now**; during setup it says to finish signing in in the Chrome window on the host, with **Cancel**, and other sessions on the host say which session started it; a failed setup shows the reason with **Try again**; after success the tab opens the typed address again. A host too old for setup says so.
- `chrome-browser-manual-sign-in`: **⋯** > **Add sign-ins…** in the tab's toolbar, shown to the owner of the session and host when the host owns its Chrome, has a screen and Chrome, and is new enough; it needs no profile setup setting. Its dialog lists the ways to add sign-ins as choices (today one, **Sign in in a Chrome window**); that choice takes a **Start page** (the current page, http(s) only) and warns that every agent on the host can use the sign-in; **Open sign-in window** runs setup at that page, finishing when the window closes signed in. A failed run shows the reason with **Try again** at the same page.
- `chrome-browser-copy-sign-ins`: **⋯** > **Add sign-ins…** > **Copy from my Chrome**, the first choice and marked recommended, offered by macOS hosts that own their Chrome and are new enough. It lists the sites (the host's `copy_sign_in_domains`, editable for this copy; with none, it suggests the current page's site), names the last-used everyday Google Chrome profile, explains macOS's Keychain prompt (it names the program running the host, asks on each copy, and the key also protects saved passwords; choose Allow, not Always Allow), and warns that agents, and any program or user on the computer through the loopback DevTools port, can use the copied cookies. **Copy from my Chrome** reads a private copy of that profile's cookie file (each site, its subdomains and its parents' domain cookies), reads Chrome's key from the Keychain in the host's process, decrypts the `v10` values, adds them to the running host Chrome over DevTools and reads them back; Chrome doesn't restart. Setup, a reset and a copy never overlap, and **Reset browser…** is disabled while a copy runs. The tab then says how many cookies were copied for how many sites, which had none, which Chrome refused and how many couldn't be read. Refusals (not macOS, no everyday Chrome, Keychain denied, unanswered or with no one at the screen, a one-minute pause after a turned-down prompt) point to **Sign in in a Chrome window**.
- `chrome-browser-profile-setup-settings`: **Settings** > **General** > **Chrome browser** > **Advanced: profile setup** (with the feature on) edits a host's own profile setup setting for its owner: **Machine**, **Sign-in start page**, **Signed in when this page loads**, **Needs sign-in** and **Needs sign-in until the first sign-in** (one per line), and **Sites to copy from your Chrome**, plain address prefixes unless a field's regular-expression box is ticked; **Save** stores it in the host's `config.yaml` for sessions started afterwards. The host takes the sign-in fields and the copy sites separately, each from the first of server, saved value, environment variable that sets it. Settings shows each part from there: a part the server sets is read-only, and saving is refused only when the server sets both; the host's environment value, while nothing is saved, shows as such and is the starting point for a save.
- `chrome-browser-reset`: **⋯** > **Reset browser…** in the tab's toolbar, after a confirm, signs the host's Chrome out by deleting its profile; `omnigent host --reset-chrome-browser` does the same with the host stopped.
- `chrome-browser-default-browser`: with the feature on, **Settings** > **General** > **Links** > **Default browser** (System / In-app / Chrome browser; a plain browser has no In-app) replaces the "Open links in the in-app browser" switch, keeping its value. With Chrome browser chosen, chat links (plain and Cmd/Ctrl+click) open in the session's Chrome browser tab, and the desktop's New Browser Tab (⌘T) opens that tab; Shift+click opens the system browser. A link the tab can't open (not the owner, offline, setup running, needs a sign-in, no connection within 10 s) goes to the in-app browser, else the system browser, else a link the tab offers.
- `chrome-browser-owner-only`: a viewer who does not own the session, an administrator included, gets no **+** entry or tab, and the server refuses their attach with "Only the session owner can see this browser."
- `chrome-browser-unavailable`: a host with no browser configured says so and stops retrying; a session whose runner isn't connected says "This session isn't running right now.", redials with a backoff up to 30 s, and offers **Retry**; a dropped stream says it is reconnecting and reattaches on its own.

## How to get to it (user POV)

- Workspace rail: **+** > **Chrome browser**. The entry is absent when the server has the feature off.
- Session grid: a grid cell's workspace has the same **+** > **Chrome browser** entry.
- Add sign-ins: the tab's toolbar **⋯** > **Add sign-ins…** > **Sign in in a Chrome window** > **Open sign-in window**, for the owner of a host that can open the window. The tab then shows the setting-up card with the close-the-window steps; a window closed without an account shows the reason with **Try again** at the same start page.
- Settings: **General** > **Links** > **Default browser**, only with the feature on.
- Settings: **General** > **Chrome browser** > **Advanced: profile setup**, only with the feature on; pick the host under **Machine**.
- Reopen: the tab stays in the rail's tab strip until closed, including after a reload.
- Panel picker: when the rail is too narrow for its tab strip, the panel picker lists **Chrome browser** among the open tabs.
- Close: the tab's close button; desktop Close (⌘W / Ctrl+W) while the rail has focus and the Chrome browser is on screen; or a tab's right-click **Close other tabs** / **Close all tabs**.

## Driving it with the repro environment

Preconditions: a server started with `OMNIGENT_FEATURES=chrome_browser`, and a host that either owns its Chrome (`chrome_browser: host` under `host:` in `config.yaml`, or a foreground `omnigent host --chrome-browser`) or whose runner has `OMNIGENT_CHROME_BROWSER_CDP_URL` pointing at a Chrome started with `--remote-debugging-port` and its own `--user-data-dir`.

- Runner bridge (frame pacing, input translation, navigation rules, tab switching, refused tabs, screencast restart on resize, dialogs): `uv run --no-sync pytest tests/runner/test_chrome_browser.py`.
- Host-owned Chrome (fixed port, restarts, leftover Chrome, stale lock, port taken, hold for setup, session tab cleanup) against a fake Chrome process: `uv run --no-sync pytest tests/host/test_chrome_browser_host.py tests/runner/test_chrome_browser_state.py`.
- Profile setup and manual sign-in (setup window against a fake Chrome, start page, limits, owner-only routes): `uv run --no-sync pytest tests/host/test_chrome_profile_setup.py tests/server/integration/test_chrome_browser_setup_routes.py`.
- Copying from Chrome (synthetic `v10` cookie databases and a test password: decryption incl. the Chrome 130+ prefix, domain filter incl. parent domains and look-alikes, WAL, a file changing mid-copy, a fake Keychain tool, a fake DevTools target, refusals and failures): `uv run --no-sync pytest tests/host/test_chrome_sign_in_copy.py`.
- Server relay, owner-only access and the offline close: `uv run --no-sync pytest tests/server/routes/test_chrome_browser_attach.py`.
- Pane, protocol, setup cards, reset and rail wiring: `pnpm --filter web test src/components/ChromeBrowserPane src/shell/WorkspacePanel.test.tsx src/shell/workspaceActiveView.test.ts`.
- Default browser: preference, routing and fallbacks `pnpm --filter web test src/lib/chromeBrowserLinks.test.ts`; the setting `pnpm --filter web test src/pages/SettingsPage.test.tsx -t "where links open"`.
- Offline reset and `--reset-chrome-browser`: `uv run --no-sync pytest tests/host/test_chrome_browser_host.py -k reset`.
- Real Chrome, opt-in: `OMNIGENT_TEST_CHROME_BINARY=<path to Chrome> uv run --no-sync pytest tests/host/test_chrome_browser_real_chrome.py`. It uses a throwaway profile.
- Human check: open the tab, load a page from the address bar, click a link, type into a field, scroll, resize the rail, and confirm each shows in the picture. Stop Chrome and confirm the pane says it is reconnecting, then start it again and confirm the picture returns.

## Gotchas

- The picture is a canvas, so page text is not in the DOM; assert on what the runner received or on the page itself, not on the pane's text.
- The desktop app's Browser tab and the agent's `browser_*` tools are a different surface and do not drive this Chrome.
- Only the classic workspace rail has the entry; the tabbed workspace sidebar (`workspace_sidebar_v2`) does not yet.
- A Chrome on the host's own display is driven by the pane and by anyone at that machine at once.
