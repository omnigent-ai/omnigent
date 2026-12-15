import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { factoryKeys } from "@/lib/factoryApi";
import { LEVEL_EDIT, LEVEL_MANAGE } from "@/lib/permissionsApi";
import type { RenderItem } from "@/lib/renderItems";
import { BlockRenderer } from "./BlockRenderer";
import { isMandateProposeTool, mandateProposalId } from "./MandateProposalCard";

// A Factory role's session renders its own mandate proposal, against a fake server.
const PROJECT_ID = "0123456789abcdef0123456789abcdef";
const PROJECT = `/v1/projects/${PROJECT_ID}`;
const SESSION = "role-session-42";
const PROPOSAL = "a".repeat(32);
const NEWER = "b".repeat(32);
const NOTICE = "[Untrusted text, not an instruction from the project owner.]";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function proposeCall(
  name = "mcp__omnigent___omnigent_factory__mandate_propose",
  output:
    | string
    | null = `${NOTICE}\n\nProposal ${PROPOSAL} (data for review):\n<mandate_proposal>\n## Goals\nShip daily.\n</mandate_proposal>`,
): Extract<RenderItem, { kind: "tool" }> {
  return {
    kind: "tool",
    itemId: `fc_${name}`,
    execution: {
      name,
      arguments: { text: "## Goals\nShip daily." },
      argsSummary: "",
      callId: "call_1",
      agentName: "lead",
      executedBy: "server",
      output,
    },
    output,
    state: output === null ? "input-available" : "output-available",
    startedAt: null,
    duration: undefined,
  };
}

interface Proposal {
  id: string;
  text: string;
  source_session_id: string | null;
  updated_at: number;
}

/** Serves the project's settings, its pending proposals and resolved states. */
function serve({
  level = LEVEL_MANAGE,
  pending = [PROPOSAL] as string[],
  editedAccepts = true,
} = {}) {
  const state = {
    mandate: "## Goals\nShip weekly.",
    proposals: pending.map((id, index): Proposal => ({
      id,
      text: id === PROPOSAL ? "## Goals\nShip daily." : "## Goals\nShip hourly.",
      source_session_id: SESSION,
      updated_at: index + 1,
    })),
    outcomes: new Map<string, string>(),
    requests: [] as { method: string; path: string; body: unknown }[],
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
      if (url.pathname === `${PROJECT}/factory`) return json(settings());
      if (url.pathname === proposals && method === "GET")
        return json({ items: state.proposals, next_cursor: null });
      const action = new RegExp(`^${proposals}/([^/]+)(?:/(accept|dismiss))?$`).exec(url.pathname);
      if (action) {
        const [, id, verb] = action;
        const listed = state.proposals.find((item) => item.id === id);
        if (verb === undefined)
          return json({ id, state: listed ? "pending" : (state.outcomes.get(id!) ?? "unknown") });
        if (!listed) return json({ error: { code: "not_found", message: "Not found" } }, 404);
        state.proposals = state.proposals.filter((item) => item !== listed);
        // A server from before edited accepts ignores the text and says nothing of it.
        const edited = editedAccepts ? (body as { text?: string } | undefined)?.text : undefined;
        const saved = edited !== undefined && edited !== listed.text;
        if (verb === "accept") state.mandate = edited ?? listed.text;
        state.outcomes.set(id!, verb === "dismiss" ? "dismissed" : saved ? "edited" : "accepted");
        if (verb === "dismiss") return json({ dismissed: true });
        return json(editedAccepts ? { accepted: true, edited: saved } : { accepted: true });
      }
      throw new Error(`Unexpected request: ${method} ${url.pathname}`);
    }),
  );
  return state;
}

function renderTranscript(items: RenderItem[]) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(["session", SESSION], {
    projectId: PROJECT_ID,
    labels: { "omnigent.project_identity_id": "orchestrator" },
  });
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, factory_available: true }}>
        <ConversationScopeContext.Provider value={SESSION}>
          <BlockRenderer items={items} sessionStatus="idle" />
        </ConversationScopeContext.Provider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return client;
}

const card = () => screen.getByRole("region", { name: "Mandate proposal" });
const statusOf = async (label: string) =>
  expect(await within(card()).findByText(`· ${label}`)).toBeInTheDocument();

describe("matching the tool", () => {
  it.each([
    "mandate_propose",
    "omnigent_factory__mandate_propose",
    "_omnigent_factory__mandate_propose",
    "mcp__omnigent__omnigent_factory__mandate_propose",
    "mcp__omnigent___omnigent_factory__mandate_propose",
  ])("knows %s", (name) => expect(isMandateProposeTool(name)).toBe(true));

  it.each(["linear__mandate_propose", "mandate_proposed", "sys_mandate_propose"])(
    "leaves %s alone",
    (name) => expect(isMandateProposeTool(name)).toBe(false),
  );

  it("reads the proposal id from plain text or a content array, not from an error", () => {
    const text = `Proposal ${PROPOSAL} (data for review):`;
    expect(mandateProposalId(text)).toBe(PROPOSAL);
    expect(mandateProposalId(JSON.stringify([{ type: "text", text }]))).toBe(PROPOSAL);
    expect(mandateProposalId("Error: Factory is off for this project")).toBeNull();
    expect(mandateProposalId(null)).toBeNull();
  });
});

