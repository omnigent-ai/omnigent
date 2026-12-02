import Combine
import SwiftUI

struct AppRootView: View {
  @EnvironmentObject private var settings: SettingsStore
  @EnvironmentObject private var router: AppRouter
  @StateObject private var theme = ThemeController.shared
  @State private var mode: Mode

  /// A deep link to a server the user has never connected to, awaiting the
  /// consent prompt's answer. Connecting pins a new origin (notifications,
  /// badge, mic), so a clicked link must not silently pin an attacker-chosen
  /// server — the alert is the one surface a page-click can't forge.
  @State private var consentDeepLink: DeepLink?
  @State private var showDeepLinkConsent = false

  init() {
    _mode = State(initialValue: .setup(prefill: nil, error: nil))
  }

  var body: some View {
    Group {
      switch mode {
      case .setup(let prefill, let error):
        ConnectView(prefill: prefill ?? settings.serverURL, error: error) { url in
          settings.serverURL = url.absoluteString
          mode = .web(serverURL: url, path: nil)
        }
      case .web(let serverURL, let path):
        WebShellView(
          initialURL: path.map { Self.conversationURL(for: serverURL, path: $0) } ?? serverURL,
          connectToNewServer: {
            guard isCurrentServer(serverURL) else { return }
            mode = .setup(prefill: settings.serverURL, error: nil)
          },
          switchToServer: { nextURL in
            guard isCurrentServer(serverURL) else { return }
            settings.serverURL = nextURL.absoluteString
            mode = .web(serverURL: nextURL, path: nil)
          },
          loadFailed: { _, message in
            guard isCurrentServer(serverURL) else { return }
            mode = .setup(
              prefill: serverURL.absoluteString, error: message)
          },
          // Record the CLEAN server URL (no /c/<id>) — the conversation path
          // lives only in the load URL, never in recents, so a later deep link
          // resolves against an un-polluted server identity.
          loadSucceeded: {
            guard isCurrentServer(serverURL) else { return }
            settings.connectionSucceeded()
            settings.rememberRecentServer(serverURL)
          },
          signedOut: { context, cleanup in
            settings.stopAutoOpening(context)
            guard case .web(let currentURL, _) = mode,
              (try? DatabricksCredentialScope(
                workspaceURL: currentURL, configuration: context.configuration)) == context.scope
            else { return }
            mode = .setup(prefill: serverURL.absoluteString, error: nil)
            Task { @MainActor in
              do { try await cleanup.value } catch {
                if case .setup(let prefill, _) = mode, prefill == serverURL.absoluteString {
                  mode = .setup(
                    prefill: prefill,
                    error: DatabricksSessionError.signOutIncomplete.localizedDescription)
                }
              }
            }
          },
          serverURL: serverURL,
          serverSignedOut: { signedOutURL, message in
            settings.stopAutoOpening(oidcServer: signedOutURL)
            guard isCurrentServer(serverURL) else { return }
            mode = .setup(prefill: serverURL.absoluteString, error: message)
          }
        )
        .id(DatabricksWebContext.contextIdentity(for: serverURL))
      }
    }
    .environmentObject(theme)
    .background(Color(uiColor: DesignTokens.nativeBackground).ignoresSafeArea())
    .preferredColorScheme(theme.source.colorScheme)
    .onAppear { theme.apply(theme.source) }
    .task {
      guard shouldAutoOpenSavedServer else { return }
      // A deep link that arrived before this task ran already moved us off the
      // setup page (mode is .web), so this guard skips the auto-open and the
      // deep link drives — no redundant default-server load.
      if case .setup(nil, nil) = mode,
        let saved = settings.serverURL,
        let url = URL(string: saved)
      {
        if let context = try? DatabricksWebContext.resolve(url),
          DatabricksSignOutManager.shared.isPending(context.storeIdentifier)
        {
          settings.stopAutoOpening(context)
          mode = .setup(prefill: saved, error: nil)
          do {
            let cleanup = try DatabricksSignOutManager.shared.begin(
              context: context, store: DatabricksWebStore(identifier: context.storeIdentifier))
            try await cleanup.value
          } catch {
            if case .setup(let prefill, _) = mode, prefill == saved {
              mode = .setup(
                prefill: saved, error: DatabricksSessionError.signOutIncomplete.localizedDescription
              )
            }
          }
          return
        }
        // A server that refused the last sign-in stays on the Connect screen, prefilled.
        guard settings.autoOpenServerURL == saved else { return }
        mode = .web(serverURL: url, path: nil)
      }
    }
    .onOpenURL { url in
      if let route = WidgetRoute(url: url) {
        openWidgetRoute(route)
      } else {
        handleDeepLink(url)
      }
    }
    // A control, Siri or a shortcut ran `OpenOmnigentIntent`.
    .onReceive(WidgetRouteInbox.shared.$pending.compactMap { $0 }) { _ in
      if let route = WidgetRouteInbox.shared.take() { openWidgetRoute(route) }
    }
    // DEBUG-only test seam: a UI test can't reliably deliver a custom-scheme
    // URL to the app under test on this toolchain (`XCUIApplication.open` drops
    // custom schemes; a host-driven `simctl openurl` can't be invoked from the
    // iOS test bundle). So a launch argument routes the URL through the REAL
    // `handleDeepLink`/`DeepLink.parse` path — the same code `.onOpenURL` calls
    // — deterministically, in CI, with no simulator URL delivery. Compiled out
    // of Release, so it can never affect production behavior. The value is the
    // raw link (e.g. `omnigent://host/c/<id>`), exactly what the system would
    // hand `onOpenURL`.
    #if DEBUG
      .task {
        guard let url = ProcessInfo.processInfo.omnigentOpenURLArgument else { return }
        // Defer one runloop tick so the view is fully mounted before the consent
        // alert / navigation is driven, mirroring a warm `onOpenURL` arrival.
        DispatchQueue.main.async { handleDeepLink(url) }
      }
    #endif
    .alert(
      "Open this Omnigent link?",
      isPresented: $showDeepLinkConsent
    ) {
      Button("Cancel", role: .cancel) { consentDeepLink = nil }
      Button("Open") { confirmUnknownDeepLink() }
    } message: {
      if let consentDeepLink {
        Text(
          """
          This link will connect Omnigent to \(consentDeepLink.origin.hostLabel) and open a conversation.

          Only open links from a server you trust.
          """
        )
      }
    }
  }

