# Chrome browser

The Chrome browser tab shows a Chrome that runs on a session's host as a live
picture in the workspace. Only the session's owner can see it, and they can
click, type, scroll and navigate in it. It works in a plain browser tab and in
the desktop app.

It is separate from the desktop app's embedded Browser tab. When the host owns
its Chrome (below), the agent's `browser_*` tools drive it instead of the
embedded Browser tab, so you watch the agent work in the Chrome browser tab;
see [Agents in the host's Chrome](#agents-in-the-hosts-chrome). An agent can
also use any Chrome through a tool that speaks the DevTools protocol.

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

The host's owner can turn this on in **Settings** > **General** > **Chrome
browser** > **Run a Chrome browser on this host**, after picking the host under
**Machine**. The host starts or stops its Chrome right away, without a restart,
and saves the choice in its `config.yaml`. Sessions started afterwards get the
Chrome browser; a session whose runner was already running gets it the next
time it starts. Turning it off reaches every session at once: the host creates
`<data dir>/chrome-browser/turned-off`, so runners that still have Chrome's
address say no Chrome browser is set up instead of reconnecting. If the host
can't create that file, it leaves Chrome on and Settings says why. Hosts that share a data
folder share the profile, its port and that file. One host runs Chrome on the
profile at a time, but once it turns Chrome off or stops, another host on the
folder can turn it on; runners of either host that were given Chrome's address
then use that Chrome.

Or set this in the host's `config.yaml` (`~/.omnigent/config.yaml`), which also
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
- encrypts that profile's cookies and sign-ins with Chrome's fixed fallback key
  (`--use-mock-keychain`, `--password-store=basic`) instead of a key in the
  macOS Keychain or a Linux keyring, so its Chrome doesn't ask for your login
  password. On disk, only the profile folder's owner-only permissions protect
  them. A profile an older host encrypted with the Keychain or a keyring loses
  its saved sign-ins once after the update: sign in again, or reset the browser;
- picks a free loopback port once, saves it in
  `<data dir>/chrome-browser/state.json` and reuses it on every launch, so
  sessions keep the same address when Chrome restarts;
- restarts Chrome with a growing delay if it exits, stops a Chrome an earlier
  host left running on the profile, and stops Chrome when the host stops,
  including on `SIGTERM` or `SIGHUP`;
- renders pages at 2x (`--force-device-scale-factor=2`), so the tab is sharp on
  high-DPI screens. Each viewer's frames are scaled down to its own screen, which
  saves bandwidth but not rendering: Chrome still draws four times the pixels,
  and pages may load higher-density images, even when every viewer is at 1x.

Only one host on a machine owns the profile. A second host using the same data
folder, such as a local host next to a remote one, reports that the profile is
in use and runs without its own Chrome.

If something else is listening on the saved port, the host does not move to
another one: the tab briefly shows which port is taken each time it reconnects,
and Chrome starts once the port is free. To choose a new port, stop the host, remove `"port"` from
`state.json` and start it again.

The host looks for `google-chrome`, `chromium` and the usual macOS install
locations. Set `OMNIGENT_CHROME_BROWSER_BINARY` to use another Chrome or
Chromium binary.

Each session works in its own tabs of that one Chrome:

- A session opens its own blank tab the first time its tab is shown, and the
  workspace rail lists, opens and closes only its own tabs.
- Pop-ups and links opened in a new tab belong to the session whose tab opened
  them.
- A tab no session owns, such as one an agent opened directly, goes to the next
  session whose Chrome browser tab connects, and that session's user can drive
  it.
- When the server stops a runner, the tabs of each session it was the current
  runner for are closed, including a session `/clear` continued on it and any
  pop-ups those tabs opened while nobody watched. They close even when the host
  can't record it in its state file. A session's current runner is
  the one launched for it last, else the one that last showed its tabs. Relaunching a session keeps its tabs. A runner that exits by itself, or a
  session deleted without stopping its runner, leaves its tabs open until
  Chrome restarts. When Chrome restarts, every session gets a fresh tab.

Agents that reach Chrome over its DevTools port directly, rather than through
their `browser_*` tools, keep to their session's tabs by convention; the host
doesn't enforce it.

### Agents in the host's Chrome

While the server has `chrome_browser` and `chrome_browser_agent_tools` on
(`OMNIGENT_FEATURES=chrome_browser,chrome_browser_agent_tools`; the second is
off by default, and stays off until host Chrome gets a network-level egress
proxy, [#17133](https://github.com/omnigent-ai/omnigent/issues/17133)) and the
session's host owns its Chrome and hasn't turned it off in Settings, the
agent's `browser_*` tools use that Chrome, whichever app the session is open in. A Chrome you bring yourself is not driven this way, nor is an
agent whose `os_env.sandbox` turns its network off or enforces any network
policy (egress rules, TCP routes, an SSH broker), since the browser would get
around it, nor an agent whose spec the runner couldn't load, nor a `pi-native`
session (Pi registers its tools once, when it starts, so they couldn't follow
the feature turning on or off). In those cases,
and without host-owned Chrome, the tools drive the desktop app's embedded
Browser tab as before. The runner reads the flags when it connects to the
server, and the server's live answer rides on each message it sends the runner
and on session start, so turning them on or off is heard from the next one.
While they're on, the runner also reads them again at most every 30 seconds,
on an agent action or, while a tab is watched, on a timer, so turning one off
is heard within that even with no message; while they're off, or no tab is
watched and no agent acts, it doesn't ask. Each agent action also reads the
session's browser-tools label and opens its own DevTools connection; each watched tab keeps
one more open, and the policy's DNS answers are cached for 30 seconds per
origin, each lookup bounded at 5 seconds (a slower one counts as not public).

- The agent acts in the tab the session's Chrome browser tab shows, else the
  tab it used last, else the session's first tab, else a new tab of its own.
  A session's browser actions run one at a time.
- The tools work as in the desktop app, which supplies their page scripts:
  `browser_navigate`, `browser_snapshot` (the same tree and refs),
  `browser_click`, `browser_type`, `browser_press_key`, `browser_hover`,
  `browser_scroll`, `browser_select_option`, `browser_check`,
  `browser_screenshot`, `browser_go_back`, `browser_go_forward` and
  `browser_reload`. Clicks, keys and typing are real input, with the desktop's
  checks: a covered or moving element, a native picker or `<select>`, a file
  picker, or a page that navigated mid-action is refused with its reason.
  `browser_drag` and `browser_tabs` aren't offered here yet. The desktop app's
  **Advanced browser tools for agents** switch, when off, still limits the
  agent to the first five.
- The agent may open only what the desktop app lets agents open: http(s)
  pages on public addresses, plus this host's own `localhost` (but not the
  host Chrome's DevTools port). The agent drives only the Chrome the host
  started: if the host couldn't start it, or something else holds its port,
  the agent's browser tools refuse rather than use that browser.
- Once the agent has used a tab, every HTTP(S) request the tab makes, its
  cross-site frames and dedicated workers included, waits for that policy
  before it is sent, between actions too, as in the desktop app's agent views,
  for as long as the runner watches the tab. When it stops watching while the
  tab stays open (the feature turned off, the runner stopped, or, past 64
  watched tabs, the least recently used idle one let go), it sends the tab to
  `about:blank` first, so the page doesn't keep running without the guard. It
  can't when the runner is killed (a forced stop, out of memory), when the
  watch's own DevTools connection drops, or when the watch fails: then the
  page stays loaded with its requests no longer held, until it navigates or the
  tab closes. The agent is still refused that page, since its next action
  there never saw it load.

  While the tab is watched, a redirect or a link to a private, link-local or
  metadata address is refused. This holds for your own browsing in that tab as
  well: a private or intranet page you open there is refused too. Use a tab the
  agent hasn't used for those. Not held, until the egress proxy: a service or
  shared worker's own requests (it runs outside the tab), and a pop-up's
  requests before the agent's first action in it.
- The runner also watches where those tabs' pages actually connected. A page
  that reached a non-public address (a name that resolved to one for Chrome,
  say), including through a redirect on the way, or opened a WebSocket to one,
  isn't shown to the agent. Chrome's
  DevTools protocol can't stop a WebSocket before it connects, so during an
  action such a page is cancelled once seen (sent to `about:blank`, which ends
  its connections), and between actions it's only hidden. The desktop app,
  unlike host Chrome, also blocks agent WebSockets before they connect. Nor is
  a page the runner didn't see load shown, such as one open before the agent's
  first action; the agent can reload it, or navigate away.
- While the agent sends input to the tab you're watching, your clicks, typing
  and navigation in that tab are ignored, and the tab says so. While it only
  waits for a page to load, you can still go back or reload.
- The agent uses the Chrome's sign-ins, so any agent on the host can act as
  the accounts signed in there.

### Bring your own Chrome

Start Chrome with a debugging port and a profile of its own, then give the
runner that address before `omnigent host` starts. Setting this address turns
host-owned Chrome off, and every session sees every tab:

```bash
google-chrome --remote-debugging-port=9222 --user-data-dir="$HOME/.omnigent-chrome-browser" &
export OMNIGENT_CHROME_BROWSER_CDP_URL=http://127.0.0.1:9222
omnigent host --server https://omnigent.example.com
```

Add `--headless=new` to run Chrome without a window. Headless Chrome streams
one pixel per CSS pixel, which looks soft on high-DPI screens; add
`--force-device-scale-factor=2`, as host-owned Chrome does, for sharp frames.
Viewers on standard screens still get frames at their own density. The address
may be the `http://` debugging address or Chrome's `ws://` browser endpoint.

### Your Mac's Chrome

On a Mac, the desktop app can run Google Chrome itself, so the Chrome browser
tab works for a session on any host, even one with no Chrome or no screen. The
server's `chrome_browser` feature turns this on; nothing else is needed on the
server or the host. The Mac needs the desktop app and Google Chrome in
`/Applications`.

- **The host's Chrome wins.** The tab first attaches to the host. Only when the
  host says it has no Chrome does the desktop show its own; while the host's
  runner is offline, the tab says so, as it does without a Mac. The one
  exception is a session whose agent acts in this Mac's Chrome (a host can own a
  Chrome its agent doesn't drive): the tab shows the Mac's Chrome, the one the
  agent uses, from its first action until you stop the agent using it, when it
  goes back to the host's Chrome at once. (Each desktop window learns this from
  the agent's actions it runs, so another window or a reload shows the host's
  Chrome until the agent's next action; the tab checks the session is still
  bound to this Mac each time it attaches, reconnects included, and goes back to
  the host's Chrome when an action runs in the embedded Browser.)
- **Where it runs.** Chrome runs headless on the Mac, at 2x, driven over a
  DevTools pipe: it has no debugging port, so no other program on the Mac can
  reach it. Frames go straight from Electron to the tab and never reach the
  server. Opening the tab on a Mac binds the session to that Mac. Another device
  or a plain browser tab shows "This session's Chrome runs in the Omnigent
  desktop app on your Mac" instead; another Mac's desktop app also offers
  **Use this Mac's Chrome instead**.
- **One profile.** All of your sessions on a server share one Chrome profile on
  the Mac, so a sign-in serves them all. Each session has its own tabs.
- **Agents.** A session's agent uses this Chrome only after you allow it for that
  session, on its first browser action; an action whose dialog is still open as
  its time runs out tells the agent it's waiting for you. **⋯** > **Stop this
  session's agent using this Chrome** takes that back: the agent's browser
  actions are refused at once until you choose **⋯** > **Let this session's
  agent use this Chrome…** (after a reload, its next action asks again). After a
  "Don't Allow", that item asks again at once. Agents open http(s) pages only. They can always
  open this Mac's own loopback (`localhost`, `127.0.0.0/8`, `[::1]`,
  `*.localhost`, and names that resolve only to loopback), whichever host the
  session runs on, so sign-in checks that call a local agent (such as Okta
  FastPass) work. They never open other private or metadata addresses, or names
  that resolve to them. Once the agent has used a tab, that tab's rule holds for
  your own browsing in it too, and the tab says when it blocked a page. The
  Mac's Chrome grants Chrome's own loopback permission to every page in it, your
  own included, since Chrome would otherwise refuse public pages the Mac's
  loopback; its checks for other private addresses stay on. Answers you gave
  before this rule stay valid: a session you allowed isn't asked again.
  Agents with a limited network, and a session you share with others, always use
  the app's own browser.
- **Downloads and dialogs.** Chrome downloads nothing; the tab says when the page
  it shows tried to. A page's alert or confirm dialog can't show in the picture,
  so it's answered (an alert accepted, a confirm dismissed) and the tab says so.
- **Whose Chrome.** Only the session's owner sees it: anyone else, or a desktop
  that couldn't read the session's binding, gets the usual message instead.
  Each account signed in to a server has its own profile on the Mac.
- **Without Google Chrome**, the tab says to install it, and nothing is bound to
  that Mac.

Sign-ins run on the Mac, from the tab's **⋯** menu:

- **Add sign-ins…** > **Sign in in a Chrome window** opens Chrome in a window on
  the shared profile at the start page (http or https). Sign in, then close the
  window; Chrome goes back to headless, and the tab comes back on the page it
  showed, after a **Cancel** too.
- **Sites that check the device**, such as an organization's sites whose
  identity provider accepts only a managed Chrome profile, need the Mac's Chrome
  signed in as one. On a page that says so, the tab offers **Sign in**: the
  sign-in window opens at Chrome's account sign-in; sign in with your work
  account and accept when Chrome asks to make it a work profile. The Mac's
  Chrome then uses that profile. Copying sign-ins doesn't make a profile managed.
- **Okta Verify.** A sign-in that opens Okta Verify does so with a link of Okta
  Verify's own scheme, which headless Chrome can't ask about. The tab hands the
  shown page's Okta Verify link, and no other app's, to macOS, at most once
  every 5 seconds, and says so.
- **Import** in the toolbar (also **⋯** > **Add sign-ins…** > **Import from
  Chrome**) brings your everyday Chrome's sign-ins over: **All sites** by
  default, or **Only the sites I choose**. Those start from the server's
  `copy_sign_in_domains` (read from `GET /v1/chrome_browser/profile_setup`), and
  you can add or remove sites for this import. As on a host, a site includes its
  subdomains and its parent domains' cookies, and whole top-level domains or
  shared suffixes such as `co.uk` or `github.io` are refused. The desktop app
  asks you to confirm, naming the sites that have cookies and how many each has
  (or that none has), before it touches the Keychain; macOS then asks whether
  Omnigent may use "Chrome Safe Storage". Choose **Allow**, not **Always
  Allow**, which would let Omnigent read the key again without asking. The key
  and the cookies stay in the desktop app.
- The server's `needs_setup_patterns` and `first_setup_patterns` apply here as on
  a host: on a page they match, the tab offers the sign-in window. A
  `first_setup_patterns` page stops counting once a sign-in window has finished
  since the desktop app started, until **Reset browser…**. The Mac runs only
  patterns in a small grammar that can't take long to match: text, escapes,
  `.` and character classes, at most one varying repeat of one of those besides
  a trailing `.*`, and unrepeated groups of plain-text alternatives none of which
  begins another, such as `(signin|remediate)`. Other patterns, Python-only
  syntax included, are skipped on the Mac; use prefixes for anything more.
- **Reset browser…** deletes the shared profile, signing it out everywhere.

## Make it the default browser

With the feature on, **Settings** > **General** > **Links** has **Default
browser** in place of the "Open links in the in-app browser" switch. It is one
choice, kept on this device, for where Omnigent opens a page for you:

- **System browser** opens chat links in your usual browser.
- **In-app browser** (desktop app only) opens them in the session's Browser
  tabs, as the switch did.
- **Chrome browser** opens them in the session's Chrome browser tab, opening
  the tab if it isn't open. In the desktop app, the workspace's new browser tab
  (⌘T) opens the Chrome browser, showing the session's Chrome tabs, when it isn't
  in the rail, and a new Chrome tab once it is.

The switch's setting carries over: on becomes **In-app browser** and off
becomes **System browser**. In a plain browser, which has no in-app browser,
only **System browser** and **Chrome browser** are offered. Cmd/Ctrl+click
opens the link in the chosen browser too, and Shift+click always opens your
system browser.

If the Chrome browser tab can't open the link, the link goes to the in-app
browser, or else your system browser. That happens when you aren't the
session's owner, the session isn't running, browser setup is running, the page
needs a signed-in profile (the tab keeps its **Set up browser** card), or the
tab doesn't connect within 10 seconds. In a plain browser, the tab offers the
link to open in a new tab instead. With the feature off, the switch and links
work as they did before.

## Signing the browser in

Some sites admit a sign-in only from a managed browser: the identity provider
checks the Chrome profile itself, for example whether it is signed in to a
managed work account and carries the organization's policy. Signing in on a web
page inside the tab does not satisfy that check. For such sites, sign the
Chrome profile in to your managed work account. With your own Chrome, start
the same Chrome command without `--headless`, sign in to Chrome with the work
account, accept the managed-profile prompt, then restart Chrome with the
profile it moved the account into (`--profile-directory`). These manual steps
have not been verified end to end with Omnigent yet.

Host-owned Chrome on a host with a screen can run that sign-in for you, in a
visible Chrome window on the host. The host must own its Chrome (above). Start
it yourself from the tab's menu (below), or, when the deployment has a profile
setup setting (further below), from the card the tab shows on a page that needs
a signed-in profile.

### Okta Verify and managed profiles

The host's headless Chrome grants Chrome's own loopback permission to every
page in it, so a sign-in's device check that calls a local agent (such as Okta
FastPass) can work. Chrome takes the grant back whenever a DevTools client that
gave it leaves, so the host keeps its client while Chrome runs and renews the grant
every 2 seconds. With your own Chrome (`OMNIGENT_CHROME_BROWSER_CDP_URL`, no
host-owned Chrome), or under an older host, the tab's viewer gives and renews it
while it's open. It's browser-wide there too, so every tab in that Chrome's profile
can reach the loopback while a viewer is open, not only the tab's own pages. That holds for any site, not just a sign-in's: a page you
or an agent open there can reach services on the host's loopback that don't
check who's calling, as on the Mac's Chrome. Chrome keeps refusing other private
addresses. When a page opens Okta Verify by its own app link
(`com-okta-authenticator:`), which headless Chrome can't ask about, the host
hands that link, and no other app's, to the tab, at most once every 5 seconds.
The desktop app opens Okta Verify when the session's host is this Mac.
Elsewhere, such as a remote host, the tab offers **Sign in** in a Chrome window
instead. On an identity provider's page that accepts only a managed Chrome
profile, the tab offers the same **Sign in**: sign in with your work account and
accept when Chrome asks to make it a work profile.

### Sign in from the tab's menu

Choose **⋯** > **Add sign-ins…** in the tab's toolbar. The item is
there when you own the session and its host, the host owns its Chrome, and the
host's Omnigent is new enough. It needs no profile setup setting.

The dialog lists the ways to add sign-ins:

- **Import from Chrome** (recommended, listed first; also **Import** in the
  toolbar): bring your sign-ins over from your everyday Google Chrome on the
  host. See below.
- **Sign in in a Chrome window**, for a work-account sign-in or sites you aren't
  signed in to yet. It's offered when the host has a screen (macOS, or Linux
  with `DISPLAY` or `WAYLAND_DISPLAY`) and Google Chrome installed.

