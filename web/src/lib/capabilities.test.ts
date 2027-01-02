// Unit tests for `capabilities.ts` — the `/v1/info` probe's defensive parse
// and the sandbox-provider option helpers.
//
// `capabilities.ts` caches the probe result at module scope, so each test calls
// `vi.resetModules()` and re-imports to start from a clean slate.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
// resolveServerInfo is imported dynamically inside each probe (below) so every
// test starts from a fresh module cache; only the pure helpers are static.
import {
  pickerCuration,
  sandboxOptionLabel,
  sandboxProviderOptions,
  UNRESTRICTED_PICKER,
} from "./capabilities";
import type { ServerInfo } from "./capabilities";

/** A ServerInfo with only the sandbox fields a test cares about set. */
function info(overrides: Partial<ServerInfo>): ServerInfo {
  return {
    accounts_enabled: false,
    single_user: true,
    login_url: null,
    needs_setup: false,
    databricks_features: false,
    managed_sandboxes_enabled: true,
    sandbox_provider: null,
    sandbox_providers: [],
    enabled_connections: [],
    sharing_mode: "on",
    public_sharing_enabled: true,
    comment_sharing_enabled: false,
    server_version: null,
    smart_routing_enabled: false,
    smart_routing_sources: { external: false, oss: false },
    features: {},
    harness_install_enabled: false,
    installable_harnesses: [],
    dictation_available: false,
    ...overrides,
  };
}

function mockJsonResponse(body: unknown, init?: { ok?: boolean }): Response {
  return {
    ok: init?.ok ?? true,
    status: 200,
    statusText: "OK",
    json: async () => body,
  } as unknown as Response;
}

const fetchMock = vi.fn();

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  vi.resetModules();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

/** Probe once against *body* and hand back the parsed `ServerInfo`. */
async function probe(body: unknown) {
  fetchMock.mockResolvedValueOnce(mockJsonResponse(body));
  const { resolveServerInfo } = await import("./capabilities");
  return resolveServerInfo();
}

it.each([
  [{ memory: true }, true],
  [{ memory: false }, false],
  [{ memory: "true" }, false],
  [{}, false],
])("parses the memory capability fail closed for %j", async (body, expected) => {
  expect((await probe(body)).memory).toBe(expected);
});

it.each([
  [{ memory_search: true }, true],
  [{ memory_search: false }, false],
  [{ memory_search: "true" }, false],
  [{}, false],
])("parses the memory search capability fail closed for %j", async (body, expected) => {
  expect((await probe(body)).memory_search).toBe(expected);
});

describe("sandboxProviderOptions", () => {
  it("yields one entry per configured provider, in order", () => {
    // The order the operator configured is the order the user sees.
    expect(
      sandboxProviderOptions(
        info({ sandbox_provider: "modal", sandbox_providers: ["modal", "e2b", "daytona"] }),
      ),
    ).toEqual(["modal", "e2b", "daytona"]);
  });

  it("falls back to the single provider when the list is empty", () => {
    // An older server reports only the scalar, and must still offer a row.
    expect(
      sandboxProviderOptions(info({ sandbox_provider: "modal", sandbox_providers: [] })),
    ).toEqual(["modal"]);
  });

  it("yields one unnamed row when the server names no provider", () => {
    // An embedding deployment may enable sandboxes without naming one.
    const options = sandboxProviderOptions(info({}));
    expect(options).toEqual([null]);
    expect(sandboxOptionLabel(options[0])).toBe("New Sandbox");
  });
});

describe("sandboxOptionLabel", () => {
  it("uses the friendly agent-sandbox provider name", () => {
    expect(sandboxOptionLabel("agent_sandbox")).toBe("Agent Sandbox");
  });

  it("humanizes underscores in unknown provider ids", () => {
    expect(sandboxOptionLabel("foo_bar")).toBe("Foo Bar Sandbox");
  });

  it.each([
    ["_foo", "Foo Sandbox"],
    ["foo__bar", "Foo Bar Sandbox"],
    ["foo_", "Foo Sandbox"],
    ["foo__", "Foo Sandbox"],
  ])("avoids stray spaces when humanizing %s", (provider, expected) => {
    expect(sandboxOptionLabel(provider)).toBe(expected);
  });
});

