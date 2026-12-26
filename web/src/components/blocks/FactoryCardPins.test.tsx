// Guards pinned Factory cards, their stubs, and proposal drafts across chat switches.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { Transcript } from "@/components/chat/Transcript";
import { useChatStore } from "@/store/chatStore";
import type { AnyBlock, BlockContext } from "@/lib/blocks";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { factoryKeys } from "@/lib/factoryApi";
import { unpinTeam } from "@/lib/factoryCardPins";
import { LEVEL_EDIT, LEVEL_MANAGE } from "@/lib/permissionsApi";
import { APP_QUERY_DEFAULTS } from "@/lib/queryRetry";
import type { RenderItem } from "@/lib/renderItems";
import { BlockRenderer } from "./BlockRenderer";
import { FactoryCardPinsProvider, PinnedFactoryCards, useFactoryCardPins } from "./FactoryCardPins";

const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const PROJECT = `/v1/projects/${PROJECT_ID}`;
const SESSION = "lead-session-42";
const PROPOSAL = "a".repeat(32);
const NEWER = "b".repeat(32);
const ENGINEER = "c".repeat(32);

const ctx = (itemId: string): BlockContext => ({
  agent: null,
  depth: 0,
  turn: 1,
  timestamp: 0,
  responseId: "r1",
  itemId,
});
const said = (itemId: string): AnyBlock => ({
  type: "user_message",
  ctx: ctx(itemId),
  content: [{ type: "input_text", text: "Set up my project" }],
});
const replied = (itemId: string, fullText: string): AnyBlock => ({
  type: "text_done",
  ctx: ctx(itemId),
  fullText,
  hasCodeBlocks: true,
});
const fence = (language: string, body: unknown) =>
  `\`\`\`${language}\n${JSON.stringify(body)}\n\`\`\``;
const proposalText = (id = PROPOSAL) =>
  `Review my draft:\n\n${fence("factory-mandate-proposal", { id })}`;
const teamText = (title = "Your team") =>
  `Here's your team:\n\n${fence("factory-team", {
    title,
    roles: [
      { id: "orchestrator", summary: "Coordinates the project" },
      { id: ENGINEER, summary: "Builds the interface" },
    ],
  })}`;

/** Serves the project's settings, roster and waiting proposals; accepts and dismisses them, and
 * keeps an edited accept's text. An `acceptGate` holds accept responses until it resolves,
 * `refusals` accepts are refused before one saves, and `roster` is the project's role ids. */
