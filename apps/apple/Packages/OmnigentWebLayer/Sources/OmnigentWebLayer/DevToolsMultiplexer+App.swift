internal import Foundation
internal import Synchronization

/// Why one of the app's own DevTools requests got no reply.
nonisolated enum AppRequestError: Error, Equatable {
  /// The browser's pipe closed first.
  case browserGone
  /// Chromium answered with something that is not a JSON object.
  case malformedReply
  /// No reply within the time allowed.
  case timedOut
}

// MARK: The multiplexer's and the app's own requests

nonisolated extension DevToolsMultiplexer {
  /// Sends a request of the multiplexer's own, whose reply nobody reads (failures are logged).
  func internalCommand(
    _ state: inout State, _ method: String, _ params: [String: Any], session: String? = nil
  ) {
    let upstreamID = state.nextUpstreamID
    state.nextUpstreamID += 1
    var message: [String: Any] = ["id": upstreamID, "method": method, "params": params]
    if let session { message["sessionId"] = session }
    guard let data = Self.data(message) else { return }
    state.pending[upstreamID] = Pending(client: nil, originalID: 0, attachTarget: nil)
    sendUpstream(data)
  }

  /// Fails every app request still waiting: the browser is gone.
  func failAppRequests() {
    let waiters = appWaiters.withLock { waiters in
      defer { waiters = [:] }
      return Array(waiters.values)
    }
    for waiter in waiters { waiter.resume(throwing: AppRequestError.browserGone) }
  }

  /// Sends one DevTools request on the app's behalf, outside every agent's scope, and returns
  /// Chromium's reply (`result` or `error`).
  /// - Parameters:
  ///   - method: The method.
  ///   - params: Its parameters.
  ///   - session: A session the app attached, or nil for the browser.
  ///   - timeout: How long to wait for the reply.
  /// - Returns: The reply object.
  /// - Throws: `AppRequestError` when there is no reply.
  func appRequest(
    _ method: String, _ params: [String: Any] = [:], session: String? = nil,
    timeout: Duration = .seconds(10)
  ) async throws -> [String: Any] {
    let id = state.withLock { state in
      defer { state.nextUpstreamID += 1 }
      return state.nextUpstreamID
    }
    var message: [String: Any] = ["id": id, "method": method, "params": params]
    if let session { message["sessionId"] = session }
    guard let data = Self.data(message) else { throw AppRequestError.malformedReply }
    let attachTarget = method == "Target.attachToTarget" ? params["targetId"] as? String : nil
    let reply: Data = try await withCheckedThrowingContinuation { continuation in
      appWaiters.withLock { $0[id] = continuation }
      state.withLock { state in
        state.pending[id] = Pending(client: nil, originalID: 0, attachTarget: nil, method: method)
        if let attachTarget { state.appAttaches.insert(attachTarget) }
      }
      sendUpstream(data)
      Task { [weak self] in
        do {
          try await Task.sleep(for: timeout)
        } catch {
          return  // Never cancelled; nothing to expire.
        }
        self?.expireAppRequest(id)
      }
    }
    return Self.object(reply)
  }

  /// Fails a request that is still waiting.
  private func expireAppRequest(_ id: Int) {
    guard let waiter = appWaiters.withLock({ $0.removeValue(forKey: id) }) else { return }
    state.withLock { _ = $0.pending.removeValue(forKey: id) }
    waiter.resume(throwing: AppRequestError.timedOut)
  }
}
