import Combine
import Foundation

#if canImport(WidgetKit)
  import WidgetKit
#endif

/// The App Group the app and its widget extension share. The widgets can't sign in
/// to a server, so they show the summary the web app last handed the app.
enum WidgetSharedContainer {
  static let appGroupIdentifier = "group.ai.omnigent.ios"

  static var snapshotURL: URL? {
    FileManager.default
      .containerURL(forSecurityApplicationGroupIdentifier: appGroupIdentifier)?
      .appendingPathComponent("widget-snapshot.json")
  }
}

/// What the widgets show: the web app's summary (`web/src/lib/widgetSnapshot.ts`)
/// plus the server it came from, which the app stamps from the page's pinned origin
/// and never takes from the page itself.
struct WidgetSnapshot: Codable, Equatable {
  static let supportedVersion = 1

  var server: WidgetServer
  var content: WidgetSnapshotContent
  /// When the widgets last reloaded for this summary; unchanged writes keep it.
  var reloadedAt: Date?

  /// A snapshot this old says so, since its sessions have likely moved on.
  static let staleInterval: TimeInterval = 6 * 60 * 60

  func isStale(at date: Date) -> Bool {
    date.timeIntervalSince(content.generatedAt) > Self.staleInterval
  }
}

struct WidgetServer: Codable, Equatable {
  /// `scheme://host[:port]`, as `URL.omnigentOrigin` writes it.
  var origin: String
  /// `host[:port]`, for the widgets' footer.
  var label: String

  init(origin: String) {
    self.origin = origin
    if let url = URL(string: origin), let host = url.host {
      label = url.port.map { "\(host):\($0)" } ?? host
    } else {
      label = origin
    }
  }
}

struct WidgetSnapshotContent: Codable, Equatable {
  var version: Int
  var generatedAt: Date
  var counts: WidgetCounts
  var sessions: [WidgetSession]
  var automations: [WidgetAutomation]
  var automationPages: Bool

  /// Automations due after `date`, soonest first; earlier runs have fired since the snapshot.
  func upcomingAutomations(after date: Date) -> [WidgetAutomation] {
    automations
      .filter { !$0.paused && ($0.nextRunAt.map { $0 > date } ?? false) }
      .sorted { ($0.nextRunAt ?? .distantFuture) < ($1.nextRunAt ?? .distantFuture) }
  }

  /// The session whose plan a widget shows when the user didn't pick one.
  var focusedPlanSession: WidgetSession? {
    sessions.first { $0.plan != nil }
  }
}

struct WidgetCounts: Codable, Equatable {
  var needsInput: Int
  var running: Int
  var unread: Int
  var failedAutomations: Int

  static let zero = WidgetCounts(needsInput: 0, running: 0, unread: 0, failedAutomations: 0)
}

enum WidgetSessionState: String, Codable, Equatable {
  case needsInput = "needs_input"
  case running
  case failed
  case unread
  case idle

  init(from decoder: Decoder) throws {
    let raw = try decoder.singleValueContainer().decode(String.self)
    self = Self(rawValue: raw) ?? .idle
  }
}

struct WidgetSession: Codable, Equatable, Identifiable {
  var id: String
  var title: String
  var state: WidgetSessionState
  var updatedAt: Date
  var agentName: String?
  var blockedOn: String?
  var plan: WidgetPlan?
}

struct WidgetPlan: Codable, Equatable {
  var name: String?
  var finished: Int
  var total: Int
  var steps: [WidgetPlanStep]

  var fraction: Double { total > 0 ? Double(finished) / Double(total) : 0 }

  /// The step to name in a one-line summary: one waiting for the user, then one running.
  var currentStep: WidgetPlanStep? {
    steps.first { $0.state == .needsInput } ?? steps.first { $0.state == .running }
      ?? steps.first { $0.state == .ready || $0.state == .stopped }
  }
}

struct WidgetPlanStep: Codable, Equatable {
  var name: String
  var state: WidgetStepState
}

/// `StepState` in `web/src/lib/sessionJournal.ts`.
enum WidgetStepState: String, Codable, Equatable {
  case waiting
  case ready
  case running
  case stopped
  case needsInput = "needs_input"
  case done
  case failed

  init(from decoder: Decoder) throws {
    let raw = try decoder.singleValueContainer().decode(String.self)
    self = Self(rawValue: raw) ?? .waiting
  }
}

struct WidgetAutomation: Codable, Equatable, Identifiable {
  var id: String
  var name: String
  var nextRunAt: Date?
  var lastRunAt: Date?
  /// `ScheduledTaskRunStatus`, e.g. `succeeded` or `failed`.
  var lastRunStatus: String?
  var lastRunSessionId: String?
  var paused: Bool
}

/// Reads and writes the shared snapshot. The app writes; the widgets read.
final class WidgetSnapshotStore {
  static let shared = WidgetSnapshotStore(fileURL: WidgetSharedContainer.snapshotURL)

