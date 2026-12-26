internal import AppKit
internal import OmnigentWebLayer

@main
@MainActor
final class BrowserExample: NSObject, NSApplicationDelegate {
  private let session = Session(configuration: .standard())
  private var window: NSWindow?

  static func main() {
    let app = NSApplication.shared
    let delegate = BrowserExample()
    app.delegate = delegate
    app.setActivationPolicy(.regular)
    withExtendedLifetime(delegate) { app.run() }
  }

  func applicationDidFinishLaunching(_ notification: Notification) {
    let page = Bundle.main.url(forResource: "Page", withExtension: "html")
    let tab = session.makeEphemeralProfile().makeWebView(initialURL: page)
    let browser = WebLayerView(webView: tab)
    let window = NSWindow(
      contentRect: NSRect(x: 0, y: 0, width: 800, height: 540),
      styleMask: [.titled, .closable, .miniaturizable, .resizable],
      backing: .buffered, defer: false
    )
    self.window = window
    window.isReleasedWhenClosed = false
    window.title = "OWL AppKit Example"
    window.contentView = browser
    window.center()
    window.makeKeyAndOrderFront(nil)
    browser.focusPage()
    session.start()
    NSApp.activate()
  }

  func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

  func applicationWillTerminate(_ notification: Notification) {
    session.shutdown()
  }
}
