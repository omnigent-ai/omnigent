// Guards standalone prompt rendering, verdict races and refresh through the real session API.

import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { ApprovePage } from "./ApprovePage";
import { resetRateLimitWindowForTests, runRateLimitRecoveries } from "@/lib/throttleWindow";

const promptFetch = vi.fn<typeof fetch>();
const sessionFetch = vi.fn<typeof fetch>();

function jsonResponse(body: unknown, { ok = true, status = 200 } = {}): Response {
  return new Response(JSON.stringify(body), {
    status: ok ? status : status === 200 ? 500 : status,
    headers: { "Content-Type": "application/json" },
  });
}

function sessionResponse(labels: Record<string, string> = {}): Response {
  return jsonResponse({
    id: "sess_1",
    status: "idle",
    labels,
    items: [],
    pending_elicitations: [],
  });
}

/** Render the page at a concrete `/approve/:sessionId/:elicitationId` route. */
function renderPage(sessionId = "sess_1", elicitationId = "eli_1") {
  return render(
    <TooltipProvider>
      <MemoryRouter initialEntries={[`/approve/${sessionId}/${elicitationId}`]}>
        <Routes>
          <Route path="/approve/:sessionId/:elicitationId" element={<ApprovePage />} />
        </Routes>
      </MemoryRouter>
    </TooltipProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
  resetRateLimitWindowForTests();
});

beforeEach(() => {
  sessionFetch.mockReset();
  sessionFetch.mockImplementation(async () => sessionResponse());
  promptFetch.mockReset();
  vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://localhost");
    return /^\/v1\/sessions\/[^/]+$/.test(url.pathname)
      ? sessionFetch(input, init)
      : promptFetch(input, init);
  });
});