function serve({ level = LEVEL_MANAGE, pending = [PROPOSAL], sharedRefused = false } = {}) {
  const state = {
    pending: [...pending],
    outcomes: new Map<string, string>(),
    requests: [] as string[],
    acceptGate: undefined as Promise<void> | undefined,
    refusals: 0,
    mandate: undefined as string | undefined,
    roster: ["orchestrator", ENGINEER],
  };
  const proposals = `${PROJECT}/factory/mandate-proposals`;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const method = init?.method ?? "GET";
      state.requests.push(`${method} ${url.pathname}`);
      const json = (value: unknown, status = 200) => Response.json(value, { status });
      if (/^\/v1\/sessions\/[^/]+\/child_sessions$/.test(url.pathname))
        return json({ data: [], has_more: false });
      if (url.pathname === `${PROJECT}/factory`)
        return json({
          project_id: PROJECT_ID,
          enabled: true,
          beta_available: true,
          mandate: "## Goals\nShip weekly.",
          stages: { stages: [{ id: "open", name: "Open" }] },
          permission_level: level,
        });
      if (url.pathname === "/v1/factory/shared-projects")
        return sharedRefused
          ? json({ error: { code: "forbidden", message: "Forbidden" } }, 403)
          : json({ data: [{ id: PROJECT_ID, name: "Payments" }], next_cursor: null });
      if (url.pathname === `${PROJECT}/identities`)
        return json({
          data: [
            { id: "orchestrator", name: "Otto", is_lead: true },
            { id: ENGINEER, name: "Frontend Engineer", is_lead: false },
          ]
            .filter((role) => state.roster.includes(role.id))
            .map((role) => ({
              ...role,
              instructions: "",
              session_overrides: {},
              active_session_id: null,
              created_by_session_id: null,
              router: false,
              reviewer: false,
              retired: null,
            })),
          next_cursor: null,
          router_identity_id: null,
        });
      if (url.pathname === proposals)
        return json({
          items: state.pending.map((id, index) => ({
            id,
            text: "## Goals\nShip daily.",
            source_session_id: SESSION,
            updated_at: index + 1,
          })),
          next_cursor: null,
        });
      const action = new RegExp(`^${proposals}/([^/]+)(?:/(accept|accept-edited|dismiss))?$`).exec(
        url.pathname,
      );
      if (action) {
        const [, id, verb] = action;
        if (verb === undefined) {
          const outcome = state.outcomes.get(id!);
          return outcome
            ? json({ id, state: outcome, text: "## Goals\nShip daily." })
            : json({ error: { code: "not_found", message: "Not found" } }, 404);
        }
        if (verb === "dismiss") {
          state.pending = state.pending.filter((item) => item !== id);
          state.outcomes.set(id!, "dismissed");
          return json({ dismissed: true });
        }
        const edited = verb === "accept-edited";
        const refused = state.refusals > 0;
        if (refused) state.refusals -= 1;
        else {
          state.pending = state.pending.filter((item) => item !== id);
          state.outcomes.set(id!, edited ? "edited" : "accepted");
          if (edited) state.mandate = JSON.parse(String(init?.body)).text;
        }
        if (state.acceptGate) await state.acceptGate;
        return refused
          ? json({ error: { code: "conflict", message: "The mandate changed" } }, 409)
          : json({ accepted: true, edited });
      }
      throw new Error(`Unexpected request: ${method} ${url.pathname}`);
    }),
  );
  return state;
}

/** The reply items a transcript renders from *blocks*: one per text block. */
function itemsOf(blocks: AnyBlock[]): RenderItem[] {
  return blocks.flatMap((block): RenderItem[] =>
    block.type === "text_done"
      ? [{ kind: "text", itemId: block.ctx.itemId, text: block.fullText, final: true }]
      : [],
  );
}

/** A chat as the transcript shows it: its replies, then what the newest one pins, if it pins. */
function Chat({ blocks, pinning }: { blocks: AnyBlock[]; pinning: boolean }) {
  const pins = useFactoryCardPins(blocks, pinning ? SESSION : null);
  return (
    <FactoryCardPinsProvider pins={pins}>
      <BlockRenderer items={itemsOf(blocks)} sessionStatus="idle" />
      <PinnedFactoryCards pins={pins} />
    </FactoryCardPinsProvider>
  );
}

function renderChat(
  blocks: AnyBlock[],
  { factory = true, owned = true, pinning = true, transcript = false } = {},
) {
  const client = new QueryClient({
    defaultOptions: { queries: { ...APP_QUERY_DEFAULTS, retry: false } },
  });
  client.setQueryData(["session", SESSION], {
    projectId: PROJECT_ID,
    labels: { "omnigent.project_identity_id": "orchestrator" },
  });
  // The viewer's own projects; a project shared with them is named from the shared list.
  client.setQueryData(["projects"], owned ? [{ id: PROJECT_ID, name: "Payments" }] : []);
  const wrap = (shown: AnyBlock[]) => (
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: factory }}>
        <MemoryRouter>
          <ConversationScopeContext.Provider value={transcript ? null : SESSION}>
            {transcript ? (
              <Transcript
                setConversationEl={() => {}}
                containerEl={null}
                scroller={null}
                setScroller={() => {}}
                sendScrollNonce={0}
                hasMoreHistory={false}
                loadingMoreHistory={false}
                isMobileViewport={false}
                showsWorking={false}
                agentsError={null}
                sandboxLaunching={false}
                hostOffline={false}
                spacerMeasureRef={{ current: null }}
              />
            ) : (
              <Chat blocks={shown} pinning={pinning} />
            )}
          </ConversationScopeContext.Provider>
        </MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
  const view = render(wrap(blocks));
  return { client, view, rerender: (next: AnyBlock[]) => view.rerender(wrap(next)) };
}

