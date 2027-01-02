# Desktop viewer

Status: design approved, not implemented. Feature flag: `desktop_viewer` (default off).

## Goal

Let a host owner watch and drive the graphical desktop that agents use on a host,
from inside the Omnigent web UI. A session on such a host gets a third main-pane mode,
**Chat / Terminal / Desktop**, using the same view-switch hotkey as chat and terminal.

Today a person reaches such a desktop out of band, for example with
`kubectl port-forward` to a noVNC page served inside the host's pod. The viewer replaces
that with an authenticated path through the Omnigent server.

### Example deployment this targets

- One container runs both the Omnigent host daemon and an X session served by
  TigerVNC (`Xtigervnc :1 -localhost -rfbport 5900 -SecurityTypes None -AlwaysShared
  -AcceptSetDesktopSize=0`, fixed 1600x1000).
- Runners spawned by the host share that container's network namespace and display.
- Ingress to the pod is denied; egress is open. VNC listens on loopback only.
- Agents drive the desktop through computer-use and DevTools MCP servers, not VNC. Those
  tools tolerate concurrent human input, so the viewer always has input enabled.

## Decisions

| Question | Decision |
|---|---|
| Interaction | Input always enabled for authorized viewers. No view-only mode, control lease, or agent-pause hook. |
| Placement | Third session main-pane mode (Chat / Terminal / Desktop) showing the session's host's desktop. |
| Scope | Host-scoped. The desktop belongs to the host, not a session, and must be reachable with no runner alive. |
| Authorization | Host owner only, for viewing and input. Session read or ownership is not enough: the desktop exposes every session's work and the host's credentials. |
| Transport | A separate on-demand WebSocket dialed by the host, spliced to the browser socket. Not the host control tunnel, not the runner tunnel. |
| Protocol handling | The host bridge is an opaque byte pipe. RFB is negotiated end to end by noVNC and the VNC server. |
| Resize | The client scales; it never requests a remote resize. The VNC server enforces this (`AcceptSetDesktopSize=0`). |

### Alternatives rejected

- **Runner-tunnel WS channel** (like the Chrome browser pane): needs a pinned, connected
  runner (`omnigent/server/_runner_ws_tunnel.py:184`), so there's no desktop when no session
  is running. It also shares one FIFO socket with all runner traffic, its WS-channel queues
  are unbounded (`omnigent/runner/transports/ws_tunnel/registry.py:242`,
  `serve.py:2226`), and `ws.frame` payloads are base64 JSON.
- **Frames on the host control tunnel:** the host tunnel ignores binary messages
  (`omnigent/server/routes/host_tunnel.py:1007`), and video would delay host control
  requests.
- **Generic localhost port proxy plus the pod's own noVNC page:** this turns Omnigent into a
  general port forwarder onto loopback services, and serves third-party HTML on Omnigent's
  origin.
- **Kubernetes Service plus an auth proxy:** a per-deployment workaround, not a built-in
  feature.
- **Snapshot-first PR:** live viewing is the requirement, and a snapshot RPC would be
  thrown away once streaming lands.
- **Reusing the upload HTTP relay or the `OTB\x01` binary framing:** uploads are resumable
  PATCH requests with request deadlines. The `OTB` decoder only accepts `RequestFrame`
  (`omnigent/runner/transports/ws_tunnel/binary_requests.py:60`), so old runners would
  reject other frame kinds.

## Architecture

```
browser (noVNC) ──WS attach──▶ server ◀──WS data── host daemon ──TCP──▶ 127.0.0.1:5900
                                 │  ▲
                                 │  └─ host control tunnel: host.desktop_open {ticket}
                                 └──── splice raw binary frames, both directions
```

### 1. Host configuration and advertisement

- New host setting `OMNIGENT_DESKTOP_VNC_ADDR` (`host:port`, for example `127.0.0.1:5900`).
  It is read when the host connects and again when each stream opens, so changing it takes
  effect on reconnect.
- The host hello (`HostHelloFrame`, `omnigent/host/frames.py:372`; sent from
  `omnigent/host/connect.py` around `:6786`) adds `CAP_DESKTOP_VNC = "desktop_vnc_v1"` only when
  the setting is present. The host never probes the address in advance.
