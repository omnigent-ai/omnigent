import AppIntents
import SwiftUI
import WidgetKit

/// Control Center, Lock Screen and Action Button control that starts a new session.
struct NewSessionControl: ControlWidget {
  static let kind = "ai.omnigent.ios.control.new-session"

  var body: some ControlWidgetConfiguration {
    StaticControlConfiguration(kind: Self.kind) {
      ControlWidgetButton(action: OpenOmnigentIntent(destination: .newSession)) {
        Label("New Session", systemImage: "plus.bubble")
      }
    }
    .displayName("New Omnigent Session")
    .description("Start a new session in Omnigent.")
  }
}

/// Control that opens the inbox, where sessions waiting for you are.
struct InboxControl: ControlWidget {
  static let kind = "ai.omnigent.ios.control.inbox"

  var body: some ControlWidgetConfiguration {
    StaticControlConfiguration(kind: Self.kind) {
      ControlWidgetButton(action: OpenOmnigentIntent(destination: .inbox)) {
        Label("Omnigent Inbox", systemImage: "tray")
      }
    }
    .displayName("Omnigent Inbox")
    .description("See the sessions waiting for you.")
  }
}
