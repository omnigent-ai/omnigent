// Guards what a space may learn about a project's tickets: the bounded shape, owner privacy, and
// how identical reads are shared.
import { beforeEach, describe, expect, it, vi } from "vitest";

import {
  getFactorySettings,
  getTicketSummary,
  listProjectTickets,
  type Ticket,
  type TicketLabel,
} from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";
import { SpaceApiError } from "../api/spaceApi";
import { toWireError } from "./spaceBridge";
import {
  TICKET_READ_WINDOW_MS,
  createSpaceTicketReader,
  type SpaceTicketScope,
} from "./spaceTickets";

vi.mock("@/lib/factoryApi", () => ({
  getFactorySettings: vi.fn(),
  getTicketSummary: vi.fn(),
  listProjectTickets: vi.fn(),
  LEAD_IDENTITY_ID: "orchestrator",
  TICKET_LABELS_MAX: 20,
}));

const PROJECT = "project-1";
const VIEWER = "viewer@example.com";
const SCOPE = { projectId: PROJECT, viewerId: VIEWER };
const SIGNAL = new AbortController().signal;
// The Lead's stored id, which the board shows as the API's `orchestrator` role id.
const STORED_LEAD_ID = "00000000000000000000000000000001";

function ticket(overrides: Partial<Ticket> = {}): Ticket {
  return {
    id: "t1",
    number: 7,
    title: "Synthetic ticket",
    description: "Private body text that must not reach the space.",
    stage_id: "open",
    labels: [{ key: "kind", value: "bug" }],
    latest_update: null,
    requested_by: "requester@example.com",
    owner_id: "owner@example.com",
    comment_count: 4,
    last_position: 9,
    updated_at: 1_700_000_000,
    ask: null,
    ...overrides,
  };
}

function pageOf(...tickets: Ticket[]) {
  return { data: tickets, next_cursor: null };
}

function clock(start = 0) {
  let now = start;
  return { now: () => now, advance: (ms: number) => (now += ms) };
}

async function listedItems(
  reader: ReturnType<typeof createSpaceTicketReader>,
  scope: SpaceTicketScope,
  limit = 20,
) {
  const result = (await reader.read(scope, { kind: "list", limit }, SIGNAL)) as {
    items: { id: string; ownerKey: string | null; ownedByViewer: boolean }[];
  };
  return result.items;
}

beforeEach(() => {
  vi.mocked(getFactorySettings).mockReset();
  vi.mocked(getTicketSummary).mockReset();
  vi.mocked(listProjectTickets).mockReset();
});

