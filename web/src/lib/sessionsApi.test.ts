// Unit tests for `sessionsApi.ts` — happy-path POSTs with mocked
// `fetch`, plus argument-shape pins for `interrupt` and `approve`.
//
// These tests primarily guard the camelCase TS ↔ snake_case wire
// boundary: a regression here would mean the store hits an endpoint
// with the wrong field names, which the server would 422 with no
// useful client-side error trail.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  apiErrorFromResponse,
  parseRetryAfterMs,
  approve,
  bindOnlyOnlineRunner,
  createBundledSession,
  createSession,
  createSideChat,
  exportSessionTranscript,
  fetchFirstUserPrompt,
  FIRST_USER_PROMPT_PAGE_BUDGET,
  keepBestOfNAttempt,
  fetchRewindPrompts,
  fetchSessionItemsPage,
  fetchSessionRepositoryBranches,
  forkSession,
  getSession,
  getSessionContextBreakdown,
  getSessionSlim,
  getSessionUsage,
  importLocalSessions,
  interrupt,
  launchManagedHost,
  listRunners,
  openSessionStream,
  postEvent,
  continueFailedTurn,
  SESSION_HISTORY_PAGE_SIZE,
  stopSession,
  updateSession,
} from "./sessionsApi";
import { BACKGROUND_SESSION_TITLES_STORAGE_KEY } from "./backgroundSessionTitlesPreferences";
import { getSessionHost, setSessionHost } from "./sessionHost";

function mockJsonResponse(
  body: unknown,
  init?: { ok?: boolean; status?: number; statusText?: string },
): Response {
  return {
    ok: init?.ok ?? true,
    status: init?.status ?? 200,
    statusText: init?.statusText ?? "OK",
    json: async () => body,
  } as unknown as Response;
}

// An NDJSON streaming response: each line is emitted as its own chunk so the
// reader sees them arrive one at a time, matching the `/imports/local` stream.
function mockNdjsonResponse(lines: string[]): Response {
  const encoder = new TextEncoder();
  let i = 0;
  const body = new ReadableStream<Uint8Array>({
    pull(controller) {
      if (i < lines.length) {
        controller.enqueue(encoder.encode(lines[i] + "\n"));
        i += 1;
      } else {
        controller.close();
      }
    },
  });
  return { ok: true, status: 200, statusText: "OK", body } as unknown as Response;
}

const fetchMock = vi.fn();

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  localStorage.clear();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  localStorage.clear();
});

describe("fetchSessionRepositoryBranches", () => {
  it("reads per-repository branch availability and forwards cancellation", async () => {
    const response = {
      repositories: [
        { url: "https://github.com/org/api", branch: "feature/api", pushed: true },
        { url: "https://github.com/org/web", branch: "wip/web", pushed: false },
        { url: "https://github.com/org/tools", branch: null, pushed: null },
      ],
    };
    fetchMock.mockResolvedValueOnce(mockJsonResponse(response));
    const { signal } = new AbortController();
    expect(await fetchSessionRepositoryBranches("session with space", signal)).toEqual(response);
    expect(fetchMock).toHaveBeenCalledWith(
      "/v1/sessions/session%20with%20space/resources/repository-branches",
      expect.objectContaining({ signal }),
    );
  });
});

describe("parseRetryAfterMs", () => {
  it("reads delta-seconds and HTTP dates, and rejects anything else", () => {
    const now = Date.parse("2026-11-04T00:00:00Z");
    expect(parseRetryAfterMs("30", now)).toBe(30_000);
    expect(parseRetryAfterMs(" 0 ", now)).toBe(0);
    expect(parseRetryAfterMs("Wed, 04 Nov 2026 00:00:05 GMT", now)).toBe(5_000);
    // A date already past means "now", not a negative wait.
    expect(parseRetryAfterMs("Wed, 04 Nov 2026 00:00:00 GMT", now + 1_000)).toBe(0);
    expect(parseRetryAfterMs(null, now)).toBeNull();
    expect(parseRetryAfterMs("soon", now)).toBeNull();
    // Malformed numbers aren't dates, so they mustn't read as "retry now".
    expect(parseRetryAfterMs("-1", now)).toBeNull();
    expect(parseRetryAfterMs("1.5", now)).toBeNull();
    expect(parseRetryAfterMs("2026-11-04", now)).toBeNull();
    // Looser date forms Date.parse would accept, read as "now" or a far-off wait.
    expect(parseRetryAfterMs("Mon 1", now)).toBeNull();
    expect(parseRetryAfterMs("January 1, 2027", now)).toBeNull();
    expect(parseRetryAfterMs("Wednesday, 04-Nov-26 00:00:05 GMT", now)).toBeNull();
  });
});

describe("apiErrorFromResponse", () => {
  it("records the response's Retry-After for the retry policy", async () => {
    const throttled = new Response(JSON.stringify({ error: { code: "rate_limited" } }), {
      status: 429,
      headers: { "Retry-After": "7" },
    });
    expect((await apiErrorFromResponse(throttled)).retryAfterMs).toBe(7_000);

    const plain = new Response("{}", { status: 503 });
    expect((await apiErrorFromResponse(plain)).retryAfterMs).toBeNull();
    // Hand-built stand-ins have no headers at all.
    expect(
      (await apiErrorFromResponse(mockJsonResponse({}, { ok: false, status: 503 }))).retryAfterMs,
    ).toBeNull();
  });

  it("reads the AP `error` envelope (message + code)", async () => {
    const err = await apiErrorFromResponse(
      mockJsonResponse(
        { error: { code: "conflict", message: "Session is busy." } },
        { ok: false, status: 409 },
      ),
    );
    expect(err.message).toBe("Session is busy.");
    expect(err.code).toBe("conflict");
    expect(err.status).toBe(409);
  });

  it("reads a top-level error envelope (error_code + message), as storage backends send", async () => {
    const err = await apiErrorFromResponse(
      mockJsonResponse(
        {
          error_code: "INVALID_PARAMETER_VALUE",
          message: "Workspace items cannot contain the '/' character",
        },
        { ok: false, status: 400 },
      ),
    );
    expect(err.message).toBe("Workspace items cannot contain the '/' character");
    expect(err.code).toBe("INVALID_PARAMETER_VALUE");
    expect(err.status).toBe(400);
  });

  it("falls back to the status line when the body is not an error shape", async () => {
    const err = await apiErrorFromResponse(
      mockJsonResponse({}, { ok: false, status: 404, statusText: "Not Found" }),
    );
    expect(err.message).toBe("404 Not Found");
    expect(err.code).toBeNull();
  });
});

