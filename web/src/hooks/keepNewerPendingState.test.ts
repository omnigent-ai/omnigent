import { QueryClient } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { authenticatedFetch } from "@/lib/identity";
import type * as IdentityModule from "@/lib/identity";
import {
  currentLivenessOrder,
  noteStreamLiveness,
  resetLivenessLedgerForTests,
} from "@/lib/livenessLedger";
import { currentPendingOrder, noteStreamPendingState } from "@/lib/pendingStateLedger";
import { PINNED_LABEL_KEY } from "@/lib/sessionListCache";
import {
  type Conversation,
  type ConversationsPage,
  fetchConversationsPage,
  fetchPinnedConversations,
  fetchProjectSessionsPage,
  keepNewerPendingState,
  keepStreamedLiveness,
} from "./useConversations";

vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: vi.fn(),
}));

function row(id: string, count: number, revision?: number): Conversation {
  return {
    id,
    object: "conversation",
    title: id,
    created_at: 1,
    updated_at: 1,
    labels: {},
    permission_level: 4,
    pending_elicitations_count: count,
    ...(revision === undefined ? {} : { pending_elicitations_revision: revision }),
  } as Conversation;
}

function page(rows: Conversation[]): ConversationsPage {
  return {
    object: "list",
    data: rows,
    first_id: rows[0]?.id ?? null,
    last_id: null,
    has_more: false,
  } as ConversationsPage;
}

function streamed(id: string, count: number, revision: number) {
  noteStreamPendingState([
    { id, pending_elicitations_count: count, pending_elicitations_revision: revision },
  ]);
}

describe("keepNewerPendingState", () => {
  it("keeps a stream report that arrived after the read started and is newer", () => {
    // Read starts; then a stream frame reports the re-asked prompt; then the read returns
    // the state from before the re-ask.
    const since = 0;
    streamed("sess_newer", 1, 12);

    const result = keepNewerPendingState(page([row("sess_newer", 0, 10)]), since);

    expect(result.data[0]?.pending_elicitations_count).toBe(1);
    expect(result.data[0]?.pending_elicitations_revision).toBe(12);
  });

  it("does not keep a report from before the read started, even with a larger revision", () => {
    // A server restart resets its revisions. The cached report predates this read, so the
    // read's authoritative (lower) revision wins instead of the stale count sticking.
    streamed("sess_reset", 1, 100);
    const since = currentPendingOrder();

    const fetched = page([row("sess_reset", 0, 0)]);
    expect(keepNewerPendingState(fetched, since)).toBe(fetched);
  });

  it("keeps a fetched row whose revision is newer than the stream report", () => {
    const since = 0;
    streamed("sess_fetched", 1, 10);

    const fetched = page([row("sess_fetched", 0, 12)]);
    expect(keepNewerPendingState(fetched, since)).toBe(fetched);
  });

  it("leaves rows alone when the server sends no revision", () => {
    const since = 0;
    streamed("sess_legacy", 1, 12);

    const fetched = page([row("sess_legacy", 0)]);
    expect(keepNewerPendingState(fetched, since)).toBe(fetched);
  });

  it("keeps a stream report that arrived while the list request was in flight", async () => {
    // The request reads the drained state (count 0, revision 40). A stream report for the
    // re-asked prompt (count 1, revision 50) arrives before the response does.
    let respond: ((response: Response) => void) | undefined;
    vi.mocked(authenticatedFetch).mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          respond = resolve;
        }),
    );
    const request = fetchConversationsPage({
      queryClient: new QueryClient(),
      searchQuery: "",
      includeArchived: false,
      visibility: "mine",
      limit: 10,
    });
    expect(respond).toBeDefined();
    noteStreamPendingState([
      { id: "sess_in_flight", pending_elicitations_count: 1, pending_elicitations_revision: 50 },
    ]);
    respond!(
      new Response(
        JSON.stringify({
          object: "list",
          data: [row("sess_in_flight", 0, 40)],
          first_id: "sess_in_flight",
          last_id: "sess_in_flight",
          has_more: false,
        }),
        { status: 200 },
      ),
    );

    const fetched = await request;
    expect(fetched.data[0]?.pending_elicitations_count).toBe(1);
    expect(fetched.data[0]?.pending_elicitations_revision).toBe(50);
  });
});

