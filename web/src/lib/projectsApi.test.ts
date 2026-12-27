import { ApiError } from "./apiError";
// Unit tests for `projectsApi.ts` — the `/v1/projects` first-class CRUD
// client. Happy-path requests with a mocked `fetch`, plus error-path coverage
// that surfaces the server's structured `{error: {message}}` shape.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  createProject,
  projectAfterCreateConflict,
  deleteProjectTickets,
  clearProjectTickets,
  deleteProject,
  cleanupProjectSessions,
  ProjectCleanupPaused,
  ProjectDeletionAttempt,
  getProject,
  listProjects,
  renameProject,
  updateProjectConfig,
} from "./projectsApi";

function mockResponse(body: unknown, init?: { ok?: boolean; status?: number }): Response {
  return {
    ok: init?.ok ?? true,
    status: init?.status ?? 200,
    statusText: "OK",
    json: async () => body,
  } as unknown as Response;
}

const fetchMock = vi.fn();

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("listProjects", () => {
  it("GETs /v1/projects and returns the data array", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({ object: "list", data: [{ id: "p_1", name: "A" }] }),
    );
    const result = await listProjects();
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/projects");
    expect(result).toEqual([{ id: "p_1", name: "A" }]);
  });
});

describe("projectAfterCreateConflict", () => {
  it("refetches projects and reuses the matching row after a conflict", async () => {
    const project = { id: "existing", name: "Roadmap" };
    fetchMock.mockResolvedValueOnce(mockResponse({ data: [project] }));
    await expect(
      projectAfterCreateConflict("Roadmap", new ApiError("exists", 409, null)),
    ).resolves.toEqual(project);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/projects");
  });

  it.each([403, 500])("does not refetch after a %s create failure", async (status) => {
    const error = new ApiError("failed", status, null);
    await expect(projectAfterCreateConflict("Roadmap", error)).rejects.toBe(error);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("keeps the conflict when the refreshed list has no matching project", async () => {
    const error = new ApiError("exists", 409, null);
    fetchMock.mockResolvedValueOnce(mockResponse({ data: [] }));
    await expect(projectAfterCreateConflict("Roadmap", error)).rejects.toBe(error);
  });
});

describe("createProject", () => {
  it("POSTs the name and returns the project", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ id: "p_1", name: "New" }));
    const result = await createProject("New");
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/projects");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({ name: "New" });
    expect(result.id).toBe("p_1");
  });

  it("surfaces the server error message on a duplicate name (409)", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse(
        { error: { message: "A project named 'New' already exists" } },
        {
          ok: false,
          status: 409,
        },
      ),
    );
    await expect(createProject("New")).rejects.toMatchObject({
      status: 409,
      message: expect.stringContaining("already exists"),
    });
  });

  it("surfaces FastAPI detail when runtime validation rejects the project", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({ detail: "host not found" }, { ok: false, status: 404 }),
    );
    await expect(
      createProject("New", { host_id: "missing", workspace: "/work" }, true),
    ).rejects.toThrow("host not found");
  });

  it("ignores FastAPI validation-list detail", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse(
        {
          detail: [
            {
              type: "value_error",
              loc: ["body", "name"],
              msg: "name must be at most 100 characters",
            },
          ],
        },
        { ok: false, status: 422 },
      ),
    );
    await expect(createProject("x".repeat(101))).rejects.toThrow(/^422 /);
  });

  it.each([
    ["without Factory intent", undefined, {}],
    ["with Factory intent", true, { factory_enabled: true }],
  ] as const)("includes config in the body %s", async (_case, factoryEnabled, factoryBody) => {
    fetchMock.mockResolvedValueOnce(mockResponse({ id: "p_1", name: "New" }));
    await createProject("New", { host_id: "h1", agent_id: "ag_1" }, factoryEnabled);
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      name: "New",
      config: { host_id: "h1", agent_id: "ag_1" },
      ...factoryBody,
    });
  });
});

describe("getProject", () => {
  it("preserves the HTTP status so callers can distinguish deleted projects from outages", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse(
        { error: { code: "not_found", message: "Project not found" } },
        { ok: false, status: 404 },
      ),
    );
    await expect(getProject("deleted")).rejects.toMatchObject({
      status: 404,
      code: "not_found",
      message: "Project not found",
    });
  });

  it("GETs /v1/projects/{id} and returns the project with config", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({ id: "p_1", name: "A", config: { workspace: "/w" } }),
    );
    const result = await getProject("p_1");
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/projects/p_1");
    expect(result.config).toEqual({ workspace: "/w" });
  });
});

