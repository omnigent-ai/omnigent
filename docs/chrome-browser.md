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

2. On the host, start Chrome with a debugging port and a profile of its own,
   then give the runner that address before `omnigent host` starts:

   ```bash
   google-chrome --remote-debugging-port=9222 --user-data-dir="$HOME/.omnigent-chrome-browser" &
   export OMNIGENT_CHROME_BROWSER_CDP_URL=http://127.0.0.1:9222
   omnigent host --server https://omnigent.example.com
   ```

   Add `--headless=new` to run Chrome without a window. The address may be the
   `http://` debugging address or Chrome's `ws://` browser endpoint.

Then open a session on that host and choose **+** > **Chrome browser** in the
workspace.

## Signing the browser in

Some sites admit a sign-in only from a managed browser: the identity provider
checks the Chrome profile itself, for example whether it is signed in to a
managed work account and carries the organization's policy. Signing in on a web
page inside the tab does not satisfy that check. For such sites, sign the
Chrome profile in to your managed work account: start the same Chrome command
without `--headless`, sign in to Chrome with the work account, accept the
managed-profile prompt, then restart Chrome with the profile it moved the
account into (`--profile-directory`). These manual steps have not been verified
end to end with Omnigent yet.

A signed-in profile is shared with everything on the host. Every agent in every
session on the host can reach this Chrome over the DevTools protocol and act as
whoever it is signed in as: read their mail and documents, and send or edit as
them. Nothing stops an agent from doing so. Only sign it in on a host whose
sessions you trust with that account.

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
  picker until they show another page; if no other tab is open, the pane opens
  a blank one.
- The pane follows one tab at a time; pick another from the toolbar when Chrome
  has several. When the same Chrome is open in several windows, the last one
  resized sets the page size for all of them.
- The picture is a stream of JPEG frames relayed through the server, so expect
  more delay than a local browser, growing with the distance to the host.