/** A browser clipboard for the real copy helper; returns the texts written to it. */
function fakeClipboard() {
  const written: string[] = [];
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: async (text: string) => void written.push(text) },
  });
  onTestFinished(() => void Reflect.deleteProperty(navigator, "clipboard"));
  return written;
}

const pinned = () => screen.findByTestId("pinned-factory-cards");
/** Waits until no read is out, so nothing is left that could still pin a card. */
const settled = (client: QueryClient) => waitFor(() => expect(client.isFetching()).toBe(0));
const stubs = () => screen.queryAllByTestId("pinned-card-stub").map((stub) => stub.textContent);
const proposalCard = (scope: HTMLElement) =>
  within(scope).getByRole("region", { name: "Mandate proposal" });
const proposalCards = () => screen.getAllByRole("region", { name: "Mandate proposal" });
const editIn = (card: HTMLElement, value: string) =>
  fireEvent.change(within(card).getByRole("textbox", { name: "Edited mandate" }), {
    target: { value },
  });
const draftIn = (card: HTMLElement) =>
  within(card).queryByRole("textbox", { name: "Edited mandate" });
const lostDraftNotices = () => screen.queryAllByText(/Your edits weren’t saved/);
const PROPOSAL_STUB = "Mandate proposal, pinned at the end of the chat";
const TEAM_STUB = "Team, pinned at the end of the chat";

