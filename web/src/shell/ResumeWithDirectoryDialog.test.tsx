import type { ReactNode } from "react";
import type * as WorkspacePickerModule from "./WorkspacePicker";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, fireEvent, waitFor, cleanup } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

import { ResumeWithDirectoryDialog } from "./ResumeWithDirectoryDialog";
import { useHosts } from "@/hooks/useHosts";
import { useHostFilesystem } from "@/hooks/useHostFilesystem";
import { useDirectorySessions } from "@/hooks/useDirectorySessions";
import { useRunnerHealthRegistration } from "@/hooks/RunnerHealthProvider";
import {
  ApiError,
  getSessionSlim,
  launchManagedHost,
  launchRunner,
  updateSession,
} from "@/lib/sessionsApi";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import { setOmnigentHostConfig } from "@/lib/host";
import { useChatStore } from "@/store/chatStore";
import type { Session } from "@/lib/types";
import type * as SessionsApiModule from "@/lib/sessionsApi";
import type * as SandboxProfilesModule from "@/lib/sandboxProfilesApi";
import { fetchSandboxProfiles } from "@/lib/sandboxProfilesApi";

// Heavy children are exercised by their own tests; stub them so this
// test focuses on the dialog's prefill + bind + fallback logic.
vi.mock("./WorkspacePathField", () => ({
  WorkspacePathField: ({
    value,
    onChange,
    onCommit,
  }: {
    value: string;
    onChange: (v: string) => void;
    onCommit?: (v: string) => void;
  }) => (
    <input
      data-testid="mock-workspace-input"
      value={value}
      onChange={(e) => onChange(e.target.value)}
      // Enter commits the typed path (opens the tree browser at it), the
      // real field's onCommit contract.
      onKeyDown={(e) => {
        if (e.key === "Enter") onCommit?.((e.target as HTMLInputElement).value);
      }}
    />
  ),
}));
// Keep the real navigability helpers but stub the picker itself — its
// filesystem fetch isn't under test. Its "Select" button commits an absolute
// path (onSelect), the only way browsing feeds the form now that typed
// ~-paths resolve directly.
vi.mock("./WorkspacePicker", async (importActual) => ({
  ...(await importActual<typeof WorkspacePickerModule>()),
  WorkspacePicker: ({ onSelect }: { onSelect: (p: string) => void }) => (
    <div data-testid="mock-workspace-picker">
      <button
        type="button"
        data-testid="mock-pick-workspace"
        onClick={() => onSelect("/Users/alice/git/omnigent")}
      >
        pick
      </button>
    </div>
  ),
}));
vi.mock("@/hooks/useHosts", () => ({ useHosts: vi.fn() }));
vi.mock("@/lib/sandboxProfilesApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SandboxProfilesModule>()),
  fetchSandboxProfiles: vi.fn(),
}));
vi.mock("@/hooks/useHostFilesystem", () => ({ useHostFilesystem: vi.fn() }));
vi.mock("@/hooks/useDirectorySessions", () => ({ useDirectorySessions: vi.fn() }));
vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useRunnerHealthRegistration: vi.fn(),
}));
vi.mock("@/hooks/useRecentWorkspaces", () => ({
  useRecentWorkspaces: () => ({ recent: [], addRecent: vi.fn() }),
}));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApiModule>()),
  getSessionSlim: vi.fn(),
  launchManagedHost: vi.fn(),
  launchRunner: vi.fn(),
  updateSession: vi.fn(),
}));
// Radix Select uses a portal + pointer events that jsdom can't drive, so
// stub it to a native <select>; lets tests switch the selected host.
vi.mock("@/components/ui/select", () => ({
  Select: ({
    value,
    onValueChange,
    children,
  }: {
    value: string;
    onValueChange: (v: string) => void;
    children: ReactNode;
  }) => (
    <select
      data-testid="mock-host-select"
      value={value}
      onChange={(e) => onValueChange(e.target.value)}
    >
      {children}
    </select>
  ),
  SelectTrigger: ({ children }: { children: ReactNode }) => children,
  SelectValue: () => null,
  SelectSeparator: () => null,
  SelectContent: ({ children }: { children: ReactNode }) => children,
  SelectItem: ({
    value,
    children,
    "data-testid": testId,
  }: {
    value: string;
    children: ReactNode;
    "data-testid"?: string;
  }) => (
    <option value={value} data-testid={testId}>
      {children}
    </option>
  ),
}));

