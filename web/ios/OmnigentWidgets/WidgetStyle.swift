import SwiftUI
import WidgetKit

extension WidgetSessionState {
  var color: Color {
    switch self {
    case .needsInput: return .pink
    case .running: return .blue
    case .failed: return .red
    case .unread: return .indigo
    case .idle: return .secondary
    }
  }

  var symbol: String {
    switch self {
    case .needsInput: return "exclamationmark.bubble.fill"
    case .running: return "circle.dotted.circle"
    case .failed: return "xmark.octagon.fill"
    case .unread: return "circle.fill"
    case .idle: return "moon.zzz"
    }
  }

  /// The web app's own wording, e.g. "Waiting for you" in the Tasks tab.
  var label: String {
    switch self {
    case .needsInput: return "Waiting for you"
    case .running: return "Working"
    case .failed: return "Failed"
    case .unread: return "New reply"
    case .idle: return "Idle"
    }
  }
}

extension WidgetStepState {
  var color: Color {
    switch self {
    case .needsInput: return .pink
    case .running: return .blue
    case .failed: return .red
    case .done: return .green
    case .stopped: return .orange
    case .ready, .waiting: return .secondary
    }
  }

  var symbol: String {
    switch self {
    case .needsInput: return "exclamationmark.circle.fill"
    case .running: return "circle.dotted.circle"
    case .failed: return "xmark.circle.fill"
    case .done: return "checkmark.circle.fill"
    case .stopped: return "pause.circle"
    case .ready: return "circle.dashed"
    case .waiting: return "circle"
    }
  }

  var label: String {
    switch self {
    case .needsInput: return "Waiting for you"
    case .running: return "Running"
    case .failed: return "Failed"
    case .done: return "Done"
    case .stopped: return "Stopped"
    case .ready: return "Ready"
    case .waiting: return "Waiting"
    }
  }
}

extension WidgetAutomation {
  var lastRunFailed: Bool { lastRunStatus == "failed" }
}

extension View {
  /// Every widget adopts the container background, or the system shows a placeholder.
  func omnigentWidgetBackground() -> some View {
    containerBackground(.fill.tertiary, for: .widget)
  }
}

/// The brand mark the widgets lead with.
struct OmnigentMark: View {
  var body: some View {
    Label("Omnigent", systemImage: "sparkles")
      .font(.caption.weight(.semibold))
      .foregroundStyle(.secondary)
      .labelStyle(.titleAndIcon)
  }
}

/// "Updated 4 min ago · host", or a warning once the summary is stale.
struct SnapshotFooter: View {
  let snapshot: WidgetSnapshot
  let date: Date

  var body: some View {
    HStack(spacing: 4) {
      if snapshot.isStale(at: date) {
        Image(systemName: "exclamationmark.arrow.circlepath")
        Text("Open Omnigent to refresh")
      } else {
        Text("Updated \(snapshot.content.generatedAt, style: .relative) ago")
      }
      Spacer(minLength: 4)
      Text(snapshot.server.label).lineLimit(1).truncationMode(.middle)
    }
    .font(.caption2)
    .foregroundStyle(.secondary)
  }
}

/// What a widget shows before the app has connected to a server.
struct NotConnectedView: View {
  var compact = false

  var body: some View {
    VStack(alignment: .leading, spacing: 4) {
      if !compact { OmnigentMark() }
      Text("Open Omnigent to connect")
        .font(compact ? .caption : .subheadline.weight(.medium))
      if !compact {
        Text("Your sessions, tasks and automations show here.")
          .font(.caption)
          .foregroundStyle(.secondary)
      }
    }
    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .leading)
  }
}

/// A small count with an icon, e.g. "2 running".
struct CountChip: View {
  let count: Int
  let symbol: String
  let color: Color

  var body: some View {
    Label("\(count)", systemImage: symbol)
      .font(.caption.weight(.semibold).monospacedDigit())
      .foregroundStyle(count > 0 ? color : .secondary)
  }
}
