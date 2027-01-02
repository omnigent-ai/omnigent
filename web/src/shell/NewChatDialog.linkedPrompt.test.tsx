// A `?prompt=` link must survive the landing composer being remounted or the
// page reloading right after the link is consumed, as an embedding host can do.
// Unsent text, typed or linked, must survive a reload too.
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type * as SandboxModelOptionsModule from "@/hooks/useSandboxModelOptions";
import type * as HostModule from "@/lib/host";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import type * as DictationInsertModule from "@/hooks/useDictationInsert";

vi.mock("@/hooks/useSandboxModelOptions", async (importOriginal) => ({
  ...(await importOriginal<typeof SandboxModelOptionsModule>()),
  useSandboxModelOptions: vi.fn(() => ({
    data: {
      configured: false,
      status: "unconfigured",
      models: [],
      configuration_revision: null,
      provider_label: null,
      default_model: null,
    },
    isLoading: false,
    error: null,
  })),
}));

let loadedConversations: unknown = undefined;
vi.mock("@/hooks/useSidebarData", async () => ({
  useLoadedConversations: () => ({ data: loadedConversations, isLoading: false }),
  useOptionalLoadedConversations: () => loadedConversations,
  ...(await import("@/test/loadedRowsMock")).loadedRowsSelectorMocks(
    () => loadedConversations as { pages: { data: unknown[] }[] } | undefined,
  ),
}));

vi.mock("@/hooks/useSkills", () => ({
  useSkills: () => ({ skills: [], skillsStatus: "ready", refetch: vi.fn() }),
}));

import type * as UseConversationsModule from "@/hooks/useConversations";
import type * as HostWorktreesModule from "@/hooks/useHostWorktrees";
import type * as AgentLabelsModule from "@/lib/agentLabels";

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import userEvent from "@testing-library/user-event";

import type { Host } from "@/hooks/useHosts";
import { useHosts } from "@/hooks/useHosts";
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import { useOnboardingRunnerHost } from "@/hooks/useOnboardingRunnerHost";
import { authenticatedFetch, getCurrentUserId, resolveIdentity } from "@/lib/identity";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import { TooltipProvider } from "@/components/ui/tooltip";
import { newSessionLocation } from "@/lib/newSessionHandoff";
import { readLastAgentId } from "@/lib/agentPreferences";
import { setPendingInitialPrompt } from "@/store/chatStore";
import { NewChatLandingScreen, resetLandingDraft } from "./NewChatDialog";

let searchParams = new URLSearchParams();
const replaceSearchParamsMock = vi.fn();
vi.mock("@/lib/routing", () => ({
  useLocation: () => ({ hash: "", state: null }),
  useReplaceSearchParams: () => replaceSearchParamsMock,
  useNavigate: () => vi.fn(),
  useSearchParams: () => [searchParams, vi.fn()],
}));

let serverIdentity: string | null = "workspace:1";
vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof HostModule>()),
  getOmnigentServerIdentity: () => serverIdentity,
}));

// Dictation writes the composer text without the textarea's onChange.
let dictationSetMessage: ((text: string) => void) | null = null;
vi.mock("@/hooks/useDictationInsert", async (importOriginal) => {
  const actual = await importOriginal<typeof DictationInsertModule>();
  return {
    ...actual,
    useDictationInsert: (...args: Parameters<typeof actual.useDictationInsert>) => {
      dictationSetMessage = (text) => void args[1](text, { from: 0, to: 0, insert: text }, true);
      return actual.useDictationInsert(...args);
    },
  };
});

vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  getSessionSlim: vi.fn(async (id: string) => ({ id, hostId: "host_1", workspace: "" })),
}));

