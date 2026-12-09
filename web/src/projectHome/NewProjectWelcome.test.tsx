import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AnyBlock } from "@/lib/blocks";
import type { ProjectIdentity, SetupProposal } from "@/lib/projectsApi";
import type * as SessionsApi from "@/lib/sessionsApi";
import { postEvent, sendUserMessage } from "@/lib/sessionsApi";
import { conversationRegistry } from "@/store/conversationRegistry";
import { resetProjectSetupSends, runProjectSetup, SETUP_ACCEPTED_HOLD_MS } from "./askLead";
import { NewProjectWelcome } from "./ProjectTicketBoard";

const state = vi.hoisted(() => ({
  project: { id: "p1", name: "P", main_session_id: "lead-session" } as Record<string, unknown>,
  team: [] as Partial<ProjectIdentity>[],
  harness: "claude-native",
  setup: null as Partial<SetupProposal> | null,
}));
vi.mock("./SetupProposalReview", () => ({ useOwnersPendingSetup: () => state.setup }));
vi.mock("./useProjectAgentSession", () => ({
  useProjectRecord: () => ({ data: state.project }),
}));
vi.mock("./useProjectIdentities", () => ({
  useProjectIdentities: () => ({ data: state.team }),
}));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApi>()),
  sendUserMessage: vi.fn(async () => ({ queued: false })),
  getSessionSlim: vi.fn(async () => ({ id: "lead-session", harness: state.harness })),
  postEvent: vi.fn(async () => ({ queued: false })),
}));
vi.mock("@/components/TidePool", () => ({ TidePoolScene: () => null }));

const lead = { id: "orchestrator", name: "Lead", builtin: true };
const ctx = { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: "r1", itemId: null };
const greeting: AnyBlock = { type: "text_done", ctx, fullText: "Hi", hasCodeBlocks: false };

function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname + location.search}</output>;
}

function renderWelcome() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={["/projects/p1"]}>
        <NewProjectWelcome projectId="p1" />
        <LocationProbe />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.useRealTimers();
  resetProjectSetupSends();
  conversationRegistry.clear();
  state.project = { id: "p1", name: "P", main_session_id: "lead-session" };
  state.team = [];
  state.harness = "claude-native";
  state.setup = null;
});

