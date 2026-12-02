import SwiftUI
import WidgetKit

/// The sessions in flight, most urgent first, each with where its plan stands.
struct AgentsWidget: Widget {
  static let kind = "ai.omnigent.ios.widget.agents"

  var body: some WidgetConfiguration {
    StaticConfiguration(kind: Self.kind, provider: SnapshotProvider()) { entry in
      AgentsView(entry: entry).omnigentWidgetBackground()
    }
    .configurationDisplayName("Agents at Work")
    .description("Your sessions by what needs you first, with each one's current task.")
    .supportedFamilies([.systemMedium, .systemLarge])
  }
}

struct AgentsView: View {
  @Environment(\.widgetFamily) private var family
  let entry: SnapshotEntry

  private var rowLimit: Int { family == .systemLarge ? 6 : 3 }

  var body: some View {
    if let snapshot = entry.snapshot {
      VStack(alignment: .leading, spacing: family == .systemLarge ? 8 : 5) {
        header(snapshot.content.counts)
        let sessions = Array(snapshot.content.sessions.prefix(rowLimit))
        if sessions.isEmpty {
          Spacer()
          Text("No sessions yet. Start one in Omnigent.")
            .font(.subheadline)
            .foregroundStyle(.secondary)
          Spacer()
        } else {
          ForEach(sessions) { session in
            Link(destination: WidgetRoute.forSession(session.id).url) {
              SessionRow(session: session, date: entry.date)
            }
          }
          Spacer(minLength: 0)
        }
        SnapshotFooter(snapshot: snapshot, date: entry.date)
      }
      .widgetURL(WidgetRoute.inbox.url)
    } else {
      NotConnectedView()
    }
  }

  private func header(_ counts: WidgetCounts) -> some View {
    HStack {
      OmnigentMark()
      Spacer()
      CountChip(count: counts.needsInput, symbol: "exclamationmark.bubble.fill", color: .pink)
      CountChip(count: counts.running, symbol: "circle.dotted.circle", color: .blue)
    }
  }
}

struct SessionRow: View {
  let session: WidgetSession
  let date: Date

  /// The plan's current task, else why it waits, else the agent's name.
  private var detail: String? {
    if let step = session.plan?.currentStep { return step.name }
    if let blockedOn = session.blockedOn { return "Waiting on a \(blockedOn)" }
    return session.agentName
  }

  var body: some View {
    HStack(spacing: 8) {
      Image(systemName: session.state.symbol)
        .foregroundStyle(session.state.color)
        .frame(width: 18)
      VStack(alignment: .leading, spacing: 1) {
        Text(session.title)
          .font(.subheadline.weight(.medium))
          .lineLimit(1)
          .privacySensitive()
        Text(detail ?? session.state.label)
          .font(.caption)
          .foregroundStyle(.secondary)
          .lineLimit(1)
          .privacySensitive()
      }
      Spacer(minLength: 4)
      if let plan = session.plan {
        Gauge(value: plan.fraction) {
          EmptyView()
        } currentValueLabel: {
          Text("\(plan.finished)/\(plan.total)").font(.system(size: 9).monospacedDigit())
        }
        .gaugeStyle(.accessoryCircularCapacity)
        .tint(session.state.color)
        .scaleEffect(0.6)
        .frame(width: 30, height: 30)
      } else {
        Text(session.updatedAt, style: .relative)
          .font(.caption2.monospacedDigit())
          .foregroundStyle(.secondary)
          .multilineTextAlignment(.trailing)
          .frame(maxWidth: 64, alignment: .trailing)
      }
    }
  }
}
