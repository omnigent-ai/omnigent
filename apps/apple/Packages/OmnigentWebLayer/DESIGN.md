# Omnigent Web Layer design

## Process model

A client starts one signed web host per `Session`. Each `Profile` owns a CEF request context, and each `WebView` owns a windowless browser in that context. Persistent profiles use the storage root supplied by the client. An ephemeral profile shares state across its own tabs for the lifetime of the host. The host watches the client process and exits if its parent dies.

## IPC

The client and host compile the same versioned C schema in `Sources/OWLProtocol`. The startup handshake checks compatibility and negotiates features. A Mach channel carries commands, events and port rights. Each client request has a timeout. On host failure the client reports the failure and can recreate its profiles and views on restart.

## Rendering

The host normally presents accelerated frames through a remote Core Animation layer. This path uses private macOS APIs. The public IOSurface path is available when those APIs are unavailable or the client explicitly selects it. The Swift view hosts the layers and sends visibility, geometry and display scale back to the host.

## Input and browser UI

The AppKit surface forwards pointer events, key events, edits, IME composition and drag operations. The host reports unhandled keys for the app to route through its normal responder chain. The embedder owns the response to permission prompts, downloads, certificate errors and new-window requests. The protocol also reports browsing and sign-in events; operations introduced by a new protocol minor are gated on negotiation.

### Extensions and agent browser actions

The SDK negotiates extension support with the host. The embedder explicitly enables DevTools for agent actions. The native client mediates access to targets, and the host applies navigation rules in its CEF callbacks. Each embedder supplies its own permission and navigation decisions.

### Freeze diagnostics

The client and host exchange health information, including visibility and the age of an outstanding ping. The renderer also reports its response to a probe. A slow response and a host process exit are separate events, so the embedder can report a stall while keeping the tab available for recovery.

## Electron adoption

1. Establish the client boundary with the in-repo AppKit example. It links the SDK and embeds the matching host. Workspace state, the conversation tab list, and decisions about presenting prompts belong to the embedding application.
2. Put a backend interface behind Electron's existing browser view registry. First implement it with the existing `WebContentsView` backend. Preserve preload capabilities, cross-window ownership, tab routing and the ability to detach a hidden view without closing it.
3. Pilot OWL for a fresh conversation on macOS 26 or later. A main-process native addon can mount the AppKit view, forward bounds and focus, and deliver lifecycle events. Keep the native surface and DevTools handles in trusted processes. Exercise keyboard focus, IME, display-scale changes, popups, host loss and shutdown in a signed build.
4. Keep a backend fixed for each conversation partition throughout its lifetime. Tabs in that partition should share an ephemeral profile and retain their login when reopened. Verify request and redirect policy, ownership checks and prompt behavior before enabling agent-driven tabs. A feature flag can route new partitions back to Electron.

Electron already ships Chromium. Before making OWL the default, compare packaged builds with the same workload. Measure startup with no browser tabs, first visible page, whole-process-tree memory at one and ten tabs, hidden-tab CPU, scroll frame times, input latency under chat load and download size.
