# Chrome browser

The Chrome browser tab shows a Chrome that runs on a session's host as a live
picture in the workspace. Only the session's owner can see it, and they can
click, type, scroll and navigate in it. It works in a plain browser tab and in
the desktop app.

It is separate from the desktop app's embedded Browser tab, and the agent's
`browser_*` tools do not drive it. An agent can still use the same Chrome
through any tool that speaks the DevTools protocol, and its work then shows
up in the pane.

## Turn it on

Both halves are needed.

1. On the server, enable the `chrome_browser` feature:

   ```bash
   OMNIGENT_FEATURES=chrome_browser omnigent server
   ```

2. On the host, either let the host run Chrome (below) or bring your own.

Then open a session on that host and choose **+** > **Chrome browser** in the
workspace.

### Let the host run Chrome

Set this in the host's `config.yaml` (`~/.omnigent/config.yaml`), which also
covers background hosts and hosts the desktop app starts:

```yaml
host:
  chrome_browser: host
```

or pass `--chrome-browser` to a foreground `omnigent host`. It is off by
default. The host then:

- starts headless Chrome on `about:blank` with its own profile in
  `<data dir>/chrome-browser/profile` (`~/.omnigent/chrome-browser/profile` by
  default), readable only by you, and never your everyday Chrome profile;
- picks a free loopback port once, saves it in
  `<data dir>/chrome-browser/state.json` and reuses it on every launch, so
  sessions keep the same address when Chrome restarts;
- restarts Chrome with a growing delay if it exits, stops a Chrome an earlier
  host left running on the profile, and stops Chrome when the host stops.

If something else is listening on the saved port, the host does not move to
another one: the tab shows which port is taken, and Chrome starts once the
port is free. To choose a new port, stop the host, remove `"port"` from
`state.json` and start it again.

The host looks for `google-chrome`, `chromium` and the usual macOS install
locations. Set `OMNIGENT_CHROME_BROWSER_BINARY` to use another Chrome or
Chromium binary.

Each session works in its own tabs of that one Chrome:

- A session opens its own blank tab the first time its tab is shown, and its
  tab picker lists only its own tabs.
- Pop-ups and links opened in a new tab belong to the session whose tab opened
  them.
- A tab no session owns, such as one an agent opened directly, goes to the next
  session whose Chrome browser tab connects.
- When the server stops a session's runner, that session's tabs are closed.
  When Chrome restarts, every session gets a fresh tab.

Agents reach Chrome over its DevTools port directly, so keeping to their
session's tabs is a convention for them, not something the host enforces.

### Bring your own Chrome

Start Chrome with a debugging port and a profile of its own, then give the
runner that address before `omnigent host` starts. Setting this address turns
host-owned Chrome off, and every session sees every tab:

```bash
google-chrome --remote-debugging-port=9222 --user-data-dir="$HOME/.omnigent-chrome-browser" &
export OMNIGENT_CHROME_BROWSER_CDP_URL=http://127.0.0.1:9222
omnigent host --server https://omnigent.example.com
```

Add `--headless=new` to run Chrome without a window. The address may be the
`http://` debugging address or Chrome's `ws://` browser endpoint.

## Signing the browser in

Some sites admit a sign-in only from a managed browser: the identity provider
checks the Chrome profile itself, for example whether it is signed in to a
managed work account and carries the organization's policy. Signing in on a web
page inside the tab does not satisfy that check. For such sites, sign the
Chrome profile in to your managed work account. With your own Chrome, start
the same Chrome command without `--headless`, sign in to Chrome with the work
account, accept the managed-profile prompt, then restart Chrome with the
profile it moved the account into (`--profile-directory`).

Host-owned Chrome on a host with a screen can run that sign-in for you. It is
opt-in twice over: the host must own its Chrome (above), and the deployment
must have a profile setup setting (below) that says where sign-in starts and
which pages need it.

### Set up the browser from the tab

When a page needs a signed-in profile, the tab says "This browser needs to be
signed in to open this page." with **Set up browser** and **Not now**. **Not
now** puts the card away for that page so you can use it as it is.

**Set up browser** closes the host's headless Chrome and opens a visible Chrome
window on the host, on the same profile, at `setup_start_url`. In that window:

1. Sign in to your work account.
2. Accept when Chrome asks to make this a work profile. Chrome may move the
   sign-in to a new window; keep going there.
3. Finish any further sign-in until the deployment's done page loads.

The tab says "Finish signing in in the Chrome window on <host>." while this
runs, and **Cancel** closes the window and brings Chrome back as it was. The
window is visible because headless Chrome can't show security-key or passkey
prompts, and only the host can control it: while it is open, the tab and agents
can't reach Chrome.

Setup finishes when a tab in the new work profile reaches `setup_done_pattern`,
or, without one, when you close the window; either way Chrome must show a
signed-in account, or setup fails. The host then relaunches
headless Chrome on that profile and the same port, reopens each session's
pages. If you typed an address that bounced to the sign-in page, the tab opens
it again. A window with no
page change for 10 minutes, or closed without an account, ends setup: Chrome
comes back as it was, and the tab shows why with **Try again**.

