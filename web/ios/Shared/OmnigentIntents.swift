import AppIntents

/// The pages a control, Siri or a shortcut can open.
enum OmnigentDestination: String, AppEnum {
  case newSession
  case inbox
  case automations
  /// The session whose task plan needs you most, as the widgets last saw it.
  case activeTasks

  static let typeDisplayRepresentation: TypeDisplayRepresentation = "Omnigent Page"
  static let caseDisplayRepresentations: [OmnigentDestination: DisplayRepresentation] = [
    .newSession: DisplayRepresentation(
      title: "New Session", image: .init(systemName: "plus.bubble")),
    .inbox: DisplayRepresentation(title: "Inbox", image: .init(systemName: "tray")),
    .automations: DisplayRepresentation(
      title: "Automations", image: .init(systemName: "clock.arrow.circlepath")),
    .activeTasks: DisplayRepresentation(
      title: "Active Task Plan", image: .init(systemName: "checklist")),
  ]

  var route: WidgetRoute {
    switch self {
    case .newSession: return .newSession
    case .inbox: return .inbox
    case .automations: return .automations
    case .activeTasks:
      return WidgetSnapshotStore.shared.load()?.content.focusedPlanSession
        .map { WidgetRoute.forSession($0.id) } ?? .newSession
    }
  }
}

/// Opens the app on a page of the server the widgets show. Built into the app and the
/// widget extension: an intent that opens the app runs in the app's process, where the
/// root view picks the route up from `WidgetRouteInbox`.
struct OpenOmnigentIntent: AppIntent {
  static let title: LocalizedStringResource = "Open Omnigent"
  static let description = IntentDescription(
    "Opens Omnigent to a new session, your inbox or your automations.")
  static let openAppWhenRun = true

  @Parameter(title: "Page", default: .newSession)
  var destination: OmnigentDestination

  init() {}

  init(destination: OmnigentDestination) {
    self.destination = destination
  }

  @MainActor
  func perform() async throws -> some IntentResult {
    WidgetRouteInbox.shared.pending = destination.route
    return .result()
  }
}

// Widget buttons and controls name one page each, with no parameter. Their intent
// runs in the app's process, rebuilt from the widget extension's copy of the type,
// and an enum parameter set in the extension arrives there as its default, so a
// parameterized `OpenOmnigentIntent` would open a new session from every button.
// App Shortcuts are declared in the app itself and keep `OpenOmnigentIntent`.

@MainActor
private func openPage(_ destination: OmnigentDestination) -> some IntentResult {
  WidgetRouteInbox.shared.pending = destination.route
  return .result()
}

struct OpenNewSessionIntent: AppIntent {
  static let title: LocalizedStringResource = "New Omnigent Session"
  static let openAppWhenRun = true
  static let isDiscoverable = false
  static let destination = OmnigentDestination.newSession

  @MainActor
  func perform() async throws -> some IntentResult { openPage(Self.destination) }
}

struct OpenInboxIntent: AppIntent {
  static let title: LocalizedStringResource = "Open Omnigent Inbox"
  static let openAppWhenRun = true
  static let isDiscoverable = false
  static let destination = OmnigentDestination.inbox

  @MainActor
  func perform() async throws -> some IntentResult { openPage(Self.destination) }
}

struct OpenAutomationsIntent: AppIntent {
  static let title: LocalizedStringResource = "Open Omnigent Automations"
  static let openAppWhenRun = true
  static let isDiscoverable = false
  static let destination = OmnigentDestination.automations

  @MainActor
  func perform() async throws -> some IntentResult { openPage(Self.destination) }
}

struct OpenActiveTasksIntent: AppIntent {
  static let title: LocalizedStringResource = "Open Omnigent Task Plan"
  static let openAppWhenRun = true
  static let isDiscoverable = false
  static let destination = OmnigentDestination.activeTasks

  @MainActor
  func perform() async throws -> some IntentResult { openPage(Self.destination) }
}

extension OmnigentDestination {
  /// The parameterless intent a widget button or control runs to open this page.
  var pageIntent: any AppIntent {
    switch self {
    case .newSession: return OpenNewSessionIntent()
    case .inbox: return OpenInboxIntent()
    case .automations: return OpenAutomationsIntent()
    case .activeTasks: return OpenActiveTasksIntent()
    }
  }
}