describe("createSession", () => {
  it("POSTs agent_id (snake_case) and parses the snake_case response", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
        items: [],
      }),
    );

    const session = await createSession("agent_xyz");

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions");
    expect(init.method).toBe("POST");
    expect(new Headers(init.headers).get("Content-Type")).toBe("application/json");
    expect(JSON.parse(init.body as string)).toEqual({
      agent_id: "agent_xyz",
      initial_items: [],
    });
    expect(session).toEqual({
      id: "conv_abc",
      agentId: "agent_xyz",
      agentName: null,
      runnerId: undefined,
      hostId: null,
      hostResumable: false,
      archived: false,
      status: "idle",
      createdAt: 1704067200,
      updatedAt: null,
      title: null,
      items: [],
      queuedItems: undefined,
      contextWindow: undefined,
      labels: undefined,
      projectId: null,
      sideChatParentId: null,
      sideChatAllowed: null,
      lastTaskError: undefined,
      lastTotalTokens: undefined,
      usageIncluded: true,
      totalCostUsd: undefined,
      costHidden: false,
      usageByModel: null,
      llmModel: undefined,
      harness: null,
      modelOverride: undefined,
      costControlModeOverride: undefined,
      shareWorkspaceFiles: false,
      reasoningEffort: undefined,
      pendingElicitations: [],
      pendingInputs: [],
      failedInputs: [],
      permissionLevel: null,
      parentSessionId: null,
      subAgentName: null,
      terminalLaunchArgs: null,
      kind: "default",
      backgroundTaskCount: undefined,
      todos: [],
      codexModelOptions: [],
      sideChatSettingsSupported: false,
      terminalPending: false,
      sandboxStatus: null,
      sandboxProfile: null,
      mcpStartup: null,
      activeResponseId: null,
      workspace: null,
      gitBranch: null,
    });
  });

  it("preserves the saved inference policy on an empty session catalog", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_policy",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
        inference_configured: true,
        inference_error: "Gateway unavailable",
        model_options: [],
      }),
    );
    const session = await createSession("agent_xyz");
    expect(session.inferenceConfigured).toBe(true);
    expect(session.inferenceError).toBe("Gateway unavailable");
    expect(session.codexModelOptions).toEqual([]);
  });

  it("forwards initial_items when provided", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "running",
        created_at: 1704067200,
      }),
    );
    const seed = [
      {
        type: "message",
        data: { role: "user", content: [{ type: "input_text", text: "hi" }] },
      },
    ];

    await createSession("agent_xyz", seed);

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string).initial_items).toEqual(seed);
  });

  it("sends the local opt-out header when background titles are disabled", async () => {
    localStorage.setItem(BACKGROUND_SESSION_TITLES_STORAGE_KEY, "off");
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
      }),
    );

    await createSession("agent_xyz");

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(new Headers(init.headers).get("X-Omnigent-Background-Session-Titles")).toBe("off");
  });

  it("forwards parent_session_id, sub_agent_name and title for the Add-agent path", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_child",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
        parent_session_id: "conv_parent",
      }),
    );

    await createSession("agent_xyz", [], {
      parentSessionId: "conv_parent",
      subAgentName: null,
      title: "ui:claude-native-ui:1",
    });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    // Whole body asserted: proves the snake_case mapping AND that
    // sub_agent_name=null is sent verbatim (so the runner resolves the
    // child's own agent_id instead of a parent sub-spec).
    expect(JSON.parse(init.body as string)).toEqual({
      agent_id: "agent_xyz",
      initial_items: [],
      parent_session_id: "conv_parent",
      sub_agent_name: null,
      title: "ui:claude-native-ui:1",
    });
  });

  it("files a host start in its project with the chosen directory and launch settings", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_run",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
      }),
    );

    await createSession("agent_xyz", [], {
      projectId: "proj_tests",
      hostId: "host_1",
      workflowId: "0123456789abcdef0123456789abcdef",
      workspace: "/home/you/project",
      labels: { "omnigent.ui": "terminal" },
      terminalLaunchArgs: ["--permission-mode", "plan"],
      modelOverride: "claude-opus-4-7",
      reasoningEffort: "high",
    });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      agent_id: "agent_xyz",
      initial_items: [],
      project_id: "proj_tests",
      git: null,
      host_id: "host_1",
      workflow_id: "0123456789abcdef0123456789abcdef",
      workspace: "/home/you/project",
      labels: { "omnigent.ui": "terminal" },
      terminal_launch_args: ["--permission-mode", "plan"],
      model_override: "claude-opus-4-7",
      reasoning_effort: "high",
    });
  });

  it("asks for a managed sandbox, with its first message, for a sandbox start", async () => {
    const created = () =>
      mockJsonResponse({
        id: "conv_run",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
      });
    fetchMock.mockResolvedValueOnce(created()).mockResolvedValueOnce(created());
    const firstMessage = {
      type: "message",
      data: { role: "user", content: [{ type: "input_text", text: "Run it" }] },
    };

    await createSession("agent_xyz", [], {
      projectId: "proj_tests",
      sandbox: {
        provider: "modal",
        profileId: "profile_1",
        profileRevision: "rev_1",
        workspaces: ["https://github.com/example/app#main"],
        hostId: "0123456789abcdef0123456789abcdef",
      },
      initialInput: firstMessage,
      workflowId: "0123456789abcdef0123456789abcdef",
    });
    await createSession("agent_xyz", [], { sandbox: { provider: null, workspaces: [] } });

    const bodies = fetchMock.mock.calls.map(([, init]) =>
      JSON.parse((init as RequestInit).body as string),
    );
    expect(bodies[0]).toEqual({
      agent_id: "agent_xyz",
      initial_items: [],
      project_id: "proj_tests",
      workspace: null,
      git: null,
      host_type: "managed",
      sandbox_provider: "modal",
      sandbox_profile_id: "profile_1",
      sandbox_profile_revision: "rev_1",
      workspaces: ["https://github.com/example/app#main"],
      host_id: "0123456789abcdef0123456789abcdef",
      initial_input: firstMessage,
      workflow_id: "0123456789abcdef0123456789abcdef",
    });
    // No provider leaves the choice to the server; no repositories is an empty workspace.
    expect(bodies[1]).toEqual({
      agent_id: "agent_xyz",
      initial_items: [],
      host_type: "managed",
      workspaces: [],
    });
  });

  it("creates a nested worktree session on the source's host", async () => {
    for (const id of ["conv_attempt_1", "conv_attempt_2"])
      fetchMock.mockResolvedValueOnce(
        mockJsonResponse({ id, agent_id: "agent_xyz", status: "idle" }),
      );

    await createSession("agent_xyz", [], {
      siblingSourceId: "conv_source",
      hostId: "host_1",
      workspace: "/repo",
      git: { branchName: "best-of-n-g-1", baseBranch: "main" },
      labels: { "omnigent.best_of_n.group": "g" },
    });
    await createSession("agent_xyz", [], {
      git: { branchName: "best-of-n-g-2", baseBranch: "" },
    });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      agent_id: "agent_xyz",
      initial_items: [],
      sibling_source_id: "conv_source",
      host_id: "host_1",
      workspace: "/repo",
      git: { branch_name: "best-of-n-g-1", base_branch: "main" },
      labels: { "omnigent.best_of_n.group": "g" },
    });
    // A blank base branch is omitted so the host branches from HEAD.
    const [, second] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(JSON.parse(second.body as string).git).toEqual({ branch_name: "best-of-n-g-2" });
  });

  it("omits the optional fields entirely when no options are passed", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
      }),
    );

    await createSession("agent_xyz");

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    const sent = JSON.parse(init.body as string);
    // Optional keys must be absent (not null/undefined) so the server
    // applies its own defaults — guards against always-sending them.
    expect("parent_session_id" in sent).toBe(false);
    expect("sub_agent_name" in sent).toBe(false);
    expect("title" in sent).toBe(false);
  });

  it("throws when the response is not ok", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({}, { ok: false, status: 404 }));
    await expect(createSession("missing")).rejects.toThrow(/404/);
  });

  it("forward-compat: reads queued_items from the snapshot when present", async () => {
    const queued = [{ type: "message", data: { role: "user", content: [] } }];
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "running",
        created_at: 1704067200,
        items: [],
        queued_items: queued,
      }),
    );

    const session = await createSession("agent_xyz");
    expect(session.queuedItems).toEqual(queued);
  });

  it("maps pending_inputs and failed_inputs (snake) to camel with content", async () => {
    // The snapshot replays un-consumed native web messages here so the
    // store re-hydrates the optimistic bubble on rebind. Each entry's
    // pending_id becomes the bubble's stable key and the content is
    // carried through verbatim for rendering. Undelivered startup
    // messages share the shape.
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "running",
        created_at: 1704067200,
        items: [],
        pending_inputs: [
          {
            pending_id: "pending_1",
            content: [{ type: "input_text", text: "queued" }],
            origin: "loop",
          },
        ],
        failed_inputs: [
          {
            pending_id: "pending_2",
            content: [{ type: "input_text", text: "lost" }],
            created_by: "alice@example.com",
            preceding_item_ids: ["msg_reply", "msg_first"],
            following_item_ids: ["msg_notice"],
          },
          // The first input in a session names no earlier items, an older server neither list.
          {
            pending_id: "pending_3",
            content: [],
            preceding_item_ids: [],
            following_item_ids: [],
          },
          { pending_id: "pending_4", content: [] },
        ],
      }),
    );

    const session = await createSession("agent_xyz");
    expect(session.pendingInputs).toEqual([
      { pendingId: "pending_1", content: [{ type: "input_text", text: "queued" }], origin: "loop" },
    ]);
    expect(session.failedInputs).toEqual([
      {
        pendingId: "pending_2",
        content: [{ type: "input_text", text: "lost" }],
        createdBy: "alice@example.com",
        precedingItemIds: ["msg_reply", "msg_first"],
        followingItemIds: ["msg_notice"],
      },
      { pendingId: "pending_3", content: [], precedingItemIds: [], followingItemIds: [] },
      { pendingId: "pending_4", content: [] },
    ]);
  });

  it("maps active_response_id (snake) to activeResponseId (camel)", async () => {
    // The in-flight turn id lets a mid-turn reconnect reopen a streaming
    // activeResponse so native Claude's tool cards keep rendering live.
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "running",
        created_at: 1704067200,
        items: [],
        active_response_id: "resp_turn_1",
      }),
    );

    const session = await createSession("agent_xyz");
    expect(session.activeResponseId).toBe("resp_turn_1");
  });

  it("defaults activeResponseId to null when the snapshot omits it", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
        items: [],
      }),
    );

    const session = await createSession("agent_xyz");
    expect(session.activeResponseId).toBeNull();
  });
});

describe("createBundledSession", () => {
  it("uploads durable first input and its files with the agent bundle", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ session_id: "conv_bundle" }));
    const task = {
      type: "message",
      data: { role: "user", content: [{ type: "input_text", text: "Review this file" }] },
    };
    const attachment = new File(["hello"], "task.txt");
    await createBundledSession(
      new File([], "agent.tar.gz"),
      { host_type: "managed", initial_input: task },
      [attachment],
    );
    const form = (fetchMock.mock.calls[0][1] as RequestInit).body as FormData;
    expect(JSON.parse(form.get("metadata") as string).initial_input).toEqual(task);
    expect(form.getAll("initial_files")).toEqual([attachment]);
  });

  it("sends the local opt-out header when background titles are disabled", async () => {
    localStorage.setItem(BACKGROUND_SESSION_TITLES_STORAGE_KEY, "off");
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        session_id: "conv_bundle",
        agent_id: "ag_bundle",
      }),
    );

    const result = await createBundledSession(
      new File([], "agent.tar.gz", { type: "application/gzip" }),
      { workspace: "/tmp/project" },
    );

    expect(result).toEqual({ id: "conv_bundle", agentId: "ag_bundle" });
    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(new Headers(init.headers).get("X-Omnigent-Background-Session-Titles")).toBe("off");
  });
});

