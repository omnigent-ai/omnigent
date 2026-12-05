import { afterEach, describe, expect, it, vi } from "vitest";
import { authenticatedFetch } from "./identity";
import {
  updateTicket,
  formatMicroUsd,
  formatUtcDay,
  getFactorySpend,
  getFactoryTelemetry,
  addProjectFileComment,
  getTicketCounts,
  listCellTickets,
  listTicketLanes,
  listFactoryMergedPrs,
  listFactoryLineStats,
  rebuildFactoryMergedPrs,
  searchTickets,
  ticketGroupings,
  type FactorySettings,
  createProjectFolder,
  deleteProjectFile,
  deleteProjectFileComment,
  deleteProjectFolder,
  getProjectFile,
  factoryFilesUnsupported,
  listProjectFileComments,
  listProjectFiles,
  listProjectFolders,
  listTicketAttachments,
  listTicketEvents,
  moveProjectFile,
  readProjectFileContent,
  updateProjectFileComment,
  uploadProjectFile,
} from "./factoryApi";
import { ApiError } from "./sessionsApi";

vi.mock("./identity", () => ({ authenticatedFetch: vi.fn() }));

afterEach(() => vi.resetAllMocks());

it("encodes metric cursors, forwards cancellation and rebuilds only through the POST route", async () => {
  vi.mocked(authenticatedFetch).mockImplementation(() => Promise.resolve(new Response("{}")));
  const { signal } = new AbortController();
  await listFactoryMergedPrs("project/name", "next+page", signal);
  await listFactoryLineStats("project/name", "next+page", signal);
  await rebuildFactoryMergedPrs("project/name");
  expect(vi.mocked(authenticatedFetch).mock.calls).toEqual([
    ["/v1/projects/project%2Fname/factory/beta/merged-prs?after=next%2Bpage&limit=50", { signal }],
    ["/v1/projects/project%2Fname/factory/beta/line-stats?after=next%2Bpage&limit=50", { signal }],
    ["/v1/projects/project%2Fname/factory/beta/merged-prs/refresh", { method: "POST" }],
  ]);
});

it("requests project telemetry with its bounded UTC window", async () => {
  const telemetry = { object: "project.telemetry", counts: {} };
  vi.mocked(authenticatedFetch).mockResolvedValue(new Response(JSON.stringify(telemetry)));
  await expect(getFactoryTelemetry("project/name", 7)).resolves.toEqual(telemetry);
  expect(authenticatedFetch).toHaveBeenCalledWith(
    "/v1/projects/project%2Fname/telemetry?days=7",
    undefined,
  );
});

it("attaches PR outputs with an outputs-only ticket PATCH", async () => {
  const outputs = [
    { type: "pull_request" as const, url: "https://github.com/example/repo/pull/7/files?view=1" },
  ];
  vi.mocked(authenticatedFetch).mockResolvedValue(new Response("{}"));
  await updateTicket("project", "ticket", { outputs });
  const [path, init] = vi.mocked(authenticatedFetch).mock.calls[0]!;
  expect(path).toBe("/v1/projects/project/tickets/ticket");
  expect(init?.method).toBe("PATCH");
  expect(JSON.parse(String(init?.body))).toEqual({ outputs });
});

it.each([
  [0, "$0.00"],
  [123, "<$0.01"],
  [2_345_670, "$2.35"],
] as const)("formats %s micro-dollars", (micros, expected) => {
  expect(formatMicroUsd(micros)).toBe(expected);
});

it.each([
  [0, "1970-01-01"],
  [20000, "2024-10-04"],
] as const)("formats UTC epoch day %s", (day, expected) => {
  expect(formatUtcDay(day)).toBe(expected);
});

it("requests project spend using the beta route and requested UTC window", async () => {
  const spend = { unit: "micro_usd", total_micros: 123 };
  vi.mocked(authenticatedFetch).mockResolvedValue(new Response(JSON.stringify(spend)));
  await expect(getFactorySpend("project/name", 7)).resolves.toEqual(spend);
  expect(authenticatedFetch).toHaveBeenCalledWith(
    "/v1/projects/project%2Fname/factory/beta/spend?days=7",
    undefined,
  );
});

