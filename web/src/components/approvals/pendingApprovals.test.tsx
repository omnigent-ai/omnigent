// Guards pending prompt refresh, answer recovery and the shared sidebar count.

import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useEffect, type ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Conversation } from "@/hooks/useConversations";
import { type InboxItem, collectInboxItems } from "@/lib/inbox";
import {
  applyLocalElicitationResolutions,
  observeSessionPendingCounts,
  resetLocalElicitationResolutionsForTests,
  useLocalElicitationResolutions,
} from "@/lib/localElicitationResolutions";
import { TooltipProvider } from "@/components/ui/tooltip";
import {
  askUserQuestionSignature,
  clearAskUserQuestionDraft,
  getAskUserQuestionDraft,
} from "@/lib/askUserQuestionDrafts";
import { LEVEL_EDIT } from "@/lib/permissionsApi";

import {
  PendingApprovalCard,
  pendingSnapshotRefetchDelayMs,
  useApprovalVerdicts,
  usePendingApprovalItems,
} from "./pendingApprovals";

const network = vi.fn<typeof fetch>();

function sessionResponse(pending: unknown[] = []): Response {
  return new Response(
    JSON.stringify({
      id: "sess_1",
      status: "idle",
      labels: {},
      items: [],
      pending_elicitations: pending,
    }),
    { headers: { "Content-Type": "application/json" } },
  );
}

beforeEach(() => {
  network.mockReset();
  network.mockImplementation(async () => sessionResponse());
  vi.stubGlobal("fetch", network);
});

function conversation(): Conversation {
  return {
    id: "sess_1",
    title: "Deploy check",
    updated_at: 1_700_000_000,
    created_at: 1_700_000_000,
    pending_elicitations_count: 1,
    permission_level: LEVEL_EDIT,
  } as Conversation;
}

/** One waiting prompt under `elicitationId`, asking about `message`. */
function promptItems(elicitationId: string, message: string): InboxItem[] {
  return collectInboxItems([
    {
      row: conversation(),
      pendingElicitations: [
        { elicitation_id: elicitationId, params: { message, mode: "form", requested_schema: {} } },
      ],
    },
  ]);
}

const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>
);

/** A promise the test settles by hand, to land a late rejection. */
function deferred() {
  let reject!: (error: unknown) => void;
  const promise = new Promise<Response>((_resolve, fail) => {
    reject = fail;
  });
  return { promise, reject };
}

afterEach(() => {
  cleanup();
  resetLocalElicitationResolutionsForTests();
  clearAskUserQuestionDraft("eli_question");
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("usePendingApprovalItems — unsettled snapshot re-reads", () => {
  it("doubles the delay from 1 s and caps it at 15 s", () => {
    const delays = [1, 2, 3, 4, 5, 6, 10].map(pendingSnapshotRefetchDelayMs);
    expect(delays).toEqual([1000, 2000, 4000, 8000, 15_000, 15_000, 15_000]);
  });

  it("backs off re-reading a snapshot that still lists no prompts", async () => {
    vi.useFakeTimers();
    renderHook(() => usePendingApprovalItems([conversation()]), { wrapper });
    const reads = () => network.mock.calls.length;

    await vi.advanceTimersByTimeAsync(0);
    expect(reads()).toBe(1);
    // Re-reads land 1 s, 2 s, 4 s and 8 s apart, then every 15 s.
    await vi.advanceTimersByTimeAsync(1000);
    expect(reads()).toBe(2);
    await vi.advanceTimersByTimeAsync(2000);
    expect(reads()).toBe(3);
    await vi.advanceTimersByTimeAsync(4000);
    expect(reads()).toBe(4);
    await vi.advanceTimersByTimeAsync(8000);
    expect(reads()).toBe(5);
    await vi.advanceTimersByTimeAsync(14_999);
    expect(reads()).toBe(5);
    await vi.advanceTimersByTimeAsync(1);
    expect(reads()).toBe(6);
  });

  it("restarts at 1 s when the session row changes", async () => {
    vi.useFakeTimers();
    // One client across rerenders, so only the row change can reset the schedule.
    const queryClient = new QueryClient();
    const { rerender } = renderHook(({ rows }) => usePendingApprovalItems(rows), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
      ),
      initialProps: { rows: [conversation()] },
    });
    const reads = () => network.mock.calls.length;
    // Reads at 0, 1 s and 3 s; the next is 4 s away.
    await vi.advanceTimersByTimeAsync(3000);
    expect(reads()).toBe(3);

    // An unchanged row keeps the current delay.
    rerender({ rows: [conversation()] });
    await vi.advanceTimersByTimeAsync(1000);
    expect(reads()).toBe(3);

    rerender({ rows: [{ ...conversation(), updated_at: 1_700_000_001 }] });
    await vi.advanceTimersByTimeAsync(0);
    expect(reads()).toBe(4);
    await vi.advanceTimersByTimeAsync(1000);
    expect(reads()).toBe(5);
  });
});