- When the flag is on, `GET /v1/hosts` and `GET /v1/hosts/{host_id}` add a
  `desktop_viewer_supported` boolean. This follows `long_session_messages_supported`
  (`omnigent/server/routes/hosts.py:1122`). Like that field, it is `false` when another
  replica holds the host's tunnel. The capability is unverified in that case, so the UI hides
  the mode.

### 2. Browser attach (server)

`WS /v1/hosts/{host_id}/desktop/attach?omnigent_slice_key={host_id}`

The server runs these checks in order, before any I/O to the host, mirroring the upload
routes' admission (`omnigent/server/routes/routes_uploads.py:524-573`):

1. `Feature.DESKTOP_VIEWER` is enabled (checked per request).
2. The caller is authenticated and is the host owner (same rule as host directory listing,
   `omnigent/server/routes/hosts.py:1834`).
3. The browser `Origin` is trusted. This is enforced explicitly, because the global WS
   origin policy allows any origin in authenticated mode without an allowlist
   (`omnigent/server/ws_origin.py:243`).
4. The host is connected **on this replica**. Otherwise the server closes with the existing
   WrongReplica code (4400) if another replica has the host, or with a host-offline close.
5. The host advertises `desktop_vnc_v1`. Otherwise the server closes with an "unsupported
   host" close reason.
6. The admission limits have room: at most N pending attaches and M live viewers per host
   (defaults 4 and 4, configurable in `server_config.py`).

The server then mints a ticket and sends `host.desktop_open {attach_id, ticket}` on the host
control tunnel. This is a new `HostFrameKind`, sent only to hosts that advertised the
capability.

### 3. Ticket

- 32 random bytes, single use, valid for 30 seconds.
- Bound to host ID, the exact host connection generation, and the pending browser attach.
- Consumed atomically when the data socket authenticates. Expiry only limits how long setup
  may take, not how long a stream may run.
- Never logged. It travels in a request header, not in the URL.

### 4. Host data socket

- When it receives `host.desktop_open`, the host dials
  `WS /v1/hosts/{host_id}/desktop/data?omnigent_slice_key={host_id}`, authenticating with its
  existing host credential plus an `X-Omnigent-Desktop-Token` header (a name the log redactor masks).
- After the server accepts, the host opens TCP to `OMNIGENT_DESKTOP_VNC_ADDR` with a connect
  deadline. If the connect fails, the host closes the data socket with a reason, and the
  server forwards that reason to the browser ("VNC server not reachable").
- The bridge then pumps bytes both ways as binary WebSocket messages, capped at 64 KiB each.
  It applies write deadlines and backpressures by awaiting each send. A close on either side
  closes the other.

### 5. Splice (server)

- The server pairs the browser socket with the data socket whose ticket it accepted, and
  relays binary messages unchanged in both directions.
- Each direction gets a bounded buffer, measured in bytes (default 4 MiB). If a peer cannot
  drain and the buffer fills, the server **closes** the stream. It never drops bytes, since a
  dropped byte would corrupt the RFB stream.
- The stream ends when the browser disconnects, the data socket closes, the host connection
  is replaced, the host owner's authorization is revoked, or the flag is disabled. Each
  live stream re-checks the flag on a 5 s timer, so turning the flag off closes open
  streams.
- If the two sockets fail to meet (the data socket lands on another replica, or the ticket
  expires), the server cleans up the pending attach and closes the browser socket with a
  retryable code. The browser then retries with a fresh ticket.

### 6. Web UI

- **View mode.** Extend the main-pane mode from chat/terminal to chat/terminal/desktop.
  Today the mode is `panelInitialKey` plus sessionStorage plus `?view=` (`web/src/shell/AppShell.tsx:953`,
  `:1574-1590`) and `TerminalFirstContext` (`web/src/shell/TerminalFirstContext.tsx:29`).
  Add a `desktop` value instead of overloading terminal state. The `view.mode` hotkey
  (`web/src/lib/shortcuts/registry.ts:599`, `web/src/hooks/useViewModeToggleHotkey.ts:19`)
  cycles through the available modes.