**Sign in in a Chrome window**
asks for a **Start page**, filled in with the tab's current page:
the page the sign-in window opens at. Use your sign-in page if the current one
keeps refusing. It must be an `http://` or `https://` address. **Open sign-in
window** then runs the same setup as below at that page: sign in, accept the
work-profile prompt if Chrome shows one, and close the Chrome window when you
are done. Setup finishes when the window closes and Chrome shows a signed-in
account. When the deployment has a profile setup setting, the page you chose
replaces its `setup_start_url`. Its `setup_done_pattern`, if any, also ends
setup when that page loads, but closing the signed-in window ends it too,
because the page you chose may be on another site.

If the window closes before Chrome shows an account, the tab says why and
offers **Try again**, which opens the same start page. Only the tab that
started the sign-in says why it failed; after a reload, or in another window,
the tab shows the page as usual. The menu item appears once the host answers
that it can open the window, and the tab asks again each time it reconnects,
for example after the host restarts.

### Copy from your Chrome

When you are already signed in to a site in your everyday Google Chrome on the
host, the host's Chrome can take that site's cookies instead of you signing in
again. Choose **Import** in the tab's toolbar, or **⋯** > **Add sign-ins…** >
**Import from Chrome**. It works on macOS hosts only for now; Linux and Windows
hosts aren't supported yet.

