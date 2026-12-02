import WidgetKit

struct SnapshotEntry: TimelineEntry {
  let date: Date
  /// Nil until the app has connected and handed the widgets a summary.
  let snapshot: WidgetSnapshot?
  var relevance: TimelineEntryRelevance?
}

/// The widgets can't fetch, so a timeline only re-renders the stored summary at the
/// moments it changes on its own: when an automation's run time passes (the next one
/// takes its place) and when the summary turns stale. The app reloads every timeline
/// whenever the web app sends a new summary.
enum SnapshotTimeline {
  static let maxEntries = 20
  /// Rereads the shared file now and then, in case the app wrote it while a reload was refused.
  static let rereadInterval: TimeInterval = 60 * 60

  static func entryDates(for snapshot: WidgetSnapshot?, now: Date) -> [Date] {
    var dates: Set<Date> = [now]
    if let snapshot {
      let horizon = now.addingTimeInterval(24 * 60 * 60)
      for automation in snapshot.content.automations where !automation.paused {
        // A second after the run time, so the entry shows the automation after it.
        if let next = automation.nextRunAt?.addingTimeInterval(1), next > now, next < horizon {
          dates.insert(next)
        }
      }
      let stale = snapshot.content.generatedAt.addingTimeInterval(WidgetSnapshot.staleInterval)
      if stale > now { dates.insert(stale) }
    }
    return Array(dates.sorted().prefix(maxEntries))
  }

  static func relevance(for snapshot: WidgetSnapshot?) -> TimelineEntryRelevance? {
    guard let counts = snapshot?.content.counts else { return nil }
    if counts.needsInput > 0 { return TimelineEntryRelevance(score: 100) }
    if counts.running > 0 { return TimelineEntryRelevance(score: 50) }
    return TimelineEntryRelevance(score: 10)
  }

  static func timeline(for snapshot: WidgetSnapshot?, now: Date) -> Timeline<SnapshotEntry> {
    let relevance = relevance(for: snapshot)
    let dates = entryDates(for: snapshot, now: now)
    let entries = dates.map { SnapshotEntry(date: $0, snapshot: snapshot, relevance: relevance) }
    let reread = max(dates.last ?? now, now.addingTimeInterval(rereadInterval))
    return Timeline(entries: entries, policy: .after(reread))
  }
}

struct SnapshotProvider: TimelineProvider {
  var store = WidgetSnapshotStore.shared

  func placeholder(in context: Context) -> SnapshotEntry {
    SnapshotEntry(date: Date(), snapshot: .preview)
  }

  func getSnapshot(in context: Context, completion: @escaping (SnapshotEntry) -> Void) {
    let snapshot = context.isPreview ? (store.load() ?? .preview) : store.load()
    completion(SnapshotEntry(date: Date(), snapshot: snapshot))
  }

  func getTimeline(in context: Context, completion: @escaping (Timeline<SnapshotEntry>) -> Void) {
    completion(SnapshotTimeline.timeline(for: store.load(), now: Date()))
  }
}