  /// Far above what the web app sends (it caps every list), so only a misbehaving page hits it.
  static let maxPayloadBytes = 256 * 1024
  static let maxSessions = 12
  static let maxAutomations = 12
  static let maxSteps = 12
  static let maxTextLength = 120
  /// Bounds every count, so badge sums can't overflow and crash the extension.
  static let maxCount = 9_999
  /// An unchanged summary still refreshes the widgets this often, so "Updated" stays honest.
  static let unchangedReloadInterval: TimeInterval = 10 * 60

  private let fileURL: URL?
  private let reloadTimelines: () -> Void

  init(fileURL: URL?, reloadTimelines: @escaping () -> Void = WidgetSnapshotStore.reloadAll) {
    self.fileURL = fileURL
    self.reloadTimelines = reloadTimelines
  }

  static func reloadAll() {
    #if canImport(WidgetKit)
      WidgetCenter.shared.reloadAllTimelines()
    #endif
  }

  private static func decoder() -> JSONDecoder {
    let decoder = JSONDecoder()
    decoder.dateDecodingStrategy = .secondsSince1970
    return decoder
  }

  private static func encoder() -> JSONEncoder {
    let encoder = JSONEncoder()
    encoder.dateEncodingStrategy = .secondsSince1970
    return encoder
  }

  func load() -> WidgetSnapshot? {
    guard let fileURL, let data = try? Data(contentsOf: fileURL),
      let snapshot = try? Self.decoder().decode(WidgetSnapshot.self, from: data),
      snapshot.content.version == WidgetSnapshot.supportedVersion
    else { return nil }
    return snapshot
  }

  /// Store the web app's summary for `origin`. Returns false when it was refused:
  /// too large, unreadable, or a version this build doesn't know.
  @discardableResult
  func accept(json: String, origin: String, now: Date = Date()) -> Bool {
    let data = Data(json.utf8)
    guard data.count <= Self.maxPayloadBytes,
      var content = try? Self.decoder().decode(WidgetSnapshotContent.self, from: data),
      content.version == WidgetSnapshot.supportedVersion
    else { return false }
    content = Self.sanitized(content, now: now)
    var snapshot = WidgetSnapshot(server: WidgetServer(origin: origin), content: content)
    let previous = load()
    let reload = Self.shouldReload(previous: previous, next: snapshot)
    snapshot.reloadedAt = reload ? content.generatedAt : previous?.reloadedAt
    guard write(snapshot) else { return false }
    if reload { reloadTimelines() }
    return true
  }

  /// Forget the summary, e.g. after signing out, so the widgets stop showing that account.
  func clear() {
    guard let fileURL, FileManager.default.fileExists(atPath: fileURL.path) else { return }
    try? FileManager.default.removeItem(at: fileURL)
    reloadTimelines()
  }

  /// Forget the summary unless it belongs to `origin`; nil clears it.
  func clear(unlessOrigin origin: String?) {
    guard let snapshot = load(), snapshot.server.origin != origin else { return }
    clear()
  }

  private func write(_ snapshot: WidgetSnapshot) -> Bool {
    guard let fileURL, let data = try? Self.encoder().encode(snapshot) else { return false }
    do {
      // Widgets render while the device is locked, after its first unlock.
      try data.write(
        to: fileURL, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
      return true
    } catch {
      NSLog("[omnigent] failed to write widget snapshot: \(String(describing: error))")
      return false
    }
  }

  static func shouldReload(previous: WidgetSnapshot?, next: WidgetSnapshot) -> Bool {
    guard let previous, let lastReload = previous.reloadedAt else { return true }
    if previous.server != next.server { return true }
    var unchanged = previous.content
    unchanged.generatedAt = next.content.generatedAt
    if unchanged != next.content { return true }
    return next.content.generatedAt.timeIntervalSince(lastReload) >= unchangedReloadInterval
  }

  static func sanitized(_ content: WidgetSnapshotContent, now: Date) -> WidgetSnapshotContent {
    var content = content
    content.generatedAt = min(content.generatedAt, now)
    content.counts = WidgetCounts(
      needsInput: bounded(content.counts.needsInput),
      running: bounded(content.counts.running),
      unread: bounded(content.counts.unread),
      failedAutomations: bounded(content.counts.failedAutomations))
    content.sessions = content.sessions
      .filter { WidgetRoute.isSafeIdentifier($0.id) }
      .prefix(maxSessions)
      .map { session in
        var session = session
        session.title = clip(session.title)
        session.agentName = session.agentName.map(clip)
        session.blockedOn = session.blockedOn.map(clip)
        if var plan = session.plan {
          plan.name = plan.name.map(clip)
          plan.steps = plan.steps.prefix(maxSteps).map {
            WidgetPlanStep(name: clip($0.name), state: $0.state)
          }
          plan.total = max(bounded(plan.total), plan.steps.count)
          plan.finished = min(bounded(plan.finished), plan.total)
          session.plan = plan
        }
        return session
      }
    content.automations = content.automations
      .filter { WidgetRoute.isSafeIdentifier($0.id) }
      .prefix(maxAutomations)
      .map { automation in
        var automation = automation
        automation.name = clip(automation.name)
        if let session = automation.lastRunSessionId, !WidgetRoute.isSafeIdentifier(session) {
          automation.lastRunSessionId = nil
        }
        return automation
      }
    return content
  }

  private static func bounded(_ count: Int) -> Int {
    min(max(0, count), maxCount)
  }

  private static func clip(_ text: String) -> String {
    let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
    guard trimmed.count > maxTextLength else { return trimmed }
    return String(trimmed.prefix(maxTextLength - 1)) + "…"
  }
}

/// Where a widget tap lands. Widget links use their own scheme, which the app does
/// not register: only this app's widgets can open it, so it never widens what the
/// public `omnigent://` deep links accept. The server is the snapshot's, never the link's.
enum WidgetRoute: Equatable, Hashable {
  case newSession
  case inbox
  case automations
  case automation(String)
  case session(String)