It imports **All sites** by default: every unexpired cookie of the profile,
each counted for its own site. A host whose Omnigent predates this takes chosen
sites only, and says so. **Only the sites I choose** lists the **Sites** to
copy. Each site includes its subdomains, and
the domain cookies of its parent domains, where single sign-on often keeps its
cookie: `app.example.com` also copies `x.app.example.com` and `.example.com`'s
domain cookies, but not `evilexample.com` or `example.com`'s host-only ones. The
list starts with the host's `copy_sign_in_domains` setting (below); add or remove
sites for this copy only. Press Enter to add one; a pasted address is trimmed to
its host. With no setting, the list starts empty and suggests the current page's
site. A site is a bare domain such as `example.com`: no `https://`, path, port or
`*`, not a top-level domain alone, and an IP address only in full.

The choice also names the source: Google Chrome, the profile you used last
(from Chrome's `Local State`; `Default` if it names none). **Import** then:

1. copies that profile's cookie database, with its `-wal` or `-journal` file,
   into a private temporary folder, again if Chrome wrote to it meanwhile, and
   reads the listed sites' unexpired cookies from the copy. Your everyday
   Chrome and its files are only read, never changed, and it keeps running. If
   none of the listed sites has cookies, the copy stops here and says so;
2. reads Google Chrome's "Chrome Safe Storage" key from your login Keychain,
   in the host's own process (Security.framework), and decrypts the cookie
   values with it. On the Mac's screen, macOS asks whether the program running
   the host may use "Chrome Safe Storage". It names that program, usually
   `python3` or the Python that runs `omnigent host`, not Omnigent, and may ask
   for your login password. It asks on every copy. Choose **Allow**: **Always
   Allow** would let any script that Python runs, agents included, read the key
   without asking again. That key decrypts all of Chrome's cookies and its saved
   passwords, not just the sites you copy;
3. adds the cookies to the host's running Chrome over the DevTools protocol
   (`Storage.setCookies`), then reads them back. Chrome doesn't restart, and
   every session's pages stay open.

The tab then says "Imported your sign-ins for M sites", names any listed site your
Chrome had no cookies for, any site with a cookie the host's Chrome didn't take,
and how many cookies couldn't be read. Session cookies (ones that last only
until Chrome closes) are copied too, and last until the host's Chrome next
restarts. Partitioned cookies are left out. A cookie set in the last few seconds
may not be in your Chrome's file yet; try again a little later. Sites that tie a
sign-in to the original browser, such as device-bound sessions, need **Sign in
in a Chrome window**.