One setup runs per host, and at most 3 start in 10 minutes, because each one
restarts the Chrome every session uses. While it runs, the Chrome browser tab
of every other session on the host says "Browser setup is running (started
from <session>)." and comes back on its own page when it ends. A host whose
Omnigent predates setup says it is too old to set the browser up; update
Omnigent on the host.

### What a signed-in browser shares

The host has one Chrome and one profile for all its sessions. Each session
keeps its own tabs, but cookies, sign-ins, site storage, permissions,
downloads and extensions are shared: signing in once signs every session in,
and signing out of a site in one session signs every session out.

**Agents can act as you.** Every agent in every session on the host can reach
this Chrome over the DevTools protocol and act as whoever it is signed in as:
read their mail and documents, and send or edit as them. Nothing stops an
agent from doing so, and agents keeping to their own session's tabs is a
convention, not enforced. Only sign it in on a host whose sessions you trust
with that account. The tab itself stays owner-only: people a session is shared
with never see the browser.

### Reset the browser

To sign the browser out, choose **⋯** > **Reset browser…** in the tab's
toolbar and confirm "Sign this browser out and delete its profile?". The host
stops Chrome, deletes its profile and setup state (it keeps the port), and
relaunches it signed out; every session's pages close. This is also the way
back after turning the profile setup setting off.

With the host stopped, the same reset runs from the command line:

```bash
omnigent host --reset-chrome-browser
```

It refuses while a host on this machine, or its Chrome, is running. The tab calls these owner-only
server routes, which other clients can call too:
`POST /v1/sessions/{session_id}/resources/chrome_browser/setup` (and
`GET .../setup` for the host's current setup state, `.../setup/cancel`,
`.../reset`).

### Telling the tab which pages need a signed-in profile

A deployment can tell the tab which pages mean the profile isn't signed in, so
it says "This browser needs to be signed in to open this page." instead of
showing a sign-in page that cannot succeed. The setting is JSON:

```json
{
  "setup_start_url": "https://sso.example.com/start",
  "setup_done_pattern": "https://app\\.example\\.com/home.*",
  "needs_setup_patterns": ["https://sso\\.example\\.com/(signin|remediate).*"],
  "first_setup_patterns": ["https://idp\\.example\\.com/.*"]
}
```

- `setup_start_url`: where a guided sign-in starts. Required; a setting without
  it is ignored.
- `setup_done_pattern`: a page that loads only for a fully signed-in profile.
- `needs_setup_patterns`: pages that always mean the profile needs signing in,
  such as the account sign-in or remediation pages.
- `first_setup_patterns`: pages that mean so only until the profile has been
  signed in once, such as an identity provider's page that is also an ordinary
  sign-in prompt.

Patterns are Python regular expressions matched against the whole page
address (`re.fullmatch`), so escape dots and end with `.*` to allow a query
string. Chrome's own managed-profile prompt (`chrome://managed-user-profile-notice`)
is recognized without any setting.

Set it in `OMNIGENT_CHROME_BROWSER_PROFILE_SETUP` on the server, which sends
it to every host that supports it while the `chrome_browser` feature is on
(code that builds the server app can pass `chrome_browser_profile_setup` to
`create_app` instead). A host without a server setting reads the same variable
itself:

```bash
export OMNIGENT_CHROME_BROWSER_PROFILE_SETUP='{"setup_start_url": "https://sso.example.com/start"}'
```

When both are set, the server's value wins. A server-side setting takes effect
on a host's next connection, for sessions started after it. An empty value
turns the check off; invalid JSON or an invalid pattern also turns it off and
logs one warning. Page addresses are never logged above debug level.

## Limits and safety

- The DevTools protocol has no sign-in, so the runner only accepts an address
  on `localhost`, `127.0.0.1` or `[::1]`. To reach a Chrome on another machine,
  forward its port to the host yourself.
- The tab is owner-only. The host has one Chrome for all its sessions, so a
  viewer of one session would also see pages from the others; people a session
  is shared with see "Only the session owner can see this browser."
- Anyone who owns a session on the host can drive this Chrome, including any
  site it is signed in to. Use a dedicated profile, not your everyday one.
- The address bar opens `http` and `https` addresses only.
- Chrome's own dialogs cannot be shown in the picture. Alerts and leave-page
  prompts are accepted, confirm and prompt dialogs are dismissed, and the pane
  says which happened.
- When the session's runner isn't connected, the tab says the session isn't
  running and offers **Retry** instead of reconnecting on its own.
- A managed profile's policy can stop the tab showing some pages, such as a
  force-installed extension's New Tab page. Those tabs are left out of the
  picker until they show another page; if no other tab is open, the pane opens
  a blank one.
- The pane follows one tab at a time; pick another from the toolbar when Chrome
  has several. When the same Chrome is open in several windows, the last one
  resized sets the page size for all of them.
- The picture is a stream of JPEG frames relayed through the server, so expect
  more delay than a local browser, growing with the distance to the host.