describe("forkSession", () => {
  it("POSTs the fork endpoint with the (url-encoded) source id and parses the fork", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_fork",
        agent_id: "agent_clone",
        status: "idle",
        created_at: 1704067200,
        updated_at: 1704067260,
        project_id: "proj_1",
        title: "Fork of My session",
        items: [],
      }),
    );

    const session = await forkSession("conv abc");

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv%20abc/fork");
    expect(init.method).toBe("POST");
    expect(new Headers(init.headers).get("Content-Type")).toBe("application/json");
    // No title given → empty body so the server derives "Fork of <title>".
    expect(JSON.parse(init.body as string)).toEqual({});
    expect(session.id).toBe("conv_fork");
    expect(session.title).toBe("Fork of My session");
    expect(session.status).toBe("idle");
    // The sidebar row built from this snapshot sorts and files by these.
    expect(session.updatedAt).toBe(1704067260);
    expect(session.projectId).toBe("proj_1");
  });

  it("forwards the title when provided", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_fork",
        agent_id: "agent_clone",
        status: "idle",
        created_at: 1704067200,
      }),
    );

    await forkSession("conv_src", { title: "My clone" });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({ title: "My clone" });
  });

  it("sends a managed fork's chosen sandbox host id", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_fork",
        agent_id: "agent_clone",
        status: "idle",
        created_at: 1704067200,
      }),
    );

    await forkSession("conv_src", {
      sandbox: { workspace: null, hostId: "0123456789abcdef0123456789abcdef" },
    });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      host_type: "managed",
      workspace: null,
      host_id: "0123456789abcdef0123456789abcdef",
    });
  });

  it("forwards run-config overrides (model / effort / launch args)", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_fork",
        agent_id: "agent_clone",
        status: "idle",
        created_at: 1704067200,
      }),
    );

    await forkSession("conv_src", {
      config: {
        modelOverride: "opus",
        reasoningEffort: "high",
        terminalLaunchArgs: ["--permission-mode", "auto"],
      },
    });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      model_override: "opus",
      reasoning_effort: "high",
      terminal_launch_args: ["--permission-mode", "auto"],
    });
  });

  it("omits run-config fields left undefined so the fork inherits them", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_fork",
        agent_id: "agent_clone",
        status: "idle",
        created_at: 1704067200,
      }),
    );

    // An empty config object (non-native target) sends no run overrides.
    await forkSession("conv_src", { config: {} });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({});
  });

  it.each([
    { profile: false, multiRepo: false },
    { profile: true, multiRepo: false },
    { profile: true, multiRepo: true },
  ])(
    "sends a managed sandbox target with profile=$profile and multiRepo=$multiRepo",
    async ({ profile, multiRepo }) => {
      fetchMock.mockResolvedValueOnce(
        mockJsonResponse({
          id: "conv_fork",
          agent_id: "agent_clone",
          status: "idle",
          created_at: 1704067200,
        }),
      );

      const repositoryFields = multiRepo
        ? { workspaces: ["https://github.com/org/api#main", "https://github.com/org/web#dev"] }
        : { workspace: "https://github.com/org/repo#main" };
      await forkSession("conv_src", {
        sandbox: {
          provider: "modal",
          ...repositoryFields,
          ...(profile ? { profileId: "large", profileRevision: "revision-1" } : {}),
        },
      });

      const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
      expect(JSON.parse(init.body as string)).toEqual({
        host_type: "managed",
        sandbox_provider: "modal",
        ...repositoryFields,
        ...(profile ? { sandbox_profile_id: "large", sandbox_profile_revision: "revision-1" } : {}),
      });
    },
  );

  it("keeps an explicit null workspace, so a sandbox fork can start empty", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_fork",
        agent_id: "agent_clone",
        status: "idle",
        created_at: 1704067200,
      }),
    );

    // Null is a real choice (empty sandbox); dropping the key would instead
    // inherit the source's repository server-side. A provider the server
    // didn't name is omitted so it picks its first.
    await forkSession("conv_src", { sandbox: { provider: null, workspace: null } });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({ host_type: "managed", workspace: null });
  });

  it.each([
    {
      workspaces: [
        "https://github.com/org/api#fix-auth",
        "https://github.com/org/web#update-login",
      ],
    },
    { workspaces: [] },
    { workspaces: null },
  ])(
    "forwards a sandbox fork's explicit repository selection: $workspaces",
    async ({ workspaces }) => {
      fetchMock.mockResolvedValueOnce(
        mockJsonResponse({
          id: "conv_fork",
          agent_id: "agent_clone",
          status: "idle",
          created_at: 1704067200,
        }),
      );

      await forkSession("conv_src", { sandbox: { provider: "kubernetes", workspaces } });

      const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
      expect(JSON.parse(init.body as string)).toEqual({
        host_type: "managed",
        sandbox_provider: "kubernetes",
        workspaces,
      });
    },
  );

  it("omits both repository fields when inheriting the source's entire selection", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_fork",
        agent_id: "agent_clone",
        status: "idle",
        created_at: 1704067200,
      }),
    );

    await forkSession("conv_src", { sandbox: { provider: "kubernetes" } });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      host_type: "managed",
      sandbox_provider: "kubernetes",
    });
  });

  it("sends no host_type when no sandbox target is given (the fork stays unbound)", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_fork",
        agent_id: "agent_clone",
        status: "idle",
        created_at: 1704067200,
      }),
    );

    await forkSession("conv_src", { config: {} });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).not.toHaveProperty("host_type");
  });

  it("surfaces a non-ok response as a thrown error (e.g. 403 no access)", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({}, { ok: false, status: 403 }));
    await expect(forkSession("conv_src")).rejects.toThrow(/403/);
  });
});

describe("launchManagedHost", () => {
  const moved = { id: "conv_1", agent_id: "agent_1", status: "idle", created_at: 1, items: [] };

  it("omits the provider and repository a move leaves to the server", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse(moved));

    const session = await launchManagedHost("conv 1", { provider: null, workspace: null });

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv%201/managed-host");
    expect(init.method).toBe("POST");
    expect(new Headers(init.headers).get("Content-Type")).toBe("application/json");
    expect(JSON.parse(init.body as string)).toEqual({});
    expect(session.id).toBe("conv_1");
  });

  it("sends the provider, repository and new host id", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse(moved));

    await launchManagedHost("conv_1", {
      provider: "modal",
      workspace: "https://github.com/org/repo#main",
      hostId: "0123456789abcdef0123456789abcdef",
    });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      sandbox_provider: "modal",
      workspace: "https://github.com/org/repo#main",
      host_id: "0123456789abcdef0123456789abcdef",
    });
  });

  it("rejects with the server's reason", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse(
        { error: { code: "conflict", message: "This session has no host to move from" } },
        { ok: false, status: 409, statusText: "Conflict" },
      ),
    );

    await expect(
      launchManagedHost("conv_1", { provider: null, workspace: null }),
    ).rejects.toMatchObject({
      status: 409,
      code: "conflict",
      message: "This session has no host to move from",
    });
  });
});

describe("createSideChat", () => {
  const source = {
    id: "conv_source",
    agent_id: "agent_source",
    status: "idle",
    created_at: 1704067200,
    host_id: "host_mac",
    workspace: "/Users/alice/project",
    runner_id: "runner_source",
    runner_online: true,
    host_online: true,
  };
  const fork = {
    id: "conv_side",
    agent_id: "agent_fork",
    status: "idle",
    created_at: 1704067200,
    labels: { "omnigent.side_chat": "1", "omnigent.side_chat.source_id": source.id },
  };

  it.each(["max", null])(
    "passes draft effort %s into the fork before binding its runner",
    async (reasoningEffort) => {
      fetchMock
        .mockResolvedValueOnce(mockJsonResponse(source))
        .mockResolvedValueOnce(mockJsonResponse(fork))
        .mockResolvedValueOnce(mockJsonResponse({ ...fork, runner_id: source.runner_id }));
      await createSideChat(source.id, { modelOverride: "gpt-6-sol", reasoningEffort });
      const [url, init] = fetchMock.mock.calls[1] as [string, RequestInit];
      expect(url).toBe(`/v1/sessions/${source.id}/fork`);
      expect(JSON.parse(init.body as string)).toEqual({
        title: "Side chat",
        side_chat: true,
        model_override: "gpt-6-sol",
        reasoning_effort: reasoningEffort,
      });
      expect(fetchMock.mock.calls[2][0]).toBe(`/v1/sessions/${fork.id}`);
    },
  );

  it.each(["worktree-from-another-machine", "main", null])(
    "relaunches a stopped parent and reuses its runner without requiring saved branch %s",
    async (gitBranch) => {
      const relaunchedRunnerId = "runner_relaunched";
      fetchMock
        .mockResolvedValueOnce(
          mockJsonResponse({ ...source, runner_online: false, git_branch: gitBranch }),
        )
        .mockResolvedValueOnce(mockJsonResponse({ recovered: true, recovery: "runner_relaunched" }))
        .mockResolvedValueOnce(
          mockJsonResponse({
            ...source,
            runner_id: relaunchedRunnerId,
            runner_online: true,
            git_branch: gitBranch,
          }),
        )
        .mockResolvedValueOnce(mockJsonResponse(fork))
        .mockResolvedValueOnce(mockJsonResponse({ ...fork, runner_id: relaunchedRunnerId }));

      await expect(createSideChat(source.id)).resolves.toEqual({ childSessionId: fork.id });

      const [retryUrl, retryInit] = fetchMock.mock.calls[1] as [string, RequestInit];
      expect(retryUrl).toBe(`/v1/sessions/${source.id}/events`);
      expect(JSON.parse(retryInit.body as string)).toEqual({ type: "retry_session", data: {} });
      const [forkUrl, forkInit] = fetchMock.mock.calls[3] as [string, RequestInit];
      expect(forkUrl).toBe(`/v1/sessions/${source.id}/fork`);
      expect(JSON.parse(forkInit.body as string)).toEqual({ title: "Side chat", side_chat: true });
      const [bindUrl, bindInit] = fetchMock.mock.calls[4] as [string, RequestInit];
      expect(bindUrl).toBe(`/v1/sessions/${fork.id}`);
      expect(bindInit.method).toBe("PATCH");
      expect(JSON.parse(bindInit.body as string)).toEqual({ runner_id: relaunchedRunnerId });
      expect(fetchMock).toHaveBeenCalledTimes(5);
    },
  );

  it.each([{}, { host_id: null, workspace: null }, { host_online: false }])(
    "reuses the parent's online runner regardless of host availability (%j)",
    async (placement) => {
      fetchMock
        .mockResolvedValueOnce(mockJsonResponse({ ...source, ...placement }))
        .mockResolvedValueOnce(mockJsonResponse(fork))
        .mockResolvedValueOnce(mockJsonResponse({ ...fork, runner_id: source.runner_id }));

      await expect(createSideChat(source.id)).resolves.toEqual({ childSessionId: fork.id });

      const [url, init] = fetchMock.mock.calls[2] as [string, RequestInit];
      expect(url).toBe(`/v1/sessions/${fork.id}`);
      expect(init.method).toBe("PATCH");
      expect(JSON.parse(init.body as string)).toEqual({ runner_id: source.runner_id });
      expect(fetchMock).toHaveBeenCalledTimes(3);
    },
  );

  it("allows an in-process session to use normal dispatch without a host or runner id", async () => {
    fetchMock
      .mockResolvedValueOnce(
        mockJsonResponse({ ...source, host_id: null, workspace: null, runner_id: null }),
      )
      .mockResolvedValueOnce(mockJsonResponse(fork));

    await expect(createSideChat(source.id)).resolves.toEqual({ childSessionId: fork.id });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it.each(["omnigent.side_chat.source_id", "omnigent.fork.source_id"])(
    "routes the initial runner bind using %s without making the fork a sub-agent",
    async (sourceLabel) => {
      vi.stubEnv("VITE_DATABRICKS_WORKSPACE", "true");
      const side = {
        ...fork,
        labels: { "omnigent.side_chat": "1", [sourceLabel]: source.id },
      };
      fetchMock
        .mockResolvedValueOnce(mockJsonResponse(source))
        .mockResolvedValueOnce(mockJsonResponse(side))
        .mockResolvedValueOnce(mockJsonResponse({ ...side, runner_id: source.runner_id }));

      await createSideChat(source.id);

      const init = fetchMock.mock.calls[2][1] as RequestInit;
      expect(new Headers(init.headers).get("X-Databricks-Omnigent-Slice-Key")).toBe(source.host_id);
      expect(getSessionHost(side.id)).toBe(source.host_id);
      fetchMock.mockResolvedValueOnce(mockJsonResponse(side));
      expect(await getSession(side.id)).toMatchObject({
        hostId: null,
        parentSessionId: null,
        kind: "default",
      });
    },
  );

  it("wakes a resumable host and refreshes its placement before starting a side chat", async () => {
    fetchMock
      .mockResolvedValueOnce(
        mockJsonResponse({
          ...source,
          host_resumable: true,
          host_online: false,
          runner_online: false,
        }),
      )
      .mockResolvedValueOnce(mockJsonResponse({ recovered: true, recovery: "runner_relaunched" }))
      .mockResolvedValueOnce(
        mockJsonResponse({
          ...source,
          host_id: "host_awake",
          workspace: "/resumed/workspace",
          runner_id: "runner_awake",
        }),
      )
      .mockResolvedValueOnce(mockJsonResponse(fork))
      .mockResolvedValueOnce(mockJsonResponse({ ...fork, runner_id: "runner_awake" }));

    await expect(createSideChat(source.id)).resolves.toEqual({ childSessionId: fork.id });

    const [retryUrl, retryInit] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(retryUrl).toBe(`/v1/sessions/${source.id}/events`);
    expect(JSON.parse(retryInit.body as string)).toMatchObject({ type: "retry_session" });
    const [bindUrl, bindInit] = fetchMock.mock.calls[4] as [string, RequestInit];
    expect(bindUrl).toBe(`/v1/sessions/${fork.id}`);
    expect(bindInit.method).toBe("PATCH");
    expect(JSON.parse(bindInit.body as string)).toEqual({ runner_id: "runner_awake" });
  });

  it("does not create an orphan fork when neither the host nor runner is available", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({ ...source, host_online: false, runner_online: false }),
    );

    await expect(createSideChat(source.id)).rejects.toThrow("This session is disconnected.");
    expect(fetchMock).toHaveBeenCalledOnce();
  });
});