The copy refuses, before it adds anything, when:

- the host isn't a Mac;
- there's no everyday Chrome on the host (`~/Library/Application
  Support/Google/Chrome`), or it has no cookies;
- that folder or its cookie file belongs to another user;
- macOS doesn't allow the Keychain read, the prompt isn't answered within 90
  seconds, or the key isn't in the login Keychain;
- no one is signed in at the Mac's screen, so macOS has no one to ask (for
  example a host started over SSH);
- the last prompt was turned down or went unanswered less than a minute ago, or
  is still waiting for an answer;
- the host doesn't own its Chrome, its Chrome isn't running, or setup, a reset
  or another copy is running.

Where the host offers it, each refusal points to **Sign in in a Chrome
window**. A site is refused when it's a top-level domain or one of a few common
shared suffixes, such as `co.uk` or `github.io`; that list isn't the whole public
suffix list, so check what you type. Cookies that aren't in
Chrome's `v10` format, or don't decrypt, are skipped and counted. A copy doesn't
restart Chrome, so it doesn't count toward setup's 3 starts in 10 minutes.

### Set up the browser from the tab

When a page needs a signed-in profile, the tab says "This browser needs to be
signed in to open this page." with **Set up browser** and **Not now**.
**Set up browser** goes straight to the sign-in window, without the
**Add sign-ins…** dialog. **Not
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
it again. The window stays open as long as you need, through the identity
provider's sign-in, MFA and Chrome's work-profile prompt; **Cancel** in the tab
ends it. A window closed without an account ends setup: Chrome comes back as it
was, and the tab shows why with **Try again**. However setup ends, Chrome's next
launch uses the profile it ended signed in on, such as the work profile a
sign-in created.

One setup runs per host, and at most 3 start in 10 minutes, whichever way they
start, because each one restarts the Chrome every session uses. While it runs, the Chrome browser tab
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
with that account.

The same holds for copied cookies: once a site's cookies are in the host's
Chrome, any agent on the host can use that site as you, until they expire or you
sign out of the site in the tab or reset the browser. Signing out in your
everyday Chrome doesn't sign the host's Chrome out. Copy only the sites you want
agents to use, and never a whole provider's domain you didn't mean to share.

The host's Chrome serves the DevTools protocol on a loopback port with no
password. So any program, and any other user, on the host computer can read
every cookie in it, the copied ones included, with `Storage.getCookies`. In your
everyday Chrome those cookies were protected by the Keychain; here they aren't,
and on disk only the profile folder's permissions protect them.
Only copy into a host whose other programs and users you trust with those
sites.

While it copies, the host process holds Chrome's Keychain key, which decrypts
every cookie and saved password your everyday Chrome stores, and the plaintext
values of the copied cookies. It keeps both in memory only, never in a file or a
log, and drops them when the copy ends. The tab itself stays owner-only: people
a session is shared with never see the browser.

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

It refuses while a host on this machine, or its Chrome, is running. The tab
calls these server routes, which other clients can call too:
`POST /v1/sessions/{session_id}/resources/chrome_browser/setup` (and
`GET .../setup` for the host's current setup state, `.../setup/cancel`,
`.../reset`). They are for the session's owner, who must also own the host.
The `POST` takes an optional JSON body `{"start_url": "https://..."}` to open
the window at that page, with or without a setting; a host too old for it
answers `not_supported`. The `GET` answers `"sign_in_available": true` when the
host can open the window, and `"copy_sign_ins_available": true` when it can
copy cookies from your Chrome. `POST .../copy_sign_ins` takes
`{"domains": ["example.com"]}` (the host's `copy_sign_in_domains` when
omitted) and answers `copied`, `domains`, `domains_without_cookies`,
`domains_rejected` and `skipped`; `refused` with a `reason`; or `failed` (502)
when the host's Chrome stopped answering partway. `GET .../copy_sign_ins` says
which profile and sites a copy would use, or why it can't run, without reading
the Keychain.

### Telling the tab which pages need a signed-in profile

A deployment, or a host's owner, can tell the tab which pages mean the profile
isn't signed in, so it says "This browser needs to be signed in to open this
page." instead of showing a sign-in page that cannot succeed. The setting is
JSON:

```json
{
  "setup_start_url": "https://sso.example.com/start",
  "setup_done_pattern": "https://app\\.example\\.com/home.*",
  "needs_setup_patterns": ["https://sso\\.example\\.com/(signin|remediate).*"],
  "first_setup_patterns": ["https://idp\\.example\\.com/.*"]
}
```

- `setup_start_url`: where a guided sign-in starts. Required unless the setting
  has `copy_sign_in_domains`; a setting with neither is ignored.
- `setup_done_pattern`: a page that loads only for a fully signed-in profile.
- `needs_setup_patterns`: pages that always mean the profile needs signing in,
  such as the account sign-in or remediation pages.
- `first_setup_patterns`: pages that mean so only until the profile has been
  signed in once, such as an identity provider's page that is also an ordinary
  sign-in prompt.
- `copy_sign_in_domains`: the sites **Copy from my Chrome** starts with, as
  bare lowercase domains (`["example.com"]`). With only this key,
  `setup_start_url` may be left out. Such a setting covers no page and runs no
  guided setup.

Patterns are Python regular expressions matched against the whole page
address (`re.fullmatch`), so escape dots and end with `.*` to allow a query
string. To give plain addresses instead, set the field's match to `"prefix"`:
`setup_done_match`, `needs_setup_match` or `first_setup_match`. A page then
matches when its address starts with the given one, and an address that is
just an origin, like `https://sso.example.com`, matches only pages on that
host, not `https://sso.example.com.evil.test/`. A prefix must be an `http://`
or `https://` address with a host; its scheme and host are stored in lower case,
as Chrome shows them. Without a match key a field is a regular expression:

