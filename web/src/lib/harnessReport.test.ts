import { beforeEach, describe, expect, it, vi } from "vitest";
import type { HarnessReportRow } from "@/lib/harnessReport";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));

import { authenticatedFetch } from "@/lib/identity";
import {
  fetchHarnessReport,
  formatCheckedTime,
  harnessVersionStatus,
  latestCheckTime,
  reportIdForHarness,
  updateHarnessOnHost,
} from "@/lib/harnessReport";

const CHECKED_AT = "2026-12-16T22:47:03+00:00";

function row(overrides: Partial<HarnessReportRow> = {}): HarnessReportRow {
  return {
    harness: "codex",
    display: "Codex",
    installed_version: "2.1.349",
    minimum_version: "2.1.161",
    latest_version: null,
    latest_source: "npm",
    latest_error: null,
    latest_checked_at: null,
    status: "ok",
    can_update: false,
    ...overrides,
  };
}

describe("harnessVersionStatus, one case per footer state", () => {
  it("not checked, meets minimum: Supported, with the minimum and the unchecked state in the tooltip", () => {
    expect(harnessVersionStatus(row())).toEqual({
      state: "not-checked",
      installed: "Installed 2.1.349",
      tooltip: "Installed 2.1.349 · minimum 2.1.161 · not checked for newer versions",
      right: { text: "Supported", tone: "muted-success", icon: "check", pill: false },
    });
  });

  it("below minimum at any time: a warning pill with the minimum, and the latest in the tooltip when known", () => {
    expect(
      harnessVersionStatus(
        row({ installed_version: "0.120.0", minimum_version: "0.137.0", status: "too-old" }),
      ),
    ).toEqual({
      state: "below-minimum",
      installed: "Installed 0.120.0",
      tooltip: "Installed 0.120.0 · minimum 0.137.0",
      right: { text: "Needs 0.137.0+", tone: "warning", icon: "warning", pill: true },
    });
    const withLatest = harnessVersionStatus(
      row({
        installed_version: "0.120.0",
        minimum_version: "0.137.0",
        status: "too-old",
        latest_version: "0.140.0",
        latest_checked_at: CHECKED_AT,
      }),
    );
    expect(withLatest?.tooltip).toBe("Installed 0.120.0 · minimum 0.137.0 · latest 0.140.0");
  });

  it("checked and current: Latest in success tone, with the latest version and the check time", () => {
    const status = harnessVersionStatus(
      row({ latest_version: "2.1.349", latest_checked_at: CHECKED_AT }),
    );
    expect(status?.state).toBe("current");
    expect(status?.right).toEqual({ text: "Latest", tone: "success", icon: "check", pill: false });
    expect(status?.tooltip).toMatch(
      /^Installed 2\.1\.349 · latest 2\.1\.349 · checked \d{2}:\d{2}$/,
    );
  });

  it("checked and a newer version exists: an info pill naming it, in the tooltip too", () => {
    const status = harnessVersionStatus(
      row({
        status: "update-available",
        latest_version: "2.1.400",
        latest_checked_at: CHECKED_AT,
      }),
    );
    expect(status?.state).toBe("newer");
    expect(status?.right).toEqual({
      text: "2.1.400 available",
      tone: "info",
      icon: null,
      pill: true,
    });
    expect(status?.tooltip).toMatch(
      /^Installed 2\.1\.349 · latest 2\.1\.400 · checked \d{2}:\d{2}$/,
    );
  });

  it("check failed for this harness: a muted Couldn't check, and registry unreachable in the tooltip", () => {
    expect(
      harnessVersionStatus(row({ latest_error: "URLError", latest_checked_at: CHECKED_AT })),
    ).toEqual({
      state: "check-failed",
      installed: "Installed 2.1.349",
      tooltip: "Installed 2.1.349 · minimum 2.1.161 · registry unreachable",
      right: { text: "Couldn't check", tone: "muted", icon: null, pill: false },
    });
  });

  it("keeps the below-minimum state even when the check for this harness failed", () => {
    expect(
      harnessVersionStatus(
        row({
          status: "too-old",
          installed_version: "0.120.0",
          minimum_version: "0.137.0",
          latest_error: "URLError",
          latest_checked_at: CHECKED_AT,
        }),
      )?.state,
    ).toBe("below-minimum");
  });

  it("has no footer for a harness that is not installed", () => {
    expect(harnessVersionStatus(row({ status: "missing", installed_version: null }))).toBeNull();
  });

  it("reads a row from an older host, which omits the check time, as not checked", () => {
    const { latest_checked_at: _omitted, ...olderHostRow } = row({
      status: "update-available",
      latest_version: "2.1.400",
    });
    expect(harnessVersionStatus(olderHostRow as HarnessReportRow)?.state).toBe("not-checked");
  });

  it("names a too-old harness that has no minimum without inventing one", () => {
    const status = harnessVersionStatus(row({ status: "too-old", minimum_version: null }));
    expect(status?.right.text).toBe("Needs update");
    expect(status?.tooltip).toBe("Installed 2.1.349");
  });
});

