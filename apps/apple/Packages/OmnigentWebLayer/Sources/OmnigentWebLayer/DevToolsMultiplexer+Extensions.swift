internal import Foundation
internal import Synchronization

// MARK: Extensions

/// Keeps agents out of browser extensions unless the user allows it. An extension's pages,
/// frames and content-script worlds hold its privileges (every site's cookies, its storage, its
/// service worker), so an agent driving a tab could borrow them. With the shield up an agent
/// cannot attach to or keep using an extension page or frame, navigate to one, see a content
/// script's world, or name an execution context it was not shown as a page world.
nonisolated extension DevToolsMultiplexer {
  /// Whether `url` is an extension's page or resource.
  static func isExtensionURL(_ url: String?) -> Bool {
    url?.lowercased().hasPrefix("chrome-extension:") == true
  }

  /// Lets agents reach extensions, or (the default) keeps them out.
  func setAllowsExtensions(_ allowed: Bool) {
    state.withLock { $0.allowsExtensions = allowed }
  }

  /// Whether agents may reach extensions.
  var allowsExtensions: Bool { state.withLock { $0.allowsExtensions } }

  /// Why a page-session request must be refused to keep agents out of extensions, if it must.
  func extensionRefusal(_ state: State, _ request: Request) -> String? {
    guard !state.allowsExtensions, let session = request.session else { return nil }
    if let target = state.sessionTargets[session],
      Self.isExtensionURL(state.targets[target]?.url), request.method != "Target.detachFromTarget"
    {
      return "This page belongs to a browser extension; agents may not use it."
    }
    if request.method == "Page.navigate", Self.isExtensionURL(request.params["url"] as? String) {
      return "Agents may not open browser extension pages."
    }
    let known = state.knownContexts[session] ?? []
    for key in ["contextId", "executionContextId"] {
      if let context = request.params[key] as? Int, !known.contains(context) {
        return "Execution context \(context) is not one of this page's worlds."
      }
    }
    if let unique = request.params["uniqueContextId"] as? String,
      !state.knownUniqueContexts.contains(unique)
    {
      return "That execution context is not one of this page's worlds."
    }
    return nil
  }

  /// Remembers the world a `Page.createIsolatedWorld` made, so the agent may use it.
  func noteCreatedWorld(_ state: inout State, _ pending: Pending, _ message: [String: Any]) {
    guard pending.method == "Page.createIsolatedWorld", let session = pending.session,
      let context = (message["result"] as? [String: Any])?["executionContextId"] as? Int
    else { return }
    state.knownContexts[session, default: []].insert(context)
  }

  /// Records page worlds and withholds what belongs to extensions. Returns true when the event
  /// must not reach the agent.
  func withholdsExtensionEvent(
    _ state: inout State, _ method: String, _ params: [String: Any], session: String
  ) -> Bool {
    if Self.worldEvents.contains(method) {
      return noteWorld(&state, method, params, session: session)
    }
    if method == "Target.attachedToTarget" {
      return withholdsExtensionChild(&state, params, parent: session)
    }
    guard !state.allowsExtensions else { return false }
    if let target = state.sessionTargets[session], Self.isExtensionURL(state.targets[target]?.url) {
      return method != "Target.detachedFromTarget"
    }
    // Console messages and exceptions from a content script's world name a hidden context.
    let details = params["exceptionDetails"] as? [String: Any]
    let context = params["executionContextId"] as? Int ?? details?["executionContextId"] as? Int
    if let context {
      return !(state.knownContexts[session] ?? []).contains(context)
    }
    return false
  }

  /// Runtime's events about execution contexts.
  static let worldEvents: Set<String> = [
    "Runtime.executionContextCreated", "Runtime.executionContextsCleared",
    "Runtime.executionContextDestroyed",
  ]

  /// Keeps `knownContexts` current from one of `worldEvents`. Returns whether it is withheld.
  private func noteWorld(
    _ state: inout State, _ method: String, _ params: [String: Any], session: String
  ) -> Bool {
    switch method {
    case "Runtime.executionContextCreated":
      let context = params["context"] as? [String: Any] ?? [:]
      if Self.isExtensionURL(context["origin"] as? String) {
        return !state.allowsExtensions
      }
      if let id = context["id"] as? Int { state.knownContexts[session, default: []].insert(id) }
      if let unique = context["uniqueId"] as? String { state.knownUniqueContexts.insert(unique) }
      return false
    case "Runtime.executionContextsCleared":
      state.knownContexts[session] = []
      return false
    default:  // Runtime.executionContextDestroyed
      guard let id = params["executionContextId"] as? Int,
        state.knownContexts[session]?.remove(id) == nil
      else { return false }
      return !state.allowsExtensions
    }
  }

  /// Records an auto-attached child's target; detaches and hides it when it is an extension's.
  private func withholdsExtensionChild(
    _ state: inout State, _ params: [String: Any], parent: String
  ) -> Bool {
    let info = params["targetInfo"] as? [String: Any] ?? [:]
    guard let child = params["sessionId"] as? String else { return false }
    if let target = info["targetId"] as? String { state.sessionTargets[child] = target }
    guard !state.allowsExtensions, Self.isExtensionURL(info["url"] as? String) else {
      return false
    }
    state.sessionTargets[child] = nil
    internalCommand(&state, "Target.detachFromTarget", ["sessionId": child], session: parent)
    return true
  }

  /// Drops what the multiplexer knows about sessions that are gone.
  func forgetSessions(_ state: inout State, keeping live: Set<String>) {
    state.sessionTargets = state.sessionTargets.filter { live.contains($0.key) }
    state.knownContexts = state.knownContexts.filter { live.contains($0.key) }
  }
}