```json
{
  "setup_start_url": "https://sso.example.com/start",
  "setup_done_pattern": "https://app.example.com/home",
  "setup_done_match": "prefix",
  "needs_setup_patterns": ["https://sso.example.com/signin"],
  "needs_setup_match": "prefix"
}
```

A host whose Omnigent predates the match keys reads every pattern as a regular
expression, so the server sends such hosts each prefix as the equivalent
expression instead.

Patterns run against every page address the tab shows, so keep them
simple and avoid ones that backtrack heavily, such as nested repeats like
`(a+)+`. While a setting is present, Chrome's own managed-profile prompt
(`chrome://managed-user-profile-notice`) is recognized too; without one, the tab
never covers a page.

Set it in `OMNIGENT_CHROME_BROWSER_PROFILE_SETUP` on the server, which sends
it to every host that supports it while the `chrome_browser` feature is on (a
setting with only `copy_sign_in_domains` goes only to hosts that can copy)
(code that builds the server app can pass `chrome_browser_profile_setup` to
`create_app` instead). A host without a server setting reads the same variable
itself:

```bash
export OMNIGENT_CHROME_BROWSER_PROFILE_SETUP='{"setup_start_url": "https://sso.example.com/start"}'
```

#### Set it for one host in Settings

The host's owner can also save a setting on the host itself: **Settings** >
**General** > **Chrome browser** > **Advanced: profile setup**, with the host
picked under **Machine**. It has a **Sign-in start page**, a **Signed in when
this page loads** address, a **Needs sign-in** list (`needs_setup_patterns`)
a **Needs sign-in until the first sign-in** list (`first_setup_patterns`),
one address per line, and **Sites to copy from your Chrome**
(`copy_sign_in_domains`), one site per line. Addresses are prefixes; tick the box under a field to
give regular expressions instead. Clearing every field and saving removes the
setting. The host saves it under `host:` in its `config.yaml` as
`chrome_browser_profile_setup`, keeping the other settings in that file (but
not its comments) and any other key the setting holds, and uses it for
sessions started afterwards, without a restart. Only the host's owner can see
or change it, and a host whose Omnigent predates it says it is too old.