describe("keepStreamedLiveness", () => {
  afterEach(() => {
    resetLivenessLedgerForTests();
  });

  function livenessRow(id: string, partial: Partial<Conversation> = {}): Conversation {
    return {
      ...row(id, 0),
      ...partial,
    };
  }

  function jsonListResponse(rows: Conversation[]): Response {
    return new Response(
      JSON.stringify({
        object: "list",
        data: rows,
        first_id: rows[0]?.id ?? null,
        last_id: rows.at(-1)?.id ?? null,
        has_more: false,
      }),
      { status: 200 },
    );
  }

  it("preserves explicit host_online: null and lets it clear a prior host_online: true", () => {
    noteStreamLiveness([{ id: "sess_local", runner_online: true, host_online: true }]);
    const sinceBeforeNull = currentLivenessOrder();
    noteStreamLiveness([{ id: "sess_local", runner_online: true, host_online: null }]);

    const omitted = keepStreamedLiveness(page([livenessRow("sess_local")]), currentLivenessOrder());
    expect(omitted.data[0]?.runner_online).toBe(true);
    expect(omitted.data[0]?.host_online).toBeNull();

    const superseded = keepStreamedLiveness(
      page([livenessRow("sess_local", { runner_online: true, host_online: true })]),
      sinceBeforeNull,
    );
    expect(superseded.data[0]?.host_online).toBeNull();
  });

  it("does not restore pre-read liveness onto a rebound runner or host", () => {
    noteStreamLiveness([
      {
        id: "sess_rebound",
        runner_online: false,
        host_online: false,
        runner_id: "runner_old",
        host_id: "host_old",
      },
    ]);
    const since = currentLivenessOrder();

    const fetched = page([
      livenessRow("sess_rebound", { runner_id: "runner_new", host_id: "host_new" }),
    ]);
    expect(keepStreamedLiveness(fetched, since)).toBe(fetched);
  });

  it("lets a stream report arriving during the read supersede response fields", () => {
    const since = currentLivenessOrder();
    noteStreamLiveness([{ id: "sess_race", runner_online: false, host_online: true }]);

    const result = keepStreamedLiveness(
      page([livenessRow("sess_race", { runner_online: true, host_online: true })]),
      since,
    );
    expect(result.data[0]?.runner_online).toBe(false);
    expect(result.data[0]?.host_online).toBe(true);
  });

  it("keeps a row the stream pushed while the list request was in flight", async () => {
    let respond: ((response: Response) => void) | undefined;
    vi.mocked(authenticatedFetch).mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          respond = resolve;
        }),
    );
    const request = fetchConversationsPage({
      queryClient: new QueryClient(),
      searchQuery: "",
      includeArchived: false,
      visibility: "mine",
      limit: 10,
    });
    noteStreamLiveness([
      { ...livenessRow("sess_pushed"), status: "idle", title: "Renamed", runner_online: true },
    ]);
    respond!(
      jsonListResponse([
        livenessRow("sess_pushed", { status: "running", title: "Old" }),
        livenessRow("sess_other", { status: "running" }),
      ]),
    );

    const fetched = await request;
    expect(fetched.data[0]).toMatchObject({ status: "idle", title: "Renamed" });
    expect(fetched.data[1]?.status).toBe("running");
  });

  it("follows pinned pages when the stream unpins a row while the first page is in flight", async () => {
    let respond: ((response: Response) => void) | undefined;
    vi.mocked(authenticatedFetch)
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            respond = resolve;
          }),
      )
      .mockResolvedValueOnce(
        jsonListResponse([livenessRow("sess_later", { labels: { [PINNED_LABEL_KEY]: "1" } })]),
      );
    const request = fetchPinnedConversations(false, 1);
    noteStreamLiveness([{ ...livenessRow("sess_unpinned"), labels: {} }]);
    respond!(
      new Response(
        JSON.stringify({
          object: "list",
          data: [livenessRow("sess_unpinned", { labels: { [PINNED_LABEL_KEY]: "2" } })],
          first_id: "sess_unpinned",
          last_id: "sess_unpinned",
          has_more: true,
        }),
        { status: 200 },
      ),
    );

    const result = await request;
    expect(result.conversations.map((c) => c.id)).toEqual(["sess_later"]);
    expect(result.filterHonored).toBe(true);
  });

  it("keeps the later runner reading when both carry runner_observed_at", () => {
    const since = currentLivenessOrder();
    noteStreamLiveness([
      {
        id: "sess_observed",
        runner_id: "runner_old",
        runner_online: false,
        runner_observed_at: 10,
      },
    ]);

    const fetched = page([
      livenessRow("sess_observed", {
        runner_id: "runner_new",
        runner_online: true,
        runner_observed_at: 20,
      }),
    ]);
    expect(keepStreamedLiveness(fetched, since).data[0]).toMatchObject({
      runner_id: "runner_new",
      runner_online: true,
      runner_observed_at: 20,
    });
  });

  it("preserves streamed liveness across main, pinned, and project-folder list fetches", async () => {
    noteStreamLiveness([
      {
        id: "sess_main",
        runner_online: false,
        host_online: true,
        runner_id: "runner_1",
        host_id: "host_1",
      },
      {
        id: "sess_pin",
        runner_online: false,
        host_online: true,
        runner_id: "runner_2",
        host_id: "host_1",
      },
      {
        id: "sess_proj",
        runner_online: false,
        host_online: true,
        runner_id: "runner_3",
        host_id: "host_1",
      },
    ]);

    function deferredFetch(): { respond: (rows: Conversation[]) => void } {
      let resolveResponse: ((response: Response) => void) | undefined;
      vi.mocked(authenticatedFetch).mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            resolveResponse = resolve;
          }),
      );
      return {
        respond: (rows) => {
          expect(resolveResponse).toBeDefined();
          resolveResponse!(jsonListResponse(rows));
        },
      };
    }

    // Each fetcher captures the liveness order before awaiting HTTP: prior reports
    // fill omitted fields, and in-flight stream updates supersede conflicting HTTP fields.
    const mainFetch = deferredFetch();
    const mainRequest = fetchConversationsPage({
      queryClient: new QueryClient(),
      searchQuery: "",
      includeArchived: false,
      visibility: "mine",
      limit: 10,
    });
    noteStreamLiveness([{ id: "sess_main_race", runner_online: false, host_online: true }]);
    mainFetch.respond([
      livenessRow("sess_main", { runner_id: "runner_1", host_id: "host_1" }),
      livenessRow("sess_main_race", { runner_online: true, host_online: true }),
    ]);
    const mainPage = await mainRequest;
    expect(mainPage.data[0]?.runner_online).toBe(false);
    expect(mainPage.data[0]?.host_online).toBe(true);
    expect(mainPage.data[1]?.runner_online).toBe(false);

    const pinFetch = deferredFetch();
    const pinRequest = fetchPinnedConversations(false, 10);
    noteStreamLiveness([{ id: "sess_pin_race", runner_online: false, host_online: true }]);
    pinFetch.respond([
      livenessRow("sess_pin", {
        runner_id: "runner_2",
        host_id: "host_1",
        labels: { [PINNED_LABEL_KEY]: "2" },
      }),
      livenessRow("sess_pin_race", {
        runner_online: true,
        host_online: true,
        labels: { [PINNED_LABEL_KEY]: "1" },
      }),
    ]);
    const pinned = await pinRequest;
    expect(pinned.conversations.find((c) => c.id === "sess_pin")).toMatchObject({
      runner_online: false,
      host_online: true,
    });
    expect(pinned.conversations.find((c) => c.id === "sess_pin_race")).toMatchObject({
      runner_online: false,
      host_online: true,
    });

    const projFetch = deferredFetch();
    const projRequest = fetchProjectSessionsPage("Alpha", new QueryClient());
    noteStreamLiveness([{ id: "sess_proj_race", runner_online: false, host_online: true }]);
    projFetch.respond([
      livenessRow("sess_proj", { runner_id: "runner_3", host_id: "host_1" }),
      livenessRow("sess_proj_race", { runner_online: true, host_online: true }),
    ]);
    const projectPage = await projRequest;
    expect(projectPage.data[0]?.runner_online).toBe(false);
    expect(projectPage.data[0]?.host_online).toBe(true);
    expect(projectPage.data[1]?.runner_online).toBe(false);
  });
});
