import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type * as ReactRouterDomModule from "react-router-dom";
import type * as BestOfNModule from "@/lib/bestOfN";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import type { ReactNode } from "react";
import { toast } from "sonner";
import { testAgent } from "@/test/agentFixtures";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import { useKeepBestOfNAttempt } from "@/hooks/useConversations";
import { useGridSessions } from "@/grid/GridSessionsContext";
import { writeDefaultBaseBranch } from "@/lib/baseBranchPreferences";
import { launchBestOfN } from "@/lib/bestOfN";
import { ApiError, fetchFirstUserPrompt, getSessionSlim } from "@/lib/sessionsApi";
import type { Session } from "@/lib/types";
import { BestOfNDialog, KeepAttemptDialog, canStartBestOfN } from "./BestOfNDialog";

const navigateMock = vi.fn();
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal<typeof ReactRouterDomModule>()),
  useNavigate: () => navigateMock,
}));
vi.mock("@/hooks/useAvailableAgents", () => ({ useAvailableAgents: vi.fn() }));
vi.mock("@/hooks/useConversations", () => ({ useKeepBestOfNAttempt: vi.fn() }));
vi.mock("@/grid/GridSessionsContext", () => ({ useGridSessions: vi.fn() }));
vi.mock("@/lib/bestOfN", async (importOriginal) => ({
  ...(await importOriginal<typeof BestOfNModule>()),
  launchBestOfN: vi.fn(),
}));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  fetchFirstUserPrompt: vi.fn(),
  getSessionSlim: vi.fn(),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

const claude = testAgent("ag_claude", "claude-native-ui", {
  display_name: "Claude Code",
  harness: "claude-native",
});
const codex = testAgent("ag_codex", "codex-native-ui", {
  display_name: "Codex",
  harness: "codex-native",
});
const polly = testAgent("ag_polly", "polly", { display_name: "Polly", harness: "claude-sdk" });

const source = {
  id: "conv_source",
  title: "Fix login",
  host_id: "host_1",
  workspace: "/Users/a/proj-worktrees/feature-login",
  agent_id: "ag_codex",
  git_branch: "feature/login",
};
const openGrid = vi.fn();
const deleteRunGrids = vi.fn();
const mutateAsync = vi.fn();

function wrap(children: ReactNode, info: Partial<ServerInfo> = {}) {
  return (
    <QueryClientProvider client={new QueryClient()}>
      <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, ...info }}>
        <MemoryRouter>{children}</MemoryRouter>
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
}

function openSelect(testId: string) {
  const trigger = screen.getByTestId(testId);
  fireEvent.pointerDown(trigger, new MouseEvent("pointerdown", { bubbles: true, button: 0 }));
  fireEvent.click(trigger);
}

