// In-frame error reports: the host checks each report against the enumerated values, throttles
// it, and sends what passes to the server. Nothing else from a frame is forwarded.

import {
  SPACE_FRAME_ERROR_DETAILS,
  SPACE_REPORT_MESSAGE_TYPE,
  type SpaceFrameErrorCategory,
} from "../sdk/spaceProtocol";

/** A report whose category and detail are both enumerated values. */
export interface SpaceFrameErrorReport {
  category: SpaceFrameErrorCategory;
  detail?: string;
}

/** One report per category and detail in this window, per frame mount. */
export const FRAME_ERROR_THROTTLE_MS = 60_000;
/** Reports a frame mount may send in all. */
export const FRAME_ERROR_MAX_PER_MOUNT = 20;

/** The report when `category` and `detail` are enumerated values that fit together, else null. */
export function validFrameError(category: unknown, detail: unknown): SpaceFrameErrorReport | null {
  if (typeof category !== "string" || !Object.hasOwn(SPACE_FRAME_ERROR_DETAILS, category)) {
    return null;
  }
  const details: readonly string[] = SPACE_FRAME_ERROR_DETAILS[category as SpaceFrameErrorCategory];
  if (details.length === 0) {
    return detail === undefined ? { category: category as SpaceFrameErrorCategory } : null;
  }
  if (typeof detail !== "string" || !details.includes(detail)) return null;
  return { category: category as SpaceFrameErrorCategory, detail };
}

/** Whether `data` is a report from this mount's frame: its type, frame ID and nonce. */
export function isFrameErrorReportFor(
  data: unknown,
  mount: { frameId: string; nonce: string },
): data is { category: unknown; detail?: unknown } {
  return (
    typeof data === "object" &&
    data !== null &&
    "type" in data &&
    data.type === SPACE_REPORT_MESSAGE_TYPE &&
    "frameId" in data &&
    data.frameId === mount.frameId &&
    "nonce" in data &&
    data.nonce === mount.nonce
  );
}

/** One frame mount's reporter. */
export type FrameErrorReporter = ReturnType<typeof createFrameErrorReporter>;

/** Validates and throttles reports for one frame mount. */
export function createFrameErrorReporter({
  send,
  // Read at each call, so a clock stubbed after the reporter is made still applies.
  now = () => Date.now(),
}: {
  send: (report: SpaceFrameErrorReport) => void;
  now?: () => number;
}) {
  const lastSentAt = new Map<string, number>();
  let sent = 0;
  return {
    /** Sends the report when it is valid and not throttled; returns whether it was sent. */
    report(category: unknown, detail?: unknown): boolean {
      const valid = validFrameError(category, detail);
      if (valid === null || sent >= FRAME_ERROR_MAX_PER_MOUNT) return false;
      const key = `${valid.category}:${valid.detail ?? ""}`;
      const at = now();
      const previous = lastSentAt.get(key);
      if (previous !== undefined && at - previous < FRAME_ERROR_THROTTLE_MS) return false;
      lastSentAt.set(key, at);
      sent += 1;
      send(valid);
      return true;
    },
  };
}