describe("updateProjectConfig", () => {
  it("PATCHes only the config field (url-encoded id)", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({ id: "p a", name: "A", config: { agent_id: "ag_1" } }),
    );
    await updateProjectConfig("p a", { agent_id: "ag_1" });
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/projects/p%20a");
    expect(init.method).toBe("PATCH");
    expect(JSON.parse(init.body as string)).toEqual({ config: { agent_id: "ag_1" } });
  });

  it("sends config:{} to clear stored defaults", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ id: "p_1", name: "A", config: {} }));
    await updateProjectConfig("p_1", {});
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({ config: {} });
  });
});

describe("renameProject", () => {
  it("PATCHes /v1/projects/{id} with the new name (url-encoded id)", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ id: "p a", name: "Renamed" }));
    await renameProject("p a", "Renamed");
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/projects/p%20a");
    expect(init.method).toBe("PATCH");
    expect(JSON.parse(init.body as string)).toEqual({ name: "Renamed" });
  });
});

describe("deleteProject", () => {
  it("DELETEs /v1/projects/{id}", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ deleted: true }));
    await deleteProject("p_1");
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/projects/p_1");
    expect(init.method).toBe("DELETE");
  });

  it.each([
    [404, "missing"],
    [409, "factory_off"],
    [409, "family_spans_projects"],
  ] as const)("preserves structured refusal fields %s/%s", async (status, cleanupCode) => {
    fetchMock.mockResolvedValueOnce(
      mockResponse(
        {
          error: {
            code: "conflict",
            cleanup_code: cleanupCode,
            message: "Cleanup refused",
          },
        },
        { ok: false, status },
      ),
    );
    await expect(deleteProject("p_1")).rejects.toMatchObject({
      status,
      message: "Cleanup refused",
      errorFields: { cleanup_code: cleanupCode },
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});

describe("ticket cleanup", () => {
  it("skips the ticket preview for an ordinary project", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ id: "p_1", name: "Project", config: {} }));
    expect((await deleteProjectTickets("p_1", true)).remaining).toBe(0);
    expect(fetchMock.mock.calls.map(([path]) => path)).toEqual(["/v1/projects/p_1"]);
  });

  it("previews tickets on a disabled Factory project before cleanup", async () => {
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({ id: "p_1", name: "Project", config: { factory: { enabled: false } } }),
      )
      .mockResolvedValueOnce(mockResponse({ deleted: 0, removed_rows: 0, remaining: 1 }));
    expect((await deleteProjectTickets("p_1", true)).remaining).toBe(1);
    expect(fetchMock.mock.calls[1][0]).toBe("/v1/projects/p_1/tickets:delete-all?dry_run=true");
    for (let i = 0; i < 9; i++)
      fetchMock.mockResolvedValueOnce(
        mockResponse({ deleted: 0, removed_rows: 200, remaining: 1 }),
      );
    fetchMock.mockResolvedValueOnce(mockResponse({ deleted: 1, removed_rows: 2, remaining: 0 }));
    const progress = vi.fn();
    await clearProjectTickets("p_1", progress);
    expect(progress).toHaveBeenCalledTimes(10);
    expect(progress).toHaveBeenLastCalledWith(0);
  });
  it("clears a large board with several batches per request", async () => {
    // 2,500 tickets with 19 activity rows each take ten requests of 5,000 rows.
    for (let batch = 0; batch < 10; batch++) {
      fetchMock.mockResolvedValueOnce(
        mockResponse({
          deleted: 250,
          removed_rows: 5_000,
          remaining: Math.max(0, 2_500 - (batch + 1) * 250),
        }),
      );
    }
    await clearProjectTickets("p_1");
    expect(fetchMock).toHaveBeenCalledTimes(10);
  });

  it.each([
    { name: "invalid", response: {}, calls: 1 },
    { name: "forbidden", response: {}, init: { ok: false, status: 403 }, calls: 1 },
  ])("stops on $name cleanup", async ({ response, init, calls }) => {
    fetchMock.mockResolvedValue(mockResponse(response, init));
    await expect(clearProjectTickets("p_1")).rejects.toThrow();
    expect(fetchMock).toHaveBeenCalledTimes(calls);
  });

  it.each([0, 5_000])(
    "asks for another click after ten requests removing %i rows",
    async (removedRows) => {
      fetchMock.mockResolvedValue(
        mockResponse({ deleted: 0, removed_rows: removedRows, remaining: 1 }),
      );
      await expect(clearProjectTickets("p_1")).rejects.toThrow(
        "Ticket cleanup is incomplete. The project was not deleted. Click Delete again to continue.",
      );
      expect(fetchMock).toHaveBeenCalledTimes(10);

      fetchMock.mockResolvedValueOnce(mockResponse({ deleted: 1, removed_rows: 2, remaining: 0 }));
      await clearProjectTickets("p_1");
      expect(fetchMock).toHaveBeenCalledTimes(11);
    },
  );

  it.each([{ detail: "Not Found" }, { error: { code: "not_found", message: "Not found" } }])(
    "reports an unknown ticket count when an older server lacks the preview route %#",
    async (body) => {
      fetchMock
        .mockResolvedValueOnce(mockResponse({ id: "p_1" }))
        .mockResolvedValueOnce(mockResponse(body, { ok: false, status: 404 }))
        .mockResolvedValueOnce(mockResponse({ accounts_enabled: false }));
      expect(await deleteProjectTickets("p_1", true)).toEqual({
        deleted: 0,
        removed_rows: 0,
        remaining: "unknown",
      });
      expect(fetchMock.mock.calls[2][0]).toBe("/v1/info");
    },
  );

  it.each([
    { body: { accounts_enabled: false, factory_ticket_cleanup: true } },
    { body: {} },
    { body: { accounts_enabled: false }, init: { ok: false, status: 503 } },
  ])("does not fall back without confirmed older-server capability %#", async ({ body, init }) => {
    fetchMock
      .mockResolvedValueOnce(mockResponse({ id: "p_1" }))
      .mockResolvedValueOnce(
        mockResponse(
          { error: { code: "not_found", message: "Project not found" } },
          { ok: false, status: 404 },
        ),
      )
      .mockResolvedValueOnce(mockResponse(body, init));
    await expect(deleteProjectTickets("p_1", true)).rejects.toThrow("Project not found");
  });

  it.each([
    { status: 403, body: { detail: "Not Found" }, dryRun: true },
    { status: 404, body: { detail: "Not Found" }, dryRun: false },
  ])("does not ignore cleanup refusal %#", async ({ status, body, dryRun }) => {
    if (dryRun) fetchMock.mockResolvedValueOnce(mockResponse({ id: "p_1" }));
    fetchMock.mockResolvedValueOnce(mockResponse(body, { ok: false, status }));
    await expect(deleteProjectTickets("p_1", dryRun)).rejects.toThrow();
  });
});

