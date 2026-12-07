import SwiftUI
import WidgetKit

/// When the next automation runs, and whether the last runs went well.
struct AutomationsWidget: Widget {
  static let kind = "ai.omnigent.ios.widget.automations"

  var body: some WidgetConfiguration {
    StaticConfiguration(kind: Self.kind, provider: SnapshotProvider()) { entry in
      AutomationsView(entry: entry).omnigentWidgetBackground()
    }
    .configurationDisplayName("Next Automation")
    .description(
      "A countdown to your next scheduled run, and any automation whose last run failed."
    )
    .supportedFamilies([.systemSmall, .systemMedium, .accessoryRectangular, .accessoryInline])
  }
}

struct AutomationsView: View {
  @Environment(\.widgetFamily) private var family
  let entry: SnapshotEntry

  var body: some View {
    if let snapshot = entry.snapshot {
      let content = snapshot.content
      let next = content.upcomingAutomations(after: entry.date)
      let route =
        next.first.map { WidgetRoute.forAutomation($0.id, pagesAvailable: content.automationPages) }
        ?? .automations
      Group {
        switch family {
        case .accessoryInline: inline(next.first)
        case .accessoryRectangular:
          rectangular(next.first, failed: content.counts.failedAutomations)
        case .systemMedium: medium(snapshot, next: next)
        default: small(snapshot, next: next.first)
        }
      }
      .widgetURL(route.url)
    } else if family == .accessoryInline {
      Text("Omnigent: open to connect")
    } else {
      NotConnectedView(compact: family != .systemSmall && family != .systemMedium)
    }
  }

  private func small(_ snapshot: WidgetSnapshot, next: WidgetAutomation?) -> some View {
    VStack(alignment: .leading, spacing: 4) {
      Label("Next up", systemImage: "clock.arrow.circlepath")
        .font(.caption.weight(.semibold))
        .foregroundStyle(.secondary)
      Spacer(minLength: 0)
      if let next, let runAt = next.nextRunAt {
        Text(next.name)
          .font(.headline)
          .lineLimit(2)
          .privacySensitive()
        Text(runAt, style: .relative)
          .font(.title3.weight(.semibold).monospacedDigit())
          .foregroundStyle(.blue)
        Text(runAt, style: .time)
          .font(.caption)
          .foregroundStyle(.secondary)
      } else {
        Text("Nothing scheduled")
          .font(.subheadline.weight(.semibold))
      }
      Spacer(minLength: 0)
      failedLine(snapshot.content.counts.failedAutomations)
    }
    .frame(maxWidth: .infinity, alignment: .leading)
  }

  private func medium(_ snapshot: WidgetSnapshot, next: [WidgetAutomation]) -> some View {
    VStack(alignment: .leading, spacing: 6) {
      HStack {
        Label("Automations", systemImage: "clock.arrow.circlepath")
          .font(.caption.weight(.semibold))
          .foregroundStyle(.secondary)
        Spacer()
        failedLine(snapshot.content.counts.failedAutomations)
      }
      if next.isEmpty {
        Spacer()
        Text("No runs scheduled in the next while.")
          .font(.subheadline)
          .foregroundStyle(.secondary)
        Spacer()
      } else {
        ForEach(next.prefix(3)) { automation in
          Link(
            destination: WidgetRoute.forAutomation(
              automation.id, pagesAvailable: snapshot.content.automationPages
            ).url
          ) {
            AutomationRow(automation: automation)
          }
        }
        Spacer(minLength: 0)
      }
      SnapshotFooter(snapshot: snapshot, date: entry.date)
    }
  }

  @ViewBuilder
  private func failedLine(_ failed: Int) -> some View {
    if failed > 0 {
      Label(
        failed == 1 ? "1 last run failed" : "\(failed) last runs failed",
        systemImage: "xmark.octagon.fill"
      )
      .font(.caption2.weight(.medium))
      .foregroundStyle(.red)
    }
  }

  private func rectangular(_ next: WidgetAutomation?, failed: Int) -> some View {
    VStack(alignment: .leading, spacing: 1) {
      Label("Next automation", systemImage: "clock.arrow.circlepath")
        .font(.caption2)
        .widgetAccentable()
      if let next, let runAt = next.nextRunAt {
        Text(next.name).font(.headline).lineLimit(1).privacySensitive()
        Text(runAt, style: .relative).font(.caption)
      } else {
        Text("Nothing scheduled").font(.headline)
      }
      if failed > 0 {
        Text("\(failed) failed").font(.caption2).foregroundStyle(.secondary)
      }
    }
    .frame(maxWidth: .infinity, alignment: .leading)
  }

  private func inline(_ next: WidgetAutomation?) -> some View {
    Group {
      if let next, let runAt = next.nextRunAt {
        Label {
          Text("\(next.name) \(runAt, style: .time)")
        } icon: {
          Image(systemName: "clock.arrow.circlepath")
        }
      } else {
        Label("No automation scheduled", systemImage: "clock")
      }
    }
  }
}

struct AutomationRow: View {
  let automation: WidgetAutomation

  var body: some View {
    HStack(spacing: 8) {
      Image(systemName: automation.lastRunFailed ? "xmark.octagon.fill" : "clock")
        .foregroundStyle(automation.lastRunFailed ? .red : .blue)
        .frame(width: 18)
      Text(automation.name)
        .font(.subheadline.weight(.medium))
        .lineLimit(1)
        .privacySensitive()
      Spacer(minLength: 4)
      if let runAt = automation.nextRunAt {
        VStack(alignment: .trailing, spacing: 0) {
          Text(runAt, style: .time).font(.caption.monospacedDigit())
          Text(runAt, style: .relative)
            .font(.caption2.monospacedDigit())
            .foregroundStyle(.secondary)
        }
        .multilineTextAlignment(.trailing)
        .frame(maxWidth: 80, alignment: .trailing)
      }
    }
  }
}
