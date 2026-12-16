// Guards the chat's mandate proposal card: when a fenced block becomes one, and its states.
import { onlineManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { factoryKeys } from "@/lib/factoryApi";
import { LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ } from "@/lib/permissionsApi";
import { APP_QUERY_DEFAULTS } from "@/lib/queryRetry";
import type { RenderItem } from "@/lib/renderItems";
import { BlockRenderer } from "./BlockRenderer";

const copyTextMock = vi.hoisted(() => vi.fn(async (_text: string) => undefined));
vi.mock("@/lib/clipboard", () => ({ copyText: copyTextMock }));

// A Factory Lead's reply points to its proposal with a fenced block, against a fake server.
const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const PROJECT = `/v1/projects/${PROJECT_ID}`;
const SESSION = "lead-session-42";
const PROPOSAL = "a".repeat(32);
const NEWER = "b".repeat(32);
const PROPOSED = "## Goals\nShip daily.";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

const fence = (body: string, language = "factory-mandate-proposal") =>
  `\`\`\`${language}\n${body}\n\`\`\``;

function reply(text: string, itemId = "t1"): RenderItem {
  return { kind: "text", itemId, text, final: true };
}

const proposalReply = (id = PROPOSAL, itemId = "t1") =>
  reply(`Review my draft:\n\n${fence(`{"id": "${id}"}`)}`, itemId);

interface Proposal {
  id: string;
  text: string;
  source_session_id: string | null;
  updated_at: number;
}

/** Serves the project's settings, its pending proposals and resolved outcomes. */
function serve({
  level = LEVEL_MANAGE,
  pending = [PROPOSAL] as string[],
  editedAccepts = true,
  mandate = "## Goals\nShip weekly.",
  sessions = [] as (string | null)[],
  listRefused = false,
  hiddenFromFirstList = false,
  // Proposals still listed, and read pending, though their session replaced them, as an older
  // server keeps them or a failed cleanup leaves them; it says so. Unset, it says nothing, as
  // the oldest servers don't. This server resolves them instead (see replaceWithNewer).
  replacedIds = undefined as string[] | undefined,
} = {}) {
  const state = {
    mandate,
    proposals: pending.map((id, index): Proposal => ({
      id,
      text: id === PROPOSAL ? PROPOSED : "## Goals\nShip hourly.",
      source_session_id: index < sessions.length ? sessions[index]! : SESSION,
      updated_at: index + 1,
    })),
    outcomes: new Map<string, { state: string; text: string }>(),
    requests: [] as { method: string; path: string; body: unknown }[],
    // Holds list replies, each with the proposals as they stood when it was asked.
    listGate: null as Promise<void> | null,
    // Holds accept replies, after the server has saved and deleted the proposal.
    acceptGate: null as Promise<void> | null,
    // Holds state replies, each with the proposal's state as it was when asked.
    stateGate: null as Promise<void> | null,
    listReads: 0,
    replacedIds,
  };
  const settings = () => ({
    project_id: PROJECT_ID,
    enabled: true,
    beta_available: true,
    mandate: state.mandate,
    stages: { stages: [{ id: "open", name: "Open" }] },
    permission_level: level,
  });
  const proposals = `${PROJECT}/factory/mandate-proposals`;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const method = init?.method ?? "GET";
      const body = typeof init?.body === "string" ? (JSON.parse(init.body) as unknown) : undefined;
      state.requests.push({ method, path: url.pathname, body });
      const json = (value: unknown, status = 200) => Response.json(value, { status });
      const notFound = () => json({ error: { code: "not_found", message: "Not found" } }, 404);
      if (url.pathname === `${PROJECT}/factory`) return json(settings());
      if (url.pathname === "/v1/factory/shared-projects")
        return json({ data: [{ id: PROJECT_ID, name: "Payments" }], next_cursor: null });
      if (url.pathname === proposals && method === "GET") {
        if (listRefused) return json({ error: { code: "forbidden", message: "No access" } }, 403);
        state.listReads += 1;
        if (hiddenFromFirstList && state.listReads === 1)
          return json({ items: [], next_cursor: null });
        const snapshot = state.proposals.map((item) =>
          state.replacedIds === undefined
            ? item
            : { ...item, replaced: state.replacedIds.includes(item.id) },
        );
        if (state.listGate) await state.listGate;
        return json({ items: snapshot, next_cursor: null });
      }
      const action = new RegExp(`^${proposals}/([^/]+)(?:/(accept|accept-edited|dismiss))?$`).exec(
        url.pathname,
      );
      if (action) {
        const [, id, verb] = action;
        const listed = state.proposals.find((item) => item.id === id);
        if (verb === undefined) {
          if (listed) {
            const asked = {
              id,
              state: "pending",
              text: listed.text,
              ...(state.replacedIds === undefined
                ? {}
                : { replaced: state.replacedIds.includes(id!) }),
            };
            if (state.stateGate) await state.stateGate;
            return json(asked);
          }
          const outcome = state.outcomes.get(id!);
          return outcome ? json({ id, ...outcome }) : notFound();
        }
        // A server from before edited accepts has no such route.
        if (verb === "accept-edited" && !editedAccepts) return json({ detail: "Not Found" }, 404);
        if (!listed) return notFound();
        state.proposals = state.proposals.filter((item) => item !== listed);
        const edited = verb === "accept-edited" ? (body as { text: string }).text : undefined;
        const saved = edited !== undefined && edited !== listed.text;
        if (verb !== "dismiss") state.mandate = edited ?? listed.text;
        const outcome = verb === "dismiss" ? "dismissed" : saved ? "edited" : "accepted";
        state.outcomes.set(id!, { state: outcome, text: listed.text });
        if (verb === "dismiss") return json({ dismissed: true });
        if (state.acceptGate) await state.acceptGate;
        return json(verb === "accept" ? { accepted: true } : { accepted: true, edited: saved });
      }
      throw new Error(`Unexpected request: ${method} ${url.pathname}`);
    }),
  );
  return state;
}

