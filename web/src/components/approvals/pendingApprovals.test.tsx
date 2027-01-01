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
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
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

const regionQuestions = [{ question: "Pick a region", options: [], multiSelect: false }];
const regionPrompt = {
  elicitation_id: "eli_question",
  params: {
    mode: "form",
    message: "Choose a region",
    ask_user_question: { questions: regionQuestions },
  },
};

/** The Inbox's cards and sidebar count, for the rows `readList` returns as the conversation list. */
function renderInbox(readList: () => Promise<Conversation[]>): QueryClient {
  function Inbox() {
    const held = useLocalElicitationResolutions();
    const { data: rows = [] } = useQuery({ queryKey: ["conversations"], queryFn: readList });
    useEffect(() => observeSessionPendingCounts(rows), [rows]);
    const { items, snapshotQueries } = usePendingApprovalItems(rows);
    const { verdictFor, failureFor, makeSubmit } = useApprovalVerdicts(
      items,
      snapshotQueries.map((query) => query.dataUpdatedAt).join(":"),
    );
    const sidebarRows = applyLocalElicitationResolutions(rows, held);
    return (
      <>
        <output aria-label="Sidebar pending count">
          {sidebarRows[0]?.pending_elicitations_count}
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
  return queryClient;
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

describe("useApprovalVerdicts — send failures belong to their request", () => {
  it("keeps the inbox row, sidebar count and question draft pending after a competing 409", async () => {
    const signature = askUserQuestionSignature(regionQuestions);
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
      return sessionResponse([regionPrompt]);
    });

    const queryClient = renderInbox(async () => [conversation()]);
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

  describe("an answer the server refused because the prompt expired", () => {
    /**
     * Answers the region question and has the server refuse it as expired while the list still
     * counts the prompt. Resolve `snapshotAgain` with what the session's next read lists.
     */
    async function answerAfterExpiry() {
      let posts = 0;
      let reads = 0;
      let listReads = 0;
      let outcomesShown: string | null = null;
      let snapshotAgain!: (pending: unknown[]) => void;
      network.mockImplementation(async (_input, init) => {
        if (init?.method === "POST") {
          posts++;
          // Without the outcomes header the server acknowledges an expired answer as sent.
          outcomesShown = new Headers(init.headers).get("X-Omnigent-Elicitation-Outcomes");
          return new Response(JSON.stringify({ error: { code: "elicitation_expired" } }), {
            status: 409,
            headers: { "Content-Type": "application/json" },
          });
        }
        reads++;
        if (reads === 1) return sessionResponse([regionPrompt]);
        return new Promise<Response>((resolve) => {
          snapshotAgain = (pending) => resolve(sessionResponse(pending));
        });
      });
      const queryClient = renderInbox(async () => {
        listReads++;
        return [conversation()];
      });
      fireEvent.change(await screen.findByTestId("ask-user-question-custom-input"), {
        target: { value: "eu-west" },
      });
      await waitFor(() => expect(listReads).toBe(1));
      fireEvent.click(screen.getByRole("button", { name: "Submit" }));

      expect(await screen.findByText("Prompt expired")).toBeInTheDocument();
      expect(outcomesShown).toBe("expired");
      expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
      expect(screen.queryByTestId("approval-send-failure")).not.toBeInTheDocument();
      expect(
        getAskUserQuestionDraft("eli_question", askUserQuestionSignature(regionQuestions)),
      ).toBeUndefined();
      await waitFor(() => expect(listReads).toBe(2));
      await waitFor(() => expect(reads).toBe(2));
      // The list still counts the prompt, and the refused answer no longer holds it down.
      expect(screen.getByLabelText("Sidebar pending count")).toHaveTextContent("1");
      return { queryClient, snapshotAgain, posts: () => posts };
    }

    it("leaves the inbox once the session's prompts are read again", async () => {
      const { queryClient, snapshotAgain } = await answerAfterExpiry();
      snapshotAgain([]);
      await waitFor(() =>
        expect(screen.getByRole("list", { name: "Pending inbox" })).toBeEmptyDOMElement(),
      );
      queryClient.clear();
    });

    it("offers an identical re-ask under the same prompt id with no failure", async () => {
      const { queryClient, snapshotAgain, posts } = await answerAfterExpiry();
      snapshotAgain([regionPrompt]);
      await waitFor(() => expect(screen.queryByText("Prompt expired")).not.toBeInTheDocument());
      expect(screen.queryByTestId("approval-send-failure")).not.toBeInTheDocument();
      const input = screen.getByTestId("ask-user-question-custom-input");
      expect(input).toHaveValue("");
      fireEvent.change(input, { target: { value: "us-east" } });
      fireEvent.click(screen.getByRole("button", { name: "Submit" }));
      await waitFor(() => expect(posts()).toBe(2));
      queryClient.clear();
    });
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
