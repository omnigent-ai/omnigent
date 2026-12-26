# Desktop viewer

A session's **Desktop** main-pane view shows its host's graphical desktop live, through the Omnigent server, and takes clicks, typing, scrolling and paste. Only the host's owner gets it. It is off unless the server enables `desktop_viewer` and the host was started with `OMNIGENT_DESKTOP_VNC_ADDR` naming a VNC server on the host (for example `127.0.0.1:5900`). Design: [designs/DESKTOP_VIEWER.md](../designs/DESKTOP_VIEWER.md).

## Sub-features

- `desktop-viewer-mode`: a session bound to such a host, opened by the host's owner, offers Desktop beside Chat (and Terminal for terminal-first sessions) in the header's view switcher, or in the header menu on a phone. The view-mode shortcut (⌘⌥\ / Ctrl+Alt+\) cycles through the offered views. The choice is remembered per session in this browser tab and in the address (`?view=desktop`); when Desktop isn't offered (flag off, another person's host, an older host or server, the host's tunnel on another replica) the session opens in Chat instead.
- `desktop-viewer-view`: the desktop scales to fit the pane and never asks the VNC server to resize. Other viewers and agents share the same desktop at the same time.
- `desktop-viewer-input`: mouse, keyboard and wheel input always reach the desktop; there is no view-only mode. Text the desktop copies goes to the browser's clipboard when the browser allows it, and text pasted into the pane goes to the desktop's clipboard.
- `desktop-viewer-states`: while connecting the pane says so. It says the host is offline, that the host has no desktop to show, or the host's reason when the VNC server can't be reached, each with **Reconnect**. A full host (too many viewers) or a dropped stream shows **Reconnect** too. A setup that didn't complete, or a host that reconnected, is retried on its own.
- `desktop-viewer-teardown`: leaving the Desktop view or the session closes the stream; nothing streams in the background.

## How to get to it (user POV)

- Header view switcher: the monitor icon after Chat (and Terminal).
- Mobile: the header **…** menu lists **Desktop** with the other views.
- Shortcut: ⌘⌥\ (Ctrl+Alt+\ elsewhere) moves to the next offered view.
- Link: a session URL with `?view=desktop` opens on the desktop when it's offered.

## Driving it with the repro environment

Preconditions: a server started with `OMNIGENT_FEATURES=desktop_viewer`, a host started with `OMNIGENT_DESKTOP_VNC_ADDR=127.0.0.1:5900`, and a VNC server listening there without a password, for example on Linux `Xvfb :1 -screen 0 1600x1000x24 &` then `x11vnc -display :1 -localhost -rfbport 5900 -nopw -forever -shared`, or `Xtigervnc :1 -localhost -rfbport 5900 -SecurityTypes None -AlwaysShared -AcceptSetDesktopSize=0 -geometry 1600x1000`.

- Flag, inventory and defaults: `uv run --no-sync pytest tests/server/test_feature_flags.py -k desktop_viewer`.
- Tickets, limits and the byte splice (relay unchanged, overflow closes, either side closing, the re-check timer): `uv run --no-sync pytest tests/server/test_desktop_viewer.py`.
- Attach admission (flag off sends the host nothing, owner only, trusted origin, offline versus another replica, unsupported host, limits, ticket expiry, host reconnect and flag-off closing a live stream) and the host data socket: `uv run --no-sync pytest tests/server/routes/test_desktop_viewer_routes.py`.
- `desktop_viewer_supported` on the hosts API: `uv run --no-sync pytest tests/server/integration/test_hosts_api.py -k desktop_viewer`.
- Host capability, frame and bridge against a fake VNC server (greeting and echo, unreachable server, EOF, 64 KiB messages, backpressure): `uv run --no-sync pytest tests/host/test_desktop_bridge.py tests/host/test_frames.py tests/host/test_connect.py -k desktop`.
- A real server and in-process host with a fake VNC server, no runner alive: `uv run --no-sync pytest tests/server/integration/test_desktop_viewer.py`.
- Web: `NODE_OPTIONS=--no-experimental-webstorage pnpm --filter web test src/components/DesktopPane src/hooks/useDesktopViewerAvailable.test.ts src/hooks/useViewModeToggleHotkey.test.tsx src/shell/TerminalFirstContext.test.ts src/shell/ViewModeToggle.test.tsx`.
- Human check: open a session on the host, pick Desktop, move a window and type into it, confirm agents' changes show live, paste text into a desktop editor, switch back to Chat and confirm the host log shows the bridge closed. Stop the VNC server and pick Desktop again to see "VNC server not reachable".

## Gotchas

- The attach socket needs an `Origin` from the server's own address, an `OMNIGENT_WS_ALLOWED_ORIGINS` entry, or loopback on the single-user local server. A UI served from another address (such as the dev UI against a remote server) needs its origin allowlisted.
- `desktop_viewer_supported` is false when another replica holds the host's tunnel, so the view hides rather than offering a desktop this replica can't reach.
- A VNC server that asks for a password isn't supported yet.
- The host reads `OMNIGENT_DESKTOP_VNC_ADDR` when it connects (to advertise the desktop) and again for each stream; change it and reconnect the host.