/** The Lead proposes again, so the server resolves the card's proposal as replaced. */
function replaceWithNewer(server: ReturnType<typeof serve>) {
  server.proposals = server.proposals.filter((item) => item.id !== PROPOSAL);
  server.outcomes.set(PROPOSAL, { state: "replaced", text: PROPOSED });
  server.proposals.push({
    id: NEWER,
    text: "## Goals\nShip hourly.",
    source_session_id: SESSION,
    updated_at: 2,
  });
}

function renderTranscript(
  items: RenderItem[],
  {
    roleSession = true,
    factory = true,
    owned = false,
  }: { roleSession?: boolean; factory?: boolean; owned?: boolean } = {},
) {
  // The app's own defaults, which don't re-read on focus unless a query asks to.
  const client = new QueryClient({
    defaultOptions: { queries: { ...APP_QUERY_DEFAULTS, retry: false } },
  });
  client.setQueryData(["session", SESSION], {
    projectId: PROJECT_ID,
    labels: roleSession ? { "omnigent.project_identity_id": "orchestrator" } : {},
  });
  // The viewer's own projects; a project shared with them is named from the shared list.
  client.setQueryData(["projects"], owned ? [{ id: PROJECT_ID, name: "Payments" }] : []);
  const view = render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: factory }}>
        <MemoryRouter>
          <ConversationScopeContext.Provider value={SESSION}>
            <BlockRenderer items={items} sessionStatus="idle" />
          </ConversationScopeContext.Provider>
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return { client, view };
}

const card = () => screen.getByRole("region", { name: "Mandate proposal" });
const statusOf = async (label: string) =>
  expect(await within(card()).findByText(`· ${label}`)).toBeInTheDocument();
const codeBlocks = (container: HTMLElement) => container.querySelectorAll(".chat-code-block");