The host takes the sign-in fields and the sites to copy separately, each from
the first of these that sets it: the server's value, the host's saved one, then
the host's own `OMNIGENT_CHROME_BROWSER_PROFILE_SETUP`. A setting sets the
sign-in fields when it has a `setup_start_url`, and the sites when it has
`copy_sign_in_domains`. So a server value that only lists sites leaves the
host's own sign-in setup in force, and one with only sign-in fields leaves the
host's own sites. Settings shows each part from where the host takes it: a part
the server sets is read-only with a note that your deployment sets it, and the
other stays editable. Saving is refused (`set_by_deployment`) only when the
server sets both. While only the host's variable applies, Settings shows its
value, says it comes from the host's environment, and saving stores it on the
host in its place. Settings calls `GET` and
`PUT /v1/hosts/{host_id}/chrome_browser/profile_setup`
(`{"profile_setup": {...}}`, or `null` to remove it).

The server reads its variable when
it starts, so restart it after changing the value; the new value then reaches
each host on its next connection, for sessions started after it. On the server, an
empty or invalid value sends nothing, so each host falls back to its own
variable; to turn the check off everywhere, unset it on the hosts too or turn
off the `chrome_browser` feature. On a host, an empty value turns the check
off, and invalid JSON or an invalid pattern also turns it off and logs one
warning. Page addresses are never logged above debug level.

