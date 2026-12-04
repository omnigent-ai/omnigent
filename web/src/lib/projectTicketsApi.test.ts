import { afterEach, expect, it, vi } from "vitest";
import {
  DEFAULT_TICKET_STAGES,
  activityCovers,
  createTicket,
  getTicket,
  getTicketSummary,
  getProjectFile,
  getPushPrefix,
  getTicketCreationSummary,
  getTicketStages,
  labelChanges,
  listTickets,
  parseTicketNumber,
  setTicketSessionInvolvement,
  isCancelledStage,
  ticketEventStage,
  ticketNumberLabel,
  ticketNumberPath,
  ticketResponseSession,
  updateTicket,
  updateTicketStages,
  type TicketEvent,
} from "./projectTicketsApi";

afterEach(() => vi.unstubAllGlobals());

const event: TicketEvent = {
  id: "event",
  ticket_id: "ticket",
  position: 0,
  kind: "updated",
  user_id: null,
  session_id: null,
  agent_id: null,
  payload: {},
  created_at: 1000,
};

it("reads the project-wide response summary without fetching board pages", async () => {
  const summary = { needs_response_count: 4, is_complete: true };
  const fetchMock = vi.fn(async () => new Response(JSON.stringify(summary)));
  vi.stubGlobal("fetch", fetchMock);
  expect(await getTicketSummary("project one")).toEqual(summary);
  expect(fetchMock).toHaveBeenCalledOnce();
  expect(fetchMock).toHaveBeenCalledWith(
    "/v1/projects/project%20one/tickets/summary",
    expect.objectContaining({ method: "GET" }),
  );
});

it("asks the summary to count tickets created after the viewer's seen marker", async () => {
  const fetchMock = vi.fn(async () => new Response(JSON.stringify({ created_after_count: 2 })));
  vi.stubGlobal("fetch", fetchMock);
  expect((await getTicketCreationSummary("p", 1700)).created_after_count).toBe(2);
  expect(fetchMock).toHaveBeenCalledWith(
    "/v1/projects/p/tickets/summary?responses=false&created_after=1700",
    expect.objectContaining({ method: "GET" }),
  );
});

it.each([{ labels: [] }, { labels: [{ key: "needs-human", value: "approval" }, { key: "area" }] }])(
  "uses labels for ticket creation and replacement: %j",
  async ({ labels }) => {
    const ticket = { id: "ticket", stage_id: "open", labels };
    const fetchMock = vi.fn(async () => new Response(JSON.stringify(ticket)));
    vi.stubGlobal("fetch", fetchMock);
    expect(await createTicket("project", { title: "Work", labels })).toEqual(ticket);
    expect(await updateTicket("project", "ticket", { labels })).toEqual(ticket);
    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      "/v1/projects/project/tickets",
      expect.objectContaining({ method: "POST", body: JSON.stringify({ title: "Work", labels }) }),
    );
    expect(fetchMock).toHaveBeenNthCalledWith(
      2,
      "/v1/projects/project/tickets/ticket",
      expect.objectContaining({ method: "PATCH", body: JSON.stringify({ labels }) }),
    );
  },
);

it.each(["Planning the approach", ""])(
  "sends involvement, including an explicit clear (%s)",
  async (involvement) => {
    const fetchMock = vi
      .fn()
      .mockResolvedValue(new Response(JSON.stringify({ id: "ticket", stage_id: "investigating" })));
    vi.stubGlobal("fetch", fetchMock);
    expect(
      await setTicketSessionInvolvement("project one", "ticket", "worker", involvement),
    ).toEqual({ id: "ticket", stage_id: "investigating" });
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/projects/project%20one/tickets/ticket/sessions");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({
      session_id: "worker",
      action: "attach",
      involvement,
    });
  },
);

it("reads real stage definitions and saves configuration with removal destinations", async () => {
  const configuration = {
    ...DEFAULT_TICKET_STAGES,
    stages: DEFAULT_TICKET_STAGES.stages.map((stage) => ({
      ...stage,
      color: "purple" as const,
      icon: "search" as const,
    })),
    occupied_stage_ids: ["planning"],
  };
  const fetchMock = vi
    .fn()
    .mockImplementation(async () => new Response(JSON.stringify(configuration)));
  vi.stubGlobal("fetch", fetchMock);
  expect(await getTicketStages("project one", true)).toEqual(configuration);
  const changes = {
    stages: configuration.stages.filter((stage) => stage.id !== "planning"),
    initial_stage_id: "in_progress",
    moves: { planning: "in_progress" },
  };
  await updateTicketStages("project one", changes);
  expect(fetchMock.mock.calls[0][0]).toBe(
    "/v1/projects/project%20one/tickets/stages?include_usage=true",
  );
  const [url, init] = fetchMock.mock.calls[1] as [string, RequestInit];
  expect(url).toBe("/v1/projects/project%20one/tickets/stages");
  expect(init.method).toBe("PUT");
  expect(JSON.parse(init.body as string)).toEqual(changes);
});