describe("a factory-mandate-proposal block", () => {
  it("renders as the card, with the proposal's text from the server", async () => {
    const server = serve();
    const { view } = renderTranscript([proposalReply()]);
    await statusOf("Waiting for review");
    expect(within(card()).getByRole("heading", { name: "Goals" })).toBeInTheDocument();
    expect(within(card()).getByText("Ship daily.")).toBeInTheDocument();
    expect(codeBlocks(view.container)).toHaveLength(0);
    // The pending list has it, so it reads no state of its own.
    expect(server.requests.map((request) => request.path)).not.toContain(
      `${PROJECT}/factory/mandate-proposals/${PROPOSAL}`,
    );
  });

  it.each([
    ["an invalid block", fence(`{"id": "${PROPOSAL.toUpperCase()}"}`)],
    ["another language", fence(`{"id": "${PROPOSAL}"}`, "json")],
  ])("leaves %s as code", async (_case, text) => {
    serve();
    const { view } = renderTranscript([reply(text)]);
    await waitFor(() => expect(codeBlocks(view.container)).toHaveLength(1));
    expect(screen.queryByRole("region", { name: "Mandate proposal" })).toBeNull();
  });

  it("falls back to code when the pending list can't be read", async () => {
    const server = serve({ listRefused: true });
    const { view } = renderTranscript([proposalReply()]);
    await waitFor(() => expect(codeBlocks(view.container)).toHaveLength(1));
    expect(screen.queryByRole("region", { name: "Mandate proposal" })).toBeNull();
    expect(server.requests.map((request) => request.path)).not.toContain(
      `${PROJECT}/factory/mandate-proposals/${PROPOSAL}`,
    );
  });

  it("leaves an unfinished block as code, with charts off", async () => {
    const server = serve();
    const { view } = renderTranscript([
      reply(`Review my draft:\n\n\`\`\`factory-mandate-proposal\n{"id": "${PROPOSAL}"}`),
    ]);
    await waitFor(() => expect(codeBlocks(view.container)).toHaveLength(1));
    expect(screen.queryByRole("region", { name: "Mandate proposal" })).toBeNull();
    expect(server.requests).toEqual([]);
  });

  it.each([
    ["the project's settings", false],
    ["the pending list", true],
  ])(
    "stays code while %s can't be read offline, and becomes the card back online",
    async (_case, settingsKnown) => {
      serve();
      onlineManager.setOnline(false);
      try {
        const { view, client } = renderTranscript([proposalReply()]);
        if (settingsKnown) {
          const settings: unknown = await (await fetch(`${PROJECT}/factory`)).json();
          act(() => void client.setQueryData(factoryKeys.settings(PROJECT_ID), settings));
        }
        await act(() => Promise.resolve());
        expect(codeBlocks(view.container)).toHaveLength(1);
        expect(screen.queryByRole("region", { name: "Mandate proposal" })).toBeNull();
      } finally {
        act(() => onlineManager.setOnline(true));
      }
      await screen.findByRole("region", { name: "Mandate proposal" });
      await statusOf("Waiting for review");
    },
  );

  it("leaves an id unknown to this project as code", async () => {
    const server = serve({ pending: [] });
    const { view } = renderTranscript([proposalReply()]);
    await waitFor(() => expect(codeBlocks(view.container)).toHaveLength(1));
    expect(screen.queryByRole("region", { name: "Mandate proposal" })).toBeNull();
    // Looked up in the session's own project only.
    expect(server.requests.map((request) => request.path)).toContain(
      `${PROJECT}/factory/mandate-proposals/${PROPOSAL}`,
    );
  });

  it.each([
    ["outside a Factory role's session", { roleSession: false }],
    ["with Factory off", { factory: false }],
  ])("stays code %s, and reads nothing", async (_case, options) => {
    const server = serve();
    const { view } = renderTranscript([proposalReply()], options);
    await waitFor(() => expect(codeBlocks(view.container)).toHaveLength(1));
    expect(server.requests).toEqual([]);
  });

  it("keeps the mandate_propose call itself a generic tool row", async () => {
    serve();
    const output = `Proposal ${PROPOSAL} (data for review):`;
    renderTranscript([
      {
        kind: "tool",
        itemId: "fc1",
        execution: {
          name: "mcp__omnigent___omnigent_factory__mandate_propose",
          arguments: { text: PROPOSED },
          argsSummary: "",
          callId: "c1",
          agentName: "lead",
          executedBy: "server",
          output,
        },
        output,
        state: "output-available",
        startedAt: null,
        duration: undefined,
      },
    ]);
    expect(await screen.findByText("Called 1 tool")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Mandate proposal" })).toBeNull();
  });
});

describe("the mandate proposal card", () => {
  it("shows what changed, accepts as is and folds the text away", async () => {
    const server = serve();
    const { client } = renderTranscript([proposalReply()]);
    await statusOf("Waiting for review");
    fireEvent.click(within(card()).getByRole("button", { name: "What changed" }));
    expect(await screen.findByTestId("mandate-proposal-card-diff")).toHaveTextContent(
      "Ship weekly.",
    );
    fireEvent.click(within(card()).getByRole("button", { name: "Accept" }));
    await statusOf("Accepted");
    expect(server.requests).toContainEqual({
      method: "POST",
      path: `${PROJECT}/factory/mandate-proposals/${PROPOSAL}/accept`,
      body: undefined,
    });
    expect(server.mandate).toBe(PROPOSED);
    // The ⋯ menu's count reads the same list, which no longer holds it.
    expect(
      client.getQueryData<{ items: Proposal[] }>(factoryKeys.mandateProposals(PROJECT_ID))?.items,
    ).toEqual([]);
    expect(within(card()).queryByRole("region", { name: "Proposed mandate" })).toBeNull();
    expect(
      within(card())
        .getAllByRole("button")
        .map((button) => button.textContent),
    ).toEqual(["Proposed text"]);
    fireEvent.click(within(card()).getByRole("button", { name: "Proposed text" }));
    expect(within(card()).getByRole("region", { name: "Proposed mandate" })).toBeVisible();
  });

  it("shows no lost-edit note after saving an edit itself", async () => {
    serve();
    renderTranscript([proposalReply()]);
    await statusOf("Waiting for review");
    fireEvent.click(within(card()).getByRole("button", { name: "Edit" }));
    fireEvent.click(within(card()).getByRole("button", { name: "Save as mandate" }));
    await statusOf("Accepted");
    expect(within(card()).queryByRole("status")).toBeNull();
  });

  it("shows no lost-edit note when a list read lands while its own edit saves", async () => {
    const server = serve();
    const { client } = renderTranscript([proposalReply()]);
    await statusOf("Waiting for review");
    let release = () => {};
    server.acceptGate = new Promise<void>((resolve) => {
      release = resolve;
    });
    fireEvent.click(within(card()).getByRole("button", { name: "Edit" }));
    fireEvent.change(within(card()).getByRole("textbox", { name: "Edited mandate" }), {
      target: { value: "## Goals\nShip every day." },
    });
    fireEvent.click(within(card()).getByRole("button", { name: "Save as mandate" }));
    await waitFor(() => expect(server.mandate).toBe("## Goals\nShip every day."));
    // The menu count's background read lands now: the server has already removed it.
    await act(() =>
      client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(PROJECT_ID) }),
    );
    await statusOf("Accepted with edits");
    await act(async () => release());
    await statusOf("Accepted with edits");
    expect(within(card()).queryByRole("status")).toBeNull();
  });

  it("saves an edit as the mandate in one accept, and points to the saved version", async () => {
    const server = serve();
    renderTranscript([proposalReply()]);
    await statusOf("Waiting for review");
    fireEvent.click(within(card()).getByRole("button", { name: "Edit" }));
    fireEvent.change(within(card()).getByRole("textbox", { name: "Edited mandate" }), {
      target: { value: "## Goals\nShip every day." },
    });
    fireEvent.click(within(card()).getByRole("button", { name: "Save as mandate" }));
    await statusOf("Accepted with edits");
    expect(
      within(card()).getByText(/The saved mandate differs from this proposal\./),
    ).toBeVisible();
    // The pointer leads to the project, where Edit mandate shows what was saved.
    expect(within(card()).getByRole("link", { name: "Payments" })).toHaveAttribute(
      "href",
      `/projects/Payments?projectId=${PROJECT_ID}`,
    );
    expect(server.requests.filter((request) => request.method === "POST")).toEqual([
      {
        method: "POST",
        path: `${PROJECT}/factory/mandate-proposals/${PROPOSAL}/accept-edited`,
        body: { text: "## Goals\nShip every day." },
      },
    ]);
    expect(server.mandate).toBe("## Goals\nShip every day.");
  });

  it("keeps the edit, and changes nothing, on a server without edited accepts", async () => {
    const server = serve({ editedAccepts: false });
    renderTranscript([proposalReply()]);
    await statusOf("Waiting for review");
    fireEvent.click(within(card()).getByRole("button", { name: "Edit" }));
    fireEvent.change(within(card()).getByRole("textbox", { name: "Edited mandate" }), {
      target: { value: "## Goals\nShip every day." },
    });
    fireEvent.click(within(card()).getByRole("button", { name: "Save as mandate" }));
    expect(await within(card()).findByRole("alert")).toHaveTextContent(
      "This server can’t save an edited proposal yet.",
    );
    expect(within(card()).getByRole("textbox", { name: "Edited mandate" })).toHaveValue(
      "## Goals\nShip every day.",
    );
    await statusOf("Waiting for review");
    expect(server.mandate).toBe("## Goals\nShip weekly.");
  });

  it("dismisses the proposal and leaves the mandate", async () => {
    const server = serve();
    renderTranscript([proposalReply()]);
    await statusOf("Waiting for review");
    fireEvent.click(within(card()).getByRole("button", { name: "Dismiss" }));
    await statusOf("Dismissed");
    expect(server.mandate).toBe("## Goals\nShip weekly.");
  });

  it("shows a proposal its session replaced as resolved, with nothing left to do", async () => {
    const server = serve({ pending: [NEWER] });
    server.outcomes.set(PROPOSAL, { state: "replaced", text: PROPOSED });
    renderTranscript([proposalReply()]);
    await statusOf("Replaced by a newer proposal");
    expect(within(card()).queryByRole("button", { name: /Dismiss|Edit|Accept/ })).toBeNull();
    // Its text folds away, as for any resolved proposal.
    expect(within(card()).getByRole("button", { name: "Proposed text" })).toBeVisible();
    expect(within(card()).queryByRole("region", { name: "Proposed mandate" })).toBeNull();
  });

  it("reads a replaced proposal still stored the same way, still once the newer is accepted", async () => {
    // Proposed in the same second, so no timestamp could tell them apart.
    const server = serve({ pending: [PROPOSAL, NEWER], replacedIds: [PROPOSAL] });
    server.proposals.forEach((item) => (item.updated_at = 1));
    const { client } = renderTranscript([proposalReply()]);
    await statusOf("Replaced by a newer proposal");
    expect(within(card()).queryByRole("button", { name: /Dismiss|Edit|Accept/ })).toBeNull();
    // The newer one is accepted elsewhere and leaves the list; the server still says so.
    server.proposals = server.proposals.filter((item) => item.id !== NEWER);
    await act(() =>
      client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(PROJECT_ID) }),
    );
    await statusOf("Replaced by a newer proposal");
    expect(within(card()).queryByRole("button", { name: /Dismiss|Edit|Accept/ })).toBeNull();
  });

  it("reads one the oldest servers list beside a newer one as replaced, though they don't say", async () => {
    serve({ pending: [PROPOSAL, NEWER] });
    renderTranscript([proposalReply()]);
    await statusOf("Replaced by a newer proposal");
    expect(within(card()).queryByRole("button", { name: /Dismiss|Edit|Accept/ })).toBeNull();
  });

  it("offers an older server's earlier proposal again once the newer one's card resolves it", async () => {
    // The oldest servers list both and say nothing; accepting the newer one leaves the
    // earlier one waiting, with no list read in between.
    serve({ pending: [PROPOSAL, NEWER] });
    renderTranscript([proposalReply(PROPOSAL, "t1"), proposalReply(NEWER, "t2")]);
    const cards = () => screen.getAllByRole("region", { name: "Mandate proposal" });
    expect(await within(cards()[0]!).findByText("· Replaced by a newer proposal")).toBeVisible();
    expect(await within(cards()[1]!).findByText("· Waiting for review")).toBeVisible();
    fireEvent.click(within(cards()[1]!).getByRole("button", { name: "Accept" }));
    expect(await within(cards()[1]!).findByText("· Accepted")).toBeVisible();
    expect(await within(cards()[0]!).findByText("· Waiting for review")).toBeVisible();
    expect(within(cards()[0]!).getByRole("button", { name: "Accept" })).toBeEnabled();
  });

  it("offers it again once a replaced one still stored waits again", async () => {
    // A cleanup that failed leaves it stored and unmarked: replaced only while the newer waits.
    const server = serve({ pending: [PROPOSAL, NEWER], replacedIds: [PROPOSAL] });
    const { client } = renderTranscript([proposalReply()]);
    await statusOf("Replaced by a newer proposal");
    server.proposals = server.proposals.filter((item) => item.id !== NEWER);
    server.replacedIds = [];
    await act(() =>
      client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(PROJECT_ID) }),
    );
    await statusOf("Waiting for review");
    expect(within(card()).getByRole("button", { name: "Accept" })).toBeEnabled();
  });

  it("closes an edit once a newer proposal replaces it, and keeps the draft to copy", async () => {
    const server = serve();
    const { client } = renderTranscript([proposalReply()]);
    await statusOf("Waiting for review");
    fireEvent.click(within(card()).getByRole("button", { name: "Edit" }));
    fireEvent.change(within(card()).getByRole("textbox", { name: "Edited mandate" }), {
      target: { value: "## Goals\nShip twice a day." },
    });
    replaceWithNewer(server);
    await act(() =>
      client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(PROJECT_ID) }),
    );
    await statusOf("Replaced by a newer proposal");
    expect(within(card()).queryByRole("textbox", { name: "Edited mandate" })).toBeNull();
    expect(within(card()).queryByRole("button", { name: "Save as mandate" })).toBeNull();
    expect(within(card()).getByRole("status")).toHaveTextContent(
      "A newer proposal replaced this one while you were editing. Your edits weren’t saved.",
    );
    fireEvent.click(within(card()).getByRole("button", { name: "Copy your edits" }));
    expect(await within(card()).findByRole("button", { name: "Copied" })).toBeVisible();
    expect(copyTextMock).toHaveBeenCalledWith("## Goals\nShip twice a day.");
  });

  it("stays accepted when a state read from before the accept lands after it", async () => {
    const server = serve({ hiddenFromFirstList: true });
    let release = () => {};
    server.stateGate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const { client } = renderTranscript([proposalReply()]);
    // The first list lacks it, so its own state read starts, and is held.
    await waitFor(() =>
      expect(server.requests.map((request) => request.path)).toContain(
        `${PROJECT}/factory/mandate-proposals/${PROPOSAL}`,
      ),
    );
    await act(() =>
      client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(PROJECT_ID) }),
    );
    await statusOf("Waiting for review");
    fireEvent.click(within(card()).getByRole("button", { name: "Accept" }));
    await statusOf("Accepted");
    server.stateGate = null;
    await act(async () => release());
    await statusOf("Accepted");
    expect(within(card()).queryByRole("button", { name: "Accept" })).toBeNull();
  });

  it("stays accepted when a list read from before the accept lands after it", async () => {
    const server = serve();
    const { client } = renderTranscript([proposalReply()]);
    await statusOf("Waiting for review");
    let release = () => {};
    server.listGate = new Promise<void>((resolve) => {
      release = resolve;
    });
    // A read that sees the proposal still waiting, held until after the accept.
    void client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(PROJECT_ID) });
    await waitFor(() =>
      expect(
        server.requests.filter(
          (request) => request.path === `${PROJECT}/factory/mandate-proposals`,
        ),
      ).toHaveLength(2),
    );
    fireEvent.click(within(card()).getByRole("button", { name: "Accept" }));
    await statusOf("Accepted");
    server.listGate = null;
    await act(async () => release());
    await statusOf("Accepted");
    expect(
      client.getQueryData<{ items: Proposal[] }>(factoryKeys.mandateProposals(PROJECT_ID))?.items,
    ).toEqual([]);
  });

  it.each([
    ["another viewer accepts it", "Accepted"],
    ["a newer proposal replaces it", "Replaced by a newer proposal"],
  ])("shows it once the chat is back in view after %s", async (_case, label) => {
    const server = serve();
    renderTranscript([proposalReply()]);
    await statusOf("Waiting for review");
    if (label === "Accepted") {
      server.proposals = [];
      server.outcomes.set(PROPOSAL, { state: "accepted", text: PROPOSED });
    } else {
      replaceWithNewer(server);
    }
    const reads = server.listReads;
    const backInView = () => act(() => void window.dispatchEvent(new Event("visibilitychange")));
    // While the list is fresh, coming back reads nothing.
    backInView();
    await act(() => Promise.resolve());
    expect(server.listReads).toBe(reads);
    vi.spyOn(Date, "now").mockReturnValue(Date.now() + 31_000);
    backInView();
    await statusOf(label);
    expect(server.listReads).toBe(reads + 1);
  });

  it("closes an edit once the proposal is resolved elsewhere", async () => {
    const server = serve();
    const { client } = renderTranscript([proposalReply()]);
    await statusOf("Waiting for review");
    fireEvent.click(within(card()).getByRole("button", { name: "Edit" }));
    expect(within(card()).getByRole("textbox", { name: "Edited mandate" })).toBeVisible();
    server.proposals = [];
    server.outcomes.set(PROPOSAL, { state: "dismissed", text: PROPOSED });
    await act(() =>
      client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(PROJECT_ID) }),
    );
    await statusOf("Dismissed");
    expect(within(card()).queryByRole("textbox", { name: "Edited mandate" })).toBeNull();
    expect(within(card()).getByRole("status")).toHaveTextContent(
      "This proposal was resolved elsewhere while you were editing.",
    );
  });

  it("lets the owner accept whatever their level reads", async () => {
    serve({ level: LEVEL_READ });
    renderTranscript([proposalReply()], { owned: true });
    await statusOf("Waiting for review");
    expect(within(card()).getByRole("button", { name: "Accept" })).toBeVisible();
  });

  it.each([
    ["accepted", "Accepted"],
    ["edited", "Accepted with edits"],
    ["dismissed", "Dismissed"],
  ])(
    "after a reload, reads a %s proposal once for every block that shows it",
    async (outcome, label) => {
      const server = serve({ pending: [] });
      server.outcomes.set(PROPOSAL, { state: outcome, text: PROPOSED });
      renderTranscript([proposalReply(), proposalReply(PROPOSAL, "t2")]);
      await waitFor(() => expect(screen.getAllByText(`· ${label}`)).toHaveLength(2));
      const reads = server.requests.filter(
        (request) => request.path === `${PROJECT}/factory/mandate-proposals/${PROPOSAL}`,
      );
      expect(reads).toHaveLength(1);
    },
  );

  it.each([
    ["waiting", [PROPOSAL], undefined, "Waiting for review"],
    ["replaced", [PROPOSAL, NEWER], [PROPOSAL], "Replaced by a newer proposal"],
  ] as const)(
    "reads as no longer waiting when, shown %s, it leaves the list with no outcome on record",
    async (_case, pending, replacedIds, label) => {
      const server = serve({ pending: [...pending], replacedIds: replacedIds && [...replacedIds] });
      const { client } = renderTranscript([proposalReply()]);
      await statusOf(label);
      // Another server resolved it without recording how.
      server.proposals = server.proposals.filter((item) => item.id !== PROPOSAL);
      await act(() =>
        client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(PROJECT_ID) }),
      );
      await statusOf("No longer waiting");
      expect(within(card()).queryByRole("button", { name: /Dismiss|Edit|Accept/ })).toBeNull();
      // It keeps the text it showed, folded like any resolved proposal's.
      fireEvent.click(within(card()).getByRole("button", { name: "Proposed text" }));
      expect(within(card()).getByText("Ship daily.")).toBeVisible();
    },
  );

  it("is read-only for someone who can't accept it", async () => {
    serve({ level: LEVEL_EDIT });
    renderTranscript([proposalReply()]);
    await statusOf("Waiting for review");
    expect(within(card()).getByText("A Manager or the project owner can accept it.")).toBeVisible();
    expect(within(card()).queryByRole("button", { name: /Accept|Edit|Dismiss/ })).toBeNull();
  });

  it("offers no diff for a project's first mandate", async () => {
    serve({ mandate: "" });
    renderTranscript([proposalReply()]);
    await statusOf("Waiting for review");
    expect(within(card()).queryByRole("button", { name: "What changed" })).toBeNull();
  });

  it("warns about hidden characters typed into an edit", async () => {
    serve();
    renderTranscript([proposalReply()]);
    await statusOf("Waiting for review");
    expect(within(card()).queryByText(/hidden character/)).toBeNull();
    fireEvent.click(within(card()).getByRole("button", { name: "Edit" }));
    fireEvent.change(within(card()).getByRole("textbox", { name: "Edited mandate" }), {
      target: { value: "## Goals\nShip​ daily." },
    });
    expect(within(card()).getByText(/Contains 1 hidden character/)).toBeVisible();
  });

  it("keeps a fenced block inside the proposed mandate as code", async () => {
    const server = serve();
    server.proposals[0]!.text = `## Goals\n\n${fence(`{"id": "${NEWER}"}`)}`;
    renderTranscript([proposalReply()]);
    await statusOf("Waiting for review");
    expect(screen.getAllByRole("region", { name: "Mandate proposal" })).toHaveLength(1);
    expect(card().querySelectorAll(".chat-code-block")).toHaveLength(1);
  });
});