describe("runner binding", () => {
  it("lists online runners and parses harnesses", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        data: [
          {
            runner_id: "runner_abc",
            online: true,
            harnesses: ["openai-agents"],
          },
        ],
      }),
    );

    const runners = await listRunners();

    expect(fetchMock.mock.calls[0][0]).toBe("/v1/runners");
    expect(runners).toEqual([
      {
        runnerId: "runner_abc",
        online: true,
        harnesses: ["openai-agents"],
      },
    ]);
  });

  it("PATCHes runner_id when exactly one runner is online", async () => {
    fetchMock
      .mockResolvedValueOnce(
        mockJsonResponse({
          data: [{ runner_id: "runner_abc", online: true, harnesses: [] }],
        }),
      )
      .mockResolvedValueOnce(
        mockJsonResponse({
          id: "conv_abc",
          agent_id: "agent_xyz",
          runner_id: "runner_abc",
          host_id: "host_a1b2",
          status: "idle",
          created_at: 1704067200,
          items: [],
        }),
      );

    const session = await bindOnlyOnlineRunner("conv_abc");

    expect(fetchMock.mock.calls[0][0]).toBe("/v1/runners");
    const [url, init] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_abc");
    expect(init.method).toBe("PATCH");
    expect(JSON.parse(init.body as string)).toEqual({ runner_id: "runner_abc" });
    expect(session?.runnerId).toBe("runner_abc");
    // host_id maps to hostId so off-sidebar sessions keep host-bound liveness.
    expect(session?.hostId).toBe("host_a1b2");
  });

  it("returns null when no runner is online", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ data: [] }));

    await expect(bindOnlyOnlineRunner("conv_abc")).resolves.toBeNull();
    expect(fetchMock).toHaveBeenCalledOnce();
  });

  it("fails loudly when multiple runners are online", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        data: [
          { runner_id: "runner_a", online: true },
          { runner_id: "runner_b", online: true },
        ],
      }),
    );

    await expect(bindOnlyOnlineRunner("conv_abc")).rejects.toThrow(/2 runners are online/);
  });

  it("PATCHes reasoning_effort without runner_id", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
        items: [],
      }),
    );

    await updateSession("conv_abc", { reasoningEffort: "high" });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({ reasoning_effort: "high" });
  });

  it("PATCHes model_override as snake_case", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
        items: [],
        model_override: "claude-opus-4-7",
      }),
    );

    const session = await updateSession("conv_abc", { modelOverride: "claude-opus-4-7" });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({ model_override: "claude-opus-4-7" });
    // Response is parsed into camelCase modelOverride for the store.
    expect(session.modelOverride).toBe("claude-opus-4-7");
  });

  it("PATCHes model_override='default' when modelOverride is null (matches REPL /model semantics)", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
        items: [],
        model_override: null,
      }),
    );

    await updateSession("conv_abc", { modelOverride: null });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    // ``null`` is encoded as ``"default"`` on the wire — same alias the
    // server accepts on its clear path, so the REPL's ``/model default``
    // and the UI's "clear" arrive at the same backend code.
    expect(JSON.parse(init.body as string)).toEqual({ model_override: "default" });
  });

  it("PATCHes collaboration_mode as a string", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
        items: [],
        labels: { "omnigent.codex_native.collaboration_mode": "plan" },
      }),
    );

    const session = await updateSession("conv_abc", { codexPlanMode: true });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({ collaboration_mode: "plan" });
    expect(session.labels?.["omnigent.codex_native.collaboration_mode"]).toBe("plan");
  });

  it("surfaces AP error messages from failed PATCHes", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse(
        {
          error: {
            code: "runner_unavailable",
            message: "Could not enter Plan mode: no live Codex runner is available.",
          },
        },
        { ok: false, status: 503 },
      ),
    );

    await expect(updateSession("conv_abc", { codexPlanMode: true })).rejects.toThrow(
      "Could not enter Plan mode",
    );
  });

  it("PATCHes cost_control_mode_override as snake_case", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
        items: [],
        cost_control_mode_override: "on",
      }),
    );

    const session = await updateSession("conv_abc", { costControlModeOverride: "on" });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({ cost_control_mode_override: "on" });
    // Response is parsed into camelCase for the store's canonical refresh.
    expect(session.costControlModeOverride).toBe("on");
  });

  it("PATCHes an explicit null to clear costControlModeOverride (no clear alias)", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
        items: [],
        cost_control_mode_override: null,
      }),
    );

    await updateSession("conv_abc", { costControlModeOverride: null });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    // Unlike model_override (whose clear is the "default" alias), "off" is a
    // real value for this field — the server's clear signal is the field
    // present with a JSON null. Sending an alias here would 400.
    expect(JSON.parse(init.body as string)).toEqual({ cost_control_mode_override: null });
  });

  it("PATCHes subagent_routing_override as snake_case and reads it back", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
        items: [],
        subagent_routing_override: "on",
      }),
    );

    const session = await updateSession("conv_abc", { subagentRoutingOverride: "on" });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({ subagent_routing_override: "on" });
    expect(session.subagentRoutingOverride).toBe("on");
  });

  it("PATCHes an explicit null to clear subagentRoutingOverride", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
        items: [],
        subagent_routing_override: null,
      }),
    );

    await updateSession("conv_abc", { subagentRoutingOverride: null });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    // "off" is a real value here too, so the clear signal is a JSON null. The
    // cleared session reads as Default, the same place "off" lands.
    expect(JSON.parse(init.body as string)).toEqual({ subagent_routing_override: null });
  });

  it("forwards silent:true for persistence-only session updates", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
        items: [],
        model_override: "claude-opus-4-7",
      }),
    );

    await updateSession("conv_abc", { modelOverride: "claude-opus-4-7", silent: true });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      model_override: "claude-opus-4-7",
      silent: true,
    });
  });
});