describe("resolveServerInfo sandbox_providers", () => {
  it.each([null, [], "invalid", { arclet: null }, { arclet: [] }, { arclet: "invalid" }])(
    "ignores malformed provider capabilities (%j)",
    async (value) => {
      expect(
        (await probe({ sandbox_provider_capabilities: value })).sandbox_provider_capabilities,
      ).toEqual({});
    },
  );

  it.each([null, "invalid", { name: "repo", url: "https://github.com/example/repo" }])(
    "ignores a non-array repository catalog (%j)",
    async (repo_catalog) => {
      const result = await probe({
        sandbox_provider_capabilities: { arclet: { multi_repo: true, repo_catalog } },
      });
      expect(result.sandbox_provider_capabilities?.arclet).toEqual({
        multi_repo: true,
        repo_catalog: [],
      });
    },
  );

  it("filters malformed catalog entries while preserving provider flags", async () => {
    const valid = { name: "runtime", url: "https://github.com/example/runtime" };
    const result = await probe({
      sandbox_provider_capabilities: {
        arclet: {
          inference_models: true,
          default_models: true,
          repo_catalog: [
            null,
            "invalid",
            {},
            { name: "repo" },
            { name: 1, url: valid.url },
            { name: "repo", url: 42 },
            { name: "", url: valid.url },
            { name: "repo", url: "" },
            valid,
          ],
        },
      },
    });
    expect(result.sandbox_provider_capabilities?.arclet).toEqual({
      inference_models: true,
      default_models: true,
      repo_catalog: [valid],
    });
  });

  it("keeps each provider's automation notice", async () => {
    const result = await probe({
      sandbox_provider_automation_notices: { agent_sandbox: "Keep your laptop signed in." },
    });
    expect(result.sandbox_provider_automation_notices).toEqual({
      agent_sandbox: "Keep your laptop signed in.",
    });
  });

  it.each([undefined, null, "invalid", ["note"]])(
    "reads a missing or malformed notice map as no notices (%j)",
    async (value) => {
      expect(
        (await probe({ sandbox_provider_automation_notices: value }))
          .sandbox_provider_automation_notices,
      ).toEqual({});
    },
  );

  it("drops notices that aren't non-blank text", async () => {
    const result = await probe({
      sandbox_provider_automation_notices: {
        kept: "Keep your laptop signed in.",
        empty: "",
        blank: "   ",
        number: 42,
        missing: null,
      },
    });
    expect(result.sandbox_provider_automation_notices).toEqual({
      kept: "Keep your laptop signed in.",
    });
  });

  it.each([undefined, false, true, "true", null])(
    "requires explicit Factory ticket-service availability (%s)",
    async (value) => {
      expect((await probe({ factory_available: value })).factory_available).toBe(value === true);
    },
  );

  it.each([
    [true, true],
    [false, false],
    [undefined, undefined],
    ["false", undefined],
    [null, undefined],
  ])("keeps only a boolean ticket-cleanup answer (%j)", async (value, expected) => {
    expect((await probe({ factory_ticket_cleanup: value })).factory_ticket_cleanup).toBe(expected);
  });

  it.each([undefined, false, "true", true])(
    "requires an explicit durable-input capability (%s)",
    async (value) => {
      expect((await probe({ durable_initial_input: value })).durable_initial_input).toBe(
        value === true,
      );
    },
  );

  it.each([undefined, false, "true", true])(
    "requires explicit ticket push support from the server (%s)",
    async (value) => {
      expect((await probe({ ticket_activity_push: value })).ticket_activity_push).toBe(
        value === true,
      );
    },
  );

  it.each([undefined, null, "", "manage", 2, true])(
    "defaults an absent or invalid public ceiling %s to Read",
    async (value) => {
      expect((await probe({ public_sharing_max_level: value })).public_sharing_max_level).toBe(
        "read",
      );
    },
  );

  it("recognizes an explicit public Edit ceiling", async () => {
    expect((await probe({ public_sharing_max_level: "edit" })).public_sharing_max_level).toBe(
      "edit",
    );
  });

  it("keeps the provider list from the probe", async () => {
    // Regression: the probe rebuilds ServerInfo field by field, so a
    // forgotten field is dropped before any component sees it.
    const resolved = await probe({
      managed_sandboxes_enabled: true,
      sandbox_provider: "modal",
      sandbox_providers: ["modal", "e2b"],
    });
    expect(resolved.sandbox_providers).toEqual(["modal", "e2b"]);
  });

  it("defaults the provider list to empty when the server omits it", async () => {
    // Must land as [] so sandboxProviderOptions can read .length.
    const resolved = await probe({
      managed_sandboxes_enabled: true,
      sandbox_provider: "modal",
    });
    expect(resolved.sandbox_providers).toEqual([]);
    expect(sandboxProviderOptions(resolved)).toEqual(["modal"]);
  });

  it("drops non-string entries from the provider list", async () => {
    // /v1/info is untrusted input, as with installable_harnesses.
    const resolved = await probe({
      managed_sandboxes_enabled: true,
      sandbox_providers: ["modal", 7, null, "e2b"],
    });
    expect(resolved.sandbox_providers).toEqual(["modal", "e2b"]);
  });
});