describe("session cleanup", () => {
  let attempt: ProjectDeletionAttempt;
  beforeEach(() => {
    attempt = new ProjectDeletionAttempt();
    attempt.begin({ remaining_members: 1, cleanup_batch_size: 256, tickets_remaining: false });
  });

  it.each(["completed", "routing-cycle", "uncertified"])(
    "resumes cleanup at the member's host (%s)",
    async (mode) => {
      const refusal = (host: string, certified: boolean) =>
        new Response(
          JSON.stringify({
            error: { code: "wrong_replica", slice_key: host, replay_safe: certified },
          }),
          { status: 400 },
        );
      fetchMock.mockResolvedValueOnce(refusal("host-a", mode !== "uncertified"));
      fetchMock.mockImplementation(() =>
        mode === "routing-cycle"
          ? refusal("host-a", true)
          : new Response(
              JSON.stringify({ remaining: false, remaining_members: 0, progressed: true }),
            ),
      );
      if (mode === "completed") {
        await cleanupProjectSessions("p_1", attempt);
        expect(
          new Headers(fetchMock.mock.calls[1][1].headers).get("X-Databricks-Omnigent-Slice-Key"),
        ).toBe("host-a");
      } else {
        await expect(cleanupProjectSessions("p_1", attempt)).rejects.toThrow();
      }
      expect(fetchMock).toHaveBeenCalledTimes(
        mode === "uncertified" ? 1 : mode === "routing-cycle" ? 3 : 2,
      );
    },
  );

  it("honors Retry-After when a partial failure also reports membership", async () => {
    vi.useFakeTimers();
    try {
      fetchMock.mockImplementation(
        () =>
          new Response(
            JSON.stringify({
              error: {
                code: "conflict",
                cleanup_code: "partly_completed",
                retryable: true,
                remaining_members: 1,
              },
            }),
            { status: 409, headers: { "Retry-After": "2" } },
          ),
      );
      const result = expect(cleanupProjectSessions("p_1", attempt)).rejects.toThrow(
        "Cleanup paused",
      );
      await vi.advanceTimersByTimeAsync(1999);
      expect(fetchMock).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(1);
      expect(fetchMock).toHaveBeenCalledTimes(2);
      await vi.advanceTimersByTimeAsync(1999);
      expect(fetchMock).toHaveBeenCalledTimes(2);
      await vi.advanceTimersByTimeAsync(1);
      await result;
      expect(fetchMock).toHaveBeenCalledTimes(3);
    } finally {
      vi.useRealTimers();
    }
  });

  it("pauses unchanged truncated counts and resumes on a new attempt", async () => {
    vi.useFakeTimers();
    try {
      const preview = {
        remaining_members: 2561,
        remaining_members_truncated: true,
        cleanup_batch_size: 256,
        tickets_remaining: false,
      };
      attempt.begin(preview);
      expect(attempt.remainingLabel).toBe("more than 2560");
      expect(attempt.limit).toBe(769);
      for (const [remaining, truncated] of [
        [2561, true],
        [2561, true],
        [2561, true],
        [2561, true],
        [2560, true],
        [2560, true],
        [2560, true],
        [1, false],
        [0, false],
      ] as const) {
        fetchMock.mockResolvedValueOnce(
          new Response(
            JSON.stringify({
              remaining: remaining > 0,
              remaining_members: remaining,
              remaining_members_truncated: truncated,
              progressed: true,
            }),
          ),
        );
      }
      const paused = expect(cleanupProjectSessions("p_1", attempt)).rejects.toThrow(
        "Cleanup paused",
      );
      await vi.advanceTimersByTimeAsync(249);
      expect(fetchMock).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(1);
      expect(fetchMock).toHaveBeenCalledTimes(2);
      await vi.advanceTimersByTimeAsync(499);
      expect(fetchMock).toHaveBeenCalledTimes(2);
      await vi.advanceTimersByTimeAsync(1);
      await paused;
      expect(fetchMock).toHaveBeenCalledTimes(3);
      expect(attempt.requests).toBe(3);
      expect(attempt.limit).toBe(769);
      expect(attempt.remainingTruncated).toBe(true);
      expect(attempt.remainingMembers).toBe(2561);

      const nextAttempt = new ProjectDeletionAttempt();
      nextAttempt.begin(preview);
      const resumed = expect(cleanupProjectSessions("p_1", nextAttempt)).resolves.toBeUndefined();
      await vi.runAllTimersAsync();
      await resumed;
      expect(fetchMock).toHaveBeenCalledTimes(9);
      expect(attempt.requests).toBe(3);
      expect(nextAttempt.requests).toBe(6);
      expect(nextAttempt.limit).toBe(769);
      expect(nextAttempt.remainingTruncated).toBe(false);
      expect(nextAttempt.remainingMembers).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it("requires a complete summary before beginning cleanup", () => {
    expect(() =>
      new ProjectDeletionAttempt().begin({
        cleanup_batch_size: 100,
        tickets_remaining: false,
      }),
    ).toThrow("Upgrade the server");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([
    ["partly_completed", true],
    ["host_upgrade_required", true],
    ["descendant_stop_required", true],
    ["host_upgrade_required", false],
  ] as const)(
    "pauses on a %s refusal only when the server marks it retryable (%s)",
    async (cleanupCode, retryable) => {
      fetchMock.mockImplementation(
        () =>
          new Response(
            JSON.stringify({
              error: {
                code: "conflict",
                cleanup_code: cleanupCode,
                retryable,
                message: "Retry cleanup",
              },
            }),
            { status: 409 },
          ),
      );
      const cleanup = cleanupProjectSessions("p_1", attempt);
      if (retryable) {
        // Bounded retries, then the resumable pause rather than the server's error.
        await expect(cleanup).rejects.toBeInstanceOf(ProjectCleanupPaused);
        expect(fetchMock).toHaveBeenCalledTimes(3);
      } else {
        await expect(cleanup).rejects.toMatchObject({ errorFields: { cleanup_code: cleanupCode } });
        expect(fetchMock).toHaveBeenCalledTimes(1);
      }
    },
  );
});