describe("getSession", () => {
  it.each([undefined, false, true])("reads side-chat settings support (%s)", async (supported) => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "side",
        agent_id: "agent",
        status: "idle",
        created_at: 0,
        side_chat_settings_supported: supported,
      }),
    );
    expect((await getSession("side")).sideChatSettingsSupported).toBe(supported === true);
  });

  it("GETs the sessions endpoint and parses the response", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "running",
        created_at: 1704067200,
        items: [],
        side_chat_parent_id: "conv_parent",
        side_chat_allowed: false,
      }),
    );

    const session = await getSession("conv_abc");

    expect(fetchMock).toHaveBeenCalledOnce();
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/sessions/conv_abc");
    expect(session.agentId).toBe("agent_xyz");
    expect(session.createdAt).toBe(1704067200);
    expect(session.sideChatParentId).toBe("conv_parent");
    expect(session.sideChatAllowed).toBe(false);
  });

  // The server keeps a background-agent wait at "running" for released headless
  // clients and names the agents beside it; the web reads that pair as waiting.
  it.each([
    ["running", [{ id: "a1", type: "subagent", description: "Audit" }], "waiting"],
    ["running", [], "running"],
    ["running", undefined, "running"],
    ["idle", [{ id: "a1" }], "idle"],
    ["waiting", undefined, "waiting"],
  ] as const)(
    "reads status %s with background agents %j as %s",
    async (status, backgroundAgents, expected) => {
      fetchMock.mockResolvedValueOnce(
        mockJsonResponse({
          id: "conv_abc",
          agent_id: "agent_xyz",
          status,
          created_at: 0,
          background_agents: backgroundAgents,
        }),
      );
      const session = await getSession("conv_abc");
      expect(session.status).toBe(expected);
      expect(session.backgroundAgents).toEqual(
        backgroundAgents !== undefined && backgroundAgents.length > 0
          ? backgroundAgents
          : undefined,
      );
    },
  );

  it("url-encodes the session id", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv with space",
        agent_id: "ag",
        status: "idle",
        created_at: 0,
      }),
    );
    await getSession("conv with space");
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/sessions/conv%20with%20space");
  });

  it("routes a hostless sub-agent child by its parent's host", async () => {
    // A sub-agent child runs on its parent's runner, whose tunnel lives on the
    // replica keyed by the PARENT's host. The child row carries no host_id of
    // its own, so its session-scoped requests must key by the parent — else
    // they land keyless on the default replica and read "runner offline".
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_routing_parent",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 0,
        host_id: "host_devbox",
      }),
    );
    await getSessionSlim("conv_routing_parent");

    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_routing_child",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 0,
        host_id: null,
        kind: "sub_agent",
        parent_session_id: "conv_routing_parent",
      }),
    );
    await getSessionSlim("conv_routing_child");

    expect(getSessionHost("conv_routing_child")).toBe("host_devbox");
  });

  it("resolves the routing host through an arbitrarily deep child chain", async () => {
    // Nesting has no depth limit; only the root is host-bound.
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_deep_0",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 0,
        host_id: "host_root",
      }),
    );
    await getSessionSlim("conv_deep_0");
    for (let depth = 1; depth <= 6; depth++) {
      fetchMock.mockResolvedValueOnce(
        mockJsonResponse({
          id: `conv_deep_${depth}`,
          agent_id: "agent_xyz",
          status: "idle",
          created_at: 0,
          host_id: null,
          kind: "sub_agent",
          parent_session_id: `conv_deep_${depth - 1}`,
        }),
      );
      // oxlint-disable-next-line no-await-in-loop
      await getSessionSlim(`conv_deep_${depth}`);
    }

    expect(getSessionHost("conv_deep_6")).toBe("host_root");
  });

  it("getSessionSlim skips items, liveness, and subtree usage", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
        items: [],
        usage_included: false,
        total_cost_usd: null,
        usage_by_model: null,
      }),
    );

    const session = await getSessionSlim("conv_abc");

    expect(fetchMock).toHaveBeenCalledOnce();
    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv_abc?include_items=false&include_liveness=false&include_usage=false",
    );
    expect(session.agentId).toBe("agent_xyz");
    expect(session.items).toEqual([]);
    expect(session.usageIncluded).toBe(false);
    expect(session.totalCostUsd).toBeNull();
    expect(session.usageByModel).toBeNull();
  });

  it("getSessionSlim can request a runner-backed state refresh", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 1704067200,
        items: [],
      }),
    );

    await getSessionSlim("conv_abc", { refreshState: true });

    expect(fetchMock).toHaveBeenCalledOnce();
    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv_abc?include_items=false&include_liveness=false&include_usage=false&refresh_state=true",
    );
  });

  it("treats an older server's snapshot as already including usage", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "agent_xyz",
        status: "idle",
        created_at: 0,
        total_cost_usd: 4.5,
      }),
    );

    const session = await getSessionSlim("conv_abc");

    expect(session.usageIncluded).toBe(true);
    expect(session.totalCostUsd).toBe(4.5);
  });

  it("maps permission_level from the wire to permissionLevel", async () => {
    // Regression for the bug where SessionResponseWire was missing
    // permission_level — the field was on the wire but dropped at the
    // parse boundary, so child sessions appeared as "no access" in the
    // UI even when the user owned the parent.
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "ag",
        status: "idle",
        created_at: 0,
        permission_level: 4,
      }),
    );
    const session = await getSession("conv_abc");
    expect(session.permissionLevel).toBe(4);
  });

  it("treats a missing permission_level as null", async () => {
    // The server omits the field when permissions are disabled.
    // ``sessionFromWire`` must default to null so callers can lean on
    // null-vs-numeric checks without optional-chaining everywhere.
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "ag",
        status: "idle",
        created_at: 0,
      }),
    );
    const session = await getSession("conv_abc");
    expect(session.permissionLevel).toBeNull();
  });

  it("maps archived from the wire onto the snapshot", async () => {
    // The snapshot is the only archived-flag carrier for a session opened
    // directly by URL (the default sidebar list excludes archived rows).
    // Dropping it at the parse boundary made the header kebab offer
    // "Archive" on an already-archived session.
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "ag",
        status: "idle",
        created_at: 0,
        archived: true,
      }),
    );
    const session = await getSession("conv_abc");
    expect(session.archived).toBe(true);
  });

  it("treats a missing archived flag as false", async () => {
    // Older servers / recorded fixtures omit the field; absent means active.
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_abc",
        agent_id: "ag",
        status: "idle",
        created_at: 0,
      }),
    );
    const session = await getSession("conv_abc");
    expect(session.archived).toBe(false);
  });

  it("maps parent_session_id from the wire to parentSessionId", async () => {
    // Child (sub-agent) sessions return their parent's id here so the
    // UI can mark the rail accordingly without an extra round-trip.
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_child",
        agent_id: "ag",
        status: "idle",
        created_at: 0,
        parent_session_id: "conv_parent",
      }),
    );
    const session = await getSession("conv_child");
    expect(session.parentSessionId).toBe("conv_parent");
  });

  it("maps title from the wire to the camelCase Session", async () => {
    // The sidebar's nested-child row reads ``session.title`` for the
    // display label. Without this mapping it falls back to a truncated
    // id, which is what we don't want.
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_child",
        agent_id: "ag",
        status: "idle",
        created_at: 0,
        title: "researcher:auth",
      }),
    );
    const session = await getSession("conv_child");
    expect(session.title).toBe("researcher:auth");
  });

  it("treats a missing parent_session_id as null", async () => {
    // Top-level (non-child) sessions omit the field entirely.
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_top",
        agent_id: "ag",
        status: "idle",
        created_at: 0,
      }),
    );
    const session = await getSession("conv_top");
    expect(session.parentSessionId).toBeNull();
  });
});

describe("getSessionUsage", () => {
  it("requests usage without items, liveness, or runner-backed state refresh", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv with space",
        total_cost_usd: 3.5,
        usage_by_model: {
          "model-a": { input_tokens: 10, total_cost_usd: 1 },
          "model-b": { output_tokens: 20, total_cost_usd: 2.5 },
        },
      }),
    );
    const controller = new AbortController();

    const usage = await getSessionUsage("conv with space", { signal: controller.signal });

    expect(fetchMock).toHaveBeenCalledOnce();
    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv%20with%20space?include_usage=true&include_items=false&include_liveness=false&refresh_state=false",
    );
    expect(fetchMock.mock.calls[0][1].signal).toBe(controller.signal);
    expect(usage).toEqual({
      id: "conv with space",
      totalCostUsd: 3.5,
      costHidden: false,
      usageByModel: {
        "model-a": {
          inputTokens: 10,
          outputTokens: null,
          totalTokens: null,
          cacheReadInputTokens: null,
          cacheCreationInputTokens: null,
          totalCostUsd: 1,
        },
        "model-b": {
          inputTokens: null,
          outputTokens: 20,
          totalTokens: null,
          cacheReadInputTokens: null,
          cacheCreationInputTokens: null,
          totalCostUsd: 2.5,
        },
      },
    });
  });

  it("ignores other snapshot fields without replacing host routing metadata", async () => {
    setSessionHost("conv_usage_projection", "host_current");
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        id: "conv_usage_projection",
        agent_id: "agent_old",
        host_id: "host_old",
        status: "failed",
        created_at: 0,
        items: [],
        total_cost_usd: 3.5,
        usage_by_model: null,
      }),
    );

    try {
      expect(await getSessionUsage("conv_usage_projection")).toEqual({
        id: "conv_usage_projection",
        totalCostUsd: 3.5,
        costHidden: false,
        usageByModel: null,
      });
      expect(getSessionHost("conv_usage_projection")).toBe("host_current");
    } finally {
      setSessionHost("conv_usage_projection", null);
    }
  });

  it.each([null, 0])("preserves unpriced versus priced-zero usage (%s)", async (cost) => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({ id: "conv_abc", total_cost_usd: cost, usage_by_model: null }),
    );

    expect(await getSessionUsage("conv_abc")).toEqual({
      id: "conv_abc",
      totalCostUsd: cost,
      costHidden: false,
      usageByModel: null,
    });
  });

  it("rejects a failed usage read instead of synthesizing zero spend", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({}, { ok: false, status: 503 }));

    await expect(getSessionUsage("conv_abc")).rejects.toMatchObject({ status: 503 });
  });
});