const useHostsMock = vi.mocked(useHosts);
const useHostFilesystemMock = vi.mocked(useHostFilesystem);
const useDirectorySessionsMock = vi.mocked(useDirectorySessions);
const useRunnerHealthMock = vi.mocked(useRunnerHealthRegistration);
const getSessionMock = vi.mocked(getSessionSlim);
const launchRunnerMock = vi.mocked(launchRunner);
const launchManagedHostMock = vi.mocked(launchManagedHost);
const updateSessionMock = vi.mocked(updateSession);

function sourceSession(over: Partial<Session>): Session {
  return {
    id: "conv_src",
    hostId: "host_src",
    workspace: "/Users/alice/repo",
    gitBranch: null,
    labels: {},
    items: [],
    ...over,
  } as unknown as Session;
}

function renderDialog() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ResumeWithDirectoryDialog
        open
        onOpenChange={() => {}}
        sessionId="conv_clone"
        sourceSessionId="conv_src"
        serverUrl="http://localhost:5173"
      />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  useHostsMock.mockReset();
  useHostFilesystemMock.mockReset();
  useDirectorySessionsMock.mockReset();
  useRunnerHealthMock.mockReset();
  getSessionMock.mockReset();
  vi.mocked(fetchSandboxProfiles).mockReset();
  launchRunnerMock.mockReset();
  updateSessionMock.mockReset().mockResolvedValue({} as Awaited<ReturnType<typeof updateSession>>);
  launchManagedHostMock
    .mockReset()
    .mockResolvedValue({} as Awaited<ReturnType<typeof launchManagedHost>>);
  // No home listing by default (the ~-resolve tests override this); the
  // absolute-path tests don't need it.
  useHostFilesystemMock.mockReturnValue({
    data: undefined,
    isPlaceholderData: false,
  } as unknown as ReturnType<typeof useHostFilesystem>);
  useDirectorySessionsMock.mockReturnValue({ data: [] } as unknown as ReturnType<
    typeof useDirectorySessions
  >);
  useRunnerHealthMock.mockReturnValue(new Map());
  launchRunnerMock.mockResolvedValue({ runnerId: "runner_new" });
});

afterEach(() => cleanup());