describe("createSpaceTicketReader", () => {
  it("maps a ticket page to the overview fields only", async () => {
    vi.mocked(listProjectTickets).mockResolvedValue({
      data: [
        ticket({ ask: { reason: "question", question: "Which branch?" } }),
        ticket({ id: "t2", number: null, owner_id: null }),
      ],
      next_cursor: "next-1",
    });
    const reader = createSpaceTicketReader();

    const result = await reader.read(
      SCOPE,
      { kind: "list", limit: 2, stageId: "open", cursor: "c0" },
      SIGNAL,
    );

    expect(result).toEqual({
      items: [
        {
          id: "t1",
          number: 7,
          title: "Synthetic ticket",
          stageId: "open",
          needsInput: true,
          updatedAt: 1_700_000_000,
          assignee: null,
          ownedByViewer: false,
          ownerKey: "owner-1",
        },
        {
          id: "t2",
          number: null,
          title: "Synthetic ticket",
          stageId: "open",
          needsInput: false,
          updatedAt: 1_700_000_000,
          assignee: null,
          ownedByViewer: false,
          ownerKey: null,
        },
      ],
      nextCursor: "next-1",
    });
    expect(listProjectTickets).toHaveBeenCalledWith(PROJECT, {
      stageId: "open",
      after: "c0",
      limit: 2,
    });
    // Nothing the board holds beyond the overview reaches the frame.
    const shared = JSON.stringify(result);
    for (const leaked of ["requester@example.com", "Private body", "owner@example.com", '"kind"']) {
      expect(shared).not.toContain(leaked);
    }
  });

  it("joins the board's stages with their ticket counts in board order", async () => {
    vi.mocked(getFactorySettings).mockResolvedValue({
      enabled: true,
      mandate: "",
      permission_level: 3,
      stages: {
        stages: [
          { id: "open", name: "Open" },
          { id: "done", name: "Done", outcome: "done" },
        ],
      },
    } as Awaited<ReturnType<typeof getFactorySettings>>);
    vi.mocked(getTicketSummary).mockResolvedValue({
      stages: [{ id: "open", count: 100, more: true, complete: false }],
    } as unknown as Awaited<ReturnType<typeof getTicketSummary>>);

    const result = await createSpaceTicketReader().read(SCOPE, { kind: "summary" }, SIGNAL);

    expect(result).toEqual({
      stages: [
        { id: "open", name: "Open", outcome: null, count: 100, more: true },
        { id: "done", name: "Done", outcome: "done", count: null, more: false },
      ],
    });
    expect(getTicketSummary).toHaveBeenCalledWith(PROJECT, {});
  });

  it("shares an identical read within the window and reads again after it", async () => {
    const time = clock();
    vi.mocked(listProjectTickets).mockResolvedValue(pageOf());
    const reader = createSpaceTicketReader(time.now);
    const request = { kind: "list", limit: 20 } as const;

    await reader.read(SCOPE, request, SIGNAL);
    time.advance(TICKET_READ_WINDOW_MS - 1);
    await reader.read(SCOPE, request, SIGNAL);
    expect(listProjectTickets).toHaveBeenCalledTimes(1);

    time.advance(1);
    await reader.read(SCOPE, request, SIGNAL);
    expect(listProjectTickets).toHaveBeenCalledTimes(2);
  });

  it("shares one request between concurrent identical reads", async () => {
    vi.mocked(listProjectTickets).mockResolvedValue(pageOf());
    const reader = createSpaceTicketReader(clock().now);

    await Promise.all([
      reader.read(SCOPE, { kind: "list", limit: 20 }, SIGNAL),
      reader.read(SCOPE, { kind: "list", limit: 20 }, SIGNAL),
    ]);

    expect(listProjectTickets).toHaveBeenCalledOnce();
  });

  it("keeps sharing a read that is still running after the window has passed", async () => {
    const time = clock();
    let finish!: (page: ReturnType<typeof pageOf>) => void;
    vi.mocked(listProjectTickets).mockReturnValue(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    const reader = createSpaceTicketReader(time.now);
    const request = { kind: "list", limit: 20 } as const;

    const first = reader.read(SCOPE, request, SIGNAL);
    time.advance(TICKET_READ_WINDOW_MS + 1);
    const second = reader.read(SCOPE, request, SIGNAL);
    finish(pageOf());
    await Promise.all([first, second]);
    expect(listProjectTickets).toHaveBeenCalledOnce();

    // The window runs from when the read finished, not from when it started.
    time.advance(TICKET_READ_WINDOW_MS - 1);
    await reader.read(SCOPE, request, SIGNAL);
    expect(listProjectTickets).toHaveBeenCalledOnce();
  });

  it("keeps different reads apart and does not keep a failed read", async () => {
    vi.mocked(listProjectTickets)
      .mockRejectedValueOnce(new ApiError("Server trouble", 500, null))
      .mockResolvedValue(pageOf());
    const reader = createSpaceTicketReader(clock().now);

    await expect(reader.read(SCOPE, { kind: "list", limit: 20 }, SIGNAL)).rejects.toMatchObject({
      status: 500,
    });
    await reader.read(SCOPE, { kind: "list", limit: 20 }, SIGNAL);
    await reader.read(SCOPE, { kind: "list", limit: 20, stageId: "open" }, SIGNAL);

    expect(listProjectTickets).toHaveBeenCalledTimes(3);
  });

  it.each([
    [403, "PERMISSION_DENIED"],
    [404, "NOT_FOUND"],
    [503, "UNAVAILABLE"],
  ])("maps an HTTP %i from the ticket route to %s", async (status, code) => {
    vi.mocked(listProjectTickets).mockRejectedValue(new ApiError("Refused", status, null));

    const failure = await createSpaceTicketReader(clock().now)
      .read(SCOPE, { kind: "list", limit: 20 }, SIGNAL)
      .catch((error: unknown) => error);

    expect(failure).toBeInstanceOf(SpaceApiError);
    // The bridge maps the status to the frame's code, the same way data calls do.
    expect(toWireError(failure)).toMatchObject({ code, message: "Refused" });
  });

  it("rejects an aborted call without waiting for the shared read", async () => {
    vi.mocked(listProjectTickets).mockReturnValue(new Promise(() => {}));
    const controller = new AbortController();
    const pending = createSpaceTicketReader(clock().now).read(
      SCOPE,
      { kind: "list", limit: 20 },
      controller.signal,
    );

    controller.abort();

    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
  });
});

describe("ticket assignee", () => {
  async function assigneeOf(labels: TicketLabel[]): Promise<unknown> {
    vi.mocked(listProjectTickets).mockResolvedValue(pageOf(ticket({ labels })));
    const result = (await createSpaceTicketReader(clock().now).read(
      SCOPE,
      { kind: "list", limit: 20 },
      SIGNAL,
    )) as { items: { assignee: unknown }[] };
    return result.items[0].assignee;
  }

  it("names the role a ticket is assigned to, by its role id and label value", async () => {
    expect(
      await assigneeOf([{ key: "assignee", value: "Reviewer", identity_id: "reviewer-role" }]),
    ).toEqual({ id: "reviewer-role", name: "Reviewer" });
  });

  it("shows the Lead's stored id as the API's orchestrator role", async () => {
    expect(
      await assigneeOf([{ key: "assignee", value: "Lead", identity_id: STORED_LEAD_ID }]),
    ).toEqual({ id: "orchestrator", name: "Lead" });
  });

  it("shares no assignee for free text, which may be a person's email", async () => {
    expect(await assigneeOf([{ key: "assignee", value: "ann@example.com" }])).toBeNull();
  });

  it("shares no assignee for a removed role", async () => {
    expect(
      await assigneeOf([
        { key: "assignee", value: "Reviewer", identity_id: "reviewer-role", removed: true },
      ]),
    ).toBeNull();
  });

  it("still names a retired role, which the ticket remains assigned to", async () => {
    expect(
      await assigneeOf([
        { key: "assignee", value: "Reviewer", identity_id: "reviewer-role", retired: true },
      ]),
    ).toEqual({ id: "reviewer-role", name: "Reviewer" });
  });
});

describe("ownership", () => {
  it("marks tickets the viewer owns, and only those", async () => {
    vi.mocked(listProjectTickets).mockResolvedValue(
      pageOf(
        ticket({ id: "mine", owner_id: VIEWER }),
        ticket({ id: "theirs", owner_id: "other@example.com" }),
        ticket({ id: "none", owner_id: null }),
      ),
    );

    const items = await listedItems(createSpaceTicketReader(clock().now), SCOPE);

    expect(items.map((item) => [item.id, item.ownedByViewer])).toEqual([
      ["mine", true],
      ["theirs", false],
      ["none", false],
    ]);
  });

  it("reports false for everything while the viewer is unknown", async () => {
    vi.mocked(listProjectTickets).mockResolvedValue(
      pageOf(ticket({ owner_id: VIEWER }), ticket({ id: "t2", owner_id: null })),
    );

    const items = await listedItems(createSpaceTicketReader(clock().now), {
      projectId: PROJECT,
      viewerId: null,
    });

    expect(items.map((item) => item.ownedByViewer)).toEqual([false, false]);
  });

  it("reports false when an older server omits the owner", async () => {
    const withoutOwner: Partial<Ticket> = ticket({ owner_id: VIEWER });
    delete withoutOwner.owner_id;
    vi.mocked(listProjectTickets).mockResolvedValue(pageOf(withoutOwner as Ticket));

    const items = await listedItems(createSpaceTicketReader(clock().now), SCOPE);

    expect(items).toEqual([expect.objectContaining({ ownedByViewer: false, ownerKey: null })]);
  });

  it("gives each owner one key that is stable across pages and reads, and never the owner id", async () => {
    const reader = createSpaceTicketReader(clock().now);
    vi.mocked(listProjectTickets)
      .mockResolvedValueOnce({
        data: [
          ticket({ id: "a1", owner_id: "ann@example.com" }),
          ticket({ id: "b1", owner_id: "bo@example.com" }),
        ],
        next_cursor: "page-2",
      })
      .mockResolvedValueOnce(
        pageOf(
          ticket({ id: "a2", owner_id: "ann@example.com" }),
          ticket({ id: "n1", owner_id: null }),
        ),
      );

    const first = await listedItems(reader, SCOPE, 2);
    // The second page follows the first page's cursor with the same limit.
    const secondPage = (await reader.read(
      SCOPE,
      { kind: "list", limit: 2, cursor: "page-2" },
      SIGNAL,
    )) as { items: { id: string; ownerKey: string | null }[] };
    const second = secondPage.items;
    expect(listProjectTickets).toHaveBeenLastCalledWith(PROJECT, {
      stageId: undefined,
      after: "page-2",
      limit: 2,
    });
    // A repeated read inside the window answers the same keys as the first.
    const repeated = await listedItems(reader, SCOPE, 2);

    const keyOf = (items: { id: string; ownerKey: string | null }[], id: string) =>
      items.find((item) => item.id === id)?.ownerKey;
    const annKey = keyOf(first, "a1");
    const boKey = keyOf(first, "b1");
    expect(annKey).toEqual(expect.any(String));
    expect(boKey).toEqual(expect.any(String));
    expect(boKey).not.toBe(annKey);
    expect(keyOf(second, "a2")).toBe(annKey);
    expect(keyOf(second, "n1")).toBeNull();
    expect(keyOf(repeated, "b1")).toBe(boKey);
    for (const item of [...first, ...second]) {
      expect(item.ownerKey ?? "").not.toMatch(/ann|bo@|example/);
    }
  });

  it("keeps owner keys apart between projects", async () => {
    const reader = createSpaceTicketReader(clock().now);
    const owners = (...ids: string[]) =>
      pageOf(...ids.map((owner_id, index) => ticket({ id: `t${index}`, owner_id })));
    vi.mocked(listProjectTickets)
      .mockResolvedValueOnce(owners("ann@example.com", "bo@example.com"))
      .mockResolvedValueOnce(owners("bo@example.com", "ann@example.com"));

    const inFirst = await listedItems(reader, { projectId: "project-1", viewerId: VIEWER });
    const inSecond = await listedItems(reader, { projectId: "project-2", viewerId: VIEWER });

    // Each project keys its owners in the order it met them, so the same person is keyed
    // differently in the two: a key from one project says nothing about the other.
    const keys = (items: typeof inFirst) => items.map((item) => item.ownerKey);
    expect(keys(inSecond)).toEqual(keys(inFirst));
    expect(inSecond[0].ownerKey).not.toBe(inFirst[1].ownerKey);
  });
});