describe("keepBestOfNAttempt", () => {
  it("asks the server to keep one attempt, and surfaces its refusal", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        kept_session_id: "conv_a",
        archived_session_ids: ["conv_b"],
        updated_at: 1700000000,
      }),
    );
    expect(
      await keepBestOfNAttempt("conv_a", ["conv_b", "conv_c"], {
        deleteWorktrees: true,
        expectedKeptId: null,
      }),
    ).toEqual({ keptSessionId: "conv_a", archivedSessionIds: ["conv_b"], updatedAt: 1700000000 });
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_a/best-of-n/keep");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({
      archive_session_ids: ["conv_b", "conv_c"],
      delete_worktrees: true,
      expected_kept_session_id: null,
    });

    fetchMock.mockResolvedValueOnce(
      mockJsonResponse(
        { error: { code: "conflict", message: "Another Keep already chose attempt 'conv_b'" } },
        { ok: false, status: 409, statusText: "Conflict" },
      ),
    );
    await expect(
      keepBestOfNAttempt("conv_a", ["conv_b"], {
        deleteWorktrees: false,
        expectedKeptId: "conv_b",
      }),
    ).rejects.toMatchObject({
      status: 409,
    });
  });
});

describe("fetchFirstUserPrompt", () => {
  it("returns the oldest visible user prompt with text", async () => {
    // The first page holds only context, an attachment and a reply; the prompt is on the next.
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        object: "list",
        data: [
          {
            id: "m0",
            type: "message",
            role: "user",
            is_meta: true,
            content: [{ type: "input_text", text: "context" }],
          },
          {
            id: "m1",
            type: "message",
            role: "user",
            content: [{ type: "input_file", file_id: "f" }],
          },
          {
            id: "m2",
            type: "message",
            role: "assistant",
            content: [{ type: "output_text", text: "Hi" }],
          },
        ],
        last_id: "m2",
        has_more: true,
      }),
    );
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        object: "list",
        data: [
          {
            id: "m3",
            type: "message",
            role: "user",
            content: [
              { type: "input_text", text: "Fix it" },
              { type: "input_text", text: "now" },
            ],
          },
        ],
        last_id: "m3",
        has_more: true,
      }),
    );
    const controller = new AbortController();

    expect(await fetchFirstUserPrompt("sess_1", controller.signal)).toBe("Fix it\nnow");
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/v1/sessions/sess_1/items?limit=100&order=asc&type=message",
      "/v1/sessions/sess_1/items?limit=100&order=asc&type=message&after=m2",
    ]);
    for (const [, init] of fetchMock.mock.calls)
      expect((init as RequestInit).signal).toBe(controller.signal);
  });

  it("returns null once the whole history has no prompt", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        object: "list",
        data: [{ id: "m1", type: "message", role: "assistant", content: [] }],
        last_id: "m1",
        has_more: true,
      }),
    );
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({ object: "list", data: [], has_more: false }),
    );
    expect(await fetchFirstUserPrompt("sess_1")).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("stops when the history cursor doesn't move", async () => {
    const stuck = () =>
      mockJsonResponse({
        object: "list",
        data: [{ id: "m1", type: "message", role: "assistant", content: [] }],
        last_id: "m1",
        has_more: true,
      });
    fetchMock.mockResolvedValueOnce(stuck()).mockResolvedValueOnce(stuck());
    expect(await fetchFirstUserPrompt("sess_1")).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("gives up after a bounded number of pages without a prompt", async () => {
    let page = 0;
    fetchMock.mockImplementation(async () => {
      page += 1;
      return mockJsonResponse({
        object: "list",
        data: [{ id: `m${page}`, type: "message", role: "assistant", content: [] }],
        last_id: `m${page}`,
        has_more: true,
      });
    });
    expect(await fetchFirstUserPrompt("sess_1")).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(FIRST_USER_PROMPT_PAGE_BUDGET);
  });
});

describe("fetchRewindPrompts", () => {
  it("lists user prompts newest first across message pages, skipping hidden context", async () => {
    const message = (id: string, role: string, text: string, extra = {}) => ({
      id,
      type: "message",
      role,
      content: [{ type: role === "user" ? "input_text" : "output_text", text }],
      ...extra,
    });
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        object: "list",
        data: [
          message("msg_a2", "assistant", "Done"),
          message("msg_q2", "user", "Add parser tests"),
          message("msg_skill", "user", "skill body", { is_meta: true }),
        ],
        last_id: "msg_skill",
        has_more: true,
      }),
    );
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        object: "list",
        data: [
          message("msg_q1", "user", "Write the parser"),
          // Attachment-only: still a prompt to rewind to, with no text.
          {
            id: "msg_file",
            type: "message",
            role: "user",
            content: [{ type: "input_file", file_id: "file_notes", filename: "notes.txt" }],
          },
        ],
        last_id: "msg_file",
        has_more: false,
      }),
    );

    const { prompts, olderCursor } = await fetchRewindPrompts("sess_1");

    expect(prompts.map((prompt) => [prompt.itemId, prompt.text])).toEqual([
      ["msg_q2", "Add parser tests"],
      ["msg_q1", "Write the parser"],
      ["msg_file", ""],
    ]);
    expect(olderCursor).toBeNull();
    expect(fetchMock.mock.calls[0]![0]).toBe(
      "/v1/sessions/sess_1/items?limit=200&order=desc&type=message",
    );
    expect(fetchMock.mock.calls[1]![0]).toBe(
      "/v1/sessions/sess_1/items?limit=200&order=desc&type=message&after=msg_skill",
    );
  });

  it("stops after five pages and continues from the cursor it returns", async () => {
    const page = (id: string, hasMore: boolean) =>
      mockJsonResponse({
        object: "list",
        data: [{ id, type: "message", role: "user", content: [{ type: "input_text", text: id }] }],
        last_id: id,
        has_more: hasMore,
      });
    for (const id of ["msg_p1", "msg_p2", "msg_p3", "msg_p4", "msg_p5"])
      fetchMock.mockResolvedValueOnce(page(id, true));
    fetchMock.mockResolvedValueOnce(page("msg_oldest", false));

    const newest = await fetchRewindPrompts("sess_1");

    expect(newest.prompts.map((prompt) => prompt.itemId)).toEqual([
      "msg_p1",
      "msg_p2",
      "msg_p3",
      "msg_p4",
      "msg_p5",
    ]);
    expect(newest.olderCursor).toBe("msg_p5");
    expect(fetchMock).toHaveBeenCalledTimes(5);

    const older = await fetchRewindPrompts("sess_1", undefined, newest.olderCursor);

    expect(older).toEqual({
      prompts: [{ itemId: "msg_oldest", text: "msg_oldest", createdAt: undefined }],
      olderCursor: null,
    });
    expect(fetchMock.mock.calls[5]![0]).toBe(
      "/v1/sessions/sess_1/items?limit=200&order=desc&type=message&after=msg_p5",
    );
  });
});

describe("exportSessionTranscript", () => {
  it("writes session_meta first, then every item in ascending order", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({ id: "sess_1", object: "conversation", title: "Planning" }),
    );
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        object: "list",
        data: [
          { id: "msg_1", type: "message", role: "user" },
          { id: "msg_2", type: "message", role: "assistant" },
        ],
        first_id: "msg_1",
        last_id: "msg_2",
        has_more: false,
      }),
    );

    const jsonl = await exportSessionTranscript("sess_1");

    expect(fetchMock.mock.calls[0]![0]).toBe(
      "/v1/sessions/sess_1?include_items=false&include_liveness=false",
    );
    expect(fetchMock.mock.calls[1]![0]).toBe("/v1/sessions/sess_1/items?limit=500&order=asc");

    expect(jsonl.endsWith("\n")).toBe(true);
    const records = jsonl
      .trimEnd()
      .split("\n")
      .map((line) => JSON.parse(line) as Record<string, unknown>);
    expect(records.map((r) => r.record_type)).toEqual(["session_meta", "item", "item"]);
    expect(records[0]).toMatchObject({ id: "sess_1", title: "Planning" });
    expect(records.slice(1).map((r) => r.id)).toEqual(["msg_1", "msg_2"]);
  });

  it("pages forward with after=<last_id> until has_more is false", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ id: "sess_1" }));
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        object: "list",
        data: [{ id: "msg_1" }],
        last_id: "msg_1",
        has_more: true,
      }),
    );
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        object: "list",
        data: [{ id: "msg_2" }],
        last_id: "msg_2",
        has_more: false,
      }),
    );

    const jsonl = await exportSessionTranscript("sess_1");

    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(fetchMock.mock.calls[2]![0]).toBe(
      "/v1/sessions/sess_1/items?limit=500&order=asc&after=msg_1",
    );
    const ids = jsonl
      .trimEnd()
      .split("\n")
      .slice(1)
      .map((line) => (JSON.parse(line) as { id: string }).id);
    expect(ids).toEqual(["msg_1", "msg_2"]);
  });
});