- **When the Desktop mode appears.** It appears only when the `desktop_viewer` feature is in
  `/v1/info`, the session is bound to a host that advertises `desktop_vnc_v1`, and the
  current user owns that host. Otherwise the mode is absent, and a persisted `desktop` value
  falls back to chat.
- **DesktopPane.** A new component under `web/src/components/DesktopPane/` wraps `@novnc/novnc`
  `RFB`, with `shared=true`, `scaleViewport=true`, `resizeSession=false`, `viewOnly=false`
  and clipboard pass-through. It builds its attach URL with the slice key
  (`web/src/lib/routingKey.ts`), using the Chrome pane's `attachUrl` as the model
  (`web/src/components/ChromeBrowserPane/ChromeBrowserPane.tsx:320`).
- **Connection states.** The pane shows connecting, host offline, unsupported host,
  "VNC server not reachable", and disconnected with a Reconnect button. It redials on a
  retryable close or on 4400. The connection is torn down when the pane unmounts or the mode
  switches away, so there is no hidden background stream.

### 7. Feature flag and mixed fleet

- **Flag.** `Feature.DESKTOP_VIEWER = "desktop_viewer"` in `omnigent/server/feature_flags.py`,
  with `frontend_visible=True` and the default left off. Add an inventory row in
  `designs/FEATURE_FLAGS.md` and `feature-map/desktop-viewer.md`, indexed in
  `feature-map/README.md`.
- **Off path.** Both routes reject before any host I/O. The server sends no
  `host.desktop_open` frames, adds no timers, polling or probes, and the UI hides the mode.
  The only cost is the new hello capability token.
- **Live toggle.** Turning the flag on takes effect at the next attach. Turning it off closes
  open streams within the 5 s re-check window.
- **Old hosts.** They don't advertise the capability, so the server never sends them the
  new frame and the UI hides the mode.
- **Old servers.** They ignore the unknown capability token and never send
  `host.desktop_open`.
- **Data route.** It accepts only tickets this replica minted, so a host on new code that
  dials an older replica fails cleanly, and the browser retries.

### 8. Dependencies

- `@novnc/novnc` is added to `web/package.json`. Pin a release older than the package-mirror
  embargo window, per `CONTRIBUTING.md`.
- No new Python dependencies. The bridge uses asyncio streams plus the WebSocket client the
  host already uses.

## Testing

Tests sit at the lowest reliable layer. Read `tests/README.md` and
`tests/_helpers/README.md` before adding setup.

- **Server unit tests:**
  - tickets: mint, consume once, expiry, and a ticket for a replaced host connection;
  - admission order: flag off sends no frame to the host, a non-owner is denied, a session
    owner who doesn't own the host is denied, an untrusted origin is denied, a host without
    the capability gets "unsupported", wrong replica versus offline;
  - limits on pending attaches and live viewers;
  - splice: bytes relayed unchanged, the stream closes on buffer overflow, teardown in both
    directions, and the flag-off timer closes a live stream.
- **Host unit tests:**
  - the capability is advertised only when the setting is present;
  - the bridge works against a fake TCP VNC server (an echo plus a scripted RFB greeting);
  - a failed VNC connect produces the close reason;
  - backpressure when the server stops reading.
- **Integration test (no browser):** a real server and host run in-process with a fake VNC
  server. A Python WebSocket client attaches, and RFB greeting bytes go end to end. A second
  case stops all runners on the host and checks that attach still works.
- **Web unit tests (vitest):**
  - mode visibility rules and falling back from a persisted `desktop` value;
  - the hotkey cycles through available modes;
  - the DesktopPane connection states, with a mocked `RFB`.

## Rollout for the example deployment

1. Ship the code with the flag off.
2. Set `OMNIGENT_DESKTOP_VNC_ADDR=127.0.0.1:5900` on the desktop host's container. This is a
   change in the deployment repo, not this one.
3. Enable `desktop_viewer` on the server through `OMNIGENT_FEATURES`.

## Out of scope for v1

- A "View desktop" entry on the Hosts page. The route is host-scoped, so adding it later
  is UI-only.
- Multiple displays per host, remote resize, audio, and file transfer over VNC.
- Coordinating with agent-side desktop locks.
- Hosts whose VNC server requires a password. noVNC would prompt for it, but supporting that
  is untested in v1.