  private func isCurrentServer(_ url: URL) -> Bool {
    if case .web(let current, _) = mode { return current == url }
    return false
  }

  private enum Mode: Equatable {
    case setup(prefill: String?, error: String?)
    // serverURL: the window's server identity (origin or origin + workspace
    // mount), with NO conversation path — used for recents and origin
    // matching. path: an optional deep-link conversation path loaded on top of
    // it (nil for a normal connect / server switch).
    case web(serverURL: URL, path: String?)
  }

  private var shouldAutoOpenSavedServer: Bool {
    #if DEBUG
      let processInfo = ProcessInfo.processInfo
      return processInfo.environment["OMNIGENT_SCREENSHOT_APP_URL"] == nil
        && !processInfo.arguments.contains("-FASTLANE_SNAPSHOT")
    #else
      true
    #endif
  }
}

#if DEBUG
  extension ProcessInfo {
    /// The `--omnigent-open-url <url>` DEBUG-only launch argument, used by UI
    /// tests to drive a deep link through the real handler (see the `.task` seam
    /// in `AppRootView`). Nil if absent or unparseable.
    fileprivate var omnigentOpenURLArgument: URL? {
      guard let index = arguments.firstIndex(of: "--omnigent-open-url"),
        arguments.indices.contains(index + 1)
      else { return nil }
      return URL(string: arguments[index + 1])
    }
  }
#endif

// MARK: Deep links