vi.mock("@/store/chatStore", () => ({
  setPendingInitialPrompt: vi.fn(),
  beginLocalConversation: vi.fn(() => null),
}));
vi.mock("@/lib/identity", () => ({
  authenticatedFetch: vi.fn(),
  getCurrentUserId: vi.fn(() => null),
  resolveIdentity: vi.fn(async () => null),
}));
vi.mock("@/hooks/useHosts", () => ({
  useHostFileMentions: () => null,
  useHosts: vi.fn(),
  useHostModelOptions: vi.fn(() => ({ data: [] })),
  useInstallHarness: vi.fn(() => ({ mutate: vi.fn(), isPending: false })),
  useInstallingHarnesses: vi.fn(() => new Set<string>()),
}));
vi.mock("@/hooks/useAvailableAgents", () => ({ useAvailableAgents: vi.fn() }));
vi.mock("@/hooks/useHostFilesystem", () => ({
  useHostFilesystem: () => ({ data: undefined }),
  useCreateHostDirectory: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("@/hooks/useHostWorktrees", async (importOriginal) => ({
  ...(await importOriginal<typeof HostWorktreesModule>()),
  useHostWorktrees: () => ({ data: [], isError: false }),
  hostWorktreesQueryOptions: (hostId: string, repoPath: string) => ({
    queryKey: ["host-worktrees", hostId, repoPath],
    queryFn: async () => [],
  }),
}));
vi.mock("@/hooks/useDirectorySessions", () => ({ useDirectorySessions: () => ({ data: [] }) }));
vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useRunnerHealthRegistration: () => new Map<string, boolean>(),
}));
vi.mock("@/hooks/useConversations", async (importOriginal) => ({
  ...(await importOriginal<typeof UseConversationsModule>()),
  useProjects: () => ({ data: [], isLoading: false }),
  useProjectConfig: () => ({ data: undefined, isLoading: false }),
}));
vi.mock("@/lib/agentLabels", async (importOriginal) => ({
  ...(await importOriginal<typeof AgentLabelsModule>()),
  // The harness-capability read is not under test here; keep it from fetching /v1/harnesses.
  useWorkspaceTrustPreAnsweredHarnesses: () => new Set<string>(),
  useBrainHarnessLabels: () => ({}),
  useHarnessSetupSteps: () => ({}),
}));
vi.mock("@/hooks/useOnboardingRunnerHost", () => ({ useOnboardingRunnerHost: vi.fn() }));

function Landing({ visit }: { visit: number }) {
  return <NewChatLandingScreen key={visit} />;
}

const serverInfo: Partial<ServerInfo> = {
  accounts_enabled: false,
  single_user: false,
  login_url: null,
  needs_setup: false,
  databricks_features: false,
  managed_sandboxes_enabled: false,
  sandbox_provider: null,
  enabled_connections: [],
  sharing_mode: "on",
  public_sharing_enabled: true,
  server_version: null,
  smart_routing_enabled: false,
  smart_routing_sources: { external: false, oss: false },
  features: {},
  harness_install_enabled: false,
  installable_harnesses: [],
  dictation_available: false,
  sibling_sessions: true,
};

function renderLanding() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<Landing visit={1} />, {
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={serverInfo as ServerInfo}>
          <TooltipProvider>{children}</TooltipProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>
    ),
  });
}

const composer = () => screen.getByTestId("new-chat-landing-input");

/** A fresh document: the module-scoped draft is gone, sessionStorage is not. */
function reloadPage() {
  cleanup();
  resetLandingDraft();
  return renderLanding();
}

/** Leave the viewer unknown until the returned function resolves identity. */
function delayIdentity(): (user: string) => void {
  let resolveViewer: (user: string) => void = () => {};
  vi.mocked(getCurrentUserId).mockReturnValue(null);
  vi.mocked(resolveIdentity).mockReturnValue(
    new Promise((resolve) => {
      resolveViewer = resolve;
    }),
  );
  return resolveViewer;
}

