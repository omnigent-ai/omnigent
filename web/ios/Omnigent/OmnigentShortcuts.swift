import AppIntents

/// Siri, Spotlight and Action Button entries for the pages the widgets also open.
struct OmnigentShortcuts: AppShortcutsProvider {
  static var appShortcuts: [AppShortcut] {
    AppShortcut(
      intent: OpenOmnigentIntent(destination: .newSession),
      phrases: ["Start a new \(.applicationName) session", "New \(.applicationName) session"],
      shortTitle: "New Session",
      systemImageName: "plus.bubble"
    )
    AppShortcut(
      intent: OpenOmnigentIntent(destination: .inbox),
      phrases: ["Open my \(.applicationName) inbox", "What needs me in \(.applicationName)"],
      shortTitle: "Inbox",
      systemImageName: "tray"
    )
    AppShortcut(
      intent: OpenOmnigentIntent(destination: .automations),
      phrases: ["Show my \(.applicationName) automations"],
      shortTitle: "Automations",
      systemImageName: "clock.arrow.circlepath"
    )
  }
}
