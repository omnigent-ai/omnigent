import { QueryClient } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { authenticatedFetch } from "@/lib/identity";
import type * as IdentityModule from "@/lib/identity";
import {
  currentLivenessOrder,
  forgetStreamLiveness,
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

  it("fills omitted runner_online and host_online from a prior stream report", () => {
    noteStreamLiveness([
      {
        id: "sess_asleep",
        runner_online: false,
        host_online: true,
        runner_id: "runner_1",
        host_id: "host_1",
      },
    ]);
    const since = currentLivenessOrder();

    const result = keepStreamedLiveness(
      page([livenessRow("sess_asleep", { runner_id: "runner_1", host_id: "host_1" })]),
      since,
    );

    expect(result.data[0]?.runner_online).toBe(false);
    expect(result.data[0]?.host_online).toBe(true);
  });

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

  it("drops forgotten sessions so removed rows do not keep stale liveness", () => {
    noteStreamLiveness([{ id: "sess_removed", runner_online: false, host_online: true }]);
    forgetStreamLiveness(["sess_removed"]);

    const fetched = page([livenessRow("sess_removed")]);
    expect(keepStreamedLiveness(fetched, 0)).toBe(fetched);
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

    vi.mocked(authenticatedFetch).mockResolvedValueOnce(
      jsonListResponse([livenessRow("sess_main", { runner_id: "runner_1", host_id: "host_1" })]),
    );
    const mainPage = await fetchConversationsPage({
      queryClient: new QueryClient(),
      searchQuery: "",
      includeArchived: false,
      visibility: "mine",
      limit: 10,
    });
    expect(mainPage.data[0]?.runner_online).toBe(false);
    expect(mainPage.data[0]?.host_online).toBe(true);

    vi.mocked(authenticatedFetch).mockResolvedValueOnce(
      jsonListResponse([
        livenessRow("sess_pin", {
          runner_id: "runner_2",
          host_id: "host_1",
          labels: { [PINNED_LABEL_KEY]: "1" },
        }),
      ]),
    );
    const pinned = await fetchPinnedConversations(false, 10);
    expect(pinned.conversations[0]?.runner_online).toBe(false);
    expect(pinned.conversations[0]?.host_online).toBe(true);

    vi.mocked(authenticatedFetch).mockResolvedValueOnce(
      jsonListResponse([livenessRow("sess_proj", { runner_id: "runner_3", host_id: "host_1" })]),
    );
    const projectPage = await fetchProjectSessionsPage("Alpha");
    expect(projectPage.data[0]?.runner_online).toBe(false);
    expect(projectPage.data[0]?.host_online).toBe(true);
  });
});