beforeEach(() => window.localStorage.clear());

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("the pinned Factory cards", () => {
  it("keep a waiting proposal draft when the transcript switches away and back", async () => {
    serve();
    const previous = useChatStore.getState();
    onTestFinished(() => {
      cleanup();
      useChatStore.setState(previous);
    });
    const blocks = [said("u1"), replied("t1", `${proposalText()}\n\nSee T-5.`)];
    useChatStore.setState({
      conversationId: SESSION,
      blocks,
      sessionStatus: "idle",
      loadingConversation: false,
    });
    const { client } = renderChat(blocks, { transcript: true });
    // FactorySessionIdentity would otherwise fetch this session through the Factory-only stub.
    client.setQueryData(["session", "other-chat"], { projectId: null });
    const card = proposalCard(await pinned());
    expect(await screen.findByRole("link", { name: "T-5" })).toHaveAttribute(
      "href",
      `/projects/${PROJECT_ID}/T-5`,
    );
    fireEvent.click(await within(card).findByRole("button", { name: "Edit" }));
    editIn(card, "## Goals\nKeep my unsaved edits.");
    act(() =>
      useChatStore.setState({
        conversationId: "other-chat",
        blocks: [said("other-u"), replied("other-t", "Another conversation.")],
        sessionStatus: "idle",
        loadingConversation: false,
      }),
    );
    expect(await screen.findByText("Another conversation.")).toBeVisible();
    expect(screen.queryByRole("textbox", { name: "Edited mandate" })).toBeNull();
    act(() => useChatStore.setState({ conversationId: SESSION, blocks: [...blocks] }));
    expect(
      await within(proposalCard(await pinned())).findByRole("textbox", { name: "Edited mandate" }),
    ).toHaveValue("## Goals\nKeep my unsaved edits.");
  });

  it("pin a waiting proposal above the team, with only the cards' names left in the reply", async () => {
    serve();
    renderChat([said("u1"), replied("t1", proposalText()), replied("t2", teamText())]);
    const tray = await pinned();
    const team = await within(tray).findByRole("region", { name: "Your team" });
    await within(proposalCard(tray)).findByText("· Waiting for review");
    expect(proposalCard(tray).compareDocumentPosition(team)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(stubs()).toEqual([PROPOSAL_STUB, TEAM_STUB]);
    // Only the team card can be unpinned.
    expect(within(proposalCard(tray)).queryByRole("button", { name: /unpin/i })).toBeNull();
    expect(screen.getAllByRole("button", { name: "Unpin the team card" })).toHaveLength(1);
  });

  it.each([
    ["Accept", "Accepted"],
    ["Reject", "Rejected"],
  ])("unpin a proposal once %sed there, showing it in the reply again", async (button, status) => {
    serve();
    renderChat([said("u1"), replied("t1", proposalText())]);
    const tray = await pinned();
    fireEvent.click(await within(proposalCard(tray)).findByRole("button", { name: button }));
    await waitFor(() => expect(screen.queryByTestId("pinned-factory-cards")).toBeNull());
    expect(stubs()).toEqual([]);
    expect(await screen.findByText(`· ${status}`)).toBeInTheDocument();
  });

  it.each([
    ["older", "Accept", "Accepted"],
    ["older", "Reject", "Rejected"],
    ["newer", "Accept", "Accepted"],
    ["newer", "Reject", "Rejected"],
  ])(
    "keep the %s inline copy's open edit to copy when the other is %sed",
    async (edited, button, status) => {
      serve();
      const written = fakeClipboard();
      // The newest reply has no proposal, so nothing pins and both copies show inline.
      renderChat([
        said("u1"),
        replied("t1", proposalText()),
        said("u2"),
        replied("t2", proposalText()),
        said("u3"),
        replied("t3", "Done."),
      ]);
      expect(await screen.findAllByText("· Waiting for review")).toHaveLength(2);
      const [mine, other] = edited === "older" ? [0, 1] : [1, 0];
      const card = () => proposalCards()[mine]!;
      fireEvent.click(within(card()).getByRole("button", { name: "Edit" }));
      editIn(card(), "## Goals\nShip at dawn.");
      fireEvent.click(within(proposalCards()[other]!).getByRole("button", { name: button }));
      expect(await within(card()).findByText(`· ${status}`)).toBeInTheDocument();
      expect(lostDraftNotices()).toHaveLength(1);
      fireEvent.click(within(card()).getByRole("button", { name: "Copy your edits" }));
      expect(await within(card()).findByRole("button", { name: "Copied" })).toBeVisible();
      expect(written).toEqual(["## Goals\nShip at dawn."]);
    },
  );

  it.each([
    ["accepted on another surface", [], "accepted", "Accepted", "Ship at noon."],
    ["a newer one replaced", [NEWER], "replaced", "Replaced by a newer proposal", "Ship hourly."],
    // Resolved by another server with no outcome on record: its state reads as not found.
    ["left with no outcome on record", [], undefined, "No longer waiting", "Ship on Fridays."],
  ])(
    "unpin a proposal %s, offering an open edit to copy once, in the reply it was pinned from",
    async (_case, pending, outcome, label, goal) => {
      const server = serve();
      const written = fakeClipboard();
      const { client } = renderChat([
        said("u1"),
        replied("t1", proposalText()),
        said("u2"),
        replied("t2", proposalText()),
      ]);
      const tray = await pinned();
      // The older copy is a stub too, so the pinned card is the only one to edit.
      expect(stubs()).toEqual([PROPOSAL_STUB, PROPOSAL_STUB]);
      expect(proposalCards()).toHaveLength(1);
      fireEvent.click(await within(proposalCard(tray)).findByRole("button", { name: "Edit" }));
      editIn(proposalCard(tray), `## Goals\n${goal}`);
      server.pending = [...pending];
      if (outcome !== undefined) server.outcomes.set(PROPOSAL, outcome);
      await client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(PROJECT_ID) });
      await waitFor(() => expect(screen.queryByTestId("pinned-factory-cards")).toBeNull());
      expect(stubs()).toEqual([]);
      const [older, own] = proposalCards();
      expect(await within(older!).findByText(`· ${label}`)).toBeInTheDocument();
      expect(await within(own!).findByText(`· ${label}`)).toBeInTheDocument();
      expect(lostDraftNotices()).toHaveLength(1);
      fireEvent.click(within(own!).getByRole("button", { name: "Copy your edits" }));
      expect(await within(own!).findByRole("button", { name: "Copied" })).toBeVisible();
      expect(written).toEqual([`## Goals\n${goal}`]);
    },
  );

  it.each([
    // Polly's sequence, in both orders: the edit moves to the other copy and is cancelled there.
    ["newer", "cancel", true],
    ["older", "cancel", true],
    ["newer", "re-pin", true],
    // With no pins, as while a message sends, the copies hand the edit over just the same.
    ["newer", "save", false],
    ["older", "resolve", false],
  ] as const)(
    "keep one open edit per proposal, moved from the %s copy by Edit, then %s",
    async (start, ending, pinning) => {
      const server = serve();
      const written = fakeClipboard();
      const saves = () =>
        server.requests.filter((request) => request.endsWith(`/${PROPOSAL}/accept-edited`));
      const blocks = [
        said("u1"),
        replied("t1", proposalText()),
        said("u2"),
        replied("t2", proposalText()),
        said("u3"),
      ];
      const { client, rerender } = renderChat(blocks, { pinning });
      expect(await screen.findAllByText("· Waiting for review")).toHaveLength(2);
      const [from, to] = start === "older" ? proposalCards() : proposalCards().reverse();
      fireEvent.click(within(from!).getByRole("button", { name: "Edit" }));
      editIn(from!, "## Goals\nShip at dusk.");
      // The edit moves with its text, closing the first copy's editor with no notice.
      fireEvent.click(within(to!).getByRole("button", { name: "Edit" }));
      expect(draftIn(to!)).toHaveValue("## Goals\nShip at dusk.");
      expect(draftIn(from!)).toBeNull();
      expect(lostDraftNotices()).toHaveLength(0);
      if (ending === "cancel") {
        fireEvent.click(within(to!).getByRole("button", { name: "Cancel" }));
        rerender([...blocks, replied("t3", proposalText())]);
        expect(stubs()).toEqual([PROPOSAL_STUB, PROPOSAL_STUB, PROPOSAL_STUB]);
        expect(draftIn(proposalCard(await pinned()))).toBeNull();
      } else if (ending === "re-pin") {
        rerender([...blocks, replied("t3", proposalText())]);
        const card = proposalCard(await pinned());
        expect(draftIn(card)).toHaveValue("## Goals\nShip at dusk.");
        fireEvent.click(within(card).getByRole("button", { name: "Save as mandate" }));
        await waitFor(() => expect(screen.queryByTestId("pinned-factory-cards")).toBeNull());
        expect(await screen.findAllByText("· Accepted with edits")).toHaveLength(3);
      } else if (ending === "save") {
        let release = () => {};
        server.acceptGate = new Promise<void>((resolve) => {
          release = resolve;
        });
        fireEvent.click(within(to!).getByRole("button", { name: "Save as mandate" }));
        await waitFor(() => expect(saves()).toHaveLength(1));
        // The other copy can't take the edit back while its save is out.
        expect(within(from!).getByRole("button", { name: "Edit" })).toBeDisabled();
        await act(async () => release());
        expect(await screen.findAllByText("· Accepted with edits")).toHaveLength(2);
      } else {
        server.pending = [];
        server.outcomes.set(PROPOSAL, "accepted");
        await client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(PROJECT_ID) });
        expect(await within(to!).findByText("· Accepted")).toBeInTheDocument();
        fireEvent.click(within(to!).getByRole("button", { name: "Copy your edits" }));
        expect(await within(to!).findByRole("button", { name: "Copied" })).toBeVisible();
        expect(written).toEqual(["## Goals\nShip at dusk."]);
      }
      expect(lostDraftNotices()).toHaveLength(ending === "resolve" ? 1 : 0);
      const saved = ending === "re-pin" || ending === "save";
      expect(saves()).toHaveLength(saved ? 1 : 0);
      if (saved) expect(server.mandate).toBe("## Goals\nShip at dusk.");
    },
  );

  it("carry an older copy's open edit into the pin when a newer reply pins the same proposal", async () => {
    serve();
    const blocks = [said("u1"), replied("t1", proposalText()), said("u2")];
    const { rerender } = renderChat(blocks);
    const older = proposalCard(document.body);
    fireEvent.click(await within(older).findByRole("button", { name: "Edit" }));
    editIn(older, "## Goals\nShip at dusk.");
    const repinned = [...blocks, replied("t2", proposalText())];
    rerender(repinned);
    const tray = await pinned();
    // Every copy is a stub, so only the pinned card can hold the edit.
    expect(stubs()).toEqual([PROPOSAL_STUB, PROPOSAL_STUB]);
    expect(proposalCards()).toHaveLength(1);
    expect(draftIn(proposalCard(tray))).toHaveValue("## Goals\nShip at dusk.");

    // Once the pin goes, only the reply it was pinned from takes the edit back.
    rerender([...repinned, said("u3")]);
    await waitFor(() => expect(screen.queryByTestId("pinned-factory-cards")).toBeNull());
    const [first, own] = proposalCards();
    expect(draftIn(own!)).toHaveValue("## Goals\nShip at dusk.");
    expect(draftIn(first!)).toBeNull();

    // Cancelling ends the edit, so no copy, pinned or inline, opens with it again.
    fireEvent.click(within(own!).getByRole("button", { name: "Cancel" }));
    rerender([...repinned, said("u3"), replied("t3", proposalText())]);
    expect(draftIn(proposalCard(await pinned()))).toBeNull();
    rerender([...repinned, said("u3"), replied("t3", proposalText()), said("u4")]);
    await waitFor(() => expect(screen.queryByTestId("pinned-factory-cards")).toBeNull());
    expect(proposalCards()).toHaveLength(3);
    expect(screen.queryByRole("textbox")).toBeNull();
  });

  it("stub every copy of the pinned team, and bring them all back with its X", async () => {
    serve({ pending: [] });
    renderChat([said("u1"), replied("t1", teamText()), said("u2"), replied("t2", teamText())]);
    const tray = await pinned();
    expect(await within(tray).findByRole("region", { name: "Your team" })).toBeInTheDocument();
    expect(stubs()).toEqual([TEAM_STUB, TEAM_STUB]);
    expect(screen.getAllByRole("region", { name: "Your team" })).toHaveLength(1);
    fireEvent.click(within(tray).getByRole("button", { name: "Unpin the team card" }));
    await waitFor(() => expect(screen.queryByTestId("pinned-factory-cards")).toBeNull());
    expect(stubs()).toEqual([]);
    expect(await screen.findAllByRole("region", { name: "Your team" })).toHaveLength(2);
  });

  it("unpin the team card with its X, remembered in this browser", async () => {
    serve({ pending: [] });
    const blocks = [said("u1"), replied("t1", teamText())];
    const first = renderChat(blocks);
    fireEvent.click(await screen.findByRole("button", { name: "Unpin the team card" }));
    await waitFor(() => expect(screen.queryByTestId("pinned-factory-cards")).toBeNull());
    expect(stubs()).toEqual([]);
    expect(screen.getByRole("region", { name: "Your team" })).toBeInTheDocument();
    first.view.unmount();

    renderChat(blocks);
    expect(await screen.findByRole("region", { name: "Your team" })).toBeInTheDocument();
    expect(screen.queryByTestId("pinned-factory-cards")).toBeNull();
    expect(screen.queryByRole("button", { name: "Unpin the team card" })).toBeNull();
  });

  it("unpin the team card for the page when storage refuses, as in a host page's frame", async () => {
    serve({ pending: [] });
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new DOMException("Blocked", "SecurityError");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Blocked", "SecurityError");
    });
    // Its own team, since the page keeps this unpin for the rest of the run.
    renderChat([said("u1"), replied("t1", teamText("Kept in memory"))]);
    fireEvent.click(await screen.findByRole("button", { name: "Unpin the team card" }));
    await waitFor(() => expect(screen.queryByTestId("pinned-factory-cards")).toBeNull());
    expect(screen.getByRole("region", { name: "Kept in memory" })).toBeInTheDocument();
  });

  it("unpin the team card for the page when storage keeps an older one but refuses this", async () => {
    serve({ pending: [] });
    unpinTeam(SESSION, "an older team");
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("Full", "QuotaExceededError");
    });
    renderChat([said("u1"), replied("t1", teamText("Newer team"))]);
    fireEvent.click(await screen.findByRole("button", { name: "Unpin the team card" }));
    await waitFor(() => expect(screen.queryByTestId("pinned-factory-cards")).toBeNull());
    expect(screen.getByRole("region", { name: "Newer team" })).toBeInTheDocument();
  });

  it("leave the team inline when its card can't name the project", async () => {
    serve({ sharedRefused: true });
    const { client } = renderChat(
      [said("u1"), replied("t1", proposalText()), replied("t2", teamText())],
      { owned: false },
    );
    const tray = await pinned();
    await within(proposalCard(tray)).findByText("· Waiting for review");
    await settled(client);
    expect(within(tray).queryByRole("region", { name: "Your team" })).toBeNull();
    expect(stubs()).toEqual([PROPOSAL_STUB]);
  });

  it("leave the team inline until the project has every role it lists, then pin it", async () => {
    const server = serve({ pending: [] });
    server.roster = ["orchestrator"];
    const { client } = renderChat([said("u1"), replied("t1", teamText())]);
    await settled(client);
    expect(screen.queryByTestId("pinned-factory-cards")).toBeNull();
    expect(stubs()).toEqual([]);
    expect(screen.queryByRole("region", { name: "Your team" })).toBeNull();
    server.roster = ["orchestrator", ENGINEER];
    await client.invalidateQueries({ queryKey: factoryKeys.identities(PROJECT_ID) });
    const tray = await pinned();
    expect(await within(tray).findByRole("region", { name: "Your team" })).toBeInTheDocument();
    expect(stubs()).toEqual([TEAM_STUB]);
  });

  it("stub only the team they pin when one text lists two", async () => {
    serve({ pending: [] });
    const draft = fence("factory-team", {
      title: "First draft",
      roles: [{ id: "orchestrator", summary: "Coordinates the project" }],
    });
    renderChat([said("u1"), replied("t1", `${draft}\n\n${teamText()}`)]);
    const tray = await pinned();
    expect(await within(tray).findByRole("region", { name: "Your team" })).toBeInTheDocument();
    expect(stubs()).toEqual([TEAM_STUB]);
    const inline = await screen.findByRole("region", { name: "First draft" });
    expect(tray.contains(inline)).toBe(false);
  });

  it("leave an older reply's cards in place", async () => {
    serve();
    const { client } = renderChat([
      said("u1"),
      replied("t1", proposalText()),
      said("u2"),
      replied("t2", "Done."),
    ]);
    expect(await screen.findByText("· Waiting for review")).toBeInTheDocument();
    await settled(client);
    expect(screen.queryByTestId("pinned-factory-cards")).toBeNull();
    expect(stubs()).toEqual([]);
  });

  it("move when a new reply arrives", async () => {
    serve();
    const { client, rerender } = renderChat([said("u1"), replied("t1", proposalText())]);
    await pinned();
    rerender([said("u1"), replied("t1", proposalText()), said("u2")]);
    expect(await screen.findByText("· Waiting for review")).toBeInTheDocument();
    await settled(client);
    expect(screen.queryByTestId("pinned-factory-cards")).toBeNull();
    expect(stubs()).toEqual([]);
  });

  it("keep an open edit when a newer message moves the proposal back into its reply", async () => {
    serve();
    const blocks = [said("u1"), replied("t1", proposalText())];
    const { rerender } = renderChat(blocks);
    const tray = await pinned();
    fireEvent.click(await within(proposalCard(tray)).findByRole("button", { name: "Edit" }));
    fireEvent.change(within(proposalCard(tray)).getByRole("textbox", { name: "Edited mandate" }), {
      target: { value: "## Goals\nShip hourly." },
    });
    rerender([...blocks, said("u2")]);
    await waitFor(() => expect(screen.queryByTestId("pinned-factory-cards")).toBeNull());
    const inline = proposalCard(document.body);
    expect(await within(inline).findByRole("textbox", { name: "Edited mandate" })).toHaveValue(
      "## Goals\nShip hourly.",
    );
    // Cancelling ends the edit, so a card mounted later opens without it.
    fireEvent.click(within(inline).getByRole("button", { name: "Cancel" }));
    expect(within(inline).queryByRole("textbox")).toBeNull();
    rerender(blocks);
    const again = proposalCard(await pinned());
    expect(await within(again).findByRole("button", { name: "Edit" })).toBeEnabled();
    expect(within(again).queryByRole("textbox")).toBeNull();
  });

  it.each([
    ["it saves", 0],
    ["it fails, then a retry saves", 1],
  ])("keep a save in flight when the proposal moves inline, and %s", async (_case, refusals) => {
    const server = serve();
    server.refusals = refusals;
    let release = () => {};
    server.acceptGate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const saves = () =>
      server.requests.filter((request) => request.endsWith(`/${PROPOSAL}/accept-edited`));
    const blocks = [said("u1"), replied("t1", proposalText())];
    const { rerender } = renderChat(blocks);
    const tray = await pinned();
    fireEvent.click(await within(proposalCard(tray)).findByRole("button", { name: "Edit" }));
    fireEvent.change(within(proposalCard(tray)).getByRole("textbox", { name: "Edited mandate" }), {
      target: { value: "## Goals\nShip at noon." },
    });
    fireEvent.click(within(proposalCard(tray)).getByRole("button", { name: "Save as mandate" }));
    await waitFor(() => expect(saves()).toHaveLength(1));
    rerender([...blocks, said("u2")]);
    await waitFor(() => expect(screen.queryByTestId("pinned-factory-cards")).toBeNull());
    // The card mounted in its place waits on that save instead of offering another.
    const inline = proposalCard(document.body);
    expect(within(inline).getByRole("textbox", { name: "Edited mandate" })).toHaveAttribute(
      "readonly",
    );
    expect(within(inline).getByRole("button", { name: /Save as mandate/ })).toBeDisabled();
    await act(async () => release());
    if (refusals > 0) {
      // It shows the refusal of the save the pinned card sent, and sends the draft again.
      expect(await within(inline).findByRole("alert")).toHaveTextContent("Not saved");
      const draft = within(inline).getByRole("textbox", { name: "Edited mandate" });
      expect(draft).toHaveValue("## Goals\nShip at noon.");
      expect(draft).not.toHaveAttribute("readonly");
      fireEvent.click(within(inline).getByRole("button", { name: "Save as mandate" }));
    }
    expect(await within(inline).findByText("· Accepted with edits")).toBeInTheDocument();
    expect(within(inline).queryByText(/Your edits weren’t saved/)).toBeNull();
    expect(server.mandate).toBe("## Goals\nShip at noon.");
    expect(saves()).toHaveLength(refusals + 1);
  });

  it("don't pin for a viewer who can't manage the project", async () => {
    serve({ level: LEVEL_EDIT });
    const { client } = renderChat(
      [said("u1"), replied("t1", proposalText()), replied("t2", teamText())],
      { owned: false },
    );
    expect(await screen.findByText("· Waiting for review")).toBeInTheDocument();
    expect(await screen.findByRole("region", { name: "Your team" })).toBeInTheDocument();
    await settled(client);
    expect(screen.queryByTestId("pinned-factory-cards")).toBeNull();
    expect(stubs()).toEqual([]);
  });

  it("read nothing with Factory off", async () => {
    const server = serve();
    const { client, view } = renderChat([said("u1"), replied("t1", proposalText())], {
      factory: false,
    });
    await waitFor(() =>
      expect(view.container.querySelectorAll(".chat-code-block")).toHaveLength(1),
    );
    await settled(client);
    expect(screen.queryByTestId("pinned-factory-cards")).toBeNull();
    expect(server.requests).toEqual([]);
  });
});
