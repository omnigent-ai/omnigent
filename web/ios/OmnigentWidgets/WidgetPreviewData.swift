import Foundation

extension WidgetSnapshot {
  /// Sample content for the widget gallery and placeholders. Never written to the shared file.
  static var preview: WidgetSnapshot {
    let now = Date()
    return WidgetSnapshot(
      server: WidgetServer(origin: "https://omnigent.example.com"),
      content: WidgetSnapshotContent(
        version: WidgetSnapshot.supportedVersion,
        generatedAt: now.addingTimeInterval(-120),
        counts: WidgetCounts(needsInput: 1, running: 2, unread: 1, failedAutomations: 1),
        sessions: [
          WidgetSession(
            id: "preview_review", title: "Review the billing migration", state: .needsInput,
            updatedAt: now.addingTimeInterval(-60), agentName: "Claude Code",
            blockedOn: "permission prompt",
            plan: WidgetPlan(
              name: "Migrate billing to v2", finished: 2, total: 5,
              steps: [
                WidgetPlanStep(name: "Read the current schema", state: .done),
                WidgetPlanStep(name: "Write the migration", state: .done),
                WidgetPlanStep(name: "Run it against staging", state: .needsInput),
                WidgetPlanStep(name: "Cross-review", state: .waiting),
                WidgetPlanStep(name: "Open the PR", state: .waiting),
              ])),
          WidgetSession(
            id: "preview_flaky", title: "Fix the flaky upload test", state: .running,
            updatedAt: now.addingTimeInterval(-300), agentName: "Codex", blockedOn: nil,
            plan: WidgetPlan(
              name: "Stabilize uploads", finished: 1, total: 3,
              steps: [
                WidgetPlanStep(name: "Reproduce", state: .done),
                WidgetPlanStep(name: "Patch the retry", state: .running),
                WidgetPlanStep(name: "Prove it on CI", state: .waiting),
              ])),
          WidgetSession(
            id: "preview_docs", title: "Draft the release notes", state: .running,
            updatedAt: now.addingTimeInterval(-900), agentName: nil, blockedOn: nil, plan: nil),
          WidgetSession(
            id: "preview_digest", title: "Morning digest", state: .unread,
            updatedAt: now.addingTimeInterval(-3600), agentName: nil, blockedOn: nil, plan: nil),
        ],
        automations: [
          WidgetAutomation(
            id: "preview_triage", name: "Triage new issues",
            nextRunAt: now.addingTimeInterval(2700),
            lastRunAt: now.addingTimeInterval(-3600), lastRunStatus: "succeeded",
            lastRunSessionId: nil, paused: false),
          WidgetAutomation(
            id: "preview_deps", name: "Dependency check", nextRunAt: now.addingTimeInterval(14400),
            lastRunAt: now.addingTimeInterval(-86400), lastRunStatus: "failed",
            lastRunSessionId: nil, paused: false),
          WidgetAutomation(
            id: "preview_weekly", name: "Weekly report", nextRunAt: now.addingTimeInterval(259200),
            lastRunAt: nil, lastRunStatus: nil, lastRunSessionId: nil, paused: false),
        ],
        automationPages: true))
  }
}