describe("ApprovePage states", () => {
  beforeEach(() => {
    // Default: a never-resolving fetch so the initial render is observable
    // before any test overrides the resolution.
    promptFetch.mockReturnValue(new Promise(() => {}));
  });

  it("keeps a competing answer pending and reloads the request through the page", async () => {
    let submitted = false;
    promptFetch.mockImplementation(async (_input, init) => {
      if (init?.method === "POST") {
        submitted = true;
        return jsonResponse(
          { error: { code: "parent_answer_in_flight", retryable: true } },
          { ok: false, status: 409 },
        );
      }
      return jsonResponse({
        status: "pending",
        message: submitted ? "Still waiting for delivery" : "Approve this action?",
      });
    });
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));
    expect(await screen.findByText("Still waiting for delivery")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Approve" })).toBeInTheDocument();
    expect(
      screen.getByText(
        "Another answer to this prompt is being delivered. Reload if it's still pending.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("Approved")).toBeNull();
  });

  it("shows a loading state while the elicitation fetch is in flight", () => {
    // WHY: the `loading` branch renders until the GET settles.
    renderPage();
    expect(screen.getByText("Loading elicitation…")).toBeInTheDocument();
  });

  it("renders approve/reject controls plus message and preview when pending", async () => {
    // WHY: the `pending` branch shows the prompt body, policy/phase chips,
    // formatted preview, and both action buttons.
    promptFetch.mockResolvedValue(
      jsonResponse({
        status: "pending",
        message: "Delete the production database?",
        phase: "pre",
        policy_name: "danger-policy",
        content_preview: "rm -rf /data",
      }),
    );
    renderPage();
    expect(await screen.findByText("Delete the production database?")).toBeInTheDocument();
    expect(screen.getByText("· danger-policy")).toBeInTheDocument();
    expect(screen.getByText("(pre)")).toBeInTheDocument();
    expect(screen.getByText(/rm -rf \/data/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Approve/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Reject/ })).toBeInTheDocument();
  });

  it("renders a native permission message with its tool name in bold", async () => {
    // WHY: the hook's "… wants to call **Bash**" must not show its asterisks here
    // any more than on the chat card.
    promptFetch.mockResolvedValue(
      jsonResponse({ status: "pending", message: "Claude wants to call **Bash**" }),
    );
    renderPage();
    const bold = await screen.findByText("Bash", { selector: "strong" });
    expect(bold.parentElement?.textContent).toBe("Claude wants to call Bash");
  });

  it("shows a Bash command's text on a directory-grant approval page", async () => {
    promptFetch.mockResolvedValueOnce(
      jsonResponse({
        status: "pending",
        message: "Claude wants to call **Bash**",
        policy_name: "claude_native_permission",
        content_preview: 'Bash({"command": "git push\\norigin release"})',
        permission_directories: ["/worktrees/branch"],
      }),
    );
    renderPage();

    expect(await screen.findByTestId("approval-card-command")).toHaveTextContent(
      "git push origin release",
    );
  });

  it("reads the session again once a rate limit lets it", async () => {
    // WHY: a rate-limited session read isn't its answer, so the page keeps checking.
    promptFetch.mockResolvedValue(
      jsonResponse({ status: "pending", message: "Run the migration?" }),
    );
    sessionFetch
      .mockResolvedValueOnce(jsonResponse(null, { ok: false, status: 429 }))
      .mockResolvedValueOnce(sessionResponse());
    renderPage();
    await waitFor(() => expect(sessionFetch).toHaveBeenCalledTimes(1));
    expect(screen.getByText("Loading elicitation…")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();

    await act(async () => {
      await runRateLimitRecoveries();
    });
    expect(await screen.findByRole("button", { name: "Approve" })).toBeInTheDocument();
    expect(sessionFetch).toHaveBeenCalledTimes(2);
  });

  it("offers a Retry, not read-only, when the session read fails", async () => {
    // WHY: a failed read says nothing about the session, so it mustn't read as read-only
    // or leave the request unanswerable until a reload.
    promptFetch.mockResolvedValue(
      jsonResponse({ status: "pending", message: "Run the migration?" }),
    );
    sessionFetch
      .mockResolvedValueOnce(jsonResponse(null, { ok: false, status: 503 }))
      .mockResolvedValueOnce(sessionResponse());
    renderPage();
    expect(
      await screen.findByText("Couldn't check whether this session can take an answer."),
    ).toBeInTheDocument();
    expect(screen.queryByText("This session is read-only.")).toBeNull();
    expect(screen.queryByRole("button", { name: "Approve" })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(await screen.findByRole("button", { name: "Approve" })).toBeInTheDocument();
    expect(sessionFetch).toHaveBeenCalledTimes(2);
  });

  it("keeps a structural read-only approval visible without actions", async () => {
    promptFetch.mockResolvedValue(
      jsonResponse({ status: "pending", message: "Run the migration?" }),
    );
    sessionFetch.mockImplementation(async () =>
      sessionResponse({
        "omnigent.wrapper": "claude-code-native-ui-subagent",
      }),
    );
    renderPage();

    expect(await screen.findByText("This session is read-only.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Approve/ })).not.toBeInTheDocument();
    expect(promptFetch).toHaveBeenCalledTimes(1);
  });

  it.each([
    {
      button: "Approve & allow directories for this session",
      verdict: { action: "accept", content: { allow_directories: true } },
    },
    { button: "Approve", verdict: { action: "accept" } },
    { button: "Reject", verdict: { action: "decline" } },
  ])("offers directory scope while preserving the $button choice", async ({ button, verdict }) => {
    const directories = ["/worktrees/branch", "/mount/real-branch"];
    promptFetch
      .mockResolvedValueOnce(
        jsonResponse({
          status: "pending",
          message: "Claude wants to call **Edit**",
          policy_name: "claude_native_permission",
          permission_directories: directories,
        }),
      )
      .mockResolvedValueOnce(jsonResponse({ queued: false }));
    renderPage();

    const control = await screen.findByRole("button", { name: button });
    for (const directory of directories) {
      expect(screen.getByText(directory, { selector: "code" })).toBeInTheDocument();
    }
    fireEvent.click(control);
    const posts = promptFetch.mock.calls.filter(([, init]) => init?.method === "POST");
    expect(posts).toHaveLength(1);
    expect(posts[0]![0]).toBe("/v1/sessions/sess_1/elicitations/eli_1/resolve");
    expect(JSON.parse(posts[0]![1]!.body as string)).toEqual(verdict);
    expect(new Headers(posts[0]![1]!.headers).get("X-Omnigent-Elicitation-Outcomes")).toBe(
      "expired",
    );
    expect(
      await screen.findByText(verdict.action === "accept" ? "Approved" : "Rejected"),
    ).toBeInTheDocument();
  });

  it("shows a gated edit as a diff and submits the verdict", async () => {
    const toolInput = {
      file_path: "/repo/config.py",
      old_string: "TIMEOUT = 30\n",
      new_string: "TIMEOUT = 60\n",
    };
    promptFetch
      .mockResolvedValueOnce(
        jsonResponse({
          status: "pending",
          message: "Claude wants to call **Edit**",
          policy_name: "claude_native_permission",
          content_preview: `Edit(${JSON.stringify(toolInput)})`,
          file_edit: { tool_name: "Edit", tool_input: toolInput },
        }),
      )
      .mockResolvedValueOnce(jsonResponse({ queued: false }));
    const { container } = renderPage();

    const approve = await screen.findByRole("button", { name: "Approve" });
    expect(screen.getByText("+1").parentElement?.textContent).toBe("/repo/config.py+1-1");
    expect(container.textContent).toContain("+TIMEOUT = 60");
    expect(container.textContent).not.toContain('"old_string"');
    fireEvent.click(approve);
    const posts = promptFetch.mock.calls.filter(([, init]) => init?.method === "POST");
    expect(JSON.parse(posts[0]![1]!.body as string)).toEqual({ action: "accept" });
    expect(await screen.findByText("Approved")).toBeInTheDocument();
  });

  it("shows the resolved state when the elicitation is no longer pending", async () => {
    // WHY: a `status: "resolved"` payload means the prompt was already
    // resolved/timed-out/cancelled — no buttons, just an informational alert.
    promptFetch.mockResolvedValue(jsonResponse({ status: "resolved" }));
    renderPage();
    expect(await screen.findByText("Elicitation resolved")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Approve/ })).not.toBeInTheDocument();
  });

  it("surfaces a server error when the GET returns a non-ok status", async () => {
    // WHY: a non-ok response routes to the `error` branch with the HTTP status.
    promptFetch.mockResolvedValue(jsonResponse(null, { ok: false, status: 500 }));
    renderPage();
    expect(await screen.findByText("Server error: 500")).toBeInTheDocument();
  });

  it("waits out a rate-limited load and loads again through the page's recovery", async () => {
    // WHY: a 429 isn't the request's answer. The page keeps showing it's loading,
    // and the page's rate-limit recovery loads it again once the limit lets it.
    promptFetch
      .mockResolvedValueOnce(jsonResponse(null, { ok: false, status: 429 }))
      .mockResolvedValueOnce(jsonResponse({ status: "pending", message: "Run the migration?" }));
    renderPage();
    await waitFor(() => expect(promptFetch).toHaveBeenCalledTimes(1));
    expect(screen.getByText("Loading elicitation…")).toBeInTheDocument();
    expect(screen.queryByText(/Server error/)).not.toBeInTheDocument();

    await act(async () => {
      await runRateLimitRecoveries();
    });
    expect(await screen.findByRole("button", { name: "Approve" })).toBeInTheDocument();
    // Loaded, so the recovery has nothing left to retry.
    await act(async () => {
      await runRateLimitRecoveries();
    });
    expect(promptFetch).toHaveBeenCalledTimes(2);
  });

  it("keeps the page open until the server accepts the verdict, which retries a rate limit", async () => {
    // WHY: a rate-limited verdict is retried from this page. Until the server accepts
    // it, closing the page would drop the retry, so the page mustn't say it's safe to.
    let accept!: (res: Response) => void;
    promptFetch
      .mockResolvedValueOnce(jsonResponse({ status: "pending", message: "Run the migration?" }))
      .mockResolvedValueOnce(new Response(null, { status: 429, headers: { "Retry-After": "0" } }))
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          accept = resolve;
        }),
      );
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Approve" }));
    await waitFor(
      () =>
        expect(promptFetch.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(
          2,
        ),
      { timeout: 3000 },
    );
    expect(screen.getByText(/Keep this page open/)).toBeInTheDocument();
    expect(screen.queryByText("You can close this page.")).not.toBeInTheDocument();

    await act(async () => accept(jsonResponse({ queued: false })));
    expect(await screen.findByText("You can close this page.")).toBeInTheDocument();
    expect(screen.getByText("Approved")).toBeInTheDocument();
  });

  it("tells a viewer without edit access that they can't answer", async () => {
    // WHY: the server shows a request only at edit access, so a viewer lands on its 403.
    promptFetch.mockResolvedValue(jsonResponse(null, { ok: false, status: 403 }));
    renderPage();
    expect(
      await screen.findByText("Only people with edit access can answer this request."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Approve/ })).not.toBeInTheDocument();
  });

  it("surfaces a load error when the GET rejects", async () => {
    // WHY: a thrown fetch (network failure) routes to the `error` branch.
    promptFetch.mockRejectedValue(new Error("offline"));
    renderPage();
    expect(await screen.findByText(/Failed to load:/)).toBeInTheDocument();
  });
});