  static let scheme = "omnigent-widget"
  private static let host = "open"

  /// Server ids are hex, uuid or prefixed (`conv_…`). Anything else opens the list instead.
  static func isSafeIdentifier(_ id: String) -> Bool {
    guard !id.isEmpty, id.count <= 128 else { return false }
    return id.unicodeScalars.allSatisfy { scalar in
      switch scalar {
      case "a"..."z", "A"..."Z", "0"..."9", "_", "-": return true
      default: return false
      }
    }
  }

  /// A session route, or the inbox when the id isn't one a link can carry.
  static func forSession(_ id: String) -> WidgetRoute {
    isSafeIdentifier(id) ? .session(id) : .inbox
  }

  /// An automation's own page where the server has one, else the Automations list.
  static func forAutomation(_ id: String, pagesAvailable: Bool) -> WidgetRoute {
    pagesAvailable && isSafeIdentifier(id) ? .automation(id) : .automations
  }

  var url: URL {
    let suffix: String
    switch self {
    case .newSession: suffix = "new"
    case .inbox: suffix = "inbox"
    case .automations: suffix = "automations"
    case .automation(let id): suffix = "automations/\(id)"
    case .session(let id): suffix = "session/\(id)"
    }
    // Every id was checked by `isSafeIdentifier`, so the path needs no escaping.
    return URL(string: "\(Self.scheme)://\(Self.host)/\(suffix)")
      ?? URL(string: "\(Self.scheme)://\(Self.host)/new")!
  }

  init?(url: URL) {
    guard url.scheme?.lowercased() == Self.scheme, url.host?.lowercased() == Self.host,
      url.query == nil, url.fragment == nil
    else { return nil }
    let parts = url.path.split(separator: "/", omittingEmptySubsequences: true).map(String.init)
    switch parts.count {
    case 1:
      switch parts[0] {
      case "new": self = .newSession
      case "inbox": self = .inbox
      case "automations": self = .automations
      default: return nil
      }
    case 2:
      let id = parts[1]
      guard Self.isSafeIdentifier(id) else { return nil }
      switch parts[0] {
      case "automations": self = .automation(id)
      case "session": self = .session(id)
      default: return nil
      }
    default:
      return nil
    }
  }

  /// The basename-less SPA path the app routes to.
  var spaPath: String {
    switch self {
    case .newSession: return "/"
    case .inbox: return "/inbox"
    case .automations: return "/tasks"
    case .automation(let id): return "/tasks/\(id)"
    case .session(let id): return "/c/\(id)"
    }
  }
}

/// Hands a route from an App Intent (a Control Center control, Siri or Shortcuts) to the
/// app's root view. Intents that open the app run in the app's process. `pending` keeps
/// a route set before the view subscribes (a cold launch); `@Published` replays it.
@MainActor
final class WidgetRouteInbox: ObservableObject {
  static let shared = WidgetRouteInbox()
  @Published var pending: WidgetRoute?

  /// Every route as it is set. Use the emitted value: `@Published` emits before it
  /// stores, so reading `pending` from the subscriber sees the previous route.
  /// Stored, not computed: SwiftUI's `onReceive` subscribes again whenever it gets a
  /// new publisher, and each new subscription replays a route not yet consumed, so a
  /// handler that re-renders the view would keep reopening the same page.
  private(set) lazy var routes: AnyPublisher<WidgetRoute, Never> =
    $pending.compactMap { $0 }.eraseToAnyPublisher()

  /// Mark `route` handled once the assignment that emitted it has finished, unless a
  /// newer route replaced it meanwhile.
  func consume(_ route: WidgetRoute) {
    Task { @MainActor in
      if self.pending == route { self.pending = nil }
    }
  }
}