describe("listTicketEvents", () => {
  it.each([undefined, false, true])(
    "encodes event paging with newestFirst=%s",
    async (newestFirst) => {
      const page = { object: "list", data: [], next_cursor: null };
      vi.mocked(authenticatedFetch).mockResolvedValue(new Response(JSON.stringify(page)));

      await expect(
        listTicketEvents("project", "ticket", "4:cursor+part", newestFirst),
      ).resolves.toEqual(page);

      const [path] = vi.mocked(authenticatedFetch).mock.calls[0]!;
      const url = new URL(String(path), "https://example.test");
      expect(url.pathname).toBe("/v1/projects/project/tickets/ticket/events");
      expect(url.searchParams.get("after")).toBe("4:cursor+part");
      expect(url.searchParams.get("limit")).toBe("50");
      expect(url.searchParams.get("newest_first")).toBe(newestFirst ? "true" : null);
    },
  );
});

// An empty filter value selects tickets without one, so it must reach the server.
describe("Factory filtered reads", () => {
  const PROJECT = "/v1/projects/p1";

  async function requestedPath(read: () => Promise<unknown>): Promise<string> {
    vi.mocked(authenticatedFetch).mockResolvedValue(new Response("{}"));
    await read();
    const [path] = vi.mocked(authenticatedFetch).mock.calls[0]!;
    return String(path);
  }

  it.each([
    [{ group: "owner", value: "" }, null, `${PROJECT}/tickets?stage_id=open&owner=&limit=10`],
    [
      { group: "owner", value: "BuildBot" },
      "f1.a+b/c=",
      `${PROJECT}/tickets?stage_id=open&owner=BuildBot&after=f1.a%2Bb%2Fc%3D&limit=10`,
    ],
  ] as const)("lists a cell for %o after %s", async (filter, after, path) => {
    expect(await requestedPath(() => listCellTickets("p1", "open", filter, after))).toBe(path);
  });

  it("passes the caller's abort signal to each grouped read", async () => {
    vi.mocked(authenticatedFetch).mockImplementation(() => Promise.resolve(new Response("{}")));
    const { signal } = new AbortController();
    await listCellTickets("p1", "open", { group: "owner", value: "" }, null, signal);
    await listTicketLanes("p1", "owner", null, signal);
    await getTicketCounts("p1", "owner", [""], signal);
    const inits = vi.mocked(authenticatedFetch).mock.calls.map(([, init]) => init);
    expect(inits.map((init) => init?.signal)).toEqual([signal, signal, signal]);
  });

  it("repeats each counted value, keeping the empty one", async () => {
    expect(await requestedPath(() => getTicketCounts("p1", "owner", ["BuildBot", ""]))).toBe(
      `${PROJECT}/tickets/counts?group=owner&value=BuildBot&value=`,
    );
  });

  it.each([
    [null, `${PROJECT}/tickets/lanes?group=owner`],
    ["next", `${PROJECT}/tickets/lanes?group=owner&after=next`],
  ])("lists lanes after %s", async (after, path) => {
    expect(await requestedPath(() => listTicketLanes("p1", "owner", after))).toBe(path);
  });

  it.each([
    [true, ["owner"], ["owner"]],
    // Groups this board doesn't offer are ignored.
    [true, ["kind", "owner", "assignee"], ["owner"]],
    // A database whose owner ids don't compare exactly lists none.
    [true, [], []],
    // Without the exact-groups list, nothing is known to compare exactly.
    [true, undefined, []],
    [false, ["owner"], []],
    [undefined, undefined, []],
  ])("offers groupings for ticket_filters=%s and exact groups %o", (filters, exact, groupings) => {
    const settings: FactorySettings = {
      enabled: true,
      mandate: "",
      stages: { stages: [] },
      permission_level: 0,
      ticket_filters: filters,
      ticket_filter_groups: exact,
    };
    expect(ticketGroupings(settings)).toEqual(groupings);
  });
});

describe("searchTickets", () => {
  it("encodes the cursor and forwards cancellation to the request", async () => {
    const page = { object: "list", data: [], next_cursor: null };
    const controller = new AbortController();
    vi.mocked(authenticatedFetch).mockResolvedValue(new Response(JSON.stringify(page)));

    await expect(
      searchTickets("project", "login redirect", "4:cursor+part", controller.signal),
    ).resolves.toEqual(page);

    const [path, init] = vi.mocked(authenticatedFetch).mock.calls[0]!;
    const url = new URL(String(path), "https://example.test");
    expect(url.pathname).toBe("/v1/projects/project/tickets/search");
    expect(url.searchParams.get("q")).toBe("login redirect");
    expect(url.searchParams.get("after")).toBe("4:cursor+part");
    expect(init?.signal).toBe(controller.signal);
  });
});

