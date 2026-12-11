import AppKit
import OmnigentWebLayer

public typealias PaneEvent = @convention(c) (UnsafeMutableRawPointer, UnsafePointer<CChar>) -> Void

@MainActor
private final class PaneSession {
  private static var sessions: [UInt16: PaneSession] = [:]
  let session: Session
  let cache = FileManager.default.temporaryDirectory.appending(path: UUID().uuidString)

  static func shared(host: URL, proxy: SessionConfiguration.LoopbackProxy) -> PaneSession {
    if let existing = sessions[proxy.port] { return existing }
    let owner = PaneSession(host: host, proxy: proxy)
    sessions[proxy.port] = owner
    return owner
  }

  private init(host: URL, proxy: SessionConfiguration.LoopbackProxy) {
    var config = SessionConfiguration(hostAppURL: host, rootCacheURL: cache)
    config.loopbackProxy = proxy
    session = Session(configuration: config)
    session.start()
  }

  static func stop(port: UInt16) {
    guard let owner = sessions.removeValue(forKey: port) else { return }
    owner.session.shutdown()
    try? FileManager.default.removeItem(at: owner.cache)
  }
}

@MainActor
private final class BrowserPane {
  weak var container: NSView?
  let tab: WebView
  let page: WebLayerView
  private let context: UnsafeMutableRawPointer
  private var send: PaneEvent?
  private var lastState: PaneState?

  init(parent: NSView, session: Session, partition: String, context: UnsafeMutableRawPointer, send: @escaping PaneEvent) {
    self.context = context
    self.send = send
    container = parent
    tab = session.profile(identifier: partition, persistence: .ephemeral).makeWebView()
    tab.navigationRules = WebNavigationRules()
    tab.popupPolicy = .block
    page = WebLayerView(webView: tab)
    tab.onPageDebuggerEvent = { [weak self] method, json in
      self?.emit(["kind": "debugger", "method": method, "params": json])
    }
    tab.onStateChange = { [weak self] in self?.publishState() }
    tab.onEvent = { [weak self] event in
      switch event {
      case .navigationBlocked(let url, let reason):
        self?.emit(["kind": "blocked", "url": url?.absoluteString ?? "", "error": reason])
      case .popupBlocked(let popup) where popup.userGesture:
        if let url = popup.url { self?.emit(["kind": "popup", "url": url.absoluteString]) }
      default: break
      }
    }
  }

  private struct PaneState: Equatable, Encodable {
    let url: String
    let title: String
    let loading: Bool
    let live: Bool
    let failure: String?
    let back: Bool
    let forward: Bool
    let history: WebNavigationHistory?
  }

  private func publishState() {
    var failure: String?
    if case .unavailable(let error) = tab.status { failure = error.localizedDescription }
    let state = PaneState(url: tab.url?.absoluteString ?? "", title: tab.title, loading: tab.isLoading, live: tab.status == .live, failure: failure,
                          back: tab.canGoBack, forward: tab.canGoForward, history: tab.navigationHistory)
    guard state != lastState else { return }
    lastState = state
    if let data = try? JSONEncoder().encode(state), let object = try? JSONSerialization.jsonObject(with: data) {
      emit(["kind": "state", "state": object])
    }
  }

  private func emit(_ object: [String: Any]) {
    guard let send, let data = try? JSONSerialization.data(withJSONObject: object),
      let text = String(data: data, encoding: .utf8) else { return }
    text.withCString { send(context, $0) }
  }

  func close() {
    send = nil
    tab.onStateChange = nil
    tab.onEvent = nil
    tab.onPageDebuggerEvent = nil
    page.removeFromSuperview()
    tab.close()
  }