describe("usePendingApprovalItems — a session deleted after the list call", () => {
  const rows = ["sess_gone", "sess_live"].map((id) => ({ ...conversation(), id }) as Conversation);

  it("skips the 404 row and still loads the others", async () => {
    vi.mocked(sessionsApi.getSession).mockImplementation(async (id) => {
      if (id === "sess_gone") throw new sessionsApi.ApiError("Not found", 404, null);
      return {
        id,
        pendingElicitations: [
          {
            elicitation_id: "eli_1",
            params: { message: "Run it", mode: "form", requested_schema: {} },
          },
        ],
      } as never;
    });
    const { result } = renderHook(() => usePendingApprovalItems(rows), { wrapper });
    await waitFor(() =>
      expect(result.current.snapshotQueries.every((query) => query.isSuccess)).toBe(true),
    );
    expect(result.current.items.map((item) => item.row.id)).toEqual(["sess_live"]);
  });

  it("still surfaces other errors", async () => {
    vi.mocked(sessionsApi.getSession).mockRejectedValue(
      new sessionsApi.ApiError("Boom", 500, null),
    );
    const { result } = renderHook(() => usePendingApprovalItems(rows.slice(0, 1)), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider
          client={new QueryClient({ defaultOptions: { queries: { retryDelay: 0 } } })}
        >
          {children}
        </QueryClientProvider>
      ),
    });
    await waitFor(() => expect(result.current.snapshotQueries[0]?.isError).toBe(true));
  });
});

