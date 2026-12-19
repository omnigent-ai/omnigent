import AppKit
import OmnigentWebLayer

/// Called by the Electron main process with BrowserWindow.getNativeWindowHandle().
@_cdecl("omnigent_mount_browser")
@MainActor
public func mountBrowser(
  _ handle: UnsafeMutableRawPointer, _ hostPath: UnsafePointer<CChar>,
  _ initialURL: UnsafePointer<CChar>
) -> Bool {
  let parent = Unmanaged<NSView>.fromOpaque(handle).takeUnretainedValue()
  let host = URL(filePath: String(cString: hostPath))
  let executable = host.appending(path: "Contents/MacOS/").appending(
    path: SessionConfiguration.hostAppName)
  guard let window = parent.window, FileManager.default.isExecutableFile(atPath: executable.path)
  else {
    return false
  }
  let browser = BrowserWindowContent(host: host)
  browser.frame = parent.bounds
  browser.autoresizingMask = [.width, .height]
  parent.addSubview(browser)
  browser.start(in: window, initialURL: String(cString: initialURL))
  return true
}

@MainActor
private final class BrowserWindowContent: NSView {
  private let session: Session
  private let tab: WebView
  private let page: WebLayerView
  private let address = NSTextField()
  private let back = NSButton()
  private let forward = NSButton()
  private let cache = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)

  init(host: URL) {
    session = Session(configuration: SessionConfiguration(hostAppURL: host, rootCacheURL: cache))
    tab = session.makeEphemeralProfile().makeWebView()
    tab.popupPolicy = .block
    tab.navigationRules = WebNavigationRules(schemes: ["https", "http"])
    page = WebLayerView(webView: tab)
    super.init(frame: .zero)
    back.title = "‹"
    back.setAccessibilityLabel("Back")
    back.target = self
    back.action = #selector(goBack)
    forward.title = "›"
    forward.setAccessibilityLabel("Forward")
    forward.target = self
    forward.action = #selector(goForward)
    address.placeholderString = "Enter a web address"
    address.setAccessibilityLabel("Web address")
    address.target = self
    address.action = #selector(navigate)
    let bar = NSStackView(views: [back, forward, address])
    bar.orientation = .horizontal
    bar.translatesAutoresizingMaskIntoConstraints = false
    page.translatesAutoresizingMaskIntoConstraints = false
    address.setContentHuggingPriority(.defaultLow, for: .horizontal)
    addSubview(bar)
    addSubview(page)
    NSLayoutConstraint.activate([
      bar.topAnchor.constraint(equalTo: topAnchor, constant: 6),
      bar.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 8),
      bar.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -8),
      page.topAnchor.constraint(equalTo: bar.bottomAnchor, constant: 6),
      page.leadingAnchor.constraint(equalTo: leadingAnchor),
      page.trailingAnchor.constraint(equalTo: trailingAnchor),
      page.bottomAnchor.constraint(equalTo: bottomAnchor),
    ])
    tab.onStateChange = { [weak self] in self?.updateNavigation() }
    updateNavigation()
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { nil }

  func start(in window: NSWindow, initialURL: String) {
    NotificationCenter.default.addObserver(
      self, selector: #selector(closeBrowser),
      name: NSWindow.willCloseNotification, object: window)
    window.makeFirstResponder(address)
    if !initialURL.isEmpty {
      address.stringValue = initialURL
      navigate()
    }
    session.start()
  }

  private func updateNavigation() {
    back.isEnabled = tab.canGoBack
    forward.isEnabled = tab.canGoForward
    window?.title = tab.title.isEmpty ? "Omnigent Native Browser" : tab.title
    if address.currentEditor() == nil, let url = tab.url {
      address.stringValue = url.absoluteString
    }
  }

  @objc private func navigate() {
    let text = address.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !text.isEmpty, let parsed = URLComponents(string: text),
      let url = parsed.scheme == nil ? URL(string: "https://" + text) : parsed.url,
      ["https", "http"].contains(url.scheme?.lowercased()), url.host != nil
    else {
      NSSound.beep()
      return
    }
    tab.load(url)
    page.focusPage()
  }

  @objc private func goBack() { tab.goBack() }
  @objc private func goForward() { tab.goForward() }

  @objc private func closeBrowser() {
    tab.close()
    session.shutdown()
    do {
      if FileManager.default.fileExists(atPath: cache.path) {
        try FileManager.default.removeItem(at: cache)
      }
    } catch {
      NSLog("Could not remove the temporary browser cache: %@", error.localizedDescription)
    }
  }
}
