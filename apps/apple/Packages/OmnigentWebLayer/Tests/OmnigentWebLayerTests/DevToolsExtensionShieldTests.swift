import Foundation
import Synchronization
import Testing

@testable import OmnigentWebLayer

/// Agents driving a tab cannot borrow an extension's privileges unless the user allows it, and
/// the app's own requests (extension commands) share the pipe without an agent's scope.
@Suite("DevTools extension shield")
struct DevToolsExtensionShieldTests {
  nonisolated final class Wire: Sendable {
    let upstream = Mutex<[Data]>([])
    let received = Mutex<[Data]>([])

    func lastUpstream() -> [String: Any] {
      DevToolsMultiplexer.object(upstream.withLock { $0.last ?? Data() })
    }
    func messages() -> [[String: Any]] { received.withLock { $0 }.map(DevToolsMultiplexer.object) }
    func lastReply() -> [String: Any] { messages().last { $0["id"] != nil } ?? [:] }
    func methods() -> [String] { messages().compactMap { $0["method"] as? String } }
  }

  struct Fixture {
    let multiplexer: DevToolsMultiplexer
    let wire: Wire
    let agent: UInt64

    func send(_ object: [String: Any]) {
      multiplexer.clientMessage(agent, Self.json(object))
    }

    func upstream(_ object: [String: Any]) {
      multiplexer.upstreamMessage(Self.json(object))
    }

    /// Answers the last request that went up with `result`.
    func answer(_ result: [String: Any]) {
      upstream(["id": wire.lastUpstream()["id"] as? Int ?? 0, "result": result])
    }

    static func json(_ object: [String: Any]) -> Data {
      (try? JSONSerialization.data(withJSONObject: object)) ?? Data()
    }
  }

  /// An agent attached to its tab T1 (session S1).
  private func attached(allowing: Bool = false) -> Fixture {
    let wire = Wire()
    let multiplexer = DevToolsMultiplexer { data in wire.upstream.withLock { $0.append(data) } }
    multiplexer.setAllowsExtensions(allowing)
    let agent = multiplexer.addClient(
      scope: "conv", send: { data in wire.received.withLock { $0.append(data) } }, close: {})
    let fixture = Fixture(multiplexer: multiplexer, wire: wire, agent: agent)
    fixture.upstream(target("T1", url: "https://example.com/"))
    multiplexer.setScope("conv", targets: ["T1"])
    fixture.send([
      "id": 1, "method": "Target.attachToTarget", "params": ["targetId": "T1", "flatten": true],
    ])
    fixture.upstream([
      "method": "Target.attachedToTarget",
      "params": ["sessionId": "S1", "targetInfo": ["targetId": "T1", "type": "page"]],
    ])
    fixture.answer(["sessionId": "S1"])
    return fixture
  }

  private func target(_ id: String, url: String, type: String = "page") -> [String: Any] {
    [
      "method": "Target.targetCreated",
      "params": ["targetInfo": ["targetId": id, "type": type, "url": url]],
    ]
  }

  private func context(_ id: Int, origin: String, unique: String) -> [String: Any] {
    [
      "method": "Runtime.executionContextCreated", "sessionId": "S1",
      "params": ["context": ["id": id, "origin": origin, "uniqueId": unique]],
    ]
  }

  @Test("a content script's world is hidden and cannot be named; page worlds can")
  func contentScriptWorldsAreHidden() {
    let fixture = attached()
    fixture.upstream(context(1, origin: "https://example.com", unique: "page"))
    fixture.upstream(context(7, origin: "chrome-extension://abc", unique: "script"))
    let shown = fixture.wire.messages().filter {
      $0["method"] as? String == "Runtime.executionContextCreated"
    }
    #expect(shown.count == 1)

    fixture.send([
      "id": 2, "method": "Runtime.evaluate", "sessionId": "S1",
      "params": ["expression": "1", "contextId": 7],
    ])
    #expect(fixture.wire.lastReply()["error"] != nil)
    fixture.send([
      "id": 3, "method": "Runtime.evaluate", "sessionId": "S1",
      "params": ["expression": "1", "uniqueContextId": "script"],
    ])
    #expect(fixture.wire.lastReply()["error"] != nil)
    fixture.send([
      "id": 4, "method": "Runtime.evaluate", "sessionId": "S1",
      "params": ["expression": "1", "contextId": 1],
    ])
    #expect(fixture.wire.lastUpstream()["method"] as? String == "Runtime.evaluate")
    #expect((fixture.wire.lastUpstream()["params"] as? [String: Any])?["contextId"] as? Int == 1)

    // Console messages from the hidden world stay hidden too.
    fixture.upstream([
      "method": "Runtime.consoleAPICalled", "sessionId": "S1", "params": ["executionContextId": 7],
    ])
    #expect(!fixture.wire.methods().contains("Runtime.consoleAPICalled"))
  }

  @Test("a world the agent created is its own to use")
  func createdWorldsAreAllowed() {
    let fixture = attached()
    fixture.send([
      "id": 2, "method": "Page.createIsolatedWorld", "sessionId": "S1", "params": ["frameId": "F"],
    ])
    fixture.answer(["executionContextId": 42])
    fixture.send([
      "id": 3, "method": "Runtime.evaluate", "sessionId": "S1",
      "params": ["expression": "1", "contextId": 42],
    ])
    #expect((fixture.wire.lastUpstream()["params"] as? [String: Any])?["contextId"] as? Int == 42)
  }