beforeEach(() => {
  vi.mocked(useAvailableAgents).mockReturnValue({
    data: [claude, codex, polly],
  } as unknown as ReturnType<typeof useAvailableAgents>);
  vi.mocked(useGridSessions).mockReturnValue({
    grids: [
      { id: "run", layout: { axis: "columns", children: ["conv_a", "conv_b"] } },
      { id: "other", layout: { axis: "columns", children: ["conv_a", "conv_other"] } },
    ],
    enabled: true,
    openGrid,
    deleteRunGrids,
  } as unknown as ReturnType<typeof useGridSessions>);
  vi.mocked(useKeepBestOfNAttempt).mockReturnValue({
    mutateAsync,
  } as unknown as ReturnType<typeof useKeepBestOfNAttempt>);
  vi.mocked(fetchFirstUserPrompt).mockResolvedValue("Fix the login redirect");
  openGrid.mockReturnValue(true);
  mutateAsync.mockResolvedValue([]);
  localStorage.clear();
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("canStartBestOfN", () => {
  const info = {
    ...FALLBACK_SERVER_INFO,
    sibling_sessions: true,
    features: { best_of_n: true },
  } as ServerInfo;
  const row = { archived: false, host_id: "host_1", workspace: "/repo" };

  it("needs the flag, nested agents, ownership and a host workspace", () => {
    expect(canStartBestOfN(info, row, true)).toBe(true);
    expect(canStartBestOfN(info, row, false)).toBe(false);
    expect(canStartBestOfN("loading", row, true)).toBe(false);
    expect(canStartBestOfN({ ...info, features: {} }, row, true)).toBe(false);
    expect(canStartBestOfN({ ...info, sibling_sessions: false }, row, true)).toBe(false);
    expect(canStartBestOfN(info, { ...row, archived: true }, true)).toBe(false);
    expect(canStartBestOfN(info, { ...row, host_id: null }, true)).toBe(false);
    expect(canStartBestOfN(info, { ...row, workspace: null }, true)).toBe(false);
  });
});

describe("BestOfNDialog", () => {
  it("starts the prefilled task on the chosen agents and opens them in a grid", async () => {
    vi.mocked(launchBestOfN).mockResolvedValue({
      groupId: "g",
      sessionIds: ["conv_a", "conv_b", "conv_c"],
      failures: [{ agentName: "Polly", message: "The task wasn't sent: offline" }],
    });
    const onOpenChange = vi.fn();
    render(wrap(<BestOfNDialog conversation={source} open onOpenChange={onOpenChange} />));

    await waitFor(() =>
      expect(screen.getByTestId("best-of-n-prompt")).toHaveValue("Fix the login redirect"),
    );
    // Defaults: the source's agent, then the next harness.
    expect(screen.getByTestId("best-of-n-attempt-0")).toHaveTextContent("Codex");
    expect(screen.getByTestId("best-of-n-attempt-1")).toHaveTextContent("Claude Code");
    expect(screen.getByText("New worktrees of /Users/a/proj")).toBeVisible();
    // A worktree source's branch is the default base, so attempts build on its commits.
    expect(screen.getByTestId("best-of-n-base-branch")).toHaveValue("feature/login");
    expect(screen.getByRole("dialog")).toHaveTextContent("open side by side in a grid");

    fireEvent.click(screen.getByTestId("best-of-n-add-attempt"));
    openSelect("best-of-n-attempt-2");
    fireEvent.click(screen.getByRole("option", { name: "Polly" }));
    fireEvent.change(screen.getByTestId("best-of-n-base-branch"), { target: { value: "main" } });
    fireEvent.click(screen.getByTestId("best-of-n-start"));

    await waitFor(() =>
      expect(openGrid).toHaveBeenCalledWith(["conv_a", "conv_b", "conv_c"], "Best of 3", "g"),
    );
    expect(launchBestOfN).toHaveBeenCalledWith({
      sourceSessionId: "conv_source",
      hostId: "host_1",
      sourceCheckout: "/Users/a/proj-worktrees/feature-login",
      baseBranch: "main",
      prompt: "Fix the login redirect",
      attempts: [{ agent: codex }, { agent: claude }, { agent: polly }],
    });
    expect(toast.error).toHaveBeenCalledWith("Polly: The task wasn't sent: offline");
    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(navigateMock).not.toHaveBeenCalled();
  });

  it("removes extra attempts and keeps at least two", () => {
    render(wrap(<BestOfNDialog conversation={source} open onOpenChange={vi.fn()} />));
    expect(screen.queryByRole("button", { name: /Remove attempt/ })).toBeNull();
    fireEvent.click(screen.getByTestId("best-of-n-add-attempt"));
    fireEvent.click(screen.getByTestId("best-of-n-add-attempt"));
    expect(screen.queryByTestId("best-of-n-add-attempt")).toBeNull();
    expect(screen.getByTestId("best-of-n-start")).toHaveTextContent("Start 4 attempts");
    fireEvent.click(screen.getByRole("button", { name: "Remove attempt 1" }));
    expect(screen.getByTestId("best-of-n-attempt-0")).toHaveTextContent("Claude Code");
    expect(screen.getByTestId("best-of-n-start")).toHaveTextContent("Start 3 attempts");
  });

  it("opens the first attempt when no grid can be saved", async () => {
    writeDefaultBaseBranch("main");
    openGrid.mockReturnValue(false);
    vi.mocked(useGridSessions).mockReturnValue(null);
    vi.mocked(launchBestOfN).mockResolvedValue({
      groupId: "g",
      sessionIds: ["conv_a", "conv_b"],
      failures: [],
    });
    render(
      wrap(
        <BestOfNDialog
          conversation={{ ...source, git_branch: null }}
          open
          onOpenChange={vi.fn()}
        />,
      ),
    );
    expect(screen.getByRole("dialog")).toHaveTextContent("appear under this session");
    // Without a recorded branch, attempts start at the source checkout's commit,
    // never at a ref guessed from the worktree's directory name or the global default.
    expect(screen.getByTestId("best-of-n-base-branch")).toHaveValue("");
    await waitFor(() => expect(screen.getByTestId("best-of-n-start")).toBeEnabled());
    fireEvent.click(screen.getByTestId("best-of-n-start"));
    await waitFor(() => expect(navigateMock).toHaveBeenCalledWith("/c/conv_a"));
    expect(launchBestOfN).toHaveBeenCalledWith(
      expect.objectContaining({
        sourceCheckout: "/Users/a/proj-worktrees/feature-login",
        baseBranch: "",
      }),
    );
  });

  it("stays open with the error when no attempt starts", async () => {
    vi.mocked(launchBestOfN).mockResolvedValue({
      groupId: "g",
      sessionIds: [],
      failures: [{ agentName: "Codex", message: "not a git repository" }],
    });
    const onOpenChange = vi.fn();
    render(wrap(<BestOfNDialog conversation={source} open onOpenChange={onOpenChange} />));
    await waitFor(() => expect(screen.getByTestId("best-of-n-start")).toBeEnabled());
    fireEvent.click(screen.getByTestId("best-of-n-start"));
    expect(await screen.findByRole("alert")).toHaveTextContent("not a git repository");
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(openGrid).not.toHaveBeenCalled();
  });

  it("can't start without a task", async () => {
    vi.mocked(fetchFirstUserPrompt).mockResolvedValue(null);
    render(wrap(<BestOfNDialog conversation={source} open onOpenChange={vi.fn()} />));
    await waitFor(() => expect(fetchFirstUserPrompt).toHaveBeenCalled());
    expect(screen.getByTestId("best-of-n-start")).toBeDisabled();
    fireEvent.change(screen.getByTestId("best-of-n-prompt"), { target: { value: "Do it" } });
    expect(screen.getByTestId("best-of-n-start")).toBeEnabled();
  });
});

describe("KeepAttemptDialog", () => {
  const GROUP = "1a2b3c4d";
  const run = (attempts: string, group = GROUP) => ({
    "omnigent.best_of_n.group": group,
    "omnigent.best_of_n.attempts": attempts,
  });
  const attempt = (id: string, overrides: Partial<Session> = {}) =>
    ({
      id,
      title: `Title ${id}`,
      labels: run("conv_a,conv_b,conv_c"),
      permissionLevel: null,
      archived: false,
      ...overrides,
    }) as Session;

  function renderKeep(info: Partial<ServerInfo> = {}) {
    render(
      wrap(
        <KeepAttemptDialog
          sessionId="conv_a"
          title="Attempt 1 · Codex"
          open
          onOpenChange={vi.fn()}
        />,
        info,
      ),
    );
  }

  it("archives the verified attempts, then drops the run's grid and opens the kept one", async () => {
    vi.mocked(getSessionSlim).mockImplementation(async (id) => attempt(id));
    renderKeep({ archive_worktree_cleanup: true });

    expect(await screen.findByTestId("keep-attempt-others")).toHaveTextContent(
      "Title conv_bTitle conv_c",
    );
    expect(screen.getByTestId("keep-attempt-remove-worktrees")).not.toBeChecked();
    fireEvent.click(screen.getByTestId("keep-attempt-remove-worktrees"));
    fireEvent.click(screen.getByTestId("keep-attempt-confirm"));

    await waitFor(() => expect(navigateMock).toHaveBeenCalledWith("/c/conv_a"));
    expect(mutateAsync).toHaveBeenCalledWith({
      keptId: "conv_a",
      ids: ["conv_b", "conv_c"],
      archived: true,
      deleteWorktrees: true,
      expectedKeptId: null,
    });
    expect(toast.success).toHaveBeenCalledWith(
      "Kept Attempt 1 · Codex. Archived 2 other attempts.",
    );
    expect(deleteRunGrids).toHaveBeenCalledExactlyOnceWith(GROUP);
  });

  it("archives only sessions the server placed in the run", async () => {
    vi.mocked(getSessionSlim).mockImplementation(async (id) => {
      if (id === "conv_a") return attempt(id);
      // Listed by an editor of the kept attempt, but never created as its attempts.
      if (id === "conv_b") return attempt(id, { labels: {} });
      if (id === "conv_c") return attempt(id, { labels: run("conv_a,conv_c", "0f0f0f0f") });
      throw new ApiError("Not found", 404, null);
    });
    renderKeep();
    expect(await screen.findByText("No other attempts of this run can be archived.")).toBeVisible();
    expect(screen.getByTestId("keep-attempt-confirm")).toBeDisabled();
    fireEvent.click(screen.getByTestId("keep-attempt-confirm"));
    expect(mutateAsync).not.toHaveBeenCalled();
  });

  it("won't keep until every listed attempt is checked, then archives them all", async () => {
    let failing = true;
    vi.mocked(getSessionSlim).mockImplementation(async (id) => {
      if (id === "conv_c" && failing) throw new ApiError("Internal Server Error", 500, null);
      return attempt(id);
    });
    renderKeep();

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't check the other attempts.",
    );
    expect(screen.queryByTestId("keep-attempt-others")).toBeNull();
    expect(screen.getByTestId("keep-attempt-confirm")).toBeDisabled();

    failing = false;
    fireEvent.click(screen.getByTestId("keep-attempt-recheck"));
    await waitFor(() =>
      expect(screen.getByTestId("keep-attempt-others")).toHaveTextContent(
        "Title conv_bTitle conv_c",
      ),
    );
    expect(screen.queryByRole("alert")).toBeNull();
    fireEvent.click(screen.getByTestId("keep-attempt-confirm"));
    await waitFor(() => expect(deleteRunGrids).toHaveBeenCalledWith(GROUP));
    expect(mutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({ ids: ["conv_b", "conv_c"] }),
    );
    expect(mutateAsync.mock.invocationCallOrder[0]).toBeLessThan(
      deleteRunGrids.mock.invocationCallOrder[0],
    );
  });

  it("won't keep an attempt that was archived since, e.g. from another tab", async () => {
    vi.mocked(getSessionSlim).mockImplementation(async (id) =>
      attempt(id, { archived: id === "conv_a" }),
    );
    renderKeep();
    expect(
      await screen.findByText("This attempt is archived, so it can't be kept. Unarchive it first."),
    ).toBeVisible();
    expect(screen.queryByTestId("keep-attempt-others")).toBeNull();
    expect(screen.getByTestId("keep-attempt-confirm")).toBeDisabled();

    // A dialog checked before another tab kept a different attempt checks again on confirm.
    cleanup();
    vi.mocked(getSessionSlim).mockImplementation(async (id) => attempt(id));
    renderKeep({ archive_worktree_cleanup: true });
    await screen.findByTestId("keep-attempt-others");
    fireEvent.click(screen.getByTestId("keep-attempt-remove-worktrees"));
    vi.mocked(getSessionSlim).mockImplementation(async (id) =>
      attempt(id, { archived: id === "conv_a" }),
    );
    fireEvent.click(screen.getByTestId("keep-attempt-confirm"));
    expect(
      await screen.findByText("This attempt is archived, so it can't be kept. Unarchive it first."),
    ).toBeVisible();
    expect(screen.getByTestId("keep-attempt-confirm")).toBeDisabled();
    expect(toast.error).not.toHaveBeenCalled();
    expect(mutateAsync).not.toHaveBeenCalled();
    expect(deleteRunGrids).not.toHaveBeenCalled();
    expect(navigateMock).not.toHaveBeenCalled();
  });

  it("asks again when the run changed or can't be rechecked on confirm", async () => {
    vi.mocked(getSessionSlim).mockImplementation(async (id) => attempt(id));
    renderKeep({ archive_worktree_cleanup: true });
    await screen.findByTestId("keep-attempt-others");
    fireEvent.click(screen.getByTestId("keep-attempt-remove-worktrees"));

    vi.mocked(getSessionSlim).mockImplementation(async (id) =>
      attempt(id, { archived: id === "conv_c" }),
    );
    fireEvent.click(screen.getByTestId("keep-attempt-confirm"));
    await waitFor(() =>
      expect(screen.getByTestId("keep-attempt-others")).toHaveTextContent(/^Title conv_b$/),
    );
    expect(screen.getByTestId("keep-attempt-remove-worktrees")).not.toBeChecked();
    expect(toast.error).toHaveBeenCalledWith(
      "The attempts changed since this opened. Check them and confirm again.",
    );
    expect(mutateAsync).not.toHaveBeenCalled();

    vi.mocked(getSessionSlim).mockRejectedValue(new ApiError("Internal Server Error", 500, null));
    fireEvent.click(screen.getByTestId("keep-attempt-confirm"));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Couldn't check the other attempts.",
    );
    expect(screen.getByTestId("keep-attempt-confirm")).toBeDisabled();
    expect(mutateAsync).not.toHaveBeenCalled();

    vi.mocked(getSessionSlim).mockImplementation(async (id) =>
      attempt(id, { archived: id === "conv_c" }),
    );
    fireEvent.click(screen.getByTestId("keep-attempt-recheck"));
    await screen.findByTestId("keep-attempt-others");
    fireEvent.click(screen.getByTestId("keep-attempt-confirm"));
    await waitFor(() => expect(navigateMock).toHaveBeenCalledWith("/c/conv_a"));
    expect(mutateAsync).toHaveBeenCalledExactlyOnceWith({
      keptId: "conv_a",
      ids: ["conv_b"],
      archived: true,
      deleteWorktrees: false,
      expectedKeptId: null,
    });
    expect(toast.success).toHaveBeenCalledWith("Kept Attempt 1 · Codex. Archived 1 other attempt.");
  });

  it("stays on the grid when archiving fails, and finishes a Keep the server accepted", async () => {
    vi.mocked(getSessionSlim).mockImplementation(async (id) => attempt(id));
    mutateAsync.mockRejectedValueOnce(new Error("offline"));
    vi.mocked(useGridSessions).mockReturnValue({
      grids: [{ id: "run", layout: { axis: "columns", children: ["conv_a", "conv_b"] } }],
      openGrid,
      deleteRunGrids,
    } as unknown as ReturnType<typeof useGridSessions>);
    renderKeep();
    await screen.findByTestId("keep-attempt-others");
    fireEvent.click(screen.getByTestId("keep-attempt-confirm"));
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(
        "The other attempts couldn't be archived. Try again.",
      ),
    );
    expect(deleteRunGrids).not.toHaveBeenCalled();
    expect(navigateMock).not.toHaveBeenCalled();
    // Without server worktree cleanup there is nothing to opt into.
    expect(screen.queryByTestId("keep-attempt-remove-worktrees")).toBeNull();
    expect(screen.getByTestId("keep-attempt-confirm")).toBeEnabled();

    // The Keep committed though its response was lost: the retry repeats it,
    // which archives nothing more but hides the attempts again, and finishes.
    vi.mocked(getSessionSlim).mockImplementation(async (id) =>
      attempt(id, {
        archived: id !== "conv_a",
        labels: { ...run("conv_a,conv_b,conv_c"), "omnigent.best_of_n.kept": "conv_a" },
      }),
    );
    fireEvent.click(screen.getByTestId("keep-attempt-confirm"));
    await waitFor(() => expect(navigateMock).toHaveBeenCalledWith("/c/conv_a"));
    expect(mutateAsync).toHaveBeenLastCalledWith({
      keptId: "conv_a",
      ids: ["conv_b", "conv_c"],
      archived: true,
      deleteWorktrees: false,
      expectedKeptId: "conv_a",
    });
    expect(deleteRunGrids).toHaveBeenCalledExactlyOnceWith(GROUP);
    expect(toast.success).toHaveBeenCalledWith("Kept Attempt 1 · Codex.");

    // The read said this Keep was accepted, but another tab replaced the
    // decision before the repeat landed: the server's refusal wins.
    cleanup();
    vi.mocked(toast.success).mockClear();
    navigateMock.mockClear();
    deleteRunGrids.mockClear();
    vi.mocked(getSessionSlim).mockImplementation(async (id) => attempt(id));
    renderKeep();
    await screen.findByTestId("keep-attempt-others");
    // An earlier Keep of this attempt committed though its response was lost.
    vi.mocked(getSessionSlim).mockImplementation(async (id) =>
      attempt(id, {
        archived: id !== "conv_a",
        labels: { ...run("conv_a,conv_b,conv_c"), "omnigent.best_of_n.kept": "conv_a" },
      }),
    );
    mutateAsync.mockImplementationOnce(async () => {
      vi.mocked(getSessionSlim).mockImplementation(async (id) =>
        attempt(id, {
          archived: id !== "conv_b",
          labels: { ...run("conv_a,conv_b,conv_c"), "omnigent.best_of_n.kept": "conv_b" },
        }),
      );
      throw new ApiError("Another Keep already chose attempt 'conv_b'", 409, "conflict");
    });
    fireEvent.click(screen.getByTestId("keep-attempt-confirm"));
    await waitFor(() =>
      expect(toast.error).toHaveBeenLastCalledWith("Another Keep already chose Title conv_b."),
    );
    expect(mutateAsync).toHaveBeenLastCalledWith(
      expect.objectContaining({ ids: ["conv_b", "conv_c"], expectedKeptId: "conv_a" }),
    );
    expect(toast.success).not.toHaveBeenCalled();
    expect(deleteRunGrids).not.toHaveBeenCalled();
    expect(navigateMock).not.toHaveBeenCalled();

    // Any other failure of the repeat leaves the accepted Keep standing.
    cleanup();
    vi.mocked(getSessionSlim).mockImplementation(async (id) => attempt(id));
    renderKeep();
    await screen.findByTestId("keep-attempt-others");
    vi.mocked(getSessionSlim).mockImplementation(async (id) =>
      attempt(id, {
        archived: id !== "conv_a",
        labels: { ...run("conv_a,conv_b,conv_c"), "omnigent.best_of_n.kept": "conv_a" },
      }),
    );
    mutateAsync.mockRejectedValueOnce(new ApiError("Not found", 404, null));
    fireEvent.click(screen.getByTestId("keep-attempt-confirm"));
    await waitFor(() => expect(navigateMock).toHaveBeenCalledWith("/c/conv_a"));
    expect(toast.success).toHaveBeenCalledWith("Kept Attempt 1 · Codex.");
  });

  it("keeps another attempt only against the decision the user saw", async () => {
    const decided = (keptBy: string) => ({
      ...run("conv_a,conv_b,conv_c"),
      "omnigent.best_of_n.kept": keptBy,
    });
    // An earlier Keep chose conv_b; the user unarchived conv_a and keeps it instead.
    vi.mocked(getSessionSlim).mockImplementation(async (id) =>
      attempt(id, { labels: decided("conv_b"), archived: id === "conv_c" }),
    );
    renderKeep({ archive_worktree_cleanup: true });
    expect(
      await screen.findByText(
        /^Another Keep already chose Title conv_b\. Keeping this one instead/,
      ),
    ).toBeVisible();
    expect(screen.getByTestId("keep-attempt-others")).toHaveTextContent(/^Title conv_b$/);
    fireEvent.click(screen.getByTestId("keep-attempt-remove-worktrees"));

    // A third tab keeps conv_c meanwhile, so the server refuses this Keep.
    mutateAsync.mockImplementation(async () => {
      vi.mocked(getSessionSlim).mockImplementation(async (id) =>
        attempt(id, { labels: decided("conv_c"), archived: id !== "conv_c" }),
      );
      throw new ApiError("Another Keep already chose attempt 'conv_c'", 409, "conflict");
    });
    fireEvent.click(screen.getByTestId("keep-attempt-confirm"));
    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith("Another Keep already chose Title conv_c."),
    );
    expect(mutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({ ids: ["conv_b"], expectedKeptId: "conv_b", deleteWorktrees: true }),
    );
    expect(
      await screen.findByText(
        "Another Keep already chose Title conv_c. This attempt is archived, so it can't be kept. Unarchive it first.",
      ),
    ).toBeVisible();
    expect(screen.getByTestId("keep-attempt-confirm")).toBeDisabled();
    expect(deleteRunGrids).not.toHaveBeenCalled();
    expect(navigateMock).not.toHaveBeenCalled();
    expect(toast.success).not.toHaveBeenCalled();

    // A refused Keep whose attempt then vanished says so instead of asking for a recheck.
    cleanup();
    vi.mocked(getSessionSlim).mockImplementation(async (id) => attempt(id));
    renderKeep();
    await screen.findByTestId("keep-attempt-others");
    mutateAsync.mockImplementation(async () => {
      vi.mocked(getSessionSlim).mockRejectedValue(new ApiError("Not found", 404, null));
      throw new ApiError("Attempt 'conv_a' is archived", 409, "conflict");
    });
    fireEvent.click(screen.getByTestId("keep-attempt-confirm"));
    expect(
      await screen.findByText("This session is no longer an attempt you can keep."),
    ).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(toast.error).toHaveBeenLastCalledWith(
      "This session is no longer an attempt you can keep.",
    );
  });
});