  func perform(_ args: [String: Any]) {
    switch args["op"] as? String {
    case "navigate":
      guard let raw = args["url"] as? String, let url = URL(string: raw),
            ["http", "https"].contains(url.scheme?.lowercased()) else { return }
      tab.load(url)
    case "visible":
      if args["value"] as? Bool == true, let container {
        if page.superview == nil { container.addSubview(page) }
      } else {
        page.removeFromSuperview()
      }
    case "offscreen": tab.rendersOffscreen = true
    case "bounds":
      guard let container, let x = args["x"] as? Double, let y = args["y"] as? Double,
            let width = args["width"] as? Double, let height = args["height"] as? Double else { return }
      page.frame = CGRect(x: x, y: container.isFlipped ? y : container.bounds.height - y - height,
                          width: max(0, width), height: max(0, height))
      page.autoresizingMask = container.isFlipped ? [.maxXMargin, .maxYMargin] : [.maxXMargin, .minYMargin]
      if page.window == nil, width > 0, height > 0 {
        tab.updateGeometry(size: page.frame.size, scale: Double(container.window?.backingScaleFactor ?? 1), screenOrigin: .zero)
      }
    case "back": tab.goBack()
    case "forward": tab.goForward()
    case "reload": tab.reload()
    case "stop": tab.stopLoading()
    case "focus": page.focusPage()
    case "devTools": try? tab.showDevTools()
    case "snapshot":
      guard let id = args["id"] as? Int else { return }
      Task { @MainActor [weak self] in
        guard let self, send != nil else { return }
        do {
          let data = try await tab.snapshotPNG()
          emit(["kind": "reply", "id": id, "png": data.base64EncodedString()])
        } catch {
          emit(["kind": "reply", "id": id, "error": error.localizedDescription])
        }
      }
    case "command":
      guard let id = args["id"] as? Int, let method = args["method"] as? String else { return }
      let params = args["params"] as? String
      Task { @MainActor [weak self] in
        guard let self, send != nil else { return }
        do {
          let result = try await tab.callDevToolsMethod(method, paramsJSON: params)
          emit(["kind": "reply", "id": id, "result": result])
        } catch {
          emit(["kind": "reply", "id": id, "error": error.localizedDescription])
        }
      }
    default: break
    }
  }
}

@_cdecl("omnigent_pane_create")
@MainActor
public func createPane(_ handle: UnsafeMutableRawPointer, _ host: UnsafePointer<CChar>, _ port: UInt16,
                       _ password: UnsafePointer<CChar>, _ partition: UnsafePointer<CChar>,
                       _ context: UnsafeMutableRawPointer, _ send: @escaping PaneEvent) -> UnsafeMutableRawPointer? {
  let parent = Unmanaged<NSView>.fromOpaque(handle).takeUnretainedValue()
  let url = URL(filePath: String(cString: host))
  guard parent.window != nil, FileManager.default.isExecutableFile(atPath:
          url.appending(path: "Contents/MacOS/").appending(path: SessionConfiguration.hostAppName).path),
        let proxy = SessionConfiguration.LoopbackProxy(port: port, password: String(cString: password)) else { return nil }
  let owner = PaneSession.shared(host: url, proxy: proxy)
  let pane = BrowserPane(parent: parent, session: owner.session, partition: String(cString: partition),
                         context: context, send: send)
  return Unmanaged.passRetained(pane).toOpaque()
}

@_cdecl("omnigent_pane_perform")
@MainActor
public func performPane(_ handle: UnsafeMutableRawPointer, _ json: UnsafePointer<CChar>) {
  guard let args = try? JSONSerialization.jsonObject(with: Data(String(cString: json).utf8)) as? [String: Any] else { return }
  Unmanaged<BrowserPane>.fromOpaque(handle).takeUnretainedValue().perform(args)
}

@_cdecl("omnigent_pane_has_focus")
@MainActor
public func paneHasFocus(_ handle: UnsafeMutableRawPointer) -> Bool {
  let page = Unmanaged<BrowserPane>.fromOpaque(handle).takeUnretainedValue().page
  guard let focused = page.window?.firstResponder as? NSView else { return false }
  return focused.isDescendant(of: page)
}

@_cdecl("omnigent_pane_close")
@MainActor
public func closePane(_ handle: UnsafeMutableRawPointer) {
  Unmanaged<BrowserPane>.fromOpaque(handle).takeRetainedValue().close()
}

@_cdecl("omnigent_pane_stop_session")
@MainActor
public func stopPaneSession(_ port: UInt16) { PaneSession.stop(port: port) }
