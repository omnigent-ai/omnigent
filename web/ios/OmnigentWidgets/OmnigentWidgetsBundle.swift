import SwiftUI
import WidgetKit

@main
struct OmnigentWidgetsBundle: WidgetBundle {
  var body: some Widget {
    NeedsYouWidget()
    AgentsWidget()
    TaskPlanWidget()
    AutomationsWidget()
    QuickActionsWidget()
    NewSessionControl()
    InboxControl()
  }
}