describe("resolveServerInfo comment_sharing_enabled", () => {
  it("keeps an explicit true", async () => {
    const resolved = await probe({ comment_sharing_enabled: true });
    expect(resolved.comment_sharing_enabled).toBe(true);
  });

  it("fails closed when an older server omits the field", async () => {
    // A missing field means the server can't accept comment grants.
    const resolved = await probe({ sharing_mode: "on" });
    expect(resolved.comment_sharing_enabled).toBe(false);
  });

  it("fails closed on a non-boolean value", async () => {
    const resolved = await probe({ comment_sharing_enabled: "true" });
    expect(resolved.comment_sharing_enabled).toBe(false);
  });
});

describe("resolveServerInfo release features", () => {
  it("keeps boolean feature values and drops malformed entries", async () => {
    const parsed = await probe({
      features: {
        usage_page: true,
        harness_install: false,
        automations_v2: true,
        malformed: "yes",
      },
    });
    expect(parsed.features).toEqual({
      usage_page: true,
      harness_install: false,
      automations_v2: true,
    });
    const { isFeatureEnabled } = await import("./capabilities");
    expect(isFeatureEnabled(parsed, "automations_v2")).toBe(true);
  });

  it("defaults missing features off", async () => {
    const { isFeatureEnabled } = await import("./capabilities");
    const parsed = await probe({});
    expect(isFeatureEnabled(parsed, "usage_page")).toBe(false);
    expect(isFeatureEnabled(parsed, "harness_install")).toBe(false);
    expect(isFeatureEnabled(parsed, "canvas")).toBe(false);
  });

  it("falls back to the legacy harness field from an older server", async () => {
    const { isFeatureEnabled } = await import("./capabilities");
    const parsed = await probe({ harness_install_enabled: true });
    expect(isFeatureEnabled(parsed, "harness_install")).toBe(true);
  });

  it("fails all release features closed when the probe fails", async () => {
    fetchMock.mockRejectedValueOnce(new Error("offline"));
    const { isFeatureEnabled, resolveServerInfo } = await import("./capabilities");
    const parsed = await resolveServerInfo();
    expect(isFeatureEnabled(parsed, "usage_page")).toBe(false);
    expect(isFeatureEnabled(parsed, "harness_install")).toBe(false);
    expect(parsed.memory).not.toBe(true);
  });
});

/** A non-OK `/v1/info` answer, e.g. a throttled read. */
function mockErrorResponse(status: number, headers: Record<string, string> = {}): Response {
  return {
    ok: false,
    status,
    statusText: "",
    headers: new Headers(headers),
    json: async () => ({ error: { code: "rate_limited", message: "Too many requests" } }),
  } as unknown as Response;
}