describe("a new project's welcome", () => {
  it("offers the Lead's setup while only the Lead is on the team", async () => {
    state.team = [lead];
    renderWelcome();
    expect(screen.getByTestId("new-project-welcome")).toHaveTextContent(
      "Describe the first job, or have the Lead set up the team first.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Set up the team" }));
    await waitFor(() =>
      expect(sendUserMessage).toHaveBeenCalledExactlyOnceWith("lead-session", "/project-setup"),
    );
    expect(screen.getByTestId("location")).toHaveTextContent("/projects/p1/orchestrator");
  });

  it("runs the setup skill as a skill event for an in-process Lead", async () => {
    state.team = [lead];
    state.harness = "claude-sdk";
    renderWelcome();
    fireEvent.click(screen.getByRole("button", { name: "Set up the team" }));
    // An in-process harness doesn't read "/project-setup" from a plain message.
    await waitFor(() =>
      expect(postEvent).toHaveBeenCalledExactlyOnceWith("lead-session", {
        type: "slash_command",
        data: { kind: "skill", name: "project-setup", arguments: "" },
      }),
    );
    expect(sendUserMessage).not.toHaveBeenCalled();
  });

  it.each([
    ["a native Lead reads the command", "claude-native", sendUserMessage],
    ["an in-process Lead gets the skill event", "claude-sdk", postEvent],
  ])("clears the offer once the server accepts, when %s", async (_case, harness, sendMock) => {
    state.team = [lead];
    state.harness = harness;
    let accept!: () => void;
    vi.mocked(sendMock).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          accept = () => resolve({ queued: false });
        }),
    );
    renderWelcome();
    fireEvent.click(screen.getByRole("button", { name: "Set up the team" }));
    await waitFor(() => expect(sendMock).toHaveBeenCalledOnce());
    expect(screen.getByRole("button", { name: "Set up the team" })).toBeDisabled();
    accept();
    // The Lead chat may not show the message yet, but the offer never comes back enabled.
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Set up the team" })).toBeNull(),
    );
    expect(screen.getByTestId("new-project-welcome")).toHaveTextContent(
      "Describe the first job, and the factory takes it from there.",
    );
  });

  it("brings the offer back when the send fails", async () => {
    state.team = [lead];
    vi.mocked(sendUserMessage).mockRejectedValueOnce(new Error("Lead is offline"));
    renderWelcome();
    fireEvent.click(screen.getByRole("button", { name: "Set up the team" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Lead is offline");
    expect(screen.getByRole("button", { name: "Set up the team" })).toBeEnabled();
  });

  it("waits on a setup another button already sent", async () => {
    state.team = [lead];
    let accept!: () => void;
    vi.mocked(sendUserMessage).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          accept = () => resolve({ queued: false });
        }),
    );
    const sent = runProjectSetup("lead-session");
    renderWelcome();
    expect(screen.getByRole("button", { name: "Set up the team" })).toBeDisabled();
    await waitFor(() => expect(sendUserMessage).toHaveBeenCalledOnce());
    accept();
    await sent;
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Set up the team" })).toBeNull(),
    );
  });

  it("brings the offer back when the Lead chat still shows nothing after the hold", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    state.team = [lead];
    renderWelcome();
    fireEvent.click(screen.getByRole("button", { name: "Set up the team" }));
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Set up the team" })).toBeNull(),
    );
    // A greeting alone isn't the request: the turn may have failed before rendering it.
    act(() => conversationRegistry.acquire("lead-session").setState({ blocks: [greeting] }));
    act(() => vi.advanceTimersByTime(SETUP_ACCEPTED_HOLD_MS - 1_000));
    expect(screen.queryByRole("button", { name: "Set up the team" })).toBeNull();
    act(() => vi.advanceTimersByTime(1_000));
    expect(screen.getByRole("button", { name: "Set up the team" })).toBeEnabled();
  });

  it("keeps the offer away once the request shows, until the Lead opens its setup", async () => {
    state.team = [lead];
    const chat = conversationRegistry.acquire("lead-session");
    chat.setState({ blocks: [greeting] });
    renderWelcome();
    fireEvent.click(screen.getByRole("button", { name: "Set up the team" }));
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Set up the team" })).toBeNull(),
    );
    const request: AnyBlock = {
      type: "user_message",
      ctx,
      content: [{ type: "input_text", text: "/project-setup" }],
    };
    act(() => chat.setState({ blocks: [greeting, request] }));
    expect(screen.queryByRole("button", { name: "Set up the team" })).toBeNull();
  });

  it("isn't released by an old error the Lead chat loads from its history", async () => {
    state.team = [lead];
    renderWelcome();
    fireEvent.click(screen.getByRole("button", { name: "Set up the team" }));
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Set up the team" })).toBeNull(),
    );
    const old: AnyBlock = {
      type: "error",
      ctx: { ...ctx, createdAtS: 1_700_000_000 },
      message: "An earlier turn failed",
      source: "runner",
      code: "",
    };
    act(() => conversationRegistry.acquire("lead-session").setState({ blocks: [greeting, old] }));
    expect(screen.queryByRole("button", { name: "Set up the team" })).toBeNull();
  });

  it("never offers setup again while one is under way", () => {
    state.team = [lead];
    // The Lead's live setup, even with nothing proposed yet.
    state.setup = { id: "setup-1", roles: [] };
    renderWelcome();
    expect(screen.queryByRole("button", { name: "Set up the team" })).toBeNull();
  });

  it.each([
    ["a turn error", { type: "error", ctx, message: "Skill failed", source: "runner", code: "" }],
  ] satisfies [string, AnyBlock][])(
    "hands back to the team's own state once the Lead chat shows %s",
    async (_case, block) => {
      state.team = [lead];
      const chat = conversationRegistry.acquire("lead-session");
      chat.setState({ blocks: [greeting] });
      renderWelcome();
      fireEvent.click(screen.getByRole("button", { name: "Set up the team" }));
      await waitFor(() =>
        expect(screen.queryByRole("button", { name: "Set up the team" })).toBeNull(),
      );
      act(() => chat.setState({ blocks: [greeting, block] }));
      // The team is still only the Lead, so the offer is back, ready to use.
      expect(screen.getByRole("button", { name: "Set up the team" })).toBeEnabled();
    },
  );

  it.each([
    ["the team has roles", () => (state.team = [lead, { id: "pm", name: "PM", builtin: false }])],
    ["the viewer isn't the owner", () => (state.project = { ...state.project, shared: true })],
    [
      "the owner removed the Lead",
      () => (state.project = { ...state.project, lead_removed: true }),
    ],
  ])("keeps the plain welcome when %s", (_case, arrange) => {
    state.team = [lead];
    arrange();
    renderWelcome();
    expect(screen.getByTestId("new-project-welcome")).toHaveTextContent(
      "Describe the first job, and the factory takes it from there.",
    );
    expect(screen.queryByRole("button", { name: "Set up the team" })).toBeNull();
  });
});