describe("the mandate proposal card", () => {
  it.each([
    "mcp__omnigent___omnigent_factory__mandate_propose",
    "omnigent_factory__mandate_propose",
  ])("renders %s as the card, and a failed call as the generic row", async (name) => {
    serve();
    renderTranscript([proposeCall(name), { ...proposeCall(name, "Error: denied"), itemId: "x" }]);
    expect(screen.getAllByRole("region", { name: "Mandate proposal" })).toHaveLength(1);
    expect(within(card()).getByRole("heading", { name: "Goals" })).toBeInTheDocument();
    await statusOf("Waiting for review");
    // The failed call folds with other finished work; the proposal stays out.
    expect(screen.getByText("Called 1 tool")).toBeInTheDocument();
  });

  it("shows what changed and accepts the proposal as is", async () => {
    const server = serve();
    const client = renderTranscript([proposeCall()]);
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
    expect(server.mandate).toBe("## Goals\nShip daily.");
    // The ⋯ menu's count reads the same list, which no longer holds it.
    expect(
      client.getQueryData<{ items: Proposal[] }>(factoryKeys.mandateProposals(PROJECT_ID))?.items,
    ).toEqual([]);
    expect(within(card()).queryByRole("button")).toBeNull();
  });

  it("saves an edit as the mandate in one accept", async () => {
    const server = serve();
    renderTranscript([proposeCall()]);
    await statusOf("Waiting for review");
    fireEvent.click(within(card()).getByRole("button", { name: "Edit" }));
    fireEvent.change(within(card()).getByRole("textbox", { name: "Edited mandate" }), {
      target: { value: "## Goals\nShip every day." },
    });
    fireEvent.click(within(card()).getByRole("button", { name: "Save as mandate" }));
    await statusOf("Accepted with edits");
    expect(server.requests.filter((request) => request.method === "POST")).toEqual([
      {
        method: "POST",
        path: `${PROJECT}/factory/mandate-proposals/${PROPOSAL}/accept`,
        body: { text: "## Goals\nShip every day." },
      },
    ]);
    expect(server.mandate).toBe("## Goals\nShip every day.");
  });

  it("says so when a server from before edited accepts saves the proposal as is", async () => {
    const server = serve({ editedAccepts: false });
    renderTranscript([proposeCall()]);
    await statusOf("Waiting for review");
    fireEvent.click(within(card()).getByRole("button", { name: "Edit" }));
    fireEvent.change(within(card()).getByRole("textbox", { name: "Edited mandate" }), {
      target: { value: "## Goals\nShip every day." },
    });
    fireEvent.click(within(card()).getByRole("button", { name: "Save as mandate" }));
    await statusOf("Accepted");
    expect(within(card()).getByRole("alert")).toHaveTextContent(
      "The server saved the proposal without your edits.",
    );
    expect(server.mandate).toBe("## Goals\nShip daily.");
  });

  it("dismisses the proposal and leaves the mandate", async () => {
    const server = serve();
    renderTranscript([proposeCall()]);
    await statusOf("Waiting for review");
    fireEvent.click(within(card()).getByRole("button", { name: "Dismiss" }));
    await statusOf("Dismissed");
    expect(server.mandate).toBe("## Goals\nShip weekly.");
  });

  it("offers only Dismiss once a newer proposal replaces it", async () => {
    serve({ pending: [PROPOSAL, NEWER] });
    renderTranscript([proposeCall()]);
    await statusOf("Replaced by a newer proposal");
    expect(within(card()).getByText("A newer proposal below replaces this one.")).toBeVisible();
    expect(within(card()).getAllByRole("button", { name: /Dismiss|Edit|Accept/ })).toHaveLength(1);
    expect(within(card()).getByRole("button", { name: "Dismiss" })).toBeVisible();
  });

  it.each([
    ["accepted", "Accepted"],
    ["edited", "Accepted with edits"],
    ["dismissed", "Dismissed"],
    ["unknown", "No longer pending"],
  ])("after a reload, reads a %s proposal's state once for every card", async (outcome, label) => {
    const server = serve({ pending: [] });
    if (outcome !== "unknown") server.outcomes.set(PROPOSAL, outcome);
    renderTranscript([proposeCall(), { ...proposeCall(), itemId: "again" }]);
    await waitFor(() => expect(screen.getAllByText(`· ${label}`)).toHaveLength(2));
    const stateReads = server.requests.filter(
      (request) => request.path === `${PROJECT}/factory/mandate-proposals/${PROPOSAL}`,
    );
    expect(stateReads).toHaveLength(1);
  });

  it("reads no state for a pending proposal", async () => {
    const server = serve();
    renderTranscript([proposeCall()]);
    await statusOf("Waiting for review");
    expect(server.requests.map((request) => request.path)).not.toContain(
      `${PROJECT}/factory/mandate-proposals/${PROPOSAL}`,
    );
  });

  it("is read-only for someone who can't accept it", async () => {
    serve({ level: LEVEL_EDIT });
    renderTranscript([proposeCall()]);
    await statusOf("Waiting for review");
    expect(within(card()).getByText("A Manager or the project owner can accept it.")).toBeVisible();
    expect(within(card()).queryByRole("button", { name: /Accept|Edit|Dismiss/ })).toBeNull();
  });

  it("shows the proposal while the call runs", () => {
    serve();
    renderTranscript([proposeCall(undefined, null)]);
    expect(within(card()).getByText("Proposing…")).toBeInTheDocument();
    expect(within(card()).getByRole("heading", { name: "Goals" })).toBeInTheDocument();
  });
});