describe("getSessionContextBreakdown", () => {
  it("encodes the session ID, forwards the signal, and maps the response", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        measured: { total_tokens: 300, context_window: 1000 },
        categories: [
          {
            kind: "history",
            source: "estimated",
            tokens: 0,
            origin: "runner",
            count: 0,
            detail: "Empty",
          },
          { kind: "tools", source: "unknown" },
        ],
        attachments: [
          {
            file_id: "file_1",
            filename: "example.txt",
            content_type: "text/plain",
            bytes: 40,
            delivery: "inline",
            estimated_tokens: 10,
          },
          { delivery: "missing" },
        ],
        estimates_exceed_measured: true,
        bytes_per_token: 5,
      }),
    );
    const { signal } = new AbortController();

    expect(await getSessionContextBreakdown("session/with space", { signal })).toEqual({
      measured: { totalTokens: 300, contextWindow: 1000 },
      categories: [
        {
          kind: "history",
          source: "estimated",
          tokens: 0,
          origin: "runner",
          count: 0,
          detail: "Empty",
        },
        {
          kind: "tools",
          source: "unknown",
          tokens: null,
          origin: "server",
          count: null,
          detail: null,
        },
      ],
      attachments: [
        {
          fileId: "file_1",
          filename: "example.txt",
          contentType: "text/plain",
          bytes: 40,
          delivery: "inline",
          estimatedTokens: 10,
        },
        {
          fileId: null,
          filename: null,
          contentType: null,
          bytes: null,
          delivery: "missing",
          estimatedTokens: null,
        },
      ],
      estimatesExceedMeasured: true,
      bytesPerToken: 5,
    });
    expect(fetchMock).toHaveBeenCalledWith(
      "/v1/sessions/session%2Fwith%20space/context-breakdown",
      expect.objectContaining({ signal }),
    );
  });

  it("defaults missing totals, rows, and estimate metadata", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({}));
    expect(await getSessionContextBreakdown("conv_1")).toEqual({
      measured: null,
      categories: [],
      attachments: [],
      estimatesExceedMeasured: false,
      bytesPerToken: 4,
    });
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ measured: { total_tokens: 0 } }));
    expect((await getSessionContextBreakdown("conv_1")).measured).toEqual({
      totalTokens: 0,
      contextWindow: null,
    });
  });

  it("propagates a 404 when the server lacks the endpoint", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({ detail: "Not Found" }, { ok: false, status: 404 }),
    );
    await expect(getSessionContextBreakdown("conv_1")).rejects.toMatchObject({
      name: "ApiError",
      status: 404,
      message: "Not Found",
    });
  });
});

describe("fetchSessionItemsPage", () => {
  it("requests the newest page (order=desc) and returns items oldest-to-newest", async () => {
    // Server returns newest-first; the helper must reverse to chronological
    // so history renders in the same order the live stream appends.
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        object: "list",
        data: [
          {
            id: "msg_2",
            response_id: "resp_2",
            type: "message",
            role: "assistant",
            status: "completed",
            model: "agent_xyz",
            content: [{ type: "output_text", text: "second" }],
          },
          {
            id: "msg_1",
            response_id: "resp_1",
            type: "message",
            role: "user",
            status: "completed",
            content: [{ type: "input_text", text: "first" }],
          },
        ],
        first_id: "msg_2",
        last_id: "msg_1",
        has_more: true,
      }),
    );

    const page = await fetchSessionItemsPage("conv with space");

    // Reversed to chronological: oldest (msg_1) first. Dropping the
    // reverse would render the conversation backwards.
    expect(page.items.map((item) => item.id)).toEqual(["msg_1", "msg_2"]);
    // `has_more` surfaces as `hasMore` so the store can arm scroll-up loading.
    expect(page.hasMore).toBe(true);
    // One descending request at the default page size, no cursor.
    expect(fetchMock).toHaveBeenCalledOnce();
    expect(String(fetchMock.mock.calls[0]![0])).toBe(
      `/v1/sessions/conv%20with%20space/items?limit=${SESSION_HISTORY_PAGE_SIZE}&order=desc`,
    );
  });

  it("pages backwards via an `after` cursor in descending order when olderThan is set", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        object: "list",
        data: [],
        first_id: null,
        last_id: null,
        has_more: false,
      }),
    );

    const page = await fetchSessionItemsPage("conv_abc", { olderThan: "msg_50", limit: 25 });

    expect(page.items).toEqual([]);
    expect(page.hasMore).toBe(false);
    // olderThan maps to the server's `after` cursor: under order=desc,
    // "after" means lower position = older items. Sending `before` here
    // (the pre-fix shape) would return the conversation's start instead.
    expect(String(fetchMock.mock.calls[0]![0])).toBe(
      "/v1/sessions/conv_abc/items?limit=25&order=desc&after=msg_50",
    );
  });
});

describe("postEvent", () => {
  it("POSTs the event body verbatim and returns {queued, itemId}", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ queued: true, item_id: "ci_123" }));
    const event = {
      type: "message",
      data: { role: "user", content: [{ type: "input_text", text: "hi" }] },
    };

    const out = await postEvent("conv_abc", event);

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_abc/events");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual(event);
    expect(out).toEqual({ queued: true, itemId: "ci_123" });
  });

  it("reports an expired sign-in when the POST is answered with a login page", async () => {
    // The auth edge's 200 login page: a body that is not JSON, served as text/html.
    fetchMock.mockResolvedValueOnce({
      ok: true,
      status: 200,
      statusText: "OK",
      headers: new Headers({ "content-type": "text/html; charset=utf-8" }),
      json: async () => {
        throw new SyntaxError("Unexpected token '<'");
      },
    });

    const error = await postEvent("conv_abc", { type: "clear", data: {} }).catch((e: unknown) => e);

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 401, code: "sign_in_expired" });
  });

  it("reads the session a claude-sdk clear continued in", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ queued: false, session_id: "conv_new" }));

    const out = await postEvent("conv_abc", { type: "clear", data: {} });

    expect(out.sessionId).toBe("conv_new");
  });

  it("surfaces 4xx as a thrown error (does not silently swallow)", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({}, { ok: false, status: 422 }));
    await expect(postEvent("conv_abc", { type: "bogus", data: {} })).rejects.toThrow(/422/);
  });

  it("sends the local opt-out header when background titles are disabled", async () => {
    localStorage.setItem(BACKGROUND_SESSION_TITLES_STORAGE_KEY, "off");
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ queued: true }));

    await postEvent("conv_abc", { type: "message", data: {} });

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(new Headers(init.headers).get("X-Omnigent-Background-Session-Titles")).toBe("off");
  });

  it("reads pending_id for a native-terminal message", async () => {
    // Native sessions return a pending-input id instead of an item_id.
    // The id identifies the snapshot's replayed bubble on rebind and is
    // the clearedPendingId the consume event carries to drop it. The
    // store does NOT swap its live optimistic bubble to this id (it
    // keeps the temp id for React-key stability); this test only asserts
    // the field is parsed off the response. Dropping the parse would
    // strand the snapshot-replayed bubble on rebind.
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({ queued: true, pending_id: "pending_abc123" }),
    );
    const out = await postEvent("conv_native", {
      type: "message",
      data: { role: "user", content: [{ type: "input_text", text: "hi" }] },
    });
    expect(out.pendingId).toBe("pending_abc123");
    expect(out.itemId).toBeUndefined();
  });
});

describe("openSessionStream", () => {
  it("opens GET /v1/sessions/{id}/stream with the supplied signal", () => {
    const signal = new AbortController().signal;
    fetchMock.mockResolvedValueOnce(mockJsonResponse({}));

    openSessionStream("conv_abc", signal);

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_abc/stream");
    expect(new Headers(init.headers).get("Accept")).toBe("text/event-stream");
    expect(init.signal).toBe(signal);
  });
});

describe("interrupt", () => {
  it.each([undefined, "codex_turn_side_1"])(
    "posts an interrupt with the optional observed response id %s",
    async (responseId) => {
      fetchMock.mockResolvedValueOnce(mockJsonResponse({ queued: false }));

      const out = await interrupt("conv_abc", responseId);

      const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
      expect(url).toBe("/v1/sessions/conv_abc/events");
      expect(JSON.parse(init.body as string)).toEqual({
        type: "interrupt",
        data: responseId ? { response_id: responseId } : {},
      });
      expect(out.queued).toBe(false);
    },
  );
});

describe("stopSession", () => {
  it("posts {type: 'stop_session', data: {}} to the events endpoint", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ queued: false }));

    const out = await stopSession("conv_abc");

    // The server's owner gate + runner dispatch hinge on this exact
    // discriminator. A wrong type would 400 at the route or land as
    // an unknown event, making the Stop button a silent no-op.
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_abc/events");
    expect(JSON.parse(init.body as string)).toEqual({ type: "stop_session", data: {} });
    expect(out.queued).toBe(false);
  });
});

describe("continueFailedTurn", () => {
  it.each([
    { queued: true, item_id: "ci_retry" },
    { queued: true, pending_id: "pending_retry" },
  ])("submits a continuation for an accepted retry: %o", async (response) => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse(response));

    await continueFailedTurn("conv_retry");

    expect(fetchMock).toHaveBeenCalledOnce();
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_retry/events");
    expect(init.method).toBe("POST");
    expect(JSON.parse(init.body as string)).toEqual({
      type: "message",
      data: {
        role: "user",
        content: [
          {
            type: "input_text",
            text: "Please continue from where you left off.",
          },
        ],
      },
    });
  });

  it("shares one in-flight continuation across error cards in the same session", async () => {
    let finishRetry: ((response: Response) => void) | undefined;
    fetchMock.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finishRetry = resolve;
        }),
    );

    const first = continueFailedTurn("conv_retry");
    const second = continueFailedTurn("conv_retry");

    expect(second).toBe(first);
    expect(fetchMock).toHaveBeenCalledOnce();
    finishRetry?.(mockJsonResponse({ queued: true }));
    await Promise.all([first, second]);

    fetchMock.mockResolvedValueOnce(mockJsonResponse({ queued: true }));
    await continueFailedTurn("conv_retry");
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("releases a shared failed attempt so a later retry can succeed", async () => {
    let finishRetry: ((response: Response) => void) | undefined;
    fetchMock.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finishRetry = resolve;
        }),
    );

    const first = continueFailedTurn("conv_retry");
    const second = continueFailedTurn("conv_retry");
    const outcomes = Promise.allSettled([first, second]);
    finishRetry?.(mockJsonResponse({ queued: false, denied: true }));

    expect(await outcomes).toEqual([
      { status: "rejected", reason: new Error("The retry was blocked by a policy") },
      { status: "rejected", reason: new Error("The retry was blocked by a policy") },
    ]);
    expect(fetchMock).toHaveBeenCalledOnce();

    fetchMock.mockResolvedValueOnce(mockJsonResponse({ queued: true }));
    await continueFailedTurn("conv_retry");
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("allows different sessions to retry independently", async () => {
    let finishFirst: ((response: Response) => void) | undefined;
    fetchMock.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finishFirst = resolve;
        }),
    );
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ queued: true }));

    const first = continueFailedTurn("conv_first");
    await continueFailedTurn("conv_second");

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/v1/sessions/conv_first/events",
      "/v1/sessions/conv_second/events",
    ]);
    finishFirst?.(mockJsonResponse({ queued: true }));
    await first;
  });

  it("rejects policy denials so the error card remains actionable", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ queued: false, denied: true }));

    await expect(continueFailedTurn("conv_retry")).rejects.toThrow(
      "The retry was blocked by a policy",
    );
  });

  it("rejects a response that did not queue a continuation", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ queued: false }));

    await expect(continueFailedTurn("conv_retry")).rejects.toThrow("The retry was not accepted");
  });

  it("propagates the server's dispatch error", async () => {
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse(
        { error: { code: "runner_unavailable", message: "The host is offline" } },
        { ok: false, status: 503 },
      ),
    );

    await expect(continueFailedTurn("conv_retry")).rejects.toMatchObject({
      code: "runner_unavailable",
      message: "The host is offline",
      status: 503,
    });
  });
});