describe("ApprovePage submission", () => {
  beforeEach(() => {
    // Response bodies are consumable; each request needs its own.
    promptFetch.mockImplementation(async (_url, init) =>
      jsonResponse(
        init?.method === "POST"
          ? { queued: false }
          : { status: "pending", message: "Run the migration?" },
      ),
    );
  });

  it("approves: posts accept and shows the Approved confirmation", async () => {
    // WHY: clicking Approve POSTs `{action: "accept"}` to the resolve endpoint
    // and lands on the `submitted` (Approved) state.
    renderPage("sess_a", "eli_a");
    fireEvent.click(await screen.findByRole("button", { name: /Approve/ }));

    expect(await screen.findByText("You can close this page.")).toBeInTheDocument();
    expect(screen.getByText("Approved")).toBeInTheDocument();
    expect(screen.getByRole("alert")).not.toHaveTextContent("Error");
    const resolveCall = promptFetch.mock.calls.find(([url]) => String(url).includes("/resolve"));
    expect(resolveCall).toBeDefined();
    expect(String(resolveCall![0])).toContain("/v1/sessions/sess_a/elicitations/eli_a/resolve");
    expect(JSON.parse(String(resolveCall![1]!.body))).toEqual({ action: "accept" });
  });

  it("rejects: posts decline and shows the Rejected confirmation", async () => {
    // WHY: clicking Reject POSTs `{action: "decline"}` and lands on the
    // `submitted` (Rejected) state.
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Reject/ }));

    expect(await screen.findByText("You can close this page.")).toBeInTheDocument();
    expect(screen.getByText("Rejected")).toBeInTheDocument();
    expect(screen.getByRole("alert")).not.toHaveTextContent("Error");
    const resolveCall = promptFetch.mock.calls.find(([url]) => String(url).includes("/resolve"));
    expect(JSON.parse(String(resolveCall![1]!.body))).toEqual({ action: "decline" });
  });

  it("shows a resolve error when the POST returns a non-ok status", async () => {
    // WHY: a failed resolve POST routes to the `error` branch with the status.
    promptFetch
      .mockResolvedValueOnce(jsonResponse({ status: "pending", message: "Run the migration?" }))
      .mockResolvedValueOnce(jsonResponse(null, { ok: false, status: 409 }));
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Approve/ }));
    expect(await screen.findByText("Resolve failed: 409")).toBeInTheDocument();
  });

  it.each([
    {
      afterExpiry: "a re-ask",
      read: () => jsonResponse({ status: "pending", message: "Run the migration?" }),
      shown: "Approval required",
      hidden: "Prompt expired",
    },
    {
      afterExpiry: "the cleared prompt",
      read: () => jsonResponse({ status: "resolved" }),
      shown: "The agent moved on without this answer.",
      hidden: "Elicitation resolved",
    },
    {
      afterExpiry: "a failed read",
      read: () => jsonResponse(null, { ok: false, status: 500 }),
      shown: "The agent moved on without this answer.",
      hidden: "Server error: 500",
    },
  ])(
    "shows an expired answer with the server's reason, then handles $afterExpiry",
    async ({ read, shown, hidden }) => {
      // WHY: the answer was never delivered, and the hook can ask again before the 409 arrives.
      let finishRead: (response: Response) => void = () => {};
      let reads = 0;
      promptFetch.mockImplementation(async (_url, init) => {
        if (init?.method === "POST") {
          return jsonResponse(
            {
              error: {
                code: "elicitation_expired",
                message: "The agent moved on without this answer.",
              },
            },
            { ok: false, status: 409 },
          );
        }
        reads++;
        if (reads === 1) return jsonResponse({ status: "pending", message: "Run the migration?" });
        return new Promise<Response>((resolve) => {
          finishRead = resolve;
        });
      });
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: /Approve/ }));
      expect(await screen.findByText("Prompt expired")).toBeInTheDocument();
      expect(screen.getByText("The agent moved on without this answer.")).toBeInTheDocument();
      expect(screen.queryByText("Resolve failed: 409")).not.toBeInTheDocument();
      await waitFor(() => expect(reads).toBe(2));

      await act(async () => {
        finishRead(read());
      });
      expect(screen.getByText(shown)).toBeInTheDocument();
      expect(screen.queryByText(hidden)).not.toBeInTheDocument();
      expect(reads).toBe(2);
    },
  );

  it.each([
    {
      race: "a poll started during its POST lists the old prompt after the 409",
      polls: true,
      clearedFirst: false,
    },
    {
      race: "a read started before its POST finds the prompt cleared first",
      polls: false,
      clearedFirst: true,
    },
    {
      race: "a poll started during its POST finds the prompt cleared first",
      polls: true,
      clearedFirst: true,
    },
  ])("settles an expired answer by its reply when $race", async ({ polls, clearedFirst }) => {
    vi.useFakeTimers();
    const waiting = { status: "pending", message: "Approve pwd" };
    const heldReads: ((response: Response) => void)[] = [];
    let finishPost!: (response: Response) => void;
    let posts = 0;
    let reads = 0;
    promptFetch.mockImplementation(async (_url, init) => {
      if (init?.method === "POST") {
        posts++;
        if (posts === 1) {
          return jsonResponse(
            { error: { code: "parent_answer_in_flight" } },
            { ok: false, status: 409 },
          );
        }
        return new Promise<Response>((resolve) => {
          finishPost = resolve;
        });
      }
      reads++;
      if (reads === 1) return jsonResponse(waiting);
      // The competing answer's refresh, then a poll started while the expiring answer is sent.
      if (reads <= (polls ? 3 : 2)) {
        return new Promise<Response>((resolve) => {
          heldReads.push(resolve);
        });
      }
      // The hook asked again after a cleared read, or the prompt stays cleared.
      return jsonResponse(clearedFirst ? waiting : { status: "resolved" });
    });
    const expire = async () => {
      finishPost(
        jsonResponse({ error: { code: "elicitation_expired" } }, { ok: false, status: 409 }),
      );
      await vi.advanceTimersByTimeAsync(0);
    };
    try {
      await act(async () => {
        renderPage();
      });
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Approve" }));
      });
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Approve" }));
      });
      if (polls) {
        await act(async () => {
          heldReads.shift()!(jsonResponse(waiting));
          await vi.advanceTimersByTimeAsync(1000);
        });
      }
      expect(reads).toBe(polls ? 3 : 2);
      // The raced read lands before the page reloads the prompt.
      await act(async () => {
        if (!clearedFirst) await expire();
        heldReads.shift()!(jsonResponse(clearedFirst ? { status: "resolved" } : waiting));
        await vi.advanceTimersByTimeAsync(0);
        if (clearedFirst) await expire();
      });
      expect(reads).toBe(polls ? 4 : 3);
      expect(screen.queryByText("Elicitation resolved")).not.toBeInTheDocument();
      if (clearedFirst) {
        expect(screen.getByRole("button", { name: "Approve" })).toBeEnabled();
        expect(screen.queryByText("Prompt expired")).not.toBeInTheDocument();
      } else {
        expect(screen.getByText("Prompt expired")).toBeInTheDocument();
        expect(screen.queryByRole("button", { name: "Approve" })).not.toBeInTheDocument();
      }
    } finally {
      cleanup();
      vi.useRealTimers();
    }
  });

  it("shows a network error when the resolve POST throws", async () => {
    // WHY: a thrown resolve POST routes to the `error` branch (network error).
    promptFetch
      .mockResolvedValueOnce(jsonResponse({ status: "pending", message: "Run the migration?" }))
      .mockRejectedValueOnce(new Error("boom"));
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: /Reject/ }));
    expect(await screen.findByText(/Network error:/)).toBeInTheDocument();
  });
});