it.each([false, true])(
  "adapts list and update stage fields only for older servers (legacy=%s)",
  async (legacy) => {
    const wireTicket = {
      id: "ticket",
      ...(legacy ? { status: "planning" } : { stage_id: "investigating" }),
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(JSON.stringify({ data: [wireTicket], has_more: false, last_id: "ticket" })),
      )
      .mockResolvedValueOnce(new Response(JSON.stringify(wireTicket)))
      .mockResolvedValueOnce(new Response(JSON.stringify(wireTicket)));
    vi.stubGlobal("fetch", fetchMock);
    const stageId = legacy ? "planning" : "investigating";
    expect(
      (await listTickets("project", { stage_id: stageId, after: "previous", legacy })).data[0]
        .stage_id,
    ).toBe(stageId);
    expect(fetchMock.mock.calls[0][0]).toBe(
      `/v1/projects/project/tickets?limit=50&${legacy ? "status" : "stage_id"}=${stageId}&after=previous`,
    );
    expect(
      (
        await updateTicket(
          "project",
          "ticket",
          { stage_id: stageId, description: "Saved approach" },
          legacy,
        )
      ).stage_id,
    ).toBe(stageId);
    const [, init] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      [legacy ? "status" : "stage_id"]: stageId,
      description: "Saved approach",
    });
    expect((await getTicket("project", "ticket")).stage_id).toBe(stageId);
  },
);

it("rejects a ticket without any stage instead of silently assigning a default", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ id: "ticket" }))));
  await expect(getTicket("project", "ticket")).rejects.toThrow("without a stage");
});

it.each([
  {
    payload: {
      stage: { id: "removed", name: "Former stage", is_complete: true },
      changes: { stage_id: "removed" },
    },
    name: "Former stage",
    complete: true,
  },
  { payload: { changes: { status: "done" } }, name: "Done", complete: true },
  { payload: { changes: { stage_id: "unknown" } }, name: "unknown", complete: false },
])("reads immutable or legacy stage history: $name", ({ payload, name, complete }) => {
  expect(ticketEventStage({ ...event, payload })).toMatchObject({
    name,
    is_complete: complete,
  });
});

it("keeps a cancelled end stage's outcome from history", () => {
  const payload = {
    stage: { id: "cancelled", name: "Cancelled", is_complete: true, outcome: "cancelled" },
    changes: { stage_id: "cancelled" },
  };
  const stage = ticketEventStage({ ...event, payload });
  expect(stage).toMatchObject({ is_complete: true, outcome: "cancelled" });
  expect(isCancelledStage(stage ?? undefined)).toBe(true);
});

it("does not invent a stage for unrelated activity", () => {
  expect(
    ticketEventStage({ ...event, payload: { changes: { plan: "Review the design" } } }),
  ).toBeNull();
});

it("attributes an unresolved response request without letting unrelated edits steal it", () => {
  const labels = [{ key: "needs-human", value: "Repro details" }];
  const ticket = { labels, updated_at: 1000 };
  const created: TicketEvent = { ...event, kind: "created", payload: { labels: [] } };
  const request: TicketEvent = {
    ...event,
    position: 1,
    session_id: "worker",
    payload: { changes: { labels } },
  };
  const events: TicketEvent[] = [
    created,
    request,
    {
      ...event,
      position: 2,
      session_id: "coordinator",
      payload: { changes: { labels: [...labels, { key: "area", value: "mobile" }] } },
    },
    { ...event, position: 3, payload: { changes: { stage_id: "review" } } },
    { ...event, position: 4, kind: "comment", payload: { text: "I approve" } },
  ];
  expect(ticketResponseSession(ticket, events, true)).toBe("worker");
  expect(ticketResponseSession({ ...ticket, labels: [] }, events, true)).toBeNull();

  const resolution: TicketEvent = {
    ...event,
    position: 5,
    payload: { changes: { labels: [] } },
  };
  events.push(resolution);
  expect(ticketResponseSession(ticket, events, true)).toBeNull();
  events.push({ ...request, position: 6, session_id: "reviewer" });
  expect(ticketResponseSession(ticket, events, true)).toBe("reviewer");
  events.push({ ...resolution, position: 7 }, { ...request, position: 8, session_id: null });
  expect(ticketResponseSession(ticket, events, true)).toBeNull();
});

