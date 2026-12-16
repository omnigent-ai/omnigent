import { beforeEach, describe, expect, it, vi } from "vitest";
import type { HarnessReportRow } from "@/lib/harnessReport";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));

import { authenticatedFetch } from "@/lib/identity";
import {
  fetchHarnessReport,
  harnessReportInstalledLabel,
  harnessReportLatestLabel,
  harnessReportStatusLabel,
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

describe("harness report labels", () => {
  it("uses sentence-case status copy", () => {
    expect(harnessReportStatusLabel("update-available")).toBe("Update available");
    expect(harnessReportStatusLabel("too-old")).toBe("Too old to run");
    expect(harnessReportStatusLabel("missing")).toBe("Not installed");
  });

  it("shows a dash for a missing installed version", () => {
    expect(harnessReportInstalledLabel(row({ installed_version: null }))).toBe("—");
  });

  it("explains an unavailable latest lookup instead of blanking it", () => {
    expect(harnessReportLatestLabel(row({ latest_error: "URLError" }))).toBe("Unavailable offline");
    expect(harnessReportLatestLabel(row({ latest_version: "2.1.170" }))).toBe("2.1.170");
    expect(harnessReportLatestLabel(row())).toBe("—");
  });

  it("marks a latest version that was not requested as not checked", () => {
    expect(harnessReportLatestLabel(row({ latest_source: "npm" }))).toBe("Not checked");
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
