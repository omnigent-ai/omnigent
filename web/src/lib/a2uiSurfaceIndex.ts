// Per-session index of A2UI surface mutations, keyed by instance and
// revision. Pure TypeScript with no `@a2ui/*` imports, so chat modules can
// hold it without pulling the lazily loaded renderer into the main bundle.

import type { A2uiProducer, A2uiSurfaceMutationItem } from "./conversationItems";

export interface A2uiSurfaceRecord {
  producer: A2uiProducer;
  interactive: boolean;
  /** Every revision seen, whether or not it is contiguous yet. */
  revisions: Map<number, A2uiSurfaceMutationItem>;
  /** Highest revision reachable from 1 without a gap; 0 before revision 1. */
  appliedThrough: number;
  closed: boolean;
}

export class A2uiSurfaceIndex {
  private readonly records = new Map<string, A2uiSurfaceRecord>();

  /** Adds one mutation item; a revision already known is ignored. */
  add(item: A2uiSurfaceMutationItem): void {
    let record = this.records.get(item.instance_id);
    if (!record) {
      record = {
        producer: item.producer,
        interactive: item.interactive,
        revisions: new Map(),
        appliedThrough: 0,
        closed: false,
      };
      this.records.set(item.instance_id, record);
    }
    if (record.revisions.has(item.revision)) return;
    record.revisions.set(item.revision, item);
    if (item.closed) record.closed = true;
    while (record.revisions.has(record.appliedThrough + 1)) record.appliedThrough += 1;
  }

  record(instanceId: string): A2uiSurfaceRecord | undefined {
    return this.records.get(instanceId);
  }

  /** Each revision's messages to apply after `fromRevision`, in order, stopping at the first gap. */
  pendingBatches(
    instanceId: string,
    fromRevision: number,
  ): { batches: unknown[][]; through: number } {
    const record = this.records.get(instanceId);
    if (!record || record.appliedThrough <= fromRevision) {
      return { batches: [], through: fromRevision };
    }
    const batches: unknown[][] = [];
    // Every revision through appliedThrough is held: it's contiguous by definition.
    for (let revision = fromRevision + 1; revision <= record.appliedThrough; revision += 1) {
      batches.push(record.revisions.get(revision)!.messages);
    }
    return { batches, through: record.appliedThrough };
  }

  /**
   * Lowest missing revision, or null when the revisions are contiguous from 1 through the
   * highest one held or `latest`, a newer revision known elsewhere such as the snapshot.
   */
  missingBefore(instanceId: string, latest = 0): number | null {
    const record = this.records.get(instanceId);
    if (!record) return null;
    const highest = Math.max(latest, ...record.revisions.keys());
    return record.appliedThrough < highest ? record.appliedThrough + 1 : null;
  }
}
