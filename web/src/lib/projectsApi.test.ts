import { ApiError } from "./apiError";
import { SLICE_KEY_HEADER } from "./routingKey";
// Unit tests for `projectsApi.ts` — the `/v1/projects` first-class CRUD
// client. Happy-path requests with a mocked `fetch`, plus error-path coverage
// that surfaces the server's structured `{error: {message}}` shape.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  createProject,
  projectAfterCreateConflict,
  deleteProjectTickets,
  clearProjectTickets,
  cleanupProjectSessions,
  previewProjectSessionCleanup,
  deleteProject,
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

describe("session cleanup", () => {
  it.each(["completed", "routing-cycle", "uncertified"] as const)(
    "resumes cleanup at the member's host (%s)",
    async (scenario) => {
      vi.useFakeTimers();
      try {
        const routes: (string | null)[] = [];
        const archived = new Set<string>();
        const routeTo = (sliceKey: string | null) =>
          Response.json(
            {
              error: {
                code: "wrong_replica",
                message: "Host moved",
                slice_key: sliceKey,
                replay_safe: scenario !== "uncertified",
              },
            },
            { status: 400 },
          );
        fetchMock.mockImplementation(async (url: string, init: RequestInit) => {
          expect(url).toBe("/v1/projects/p_1/sessions:cleanup");
          expect(init.method).toBe("POST");
          const key = new Headers(init.headers).get(SLICE_KEY_HEADER);
          routes.push(key);
          if (key === null) return routeTo("host-a");
          if (scenario === "routing-cycle") return routeTo(key === "host-a" ? null : "host-a");
          if (!archived.has("first") && key === "host-a") {
            archived.add("first");
            return Response.json({ remaining: true });
          }
          // The second host is on the default replica.
          if (key !== "") return routeTo(null);
          archived.add("second");
          return Response.json({ remaining: false });
        });
        const result = cleanupProjectSessions("p_1");
        const checked =
          scenario === "completed"
            ? expect(result).resolves.toBe(true)
            : expect(result).rejects.toThrow(
                scenario === "routing-cycle" ? "Retry deleting" : "Host moved",
              );
        await vi.runAllTimersAsync();
        await checked;
        if (scenario === "completed") {
          expect([...archived]).toEqual(["first", "second"]);
          expect(routes).toEqual([null, "host-a", "host-a", ""]);
        } else {
          expect(archived.size).toBe(0);
          expect(routes).toEqual(scenario === "routing-cycle" ? [null, "host-a", ""] : [null]);
        }
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it.each([false, true])("bounds POST batches and backs off (exhausted=%s)", async (exhausted) => {
    vi.useFakeTimers();
    vi.setSystemTime(0);
    try {
      const callTimes: number[] = [];
      fetchMock.mockResolvedValueOnce(
        mockResponse({ working: 2, uncertain: false, next_after: null }),
      );
      expect(await previewProjectSessionCleanup("p_1")).toBe(2);
      expect(fetchMock).toHaveBeenCalledTimes(1);
      // The caller has shown the count and confirmed stopping collaborators.
      fetchMock.mockImplementation(async (_url: string, init: RequestInit) => {
        if (init.method === "DELETE") return mockResponse({ deleted: true });
        callTimes.push(Date.now());
        if (callTimes.length === 2)
          return mockResponse(
            { error: { code: "conflict", cleanup_code: "partly_completed", retryable: true } },
            { ok: false, status: 409 },
          );
        return mockResponse({ remaining: exhausted || callTimes.length < 3 });
      });
      const outcome = cleanupProjectSessions("p_1").then(
        (value) => ({ value, error: undefined }),
        (error: Error) => ({ value: undefined, error }),
      );
      await vi.advanceTimersByTimeAsync(0);
      expect(callTimes).toEqual([0]);
      await vi.advanceTimersByTimeAsync(249);
      expect(callTimes).toEqual([0]);
      await vi.runAllTimersAsync();
      const settled = await outcome;
      if (exhausted) {
        expect(settled.error?.message).toContain("Retry deleting");
        expect(callTimes).toEqual([0, 250, 750, 1500, 2500, 3750, 5250, 7000, 9000, 11250]);
      } else {
        expect(settled.value).toBe(true);
        expect(callTimes).toEqual([0, 250, 750]);
        await deleteProject("p_1");
      }
      const [previewUrl, previewInit] = fetchMock.mock.calls[0];
      expect(previewUrl).toBe("/v1/projects/p_1/sessions:cleanup-preview");
      expect(previewInit?.method).toBeUndefined();
      const writes = fetchMock.mock.calls.slice(1);
      if (!exhausted) {
        const [deleteUrl, deleteInit] = writes.pop()!;
        expect(deleteUrl).toBe("/v1/projects/p_1");
        expect(deleteInit.method).toBe("DELETE");
      }
      for (const [url, init] of writes) {
        expect(url).toBe("/v1/projects/p_1/sessions:cleanup");
        expect(init.method).toBe("POST");
      }
    } finally {
      vi.useRealTimers();
    }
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