it.each(["success", "http error", "network error"])(
  "observes confirmation while submission is stalled, despite stale polls, a network blip and late %s",
  async (postOutcome) => {
    vi.useFakeTimers();
    const waiting = {
      status: "pending",
      policy_name: "kiro_native_permission",
      message: "Approve pwd",
      native_delivery: { state: "unconfirmed", attempt: "retry-2", action: "accept" },
    };
    let finishPoll!: (response: Response) => void;
    let finishSubmit!: (response: Response) => void;
    let failSubmit!: (error: Error) => void;
    let reads = 0;
    const fetch = promptFetch;
    fetch.mockImplementation(async (_url, init) => {
      if (init?.method === "POST") {
        return new Promise<Response>((resolve, reject) => {
          finishSubmit = resolve;
          failSubmit = reject;
        });
      }
      reads++;
      if (reads === 1) return jsonResponse(waiting);
      if (reads === 2)
        return new Promise<Response>((resolve) => {
          finishPoll = resolve;
        });
      if (reads === 3) throw new Error("temporary disconnect");
      if (reads === 4) return jsonResponse(waiting);
      return jsonResponse({ status: "resolved", resolution: "confirmed" });
    });
    try {
      await act(async () => {
        renderPage();
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      fireEvent.click(screen.getByRole("button", { name: "Retry sending approval" }));
      expect(screen.getByText("Waiting for Kiro to confirm")).toBeInTheDocument();
      await act(async () => {
        finishPoll(jsonResponse(waiting));
      });
      expect(
        screen.queryByRole("button", { name: "Retry sending approval" }),
      ).not.toBeInTheDocument();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      expect(screen.getByText("Waiting for Kiro to confirm")).toBeInTheDocument();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      expect(screen.getByText("Waiting for Kiro to confirm")).toBeInTheDocument();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
      expect(screen.getByText("Elicitation resolved")).toBeInTheDocument();
      await act(async () => {
        if (postOutcome === "network error") failSubmit(new Error("connection lost"));
        else finishSubmit(jsonResponse({}, { status: postOutcome === "success" ? 202 : 500 }));
      });
      expect(screen.getByText("Elicitation resolved")).toBeInTheDocument();
      const posts = fetch.mock.calls.filter(([, init]) => init?.method === "POST");
      expect(posts).toHaveLength(1);
      expect(JSON.parse(posts[0]![1]!.body as string)).toEqual({
        action: "accept",
        _meta: { native_delivery_attempt: "retry-2" },
      });
    } finally {
      cleanup();
      vi.useRealTimers();
    }
  },
);

it.each(
  ["success", "http error", "network error"].flatMap((outcome) =>
    [false, true].map((retryFirst) => ({ outcome, retryFirst })),
  ),
)(
  "adopts a newer attempt during a stalled POST ($outcome, retry first: $retryFirst)",
  async ({ outcome, retryFirst }) => {
    vi.useFakeTimers();
    let delivery = { state: "ready", attempt: "first", action: "accept" };
    const submissions: { resolve: (value: Response) => void; reject: (error: Error) => void }[] =
      [];
    const fetch = promptFetch;
    fetch.mockImplementation(async (_url, init) => {
      if (init?.method === "POST") {
        return new Promise<Response>((resolve, reject) => {
          submissions.push({ resolve, reject });
        });
      }
      return jsonResponse({ status: "pending", message: "Approve pwd", native_delivery: delivery });
    });
    const poll = () =>
      act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
    const retry = () =>
      fireEvent.click(screen.getByRole("button", { name: "Retry sending approval" }));
    try {
      await act(async () => {
        renderPage();
      });
      fireEvent.click(screen.getByRole("button", { name: "Approve" }));
      await poll();
      expect(screen.getByText("Waiting for Kiro to confirm")).toBeInTheDocument();
      delivery = { state: "unconfirmed", attempt: "second", action: "accept" };
      await poll();
      expect(screen.getByRole("button", { name: "Retry sending approval" })).toBeEnabled();
      if (retryFirst) retry();
      await act(async () => {
        if (outcome === "network error") submissions[0]!.reject(new Error("offline"));
        else
          submissions[0]!.resolve(jsonResponse({}, { status: outcome === "success" ? 202 : 500 }));
      });
      if (!retryFirst) retry();
      await poll();
      expect(screen.getByText("Waiting for Kiro to confirm")).toBeInTheDocument();
      expect(submissions).toHaveLength(2);
      const posts = fetch.mock.calls.filter(([, init]) => init?.method === "POST");
      expect(JSON.parse(posts[1]![1]!.body as string)).toEqual({
        action: "accept",
        _meta: { native_delivery_attempt: "second" },
      });
      await act(async () => {
        submissions[1]!.reject(new Error("retry failed"));
      });
      expect(screen.getByText(/Network error:/)).toBeInTheDocument();
      await poll();
      expect(screen.getByRole("button", { name: "Retry sending approval" })).toBeEnabled();
    } finally {
      cleanup();
      vi.useRealTimers();
    }
  },
);

it.each([false, true])(
  "recovers an expired native request without reloading (cold: %s)",
  async (cold) => {
    vi.useFakeTimers();
    const waiting = {
      status: "pending",
      message: "Approve pwd",
      native_delivery: { state: "unconfirmed", attempt: "recovered", action: "decline" },
    };
    const expired = { status: "resolved", resolution: "unanswered" };
    const fetch = promptFetch;
    fetch.mockImplementation(async () => jsonResponse(cold ? expired : waiting));
    const poll = () =>
      act(async () => {
        await vi.advanceTimersByTimeAsync(1000);
      });
    try {
      await act(async () => {
        renderPage();
      });
      fetch.mockImplementation(async () => jsonResponse(expired));
      await poll();
      expect(screen.getByText("Delivery unconfirmed")).toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: "Retry sending rejection" }),
      ).not.toBeInTheDocument();
      // Cache eviction or an older replica is not confirmation either.
      fetch.mockImplementation(async () => jsonResponse({ status: "resolved" }));
      await poll();
      fetch.mockRejectedValue(new Error("offline"));
      await poll();
      expect(screen.getByText("Delivery unconfirmed")).toBeInTheDocument();
      let submissionReply: Response | undefined;
      fetch.mockImplementation(async (_input, init) => {
        if (init?.method === "POST") {
          submissionReply = jsonResponse({ queued: false }, { status: 202 });
          return submissionReply;
        }
        return jsonResponse(waiting);
      });
      await poll();
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Retry sending rejection" }));
      });
      expect(submissionReply?.bodyUsed).toBe(true);
      expect(screen.getByTestId("approval-card")).toHaveAttribute("data-state", "sending");
      expect(screen.getByText("Waiting for Kiro to confirm")).toBeInTheDocument();
      expect(screen.queryByText(/Resolve failed:|Network error:/)).not.toBeInTheDocument();
      const posts = fetch.mock.calls.filter(([, init]) => init?.method === "POST");
      expect(posts).toHaveLength(1);
      expect(JSON.parse(posts[0]![1]!.body as string)).toEqual({
        action: "decline",
        _meta: { native_delivery_attempt: "recovered" },
      });
      fetch.mockImplementation(async () =>
        jsonResponse({ status: "resolved", resolution: "confirmed" }),
      );
      await poll();
      expect(screen.getByText("Elicitation resolved")).toBeInTheDocument();
      const reads = fetch.mock.calls.length;
      fetch.mockImplementation(async (_input, init) =>
        jsonResponse(init?.method === "POST" ? { queued: false } : waiting),
      );
      await poll();
      expect(fetch.mock.calls).toHaveLength(reads);
      expect(
        screen.queryByRole("button", { name: "Retry sending rejection" }),
      ).not.toBeInTheDocument();
    } finally {
      cleanup();
      vi.useRealTimers();
    }
  },
);
