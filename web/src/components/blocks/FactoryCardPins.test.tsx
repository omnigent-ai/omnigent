// Guards the cards a Factory role's newest reply pins at the end of its chat, and their stubs.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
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

/** A chat as the transcript shows it: its replies, then what the newest one pins. */
function Chat({ blocks }: { blocks: AnyBlock[] }) {
  const pins = useFactoryCardPins(blocks, SESSION);
  return (
    <FactoryCardPinsProvider pins={pins}>
      <BlockRenderer items={itemsOf(blocks)} sessionStatus="idle" />
      <PinnedFactoryCards pins={pins} />
    </FactoryCardPinsProvider>
  );
}

function renderChat(blocks: AnyBlock[], { factory = true, owned = true } = {}) {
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
          <ConversationScopeContext.Provider value={SESSION}>
            <Chat blocks={shown} />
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

beforeEach(() => window.localStorage.clear());

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("the pinned Factory cards", () => {
  it("pin a waiting proposal above the team, with only the cards' names left in the reply", async () => {
    serve();
    renderChat([said("u1"), replied("t1", proposalText()), replied("t2", teamText())]);
    const tray = await pinned();
    const team = await within(tray).findByRole("region", { name: "Your team" });
    await within(proposalCard(tray)).findByText("· Waiting for review");
    expect(proposalCard(tray).compareDocumentPosition(team)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    expect(stubs()).toEqual([
      "Mandate proposal, pinned at the end of the chat",
      "Team, pinned at the end of the chat",
    ]);
    // Only the team card can be unpinned.
    expect(within(proposalCard(tray)).queryByRole("button", { name: /unpin/i })).toBeNull();
    expect(screen.getAllByRole("button", { name: "Unpin the team card" })).toHaveLength(1);
  });

  it.each([
    ["Accept", "Accepted"],
    ["Dismiss", "Dismissed"],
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
    ["older", "Dismiss", "Dismissed"],
    ["pinned", "Accept", "Accepted"],
    ["pinned", "Dismiss", "Dismissed"],
  ])(
    "keep the %s copy's open edit to copy when the other is %sed",
    async (edited, button, status) => {
      serve();
      const written = fakeClipboard();
      renderChat([
        said("u1"),
        replied("t1", proposalText()),
        said("u2"),
        replied("t2", proposalText()),
      ]);
      const tray = await pinned();
      // The older reply's copy comes first. The pinned one moves into its reply once resolved.
      const cards = () => screen.getAllByRole("region", { name: "Mandate proposal" });
      expect(cards().map((card) => tray.contains(card))).toEqual([false, true]);
      const [mine, other] = edited === "older" ? [0, 1] : [1, 0];
      const card = () => cards()[mine]!;
      fireEvent.click(await within(card()).findByRole("button", { name: "Edit" }));
      fireEvent.change(within(card()).getByRole("textbox", { name: "Edited mandate" }), {
        target: { value: "## Goals\nShip at dawn." },
      });
      fireEvent.click(within(cards()[other]!).getByRole("button", { name: button }));
      await waitFor(() => expect(screen.queryByTestId("pinned-factory-cards")).toBeNull());
      expect(within(card()).getByText(`· ${status}`)).toBeInTheDocument();
      fireEvent.click(within(card()).getByRole("button", { name: "Copy your edits" }));
      expect(await within(card()).findByRole("button", { name: "Copied" })).toBeVisible();
      expect(written).toEqual(["## Goals\nShip at dawn."]);
    },
  );

  it.each([
    ["a newer one replaced", [NEWER], "replaced", "Replaced by a newer proposal", "Ship hourly."],
    // Resolved by another server with no outcome on record: its state reads as not found.
    ["left with no outcome on record", [], undefined, "No longer waiting", "Ship on Fridays."],
  ])(
    "unpin a proposal %s, keeping an open edit to copy",
    async (_case, pending, outcome, label, goal) => {
      const server = serve();
      const written = fakeClipboard();
      const { client } = renderChat([said("u1"), replied("t1", proposalText())]);
      const tray = await pinned();
      fireEvent.click(await within(proposalCard(tray)).findByRole("button", { name: "Edit" }));
      fireEvent.change(
        within(proposalCard(tray)).getByRole("textbox", { name: "Edited mandate" }),
        { target: { value: `## Goals\n${goal}` } },
      );
      server.pending = [...pending];
      if (outcome !== undefined) server.outcomes.set(PROPOSAL, outcome);
      await client.invalidateQueries({ queryKey: factoryKeys.mandateProposals(PROJECT_ID) });
      await waitFor(() => expect(screen.queryByTestId("pinned-factory-cards")).toBeNull());
      expect(stubs()).toEqual([]);
      const inline = proposalCard(document.body);
      expect(await within(inline).findByText(`· ${label}`)).toBeInTheDocument();
      fireEvent.click(within(inline).getByRole("button", { name: "Copy your edits" }));
      expect(await within(inline).findByRole("button", { name: "Copied" })).toBeVisible();
      expect(written).toEqual([`## Goals\n${goal}`]);
    },
  );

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
    expect(stubs()).toEqual(["Mandate proposal, pinned at the end of the chat"]);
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
    expect(stubs()).toEqual(["Team, pinned at the end of the chat"]);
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
    expect(stubs()).toEqual(["Team, pinned at the end of the chat"]);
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