describe("useApprovalVerdicts — send failures belong to their request", () => {
  it("keeps the inbox row, sidebar count and question draft pending after a competing 409", async () => {
    const rows = [conversation()];
    const questions = [{ question: "Pick a region", options: [], multiSelect: false }];
    const signature = askUserQuestionSignature(questions);
    const pending = [
      {
        elicitation_id: "eli_question",
        params: {
          mode: "form",
          message: "Choose a region",
          ask_user_question: { questions },
        },
      },
    ];
    let finish!: (response: Response) => void;
    let reads = 0;
    network.mockImplementation(async (input, init) => {
      const path = new URL(String(input), "http://localhost").pathname;
      if (init?.method === "POST") {
        expect(path).toBe("/v1/sessions/sess_1/elicitations/eli_question/resolve");
        return new Promise<Response>((resolve) => {
          finish = resolve;
        });
      }
      expect(path).toBe("/v1/sessions/sess_1");
      reads++;
      return sessionResponse(pending);
    });

    function Inbox() {
      const held = useLocalElicitationResolutions();
      useEffect(() => observeSessionPendingCounts(rows), []);
      const { items, snapshotQueries } = usePendingApprovalItems(rows);
      const { verdictFor, failureFor, makeSubmit } = useApprovalVerdicts(
        items,
        snapshotQueries.map((query) => query.dataUpdatedAt).join(":"),
      );
      const sidebarRows = applyLocalElicitationResolutions(rows, held);
      return (
        <>
          <output aria-label="Sidebar pending count">
            {sidebarRows[0]!.pending_elicitations_count}
          </output>
          <ul aria-label="Pending inbox">
            {items.map((item) => (
              <li key={item.elicitation.elicitationId}>
                <PendingApprovalCard
                  item={item}
                  verdict={verdictFor(item)}
                  sendFailure={failureFor(item)}
                  onSubmit={makeSubmit(item)}
                />
              </li>
            ))}
          </ul>
        </>
      );
    }

    const queryClient = new QueryClient();
    render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>
          <TooltipProvider>
            <Inbox />
          </TooltipProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    );
    fireEvent.change(await screen.findByTestId("ask-user-question-custom-input"), {
      target: { value: "eu-west" },
    });
    const draft = getAskUserQuestionDraft("eli_question", signature);
    expect(draft?.customInputs["Pick a region"]).toBe("eu-west");
    expect(reads).toBe(1);
    fireEvent.click(screen.getByRole("button", { name: "Submit" }));
    expect(screen.getByLabelText("Sidebar pending count")).toHaveTextContent("0");

    await act(async () => {
      finish(
        new Response(JSON.stringify({ error: { code: "parent_answer_in_flight" } }), {
          status: 409,
          headers: { "Content-Type": "application/json", "Retry-After": "2" },
        }),
      );
    });

    expect(await screen.findByRole("button", { name: "Retry" })).toBeEnabled();
    expect(screen.getByTestId("approval-send-failure")).toHaveTextContent(
      "Another answer to this prompt is being delivered. Reload if it's still pending.",
    );
    expect(screen.queryByText("Not sent. Couldn't send.")).not.toBeInTheDocument();
    expect(screen.getByRole("list", { name: "Pending inbox" })).toHaveTextContent("Pick a region");
    expect(screen.getByLabelText("Sidebar pending count")).toHaveTextContent("1");
    expect(screen.getByTestId("ask-user-question-custom-input")).toHaveValue("eu-west");
    expect(getAskUserQuestionDraft("eli_question", signature)).toEqual(draft);
    await waitFor(() => expect(reads).toBeGreaterThanOrEqual(2));
    queryClient.clear();
  });

  it("shows a failed send for its own request and not for a request that reuses its prompt id", async () => {
    const first = promptItems("eli_1", "Run command A");
    const second = promptItems("eli_1", "Run command B");
    network.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    const { result, rerender } = renderHook(
      ({ items }: { items: InboxItem[] }) => useApprovalVerdicts(items, "1"),
      { initialProps: { items: first }, wrapper },
    );

    await act(async () => {
      result.current.makeSubmit(first[0]!)("eli_1", "accept");
    });
    await waitFor(() => expect(result.current.failureFor(first[0]!)).not.toBeNull());

    rerender({ items: second });
    expect(result.current.failureFor(second[0]!)).toBeNull();
  });

  it("drops a late rejection for a prompt id that now names a different request", async () => {
    const first = promptItems("eli_1", "Run command A");
    const second = promptItems("eli_1", "Run command B");
    const late = deferred();
    network.mockReturnValueOnce(late.promise);
    const { result, rerender } = renderHook(
      ({ items }: { items: InboxItem[] }) => useApprovalVerdicts(items, "1"),
      { initialProps: { items: first }, wrapper },
    );

    await act(async () => {
      result.current.makeSubmit(first[0]!)("eli_1", "accept");
    });
    rerender({ items: second });
    await act(async () => {
      late.reject(new TypeError("Failed to fetch"));
    });

    expect(result.current.failureFor(second[0]!)).toBeNull();
    expect(result.current.failureFor(first[0]!)).toBeNull();
  });

  it("still shows a late rejection for the request that was sent", async () => {
    const first = promptItems("eli_1", "Run command A");
    const late = deferred();
    network.mockReturnValueOnce(late.promise);
    const { result } = renderHook(
      ({ items }: { items: InboxItem[] }) => useApprovalVerdicts(items, "1"),
      { initialProps: { items: first }, wrapper },
    );

    await act(async () => {
      result.current.makeSubmit(first[0]!)("eli_1", "accept");
    });
    await act(async () => {
      late.reject(new TypeError("Failed to fetch"));
    });

    expect(result.current.failureFor(first[0]!)).toMatchObject({ reason: "offline" });
  });
});
