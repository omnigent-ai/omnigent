import AppIntents
import SwiftUI
import WidgetKit

/// One-tap ways into Omnigent, like other assistant apps' launchers, but each button
/// also says what's waiting behind it. The buttons run `OpenOmnigentIntent`: a small
/// widget opens only one link, but it can hold several intent buttons.
struct QuickActionsWidget: Widget {
  static let kind = "ai.omnigent.ios.widget.quick-actions"

  var body: some WidgetConfiguration {
    StaticConfiguration(kind: Self.kind, provider: SnapshotProvider()) { entry in
      QuickActionsView(entry: entry).omnigentWidgetBackground()
    }
    .configurationDisplayName("Omnigent Shortcuts")
    .description("Start a session or jump to your inbox, task plans or automations.")
    .supportedFamilies([.systemSmall, .systemMedium])
  }
}

struct QuickActionsView: View {
  @Environment(\.widgetFamily) private var family
  let entry: SnapshotEntry

  private var counts: WidgetCounts { entry.snapshot?.content.counts ?? .zero }

  private var actions: [QuickAction] {
    [
      QuickAction(
        title: "New", symbol: "plus.bubble.fill", color: .accentColor, badge: 0,
        destination: .newSession),
      QuickAction(
        title: "Inbox", symbol: "tray.fill", color: .pink,
        badge: counts.needsInput + counts.unread, destination: .inbox),
      // Opens the session whose plan needs attention most; without one, a new session.
      QuickAction(
        title: "Tasks", symbol: "checklist", color: .blue, badge: counts.running,
        destination: .activeTasks),
      QuickAction(
        title: "Automations", symbol: "clock.arrow.circlepath", color: .orange,
        badge: counts.failedAutomations, destination: .automations),
    ]
  }

  var body: some View {
    if family == .systemMedium {
      VStack(spacing: 10) {
        Button(intent: OpenOmnigentIntent(destination: .newSession)) {
          HStack {
            Image(systemName: "sparkles")
            Text("Ask Omnigent…").foregroundStyle(.secondary)
            Spacer()
            Image(systemName: "arrow.up.circle.fill").foregroundStyle(Color.accentColor)
          }
          .font(.subheadline)
          .padding(.horizontal, 12)
          .padding(.vertical, 10)
          .background(.fill.secondary, in: Capsule())
        }
        .buttonStyle(.plain)
        HStack(spacing: 8) {
          ForEach(actions.dropFirst()) { action in
            QuickActionButton(action: action)
          }
        }
      }
    } else {
      Grid(horizontalSpacing: 8, verticalSpacing: 8) {
        GridRow {
          QuickActionButton(action: actions[0])
          QuickActionButton(action: actions[1])
        }
        GridRow {
          QuickActionButton(action: actions[2])
          QuickActionButton(action: actions[3])
        }
      }
    }
  }
}

struct QuickAction: Identifiable {
  var id: String { title }
  let title: String
  let symbol: String
  let color: Color
  /// What waits behind the button; 0 shows none.
  let badge: Int
  let destination: OmnigentDestination
}

struct QuickActionButton: View {
  let action: QuickAction

  var body: some View {
    Button(intent: OpenOmnigentIntent(destination: action.destination)) {
      VStack(spacing: 4) {
        Image(systemName: action.symbol)
          .font(.title3)
          .foregroundStyle(action.color)
        Text(action.title)
          .font(.caption2.weight(.medium))
          .lineLimit(1)
          .minimumScaleFactor(0.8)
      }
      .frame(maxWidth: .infinity, maxHeight: .infinity)
      .background(.fill.secondary, in: RoundedRectangle(cornerRadius: 14, style: .continuous))
      .overlay(alignment: .topTrailing) {
        if action.badge > 0 {
          Text(action.badge > 99 ? "99+" : "\(action.badge)")
            .font(.caption2.weight(.bold).monospacedDigit())
            .foregroundStyle(.white)
            .padding(.horizontal, 5)
            .padding(.vertical, 1)
            .background(action.color, in: Capsule())
            .padding(4)
        }
      }
    }
    .buttonStyle(.plain)
  }
}