describe("ResumeWithDirectoryDialog", () => {
  it("prefills the source host + directory and binds via launchRunner with a branch", async () => {
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_src", name: "laptop", owner: "me", status: "online" }],
    } as unknown as ReturnType<typeof useHosts>);
    getSessionMock.mockResolvedValue(sourceSession({ workspace: "/Users/alice/repo" }));

    renderDialog();

    // The bind button enables only once the host + directory are
    // prefilled from the source — proves the prefill effects ran.
    const bindBtn = await screen.findByTestId("resume-dir-bind-button");
    await waitFor(() => expect((bindBtn as HTMLButtonElement).disabled).toBe(false));

    // Name a branch so the worktree path is exercised.
    fireEvent.change(screen.getByTestId("resume-dir-branch-input"), {
      target: { value: "feature/login" },
    });
    fireEvent.click(bindBtn);

    // launchRunner gets the clone id, the source workspace, and the
    // branch. A wrong host/workspace here means the prefill didn't seed
    // from the source; a missing git arg means the branch input was dropped.
    await waitFor(() =>
      expect(launchRunnerMock).toHaveBeenCalledWith("host_src", "conv_clone", "/Users/alice/repo", {
        branchName: "feature/login",
        baseBranch: undefined,
      }),
    );
  });

  it("binds the source directory directly when no branch is named", async () => {
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_src", name: "laptop", owner: "me", status: "online" }],
    } as unknown as ReturnType<typeof useHosts>);
    getSessionMock.mockResolvedValue(sourceSession({ workspace: "/Users/alice/repo" }));

    renderDialog();
    const bindBtn = await screen.findByTestId("resume-dir-bind-button");
    await waitFor(() => expect((bindBtn as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(bindBtn);

    // No git arg (undefined) → server binds the directory directly.
    await waitFor(() =>
      expect(launchRunnerMock).toHaveBeenCalledWith(
        "host_src",
        "conv_clone",
        "/Users/alice/repo",
        undefined,
      ),
    );
  });

  it("shows the CLI reconnect fallback when the source host is offline", async () => {
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_src", name: "laptop", owner: "me", status: "offline" }],
    } as unknown as ReturnType<typeof useHosts>);
    getSessionMock.mockResolvedValue(sourceSession({}));

    renderDialog();

    // Offline source host → no runner to launch → CLI reconnect, no picker.
    expect(await screen.findByTestId("resume-dir-cli-fallback")).toBeTruthy();
    expect(screen.queryByTestId("resume-dir-host-select")).toBeNull();
    expect(launchRunnerMock).not.toHaveBeenCalled();
  });

  describe("with a host-configured connect command", () => {
    beforeEach(() => setOmnigentHostConfig({ connectHostCommand: "mycli omni" }));
    afterEach(() => setOmnigentHostConfig({}));

    it("shows that command as is when the source host is offline", async () => {
      useHostsMock.mockReturnValue({
        data: [{ host_id: "host_src", name: "laptop", owner: "me", status: "offline" }],
      } as unknown as ReturnType<typeof useHosts>);
      getSessionMock.mockResolvedValue(sourceSession({}));

      renderDialog();

      expect(await screen.findByTestId("resume-dir-cli-fallback")).toBeTruthy();
      expect(screen.getByTestId("resume-dir-command")).toHaveTextContent(/^mycli omni$/);
    });

    it("keeps the resume form when the source has no host binding", async () => {
      useHostsMock.mockReturnValue({ data: [] } as unknown as ReturnType<typeof useHosts>);
      getSessionMock.mockResolvedValue(sourceSession({ hostId: null }));

      renderDialog();

      expect(await screen.findByTestId("resume-dir-cli-fallback")).toBeTruthy();
      const command = screen.getByTestId("resume-dir-command");
      expect(command).toHaveTextContent("--resume conv_clone");
      expect(command).not.toHaveTextContent("mycli omni");
    });
  });

  it("warns when the chosen directory differs from the source's", async () => {
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_src", name: "laptop", owner: "me", status: "online" }],
    } as unknown as ReturnType<typeof useHosts>);
    getSessionMock.mockResolvedValue(sourceSession({ workspace: "/Users/alice/repo" }));

    renderDialog();
    // Prefilled to the source dir → no warning yet.
    await screen.findByTestId("resume-dir-bind-button");
    await waitFor(() =>
      expect((screen.getByTestId("mock-workspace-input") as HTMLInputElement).value).toBe(
        "/Users/alice/repo",
      ),
    );
    expect(screen.queryByTestId("resume-dir-mismatch-warning")).toBeNull();

    // Pick a different directory → mismatch warning appears.
    fireEvent.change(screen.getByTestId("mock-workspace-input"), {
      target: { value: "/Users/alice/other-repo" },
    });
    expect(await screen.findByTestId("resume-dir-mismatch-warning")).toBeTruthy();
  });

  it("warns when a different host is chosen even with the source's path", async () => {
    // Two online hosts: the source's and another. Same path string on a
    // different host is a different machine, so the transcript's file
    // references still won't resolve — the warning must fire.
    useHostsMock.mockReturnValue({
      data: [
        { host_id: "host_src", name: "laptop", owner: "me", status: "online" },
        { host_id: "host_other", name: "desktop", owner: "me", status: "online" },
      ],
    } as unknown as ReturnType<typeof useHosts>);
    getSessionMock.mockResolvedValue(sourceSession({ workspace: "/Users/alice/repo" }));

    renderDialog();
    // Prefilled to the source host + dir → no warning.
    await screen.findByTestId("resume-dir-bind-button");
    await waitFor(() =>
      expect((screen.getByTestId("mock-workspace-input") as HTMLInputElement).value).toBe(
        "/Users/alice/repo",
      ),
    );
    expect(screen.queryByTestId("resume-dir-mismatch-warning")).toBeNull();

    // Switch to a different host WITHOUT changing the directory → mismatch
    // warning fires purely on the host change (the path is unchanged).
    fireEvent.change(screen.getByTestId("mock-host-select"), {
      target: { value: "host_other" },
    });
    expect(await screen.findByTestId("resume-dir-mismatch-warning")).toBeTruthy();
  });

  it("enables the bind for a typed tilde path without opening the browser", async () => {
    // The reported journey: type "~/git/omnigent" into the field and stop —
    // no Enter, no browsing. The dialog resolves ~ against the host's home
    // (from the home listing) so the typed path is directly submittable.
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_src", name: "laptop", owner: "me", status: "online" }],
    } as unknown as ReturnType<typeof useHosts>);
    useHostFilesystemMock.mockReturnValue({
      data: { entries: [{ name: "git", path: "/Users/alice/git", type: "directory" }] },
      isPlaceholderData: false,
    } as unknown as ReturnType<typeof useHostFilesystem>);
    getSessionMock.mockResolvedValue(sourceSession({ workspace: "/Users/alice/repo" }));

    renderDialog();

    const bindBtn = await screen.findByTestId("resume-dir-bind-button");
    const input = screen.getByTestId("mock-workspace-input");
    fireEvent.change(input, { target: { value: "~/git/omnigent" } });

    // No Enter, no browser — the bind enables purely from the ~-resolve.
    expect(screen.queryByTestId("mock-workspace-picker")).not.toBeInTheDocument();
    await waitFor(() => expect((bindBtn as HTMLButtonElement).disabled).toBe(false));

    fireEvent.click(bindBtn);
    // Launched with the resolved absolute path, not the raw tilde.
    await waitFor(() =>
      expect(launchRunnerMock).toHaveBeenCalledWith(
        "host_src",
        "conv_clone",
        "/Users/alice/git/omnigent",
        undefined,
      ),
    );
  });

  it("adopts an absolute path picked from the tree browser", async () => {
    // The browse route: type a ~-path (not yet submittable), open the tree
    // browser via Enter, then "Select" commits the browser's absolute path,
    // enabling the bind. (Typed ~-paths resolve directly, tested above — this
    // covers the still-live browser path.)
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_src", name: "laptop", owner: "me", status: "online" }],
    } as unknown as ReturnType<typeof useHosts>);
    getSessionMock.mockResolvedValue(sourceSession({ workspace: "/Users/alice/repo" }));

    renderDialog();

    const bindBtn = await screen.findByTestId("resume-dir-bind-button");
    const input = screen.getByTestId("mock-workspace-input");
    // Replace the prefilled directory with a tilde path — not submittable
    // (the server never expands ~).
    fireEvent.change(input, { target: { value: "~/git/omnigent" } });
    await waitFor(() => expect((bindBtn as HTMLButtonElement).disabled).toBe(true));

    // Enter commits the typed path and opens the tree browser at it.
    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByTestId("mock-workspace-picker")).toBeInTheDocument();

    // "Select" commits the browser's absolute path into the form.
    fireEvent.click(screen.getByTestId("mock-pick-workspace"));
    expect((input as HTMLInputElement).value).toBe("/Users/alice/git/omnigent");
    await waitFor(() => expect((bindBtn as HTMLButtonElement).disabled).toBe(false));

    fireEvent.click(bindBtn);
    await waitFor(() =>
      expect(launchRunnerMock).toHaveBeenCalledWith(
        "host_src",
        "conv_clone",
        "/Users/alice/git/omnigent",
        undefined,
      ),
    );
  });

  it("stays in the loading state until the hosts list loads (no CLI-fallback flash)", async () => {
    // Hosts query not resolved yet (data: undefined) while the source IS
    // loaded. Without gating on hostsLoaded, sourceHostOnline would be
    // falsy purely because the list isn't in yet, flashing the CLI
    // reconnect fallback for a source host that may well be online.
    useHostsMock.mockReturnValue({ data: undefined } as unknown as ReturnType<typeof useHosts>);
    getSessionMock.mockResolvedValue(sourceSession({ workspace: "/Users/alice/repo" }));

    renderDialog();

    // The source resolves, but hosts haven't → show loading, NOT the CLI
    // fallback and NOT the picker (host status is unknown, not "offline").
    expect(await screen.findByTestId("resume-dir-loading")).toBeTruthy();
    expect(screen.queryByTestId("resume-dir-cli-fallback")).toBeNull();
    expect(screen.queryByTestId("resume-dir-bind-button")).toBeNull();
  });
});

