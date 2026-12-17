import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { HuddleSessionView } from "./HuddleSessionView";
import { publishHuddleEvent } from "@/lib/huddleEvents";

const mockFetch = vi.fn();

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: (...args: unknown[]) => mockFetch(...args),
}));
vi.mock("@/hooks/useHosts", () => ({
  useHosts: () => ({ data: [] }),
  useHostModelOptions: () => ({
    data: [
      { id: "gpt-5.4", displayName: "GPT-5.4" },
      {
        id: "example_catalog.default.claude-sonnet-5-5[1m]",
        model: "example_catalog.default.claude-sonnet-5-5",
        displayName: "Sonnet",
      },
    ],
  }),
}));
vi.mock("@/hooks/useAvailableAgents", () => ({
  useAvailableAgents: () => ({ data: [] }),
}));

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function renderView(sessionId: string, huddlesEnabled = true) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[`/c/${sessionId}`]}>
        <Routes>
          <Route
            path="/c/:conversationId"
            element={
              <HuddleSessionView
                sessionId={sessionId}
                title="Test Huddle"
                huddlesEnabled={huddlesEnabled}
              />
            }
          />
          <Route path="/c/conv_survivor" element={<div data-testid="survivor-regular-session" />} />
          <Route path="/c/conv_winner" element={<div data-testid="winner-child-session" />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("HuddleSessionView", () => {
  beforeEach(() => {
    mockFetch.mockReset();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders Forum timeline with [PASS] row, locks edits while running, and redirects on N=1 dissolution", async () => {
    const pausedSnapshot = {
      id: "conv_forum_1",
      title: "Auth Review",
      labels: { "omnigent.huddle": "1", "omnigent.huddle.mode": "forum" },
      huddle: {
        version: 1,
        mode: "forum",
        status: "paused",
        max_rounds: 10,
        current_round: 2,
        participants: [
          {
            id: "p_1",
            child_session_id: "conv_survivor",
            display_name: "Claude Opus #1",
            harness: "claude-native",
            model: "claude-opus-4-7",
            order: 0,
            role: "participant",
            active: true,
          },
          {
            id: "p_2",
            child_session_id: "conv_other",
            display_name: "Codex #1",
            harness: "codex-native",
            model: "gpt-5-codex",
            order: 1,
            role: "participant",
            active: true,
          },
        ],
      },
      items: [
        {
          id: "it_u1",
          type: "message",
          data: { role: "user", content: [{ type: "input_text", text: "Review auth" }] },
        },
        {
          id: "it_a1",
          type: "message",
          data: {
            role: "assistant",
            content: [{ type: "output_text", text: "Use PKCE." }],
            huddle_meta: {
              participant_id: "p_1",
              display_name: "Claude Opus #1",
              harness: "claude-native",
              model: "claude-opus-4-7",
              role: "participant",
              round: 1,
              kind: "response",
              child_session_id: "conv_survivor",
            },
          },
        },
        {
          id: "it_pass",
          type: "message",
          data: {
            role: "assistant",
            content: [{ type: "output_text", text: "[PASS]" }],
            huddle_meta: {
              participant_id: "p_2",
              display_name: "Codex #1",
              harness: "codex-native",
              model: "gpt-5-codex",
              role: "participant",
              round: 2,
              kind: "pass",
              child_session_id: "conv_other",
            },
          },
        },
      ],
    };

    mockFetch
      .mockResolvedValueOnce(jsonResponse(pausedSnapshot))
      .mockResolvedValueOnce(
        jsonResponse({ id: "conv_survivor", dissolved: true, session_id: "conv_survivor" }),
      );

    renderView("conv_forum_1", true);

    await waitFor(() => {
      expect(screen.getByTestId("huddle-unified-timeline")).toBeInTheDocument();
    });
    expect(screen.getByTestId("huddle-pass-row-it_pass")).toHaveTextContent(
      "Codex #1 passed — nothing more to add.",
    );

    // Open roster editor while paused, remove agent #2 -> dissolve to survivor regular session!
    fireEvent.click(screen.getByTestId("huddle-edit-roster-button"));
    fireEvent.click(screen.getByTestId("huddle-participant-remove-1"));
    expect(screen.getByTestId("huddle-save-roster-button")).toHaveTextContent(
      "Convert to regular session",
    );
    fireEvent.click(screen.getByTestId("huddle-save-roster-button"));

    await waitFor(() => {
      expect(screen.getByTestId("survivor-regular-session")).toBeInTheDocument();
    });
  });

  it("renders Competition 3-column grid and supports Pick winner", async () => {
    const compSnapshot = {
      id: "conv_comp_1",
      title: "Cache Benchmark",
      labels: { "omnigent.huddle": "1", "omnigent.huddle.mode": "competition" },
      huddle: {
        version: 1,
        mode: "competition",
        status: "converged",
        max_rounds: 10,
        current_round: 2,
        participants: [
          {
            id: "p_1",
            child_session_id: "conv_winner",
            display_name: "Competitor A",
            harness: "claude-native",
            model: "claude-opus-4-7",
            order: 0,
            role: "participant",
            workspace_subdir: "competitor-a",
            active: true,
          },
          {
            id: "p_2",
            child_session_id: "conv_b",
            display_name: "Competitor B",
            harness: "codex-native",
            model: "gpt-5-codex",
            order: 1,
            role: "participant",
            workspace_subdir: "competitor-b",
            active: true,
          },
          {
            id: "p_3",
            child_session_id: "conv_c",
            display_name: "Competitor C",
            harness: "pi",
            model: "gemini-2.5-pro",
            order: 2,
            role: "participant",
            workspace_subdir: "competitor-c",
            active: true,
          },
        ],
      },
      items: [
        {
          id: "it_u",
          type: "message",
          data: { role: "user", content: [{ type: "input_text", text: "Build an LRU cache" }] },
        },
        {
          id: "it_a",
          type: "message",
          data: {
            role: "assistant",
            content: [{ type: "output_text", text: "Solution A" }],
            huddle_meta: {
              participant_id: "p_1",
              display_name: "Competitor A",
              harness: "claude-native",
              model: "claude-opus-4-7",
              role: "participant",
              round: 1,
              kind: "response",
              child_session_id: "conv_winner",
            },
          },
        },
      ],
    };

    mockFetch
      .mockResolvedValueOnce(jsonResponse(compSnapshot))
      .mockResolvedValueOnce(
        jsonResponse({ winner_participant_id: "p_1", child_session_id: "conv_winner" }),
      )
      .mockResolvedValueOnce(jsonResponse(compSnapshot));

    renderView("conv_comp_1", true);

    await waitFor(() => {
      expect(screen.getByTestId("huddle-competition-grid")).toBeInTheDocument();
    });
    expect(screen.getByTestId("competition-column-p_1")).toBeInTheDocument();
    expect(screen.getByTestId("competition-column-p_2")).toBeInTheDocument();
    expect(screen.getByTestId("competition-column-p_3")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("competition-pick-winner-p_1"));
    await waitFor(() => {
      expect(screen.getByTestId("winner-child-session")).toBeInTheDocument();
    });
  });

  it("renders Debate Judge notes and Final Verdict distinctly", async () => {
    const debateSnapshot = {
      id: "conv_debate_1",
      title: "Monolith vs Microservices",
      labels: { "omnigent.huddle": "1", "omnigent.huddle.mode": "debate" },
      huddle: {
        version: 1,
        mode: "debate",
        status: "verdict_reached",
        max_rounds: 10,
        current_round: 2,
        participants: [
          {
            id: "p_1",
            child_session_id: "conv_d1",
            display_name: "Debater 1",
            harness: "claude-native",
            model: "claude-opus-4-7",
            order: 0,
            role: "debater",
            stance: "Pro Monolith",
            active: true,
          },
          {
            id: "p_2",
            child_session_id: "conv_d2",
            display_name: "Debater 2",
            harness: "codex-native",
            model: "gpt-5-codex",
            order: 1,
            role: "debater",
            active: true,
          },
          {
            id: "p_3",
            child_session_id: "conv_j",
            display_name: "Chief Judge",
            harness: "claude-native",
            model: "claude-sonnet-4-6",
            order: 2,
            role: "judge",
            active: true,
          },
        ],
      },
      items: [
        {
          id: "it_j1",
          type: "message",
          data: {
            role: "assistant",
            content: [{ type: "output_text", text: "Address deployment speed next." }],
            huddle_meta: {
              participant_id: "p_3",
              display_name: "Chief Judge",
              harness: "claude-native",
              model: "claude-sonnet-4-6",
              role: "judge",
              round: 1,
              kind: "judge_note",
              child_session_id: "conv_j",
            },
          },
        },
        {
          id: "it_v1",
          type: "message",
          data: {
            role: "assistant",
            content: [{ type: "output_text", text: "Modular monolith wins." }],
            huddle_meta: {
              participant_id: "p_3",
              display_name: "Chief Judge",
              harness: "claude-native",
              model: "claude-sonnet-4-6",
              role: "judge",
              round: 2,
              kind: "verdict",
              child_session_id: "conv_j",
            },
          },
        },
      ],
    };

    mockFetch.mockResolvedValueOnce(jsonResponse(debateSnapshot));
    renderView("conv_debate_1", true);

    await waitFor(() => {
      expect(screen.getByTestId("huddle-judge-card")).toBeInTheDocument();
      expect(screen.getByTestId("huddle-verdict-card")).toBeInTheDocument();
    });
    expect(screen.getByTestId("huddle-verdict-card")).toHaveTextContent("Final Verdict");
  });

  it("renders read-only fallback with child links when huddles flag is disabled", async () => {
    mockFetch
      .mockResolvedValueOnce(
        jsonResponse({
          id: "conv_off_1",
          title: "Saved Huddle",
          labels: { "omnigent.huddle": "1" },
          huddle: null,
          items: [
            {
              id: "it_1",
              type: "message",
              data: { role: "user", content: [{ type: "input_text", text: "Historical prompt" }] },
            },
          ],
        }),
      )
      .mockResolvedValueOnce(jsonResponse([{ id: "conv_winner", title: "Claude Opus #1" }]));

    renderView("conv_off_1", false);

    await waitFor(() => {
      expect(screen.getByTestId("huddle-readonly-fallback")).toBeInTheDocument();
      expect(screen.getByText("Historical prompt")).toBeInTheDocument();
      expect(screen.getByRole("link", { name: "Claude Opus #1" })).toBeInTheDocument();
    });
    expect(screen.getByText(/Huddles is currently disabled/)).toBeInTheDocument();
  });

  it("streams a competitor's turn, keeps follow-ups and removed columns, and swaps a model", async () => {
    const competitor = (id: string, name: string, active = true) => ({
      id,
      child_session_id: `conv_${id}`,
      agent_id: `ag_${id}`,
      display_name: name,
      harness: "codex-native",
      model: "gpt-5-codex",
      order: Number(id.slice(-1)),
      role: "participant",
      active,
    });
    const answer = (id: string, participant: string, round: number, text: string) => ({
      id,
      type: "message",
      data: {
        role: "assistant",
        content: [{ type: "output_text", text }],
        huddle_meta: {
          participant_id: participant,
          display_name: participant,
          harness: "codex-native",
          model: "gpt-5-codex",
          role: "participant",
          round,
          kind: "response",
          child_session_id: `conv_${participant}`,
        },
      },
    });
    const prompt = (id: string, text: string) => ({
      id,
      type: "message",
      data: { role: "user", content: [{ type: "input_text", text }] },
    });
    const huddle = {
      version: 1,
      revision: 5,
      mode: "competition",
      status: "running",
      max_rounds: 3,
      current_round: 4,
      run_start_round: 3,
      pending_participant_ids: ["p_1"],
      participants: [
        competitor("p_1", "Alpha"),
        competitor("p_2", "Beta"),
        competitor("p_3", "Gone", false),
      ],
      usage: { input_tokens: 1200, output_tokens: 300, total_cost_usd: 0.42, by_participant: {} },
      live_text: { p_1: { round: 4, text: "Lock-" } },
    };
    const snapshot = {
      id: "conv_comp_live",
      title: "Ring buffer",
      huddle,
      items: [
        prompt("it_u1", "Build a ring buffer"),
        answer("it_a1", "p_1", 3, "Alpha v1"),
        answer("it_a3", "p_3", 3, "Gone v1"),
        answer("it_a9", "p_9", 3, "Deleted v1"),
        prompt("it_u2", "Now make it lock-free"),
      ],
    };
    mockFetch.mockImplementation(async (_url: string, init?: RequestInit) =>
      init?.method === "PATCH"
        ? jsonResponse({
            id: "conv_comp_live",
            dissolved: false,
            huddle: { ...huddle, status: "paused" },
          })
        : jsonResponse(snapshot),
    );
    renderView("conv_comp_live");
    await waitFor(() => expect(screen.getByTestId("huddle-competition-grid")).toBeInTheDocument());

    // Both prompts and the removed competitor's answer stay on screen.
    expect(screen.getByText("Build a ring buffer")).toBeInTheDocument();
    expect(screen.getByText("Now make it lock-free")).toBeInTheDocument();
    expect(screen.getByTestId("competition-column-p_3")).toHaveTextContent("Removed");
    expect(screen.getByText("Gone v1")).toBeInTheDocument();
    // A competitor whose session was deleted left the roster; its answers keep its column.
    expect(screen.getByTestId("competition-column-p_9")).toHaveTextContent("Deleted");
    expect(screen.getByText("Deleted v1")).toBeInTheDocument();
    // Rounds count from the latest prompt, and the participants' usage is summed.
    expect(screen.getByTestId("huddle-round-counter")).toHaveTextContent("Round 1");
    expect(screen.getByTestId("huddle-usage")).toHaveTextContent("$0.42");

    // A page opened mid-turn shows what the speaker has written so far.
    expect(screen.getByTestId("competition-cell-p_1-4")).toHaveTextContent("Lock-");

    const event = { conversationId: "conv_comp_live" };
    act(() => {
      publishHuddleEvent({
        ...event,
        type: "session_huddle_delta",
        participantId: "p_1",
        round: 4,
        delta: "free",
      });
      publishHuddleEvent({
        ...event,
        type: "session_huddle_delta",
        participantId: "p_1",
        round: 4,
        delta: " v2",
      });
    });
    expect(screen.getByTestId("competition-cell-p_1-4")).toHaveTextContent("Lock-free v2");

    act(() => {
      publishHuddleEvent({
        ...event,
        type: "session_huddle_updated",
        huddle: {
          ...huddle,
          revision: 6,
          awaiting_input_participant_ids: ["p_1"],
        },
      });
    });
    expect(screen.getByTestId("huddle-awaiting-input-banner")).toHaveTextContent("Alpha");

    act(() => {
      publishHuddleEvent({
        ...event,
        type: "session_huddle_updated",
        huddle: {
          ...huddle,
          revision: 7,
          status: "max_rounds_reached",
          current_round: 6,
          pending_participant_ids: [],
        },
      });
    });
    expect(screen.getByTestId("huddle-max-rounds-banner")).toBeInTheDocument();
    // The round budget is spent, so only a follow-up or a higher limit continues.
    expect(screen.queryByTestId("huddle-resume-button")).not.toBeInTheDocument();

    // A model swap is sent with the participant's id, not locked.
    fireEvent.click(screen.getByTestId("huddle-edit-roster-button"));
    fireEvent.change(screen.getByTestId("huddle-participant-model-1"), {
      target: { value: "gpt-5.4" },
    });
    fireEvent.click(screen.getByTestId("huddle-save-roster-button"));
    await waitFor(() =>
      expect(mockFetch.mock.calls.some(([, init]) => init?.method === "PATCH")).toBe(true),
    );
    const [, patch] = mockFetch.mock.calls.find(([, init]) => init?.method === "PATCH") as [
      string,
      RequestInit,
    ];
    expect(JSON.parse(String(patch.body)).participants).toMatchObject([
      { id: "p_1", model: "gpt-5-codex" },
      { id: "p_2", model: "gpt-5.4", agent_id: "ag_p_2" },
    ]);
  });

  it("applies unsaved agent names when the huddle is resumed instead of dropping them", async () => {
    const agent = (id: string, name: string, role: string, order: number) => ({
      id,
      child_session_id: `conv_${id}`,
      agent_id: `ag_${id}`,
      display_name: name,
      harness: "claude-native",
      model: "default",
      order,
      role,
      active: true,
    });
    const huddle = {
      version: 1,
      revision: 9,
      mode: "debate",
      status: "paused",
      max_rounds: 10,
      current_round: 1,
      participants: [
        agent("p_1", "Claude Native #1", "debater", 0),
        agent("p_2", "Claude Native #2", "debater", 1),
        agent("p_3", "Judge (Claude Native)", "judge", 2),
      ],
    };
    const renamed = {
      ...huddle,
      revision: 10,
      participants: huddle.participants.map((p) =>
        p.id === "p_1" ? { ...p, display_name: "Sonnet" } : p,
      ),
    };
    let saved = false;
    const calls: string[] = [];
    mockFetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (init?.method === "PATCH") {
        saved = true;
        calls.push(`PATCH ${JSON.parse(String(init.body)).participants[0].display_name}`);
        return jsonResponse({ id: "conv_debate_edit", dissolved: false, huddle: renamed });
      }
      if (init?.method === "POST") {
        calls.push(`POST ${url.split("/").at(-1)}`);
        return jsonResponse({
          id: "conv_debate_edit",
          dissolved: false,
          huddle: {
            ...(saved ? renamed : huddle),
            revision: 11,
            status: "running",
            pending_participant_ids: ["p_1"],
          },
        });
      }
      const state = calls.includes("POST resume")
        ? {
            ...(saved ? renamed : huddle),
            revision: 11,
            status: "running",
            pending_participant_ids: ["p_1"],
          }
        : saved
          ? renamed
          : huddle;
      return jsonResponse({
        id: "conv_debate_edit",
        title: "Tabs or spaces",
        huddle: state,
        items: [],
      });
    });

    renderView("conv_debate_edit");
    await waitFor(() => expect(screen.getByTestId("huddle-resume-button")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("huddle-edit-roster-button"));
    fireEvent.change(screen.getByTestId("huddle-participant-name-0"), {
      target: { value: "Sonnet" },
    });
    expect(screen.getByTestId("huddle-unsaved-notice")).toBeInTheDocument();
    expect(screen.getByTestId("huddle-resume-button")).toHaveTextContent("Save & resume");

    fireEvent.click(screen.getByTestId("huddle-resume-button"));

    // The rename is saved before the agents start, so the speaker keeps its new name.
    await waitFor(() => expect(screen.getByTestId("huddle-active-indicator")).toBeInTheDocument());
    expect(calls).toEqual(["PATCH Sonnet", "POST resume"]);
    expect(screen.getByTestId("huddle-active-indicator")).toHaveTextContent("Sonnet");
    expect(screen.getByTestId("huddle-active-indicator")).not.toHaveTextContent("Claude Native #1");
  });

  it("names each agent's harness and model the way the pickers do, not by raw id", async () => {
    const agent = (id: string, harness: string, model: string, role: string, order: number) => ({
      id,
      child_session_id: `conv_${id}`,
      display_name: id,
      harness,
      model,
      order,
      role,
      active: true,
    });
    mockFetch.mockImplementation(async () =>
      jsonResponse({
        id: "conv_debate_names",
        title: "Tabs or spaces",
        host_id: "host_1",
        huddle: {
          version: 1,
          mode: "debate",
          status: "running",
          max_rounds: 10,
          current_round: 1,
          pending_participant_ids: ["Sonnet"],
          participants: [
            agent(
              "Sonnet",
              "claude-native",
              "example_catalog.default.claude-sonnet-5-5[1m]",
              "debater",
              0,
            ),
            // A model the host's catalog does not list keeps its id, without the namespace.
            agent("Sol", "codex-native", "example_catalog.default.gpt-6-1-sol", "debater", 1),
            agent("GLM", "claude-native", "default", "judge", 2),
          ],
        },
        items: [],
      }),
    );
    renderView("conv_debate_names");
    await waitFor(() => expect(screen.getByTestId("huddle-chip-Sonnet")).toBeInTheDocument());

    expect(screen.getByTestId("huddle-chip-Sonnet")).toHaveTextContent("Claude Code · Sonnet");
    expect(screen.getByTestId("huddle-chip-Sol")).toHaveTextContent("Codex · gpt-6-1-sol");
    expect(screen.getByTestId("huddle-chip-GLM")).toHaveTextContent("Claude Code · default model");
    // The working card names its speaker the same way.
    expect(screen.getByTestId("huddle-active-indicator")).toHaveTextContent(
      "Round 1Claude Code · Sonnet",
    );
    expect(screen.getByTestId("huddle-session-view")).not.toHaveTextContent("example_catalog");
    expect(screen.getByTestId("huddle-session-view")).not.toHaveTextContent("claude-native");
    // The exact ids stay available on hover, on the chip and the working card.
    expect(
      screen.getAllByTitle("claude-native · example_catalog.default.claude-sonnet-5-5[1m]"),
    ).toHaveLength(2);
  });

  it("pauses, renames and removes an agent from the menu on its chip", async () => {
    const agent = (id: string, name: string) => ({
      id,
      child_session_id: `conv_${id}`,
      agent_id: `ag_${id}`,
      display_name: name,
      harness: "codex-native",
      model: "gpt-5-codex",
      order: Number(id.slice(-1)),
      role: "participant",
      active: true,
      paused: false,
    });
    let huddle = {
      version: 1,
      revision: 3,
      mode: "forum",
      status: "running",
      max_rounds: 10,
      current_round: 1,
      pending_participant_ids: ["p_1"],
      participants: [agent("p_1", "Alpha"), agent("p_2", "Beta"), agent("p_3", "Gamma")],
    };
    const calls: { url: string; body: Record<string, unknown> }[] = [];
    mockFetch.mockImplementation(async (url: string, init?: RequestInit) => {
      if (init?.method === "PATCH") {
        calls.push({ url, body: JSON.parse(String(init.body)) });
        if (url.includes("/participants/")) {
          huddle = {
            ...huddle,
            revision: huddle.revision + 1,
            participants: huddle.participants.map((p) =>
              p.id === "p_2" ? { ...p, paused: true } : p,
            ),
          };
        }
        return jsonResponse({ id: "conv_menu", dissolved: false, huddle });
      }
      return jsonResponse({ id: "conv_menu", title: "Menu", huddle, items: [] });
    });
    renderView("conv_menu");
    await waitFor(() => expect(screen.getByTestId("huddle-chip-p_2")).toBeInTheDocument());
    const openMenu = (id: string) =>
      fireEvent.pointerDown(screen.getByTestId(`huddle-chip-menu-${id}`), { button: 0 });
    const item = (name: string) => screen.getByRole("menuitem", { name });

    // While the huddle runs, an agent can be paused but not renamed or removed.
    openMenu("p_2");
    expect(item("Rename")).toHaveAttribute("data-disabled");
    expect(item("Remove")).toHaveAttribute("data-disabled");
    expect(screen.getByText(/Pause the huddle first/)).toBeInTheDocument();
    fireEvent.click(item("Pause agent"));
    await waitFor(() => expect(screen.getByTestId("huddle-chip-p_2")).toHaveTextContent("paused"));
    expect(calls[0]).toEqual({
      url: "/v1/huddles/conv_menu/participants/p_2",
      body: { paused: true },
    });
    openMenu("p_2");
    expect(item("Resume agent")).toBeInTheDocument();
    fireEvent.keyDown(screen.getByRole("menu"), { key: "Escape" });

    // Once the huddle is paused, the name is edited in place.
    huddle = {
      ...huddle,
      status: "paused",
      pending_participant_ids: [],
      revision: huddle.revision + 1,
    };
    act(() => {
      publishHuddleEvent({
        conversationId: "conv_menu",
        type: "session_huddle_updated",
        huddle,
      });
    });
    openMenu("p_1");
    await waitFor(() => expect(item("Rename")).not.toHaveAttribute("data-disabled"));
    fireEvent.click(item("Rename"));
    const nameField = await screen.findByTestId("huddle-chip-rename-p_1");
    fireEvent.change(nameField, { target: { value: "Lead" } });
    fireEvent.submit(nameField);
    await waitFor(() => expect(calls).toHaveLength(2));
    expect(calls[1].url).toBe("/v1/huddles/conv_menu/config");
    expect(
      (calls[1].body.participants as { display_name: string }[]).map((p) => p.display_name),
    ).toEqual(["Lead", "Beta", "Gamma"]);

    openMenu("p_3");
    await waitFor(() => expect(item("Remove")).not.toHaveAttribute("data-disabled"));
    fireEvent.click(item("Remove"));
    await waitFor(() => expect(calls).toHaveLength(3));
    expect((calls[2].body.participants as { id: string }[]).map((p) => p.id)).toEqual([
      "p_1",
      "p_2",
    ]);
  });

  describe("threaded timelines", () => {
    const agent = (id: string, name: string, role = "participant") => ({
      id,
      child_session_id: `conv_${id}`,
      display_name: name,
      harness: "codex-native",
      model: "gpt-5-codex",
      order: Number(id.slice(-1)),
      role,
      active: true,
    });
    const prompt = (id: string, text: string) => ({
      id,
      type: "message",
      data: { role: "user", content: [{ type: "input_text", text }] },
    });
    const turn = (
      id: string,
      speaker: ReturnType<typeof agent>,
      round: number,
      text: string,
      kind = "response",
    ) => ({
      id,
      type: "message",
      data: {
        role: "assistant",
        content: [{ type: "output_text", text }],
        huddle_meta: {
          participant_id: speaker.id,
          display_name: speaker.display_name,
          harness: speaker.harness,
          model: speaker.model,
          role: speaker.role,
          round,
          kind,
          child_session_id: speaker.child_session_id,
        },
      },
    });
    const serve = (mode: string, participants: unknown[], items: unknown[]) =>
      mockFetch.mockImplementation(async () =>
        jsonResponse({
          id: "conv_thread",
          title: "Thread",
          huddle: {
            version: 1,
            mode,
            status: "paused",
            max_rounds: 100,
            current_round: 2,
            participants,
          },
          items,
        }),
      );

    it("sets a Debate's replies one step in and brings the Judge back out", async () => {
      const pro = agent("p_1", "Pro", "debater");
      const con = agent("p_2", "Con", "debater");
      const judge = agent("p_3", "Judge", "judge");
      serve(
        "debate",
        [pro, con, judge],
        [
          prompt("it_u", "Monolith or microservices?"),
          turn("it_d1", pro, 1, "A monolith keeps deploys simple."),
          turn("it_d2", con, 1, "That breaks down at scale."),
          turn("it_j", judge, 1, "Address team size next.", "judge_note"),
        ],
      );
      renderView("conv_thread");
      const replies = await screen.findByTestId("huddle-debate-replies");

      // Both debaters answer inside the thread; the Judge closes the round outside it.
      expect(within(replies).getAllByTestId("huddle-message-card")).toHaveLength(2);
      expect(within(replies).getByText("That breaks down at scale.")).toBeInTheDocument();
      expect(within(replies).queryByTestId("huddle-judge-card")).not.toBeInTheDocument();
      expect(screen.getByTestId("huddle-judge-card")).toHaveTextContent("Address team size next.");
      // Nothing folds in a Debate.
      expect(screen.queryByTestId("huddle-round-toggle-1")).not.toBeInTheDocument();
    });

    it("folds a Collaboration's earlier rounds and replies, leaving the newest open", async () => {
      const alpha = agent("p_1", "Alpha");
      const beta = agent("p_2", "Beta");
      serve(
        "forum",
        [alpha, beta],
        [
          prompt("it_u", "Design our auth flow"),
          turn("it_a1", alpha, 1, "Use JWT for sessions."),
          turn("it_a2", beta, 1, "Add a short expiry."),
          turn("it_a3", alpha, 2, "Keep both, plus rotation."),
          turn("it_a4", beta, 2, "And revoke on logout."),
          turn("it_p", alpha, 2, "[PASS]", "pass"),
        ],
      );
      renderView("conv_thread");
      const earlier = await screen.findByTestId("huddle-round-toggle-1");

      // The earlier round is a header; the latest is open on its newest reply.
      expect(earlier).toHaveAttribute("aria-expanded", "false");
      expect(earlier).toHaveTextContent("Round 1");
      expect(earlier).toHaveTextContent("2 replies");
      expect(screen.queryByText("Use JWT for sessions.")).not.toBeInTheDocument();
      const latest = screen.getByTestId("huddle-round-toggle-2");
      expect(latest).toHaveAttribute("aria-expanded", "true");
      expect(latest).toHaveTextContent("2 replies · 1 passed");
      expect(screen.getAllByTestId("huddle-message-card")).toHaveLength(1);
      expect(screen.getByTestId("huddle-message-card")).toHaveTextContent("And revoke on logout.");
      // The reply before it is one line: who, and how it starts.
      const folded = screen.getByTestId("huddle-reply-toggle-it_a3");
      expect(folded).toHaveAttribute("aria-expanded", "false");
      expect(folded).toHaveTextContent("Alpha");
      expect(folded).toHaveTextContent("Keep both, plus rotation.");
      expect(screen.getByTestId("huddle-pass-row-it_p")).toHaveTextContent("Alpha passed");

      // Opening a line shows the reply in full, and it can be folded back.
      fireEvent.click(folded);
      expect(screen.getAllByTestId("huddle-message-card")).toHaveLength(2);
      fireEvent.click(screen.getByTestId("huddle-reply-toggle-it_a3"));
      expect(screen.getAllByTestId("huddle-message-card")).toHaveLength(1);

      // Opening the earlier round lists its replies as lines.
      fireEvent.click(earlier);
      expect(screen.getByTestId("huddle-reply-toggle-it_a1")).toHaveTextContent(
        "Use JWT for sessions.",
      );
      expect(screen.getAllByTestId("huddle-message-card")).toHaveLength(1);
    });
  });
});