describe("approve", () => {
  it("POSTs the MCP-shape result to the elicitation's resolve URL", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ queued: false }));

    await approve("conv_abc", "elic_xyz", {
      action: "accept",
      content: { confirm: true },
    });

    // URL-based elicitation: the elicitation id rides in the URL
    // path, not the body. Pinning the exact URL guards against the
    // verdict regressing to a generic `approval` event on `/events`.
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_abc/elicitations/elic_xyz/resolve");
    expect(JSON.parse(init.body as string)).toEqual({
      action: "accept",
      content: { confirm: true },
    });
  });

  it("omits content when not supplied", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({ queued: false }));
    await approve("conv_abc", "elic_xyz", { action: "decline" });

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_abc/elicitations/elic_xyz/resolve");
    expect(JSON.parse(init.body as string)).toEqual({ action: "decline" });
  });
});

describe("importLocalSessions", () => {
  it("sends the browser tools mode header on the import request", async () => {
    const win = window as unknown as { omnigentDesktop?: unknown };
    const before = win.omnigentDesktop;
    win.omnigentDesktop = { browserTabs: () => undefined };
    try {
      fetchMock.mockResolvedValueOnce(
        mockNdjsonResponse([
          JSON.stringify({ event: "done", imported: 0, already_imported: 0, failed: 0 }),
        ]),
      );
      await importLocalSessions("host_1", "all", 25);
      const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
      expect(url).toBe("/v1/imports/local/stream");
      expect(new Headers(init.headers).get("X-Omnigent-Browser-Agent-Tools")).toBe("on");
    } finally {
      win.omnigentDesktop = before;
    }
  });

  it("streams each session through onSession and returns the final tally", async () => {
    fetchMock.mockResolvedValueOnce(
      mockNdjsonResponse([
        JSON.stringify({ event: "session", session_id: "c1", title: "First" }),
        JSON.stringify({ event: "session", session_id: "c2", title: null }),
        JSON.stringify({ event: "done", imported: 2, already_imported: 1, failed: 0 }),
      ]),
    );

    const seen: string[] = [];
    const result = await importLocalSessions("host_1", "all", 25, (s) => seen.push(s.id));

    expect(seen).toEqual(["c1", "c2"]);
    expect(result).toEqual({
      imported: 2,
      alreadyImported: 1,
      failed: 0,
      sessions: [
        { id: "c1", title: "First" },
        { id: "c2", title: null },
      ],
      failures: [],
    });
    // Hits the streaming endpoint with the snake_case body.
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/imports/local/stream");
    expect(JSON.parse(init.body as string)).toEqual({
      host_id: "host_1",
      source: "all",
      limit: 25,
    });
  });

  it("collects per-session failure reasons from failed events and the tally", async () => {
    fetchMock.mockResolvedValueOnce(
      mockNdjsonResponse([
        JSON.stringify({ event: "session", session_id: "c1", title: "Good" }),
        JSON.stringify({
          event: "failed",
          external_session_id: "bad-1",
          source: "codex",
          reason: "No visible messages to import.",
        }),
        JSON.stringify({
          event: "done",
          imported: 1,
          already_imported: 0,
          failed: 1,
          failures: [
            { external_session_id: "bad-1", source: "codex", reason: "No visible messages." },
          ],
        }),
      ]),
    );

    const result = await importLocalSessions("host_1", "all", 25);

    expect(result.imported).toBe(1);
    expect(result.failed).toBe(1);
    expect(result.failures).toEqual([
      { externalSessionId: "bad-1", source: "codex", reason: "No visible messages to import." },
    ]);
  });

  it("throws the server's message on a mid-stream error, keeping delivered sessions", async () => {
    fetchMock.mockResolvedValueOnce(
      mockNdjsonResponse([
        JSON.stringify({ event: "session", session_id: "c1", title: "First" }),
        JSON.stringify({ event: "error", message: "host stalled mid-import" }),
        JSON.stringify({ event: "done", imported: 1, already_imported: 0, failed: 0 }),
      ]),
    );

    const seen: string[] = [];
    await expect(importLocalSessions("h", "claude", 10, (s) => seen.push(s.id))).rejects.toThrow(
      "host stalled mid-import",
    );
    // The session that streamed before the error was still handed to the caller.
    expect(seen).toEqual(["c1"]);
  });

  it("throws with the delivered count when the stream closes before done", async () => {
    // A proxy ending the body early drops the terminal tally. Resolving would
    // report "Imported 0" beside sessions that did import.
    fetchMock.mockResolvedValueOnce(
      mockNdjsonResponse([
        JSON.stringify({ event: "session", session_id: "c1", title: "First" }),
        JSON.stringify({ event: "session", session_id: "c2", title: "Second" }),
      ]),
    );

    const seen: string[] = [];
    await expect(importLocalSessions("h", "all", 25, (s) => seen.push(s.id))).rejects.toThrow(
      "The import stopped before it could finish. 2 sessions were imported. " +
        "Import again to pick up the rest.",
    );
    expect(seen).toEqual(["c1", "c2"]);
  });

  it("throws when the stream closes before done with nothing delivered", async () => {
    fetchMock.mockResolvedValueOnce(mockNdjsonResponse([]));

    await expect(importLocalSessions("h", "claude", 10)).rejects.toThrow(
      "The import stopped before it could finish. 0 sessions were imported.",
    );
  });

  it("resolves a by-ID import whose session arrived even without done", async () => {
    // The one requested session was saved before it streamed, so nothing is left to do.
    fetchMock.mockResolvedValueOnce(
      mockNdjsonResponse([JSON.stringify({ event: "session", session_id: "c1", title: "Exact" })]),
    );

    const result = await importLocalSessions("h", "codex", 25, undefined, "session-exact");

    expect(result).toEqual({
      imported: 1,
      alreadyImported: 0,
      failed: 0,
      sessions: [{ id: "c1", title: "Exact" }],
      failures: [],
    });
  });

  it("throws a retry message when a by-ID import ends before done with nothing delivered", async () => {
    fetchMock.mockResolvedValueOnce(mockNdjsonResponse([]));

    await expect(importLocalSessions("h", "codex", 25, undefined, "session-exact")).rejects.toThrow(
      "The import stopped before it could finish. Try importing it again.",
    );
  });

  it("sends an exact session ID with its harness", async () => {
    fetchMock.mockResolvedValueOnce(
      mockNdjsonResponse([
        JSON.stringify({ event: "session", session_id: "c1", title: "Exact" }),
        JSON.stringify({ event: "done", imported: 1, already_imported: 0, failed: 0 }),
      ]),
    );

    await importLocalSessions("host_1", "codex", 25, undefined, "session-exact");

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(JSON.parse(init.body as string)).toEqual({
      host_id: "host_1",
      source: "codex",
      limit: 25,
      session_id: "session-exact",
    });
  });

  it("does not fall back to a server that cannot distinguish an exact import", async () => {
    fetchMock.mockResolvedValueOnce(mockJsonResponse({}, { ok: false, status: 404 }));

    await expect(
      importLocalSessions("host_1", "codex", 25, undefined, "session-exact"),
    ).rejects.toThrow("Direct session import is not supported");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("falls back to the buffered endpoint when the stream endpoint 404s", async () => {
    // Old server: the streaming endpoint is absent, so the client retries the
    // buffered one and delivers every session through onSession at once.
    fetchMock.mockResolvedValueOnce(mockJsonResponse({}, { ok: false, status: 404 }));
    fetchMock.mockResolvedValueOnce(
      mockJsonResponse({
        imported: 2,
        already_imported: 1,
        failed: 0,
        sessions: [
          { session_id: "c1", title: "First" },
          { session_id: "c2", title: null },
        ],
      }),
    );

    const seen: string[] = [];
    const result = await importLocalSessions("host_1", "all", 25, (s) => seen.push(s.id));

    expect(seen).toEqual(["c1", "c2"]);
    expect(result).toEqual({
      imported: 2,
      alreadyImported: 1,
      failed: 0,
      sessions: [
        { id: "c1", title: "First" },
        { id: "c2", title: null },
      ],
      failures: [],
    });
    // First the stream endpoint (404), then the buffered fallback.
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/imports/local/stream");
    expect(fetchMock.mock.calls[1][0]).toBe("/v1/imports/local");
  });
});