extension AppRootView {
  /// Handle an `omnigent://` URL the system routed to the app. The window
  /// handling mirrors the desktop shell (designs/desktop-deep-link.md):
  ///   - SAME server (this window is already on the link's origin) → navigate
  ///     in-place via the SPA router (no reload, no dropped stream), deferred
  ///     by WebShellView until the page finishes loading.
  ///   - KNOWN server (previously connected, no live window on it) → switch to
  ///     it, loading the conversation directly; no consent (the user already
  ///     chose this server).
  ///   - UNKNOWN server → consent, since pinning a new origin is a privilege
  ///     grant; the workspace-mount probe runs only AFTER consent, so a link to
  ///     an attacker-chosen host makes no pre-consent network request.
  private func handleDeepLink(_ url: URL) {
    guard let deepLink = DeepLink.parse(url) else {
      #if DEBUG
        if ProcessInfo.processInfo.environment["OMNIGENT_DEEPLINK_TRACE"] != nil {
          NSLog("[DeepLink] REJECTED")
        }
      #endif
      return
    }
    #if DEBUG
      if ProcessInfo.processInfo.environment["OMNIGENT_DEEPLINK_TRACE"] != nil {
        let route = deepLink.path.split(separator: "?", maxSplits: 1).first ?? ""
        NSLog("[DeepLink] ACCEPTED origin=\(deepLink.origin) path=\(route)")
      }
    #endif
    let targetOrigin = deepLink.origin

    if currentWebOrigin == targetOrigin {
      // Same server — route in-place. WebShellView defers the path until the
      // SPA finishes loading, so this also covers a cold-start link to the
      // saved server (the SPA is still booting).
      router.requestOpenPath(deepLink.path)
      return
    }

    if let known = settings.knownServerURL(forOrigin: targetOrigin) {
      openServer(serverURL: known, path: deepLink.path)
      return
    }

    consentDeepLink = deepLink
    showDeepLinkConsent = true
  }

  /// Open a widget's page on the server the widgets show, which the user already
  /// connected to, so no consent is asked. A route without a snapshot (a control used
  /// before the widgets have one) opens on the current server; with neither, the app
  /// just comes forward. A server no longer known is not reconnected from a widget.
  private func openWidgetRoute(_ route: WidgetRoute) {
    let snapshotOrigin = WidgetSnapshotStore.shared.load()?.server.origin
    guard let origin = snapshotOrigin ?? currentWebOrigin else { return }
    if currentWebOrigin == origin {
      router.requestOpenPath(route.spaPath)
      return
    }
    if let known = settings.knownServerURL(forOrigin: origin) {
      openServer(serverURL: known, path: route.spaPath)
    }
  }

  /// Switch this window to a (clean) server URL and load an optional deep-link
  /// conversation path on top of it. `settings.serverURL` and recents stay free
  /// of the `/c/<id>` path — only the load URL carries it.
  private func openServer(serverURL: URL, path: String?) {
    settings.serverURL = serverURL.absoluteString
    mode = .web(serverURL: serverURL, path: path)
  }

  /// Consent was given for an unknown server — discover the workspace mount
  /// (the only network request, AFTER consent), then switch. The origin is
  /// unchanged by the probe (it only appends the SPA mount path under it), so the
  /// consent decision stands. Recording the server happens on load success
  /// (loadSucceeded), so a server that fails to load isn't remembered.
  private func confirmUnknownDeepLink() {
    guard let deepLink = consentDeepLink else { return }
    consentDeepLink = nil
    Task {
      guard let originURL = URL(string: deepLink.origin) else { return }
      let expanded = await WorkspaceURLExpander.expandIfNeeded(originURL)
      await MainActor.run {
        openServer(serverURL: expanded, path: deepLink.path)
      }
    }
  }

  /// The origin this window is currently connected to, or nil while it shows
  /// the bundled connect page. Derived from `mode`'s clean serverURL (stable
  /// across in-app SPA navigation), not the live web-view URL.
  private var currentWebOrigin: String? {
    if case .web(let serverURL, _) = mode { return serverURL.omnigentOrigin }
    return nil
  }

  /// Append a conversation under the mount without moving it into the server's query or fragment.
  static func conversationURL(for serverURL: URL, path: String) -> URL {
    guard let route = URLComponents(string: path), let query = route.percentEncodedQuery else {
      return serverURL.appendingPathComponent(path)
    }
    let destination = serverURL.appendingPathComponent(route.path)
    guard var components = URLComponents(url: destination, resolvingAgainstBaseURL: false) else {
      return destination
    }
    components.percentEncodedQuery = [components.percentEncodedQuery, query]
      .compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: "&")
    return components.url ?? destination
  }
}

extension String {
  /// A short host[:port] label for the consent prompt, parsed from an origin
  /// string like `"https://host"` or `"http://localhost:8000"`.
  fileprivate var hostLabel: String {
    URL(string: self)?.omnigentHostLabel ?? self
  }
}