## Limits and safety

- The DevTools protocol has no sign-in, so the runner only accepts an address
  on `localhost`, `127.0.0.1` or `[::1]`. To reach a Chrome on another machine,
  forward its port to the host yourself.
- The tab is owner-only. The host has one Chrome for all its sessions, so a
  viewer of one session would also see pages from the others. People a session
  is shared with get no Chrome browser entry, and the server refuses them with
  "Only the session owner can see this browser."
- Anyone who owns a session on the host can drive this Chrome, including any
  site it is signed in to. Use a dedicated profile, not your everyday one.
- The address bar opens `http` and `https` addresses only.
- Chrome's own dialogs cannot be shown in the picture. Alerts and leave-page
  prompts are accepted, confirm and prompt dialogs are dismissed, and the pane
  says which happened.
- When the session's runner isn't connected, the tab says the session isn't
  running, redials every few seconds (up to every 30 seconds), and offers
  **Retry** to dial at once.
- A managed profile's policy can stop the tab showing some pages, such as a
  force-installed extension's New Tab page. Those tabs are left out of the
  rail until they show another page; if no other tab is open, the pane opens
  a blank one.
- Each Chrome tab is a tab in the workspace rail; the pane shows the one picked
  there. The rail refreshes the list while the Chrome browser is on screen, so
  tabs opened meanwhile appear the next time it is. When it is shown again, the
  host shows the tab it showed last, and the rail follows. A chat link opens in
  a new Chrome tab.
- Tabs aren't restored. After the session is stopped or Chrome restarts, the
  session starts again with a single blank tab, as before Chrome tabs were
  rail tabs; the rail's remembered list is only what it shows until the host
  reports. Reopening the pages left open could come back as a change of its own.
- When the same Chrome is open in several windows, the last one resized sets
  the page size for all of them.
- The picture is a stream of JPEG frames relayed through the server, so expect
  more delay than a local browser, growing with the distance to the host.