it("does not attribute a response from incomplete, failed-to-catch-up or mismatched history", () => {
  const labels = [{ key: "needs-human" }];
  const ticket = { labels, updated_at: 1000 };
  const events: TicketEvent[] = [
    { ...event, kind: "created", session_id: "worker", payload: { labels } },
  ];
  expect(ticketResponseSession(ticket, events, true)).toBe("worker");
  expect(ticketResponseSession(ticket, [], true)).toBeNull();
  // Older pages haven't loaded yet.
  expect(ticketResponseSession(ticket, events, false)).toBeNull();
  expect(ticketResponseSession(ticket, [{ ...events[0], position: 10 }], true)).toBeNull();
  expect(ticketResponseSession({ ...ticket, updated_at: 1001 }, events, true)).toBeNull();
  expect(
    ticketResponseSession(
      { ...ticket, labels: [{ key: "needs-human", value: "New question" }] },
      events,
      true,
    ),
  ).toBeNull();
});

it("knows when activity loaded newest first reaches back to a position", () => {
  const loaded: TicketEvent[] = [
    { ...event, position: 40 },
    { ...event, position: 41 },
  ];
  expect(activityCovers(loaded, false, 40)).toBe(true);
  expect(activityCovers(loaded, false, 45)).toBe(true);
  expect(activityCovers(loaded, false, 39)).toBe(false);
  // Once the whole history is loaded, any position is covered.
  expect(activityCovers(loaded, true, 3)).toBe(true);
  expect(activityCovers([], false, 0)).toBe(false);
  // Loaded oldest first, the newest loaded event must reach the position.
  expect(activityCovers(loaded, false, 41, false)).toBe(true);
  expect(activityCovers(loaded, false, 42, false)).toBe(false);
  expect(activityCovers(loaded, false, 3, false)).toBe(true);
});

it("turns a label editor's new list into adds and removes against the old one", () => {
  const before = [
    { key: "kind", value: "fix" },
    { key: "needs-human" },
    { key: "risk", value: "a" },
  ];
  const after = [{ key: "kind", value: "ux" }, { key: "risk", value: "a" }, { key: "risk-ok" }];
  expect(labelChanges(before, after)).toEqual({
    add_labels: [{ key: "kind", value: "ux" }, { key: "risk-ok" }],
    remove_labels: ["needs-human"],
  });
  // A null and a missing value are the same label, so nothing is resent.
  expect(labelChanges([{ key: "x", value: null }], [{ key: "x" }])).toEqual({
    add_labels: [],
    remove_labels: [],
  });
});

it("reads ticket numbers in every written form and writes them as T-412", () => {
  expect(ticketNumberLabel(412)).toBe("T-412");
  expect(ticketNumberPath(412)).toBe("/tickets/T-412");
  for (const written of ["T-412", "t-412", "T412", "#412", "412", " 412 "])
    expect(parseTicketNumber(written)).toBe(412);
  // A hex ID, zero, a negative, text and an oversized number aren't ticket numbers.
  for (const other of [
    "0123456789abcdef0123456789abcdef",
    "0",
    "T-0",
    "-412",
    "T-",
    "1".repeat(16),
  ])
    expect(parseTicketNumber(other)).toBeNull();
});

function conflict(message: string): Response {
  return new Response(JSON.stringify({ error: { code: "conflict", message } }), { status: 409 });
}

it("reads no push-prefix report without the feature or where landing can't work", async () => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response("{}", { status: 404 })),
  );
  expect(await getPushPrefix("p")).toBeNull();
  const unavailable =
    "The landing checkout `/app/site` isn't a worktree of this server's repository (`/src`).";
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => conflict(unavailable)),
  );
  expect(await getPushPrefix("p")).toBeNull();
});

it.each([
  "`origin/main` doesn't exist in the landing checkout: fetch it first",
  "Couldn't read the landing branch: index.lock exists",
])("keeps a passing push-prefix refusal an error to retry (%s)", async (message) => {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => conflict(message)),
  );
  await expect(getPushPrefix("p")).rejects.toThrow(message);
});

it("never fetches a URL outside the app as a project file", async () => {
  const fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
  await expect(getProjectFile("https://git.example.com/org/repo/pull/42")).rejects.toThrow(
    "Not a project file",
  );
  expect(fetchMock).not.toHaveBeenCalled();
});
