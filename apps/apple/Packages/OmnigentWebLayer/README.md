# Omnigent Web Layer

OWL embeds a Chromium tab in an AppKit view. A Swift client owns the session, profiles and tabs. A bundled child process hosts CEF and sends the tab's rendered surface to the client. The SDK includes that host, its helpers and the scripts that embed them. The Electron integration is described in the [design](DESIGN.md#electron-adoption).

## Run the offline AppKit example

Use a Mac with Xcode 27, CMake and mise. From the repository root, run:

```sh
cd apps/apple/Packages/OmnigentWebLayer
bash Scripts/fetch-cef.sh
cd Example
mise exec tuist@4.214.1 -- tuist generate --no-open
open WebLayerAppKitExample.xcworkspace
```

In Xcode, run the `WebLayerAppKitExample` scheme on My Mac. Type in the bundled page and close the window. The example uses an ephemeral browser profile and shuts the host down when it quits.

## Integrate a client

Add this directory as a local Swift package, link the `OmnigentWebLayer` product and embed the matching web host. The [example manifest](Example/Project.swift) configures the host and helpers, signing settings and embed phase. [BrowserExample.swift](Example/AppKitExample/BrowserExample.swift) shows how to start a session, create an ephemeral profile, mount its tab in a window and shut down the session.

The deployment target is macOS 26. The fetch script pins CEF 158.0.7 with Chromium 158.0.8127.108 and verifies architecture-specific archive digests. Use `--arch universal` to stage both Mac architectures.