describe("resolveServerInfo after a failed read", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("retains the last memory capability on refresh failure until a later successful refresh", async () => {
    fetchMock
      .mockResolvedValueOnce(mockJsonResponse({ memory: true }))
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValueOnce(mockJsonResponse({ memory: false }));
    const { resolveServerInfo } = await import("./capabilities");
    expect((await resolveServerInfo()).memory).toBe(true);
    await vi.advanceTimersByTimeAsync(300_001);
    expect((await resolveServerInfo(true)).memory).toBe(true);
    await vi.advanceTimersByTimeAsync(300_001);
    expect((await resolveServerInfo(true)).memory).toBe(false);
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("serves the fallback, then the answer of a retry that honors Retry-After", async () => {
    fetchMock
      .mockResolvedValueOnce(mockErrorResponse(429, { "Retry-After": "3" }))
      .mockResolvedValueOnce(mockJsonResponse({ features: { workflows: true } }));
    const {
      BOOT_FALLBACK_SERVER_INFO,
      getCachedServerInfo,
      isFeatureEnabled,
      resolveServerInfo,
      subscribeServerInfo,
    } = await import("./capabilities");
    const listener = vi.fn();
    subscribeServerInfo(listener);

    expect(await resolveServerInfo()).toBe(BOOT_FALLBACK_SERVER_INFO);
    await vi.advanceTimersByTimeAsync(2_999);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Retry-After plus up to a quarter of jitter.
    await vi.advanceTimersByTimeAsync(3_750 - 2_999);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const recovered = getCachedServerInfo();
    expect(recovered).not.toBe(BOOT_FALLBACK_SERVER_INFO);
    // Listeners see the boot fallback, then the answer that replaces it.
    expect(listener.mock.calls).toEqual([[BOOT_FALLBACK_SERVER_INFO], [recovered]]);
    expect(isFeatureEnabled(recovered!, "workflows")).toBe(true);
    expect(await resolveServerInfo()).toBe(recovered);
  });

  it("keeps retrying a network failure at the capped backoff until the server answers", async () => {
    // Midpoint jitter: each delay is exactly its base (1, 2, 4, 8, 16 s, then 30 s).
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    fetchMock.mockRejectedValue(new TypeError("Failed to fetch"));
    const { BOOT_FALLBACK_SERVER_INFO, getCachedServerInfo, resolveServerInfo } =
      await import("./capabilities");

    expect(await resolveServerInfo()).toBe(BOOT_FALLBACK_SERVER_INFO);
    await vi.advanceTimersByTimeAsync(999);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    // A long outage: past the ramp, one read every 30 s for ten minutes.
    await vi.advanceTimersByTimeAsync(31_000 - 999);
    expect(fetchMock).toHaveBeenCalledTimes(6);
    await vi.advanceTimersByTimeAsync(20 * 30_000);
    expect(fetchMock).toHaveBeenCalledTimes(26);

    fetchMock.mockResolvedValue(mockJsonResponse({ features: { workflows: true } }));
    await vi.advanceTimersByTimeAsync(30_000);
    expect(fetchMock).toHaveBeenCalledTimes(27);
    expect(getCachedServerInfo()).not.toBe(BOOT_FALLBACK_SERVER_INFO);
    // Answered: no more reads.
    await vi.advanceTimersByTimeAsync(10 * 60_000);
    expect(fetchMock).toHaveBeenCalledTimes(27);
  });

  it("keeps the backoff when every throttled answer asks for no wait", async () => {
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    fetchMock.mockResolvedValue(mockErrorResponse(429, { "Retry-After": "0" }));
    const { BOOT_FALLBACK_SERVER_INFO, resolveServerInfo } = await import("./capabilities");

    expect(await resolveServerInfo()).toBe(BOOT_FALLBACK_SERVER_INFO);
    await vi.advanceTimersByTimeAsync(999);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    // Each 429 also holds the page's rate-limit wait, the backoff stretched by its
    // midpoint jitter: reads at 1.125, 3.375, 7.875, 16.875, 34.875 s, then every 33.75 s.
    await vi.advanceTimersByTimeAsync(31_000 - 999 + 20 * 30_000);
    expect(fetchMock).toHaveBeenCalledTimes(23);
  });

  it("keeps growing the waits when every throttled answer asks for 1 s", async () => {
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    const readAt: number[] = [];
    fetchMock.mockImplementation(async () => {
      readAt.push(Date.now());
      return mockErrorResponse(429, { "Retry-After": "1" });
    });
    const { resolveServerInfo } = await import("./capabilities");

    await resolveServerInfo();
    await vi.advanceTimersByTimeAsync(5 * 60_000);

    const gaps = readAt.slice(1).map((at, index) => at - readAt[index]);
    // The page's rate-limit wait: the growing backoff (never the 1 s hint alone), up to
    // its 30 s cap, stretched by its midpoint jitter.
    expect(gaps.slice(0, 7)).toEqual([1_125, 2_250, 4_500, 9_000, 18_000, 33_750, 33_750]);
  });

  it("serves the fallback and retries without waiting for a stalled error body", async () => {
    const stalled = {
      ...mockErrorResponse(503),
      json: () => new Promise(() => {}),
    } as unknown as Response;
    fetchMock
      .mockResolvedValueOnce(stalled)
      .mockResolvedValueOnce(mockJsonResponse({ features: { workflows: true } }));
    const { BOOT_FALLBACK_SERVER_INFO, getCachedServerInfo, resolveServerInfo } =
      await import("./capabilities");

    expect(await resolveServerInfo()).toBe(BOOT_FALLBACK_SERVER_INFO);
    await vi.advanceTimersByTimeAsync(1_500);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(getCachedServerInfo()).not.toBe(BOOT_FALLBACK_SERVER_INFO);
  });

  it("does not retry an answer a retry can't change", async () => {
    fetchMock.mockResolvedValue(mockErrorResponse(404));
    const { BOOT_FALLBACK_SERVER_INFO, resolveServerInfo } = await import("./capabilities");

    expect(await resolveServerInfo()).toBe(BOOT_FALLBACK_SERVER_INFO);
    await vi.advanceTimersByTimeAsync(10 * 60_000);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("stops retrying once a retry gets an answer a retry can't change", async () => {
    fetchMock
      .mockResolvedValueOnce(mockErrorResponse(429, { "Retry-After": "1" }))
      .mockResolvedValue(mockErrorResponse(404));
    const { BOOT_FALLBACK_SERVER_INFO, resolveServerInfo } = await import("./capabilities");

    expect(await resolveServerInfo()).toBe(BOOT_FALLBACK_SERVER_INFO);
    await vi.advanceTimersByTimeAsync(10 * 60_000);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

describe("resolveServerInfo session_search_scope", () => {
  it("reads the advertised capability", async () => {
    expect((await probe({ session_search_scope: true })).session_search_scope).toBe(true);
  });

  it("is off for an older server that omits it", async () => {
    expect((await probe({})).session_search_scope).toBe(false);
  });
});

describe.each([
  "scheduled_task_projects",
  "scheduled_task_harness_settings",
  "scheduled_task_approval_skipping_modes",
  "scheduled_task_subhour",
  "scheduled_task_subhour_new_sandbox",
  "scheduled_task_trigger_headers",
  "scheduled_task_sandbox_workspaces",
  "scheduled_task_inbox",
  "scheduled_task_sharing",
  "scheduled_task_shared_with_me",
  "scheduled_task_run_pull_requests",
  "proactive_agent_available",
  "session_create_workflow_id",
  "scheduled_task_workflow_id",
  "workflow_sharing",
  "space_sharing",
  "space_copy",
  "space_templates",
  "space_template_links",
  "managed_host_sandbox_profile",
] as const)("resolveServerInfo %s", (capability) => {
  it.each([
    [true, true],
    [false, false],
    [undefined, false],
    ["true", false],
    ["yes", false],
  ])("reads %j as %j", async (advertised, expected) => {
    const payload = advertised === undefined ? {} : { [capability]: advertised };
    expect((await probe(payload))[capability]).toBe(expected);
  });
});

it.each([
  [undefined, 10],
  [10, 10],
  [30, 30],
  [240, 240],
  [9, 10],
  [241, 10],
  [10.5, 10],
  ["30", 10],
  [true, 10],
])("parses trigger polling minutes %j as %j", async (advertised, expected) => {
  expect(
    (await probe({ automation_trigger_poll_minutes: advertised })).automation_trigger_poll_minutes,
  ).toBe(expected);
});

it.each([
  [32000, 32000],
  [undefined, undefined],
  [0, undefined],
  ["32000", undefined],
])("parses the session message limit %j as %j", async (advertised, expected) => {
  expect((await probe({ session_message_max_chars: advertised })).session_message_max_chars).toBe(
    expected,
  );
});

it.each([
  [{ session_leave_enabled: true }, true],
  [{ session_leave_enabled: false }, false],
  // Leave shows only when the server advertises it.
  [{ sharing_mode: "on" }, false],
])("parses session_leave_enabled fail closed for %j", async (body, expected) => {
  expect((await probe(body)).session_leave_enabled).toBe(expected);
});

describe("resolveServerInfo user_directory_available", () => {
  // Only an explicit false rules Members out. A server that predates the field
  // omits it, and Members then follows the usual admin and single-user rules.
  it.each([
    [true, true, true],
    [false, false, false],
    [undefined, undefined, true],
    ["false", undefined, true],
  ] as const)("reads %j as %j, so Members can load: %j", async (advertised, decoded, available) => {
    const resolved = await probe({
      sharing_mode: "on",
      ...(advertised === undefined ? {} : { user_directory_available: advertised }),
    });
    const { userDirectoryAvailable } = await import("./capabilities");
    expect(resolved.user_directory_available).toBe(decoded);
    expect(userDirectoryAvailable(resolved)).toBe(available);
  });

  it("leaves Members to the usual rules while the probe loads", async () => {
    const { userDirectoryAvailable } = await import("./capabilities");
    expect(userDirectoryAvailable("loading")).toBe(true);
  });
});

describe("resolveServerInfo sharing_settings_editable", () => {
  // Only an explicit false rules the Sharing page out. A server that predates
  // the field omits it, and Sharing then follows the usual admin and
  // single-user rules.
  it.each([
    [true, true, true],
    [false, false, false],
    [undefined, undefined, true],
    ["false", undefined, true],
  ] as const)("reads %j as %j, so Sharing can load: %j", async (advertised, decoded, available) => {
    const resolved = await probe({
      sharing_mode: "on",
      ...(advertised === undefined ? {} : { sharing_settings_editable: advertised }),
    });
    const { sharingSettingsAvailable } = await import("./capabilities");
    expect(resolved.sharing_settings_editable).toBe(decoded);
    expect(sharingSettingsAvailable(resolved)).toBe(available);
  });

  it("leaves Sharing to the usual rules while the probe loads", async () => {
    const { sharingSettingsAvailable } = await import("./capabilities");
    expect(sharingSettingsAvailable("loading")).toBe(true);
  });
});

describe("resolveServerInfo scheduled_task_session_modes", () => {
  it("reads the advertised capability", async () => {
    expect((await probe({ scheduled_task_session_modes: true })).scheduled_task_session_modes).toBe(
      true,
    );
  });

  it("is off for an older server that omits it", async () => {
    expect((await probe({})).scheduled_task_session_modes).toBe(false);
  });
});

describe("resolveServerInfo archive_worktree_cleanup", () => {
  it("reads the advertised capability", async () => {
    expect((await probe({ archive_worktree_cleanup: true })).archive_worktree_cleanup).toBe(true);
  });

  it("is off for an older server that omits it", async () => {
    expect((await probe({})).archive_worktree_cleanup).toBe(false);
  });
});

describe("resolveServerInfo request_managed_sandbox_host_id", () => {
  it.each([
    [true, true],
    [undefined, false],
    ["true", false],
  ])("parses %s strictly as %s", async (advertised, expected) => {
    const parsed = await probe({ request_managed_sandbox_host_id: advertised });
    expect(parsed.request_managed_sandbox_host_id).toBe(expected);
  });
});

describe("resolveServerInfo session_bundle_workspaces", () => {
  it.each([
    [true, true],
    [false, false],
    [undefined, false],
    ["true", false],
  ])("requires explicit support for %s", async (value, expected) => {
    expect((await probe({ session_bundle_workspaces: value })).session_bundle_workspaces).toBe(
      expected,
    );
  });
});

describe("resolveServerInfo sibling_session_destinations", () => {
  it.each([
    ["current_host", "current_host"],
    ["current_host_or_new_sandbox", "current_host_or_new_sandbox"],
    ["any_host", "any_host"],
    [undefined, "any_host"],
    ["connected_hosts", "current_host"],
  ])("parses %s as %s", async (advertised, expected) => {
    const parsed = await probe({ sibling_session_destinations: advertised });
    expect(parsed.sibling_session_destinations).toBe(expected);
  });
});

describe("resolveServerInfo session_fork_workspaces", () => {
  it.each([
    [true, true],
    [false, false],
    [undefined, false],
    ["true", false],
  ])("parses %s strictly as %s", async (advertised, expected) => {
    const parsed = await probe({ session_fork_workspaces: advertised });
    expect(parsed.session_fork_workspaces).toBe(expected);
  });
});

describe.each([
  "session_claude_sdk_clear",
  "session_rewind",
  "session_timers",
  "session_loops",
  "session_loop_creation",
] as const)("resolveServerInfo %s", (capability) => {
  it.each([
    [true, true],
    [false, false],
    [undefined, false],
    ["true", false],
    [1, false],
  ])("parses %s strictly as %s", async (advertised, expected) => {
    const parsed = await probe({ [capability]: advertised });
    expect(parsed[capability]).toBe(expected);
  });
});

describe("resolveServerInfo session_event_types", () => {
  it.each([
    [undefined, []],
    ["clear", []],
    [
      ["message", 1, "clear"],
      ["message", "clear"],
    ],
  ])("parses %o as %o", async (advertised, expected) => {
    expect((await probe({ session_event_types: advertised })).session_event_types).toEqual(
      expected,
    );
  });
});

describe("resolveServerInfo move_to_managed_sandbox", () => {
  it.each([
    [true, true],
    [undefined, false],
    ["true", false],
  ])("parses %s strictly as %s", async (advertised, expected) => {
    const parsed = await probe({ move_to_managed_sandbox: advertised });
    expect(parsed.move_to_managed_sandbox).toBe(expected);
  });
});

describe("resolveServerInfo smart_routing_sources", () => {
  it("reads an explicit field verbatim", async () => {
    const parsed = await probe({
      smart_routing_enabled: true,
      smart_routing_sources: { external: false, oss: true },
    });
    expect(parsed.smart_routing_sources).toEqual({ external: false, oss: true });
  });

  it("reads a partial field's missing key as false", async () => {
    const parsed = await probe({
      smart_routing_enabled: true,
      smart_routing_sources: { external: true },
    });
    expect(parsed.smart_routing_sources).toEqual({ external: true, oss: false });
  });

  // A server that predates the field says nothing about sources. It can route,
  // so it's assumed able to serve either one — degrading to neither would hide
  // Smart Routing on every deployment that can't yet answer.
  it.each([
    ["the field is absent", {}],
    ["the field is null", { smart_routing_sources: null }],
    ["the field isn't an object", { smart_routing_sources: "yes" }],
  ] as const)("degrades from smart_routing_enabled when %s", async (_case, extra) => {
    const on = await probe({ smart_routing_enabled: true, ...extra });
    expect(on.smart_routing_sources).toEqual({ external: true, oss: true });

    vi.resetModules();
    const off = await probe({ smart_routing_enabled: false, ...extra });
    expect(off.smart_routing_sources).toEqual({ external: false, oss: false });
  });

  // The failed-probe sentinel fails closed, matching `smart_routing_enabled`.
  it("reports neither source on a failed probe", async () => {
    fetchMock.mockRejectedValueOnce(new Error("offline"));
    const { resolveServerInfo } = await import("./capabilities");
    const parsed = await resolveServerInfo();
    expect(parsed.smart_routing_enabled).toBe(false);
    expect(parsed.smart_routing_sources).toEqual({ external: false, oss: false });
  });
});

describe("resolveServerInfo branding", () => {
  it("preserves an explicit empty heading and disabled attribution", async () => {
    const brandingInfo = await probe({
      branding: {
        app_name: "Acme Agent",
        heading: "",
        logos: {
          main: "/logo/main",
          loading: "/logo/loading",
          favicon: "/logo/favicon",
          sidebar: "/logo/sidebar",
        },
        powered_by: false,
      },
    });

    expect(brandingInfo.branding).toEqual({
      app_name: "Acme Agent",
      heading: "",
      logos: {
        main: "/logo/main",
        loading: "/logo/loading",
        favicon: "/logo/favicon",
        sidebar: "/logo/sidebar",
      },
      powered_by: false,
    });
  });

  it("keeps a sidebar-only payload and defaults sidebar for older servers", async () => {
    const sidebarOnly = await probe({ branding: { logos: { sidebar: "/logo/sidebar" } } });
    expect(sidebarOnly.branding?.logos).toEqual({
      main: null,
      loading: null,
      favicon: null,
      sidebar: "/logo/sidebar",
    });

    vi.resetModules();
    const legacy = await probe({
      branding: { app_name: "Acme", logos: { main: "/logo/main", loading: null, favicon: null } },
    });
    expect(legacy.branding?.logos.sidebar).toBeNull();
  });

  it("normalizes an empty or malformed branding payload to null", async () => {
    const empty = await probe({ branding: { logos: { main: 123 }, powered_by: true } });
    expect(empty.branding).toBeNull();

    vi.resetModules();
    const malformed = await probe({ branding: "Acme" });
    expect(malformed.branding).toBeNull();
  });
});

describe("custom agents settings capability", () => {
  it.each([undefined, false, "true", true])(
    "parses agent_config_edit strictly: %s",
    async (edit) => {
      expect((await probe({ agent_config_edit: edit })).agent_config_edit).toBe(edit === true);
    },
  );
  it.each([undefined, false, "true", true])("parses agent_detail strictly: %s", async (detail) => {
    const parsed = await probe({ agent_detail: detail });
    expect(parsed.agent_detail).toBe(detail === true);
  });

  it.each([undefined, false, "true", true])(
    "parses session_pull_requests strictly: %s",
    async (stored) => {
      const parsed = await probe({ session_pull_requests: stored });
      expect(parsed.session_pull_requests).toBe(stored === true);
    },
  );

  it.each([undefined, false, "true", true])(
    "parses session_title_instructions strictly: %s",
    async (stored) => {
      const parsed = await probe({ session_title_instructions: stored });
      expect(parsed.session_title_instructions).toBe(stored === true);
    },
  );

  it.each([undefined, false, "true", true])(
    "requires explicit support for PR comment anchors: %s",
    async (supported) => {
      expect((await probe({ comment_anchor_metadata: supported })).comment_anchor_metadata).toBe(
        supported === true,
      );
    },
  );

  it.each([undefined, false, "true", true])(
    "requires a boolean install capability: %s",
    async (install) => {
      const parsed = await probe({ agent_install: install });
      const { customAgentsSettingsEnabled } = await import("./capabilities");
      expect(customAgentsSettingsEnabled(parsed)).toBe(install === true);
    },
  );
});

describe("picker curation", () => {
  it("reads the names and the default off the probe", async () => {
    const parsed = await probe({
      picker: { restrict_to_agent_names: ["polly", "debby"], default_agent_name: "debby" },
    });

    expect([...parsed.picker!.restrictToAgentNames]).toEqual(["polly", "debby"]);
    expect(parsed.picker!.defaultAgentName).toBe("debby");
  });

  it("reads an older server, which reports nothing, as unrestricted", async () => {
    const parsed = await probe({});

    expect(parsed.picker).toEqual(UNRESTRICTED_PICKER);
  });

  it("drops a default the restriction does not offer", async () => {
    // It could never be selected; pinning it would strand the picker.
    const parsed = await probe({
      picker: { restrict_to_agent_names: ["polly"], default_agent_name: "debby" },
    });

    expect(parsed.picker!.defaultAgentName).toBeNull();
  });

  it.each([
    { restrict_to_agent_names: "polly", default_agent_name: 7 },
    // A list with one bad member is dropped whole, as the server drops it.
    { restrict_to_agent_names: ["polly", 42], default_agent_name: 7 },
  ])("ignores malformed values rather than emptying the picker: %j", async (picker) => {
    const parsed = await probe({ picker });

    expect(parsed.picker!.restrictToAgentNames.size).toBe(0);
    expect(parsed.picker!.defaultAgentName).toBeNull();
  });

  it("treats a loading probe and a missing block as unrestricted", () => {
    expect(pickerCuration("loading").restrictToAgentNames.size).toBe(0);
    expect(pickerCuration(info({})).defaultAgentName).toBeNull();
  });
});

describe.each([
  "scheduled_task_worktrees",
  "scheduled_task_notifications",
  "factory_project_runtime_validation",
] as const)("resolveServerInfo %s", (flag) => {
  it.each([
    [true, true],
    [undefined, false],
    ["true", false],
  ])("requires explicit support (%s)", async (advertised, expected) => {
    expect((await probe({ [flag]: advertised }))[flag]).toBe(expected);
  });
});