describe("Factory file contracts", () => {
  it.each([
    ["Not Found", null],
    ["Not found", "not_found"],
  ] as const)(
    "distinguishes an unsupported route (%s, %s) from denied projects and deleted files",
    (message, code) => {
      expect(factoryFilesUnsupported(new ApiError(message, 404, code))).toBe(true);
      expect(factoryFilesUnsupported(new ApiError("Project not found", 404, "not_found"))).toBe(
        false,
      );
      expect(factoryFilesUnsupported(new ApiError("File not found", 404, "not_found"))).toBe(false);
      expect(factoryFilesUnsupported(new ApiError("Not found.", 404, "not_found"))).toBe(false);
      expect(factoryFilesUnsupported(new ApiError("Not Found", 403, "forbidden"))).toBe(false);
    },
  );
  it.each([
    [listProjectFiles, "/v1/projects/project/files"],
    [listProjectFolders, "/v1/projects/project/files/folders"],
    [
      (project: string, after: string | null) => listTicketAttachments(project, "ticket/id", after),
      "/v1/projects/project/tickets/ticket%2Fid/attachments",
    ],
    [
      (project: string, after: string | null) => listProjectFileComments(project, "file/id", after),
      "/v1/projects/project/files/file%2Fid/comments",
    ],
  ])("keeps the upstream cursor for %s", async (read, path) => {
    const page = { data: [], next_cursor: "next" };
    vi.mocked(authenticatedFetch).mockResolvedValue(new Response(JSON.stringify(page)));
    await expect(read("project", "cursor +")).resolves.toEqual(page);
    const url = new URL(
      String(vi.mocked(authenticatedFetch).mock.calls[0]![0]),
      "https://example.test",
    );
    expect(url.pathname).toBe(path);
    expect(url.searchParams.get("after")).toBe("cursor +");
  });

  it("sends upstream folder, move, comment and deletion bodies unchanged", async () => {
    vi.mocked(authenticatedFetch).mockImplementation(async () => new Response("{}"));
    await getProjectFile("project", "file/id");
    await createProjectFolder("project", "plans/design");
    await deleteProjectFolder("project", "plans/design");
    await moveProjectFile("project", "file/id", "");
    await deleteProjectFile("project", "file/id");
    await addProjectFileComment("project", "file/id", {
      body: "Review",
      start_index: 1,
      end_index: 4,
      anchor_content: null,
    });
    await updateProjectFileComment("project", "file/id", "comment/id", { status: "addressed" });
    await deleteProjectFileComment("project", "file/id", "comment/id");
    expect(
      vi
        .mocked(authenticatedFetch)
        .mock.calls.map(([path, init]) => [
          path,
          init?.method ?? "GET",
          typeof init?.body === "string" ? JSON.parse(init.body) : null,
        ]),
    ).toEqual([
      ["/v1/projects/project/files/file%2Fid", "GET", null],
      ["/v1/projects/project/files/folders", "POST", { path: "plans/design" }],
      ["/v1/projects/project/files/folders?path=plans%2Fdesign", "DELETE", null],
      ["/v1/projects/project/files/file%2Fid", "PATCH", { folder: "" }],
      ["/v1/projects/project/files/file%2Fid", "DELETE", null],
      [
        "/v1/projects/project/files/file%2Fid/comments",
        "POST",
        { body: "Review", start_index: 1, end_index: 4, anchor_content: null },
      ],
      [
        "/v1/projects/project/files/file%2Fid/comments/comment%2Fid",
        "PATCH",
        { status: "addressed" },
      ],
      ["/v1/projects/project/files/file%2Fid/comments/comment%2Fid", "DELETE", null],
    ]);
  });

  it("uploads a single project file with its folder, letting fetch set multipart headers", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(new Response("{}"));
    const file = new File(["notes"], "notes.txt", { type: "text/plain" });
    await uploadProjectFile("project", file, "design");
    const [path, init] = vi.mocked(authenticatedFetch).mock.calls[0]!;
    expect(path).toBe("/v1/projects/project/files");
    expect(init?.headers).toBeUndefined();
    expect((init!.body as FormData).get("folder")).toBe("design");
    expect((init!.body as FormData).get("file")).toBe(file);
  });

  it("preserves errors when authorized content is no longer available", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      new Response(JSON.stringify({ error: { message: "File not found", code: "not_found" } }), {
        status: 404,
      }),
    );
    await expect(
      readProjectFileContent("/v1/projects/project/files/file/content"),
    ).rejects.toMatchObject({ status: 404 });
  });
});