describe("latestCheckTime", () => {
  it("is null when no row has a check time", () => {
    expect(latestCheckTime([row(), row({ harness: "claude" })])).toBeNull();
  });

  it("returns the newest check time across rows, cached or fresh", () => {
    expect(
      latestCheckTime([
        row({ latest_checked_at: "2026-12-16T20:00:00+00:00" }),
        row({ latest_checked_at: "2026-12-16T22:47:03+00:00" }),
        row({ latest_checked_at: "not a time" }),
      ]),
    ).toBe(Date.parse("2026-12-16T22:47:03+00:00"));
  });
});

describe("reportIdForHarness", () => {
  it("maps a terminal wrapper slug to the install id the report uses", () => {
    expect(reportIdForHarness("claude-native")).toBe("claude");
    expect(reportIdForHarness("codex-native")).toBe("codex");
  });

  it("leaves an id without the wrapper suffix unchanged", () => {
    expect(reportIdForHarness("opencode")).toBe("opencode");
    expect(reportIdForHarness("kimi")).toBe("kimi");
  });
});

describe("formatCheckedTime", () => {
  it("formats a check time as a 24-hour HH:MM clock", () => {
    expect(formatCheckedTime(new Date(2026, 0, 1, 9, 5).getTime())).toMatch(/^09:05$/);
    expect(formatCheckedTime(new Date(2026, 0, 1, 21, 40).getTime())).toMatch(/^21:40$/);
  });
});

describe("fetchHarnessReport", () => {
  beforeEach(() => {
    vi.mocked(authenticatedFetch).mockReset();
  });

  it("reads local versions only unless the latest check is requested", async () => {
    vi.mocked(authenticatedFetch).mockImplementation(
      async () =>
        new Response(
          JSON.stringify({ object: "harness_report", host_id: "host-1", harnesses: [] }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
    );
    await fetchHarnessReport("host-1", false);
    await fetchHarnessReport("host-1", true);
    const urls = vi.mocked(authenticatedFetch).mock.calls.map(([url]) => url);
    expect(urls).toEqual([
      "/v1/hosts/host-1/harnesses/report",
      "/v1/hosts/host-1/harnesses/report?check_latest=true",
    ]);
  });

  it("resolves to null for a host that predates the report", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      new Response(JSON.stringify({ code: "harness_report_unsupported", detail: "update" }), {
        status: 409,
        headers: { "Content-Type": "application/json" },
      }),
    );
    await expect(fetchHarnessReport("host-1", false)).resolves.toBeNull();
  });
});

describe("updateHarnessOnHost", () => {
  beforeEach(() => {
    vi.mocked(authenticatedFetch).mockReset();
  });

  it("maps a 409 sessions_running reply to a busy outcome", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      new Response(JSON.stringify({ code: "sessions_running", running_sessions: 2 }), {
        status: 409,
        headers: { "Content-Type": "application/json" },
      }),
    );
    await expect(updateHarnessOnHost("host-1", "claude", false)).resolves.toEqual({
      kind: "busy",
      runningSessions: 2,
    });
  });

  it("posts the force flag and maps a successful update", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      new Response(
        JSON.stringify({ status: "ok", version_before: "2.1.160", version_after: "2.1.170" }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );
    await expect(updateHarnessOnHost("host-1", "claude", true)).resolves.toEqual({
      kind: "updated",
      status: "ok",
      versionBefore: "2.1.160",
      versionAfter: "2.1.170",
    });
    const [url, init] = vi.mocked(authenticatedFetch).mock.calls[0] ?? [];
    expect(url).toBe("/v1/hosts/host-1/harnesses/claude/update");
    expect(JSON.parse(String((init as RequestInit).body))).toEqual({ force: true });
  });
});
