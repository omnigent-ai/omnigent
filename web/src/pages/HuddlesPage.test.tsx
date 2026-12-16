import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import HuddlesPage from "./HuddlesPage";
import {
  HUDDLE_LABEL_KEY,
  HUDDLE_MODE_LABEL_KEY,
  HUDDLE_PARENT_ID_LABEL_KEY,
  HUDDLE_STATUS_LABEL_KEY,
  formatModelBaseName,
  huddleRowLabel,
  hideCollapsedHuddleRows,
  orderHuddleRows,
} from "@/lib/huddlesApi";
import type { Conversation } from "@/hooks/useConversations";

const mockFetch = vi.fn();
const mockSendUserMessage = vi.fn();

const host = {
  host_id: "host_1",
  name: "dev-host",
  owner: "local",
  status: "online",
  // Pi is installed nowhere on this host, so the roster must not offer it.
  configured_harnesses: { "claude-native": true, "codex-native": true, "pi-native": false },
};
const agent = (id: string, name: string, display_name: string, harness: string) => ({
  id,
  name,
  display_name,
  harness,
  description: null,
  skills: [],
});
// What the shared New-session start hook resolves for this page.
const start = {
  hosts: [host],
  hostId: "host_1" as string | null,
  hostOnline: true,
  sandboxSelected: false,
  workspacePath: "/repo" as string | null,
  workspaceInvalid: false,
  agentList: [
    agent("ag_claude", "claude-native-ui", "Claude Code", "claude-native"),
    agent("ag_codex", "codex-native-ui", "Codex", "codex-native"),
    agent("ag_pi", "pi-native-ui", "Pi", "pi-native"),
  ],
};

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: (...args: unknown[]) => mockFetch(...args),
}));
vi.mock("@/lib/sessionsApi", () => ({
  sendUserMessage: (...args: unknown[]) => mockSendUserMessage(...args),
}));
vi.mock("@/components/sessionStart/SessionStartFields", () => ({
  useSessionStart: () => start,
}));
vi.mock("@/components/sessionStart/SessionStartControls", () => ({
  HostPicker: () => <div data-testid="huddle-host" />,
  SessionStartWorkspaceBar: () => <div data-testid="huddle-workspace-bar" />,
}));
vi.mock("@/shell/ProjectPicker", () => ({ ProjectPicker: () => null }));
vi.mock("@/hooks/useConversations", () => ({
  useProjects: () => ({ data: [] }),
  useResolveOrCreateProjectId: () => async () => "proj_1",
}));
vi.mock("@/hooks/useHosts", () => ({
  useHostModelOptions: (_hostId: string | null, harness: string) => ({
    data: harness === "claude-native" ? [{ id: "opus", displayName: "Opus" }] : [],
  }),
}));

function renderPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={["/huddles"]}>
        <Routes>
          <Route path="/huddles" element={<HuddlesPage />} />
          <Route path="/c/:conversationId" element={<div data-testid="opened-session" />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const created = (body: object) =>
  new Response(JSON.stringify(body), {
    status: 201,
    headers: { "Content-Type": "application/json" },
  });

describe("HuddlesPage", () => {
  beforeEach(() => {
    mockFetch.mockReset();
    mockSendUserMessage.mockReset();
    start.hostOnline = true;
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("selects Collaboration by default, offers the host's agents, and switches tiles", () => {
    renderPage();

    const forumTile = screen.getByTestId("huddle-tile-forum");
    const debateTile = screen.getByTestId("huddle-tile-debate");
    expect(forumTile).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByTestId("huddle-host")).toBeInTheDocument();
    expect(screen.getByTestId("huddle-workspace-bar")).toBeInTheDocument();

    // The default pair uses two different agents that are set up on the host.
    const harness0 = screen.getByTestId("huddle-participant-harness-0") as HTMLSelectElement;
    const harness1 = screen.getByTestId("huddle-participant-harness-1") as HTMLSelectElement;
    expect([harness0.value, harness1.value]).toEqual(["claude-native", "codex-native"]);
    expect([...harness0.options].map((option) => option.text)).toEqual(["Claude Code", "Codex"]);
    // Models come from the host, with the harness default first.
    const model0 = screen.getByTestId("huddle-participant-model-0") as HTMLSelectElement;
    expect([...model0.options].map((option) => option.text)).toEqual(["Default model", "Opus"]);

    fireEvent.click(debateTile);
    expect(debateTile).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByTestId("huddle-participant-row-2")).toBeInTheDocument();
    expect(screen.getByTestId("huddle-participant-stance-1")).toBeInTheDocument();
    expect(screen.queryByTestId("huddle-participant-stance-2")).not.toBeInTheDocument();
    // Two debaters and the Judge are the minimum, so none of them can go yet.
    for (const row of [0, 1, 2]) {
      expect(screen.getByTestId(`huddle-participant-remove-${row}`)).toBeDisabled();
    }

    // A third debater joins ahead of the Judge, with a stance of its own.
    fireEvent.click(screen.getByTestId("huddle-add-agent-button"));
    expect(screen.getByText("Debate roster (3 Debaters + 1 Judge)")).toBeInTheDocument();
    expect(screen.getByTestId("huddle-participant-row-2")).toHaveTextContent("Debater 3");
    expect(screen.getByTestId("huddle-participant-stance-2")).toBeInTheDocument();
    expect(screen.getByTestId("huddle-participant-row-3")).toHaveTextContent("Judge");
    // Now any debater can be removed, but never the Judge.
    expect(screen.getByTestId("huddle-participant-remove-3")).toBeDisabled();
    fireEvent.click(screen.getByTestId("huddle-participant-remove-0"));
    expect(screen.getByText("Debate roster (2 Debaters + 1 Judge)")).toBeInTheDocument();
  });

  it("submits the roster, placement and worktree to POST /v1/huddles", async () => {
    mockFetch.mockResolvedValueOnce(created({ id: "conv_h1", session_id: "conv_h1" }));
    renderPage();

    // A third agent on the same harness gets its own indexed name.
    fireEvent.click(screen.getByTestId("huddle-add-agent-button"));
    fireEvent.change(screen.getByTestId("huddle-participant-harness-2"), {
      target: { value: "claude-native" },
    });
    const name = (index: number) =>
      (screen.getByTestId(`huddle-participant-name-${index}`) as HTMLInputElement).value;
    expect(name(0)).toContain("#1");
    expect(name(2)).toContain("#2");

    fireEvent.change(screen.getByTestId("huddle-participant-model-0"), {
      target: { value: "opus" },
    });
    fireEvent.change(screen.getByTestId("huddle-participant-name-0"), {
      target: { value: "Security Lead" },
    });
    fireEvent.click(screen.getByTestId("huddle-participant-down-0"));
    expect(name(1)).toBe("Security Lead");

    // A duplicate name blocks the start until it is fixed.
    fireEvent.change(screen.getByTestId("huddle-participant-name-0"), {
      target: { value: "security lead" },
    });
    fireEvent.change(screen.getByTestId("huddle-prompt-input"), {
      target: { value: "Review API auth architecture" },
    });
    expect(screen.getByTestId("huddle-start-button")).toBeDisabled();
    fireEvent.change(screen.getByTestId("huddle-participant-name-0"), {
      target: { value: "Reviewer" },
    });

    fireEvent.click(screen.getByTestId("huddle-worktree-toggle"));
    expect(screen.getByTestId("huddle-start-button")).toBeDisabled();
    fireEvent.change(screen.getByTestId("huddle-worktree-branch"), {
      target: { value: "huddle/auth" },
    });
    // The round limit is the server's to set.
    expect(screen.queryByTestId("huddle-max-rounds-input")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("huddle-start-button"));

    await waitFor(() => expect(screen.getByTestId("opened-session")).toBeInTheDocument());
    expect(mockFetch).toHaveBeenCalledTimes(1);
    const [url, init] = mockFetch.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/huddles");
    expect(JSON.parse(String(init.body))).toMatchObject({
      mode: "forum",
      host_id: "host_1",
      workspace: "/repo",
      git: { branch_name: "huddle/auth" },
      participants: [
        { display_name: "Reviewer", harness: "codex-native", agent_id: "ag_codex" },
        {
          display_name: "Security Lead",
          harness: "claude-native",
          agent_id: "ag_claude",
          model: "opus",
        },
        { harness: "claude-native", agent_id: "ag_claude" },
      ],
    });
  });

  it("starts a regular session for a Forum of one and surfaces a refused first message", async () => {
    mockFetch.mockImplementation(async () => created({ id: "conv_solo" }));
    mockSendUserMessage.mockRejectedValueOnce(new Error("host went offline"));
    renderPage();

    fireEvent.click(screen.getByTestId("huddle-participant-remove-1"));
    expect(screen.getByTestId("huddle-solo-forum-notice")).toBeInTheDocument();
    fireEvent.change(screen.getByTestId("huddle-prompt-input"), {
      target: { value: "Solo question" },
    });

    fireEvent.click(screen.getByTestId("huddle-start-button"));
    await waitFor(() =>
      expect(screen.getByTestId("huddle-create-error")).toHaveTextContent("host went offline"),
    );
    expect(screen.queryByTestId("opened-session")).not.toBeInTheDocument();

    fireEvent.click(screen.getByTestId("huddle-start-button"));
    await waitFor(() => expect(screen.getByTestId("opened-session")).toBeInTheDocument());
    const [url, init] = mockFetch.mock.calls[1] as [string, RequestInit];
    expect(url).toBe("/v1/sessions");
    expect(JSON.parse(String(init.body))).toMatchObject({
      agent_id: "ag_claude",
      host_id: "host_1",
      workspace: "/repo",
    });
    expect(mockSendUserMessage).toHaveBeenLastCalledWith("conv_solo", "Solo question");
  });

  it("explains why a huddle cannot start without an online host", () => {
    start.hostOnline = false;
    renderPage();
    fireEvent.change(screen.getByTestId("huddle-prompt-input"), { target: { value: "Hello" } });
    expect(screen.getByTestId("huddle-create-blocker")).toHaveTextContent("choose a host");
    expect(screen.getByTestId("huddle-start-button")).toBeDisabled();
  });

  it("nests huddle participants under their huddle row and labels both", () => {
    const row = (id: string, labels: Record<string, string>, harness?: string) =>
      ({ id, created_at: 10, labels, harness }) as unknown as Conversation;
    const parent = row("conv_huddle", {
      [HUDDLE_LABEL_KEY]: "1",
      [HUDDLE_MODE_LABEL_KEY]: "forum",
      [HUDDLE_STATUS_LABEL_KEY]: "running",
    });
    const other = row("conv_regular", {});
    const child1 = row("conv_c1", { [HUDDLE_PARENT_ID_LABEL_KEY]: "conv_huddle" }, "claude-native");
    const child2 = row("conv_c2", { [HUDDLE_PARENT_ID_LABEL_KEY]: "conv_huddle" }, "codex-native");

    expect(orderHuddleRows([other, parent, child1, child2]).map((c) => c.id)).toEqual([
      "conv_regular",
      "conv_huddle",
      "conv_c1",
      "conv_c2",
    ]);
    // The agents' rows are listed only for a huddle the user expanded.
    const listed = [other, parent, child1, child2];
    expect(hideCollapsedHuddleRows(listed, new Set()).map((c) => c.id)).toEqual([
      "conv_regular",
      "conv_huddle",
    ]);
    expect(hideCollapsedHuddleRows(listed, new Set(["conv_huddle"]))).toEqual(listed);
    expect(huddleRowLabel(parent)).toBe("Huddle · Forum · Running");
    expect(huddleRowLabel(child1)).toBe("claude-native");
    expect(huddleRowLabel(other)).toBeNull();
  });

  it("names agents after their model, not its catalog namespace", () => {
    expect(
      formatModelBaseName("claude-native", "example_catalog.default.claude-sonnet-5-5[1m]"),
    ).toBe("Claude Sonnet 5");
    expect(formatModelBaseName("codex-native", "gpt-5.4")).toBe("GPT 5.4");
    expect(formatModelBaseName("claude-native", "")).toBe("Claude Native");
  });
});