function renderHostless(
  prefill?: {
    hostId?: string | null;
    workspace?: string | null;
    gitBranch?: string | null;
  },
  info?: Partial<ServerInfo>,
) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const dialog = (
    <ResumeWithDirectoryDialog
      open
      onOpenChange={() => {}}
      sessionId="conv_imported"
      // Host-less: no fork source.
      sourceSessionId={null}
      prefill={prefill}
      serverUrl="http://localhost:5173"
    />
  );
  return render(
    <QueryClientProvider client={client}>
      {info === undefined ? (
        dialog
      ) : (
        <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, ...info }}>
          {dialog}
        </CapabilitiesProvider>
      )}
    </QueryClientProvider>,
  );
}

const SANDBOX_SERVER: Partial<ServerInfo> = {
  managed_sandboxes_enabled: true,
  move_to_managed_sandbox: true,
  sandbox_provider: "modal",
  sandbox_providers: ["modal"],
  // A provider that manages profiles still attaches to a session with no host.
  sandbox_provider_capabilities: { modal: { accepts_session_move: false } },
};

describe("ResumeWithDirectoryDialog (host-less session)", () => {
  it("prefills from the session's own fields and binds without fetching a source", async () => {
    useHostsMock.mockReturnValue({
      data: [
        { host_id: "host_a", name: "laptop", owner: "me", status: "online" },
        { host_id: "host_b", name: "desktop", owner: "me", status: "online" },
      ],
    } as unknown as ReturnType<typeof useHosts>);

    // Prefer the session's recorded host when it's online; prefill the dir.
    renderHostless({ hostId: "host_b", workspace: "/Users/alice/imported" });

    const bindBtn = await screen.findByTestId("resume-dir-bind-button");
    await waitFor(() => expect((bindBtn as HTMLButtonElement).disabled).toBe(false));
    await waitFor(() =>
      expect((screen.getByTestId("mock-workspace-input") as HTMLInputElement).value).toBe(
        "/Users/alice/imported",
      ),
    );
    fireEvent.click(bindBtn);

    await waitFor(() =>
      expect(launchRunnerMock).toHaveBeenCalledWith(
        "host_b",
        "conv_imported",
        "/Users/alice/imported",
        undefined,
      ),
    );
    // No fork source → the source session is never fetched.
    expect(getSessionMock).not.toHaveBeenCalled();
    // No source means no mismatch/CLI-fallback machinery.
    expect(screen.queryByTestId("resume-dir-mismatch-warning")).toBeNull();
    expect(screen.queryByTestId("resume-dir-cli-fallback")).toBeNull();
  });

  it("defaults the host to the caller's current online machine when the recorded host is gone", async () => {
    // Recorded host offline (or absent from the list) → fall back to the
    // most-recent online machine (first in the list).
    useHostsMock.mockReturnValue({
      data: [
        { host_id: "host_current", name: "laptop", owner: "me", status: "online" },
        { host_id: "host_old", name: "old", owner: "me", status: "offline" },
      ],
    } as unknown as ReturnType<typeof useHosts>);

    renderHostless({ hostId: "host_old", workspace: "/repo" });

    const bindBtn = await screen.findByTestId("resume-dir-bind-button");
    await waitFor(() => expect((bindBtn as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(bindBtn);

    await waitFor(() =>
      expect(launchRunnerMock).toHaveBeenCalledWith(
        "host_current",
        "conv_imported",
        "/repo",
        undefined,
      ),
    );
  });

  it("shows the no-online-hosts message (no CLI fallback) when none are online", async () => {
    useHostsMock.mockReturnValue({
      data: [{ host_id: "host_old", name: "old", owner: "me", status: "offline" }],
    } as unknown as ReturnType<typeof useHosts>);

    renderHostless({ workspace: "/repo" });

    expect(await screen.findByTestId("resume-dir-no-hosts")).toBeTruthy();
    expect(screen.queryByTestId("resume-dir-cli-fallback")).toBeNull();
    expect(screen.queryByTestId("resume-dir-host-select")).toBeNull();
    expect(launchRunnerMock).not.toHaveBeenCalled();
  });

  describe("new sandbox", () => {
    afterEach(() => useChatStore.setState({ conversationId: null, sandboxStatus: null }));

    it("offers a sandbox, not the dead end, when no machine is online", async () => {
      useHostsMock.mockReturnValue({
        data: [{ host_id: "host_old", name: "old", owner: "me", status: "offline" }],
      } as unknown as ReturnType<typeof useHosts>);

      renderHostless({ workspace: "/home/previous/project" }, SANDBOX_SERVER);

      expect(await screen.findByTestId("resume-dir-sandbox-option-modal")).toHaveTextContent(
        "Modal Sandbox",
      );
      expect(screen.queryByTestId("resume-dir-no-hosts")).toBeNull();
      // Selected by default, and says the files stay behind.
      expect(screen.getByTestId("mock-host-select")).toHaveValue("__sandbox__:modal");
      expect(screen.getByTestId("resume-dir-sandbox-warning")).toHaveTextContent(
        "The conversation carries over, but files don't",
      );
      // Never the previous machine's directory.
      expect(screen.queryByTestId("mock-workspace-input")).toBeNull();
    });

    it("attaches the sandbox with the repository and no directory", async () => {
      useHostsMock.mockReturnValue({ data: [] } as unknown as ReturnType<typeof useHosts>);
      const onBound = vi.fn();
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      render(
        <QueryClientProvider client={client}>
          <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, ...SANDBOX_SERVER }}>
            <ResumeWithDirectoryDialog
              open
              onOpenChange={() => {}}
              sessionId="conv_imported"
              sourceSessionId={null}
              prefill={{ workspace: "/home/previous/project" }}
              serverUrl="http://localhost:5173"
              onBound={onBound}
            />
          </CapabilitiesProvider>
        </QueryClientProvider>,
      );

      await screen.findByTestId("resume-dir-sandbox-option-modal");
      fireEvent.change(screen.getByTestId("resume-dir-sandbox-repo-input"), {
        target: { value: "https://github.com/example/repo" },
      });
      fireEvent.change(screen.getByTestId("resume-dir-sandbox-branch-input"), {
        target: { value: "feature/login" },
      });
      fireEvent.click(screen.getByTestId("resume-dir-bind-button"));

      await waitFor(() => expect(launchManagedHostMock).toHaveBeenCalledTimes(1));
      expect(launchManagedHostMock).toHaveBeenCalledWith("conv_imported", {
        provider: "modal",
        workspace: "https://github.com/example/repo#feature/login",
      });
      expect(launchRunnerMock).not.toHaveBeenCalled();
      // The earlier machine's model override goes once the launch is accepted.
      await waitFor(() =>
        expect(updateSessionMock).toHaveBeenCalledWith("conv_imported", {
          modelOverride: null,
          silent: true,
        }),
      );
      expect(updateSessionMock.mock.invocationCallOrder[0]).toBeGreaterThan(
        launchManagedHostMock.mock.invocationCallOrder[0],
      );
      await waitFor(() => expect(onBound).toHaveBeenCalledTimes(1));
    });

    it("attaches the sandbox with the profile picked for it", async () => {
      useHostsMock.mockReturnValue({ data: [] } as unknown as ReturnType<typeof useHosts>);
      getSessionMock.mockResolvedValue(sourceSession({ id: "conv_imported", hostId: null }));
      const profiles = [
        { id: "standard", name: "Standard", description: "", provider: "modal", revision: "r1" },
        {
          id: "long-running",
          name: "Long running",
          description: "",
          provider: "modal",
          revision: "r7",
        },
      ];
      vi.mocked(fetchSandboxProfiles).mockImplementation(async (_provider, options) => ({
        profiles: profiles.filter((p) => !options?.profileId || p.id === options.profileId),
        managed_providers: ["modal"],
        default_profile_ids: { modal: "standard" },
        next_cursor: null,
      }));

      renderHostless(
        { workspace: "/home/previous/project" },
        {
          ...SANDBOX_SERVER,
          managed_host_sandbox_profile: true,
          features: { sandbox_profiles: true },
        },
      );

      fireEvent.click(await screen.findByRole("button", { name: "Sandbox profile: Standard" }));
      fireEvent.click(await screen.findByRole("option", { name: /Long running/ }));
      await screen.findByRole("button", { name: "Sandbox profile: Long running" });
      const bindBtn = screen.getByTestId("resume-dir-bind-button") as HTMLButtonElement;
      await waitFor(() => expect(bindBtn.disabled).toBe(false));
      fireEvent.click(bindBtn);

      await waitFor(() => expect(launchManagedHostMock).toHaveBeenCalledTimes(1));
      expect(launchManagedHostMock).toHaveBeenCalledWith("conv_imported", {
        provider: "modal",
        workspace: null,
        profileId: "long-running",
        profileRevision: "r7",
      });
    });

    it("retries with the profile an earlier attach saved", async () => {
      useHostsMock.mockReturnValue({ data: [] } as unknown as ReturnType<typeof useHosts>);
      getSessionMock.mockResolvedValue(
        sourceSession({
          id: "conv_imported",
          hostId: null,
          sandboxProfile: {
            id: "long-running",
            name: "Long running",
            description: "",
            provider: "modal",
            revision: "r7",
          },
        }),
      );
      vi.mocked(fetchSandboxProfiles).mockResolvedValue({
        profiles: [
          { id: "standard", name: "Standard", description: "", provider: "modal", revision: "r1" },
        ],
        managed_providers: ["modal"],
        default_profile_ids: { modal: "standard" },
        next_cursor: null,
      });

      renderHostless(
        { workspace: "/home/previous/project" },
        {
          ...SANDBOX_SERVER,
          managed_host_sandbox_profile: true,
          features: { sandbox_profiles: true },
        },
      );

      expect((await screen.findByTestId("resume-dir-saved-sandbox-profile")).textContent).toBe(
        "Sandbox profile: Long running",
      );
      expect(screen.queryByRole("button", { name: /Sandbox profile:/ })).toBeNull();
      fireEvent.click(screen.getByTestId("resume-dir-bind-button"));

      await waitFor(() => expect(launchManagedHostMock).toHaveBeenCalledTimes(1));
      expect(launchManagedHostMock).toHaveBeenCalledWith("conv_imported", {
        provider: "modal",
        workspace: null,
      });
      expect(fetchSandboxProfiles).not.toHaveBeenCalled();
    });

    it("leaves the profile to the server when the session can't be read", async () => {
      useHostsMock.mockReturnValue({ data: [] } as unknown as ReturnType<typeof useHosts>);
      getSessionMock.mockRejectedValue(new Error("unavailable"));
      vi.mocked(fetchSandboxProfiles).mockResolvedValue({
        profiles: [
          { id: "standard", name: "Standard", description: "", provider: "modal", revision: "r1" },
        ],
        managed_providers: ["modal"],
        default_profile_ids: { modal: "standard" },
        next_cursor: null,
      });

      renderHostless(
        { workspace: "/home/previous/project" },
        {
          ...SANDBOX_SERVER,
          managed_host_sandbox_profile: true,
          features: { sandbox_profiles: true },
        },
      );

      await waitFor(() => expect(getSessionMock).toHaveBeenCalledWith("conv_imported"));
      const bindBtn = screen.getByTestId("resume-dir-bind-button") as HTMLButtonElement;
      await waitFor(() => expect(bindBtn.disabled).toBe(false));
      expect(screen.queryByRole("button", { name: /Sandbox profile:/ })).toBeNull();
      fireEvent.click(bindBtn);

      await waitFor(() => expect(launchManagedHostMock).toHaveBeenCalledTimes(1));
      expect(launchManagedHostMock).toHaveBeenCalledWith("conv_imported", {
        provider: "modal",
        workspace: null,
      });
      expect(fetchSandboxProfiles).not.toHaveBeenCalled();
    });

    it("offers no profile to a server that can't take one on attach", async () => {
      useHostsMock.mockReturnValue({ data: [] } as unknown as ReturnType<typeof useHosts>);
      vi.mocked(fetchSandboxProfiles).mockResolvedValue({
        profiles: [
          { id: "standard", name: "Standard", description: "", provider: "modal", revision: "r1" },
        ],
        managed_providers: ["modal"],
        default_profile_ids: { modal: "standard" },
        next_cursor: null,
      });

      renderHostless(
        { workspace: "/home/previous/project" },
        { ...SANDBOX_SERVER, features: { sandbox_profiles: true } },
      );

      await screen.findByTestId("resume-dir-sandbox-option-modal");
      expect(screen.queryByRole("button", { name: /Sandbox profile:/ })).toBeNull();
      fireEvent.click(screen.getByTestId("resume-dir-bind-button"));

      await waitFor(() => expect(launchManagedHostMock).toHaveBeenCalledTimes(1));
      expect(launchManagedHostMock).toHaveBeenCalledWith("conv_imported", {
        provider: "modal",
        workspace: null,
      });
      expect(fetchSandboxProfiles).not.toHaveBeenCalled();
      expect(getSessionMock).not.toHaveBeenCalled();
    });

    it("lists the sandbox beside the machines that are online", async () => {
      useHostsMock.mockReturnValue({
        data: [{ host_id: "host_a", name: "laptop", owner: "me", status: "online" }],
      } as unknown as ReturnType<typeof useHosts>);

      renderHostless({ workspace: "/repo" }, SANDBOX_SERVER);

      expect(await screen.findByTestId("resume-dir-sandbox-option-modal")).toBeInTheDocument();
      // The machine stays the default; a sandbox is a deliberate choice.
      expect(screen.getByTestId("mock-host-select")).toHaveValue("host_a");
      expect(screen.getByTestId("mock-workspace-input")).toBeInTheDocument();
    });

    it("explains an older server's refusal, leaves settings alone and stops offering the sandbox", async () => {
      useHostsMock.mockReturnValue({ data: [] } as unknown as ReturnType<typeof useHosts>);
      launchManagedHostMock.mockRejectedValue(
        new ApiError(
          "This session has no host to move from: it is already moving to a sandbox, or it needs resuming on a machine.",
          409,
          "conflict",
        ),
      );
      renderHostless({ workspace: "/repo" }, SANDBOX_SERVER);
      await screen.findByTestId("resume-dir-sandbox-option-modal");
      fireEvent.click(screen.getByTestId("resume-dir-bind-button"));

      expect(await screen.findByTestId("resume-dir-legacy-server")).toHaveTextContent(
        "needs an upgrade",
      );
      expect(screen.queryByTestId("resume-dir-sandbox-option-modal")).toBeNull();
      expect(updateSessionMock).not.toHaveBeenCalled();
    });

    it("hides the sandbox while the session is provisioning one", async () => {
      useHostsMock.mockReturnValue({ data: [] } as unknown as ReturnType<typeof useHosts>);
      useChatStore.setState({
        conversationId: "conv_imported",
        sandboxStatus: { stage: "provisioning", error: null, provider: "modal" },
      });

      renderHostless({ workspace: "/repo" }, SANDBOX_SERVER);

      expect(await screen.findByTestId("resume-dir-no-hosts")).toBeTruthy();
      expect(screen.queryByTestId("resume-dir-sandbox-option-modal")).toBeNull();
    });

    it("offers no sandbox on a server that can't launch one", async () => {
      useHostsMock.mockReturnValue({ data: [] } as unknown as ReturnType<typeof useHosts>);

      renderHostless(
        { workspace: "/repo" },
        { ...SANDBOX_SERVER, managed_sandboxes_enabled: false },
      );

      expect(await screen.findByTestId("resume-dir-no-hosts")).toBeTruthy();
    });
  });
});
