import Combine
import SwiftUI
import XCTest

@testable import Omnigent

final class WidgetSnapshotTests: XCTestCase {
  private var directory: URL!
  private var reloads = 0

  override func setUpWithError() throws {
    directory = FileManager.default.temporaryDirectory
      .appendingPathComponent("WidgetSnapshotTests-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
    reloads = 0
  }

  override func tearDownWithError() throws {
    try? FileManager.default.removeItem(at: directory)
  }

  private func makeStore() -> WidgetSnapshotStore {
    WidgetSnapshotStore(fileURL: directory.appendingPathComponent("snapshot.json")) {
      [weak self] in self?.reloads += 1
    }
  }

  /// The shape `web/src/lib/widgetSnapshot.ts` sends.
  private func payload(
    version: Int = 1, generatedAt: Int = 1_764_700_000, sessionId: String = "conv_1",
    title: String = "Fix the build", extra: String = ""
  ) -> String {
    """
    {"version":\(version),"generatedAt":\(generatedAt),
     "counts":{"needsInput":1,"running":0,"unread":0,"failedAutomations":0},
     "sessions":[{"id":"\(sessionId)","title":"\(title)","state":"needs_input",
       "updatedAt":1764699000,"agentName":null,"blockedOn":"permission prompt",
       "plan":{"name":"Plan","finished":1,"total":2,
         "steps":[{"name":"One","state":"done"},{"name":"Two","state":"needs_input"}]}}\(extra)],
     "automations":[{"id":"st_1","name":"Triage","nextRunAt":1764710000,"lastRunAt":null,
       "lastRunStatus":"failed","lastRunSessionId":"conv_9","paused":false}],
     "automationPages":true}
    """
  }

  private let now = Date(timeIntervalSince1970: 1_764_700_100)

  func testStoresThePageSummaryUnderThePinnedOrigin() {
    let store = makeStore()
    XCTAssertTrue(store.accept(json: payload(), origin: "https://omnigent.example.com", now: now))
    let snapshot = store.load()
    XCTAssertEqual(snapshot?.server.origin, "https://omnigent.example.com")
    XCTAssertEqual(snapshot?.server.label, "omnigent.example.com")
    XCTAssertEqual(snapshot?.content.sessions.first?.state, .needsInput)
    XCTAssertEqual(snapshot?.content.sessions.first?.plan?.currentStep?.name, "Two")
    XCTAssertEqual(snapshot?.content.automations.first?.lastRunStatus, "failed")
    XCTAssertEqual(reloads, 1)
  }

  func testLabelsKeepANonDefaultPort() {
    XCTAssertEqual(WidgetServer(origin: "http://localhost:6767").label, "localhost:6767")
  }

  func testRefusesUnknownVersionsOversizedAndUnreadablePayloads() {
    let store = makeStore()
    XCTAssertFalse(store.accept(json: payload(version: 2), origin: "https://a.example.com"))
    XCTAssertFalse(store.accept(json: "not json", origin: "https://a.example.com"))
    let huge = String(repeating: " ", count: WidgetSnapshotStore.maxPayloadBytes + 1)
    XCTAssertFalse(store.accept(json: payload() + huge, origin: "https://a.example.com"))
    XCTAssertNil(store.load())
    XCTAssertEqual(reloads, 0)
  }

  func testUnknownStatesFallBackInsteadOfDroppingTheSummary() throws {
    let json = payload()
      .replacingOccurrences(
        of: "\"state\":\"needs_input\",", with: "\"state\":\"thinking\","
      )
      .replacingOccurrences(of: "\"state\":\"done\"", with: "\"state\":\"skipped\"")
    let store = makeStore()
    XCTAssertTrue(store.accept(json: json, origin: "https://a.example.com", now: now))
    let session = try XCTUnwrap(store.load()?.content.sessions.first)
    XCTAssertEqual(session.state, .idle)
    XCTAssertEqual(session.plan?.steps.first?.state, .waiting)
  }

  func testDropsRowsWhoseIdsCannotBeLinkedAndClipsText() throws {
    let long = String(repeating: "x", count: 500)
    let extra = """
      ,{"id":"../etc","title":"bad","state":"idle","updatedAt":1,"agentName":null,
        "blockedOn":null,"plan":null}
      """
    let store = makeStore()
    XCTAssertTrue(
      store.accept(
        json: payload(title: long, extra: extra), origin: "https://a.example.com", now: now))
    let content = try XCTUnwrap(store.load()?.content)
    XCTAssertEqual(content.sessions.map(\.id), ["conv_1"])
    XCTAssertEqual(content.sessions[0].title.count, WidgetSnapshotStore.maxTextLength)
  }

  func testSanitizingCapsStepsAndClampsProgressAndTime() {
    let steps = (0..<30).map { WidgetPlanStep(name: "s\($0)", state: .waiting) }
    let content = WidgetSnapshotContent(
      version: 1, generatedAt: now.addingTimeInterval(3600),
      counts: WidgetCounts(
        needsInput: -1, running: Int.max, unread: Int.max, failedAutomations: 0),
      sessions: [
        WidgetSession(
          id: "conv_1", title: "t", state: .running, updatedAt: now, agentName: nil,
          blockedOn: nil, plan: WidgetPlan(name: nil, finished: 99, total: 3, steps: steps))
      ],
      automations: [], automationPages: false)
    let clean = WidgetSnapshotStore.sanitized(content, now: now)
    XCTAssertEqual(clean.generatedAt, now)
    XCTAssertEqual(clean.counts.needsInput, 0)
    XCTAssertEqual(clean.counts.running, WidgetSnapshotStore.maxCount)
    // The Shortcuts widget adds counts for its Inbox badge.
    XCTAssertEqual(clean.counts.unread + clean.counts.needsInput, WidgetSnapshotStore.maxCount)
    let plan = clean.sessions[0].plan
    XCTAssertEqual(plan?.steps.count, WidgetSnapshotStore.maxSteps)
    XCTAssertEqual(plan?.total, WidgetSnapshotStore.maxSteps)
    XCTAssertEqual(plan?.finished, WidgetSnapshotStore.maxSteps)
  }

  func testReloadsTimelinesOnlyWhenTheSummaryChangesOrAgesOut() {
    let store = makeStore()
    let origin = "https://a.example.com"
    let start = 1_764_700_000
    func send(after seconds: Int, title: String = "Fix the build") {
      let at = start + seconds
      store.accept(
        json: payload(generatedAt: at, title: title), origin: origin,
        now: Date(timeIntervalSince1970: TimeInterval(at)))
    }
    send(after: 0)
    XCTAssertEqual(reloads, 1)
    // The web app resends an unchanged summary every 5 minutes.
    send(after: 300)
    XCTAssertEqual(reloads, 1, "an unchanged summary 5 minutes later doesn't reload")
    send(after: 600)
    XCTAssertEqual(reloads, 2, "10 minutes after the last reload, an unchanged one does")
    send(after: 660, title: "Renamed")
    XCTAssertEqual(reloads, 3, "a change reloads at once")
    send(after: 720, title: "Renamed")
    XCTAssertEqual(reloads, 3)
    store.accept(
      json: payload(generatedAt: start + 780, title: "Renamed"), origin: "https://b.example.com",
      now: Date(timeIntervalSince1970: TimeInterval(start + 780)))
    XCTAssertEqual(reloads, 4, "another server reloads")
  }

  func testClearsForAnotherServerButKeepsTheSameOne() {
    let store = makeStore()
    store.accept(json: payload(), origin: "https://a.example.com", now: now)
    store.clear(unlessOrigin: "https://a.example.com")
    XCTAssertNotNil(store.load())
    store.clear(unlessOrigin: "https://b.example.com")
    XCTAssertNil(store.load())
    store.accept(json: payload(), origin: "https://a.example.com", now: now)
    store.clear(unlessOrigin: nil)
    XCTAssertNil(store.load())
  }

  @MainActor
  func testSettingsDropTheWidgetsWhenTheSavedServerChanges() {
    let store = makeStore()
    let defaults = UserDefaults(suiteName: "WidgetSnapshotTests-\(UUID().uuidString)")!
    let settings = SettingsStore(defaults: defaults, widgetSnapshots: store)
    settings.serverURL = "https://a.example.com/ml/omnigents"
    store.accept(json: payload(), origin: "https://a.example.com", now: now)
    settings.serverURL = "https://a.example.com/ml/omnigents/"
    XCTAssertNotNil(store.load(), "same origin keeps the widgets")
    settings.serverURL = nil
    XCTAssertNil(store.load(), "signing out drops them")
  }

  func testStaleAfterSixHours() throws {
    let store = makeStore()
    store.accept(json: payload(), origin: "https://a.example.com", now: now)
    let snapshot = try XCTUnwrap(store.load())
    XCTAssertFalse(snapshot.isStale(at: snapshot.content.generatedAt.addingTimeInterval(60)))
    XCTAssertTrue(snapshot.isStale(at: snapshot.content.generatedAt.addingTimeInterval(7 * 3600)))
  }

  func testUpcomingAutomationsSkipPastAndPausedRuns() {
    func automation(_ id: String, _ offset: TimeInterval?, paused: Bool = false)
      -> WidgetAutomation
    {
      WidgetAutomation(
        id: id, name: id, nextRunAt: offset.map { now.addingTimeInterval($0) }, lastRunAt: nil,
        lastRunStatus: nil, lastRunSessionId: nil, paused: paused)
    }
    let content = WidgetSnapshotContent(
      version: 1, generatedAt: now, counts: .zero, sessions: [],
      automations: [
        automation("later", 7200), automation("past", -60), automation("paused", 60, paused: true),
        automation("soon", 600), automation("never", nil),
      ],
      automationPages: false)
    XCTAssertEqual(content.upcomingAutomations(after: now).map(\.id), ["soon", "later"])
  }

  // MARK: - Widget links

  func testWidgetRoutesRoundTripToSPAPaths() {
    let cases: [(WidgetRoute, String)] = [
      (.newSession, "/"), (.inbox, "/inbox"), (.automations, "/tasks"),
      (.automation("st_1"), "/tasks/st_1"), (.session("e4f5a6b7c8d9"), "/c/e4f5a6b7c8d9"),
    ]
    for (route, path) in cases {
      XCTAssertEqual(WidgetRoute(url: route.url), route)
      XCTAssertEqual(route.spaPath, path)
      XCTAssertEqual(route.url.scheme, "omnigent-widget")
    }
  }

  func testWidgetRoutesRejectAnythingElse() {
    for raw in [
      "omnigent://open/inbox",
      "omnigent-widget://elsewhere/inbox",
      "omnigent-widget://open/settings",
      "omnigent-widget://open/session/a%2Fb",
      "omnigent-widget://open/session/..",
      "omnigent-widget://open/session/id?view=terminal",
      "omnigent-widget://open/session/id#x",
      "omnigent-widget://open/session/id/extra",
      "omnigent-widget://open/session",
    ] {
      XCTAssertNil(WidgetRoute(url: URL(string: raw)!), raw)
    }
  }

  func testUnsafeIdsFallBackToTheirList() {
    XCTAssertEqual(WidgetRoute.forSession("a b"), .inbox)
    XCTAssertEqual(WidgetRoute.forAutomation("st_1", pagesAvailable: false), .automations)
    XCTAssertEqual(WidgetRoute.forAutomation("st_1", pagesAvailable: true), .automation("st_1"))
    XCTAssertFalse(WidgetRoute.isSafeIdentifier(String(repeating: "a", count: 129)))
  }

  @MainActor
  func testIntentRoutesReachAMountedSubscriberInOrder() async {
    let inbox = WidgetRouteInbox()
    var received: [WidgetRoute] = []
    // The root view's handler: open the emitted route, then mark it handled.
    let subscription = inbox.routes.sink { route in
      received.append(route)
      inbox.consume(route)
    }
    inbox.pending = .inbox
    inbox.pending = .automations
    await Task.yield()
    await Task.yield()
    XCTAssertEqual(received, [.inbox, .automations])
    XCTAssertNil(inbox.pending, "a handled route is not replayed to the next subscriber")
    subscription.cancel()
  }

  @MainActor
  func testRouteSetBeforeTheViewSubscribesIsReplayed() {
    let inbox = WidgetRouteInbox()
    inbox.pending = .newSession
    var received: [WidgetRoute] = []
    let subscription = inbox.routes.sink { received.append($0) }
    XCTAssertEqual(received, [.newSession])
    subscription.cancel()
  }

  /// SwiftUI subscribes `onReceive` again for every new publisher it is handed, and a
  /// new subscription replays a route not yet consumed. A handler that re-renders the
  /// view must still get each route once, not reopen the page in a loop.
  @MainActor
  func testARerenderingSubscriberGetsEachRouteOnce() {
    let inbox = WidgetRouteInbox()
    let probe = RouteProbe()
    let window = UIWindow(frame: CGRect(x: 0, y: 0, width: 200, height: 200))
    window.rootViewController = UIHostingController(
      rootView: RouteProbeView(inbox: inbox, probe: probe))
    window.makeKeyAndVisible()
    RunLoop.main.run(until: Date().addingTimeInterval(0.2))
    inbox.pending = .inbox
    RunLoop.main.run(until: Date().addingTimeInterval(1))
    XCTAssertEqual(probe.routes, [.inbox])
    window.isHidden = true
  }

  func testEachPageHasItsOwnParameterlessIntent() {
    XCTAssertTrue(OmnigentDestination.newSession.pageIntent is OpenNewSessionIntent)
    XCTAssertTrue(OmnigentDestination.inbox.pageIntent is OpenInboxIntent)
    XCTAssertTrue(OmnigentDestination.automations.pageIntent is OpenAutomationsIntent)
    XCTAssertTrue(OmnigentDestination.activeTasks.pageIntent is OpenActiveTasksIntent)
    XCTAssertEqual(OpenInboxIntent.destination.route, .inbox)
    XCTAssertEqual(OpenAutomationsIntent.destination.route, .automations)
    XCTAssertEqual(OpenNewSessionIntent.destination.route, .newSession)
  }

  func testPublicDeepLinksStillRejectWidgetPaths() {
    XCTAssertNil(DeepLink.parse(URL(string: "omnigent://localhost:8000/inbox")!))
    XCTAssertNil(DeepLink.parse(WidgetRoute.inbox.url))
  }
}

/// Counts the routes a mounted view receives; each one re-renders it, as opening a page does.
@MainActor
private final class RouteProbe: ObservableObject {
  @Published var routes: [WidgetRoute] = []
}

private struct RouteProbeView: View {
  let inbox: WidgetRouteInbox
  @ObservedObject var probe: RouteProbe

  var body: some View {
    Text("\(probe.routes.count)")
      .onReceive(inbox.routes) { route in
        // Stop re-rendering after a few, so a replay loop fails the test instead of hanging it.
        guard probe.routes.count < 5 else { return }
        probe.routes.append(route)
        inbox.consume(route)
      }
  }
}