beforeEach(() => {
  serverInfo.factory_available = false;
  serverInfo.features = {};
  vi.mocked(useHosts).mockReturnValue({
    data: [{ host_id: "host_1", name: "box", owner: "me", status: "online" } as Host],
  } as ReturnType<typeof useHosts>);
  vi.mocked(useAvailableAgents).mockReturnValue({
    data: [
      {
        id: "ag_hello",
        name: "hello_world",
        display_name: "Hello World",
        description: null,
        harness: null,
        skills: [],
      } as AvailableAgent,
    ],
  } as ReturnType<typeof useAvailableAgents>);
  vi.mocked(useOnboardingRunnerHost).mockReturnValue({ pending: false, hostId: null });
  resetLandingDraft();
  window.localStorage.clear();
  window.sessionStorage.clear();
  serverIdentity = "workspace:1";
  vi.mocked(getCurrentUserId).mockReturnValue("alice");
  vi.mocked(resolveIdentity).mockReset();
  vi.mocked(authenticatedFetch).mockReset();
  vi.mocked(setPendingInitialPrompt).mockReset();
  loadedConversations = undefined;
  searchParams = new URLSearchParams("o=123&prompt=hello_world");
  replaceSearchParamsMock.mockImplementation((next: URLSearchParams) => {
    searchParams = new URLSearchParams(next);
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

/** Make a create possible: a claude-sdk agent on an online host with a recent workspace. */
function allowSessionStart(response: { ok: boolean; body: unknown }) {
  window.localStorage.setItem(
    "omnigent:recent-workspaces",
    JSON.stringify({ host_1: ["/work/repo"] }),
  );
  vi.mocked(useAvailableAgents).mockReturnValue({
    data: [
      {
        id: "ag_hello",
        name: "hello_world",
        display_name: "Hello World",
        description: null,
        harness: "claude-sdk",
        skills: [],
      } as AvailableAgent,
    ],
  } as ReturnType<typeof useAvailableAgents>);
  vi.mocked(authenticatedFetch).mockResolvedValue({
    ok: response.ok,
    status: response.ok ? 200 : 500,
    json: async () => response.body,
  } as unknown as Response);
}

/** Hold the session-create POST open and return a function that completes it. */
function deferCreate(): (response: Response) => void {
  let finish: (response: Response) => void = () => {};
  vi.mocked(authenticatedFetch).mockImplementation((url, init) =>
    url === "/v1/sessions" && init?.method === "POST"
      ? new Promise<Response>((resolve) => {
          finish = resolve;
        })
      : Promise.resolve({ ok: true, json: async () => ({}) } as unknown as Response),
  );
  return (response) => finish(response);
}

async function submitWhenReady() {
  await waitFor(() => expect(screen.getByTestId("new-chat-landing-submit")).not.toBeDisabled());
  fireEvent.click(screen.getByTestId("new-chat-landing-submit"));
  await waitFor(() =>
    expect(
      vi
        .mocked(authenticatedFetch)
        .mock.calls.some(([url, init]) => url === "/v1/sessions" && init?.method === "POST"),
    ).toBe(true),
  );
}

function showFactoryIdeas(): void {
  serverInfo.factory_available = true;
  serverInfo.features = { factory: true, factory_home_ideas: true };
}

describe("embedded prompt link", () => {
  // The cards load on demand; a slow first load must not use up a test's wait.
  beforeAll(() => import("./newSessionHome/FactoryHomeIdeas"));

  // Choosing an idea must not let a host remount restore an older linked prompt.
  it.each([true, false])(
    "replaces the draft and survives a host remount (linked prompt: %s)",
    async (linked) => {
      if (!linked) searchParams = new URLSearchParams();
      showFactoryIdeas();
      const { rerender } = renderLanding();
      fireEvent.change(composer(), { target: { value: "My existing draft" } });
      fireEvent.click(await screen.findByRole("button", { name: /^Codebase migration/ }));
      expect(composer()).toHaveValue(
        "Build a factory that migrates a codebase from an old framework, API, or build target to a new one. Have an orchestrator build a dependency graph and spawn parallel workers in isolated worktrees once upstream targets are green. Run the build and test suite with bounded retries, then open small reviewable PRs for human merge. Ask me for the repo, source and target patterns, and validation commands.",
      );
      fireEvent.click(screen.getByRole("button", { name: /^Feature development/ }));
      const draft = (composer() as HTMLTextAreaElement).value;
      expect(draft).toBe(
        "Build a factory where a team of agents builds features. Have a Lead turn each feature request or spec into small tickets, engineer agents build them in parallel on their own branches with tests, and reviewer agents check every PR against its ticket before the owner approves and merges it. Track the work on the project board, where our team can follow along and add requests, and save decisions and conventions to project memory so each new feature goes faster. Ask me for the repo and the first feature to build.",
      );
      expect(composer()).toHaveFocus();
      rerender(<Landing visit={2} />);
      expect(composer()).toHaveValue(draft);
      const editedDraft = `${draft}\n\nFocus on the authentication flow.`;
      fireEvent.change(composer(), { target: { value: editedDraft } });
      rerender(<Landing visit={3} />);
      expect(composer()).toHaveValue(editedDraft);
    },
  );

  it("hides the Factory starter cards while factory_home_ideas is off", () => {
    serverInfo.factory_available = true;
    serverInfo.features = { factory: true };
    renderLanding();
    expect(screen.queryByRole("heading", { name: "Build your Agent Factory" })).toBeNull();
    expect(screen.queryByRole("tablist", { name: "Project idea categories" })).toBeNull();
    fireEvent.change(composer(), { target: { value: "My own project idea" } });
    expect(composer()).toHaveValue("My own project idea");
    expect(screen.getByTestId("new-chat-landing-submit")).toBeVisible();
  });

  it("keeps the composer usable when Factory is unavailable", () => {
    renderLanding();
    expect(screen.queryByRole("heading", { name: "Build your Agent Factory" })).toBeNull();
    expect(screen.queryByRole("tablist", { name: "Project idea categories" })).toBeNull();
    fireEvent.change(composer(), { target: { value: "My own project idea" } });
    expect(composer()).toHaveValue("My own project idea");
    expect(screen.getByTestId("new-chat-landing-submit")).toBeVisible();
  });

  it("keeps hidden category panels out of keyboard navigation and switches tabs with arrows", async () => {
    showFactoryIdeas();
    renderLanding();
    const user = userEvent.setup();
    const buildTab = await screen.findByRole("tab", { name: "Build & Migrate" });
    expect(buildTab).toHaveAttribute("aria-selected", "true");
    const panels = screen.getAllByRole("tabpanel", { hidden: true });
    expect(panels).toHaveLength(3);
    for (const panel of panels) {
      expect(within(panel).getAllByRole("button", { hidden: true })).toHaveLength(5);
    }
    for (const panel of panels.filter(
      (candidate) => candidate.getAttribute("data-state") === "inactive",
    )) {
      expect(panel).toHaveAttribute("aria-hidden", "true");
      expect(panel).toHaveAttribute("inert");
      expect(panel).toHaveAttribute("tabindex", "-1");
      for (const card of within(panel).getAllByRole("button", { hidden: true })) {
        expect(card).toHaveAttribute("tabindex", "-1");
      }
    }
    buildTab.focus();
    await user.keyboard("{ArrowRight}");
    expect(screen.getByRole("tab", { name: "Reliability & Ops" })).toHaveFocus();
    expect(screen.getByRole("tab", { name: "Reliability & Ops" })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    expect(screen.getByRole("tabpanel")).not.toHaveAttribute("inert");
    await user.tab();
    await user.tab();
    expect(screen.getByRole("button", { name: /^On-call alert investigator/ })).toHaveFocus();
  });

  it("keeps the prompt when the host remounts the composer in the same commit", () => {
    const { rerender } = renderLanding();
    expect(composer()).toHaveValue("hello_world");
    expect(replaceSearchParamsMock).toHaveBeenLastCalledWith(new URLSearchParams("o=123"));
    // The new instance renders before the old one's unmount cleanup parks the draft.
    rerender(<Landing visit={2} />);
    expect(composer()).toHaveValue("hello_world");
  });

  it("keeps the prompt when the page reloads after the URL was cleaned", () => {
    renderLanding();
    expect(searchParams.has("prompt")).toBe(false);
    reloadPage();
    expect(composer()).toHaveValue("hello_world");
  });

  it.each([59_999, 60_000])(
    "keeps the unsent prompt across a reload when the kept copy is %i ms old",
    (elapsed) => {
      const now = Date.now();
      vi.spyOn(Date, "now").mockReturnValue(now);
      renderLanding();
      vi.spyOn(Date, "now").mockReturnValue(now + elapsed);
      reloadPage();
      expect(composer()).toHaveValue("hello_world");
    },
  );

  it("keeps the prompt over an older parked draft when the composer remounts", () => {
    searchParams = new URLSearchParams("o=123");
    const earlier = renderLanding();
    fireEvent.change(composer(), { target: { value: "Older draft" } });
    earlier.unmount();
    searchParams = new URLSearchParams("o=123&prompt=hello_world");
    const { rerender } = renderLanding();
    expect(composer()).toHaveValue("hello_world");
    rerender(<Landing visit={2} />);
    expect(composer()).toHaveValue("hello_world");
  });

  it("does not restore a prompt kept for another workspace", () => {
    renderLanding();
    serverIdentity = "workspace:2";
    reloadPage();
    expect(composer()).toHaveValue("");
  });

  it.each([
    ["alice", "bob", ""],
    ["alice", "alice", "hello_world"],
    // Identity resolves after first render, so an unknown viewer on either side
    // is not tied to the prompt.
    [null, "bob", "hello_world"],
    ["alice", null, "hello_world"],
  ])("restores a prompt kept for viewer %s when %s reads it", (keptBy, readBy, expected) => {
    vi.mocked(getCurrentUserId).mockReturnValue(keptBy);
    renderLanding();
    vi.mocked(getCurrentUserId).mockReturnValue(readBy);
    reloadPage();
    expect(composer()).toHaveValue(expected);
  });

  it("keeps nothing across a reload without a server identity", () => {
    serverIdentity = null;
    const { rerender } = renderLanding();
    rerender(<Landing visit={2} />);
    expect(composer()).toHaveValue("hello_world");
    reloadPage();
    expect(composer()).toHaveValue("");
    expect(window.sessionStorage.length).toBe(0);
  });

  const allStores = ["stored", "no server identity", "failed write"] as const;
  it.each([
    ["clearing the composer", [""], allStores],
    ["editing the composer", ["Edited"], allStores],
    ["editing then clearing", ["Edited", ""], ["stored"] as const],
    ["editing repeatedly", ["Edited", "Edited again"], ["stored"] as const],
  ])("keeps the parked snapshot in step after %s", (_case, edits, stores) => {
    for (const store of stores) {
      cleanup();
      resetLandingDraft();
      window.sessionStorage.clear();
      serverIdentity = store === "no server identity" ? null : "workspace:1";
      searchParams = new URLSearchParams("o=123&prompt=hello_world");
      const quota =
        store === "failed write"
          ? vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
              throw new DOMException("full", "QuotaExceededError");
            })
          : null;
      const { rerender } = renderLanding();
      quota?.mockRestore();
      for (const text of edits) fireEvent.change(composer(), { target: { value: text } });
      rerender(<Landing visit={2} />);
      expect(composer()).toHaveValue(edits.at(-1));
      reloadPage();
      expect(composer()).toHaveValue(store === "no server identity" ? "" : edits.at(-1));
    }
  });

  it.each([
    ["after the stored record expires", undefined],
    ["after an edit", "Edited"],
  ])("keeps a reload-restored prompt across a same-commit remount %s", (_case, edit) => {
    const now = Date.now();
    vi.spyOn(Date, "now").mockReturnValue(now);
    renderLanding();
    const { rerender } = reloadPage();
    expect(composer()).toHaveValue("hello_world");
    if (edit === undefined) vi.spyOn(Date, "now").mockReturnValue(now + 61_000);
    else fireEvent.change(composer(), { target: { value: edit } });
    rerender(<Landing visit={2} />);
    expect(composer()).toHaveValue(edit ?? "hello_world");
  });

  it("keeps dictated text over the kept prompt across a reload", () => {
    renderLanding();
    act(() => dictationSetMessage?.("hello_world and more"));
    expect(composer()).toHaveValue("hello_world and more");
    reloadPage();
    expect(composer()).toHaveValue("hello_world and more");
  });

  it("keeps the prompt when a blocked submit starts no session", () => {
    renderLanding();
    fireEvent.keyDown(composer(), { key: "Enter" });
    expect(composer()).toHaveValue("hello_world");
    expect(authenticatedFetch).not.toHaveBeenCalledWith("/v1/sessions", expect.anything());
    reloadPage();
    expect(composer()).toHaveValue("hello_world");
  });

  it("drops the kept prompt once a session is created", async () => {
    allowSessionStart({ ok: true, body: { id: "conv_new" } });
    renderLanding();
    await submitWhenReady();
    await waitFor(() => expect(window.sessionStorage.length).toBe(0));
    reloadPage();
    expect(composer()).toHaveValue("");
  });

  it("keeps the prompt when the create fails", async () => {
    allowSessionStart({ ok: false, body: { error: { message: "Create failed" } } });
    renderLanding();
    await submitWhenReady();
    expect(await screen.findByText(/Create failed/)).toBeVisible();
    expect(composer()).toHaveValue("hello_world");
    reloadPage();
    expect(composer()).toHaveValue("hello_world");
  });

  it.each([
    ["a remounted composer", true],
    ["the same composer", false],
  ])("does not let an older create forget a newer prompt in %s", async (_case, remount) => {
    allowSessionStart({ ok: true, body: { id: "conv_a" } });
    const finishCreate = deferCreate();
    const { rerender } = renderLanding();
    await submitWhenReady();
    searchParams = new URLSearchParams("o=123&prompt=Second+request");
    if (remount) {
      cleanup();
      renderLanding();
    } else {
      rerender(<Landing visit={1} />);
    }
    expect(composer()).toHaveValue("Second request");
    await act(async () => {
      finishCreate({ ok: true, json: async () => ({ id: "conv_a" }) } as unknown as Response);
    });
    reloadPage();
    expect(composer()).toHaveValue("Second request");
  });

  it("does not restore a submitted prompt into a same-commit remount while creating", async () => {
    allowSessionStart({ ok: true, body: { id: "conv_a" } });
    const finishCreate = deferCreate();
    const { rerender } = renderLanding();
    await submitWhenReady();
    rerender(<Landing visit={2} />);
    expect(composer()).toHaveValue("");
    await act(async () => {
      finishCreate({ ok: true, json: async () => ({ id: "conv_a" }) } as unknown as Response);
    });
    expect(composer()).toHaveValue("");
  });

  it("sends the link's text literally after a mounted link and a remount", async () => {
    allowSessionStart({ ok: true, body: { id: "conv_new" } });
    loadedConversations = {
      pages: [{ data: [{ id: "s_parked", object: "conversation", title: "Plan", labels: {} }] }],
    };
    searchParams = new URLSearchParams("o=123");
    const { rerender } = renderLanding();
    fireEvent.change(composer(), { target: { value: "Read @pla", selectionStart: 9 } });
    fireEvent.click(screen.getByTitle("Tag session Plan"));
    expect(screen.getByTestId("composer-mention-token").textContent).toBe("@Plan");
    searchParams = new URLSearchParams("o=123&prompt=Ask+%40Plan");
    rerender(<Landing visit={1} />);
    expect(composer()).toHaveValue("Ask @Plan");
    rerender(<Landing visit={2} />);
    expect(composer()).toHaveValue("Ask @Plan");
    await submitWhenReady();
    await waitFor(() => expect(setPendingInitialPrompt).toHaveBeenCalled());
    expect((vi.mocked(setPendingInitialPrompt).mock.calls[0]![1] as { text: string }).text).toBe(
      "Ask @Plan",
    );
  });

  it("keeps text edited after a remount over the kept prompt across a reload", () => {
    const { rerender } = renderLanding();
    rerender(<Landing visit={2} />);
    expect(composer()).toHaveValue("hello_world");
    fireEvent.change(composer(), { target: { value: "Edited after remount" } });
    reloadPage();
    expect(composer()).toHaveValue("Edited after remount");
  });

  it.each([
    ["a nested-agent composer", "o=123&prompt=hello_world", "sibling=source"],
    ["the standalone composer", "sibling=source&prompt=hello_world", "o=123"],
  ])("does not show the prompt in %s", async (_target, linked, next) => {
    searchParams = new URLSearchParams(linked);
    renderLanding();
    expect(await screen.findByTestId("new-chat-landing-input")).toHaveValue("hello_world");
    cleanup();
    searchParams = new URLSearchParams(next);
    renderLanding();
    expect(await screen.findByTestId("new-chat-landing-input")).toHaveValue("");
  });

  it.each([
    ["another viewer", "bob", false, ""],
    ["another viewer after a remount", "bob", true, ""],
    ["the same viewer", "alice", false, "hello_world"],
  ])(
    "checks a prompt restored before identity resolves against %s",
    async (_case, viewer, remount, expected) => {
      renderLanding();
      const resolveViewer = delayIdentity();
      reloadPage();
      expect(composer()).toHaveValue("hello_world");
      if (remount) cleanup();
      await act(async () => resolveViewer(viewer));
      vi.mocked(getCurrentUserId).mockReturnValue(viewer);
      if (remount) renderLanding();
      expect(composer()).toHaveValue(expected);
      reloadPage();
      expect(composer()).toHaveValue(expected);
    },
  );

  it("forgets the kept prompt when a handoff replaces the draft", () => {
    renderLanding();
    cleanup();
    searchParams = new URLSearchParams(newSessionLocation("Handed off", []).split("?")[1]);
    renderLanding();
    expect(composer()).toHaveValue("Handed off");
    reloadPage();
    expect(composer()).toHaveValue("Handed off");
  });

  it("forgets an older kept prompt when storing its replacement fails", () => {
    renderLanding();
    cleanup();
    searchParams = new URLSearchParams("o=123&prompt=Second+request");
    const quota = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new DOMException("full", "QuotaExceededError");
    });
    renderLanding();
    expect(composer()).toHaveValue("Second request");
    quota.mockRestore();
    fireEvent.change(composer(), { target: { value: "" } });
    reloadPage();
    expect(composer()).toHaveValue("");
  });
});

describe("typed draft", () => {
  beforeEach(() => {
    searchParams = new URLSearchParams("o=123");
  });

  it("keeps the text and its tags across a reload", async () => {
    allowSessionStart({ ok: true, body: { id: "conv_new" } });
    loadedConversations = {
      pages: [{ data: [{ id: "s_parked", object: "conversation", title: "Plan", labels: {} }] }],
    };
    renderLanding();
    fireEvent.change(composer(), { target: { value: "Read @pla", selectionStart: 9 } });
    fireEvent.click(screen.getByTitle("Tag session Plan"));
    const typed = (composer() as HTMLTextAreaElement).value;
    reloadPage();
    expect(composer()).toHaveValue(typed);
    expect(screen.getByTestId("composer-mention-token").textContent).toBe("@Plan");
    await submitWhenReady();
    await waitFor(() => expect(setPendingInitialPrompt).toHaveBeenCalled());
    expect((vi.mocked(setPendingInitialPrompt).mock.calls[0]![1] as { text: string }).text).toMatch(
      /^Read \[Session: "Plan" id=s_parked subagent=no\]/,
    );
    reloadPage();
    expect(composer()).toHaveValue("");
  });

  it.each([
    ["another workspace", () => (serverIdentity = "workspace:2")],
    ["another viewer", () => vi.mocked(getCurrentUserId).mockReturnValue("bob")],
  ])("does not restore it for %s", (_case, switchAccount) => {
    renderLanding();
    fireEvent.change(composer(), { target: { value: "Typed draft" } });
    switchAccount();
    reloadPage();
    expect(composer()).toHaveValue("");
  });

  it("keeps the text across a reload after a failed create", async () => {
    allowSessionStart({ ok: false, body: { error: { message: "Create failed" } } });
    renderLanding();
    fireEvent.change(composer(), { target: { value: "Typed draft" } });
    await submitWhenReady();
    expect(await screen.findByText(/Create failed/)).toBeVisible();
    reloadPage();
    expect(composer()).toHaveValue("Typed draft");
  });

  it.each([
    ["another viewer", "bob", false],
    ["the same viewer", "alice", true],
  ])("waits for a delayed identity to restore it for %s", async (_case, viewer, restores) => {
    loadedConversations = {
      pages: [{ data: [{ id: "s_parked", object: "conversation", title: "Plan", labels: {} }] }],
    };
    renderLanding();
    fireEvent.change(composer(), { target: { value: "Read @pla", selectionStart: 9 } });
    fireEvent.click(screen.getByTitle("Tag session Plan"));
    const typed = (composer() as HTMLTextAreaElement).value;
    const resolveViewer = delayIdentity();
    reloadPage();
    expect(composer()).toHaveValue("");
    await act(async () => resolveViewer(viewer));
    expect(composer()).toHaveValue(restores ? typed : "");
    expect(screen.queryAllByTestId("composer-mention-token")).toHaveLength(restores ? 1 : 0);
    vi.mocked(getCurrentUserId).mockReturnValue("alice");
    reloadPage();
    expect(composer()).toHaveValue(typed);
  });

  it("forgets a stored draft sent before identity resolves", async () => {
    allowSessionStart({ ok: true, body: { id: "conv_new" } });
    renderLanding();
    fireEvent.change(composer(), { target: { value: "Request A" } });
    const resolveViewer = delayIdentity();
    reloadPage();
    fireEvent.change(composer(), { target: { value: "Request B" } });
    await submitWhenReady();
    await act(async () => resolveViewer("alice"));
    vi.mocked(getCurrentUserId).mockReturnValue("alice");
    reloadPage();
    expect(composer()).toHaveValue("");
  });

  it("keeps a newer composer's text across a reload when an earlier create fails", async () => {
    allowSessionStart({ ok: false, body: {} });
    const finishCreate = deferCreate();
    renderLanding();
    fireEvent.change(composer(), { target: { value: "Request A" } });
    await submitWhenReady();
    cleanup();
    renderLanding();
    fireEvent.change(composer(), { target: { value: "Request B" } });
    await act(async () => {
      finishCreate({
        ok: false,
        status: 500,
        json: async () => ({ error: { message: "Create failed" } }),
      } as unknown as Response);
    });
    reloadPage();
    expect(composer()).toHaveValue("Request B");
  });
});

// An extension's `navigation.openNewSession` lands here with an agent, harness and sandbox provider.
describe("linked agent, harness and sandbox provider", () => {
  beforeEach(() => {
    serverInfo.managed_sandboxes_enabled = true;
    serverInfo.sandbox_provider = "modal";
    serverInfo.sandbox_providers = ["modal", "daytona"];
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: ["hello_world", "triager"].map(
        (name) =>
          ({
            id: `ag_${name}`,
            name,
            display_name: name === "triager" ? "Triager" : "Hello World",
            description: null,
            harness: null,
            skills: [],
          }) as AvailableAgent,
      ),
    } as ReturnType<typeof useAvailableAgents>);
  });

  afterEach(() => {
    serverInfo.managed_sandboxes_enabled = false;
    serverInfo.sandbox_provider = null;
    delete serverInfo.sandbox_providers;
  });

  it("prefills the draft, agent and sandbox without submitting or remembering them", async () => {
    searchParams = new URLSearchParams({
      o: "123",
      prompt: "Triage bug 7\nSteps attached",
      agent: "triager",
      harness: "claude-sdk",
      sandbox_provider: "daytona",
    });
    replaceSearchParamsMock.mockClear();
    renderLanding();

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Triager/),
    );
    expect(screen.getByTestId("new-chat-landing-host-chip")).toHaveAccessibleName(
      expect.stringContaining("Daytona Sandbox"),
    );
    expect(composer()).toHaveValue("Triage bug 7\nSteps attached");
    expect(replaceSearchParamsMock).toHaveBeenCalledTimes(1);
    expect(searchParams.toString()).toBe("o=123");
    expect(readLastAgentId()).toBeNull();
    expect(setPendingInitialPrompt).not.toHaveBeenCalled();
    expect(authenticatedFetch).not.toHaveBeenCalled();
  });

  it("waits for the merged list to apply a linked agent found only in recent sessions", async () => {
    const helloWorld = vi.mocked(useAvailableAgents)().data![0];
    const reviewer = {
      ...helloWorld,
      id: "ag_reviewer",
      name: "reviewer",
      display_name: "Reviewer",
    } as AvailableAgent;
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [helloWorld],
      isPlaceholderData: true,
      pinnedAgentsResolved: true,
    } as unknown as ReturnType<typeof useAvailableAgents>);
    searchParams = new URLSearchParams({ prompt: "Review it", agent: "reviewer" });
    const { rerender } = renderLanding();

    await waitFor(() => expect(composer()).toHaveValue("Review it"));
    expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Hello World/);

    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [helloWorld, reviewer],
      isPlaceholderData: false,
      pinnedAgentsResolved: true,
    } as unknown as ReturnType<typeof useAvailableAgents>);
    rerender(<Landing visit={1} />);

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Reviewer/),
    );
    expect(searchParams.toString()).toBe("");
  });

  it("discards a pending linked pick when the user switches projects before agents load", async () => {
    const helloWorld = vi.mocked(useAvailableAgents)().data![0];
    const reviewer = {
      ...helloWorld,
      id: "ag_reviewer",
      name: "reviewer",
      display_name: "Reviewer",
    } as AvailableAgent;
    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [helloWorld],
      isPlaceholderData: true,
      pinnedAgentsResolved: true,
    } as unknown as ReturnType<typeof useAvailableAgents>);
    searchParams = new URLSearchParams({ project: "Alpha", agent: "reviewer" });
    const { rerender } = renderLanding();

    await waitFor(() => expect(searchParams.toString()).toBe("project=Alpha"));
    searchParams = new URLSearchParams({ project: "Beta" });
    rerender(<Landing visit={1} />);

    vi.mocked(useAvailableAgents).mockReturnValue({
      data: [helloWorld, reviewer],
      isPlaceholderData: false,
      pinnedAgentsResolved: true,
    } as unknown as ReturnType<typeof useAvailableAgents>);
    rerender(<Landing visit={1} />);

    await waitFor(() =>
      expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(
        /Hello World/,
      ),
    );
  });

  it("keeps the defaults for an agent or provider the server does not offer", async () => {
    searchParams = new URLSearchParams({
      agent: "missing",
      harness: "missing",
      sandbox_provider: "unknown",
    });
    renderLanding();

    await waitFor(() => expect(searchParams.toString()).toBe(""));
    expect(screen.getByTestId("new-chat-landing-agent-select")).toHaveAccessibleName(/Hello World/);
    expect(screen.getByTestId("new-chat-landing-host-chip")).toHaveAccessibleName(
      expect.stringContaining("Modal Sandbox"),
    );
  });
});
