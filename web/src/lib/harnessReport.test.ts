import { beforeEach, describe, expect, it, vi } from "vitest";
import type { HarnessReportRow } from "@/lib/harnessReport";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));

import { authenticatedFetch } from "@/lib/identity";
import {
  fetchHarnessReport,
  formatCheckedTime,
  harnessVersionBadge,
  reportIdForHarness,
  updateHarnessOnHost,
} from "@/lib/harnessReport";

function row(overrides: Partial<HarnessReportRow> = {}): HarnessReportRow {
  return {
    harness: "claude",
    display: "Claude",
    installed_version: "2.1.160",
    minimum_version: "2.1.161",
    latest_version: null,
    latest_source: null,
    latest_error: null,
    status: "too-old",
    can_update: true,
    ...overrides,
  };
}

describe("harnessVersionBadge", () => {
  it("names the minimum a too-old harness needs", () => {
    expect(harnessVersionBadge(row())).toBe("Below minimum (needs 2.1.161)");
  });

  it("names the version an update-available harness can move to", () => {
    expect(
      harnessVersionBadge(
        row({ status: "update-available", minimum_version: null, latest_version: "0.170.0" }),
      ),
    ).toBe("Update available 0.170.0");
  });

  it("never claims up to date, and shows nothing for an unchecked or missing harness", () => {
    expect(harnessVersionBadge(row({ status: "ok", minimum_version: null }))).toBeNull();
    expect(harnessVersionBadge(row({ status: "missing", installed_version: null }))).toBeNull();
    expect(harnessVersionBadge(row({ status: "unknown", minimum_version: null }))).toBeNull();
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
