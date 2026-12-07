internal import Foundation
internal import OWLProtocol
internal import os

/// Chrome extensions (protocol 1.7). The host loads `extensionDirectories` at launch; the rest
/// of Chrome's extension UI (commands, actions) has no browser window to live in, so the app
/// drives it over DevTools. See DESIGN.md, "Extensions (protocol 1.7)".
extension Session {
  /// Whether the running host loads extensions: protocol 1.7 or later.
  public var supportsExtensions: Bool {
    isReady && hostMinor >= UInt64(OWL_PROTOCOL_MINOR_EXTENSIONS)
  }

  /// HelloAck's ExtensionPaths: `extensionDirectories` as a JSON list, or nil when there are
  /// none or the host predates 1.7.
  func extensionPathsJSON() -> String? {
    let paths = extensionDirectories.map(\.path)
    guard !paths.isEmpty, hostMinor >= UInt64(OWL_PROTOCOL_MINOR_EXTENSIONS) else { return nil }
    do throws(WebLayerError) {
      return try Self.jsonString(paths, escapingSlashes: false)
    } catch {
      Logger.session.error(
        "Extension paths could not be encoded: \(error.localizedDescription, privacy: .public)")
      return nil
    }
  }

  /// Fires an extension's keyboard command the way Chrome's shortcut does: dispatches
  /// `chrome.commands.onCommand` in the extension's service worker in `view`'s profile, starting
  /// the worker if it sleeps. Chrome passes the active tab too; it is left out, because
  /// `chrome.tabs` does not know these views.
  /// - Parameters:
  ///   - command: The command's name in the manifest.
  ///   - extensionID: The extension.
  ///   - view: A view in the profile whose copy of the extension runs it.
  /// - Throws: `.devToolsFailed` when the worker cannot be reached or the dispatch throws.
  public func dispatchExtensionCommand(_ command: String, extensionID: String, in view: WebView)
    async throws(WebLayerError)
  {
    let method = "chrome.commands.onCommand"
    guard let devTools else {
      throw .devToolsFailed(method: method, message: "This browser runs without DevTools.")
    }
    guard Self.isExtensionID(extensionID) else {
      throw .devToolsFailed(method: method, message: "\(extensionID) is not an extension ID.")
    }
    let infoJSON = try await view.callDevToolsMethod("Target.getTargetInfo")
    let info = try DevToolsJSON.object(infoJSON, method: "Target.getTargetInfo")
    guard
      let context = (info["targetInfo"] as? [String: Any])?["browserContextId"] as? String
    else {
      throw .devToolsFailed(method: method, message: "The view's profile is unknown.")
    }
    let multiplexer = devTools.multiplexer
    var worker = try await Self.workerTarget(extensionID, context: context, multiplexer)
    if worker == nil {
      try await Self.startWorker(extensionID, through: view)
      for _ in 0..<30 where worker == nil {
        try await Self.pause(.milliseconds(100))
        worker = try await Self.workerTarget(extensionID, context: context, multiplexer)
      }
    }
    guard let worker else {
      throw .devToolsFailed(
        method: method, message: "The extension's service worker did not start.")
    }
    try await Self.dispatch(command, to: worker, multiplexer)
  }

  /// Whether `id` is shaped like a Chrome extension ID: 32 letters a to p.
  public static func isExtensionID(_ id: String) -> Bool {
    id.count == 32 && id.allSatisfy { ("a"..."p").contains($0) }
  }

  private static func workerTarget(
    _ extensionID: String, context: String, _ multiplexer: DevToolsMultiplexer
  ) async throws(WebLayerError) -> String? {
    let reply = try await request(multiplexer, "Target.getTargets")
    let infos = reply["targetInfos"] as? [[String: Any]] ?? []
    let prefix = "chrome-extension://\(extensionID)/"
    return infos.first {
      $0["type"] as? String == "service_worker"
        && ($0["url"] as? String)?.hasPrefix(prefix) == true
        && $0["browserContextId"] as? String == context
    }?["targetId"] as? String
  }

  private static func startWorker(_ extensionID: String, through view: WebView)
    async throws(WebLayerError)
  {
    let scope = try jsonString(["scopeURL": "chrome-extension://\(extensionID)/"])
    _ = try await view.callDevToolsMethod("ServiceWorker.enable")
    do {
      _ = try await view.callDevToolsMethod("ServiceWorker.startWorker", paramsJSON: scope)
    } catch {
      _ = try await view.callDevToolsMethod("ServiceWorker.disable")
      throw error
    }
    _ = try await view.callDevToolsMethod("ServiceWorker.disable")
  }

  private static func dispatch(
    _ command: String, to worker: String, _ multiplexer: DevToolsMultiplexer
  ) async throws(WebLayerError) {
    let attached = try await request(
      multiplexer, "Target.attachToTarget", ["targetId": worker, "flatten": true])
    guard let session = attached["sessionId"] as? String else {
      throw .devToolsFailed(method: "Target.attachToTarget", message: "No session was attached.")
    }
    let name = try jsonString(command)
    let result: [String: Any]
    do {
      _ = try await request(multiplexer, "Runtime.runIfWaitingForDebugger", session: session)
      result = try await request(
        multiplexer, "Runtime.evaluate",
        ["expression": "chrome.commands.onCommand.dispatch(\(name)); true", "returnByValue": true],
        session: session)
    } catch {
      _ = try await request(multiplexer, "Target.detachFromTarget", ["sessionId": session])
      throw error
    }
    _ = try await request(multiplexer, "Target.detachFromTarget", ["sessionId": session])
    if let details = result["exceptionDetails"] as? [String: Any] {
      let text = (details["exception"] as? [String: Any])?["description"] as? String
      throw .devToolsFailed(
        method: "chrome.commands.onCommand", message: text ?? "The extension's listener threw.")
    }
  }

  /// One app request over the DevTools pipe; returns its `result`.
  private static func request(
    _ multiplexer: DevToolsMultiplexer, _ method: String, _ params: [String: Any] = [:],
    session: String? = nil
  ) async throws(WebLayerError) -> [String: Any] {
    let reply: [String: Any]
    do {
      reply = try await multiplexer.appRequest(method, params, session: session)
    } catch {
      throw .devToolsFailed(method: method, message: "\(error)")
    }
    if let error = reply["error"] as? [String: Any] {
      throw .devToolsFailed(
        method: method, message: error["message"] as? String ?? "Chromium refused it.")
    }
    return reply["result"] as? [String: Any] ?? [:]
  }

  private static func jsonString(_ value: some Encodable, escapingSlashes: Bool = true)
    throws(WebLayerError) -> String
  {
    let encoder = JSONEncoder()
    if !escapingSlashes { encoder.outputFormatting = [.withoutEscapingSlashes] }
    let data: Data
    do {
      data = try encoder.encode(value)
    } catch {
      throw .devToolsFailed(method: "JSON", message: error.localizedDescription)
    }
    guard let text = String(bytes: data, encoding: .utf8) else {
      throw .devToolsFailed(method: "JSON", message: "The encoder wrote invalid UTF-8.")
    }
    return text
  }

  private static func pause(_ duration: Duration) async throws(WebLayerError) {
    do {
      try await Task.sleep(for: duration)
    } catch {
      throw .devToolsFailed(method: "chrome.commands.onCommand", message: "Cancelled.")
    }
  }
}
