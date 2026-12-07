import SwiftUI
import WidgetKit

/// The one number an agent user checks first: how many sessions wait on them.
struct NeedsYouWidget: Widget {
  static let kind = "ai.omnigent.ios.widget.needs-you"

  var body: some WidgetConfiguration {
    StaticConfiguration(kind: Self.kind, provider: SnapshotProvider()) { entry in
      NeedsYouView(entry: entry).omnigentWidgetBackground()
    }
    .configurationDisplayName("Needs You")
    .description("Sessions waiting for your answer or approval, and how many are working.")
    .supportedFamilies([.systemSmall, .accessoryCircular, .accessoryRectangular, .accessoryInline])
  }
}

struct NeedsYouView: View {
  @Environment(\.widgetFamily) private var family
  let entry: SnapshotEntry

  private var waiting: [WidgetSession] {
    entry.snapshot?.content.sessions.filter { $0.state == .needsInput } ?? []
  }

  /// One waiting session opens it; several open the inbox.
  private var destination: WidgetRoute {
    guard let snapshot = entry.snapshot else { return .inbox }
    if snapshot.content.counts.needsInput == 1, let only = waiting.first {
      return WidgetRoute.forSession(only.id)
    }
    return .inbox
  }

  var body: some View {
    Group {
      if let snapshot = entry.snapshot {
        switch family {
        case .accessoryCircular: circular(snapshot.content.counts)
        case .accessoryRectangular: rectangular(snapshot)
        case .accessoryInline: inline(snapshot.content.counts)
        default: small(snapshot)
        }
      } else if family == .accessoryInline {
        Text("Omnigent: open to connect")
      } else {
        NotConnectedView(compact: family != .systemSmall)
      }
    }
    .widgetURL(destination.url)
  }

  private func small(_ snapshot: WidgetSnapshot) -> some View {
    let counts = snapshot.content.counts
    return VStack(alignment: .leading, spacing: 6) {
      OmnigentMark()
      Spacer(minLength: 0)
      if counts.needsInput > 0 {
        Text("\(counts.needsInput)")
          .font(.system(size: 44, weight: .bold, design: .rounded).monospacedDigit())
          .foregroundStyle(.pink)
          .contentTransition(.numericText())
        Text(counts.needsInput == 1 ? "session needs you" : "sessions need you")
          .font(.caption.weight(.medium))
        if let first = waiting.first {
          Text(first.title)
            .font(.caption2)
            .foregroundStyle(.secondary)
            .lineLimit(2)
            .privacySensitive()
        }
      } else {
        Image(systemName: "checkmark.seal.fill")
          .font(.title)
          .foregroundStyle(.green)
        Text("Nothing needs you")
          .font(.subheadline.weight(.semibold))
      }
      Spacer(minLength: 0)
      HStack {
        CountChip(count: counts.running, symbol: "circle.dotted.circle", color: .blue)
        CountChip(count: counts.unread, symbol: "circle.fill", color: .indigo)
      }
    }
    .frame(maxWidth: .infinity, alignment: .leading)
  }

  private func circular(_ counts: WidgetCounts) -> some View {
    ZStack {
      AccessoryWidgetBackground()
      VStack(spacing: 0) {
        Image(systemName: counts.needsInput > 0 ? "exclamationmark.bubble.fill" : "checkmark")
          .font(.caption)
        Text("\(counts.needsInput)")
          .font(.title3.weight(.bold).monospacedDigit())
      }
    }
    .widgetAccentable()
  }

  private func rectangular(_ snapshot: WidgetSnapshot) -> some View {
    let counts = snapshot.content.counts
    return VStack(alignment: .leading, spacing: 1) {
      Text(counts.needsInput > 0 ? "\(counts.needsInput) need you" : "Nothing needs you")
        .font(.headline)
        .widgetAccentable()
      if let first = waiting.first {
        Text(first.title).lineLimit(1).privacySensitive()
      }
      Text("\(counts.running) working · \(counts.unread) new")
        .foregroundStyle(.secondary)
    }
    .font(.caption)
    .frame(maxWidth: .infinity, alignment: .leading)
  }

  private func inline(_ counts: WidgetCounts) -> some View {
    Label(
      counts.needsInput > 0
        ? "\(counts.needsInput) need you · \(counts.running) working"
        : "\(counts.running) working",
      systemImage: counts.needsInput > 0 ? "exclamationmark.bubble" : "sparkles")
  }
}
