import AppIntents
import SwiftUI
import WidgetKit

/// A session the Task Plan widget can follow: one in the summary with a plan.
struct PlanSessionEntity: AppEntity {
  static let typeDisplayRepresentation: TypeDisplayRepresentation = "Session"
  static let defaultQuery = PlanSessionQuery()

  var id: String
  var title: String
  var planName: String?

  var displayRepresentation: DisplayRepresentation {
    DisplayRepresentation(
      title: LocalizedStringResource(stringLiteral: title),
      subtitle: planName.map { LocalizedStringResource(stringLiteral: $0) })
  }

  init(_ session: WidgetSession) {
    id = session.id
    title = session.title
    planName = session.plan?.name
  }
}

struct PlanSessionQuery: EntityQuery {
  private var sessions: [WidgetSession] {
    WidgetSnapshotStore.shared.load()?.content.sessions.filter { $0.plan != nil } ?? []
  }

  func entities(for identifiers: [PlanSessionEntity.ID]) async throws -> [PlanSessionEntity] {
    sessions.filter { identifiers.contains($0.id) }.map(PlanSessionEntity.init)
  }

  func suggestedEntities() async throws -> [PlanSessionEntity] {
    sessions.map(PlanSessionEntity.init)
  }
}

struct TaskPlanConfigurationIntent: WidgetConfigurationIntent {
  static let title: LocalizedStringResource = "Task Plan"
  static let description = IntentDescription(
    "Follow one session's tasks. Leave it empty to follow whichever session needs you most.")

  @Parameter(title: "Session")
  var session: PlanSessionEntity?
}

struct TaskPlanEntry: TimelineEntry {
  let date: Date
  let snapshot: WidgetSnapshot?
  /// The session picked in the widget's settings, if any.
  let pickedSessionId: String?
  var relevance: TimelineEntryRelevance?

  /// The picked session, or the most urgent one with a plan.
  var session: WidgetSession? {
    guard let content = snapshot?.content else { return nil }
    if let pickedSessionId {
      return content.sessions.first { $0.id == pickedSessionId && $0.plan != nil }
    }
    return content.focusedPlanSession
  }
}

struct TaskPlanProvider: AppIntentTimelineProvider {
  var store = WidgetSnapshotStore.shared

  func placeholder(in context: Context) -> TaskPlanEntry {
    TaskPlanEntry(date: Date(), snapshot: .preview, pickedSessionId: nil)
  }

  func snapshot(for configuration: TaskPlanConfigurationIntent, in context: Context) async
    -> TaskPlanEntry
  {
    let snapshot = context.isPreview ? (store.load() ?? .preview) : store.load()
    return TaskPlanEntry(
      date: Date(), snapshot: snapshot, pickedSessionId: configuration.session?.id)
  }

  func timeline(for configuration: TaskPlanConfigurationIntent, in context: Context) async
    -> Timeline<TaskPlanEntry>
  {
    let snapshot = store.load()
    let base = SnapshotTimeline.timeline(for: snapshot, now: Date())
    let entries = base.entries.map {
      TaskPlanEntry(
        date: $0.date, snapshot: $0.snapshot, pickedSessionId: configuration.session?.id,
        relevance: $0.relevance)
    }
    return Timeline(entries: entries, policy: base.policy)
  }
}

/// One session's plan, the way its Tasks tab shows it.
struct TaskPlanWidget: Widget {
  static let kind = "ai.omnigent.ios.widget.task-plan"

  var body: some WidgetConfiguration {
    AppIntentConfiguration(
      kind: Self.kind, intent: TaskPlanConfigurationIntent.self, provider: TaskPlanProvider()
    ) { entry in
      TaskPlanView(entry: entry).omnigentWidgetBackground()
    }
    .configurationDisplayName("Task Plan")
    .description("Follow a session's tasks as its agent works through them.")
    .supportedFamilies([.systemMedium, .systemLarge, .accessoryRectangular])
  }
}

struct TaskPlanView: View {
  @Environment(\.widgetFamily) private var family
  let entry: TaskPlanEntry

