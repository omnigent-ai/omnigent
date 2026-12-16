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
  /** ISO time of the registry check behind `latest_version`; missing on older hosts. */
  latest_checked_at?: string | null;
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

/** The footer state of one installed harness; `missing` harnesses have no footer. */
export type HarnessVersionState =
  "not-checked" | "below-minimum" | "current" | "newer" | "check-failed";

/** The right-hand status of a footer. `pill` gives the attention treatment. */
export interface HarnessVersionRight {
  text: string;
  tone: "muted-success" | "success" | "warning" | "info" | "muted";
  icon: "check" | "warning" | null;
  pill: boolean;
}

/** The footer of an installed harness: the left text and its tooltip, and the right status. */
export interface HarnessVersionStatus {
  state: HarnessVersionState;
  installed: string;
  tooltip: string;
  right: HarnessVersionRight;
}

/**
 * The footer status for one installed harness. A check time is what marks a row
 * as checked; a row without one (including rows from hosts that predate the field)
 * reads as not checked. Returns null for a harness that is not installed.
 */
export function harnessVersionStatus(row: HarnessReportRow): HarnessVersionStatus | null {
  if (row.status === "missing") return null;
  const installed =
    row.installed_version !== null
      ? `Installed ${row.installed_version}`
      : "Installed version unknown";
  const minimumPart = row.minimum_version !== null ? ` · minimum ${row.minimum_version}` : "";
  if (row.status === "too-old") {
    const latestPart = row.latest_version !== null ? ` · latest ${row.latest_version}` : "";
    return {
      state: "below-minimum",
      installed,
      tooltip: `${installed}${minimumPart}${latestPart}`,
      right: {
        text: row.minimum_version !== null ? `Needs ${row.minimum_version}+` : "Needs update",
        tone: "warning",
        icon: "warning",
        pill: true,
      },
    };
  }
  const checkedAt = row.latest_checked_at ?? null;
  if (row.latest_error !== null && checkedAt !== null) {
    return {
      state: "check-failed",
      installed,
      tooltip: `${installed}${minimumPart} · registry unreachable`,
      right: { text: "Couldn't check", tone: "muted", icon: null, pill: false },
    };
  }
  if (checkedAt === null || row.latest_version === null) {
    return {
      state: "not-checked",
      installed,
      tooltip: `${installed}${minimumPart} · not checked for newer versions`,
      right: { text: "Supported", tone: "muted-success", icon: "check", pill: false },
    };
  }
  const checked = `latest ${row.latest_version} · checked ${formatCheckedTime(Date.parse(checkedAt))}`;
  if (row.status === "update-available") {
    return {
      state: "newer",
      installed,
      tooltip: `${installed} · ${checked}`,
      right: { text: `${row.latest_version} available`, tone: "info", icon: null, pill: true },
    };
  }
  return {
    state: "current",
    installed,
    tooltip: `${installed} · ${checked}`,
    right: { text: "Latest", tone: "success", icon: "check", pill: false },
  };
}

/** The newest check time across rows, in epoch milliseconds, or null when none ran. */
export function latestCheckTime(rows: HarnessReportRow[]): number | null {
  let newest: number | null = null;
  for (const row of rows) {
    const time = Date.parse(row.latest_checked_at ?? "");
    if (Number.isNaN(time)) continue;
    newest = newest === null ? time : Math.max(newest, time);
  }
  return newest;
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