  @Test("an extension page cannot be opened, listed, attached or kept")
  func extensionPagesAreOutOfReach() {
    let fixture = attached()
    fixture.send([
      "id": 2, "method": "Page.navigate", "sessionId": "S1",
      "params": ["url": "chrome-extension://abc/options.html"],
    ])
    #expect(fixture.wire.lastReply()["error"] != nil)

    // An options page opened in the session's own tab group is still not the agent's.
    fixture.upstream(target("T2", url: "chrome-extension://abc/options.html"))
    fixture.multiplexer.addToScope("conv", target: "T2")
    fixture.send([
      "id": 3, "method": "Target.attachToTarget", "params": ["targetId": "T2", "flatten": true],
    ])
    #expect(fixture.wire.lastReply()["error"] != nil)
    fixture.send(["id": 4, "method": "Target.getTargets"])
    let infos =
      (fixture.wire.lastReply()["result"] as? [String: Any])?["targetInfos"] as? [[String: Any]]
    #expect(infos?.compactMap { $0["targetId"] as? String } == ["T1"])

    // The agent's own tab moving to a web-accessible extension page is shut off.
    fixture.upstream([
      "method": "Target.targetInfoChanged",
      "params": [
        "targetInfo": ["targetId": "T1", "type": "page", "url": "chrome-extension://abc/war.html"]
      ],
    ])
    fixture.send([
      "id": 5, "method": "Runtime.evaluate", "sessionId": "S1", "params": ["expression": "1"],
    ])
    #expect(fixture.wire.lastReply()["error"] != nil)
    fixture.upstream([
      "method": "Page.loadEventFired", "sessionId": "S1", "params": [:] as [String: Any],
    ])
    #expect(!fixture.wire.methods().contains("Page.loadEventFired"))
  }

  @Test("an extension's frame inside the tab is detached instead of handed to the agent")
  func extensionFramesAreDetached() {
    let fixture = attached()
    let establishedAttachments = fixture.wire.methods().filter { $0 == "Target.attachedToTarget" }
      .count
    fixture.upstream([
      "method": "Target.attachedToTarget", "sessionId": "S1",
      "params": [
        "sessionId": "C1", "waitingForDebugger": true,
        "targetInfo": [
          "targetId": "F1", "type": "iframe", "url": "chrome-extension://abc/frame.html",
        ],
      ],
    ])
    #expect(
      fixture.wire.methods().filter { $0 == "Target.attachedToTarget" }.count
        == establishedAttachments)
    let detach = fixture.wire.lastUpstream()
    #expect(detach["method"] as? String == "Target.detachFromTarget")
    #expect(detach["sessionId"] as? String == "S1")
    #expect((detach["params"] as? [String: Any])?["sessionId"] as? String == "C1")
    fixture.send([
      "id": 2, "method": "Runtime.evaluate", "sessionId": "C1", "params": ["expression": "1"],
    ])
    #expect(fixture.wire.lastReply()["error"] != nil)
  }

  @Test("when the user allows it, agents reach extensions as before")
  func allowingLiftsTheShield() {
    let fixture = attached(allowing: true)
    fixture.upstream(context(7, origin: "chrome-extension://abc", unique: "script"))
    #expect(fixture.wire.methods().contains("Runtime.executionContextCreated"))
    fixture.send([
      "id": 2, "method": "Runtime.evaluate", "sessionId": "S1",
      "params": ["expression": "1", "contextId": 7],
    ])
    #expect((fixture.wire.lastUpstream()["params"] as? [String: Any])?["contextId"] as? Int == 7)
    fixture.send([
      "id": 3, "method": "Page.navigate", "sessionId": "S1",
      "params": ["url": "chrome-extension://abc/options.html"],
    ])
    #expect(fixture.wire.lastUpstream()["method"] as? String == "Page.navigate")
  }

  @Test("the app's own requests get their replies, and its attaches stay open")
  func appRequestsShareThePipe() async throws {
    let wire = Wire()
    let multiplexer = DevToolsMultiplexer { data in wire.upstream.withLock { $0.append(data) } }
    let reply = Task {
      let reply = try await multiplexer.appRequest(
        "Target.attachToTarget", ["targetId": "W1", "flatten": true])
      return (reply["result"] as? [String: Any])?["sessionId"] as? String
    }
    while wire.upstream.withLock({ $0.isEmpty }) { await Task.yield() }
    let request = wire.lastUpstream()
    #expect(request["method"] as? String == "Target.attachToTarget")
    multiplexer.upstreamMessage(
      Fixture.json([
        "method": "Target.attachedToTarget",
        "params": ["sessionId": "A1", "targetInfo": ["targetId": "W1", "type": "service_worker"]],
      ]))
    multiplexer.upstreamMessage(
      Fixture.json(["id": request["id"] as? Int ?? 0, "result": ["sessionId": "A1"]]))
    #expect(try await reply.value == "A1")
    // No "nobody asked for this attach" detach followed.
    #expect(wire.upstream.withLock { $0.count } == 1)

    let late = Task {
      _ = try await multiplexer.appRequest("Target.getTargets", timeout: .milliseconds(50))
    }
    await #expect(throws: AppRequestError.timedOut) { try await late.value }
    let gone = Task { _ = try await multiplexer.appRequest("Target.getTargets") }
    while wire.upstream.withLock({ $0.count }) < 3 { await Task.yield() }
    multiplexer.upstreamClosed()
    await #expect(throws: AppRequestError.browserGone) { try await gone.value }
  }
}