  var body: some View {
    if let snapshot = entry.snapshot {
      if let session = entry.session, let plan = session.plan {
        content(snapshot: snapshot, session: session, plan: plan)
          .widgetURL(WidgetRoute.forSession(session.id).url)
      } else {
        noPlan
          .widgetURL(WidgetRoute.inbox.url)
      }
    } else {
      NotConnectedView(compact: family == .accessoryRectangular)
    }
  }

  private var noPlan: some View {
    VStack(alignment: .leading, spacing: 4) {
      if family != .accessoryRectangular { OmnigentMark() }
      Text(
        entry.pickedSessionId == nil
          ? "No task plans right now" : "This session's plan isn't here"
      )
        .font(family == .accessoryRectangular ? .headline : .subheadline.weight(.semibold))
      Text(
        entry.pickedSessionId == nil
          ? "Plans from your recent sessions show here."
          : "Only your most recent sessions' plans are kept. Open it in Omnigent."
      )
      .font(.caption)
      .foregroundStyle(.secondary)
    }
    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
  }

  @ViewBuilder
  private func content(snapshot: WidgetSnapshot, session: WidgetSession, plan: WidgetPlan)
    -> some View
  {
    switch family {
    case .accessoryRectangular:
      VStack(alignment: .leading, spacing: 2) {
        Text(plan.name ?? session.title)
          .font(.headline)
          .lineLimit(1)
          .privacySensitive()
          .widgetAccentable()
        ProgressView(value: plan.fraction)
        Text(summary(plan))
          .font(.caption)
          .lineLimit(1)
          .privacySensitive()
      }
    default:
      VStack(alignment: .leading, spacing: family == .systemLarge ? 8 : 4) {
        HStack(alignment: .firstTextBaseline) {
          Image(systemName: session.state.symbol).foregroundStyle(session.state.color)
          Text(plan.name ?? "Tasks")
            .font(.headline)
            .lineLimit(1)
            .privacySensitive()
          Spacer(minLength: 4)
          Text("\(plan.finished)/\(plan.total)")
            .font(.caption.weight(.semibold).monospacedDigit())
            .foregroundStyle(.secondary)
        }
        Text(session.title)
          .font(.caption)
          .foregroundStyle(.secondary)
          .lineLimit(1)
          .privacySensitive()
        ProgressView(value: plan.fraction).tint(session.state.color)
        ForEach(Array(visibleSteps(plan, limit: stepLimit).enumerated()), id: \.offset) { _, step in
          StepRow(step: step)
        }
        Spacer(minLength: 0)
        SnapshotFooter(snapshot: snapshot, date: entry.date)
      }
    }
  }

  private var stepLimit: Int { family == .systemLarge ? 9 : 3 }

  /// The steps around the current one, so a long plan shows what's happening now.
  private func visibleSteps(_ plan: WidgetPlan, limit: Int) -> [WidgetPlanStep] {
    guard plan.steps.count > limit else { return plan.steps }
    // A step waiting for the user, else a running one, else the first open one.
    let current =
      plan.steps.firstIndex { $0.state == .needsInput }
      ?? plan.steps.firstIndex { $0.state == .running }
      ?? plan.steps.firstIndex { $0.state != .done && $0.state != .failed } ?? 0
    let start = max(0, min(current - 1, plan.steps.count - limit))
    return Array(plan.steps[start..<(start + limit)])
  }

  private func summary(_ plan: WidgetPlan) -> String {
    guard let step = plan.currentStep else { return "\(plan.finished) of \(plan.total) done" }
    return "\(plan.finished)/\(plan.total) · \(step.state.label): \(step.name)"
  }
}

struct StepRow: View {
  let step: WidgetPlanStep

  var body: some View {
    HStack(spacing: 6) {
      Image(systemName: step.state.symbol)
        .foregroundStyle(step.state.color)
        .frame(width: 16)
      Text(step.name)
        .font(.caption)
        .strikethrough(step.state == .done, color: .secondary)
        .foregroundStyle(step.state == .done ? .secondary : .primary)
        .lineLimit(1)
        .privacySensitive()
      Spacer(minLength: 4)
      if step.state == .needsInput || step.state == .failed || step.state == .running {
        Text(step.state.label)
          .font(.caption2.weight(.medium))
          .foregroundStyle(step.state.color)
      }
    }
  }
}
