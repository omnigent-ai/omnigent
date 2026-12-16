import { authenticatedFetch } from "@/lib/identity";
import { apiErrorFromResponse } from "@/lib/sessionsApi";

/** Status of one harness row, as the host reports it. */
export type HarnessReportStatus = "ok" | "update-available" | "too-old" | "missing" | "unknown";

/** One harness row from `GET /v1/hosts/{id}/harnesses/report`. */
export interface HarnessReportRow {
  /** Identifier the update route accepts; never shown to the user. */
  harness: string;
  display: string;
  installed_version: string | null;
  minimum_version: string | null;
  latest_version: string | null;
  latest_source: string | null;
  latest_error: string | null;
  status: HarnessReportStatus;
  can_update: boolean;
}

export interface HarnessReport {
  object: "harness_report";
  host_id: string;
  harnesses: HarnessReportRow[];
}

/** Result of an update request: either it ran, or the host refused for live sessions. */
export type UpdateHarnessOutcome =
  | {
      kind: "updated";
      status: "ok" | "noop";
      versionBefore: string | null;
      versionAfter: string | null;
    }
  | { kind: "busy"; runningSessions: number | null };

/** Everything one harness row on the settings list needs for its version line. */
export interface HarnessVersionView {
  row: HarnessReportRow;
  /** True while this row's update request is in flight. */
  updating: boolean;
  /** Set when the host refused the update because sessions are running. */
  busy: { runningSessions: number | null } | null;
  /** Plain-words reason the last update of this row failed, or null. */
  failure: string | null;
  onUpdate: () => void;
  onUpdateAnyway: () => void;
}

/**
 * Report id for a settings harness slug. Terminal wrappers such as
 * `claude-native` share the install id the report uses (`claude`).
 */
export function reportIdForHarness(harness: string): string {
  return harness.replace(/-native$/, "");
}

/**
 * The badge a row shows when it needs attention: below its minimum, or an update
 * a check found. Returns null otherwise, so "up to date" is never claimed.
 */
export function harnessVersionBadge(row: HarnessReportRow): string | null {
  if (row.status === "too-old") {
    return `Below minimum (needs ${row.minimum_version ?? "a newer version"})`;
  }
  if (row.status === "update-available") {
    return `Update available ${row.latest_version ?? ""}`.trim();
  }
  return null;
}

/** Clock time of a check in 24-hour HH:MM, e.g. `"14:05"`. */
export function formatCheckedTime(epochMs: number): string {
  return new Date(epochMs).toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}

/**
 * Load the version report for one host. Latest versions are fetched only when
 * `checkLatest` is set. Resolves to `null` when the host predates the report,
 * so the caller can hide the feature rather than show an error.
 */
export async function fetchHarnessReport(
  hostId: string,
  checkLatest: boolean,
): Promise<HarnessReport | null> {
  const query = checkLatest ? "?check_latest=true" : "";
  const res = await authenticatedFetch(
    `/v1/hosts/${encodeURIComponent(hostId)}/harnesses/report${query}`,
  );
  if (res.status === 409) {
    const body = (await res.json().catch(() => null)) as { code?: string } | null;
    if (body?.code === "harness_report_unsupported") return null;
  }
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as HarnessReport;
}

/**
 * Update one harness on a host. A 409 `sessions_running` is returned as a
 * `busy` outcome so the caller can offer "Update anyway" instead of an error.
 */
export async function updateHarnessOnHost(
  hostId: string,
  harness: string,
  force: boolean,
): Promise<UpdateHarnessOutcome> {
  const res = await authenticatedFetch(
    `/v1/hosts/${encodeURIComponent(hostId)}/harnesses/${encodeURIComponent(harness)}/update`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force }),
      // An update runs an installer, so a 429 is surfaced and the user retries it.
      retryRateLimited: false,
    },
  );
  if (res.status === 409) {
    const body = (await res.json().catch(() => null)) as {
      code?: string;
      running_sessions?: number | null;
    } | null;
    if (body?.code === "sessions_running") {
      return { kind: "busy", runningSessions: body.running_sessions ?? null };
    }
  }
  if (!res.ok) throw await apiErrorFromResponse(res);
  const body = (await res.json()) as {
    status: "ok" | "noop";
    version_before: string | null;
    version_after: string | null;
  };
  return {
    kind: "updated",
    status: body.status,
    versionBefore: body.version_before,
    versionAfter: body.version_after,
  };
}
