import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type * as CapabilitiesModule from "@/lib/CapabilitiesContext";
import { projectLeadLandingPath } from "@/projectHome/projectHomeNavigation";
import { factoryKeys } from "@/lib/factoryApi";
import type * as FactoryApiModule from "@/lib/factoryApi";
import type { Host } from "@/hooks/useHosts";
import type * as AvailableAgentsModule from "@/hooks/useAvailableAgents";
import type * as HostFilesystemModule from "@/hooks/useHostFilesystem";
import { usePaletteCommandsStore } from "@/store/paletteCommands";
import { registeredPaletteCommands } from "@/test/paletteCommands";

import { NewProjectButton } from "./NewProjectButton";

const mocks = vi.hoisted(() => ({
  createProject: vi.fn(),
  createDirectory: vi.fn(),
  cloneRepository: vi.fn(),
  setFactoryEnabled: vi.fn(),
  getFactorySettings: vi.fn(),
  onCreated: vi.fn(),
  projectError: null as Error | null,
  projectPending: false,
  projects: [] as { id: string | null; name: string }[],
  serverInfo: "loading" as unknown,
}));

vi.mock("@/hooks/useAvailableAgents", async (importOriginal) => ({
  ...(await importOriginal<typeof AvailableAgentsModule>()),
  useAvailableAgents: () => ({
    data: [
      {
        id: "ag_claude",
        name: "claude-native-ui",
        display_name: "Claude Code",
        harness: "claude-native",
        description: null,
        skills: [],
      },
      {
        id: "ag_codex",
        name: "codex-native-ui",
        display_name: "Codex",
        harness: "codex-native",
        description: null,
        skills: [],
      },
      ...["cursor", "devin"].map((name) => ({
        id: `ag_${name}`,
        name: `${name}-native-ui`,
        display_name: name === "cursor" ? "Cursor" : "Devin",
        harness: `${name}-native`,
        description: null,
        skills: [],
      })),
    ],
    isPending: false,
    isError: false,
  }),
}));

vi.mock("@/lib/CapabilitiesContext", async (importOriginal) => ({
  ...(await importOriginal<typeof CapabilitiesModule>()),
  useServerInfo: () => mocks.serverInfo,
}));

vi.mock("@/hooks/useConversations", () => ({
  useCreateProject: () => ({
    mutate: mocks.createProject,
    isPending: mocks.projectPending,
    isError: mocks.projectError !== null,
    error: mocks.projectError,
  }),
  useProjects: () => ({ data: mocks.projects }),
}));

vi.mock("@/lib/factoryApi", async (importOriginal) => ({
  ...(await importOriginal<typeof FactoryApiModule>()),
  setFactoryEnabled: mocks.setFactoryEnabled,
  getFactorySettings: mocks.getFactorySettings,
}));

vi.mock("@/hooks/useHostFilesystem", async (importOriginal) => ({
  ...(await importOriginal<typeof HostFilesystemModule>()),
  useCreateHostDirectory: () => ({
    mutateAsync: mocks.createDirectory,
    isPending: false,
  }),
  useCloneHostRepository: () => ({
    mutateAsync: mocks.cloneRepository,
    isPending: false,
  }),
}));

vi.mock("@/components/ProjectIconPicker", () => ({
  EmojiPicker: () => null,
}));

vi.mock("./WorkspacePickerDialog", () => ({
  WorkspacePickerDialog: ({
    open,
    onConfirm,
  }: {
    open: boolean;
    onConfirm: (path: string) => void;
  }) =>
    open ? (
      <button type="button" onClick={() => onConfirm("/work/repo")}>
        Select test folder
      </button>
    ) : null,
}));

const laptop = { host_id: "host_1", name: "Laptop", owner: "me", status: "online" } as Host;
const desktop = { host_id: "host_2", name: "Desktop", owner: "me", status: "online" } as Host;
const projectServerInfo = {
  features: { project_repository_creation: true },
  factory_project_runtime_validation: true,
  managed_sandboxes_enabled: true,
  sandbox_provider: "modal",
  sandbox_providers: ["modal", "daytona"],
};

function projectButton(
  hostId: string | null,
  hosts: Host[] = [],
  inPalette = false,
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } }),
) {
  return (
    <QueryClientProvider client={client}>
      <TooltipProvider>
        <NewProjectButton
          onCreated={mocks.onCreated}
          hostId={hostId}
          hosts={hosts}
          hostsLoading={false}
          inPalette={inPalette}
        />
      </TooltipProvider>
    </QueryClientProvider>
  );
}

function renderButton(hosts: Host[] = [], inPalette = false, client?: QueryClient) {
  const view = render(projectButton("host_1", hosts, inPalette, client));
  fireEvent.click(screen.getByRole("button", { name: "New project" }));
  return {
    rerenderHost: (hostId: string | null) =>
      view.rerender(projectButton(hostId, hosts, inPalette, client)),
  };
}

afterEach(() => {
  vi.unstubAllGlobals();
});

beforeEach(() => {
  localStorage.clear();
  mocks.createProject.mockReset();
  mocks.onCreated.mockReset();
  mocks.setFactoryEnabled.mockReset().mockResolvedValue({ enabled: true });
  mocks.getFactorySettings.mockReset();
  mocks.createDirectory.mockReset();
  mocks.cloneRepository.mockReset();
  mocks.cloneRepository.mockResolvedValue("/Users/me/app");
  mocks.projects = [];
  mocks.serverInfo = "loading";
  mocks.projectError = null;
  mocks.projectPending = false;
  mocks.createProject.mockImplementation(
    (
      input: { name: string; config?: Record<string, unknown> },
      options?: {
        onSuccess?: (project: {
          id: string;
          name: string;
          config: Record<string, unknown>;
        }) => void;
      },
    ) => {
      options?.onSuccess?.({ id: "new-project", name: input.name, config: {} });
    },
  );
  mocks.createDirectory.mockResolvedValue("/Users/me/Garden");
});

describe("NewProjectButton", () => {
  it("stores a selected working directory in the new project config", async () => {
    const { rerenderHost } = renderButton();

    expect(screen.queryByTestId("new-project-workspace")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Working directory/ }));
    fireEvent.click(screen.getByRole("button", { name: "Working directory: Not selected" }));
    fireEvent.click(screen.getByRole("button", { name: "Select test folder" }));
    rerenderHost("host_2");
    rerenderHost(null);
    fireEvent.change(screen.getByPlaceholderText("Project name…"), {
      target: { value: "Garden" },
    });
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    await waitFor(() =>
      expect(mocks.createProject).toHaveBeenCalledWith(
        {
          name: "Garden",
          config: {
            host_id: "host_1",
            workspace: "/work/repo",
          },
        },
        expect.any(Object),
      ),
    );
    expect(mocks.createDirectory).not.toHaveBeenCalled();
  });

  it("does not create the project on the Enter that confirms an IME candidate", async () => {
    renderButton();

    const input = screen.getByPlaceholderText("Project name…");
    fireEvent.change(input, { target: { value: "庭" } });
    // Chrome flags the confirming Enter with keyCode 229; Safari sends a plain
    // Enter before compositionend, so only the tracked composition catches it.
    fireEvent.keyDown(input, { key: "Enter", keyCode: 229 });
    fireEvent.compositionStart(input);
    fireEvent.keyDown(input, { key: "Enter" });
    fireEvent.compositionEnd(input);
    expect(mocks.createProject).not.toHaveBeenCalled();

    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() =>
      expect(mocks.createProject).toHaveBeenCalledWith(
        expect.objectContaining({ name: "庭" }),
        expect.any(Object),
      ),
    );
  });

  it("creates a home folder named after the project and disables browsing", async () => {
    renderButton();

    fireEvent.click(screen.getByRole("button", { name: /Working directory/ }));
    fireEvent.change(screen.getByPlaceholderText("Project name…"), {
      target: { value: "Garden" },
    });
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: "Create a folder using the project name",
      }),
    );

    expect(screen.getByTestId("new-project-workspace")).toBeDisabled();
    expect(screen.getByTestId("new-project-workspace")).toHaveAccessibleName(
      "Working directory: ~/Garden",
    );

    fireEvent.click(screen.getByTestId("new-project-confirm"));

    await waitFor(() =>
      expect(mocks.createDirectory).toHaveBeenCalledWith({
        hostId: "host_1",
        path: "~/Garden",
      }),
    );
    expect(mocks.createProject).toHaveBeenCalledWith(
      {
        name: "Garden",
        config: {
          host_id: "host_1",
          workspace: "/Users/me/Garden",
        },
      },
      expect.any(Object),
    );
  });

  it.each(["../garden", "Client/Acme", "Client\\Acme", ".."])(
    "does not create a folder from the path-like project name %s",
    (projectName) => {
      renderButton();

      fireEvent.click(screen.getByRole("button", { name: /Working directory/ }));
      fireEvent.change(screen.getByPlaceholderText("Project name…"), {
        target: { value: projectName },
      });
      fireEvent.click(
        screen.getByRole("checkbox", {
          name: "Create a folder using the project name",
        }),
      );
      fireEvent.click(screen.getByTestId("new-project-confirm"));

      expect(screen.getByRole("alert")).toHaveTextContent(
        "Use a project name without slashes or dot segments to create a folder.",
      );
      expect(mocks.createDirectory).not.toHaveBeenCalled();
      expect(mocks.createProject).not.toHaveBeenCalled();
    },
  );

  it("reuses a created folder when project creation is retried", async () => {
    let projectAttempts = 0;
    mocks.createProject.mockImplementation(
      (input: { name: string }, options?: { onSuccess?: (project: { name: string }) => void }) => {
        projectAttempts += 1;
        if (projectAttempts === 2) {
          options?.onSuccess?.({ name: input.name });
        }
      },
    );
    renderButton();

    fireEvent.click(screen.getByRole("button", { name: /Working directory/ }));
    fireEvent.change(screen.getByPlaceholderText("Project name…"), {
      target: { value: "Garden" },
    });
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: "Create a folder using the project name",
      }),
    );
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    await waitFor(() => expect(mocks.createProject).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    await waitFor(() => expect(mocks.createProject).toHaveBeenCalledTimes(2));
    expect(mocks.createDirectory).toHaveBeenCalledTimes(1);
  });

  it("opens a fresh dialog each time, without what was typed or picked before", async () => {
    renderButton();
    fireEvent.change(screen.getByPlaceholderText("Project name…"), {
      target: { value: "Garden" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Working directory/ }));
    fireEvent.click(screen.getByRole("button", { name: "Working directory: Not selected" }));
    fireEvent.click(screen.getByRole("button", { name: "Select test folder" }));
    fireEvent.click(
      screen.getByRole("checkbox", { name: "Create a folder using the project name" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByPlaceholderText("Project name…")).toBeNull());

    fireEvent.click(screen.getByRole("button", { name: "New project" }));

    expect(screen.getByPlaceholderText("Project name…")).toHaveValue("");
    fireEvent.click(screen.getByRole("button", { name: /Working directory/ }));
    expect(screen.getByTestId("new-project-workspace")).toHaveAccessibleName(
      "Working directory: Not selected",
    );
    expect(
      screen.getByRole("checkbox", { name: "Create a folder using the project name" }),
    ).not.toBeChecked();
  });

  it("does not finish a dismissed folder submission or clear a reopened modal", async () => {
    let resolveDirectory: ((path: string) => void) | undefined;
    mocks.createDirectory.mockReturnValueOnce(
      new Promise<string>((resolve) => {
        resolveDirectory = resolve;
      }),
    );
    renderButton();

    fireEvent.click(screen.getByRole("button", { name: /Working directory/ }));
    fireEvent.change(screen.getByPlaceholderText("Project name…"), {
      target: { value: "Garden" },
    });
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: "Create a folder using the project name",
      }),
    );
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    fireEvent.click(screen.getByRole("button", { name: "Close" }));

    await waitFor(() => expect(screen.queryByPlaceholderText("Project name…")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "New project" }));
    expect(screen.getByPlaceholderText("Project name…")).toBeInTheDocument();

    await act(async () => resolveDirectory?.("/Users/me/Garden"));

    expect(mocks.createProject).not.toHaveBeenCalled();
    expect(screen.getByPlaceholderText("Project name…")).toBeInTheDocument();
  });

  it("turns a duplicate folder error into a short actionable message", async () => {
    mocks.createDirectory.mockRejectedValueOnce(new Error("directory already exists"));
    renderButton();

    fireEvent.click(screen.getByRole("button", { name: /Working directory/ }));
    fireEvent.change(screen.getByPlaceholderText("Project name…"), {
      target: { value: "Garden" },
    });
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: "Create a folder using the project name",
      }),
    );
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "That folder already exists. Choose a different folder.",
    );
    expect(mocks.createProject).not.toHaveBeenCalled();
  });

  it("turns a duplicate project error into a short actionable message", () => {
    mocks.projectError = new Error("A project named 'Garden' already exists");
    renderButton();

    expect(screen.getByRole("alert")).toHaveTextContent(
      "A project with this name already exists. Use a different name.",
    );
  });
});

describe("NewProjectButton project repositories", () => {
  function selectRunOn(name: string) {
    fireEvent.click(screen.getByRole("combobox", { name: "Run on" }));
    fireEvent.click(screen.getByRole("option", { name }));
  }

  function typeRepository(url: string, branch?: string) {
    fireEvent.change(screen.getByLabelText("Repository URL"), { target: { value: url } });
    if (branch !== undefined) {
      fireEvent.change(screen.getByLabelText("Branch"), { target: { value: branch } });
    }
  }

  function nameProject(value: string) {
    fireEvent.change(screen.getByPlaceholderText("Project name…"), { target: { value } });
  }

  function chooseRepositorySource() {
    fireEvent.click(screen.getByRole("radio", { name: "Repository" }));
  }

  const repoUrl = "https://git.example.com/team/app.git";

  it("clones the repository before saving the project with its checkout", async () => {
    mocks.serverInfo = projectServerInfo;
    renderButton([laptop]);

    nameProject("Garden");
    chooseRepositorySource();
    typeRepository(repoUrl, "main");
    expect(screen.getByLabelText("Clone into")).toHaveValue("~/app");
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    await waitFor(() => expect(mocks.createProject).toHaveBeenCalledTimes(1));
    expect(mocks.cloneRepository).toHaveBeenCalledWith({
      hostId: "host_1",
      url: repoUrl,
      branch: "main",
      path: "~/app",
    });
    expect(mocks.cloneRepository.mock.invocationCallOrder[0]).toBeLessThan(
      mocks.createProject.mock.invocationCallOrder[0],
    );
    expect(mocks.createProject).toHaveBeenCalledWith(
      {
        name: "Garden",
        config: {
          host_id: "host_1",
          workspace: "/Users/me/app",
          repository: { url: repoUrl, branch: "main" },
        },
      },
      expect.any(Object),
    );
  });

  it("keeps the clone destination following the repository name until the parent is browsed", async () => {
    mocks.serverInfo = projectServerInfo;
    renderButton([laptop]);

    nameProject("Garden");
    chooseRepositorySource();
    typeRepository(repoUrl);
    fireEvent.click(screen.getByRole("button", { name: "Browse" }));
    fireEvent.click(screen.getByRole("button", { name: "Select test folder" }));
    expect(screen.getByLabelText("Clone into")).toHaveValue("/work/repo/app");

    fireEvent.click(screen.getByTestId("new-project-confirm"));
    await waitFor(() =>
      expect(mocks.cloneRepository).toHaveBeenCalledWith(
        expect.objectContaining({ path: "/work/repo/app" }),
      ),
    );
  });

  it("locks the dialog while the clone runs and keeps the inputs when it fails", async () => {
    mocks.serverInfo = projectServerInfo;
    let rejectClone: ((error: Error) => void) | undefined;
    mocks.cloneRepository.mockReturnValueOnce(
      new Promise<string>((_resolve, reject) => {
        rejectClone = reject;
      }),
    );
    renderButton([laptop]);

    nameProject("Garden");
    chooseRepositorySource();
    typeRepository(repoUrl, "main");
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    await waitFor(() => expect(screen.getByLabelText("Clone into")).toBeDisabled());
    expect(screen.getByTestId("new-project-confirm")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.getByPlaceholderText("Project name…")).toBeInTheDocument();

    await act(async () => rejectClone?.(new Error("Host did not respond")));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The repository couldn’t be cloned. Check the details and try again.",
    );
    expect(screen.getByLabelText("Repository URL")).toHaveValue(repoUrl);
    expect(screen.getByLabelText("Clone into")).toHaveValue("~/app");
    expect(screen.getByLabelText("Clone into")).not.toBeDisabled();
    expect(mocks.createProject).not.toHaveBeenCalled();
  });

  it("does not tell the user to delete a checkout the host may still be writing", async () => {
    mocks.serverInfo = projectServerInfo;
    mocks.cloneRepository.mockRejectedValueOnce(
      new Error(
        "host 'laptop' did not finish cloning within 420s; the clone may still finish, so check the destination before retrying",
      ),
    );
    renderButton([laptop]);

    nameProject("Garden");
    chooseRepositorySource();
    typeRepository(repoUrl);
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "It may still finish, so check the destination before retrying.",
    );
    expect(alert).not.toHaveTextContent("Delete the partial folder");
  });

  it("does not save a folder created for the previous Run on target", async () => {
    mocks.serverInfo = projectServerInfo;
    let resolveDirectory: ((path: string) => void) | undefined;
    mocks.createDirectory.mockReturnValueOnce(
      new Promise<string>((resolve) => {
        resolveDirectory = resolve;
      }),
    );
    renderButton([laptop, desktop]);

    nameProject("Garden");
    fireEvent.click(screen.getByRole("button", { name: /Working directory/ }));
    fireEvent.click(
      screen.getByRole("checkbox", {
        name: "Create a folder using the project name",
      }),
    );
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    await waitFor(() => expect(mocks.createDirectory).toHaveBeenCalledTimes(1));

    selectRunOn("Desktop");
    await act(async () => resolveDirectory?.("/Users/me/Garden"));

    expect(mocks.createProject).not.toHaveBeenCalled();
  });

  it("stops a Factory folder's name retries once Run on changes", async () => {
    // Guards against a taken-name retry creating a folder on the host the user left.
    mocks.serverInfo = {
      ...projectServerInfo,
      features: { ...projectServerInfo.features, factory: true },
    };
    let rejectDirectory: ((error: Error) => void) | undefined;
    mocks.createDirectory.mockReturnValueOnce(
      new Promise<string>((_resolve, reject) => {
        rejectDirectory = reject;
      }),
    );
    renderButton([laptop, desktop]);

    nameProject("Garden");
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    await waitFor(() => expect(mocks.createDirectory).toHaveBeenCalledTimes(1));

    selectRunOn("Desktop");
    await act(async () => rejectDirectory?.(new Error("The folder already exists.")));

    expect(mocks.createDirectory).toHaveBeenCalledTimes(1);
    expect(mocks.createProject).not.toHaveBeenCalled();
  });

  it("reuses a successful checkout when only the name changes after a failed save", async () => {
    mocks.serverInfo = projectServerInfo;
    mocks.createProject.mockImplementationOnce(
      (_input: unknown, options?: { onError?: (error: Error) => void }) => {
        options?.onError?.(new Error("network request failed"));
      },
    );
    renderButton([laptop]);

    nameProject("Garden");
    chooseRepositorySource();
    typeRepository(repoUrl);
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The repository is already checked out at /Users/me/app.",
    );

    nameProject("Garden two");
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    await waitFor(() => expect(mocks.createProject).toHaveBeenCalledTimes(2));
    expect(mocks.cloneRepository).toHaveBeenCalledTimes(1);
    expect(mocks.createProject.mock.calls[1][0].config).toMatchObject({
      workspace: "/Users/me/app",
    });
  });

  it("refuses a name that another project already uses", () => {
    mocks.serverInfo = projectServerInfo;
    mocks.projects = [{ id: "project_1", name: "Garden" }];
    renderButton([laptop]);

    nameProject("Garden");
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    expect(screen.getByRole("alert")).toHaveTextContent(
      "A project with this name already exists. Use a different name.",
    );
    expect(mocks.cloneRepository).not.toHaveBeenCalled();
    expect(mocks.createProject).not.toHaveBeenCalled();
  });

  it.each([true, false])(
    "rejects an existing project name (feature enabled: %s)",
    async (enabled) => {
      mocks.serverInfo = {
        ...projectServerInfo,
        features: { project_repository_creation: enabled },
      };
      mocks.projects = [{ id: "Garden", name: "Garden" }];
      renderButton([laptop]);

      nameProject("Garden");
      fireEvent.click(screen.getByTestId("new-project-confirm"));

      expect(mocks.createProject).not.toHaveBeenCalled();
      expect(screen.getByRole("alert")).toHaveTextContent("already exists");
    },
  );

  it("keeps a branch typed before Add when the URL is added to the selection", async () => {
    mocks.serverInfo = projectServerInfo;
    renderButton([laptop]);

    nameProject("Garden");
    chooseRepositorySource();
    typeRepository(repoUrl, "release");
    fireEvent.click(screen.getByTestId("new-project-repo-add"));
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    await waitFor(() => expect(mocks.createProject).toHaveBeenCalledTimes(1));
    expect(mocks.cloneRepository).toHaveBeenCalledWith(
      expect.objectContaining({ url: repoUrl, branch: "release" }),
    );
    expect(mocks.createProject.mock.calls[0][0].config.repository).toEqual({
      url: repoUrl,
      branch: "release",
    });
  });

  it("rejects a branch typed without a repository URL", () => {
    mocks.serverInfo = projectServerInfo;
    renderButton([laptop]);

    nameProject("Garden");
    chooseRepositorySource();
    typeRepository("", "main");
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Add the repository this branch belongs to.",
    );
    expect(mocks.createProject).not.toHaveBeenCalled();
  });

  it("rejects an invalid repository URL before any side effect", () => {
    mocks.serverInfo = projectServerInfo;
    renderButton([laptop]);

    nameProject("Garden");
    chooseRepositorySource();
    typeRepository("not a url");
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    expect(screen.getByRole("alert")).toHaveTextContent(
      "Enter a repository URL like https://github.com/org/repo.",
    );
    expect(mocks.cloneRepository).not.toHaveBeenCalled();
    expect(mocks.createProject).not.toHaveBeenCalled();
  });

  it.each([
    ["not a url", "Enter a repository URL like https://github.com/org/repo."],
    [repoUrl, "Add or clear the repository URL before creating the project."],
  ])("keeps pending URL %s when a GitHub repository is selected", async (pendingUrl, message) => {
    mocks.serverInfo = { ...projectServerInfo, enabled_connections: ["github"] };
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    client.setQueryData(["github-repos"], {
      connected: true,
      repos: [
        {
          full_name: "example-org/other-repo",
          clone_url: "https://github.com/example-org/other-repo",
          default_branch: "main",
          private: false,
          pushed_at: null,
        },
      ],
    });
    renderButton([laptop], false, client);

    nameProject("Garden");
    chooseRepositorySource();
    typeRepository(pendingUrl);
    fireEvent.click(screen.getByRole("combobox", { name: "GitHub repository" }));
    fireEvent.click(screen.getByRole("option", { name: "example-org/other-repo" }));
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    expect(screen.getByRole("alert")).toHaveTextContent(message);
    expect(screen.getByRole("dialog", { name: "New project" })).toBeVisible();
    expect(screen.getByLabelText("Repository URL")).toHaveValue(pendingUrl);
    expect(mocks.createDirectory).not.toHaveBeenCalled();
    expect(mocks.cloneRepository).not.toHaveBeenCalled();
    expect(mocks.createProject).not.toHaveBeenCalled();

    typeRepository("");
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    await waitFor(() => expect(mocks.createProject).toHaveBeenCalledTimes(1));
    expect(mocks.cloneRepository).toHaveBeenCalledWith(
      expect.objectContaining({ url: "https://github.com/example-org/other-repo" }),
    );
  });

  it("trims the repository URL and branch once for the clone and the saved config", async () => {
    mocks.serverInfo = projectServerInfo;
    renderButton([laptop]);

    nameProject("Garden");
    chooseRepositorySource();
    typeRepository(`  ${repoUrl}  `, "  main ");
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    await waitFor(() => expect(mocks.createProject).toHaveBeenCalledTimes(1));
    expect(mocks.cloneRepository).toHaveBeenCalledWith(
      expect.objectContaining({ url: repoUrl, branch: "main" }),
    );
    expect(mocks.createProject.mock.calls[0][0].config.repository).toEqual({
      url: repoUrl,
      branch: "main",
    });
  });

  it("saves a sandbox repository and provider without cloning", async () => {
    mocks.serverInfo = projectServerInfo;
    renderButton([laptop]);

    nameProject("Garden");
    selectRunOn("Modal Sandbox");
    expect(screen.queryByRole("radio", { name: "Folder" })).toBeNull();
    typeRepository(repoUrl, "dev");
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    await waitFor(() => expect(mocks.createProject).toHaveBeenCalledTimes(1));
    expect(mocks.cloneRepository).not.toHaveBeenCalled();
    expect(mocks.createProject).toHaveBeenCalledWith(
      {
        name: "Garden",
        config: {
          host_id: "__sandbox__",
          sandbox_provider: "modal",
          repository: { url: repoUrl, branch: "dev" },
        },
      },
      expect.any(Object),
    );
  });

  it("saves a picked host without a workspace in folder mode", async () => {
    mocks.serverInfo = projectServerInfo;
    renderButton([laptop, desktop]);

    selectRunOn("Desktop");
    nameProject("Garden");
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    await waitFor(() => expect(mocks.createProject).toHaveBeenCalledTimes(1));
    expect(mocks.createProject).toHaveBeenCalledWith(
      { name: "Garden", config: { host_id: "host_2" } },
      expect.any(Object),
    );
  });

  it("does not save the preselected host for a name-only project", async () => {
    mocks.serverInfo = projectServerInfo;
    renderButton([laptop]);

    nameProject("Garden");
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    await waitFor(() => expect(mocks.createProject).toHaveBeenCalledTimes(1));
    expect(mocks.createProject).toHaveBeenCalledWith(
      { name: "Garden", config: undefined },
      expect.any(Object),
    );
  });

  it("saves the picked host in repository mode even without a URL", async () => {
    mocks.serverInfo = projectServerInfo;
    renderButton([laptop, desktop]);

    selectRunOn("Desktop");
    chooseRepositorySource();
    nameProject("Garden");
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    await waitFor(() => expect(mocks.createProject).toHaveBeenCalledTimes(1));
    expect(mocks.cloneRepository).not.toHaveBeenCalled();
    expect(mocks.createProject).toHaveBeenCalledWith(
      { name: "Garden", config: { host_id: "host_2" } },
      expect.any(Object),
    );
  });

  it("keeps a folder submission when the selected source is picked again", async () => {
    mocks.serverInfo = projectServerInfo;
    let resolveDirectory: ((path: string) => void) | undefined;
    mocks.createDirectory.mockReturnValueOnce(
      new Promise<string>((resolve) => {
        resolveDirectory = resolve;
      }),
    );
    renderButton([laptop]);

    const source = screen.getByRole("radiogroup", { name: "Project source" });
    expect(within(source).getByRole("radio", { name: "Folder" })).toBeChecked();
    expect(within(source).getByRole("radio", { name: "Repository" })).not.toBeChecked();
    nameProject("Garden");
    fireEvent.click(screen.getByRole("button", { name: /Working directory/ }));
    fireEvent.click(
      screen.getByRole("checkbox", { name: "Create a folder using the project name" }),
    );
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    fireEvent.click(within(source).getByRole("radio", { name: "Folder" }));
    await act(async () => resolveDirectory?.("/Users/me/Garden"));

    expect(mocks.createProject).toHaveBeenCalledWith(
      { name: "Garden", config: { host_id: "host_1", workspace: "/Users/me/Garden" } },
      expect.any(Object),
    );
  });

  it.each([
    { factory: false, enabled: false, selected: false },
    { factory: true, enabled: false, selected: false },
    { factory: true, enabled: true, selected: false },
    { factory: true, enabled: true, selected: true },
  ])(
    "uses the catalog only with Factory on (available: $factory, enabled: $enabled, selected: $selected)",
    async ({ factory, enabled, selected }) => {
      const catalogUrl = "https://github.com/example-org/catalog-repo";
      mocks.serverInfo = {
        ...projectServerInfo,
        features: { ...projectServerInfo.features, factory },
        sandbox_provider_capabilities: {
          modal: { repo_catalog: [{ name: "Catalog repo", url: catalogUrl }] },
        },
      };
      renderButton([laptop]);
      if (factory && !enabled) fireEvent.click(screen.getByRole("switch", { name: "Factory" }));
      nameProject("Garden");
      chooseRepositorySource();
      typeRepository(repoUrl, "dev");
      if (selected) fireEvent.click(screen.getByTestId("new-project-repo-add"));
      selectRunOn("Modal Sandbox");
      if (enabled) {
        expect(screen.queryByLabelText("Repository URL")).toBeNull();
        expect(screen.queryByLabelText("Branch")).toBeNull();
        fireEvent.click(screen.getByTestId("new-project-confirm"));
        expect(screen.getByRole("alert")).toHaveTextContent(
          "Modal Sandbox can't open this repository. Pick one above, or choose your own laptop or devbox.",
        );
        expect(mocks.createProject).not.toHaveBeenCalled();
      } else {
        expect(screen.getByLabelText("Repository URL")).toHaveValue(repoUrl);
        expect(screen.getByLabelText("Branch")).toHaveValue("dev");
        expect(screen.queryByRole("combobox", { name: "Repository" })).toBeNull();
        fireEvent.click(screen.getByTestId("new-project-confirm"));
        await waitFor(() =>
          expect(mocks.createProject).toHaveBeenCalledWith(
            {
              name: "Garden",
              config: {
                host_id: "__sandbox__",
                sandbox_provider: "modal",
                repository: { url: repoUrl, branch: "dev" },
              },
            },
            expect.any(Object),
          ),
        );
        return;
      }
      fireEvent.click(screen.getByRole("combobox", { name: "Repository" }));
      expect(screen.getAllByRole("option").map((option) => option.textContent)).toEqual([
        "Provider default",
        repoUrl,
        "Catalog repo",
      ]);
      fireEvent.click(screen.getByRole("option", { name: "Catalog repo" }));
      fireEvent.click(screen.getByTestId("new-project-confirm"));
      await waitFor(() =>
        expect(mocks.createProject).toHaveBeenCalledWith(
          {
            name: "Garden",
            ...(enabled ? { factoryEnabled: true } : {}),
            config: {
              host_id: "__sandbox__",
              sandbox_provider: "modal",
              repository: { url: catalogUrl },
            },
          },
          expect.any(Object),
        ),
      );
      expect(mocks.cloneRepository).not.toHaveBeenCalled();
    },
  );

  it.each([
    { selected: false, choice: "Example repo" },
    { selected: true, choice: "Example repo" },
    { selected: true, choice: "Provider default" },
  ])(
    "uses catalog choice $choice after a host switch (selected repository: $selected)",
    async ({ selected, choice }) => {
      mocks.serverInfo = {
        ...projectServerInfo,
        features: { ...projectServerInfo.features, factory: true },
        sandbox_provider_capabilities: {
          modal: { repo_catalog: [{ name: "Example repo", url: repoUrl }] },
        },
      };
      renderButton([laptop]);
      nameProject("Garden");
      chooseRepositorySource();
      typeRepository(repoUrl, "dev");
      if (selected) fireEvent.click(screen.getByTestId("new-project-repo-add"));
      else typeRepository("unfinished", "dev");
      selectRunOn("Modal Sandbox");
      if (!selected || choice === "Provider default") {
        fireEvent.click(screen.getByRole("combobox", { name: "Repository" }));
        fireEvent.click(screen.getByRole("option", { name: choice }));
      }
      expect(screen.getByRole("combobox", { name: "Repository" })).toHaveTextContent(choice);
      expect(screen.queryByLabelText(/Branch/)).toBeNull();
      fireEvent.click(screen.getByTestId("new-project-confirm"));
      await waitFor(() => expect(mocks.createProject).toHaveBeenCalledTimes(1));
      expect(mocks.createProject.mock.calls[0][0].config).toEqual({
        host_id: "__sandbox__",
        sandbox_provider: "modal",
        ...(choice === "Provider default" ? {} : { repository: { url: repoUrl } }),
      });
    },
  );

  it("keeps the free-form picker for local hosts and sandboxes without a catalog", () => {
    mocks.serverInfo = {
      ...projectServerInfo,
      features: { ...projectServerInfo.features, factory: true },
      sandbox_provider_capabilities: {
        modal: { repo_catalog: [{ name: "Example repo", url: repoUrl }] },
      },
    };
    renderButton([laptop]);
    chooseRepositorySource();
    expect(screen.getByLabelText("Repository URL")).toBeVisible();
    selectRunOn("Daytona Sandbox");
    expect(screen.getByLabelText("Repository URL")).toBeVisible();
    expect(screen.getByLabelText("Branch")).toBeVisible();
    expect(screen.queryByRole("combobox", { name: "Repository" })).toBeNull();
  });

  it("offers no repository source when there is no host to run on", () => {
    mocks.serverInfo = projectServerInfo;
    render(projectButton(null, []));
    fireEvent.click(screen.getByRole("button", { name: "New project" }));

    expect(screen.getByLabelText("Run on")).toHaveTextContent("No host available");
    expect(screen.queryByRole("radio", { name: "Repository" })).toBeNull();
    expect(screen.queryByLabelText("Repository URL")).toBeNull();
  });

  it.each([
    ["an older server omits the feature", {}],
    ["the feature is turned off", { project_repository_creation: false }],
  ])("keeps the folder-only dialog when %s", (_label, features) => {
    mocks.serverInfo = { managed_sandboxes_enabled: true, sandbox_providers: ["modal"], features };
    renderButton([laptop]);

    expect(screen.queryByLabelText("Run on")).toBeNull();
    expect(screen.queryByRole("radio", { name: "Repository" })).toBeNull();
    expect(screen.getByRole("button", { name: /Working directory/ })).toBeInTheDocument();
  });
});

describe("New project… in the QuickPick ⌘K palette", () => {
  const paletteButton = (inPalette: boolean) => (
    <QueryClientProvider client={new QueryClient()}>
      <TooltipProvider>
        <NewProjectButton
          onCreated={vi.fn()}
          hostId="host_1"
          hosts={[]}
          hostsLoading={false}
          inPalette={inPalette}
        />
      </TooltipProvider>
    </QueryClientProvider>
  );

  beforeEach(() => {
    mocks.serverInfo = { features: { quick_pick_palette: true } };
    usePaletteCommandsStore.setState({ groups: {} });
  });

  it("opens the same fresh dialog as the button, once the palette has closed", () => {
    render(paletteButton(true));
    const command = registeredPaletteCommands().find(
      (candidate) => candidate.label === "New project…",
    );
    expect(command?.movesFocus).toBe(true);
    act(() => command!.run());
    const name = screen.getByPlaceholderText("Project name…");
    fireEvent.change(name, { target: { value: "Draft" } });
    fireEvent.keyDown(name, { key: "Escape" });
    act(() => command!.run());
    expect(screen.getByPlaceholderText("Project name…")).toHaveValue("");
  });

  it("keeps the sidebar's command while Canvas's own button mounts and unmounts", () => {
    const sidebar = render(paletteButton(true));
    const offered = () =>
      registeredPaletteCommands().filter((command) => command.label === "New project…").length;
    expect(offered()).toBe(1);
    // Canvas renders its own New project button, which doesn't offer the command.
    const canvas = render(paletteButton(false));
    expect(offered()).toBe(1);
    canvas.unmount();
    expect(offered()).toBe(1);
    sidebar.unmount();
    expect(offered()).toBe(0);
  });

  it("is offered only by the button that asks, and only with the flag on", () => {
    render(paletteButton(false));
    expect(registeredPaletteCommands()).toEqual([]);
    mocks.serverInfo = { features: {} };
    render(paletteButton(true));
    expect(registeredPaletteCommands()).toEqual([]);
  });
});

describe("Factory during project creation", () => {
  it.each([
    { label: "Cursor", modesSaved: false },
    { label: "Cursor", modesSaved: true },
    { label: "Devin", modesSaved: false },
    { label: "Devin", modesSaved: true },
  ])(
    "blocks creating a Factory project whose Lead cannot start on $label (modes saved: $modesSaved)",
    async ({ label, modesSaved }) => {
      mocks.serverInfo = {
        features: { factory: true },
        factory_project_runtime_validation: true,
        factory_project_permission_modes: modesSaved,
      };
      renderButton();
      chooseName();
      const picker = screen.getByTestId("new-project-agent");
      await userEvent.click(
        within(picker).getByRole("button", { name: /No default|Claude Code|Codex|Cursor|Devin/ }),
      );
      if (label === "Devin") {
        const more = screen.getByTestId("new-chat-landing-harness-more");
        fireEvent.click(more);
        fireEvent.keyDown(more, { key: "ArrowRight" });
      }
      await userEvent.click(
        await screen.findByTestId(`new-chat-landing-agent-ag_${label.toLowerCase()}`),
      );
      const startLead = vi.fn();
      vi.stubGlobal(
        "fetch",
        vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
          const { pathname } = new URL(String(input), "http://localhost");
          if (init?.method === "POST" && pathname.endsWith("/identities/orchestrator/session")) {
            startLead();
            const createdAgent = mocks.createProject.mock.calls.at(-1)?.[0].config?.agent_id;
            if (createdAgent !== "ag_codex") {
              return Response.json(
                { detail: "This harness has no explicit approval-asking default" },
                { status: 400 },
              );
            }
            return Response.json({ session_id: "conv_lead", created: true });
          }
          return Response.json({ data: [] });
        }),
      );
      fireEvent.click(screen.getByTestId("new-project-confirm"));
      expect(await screen.findByRole("alert")).toHaveTextContent(
        modesSaved
          ? new RegExp(`A project’s Lead on ${label} needs the .+ permission mode`)
          : `A project’s Lead can’t run on ${label} yet. Choose a Claude or Codex agent.`,
      );
      expect(mocks.createProject).not.toHaveBeenCalled();
      expect(mocks.createDirectory).not.toHaveBeenCalled();
      expect(mocks.setFactoryEnabled).not.toHaveBeenCalled();
      expect(startLead).not.toHaveBeenCalled();
      expect(mocks.onCreated).not.toHaveBeenCalled();

      await userEvent.click(
        within(picker).getByRole("button", { name: /No default|Claude Code|Codex|Cursor|Devin/ }),
      );
      await userEvent.click(await screen.findByTestId("new-chat-landing-agent-ag_codex"));
      fireEvent.click(screen.getByTestId("new-project-confirm"));
      await waitFor(() => expect(mocks.onCreated).toHaveBeenCalled());
      expect(startLead).toHaveBeenCalledTimes(1);
    },
  );

  it.each([true, false])(
    "saves the picked Codex agent only with Factory on (%s)",
    async (factory) => {
      offerFactory();
      const picker = screen.getByTestId("new-project-agent");
      await userEvent.click(
        within(picker).getByRole("button", { name: /No default|Claude Code|Codex|Cursor|Devin/ }),
      );
      await userEvent.click(await screen.findByTestId("new-chat-landing-agent-ag_codex"));
      expect(
        within(picker).getByRole("button", { name: /No default|Claude Code|Codex|Cursor|Devin/ }),
      ).toHaveTextContent("Codex");
      const milestones: string[] = [];
      let createdConfig: Record<string, unknown> | undefined;
      mocks.createProject.mockImplementationOnce((input, options) => {
        createdConfig = input.config;
        milestones.push("saved");
        options.onSuccess({ id: "new-project", name: input.name, config: input.config });
      });
      mocks.setFactoryEnabled.mockImplementationOnce(async () => {
        milestones.push("enabled");
        return { enabled: true };
      });
      vi.stubGlobal(
        "fetch",
        vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
          const { pathname } = new URL(String(input), "http://localhost");
          if (init?.method === "POST" && pathname.endsWith("/identities/orchestrator/session")) {
            expect(createdConfig?.agent_id).toBe("ag_codex");
            milestones.push("started");
            return Response.json({
              identity_id: "orchestrator",
              session_id: "conv_lead",
              created: true,
            });
          }
          return Response.json({ data: [] });
        }),
      );
      if (!factory) {
        fireEvent.click(screen.getByRole("switch", { name: "Factory" }));
        expect(screen.queryByTestId("new-project-agent")).toBeNull();
      }
      fireEvent.click(screen.getByTestId("new-project-confirm"));
      await waitFor(() => expect(mocks.onCreated).toHaveBeenCalled());
      expect(createdConfig).toEqual({
        host_id: "host_1",
        workspace: "/work/repo",
        ...(factory && { agent_id: "ag_codex" }),
      });
      expect(milestones).toEqual(factory ? ["saved", "enabled", "started"] : ["saved"]);
      if (!factory) expect(mocks.setFactoryEnabled).not.toHaveBeenCalled();
    },
  );

  function chooseName() {
    fireEvent.change(screen.getByPlaceholderText("Project name…"), {
      target: { value: "Garden" },
    });
  }

  function offerFactory(client?: QueryClient) {
    mocks.serverInfo = {
      features: { factory: true },
      factory_project_runtime_validation: true,
    };
    renderButton([], false, client);
    chooseName();
    chooseWorkspace();
  }

  function chooseWorkspace() {
    if (screen.queryByTestId("new-project-workspace") === null) {
      fireEvent.click(screen.getByRole("button", { name: /Working directory/ }));
    }
    const fromName = screen.getByRole("checkbox", {
      name: "Create a folder using the project name",
    });
    if (fromName.getAttribute("aria-checked") === "true") fireEvent.click(fromName);
    fireEvent.click(screen.getByRole("button", { name: "Working directory: Not selected" }));
    fireEvent.click(screen.getByRole("button", { name: "Select test folder" }));
  }

  it("offers the settings toggle and copy, defaulting to on while the flag is enabled", () => {
    offerFactory();
    expect(screen.getByRole("switch", { name: "Factory" })).toBeChecked();
    expect(
      screen.getByText("A ticket board where a team of agents collaborate on your tickets."),
    ).toBeVisible();
    expect(mocks.getFactorySettings).not.toHaveBeenCalled();
    expect(mocks.setFactoryEnabled).not.toHaveBeenCalled();
  });

  it("lets a newly picked host enable Factory before anything is saved", async () => {
    mocks.serverInfo = {
      ...projectServerInfo,
      features: { ...projectServerInfo.features, factory: true },
    };
    render(projectButton(null, [laptop, desktop]));
    fireEvent.click(screen.getByRole("button", { name: "New project" }));
    const factory = screen.getByRole("switch", { name: "Factory" });
    fireEvent.click(factory);
    expect(factory).not.toBeChecked();

    fireEvent.pointerDown(screen.getByRole("combobox", { name: "Run on" }), {
      button: 0,
      pointerType: "mouse",
    });
    fireEvent.click(screen.getByRole("option", { name: "Desktop" }));

    expect(screen.getByRole("combobox", { name: "Run on" })).toHaveTextContent("Desktop");
    expect(factory).toBeEnabled();
    fireEvent.click(factory);
    expect(factory).toBeChecked();
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Working directory (required)" })).toBeVisible(),
    );
    expect(mocks.createProject).not.toHaveBeenCalled();
    expect(mocks.createDirectory).not.toHaveBeenCalled();
    expect(mocks.setFactoryEnabled).not.toHaveBeenCalled();
  });

  it("opens a connected-host working directory whenever Factory makes it required", async () => {
    mocks.serverInfo = {
      ...projectServerInfo,
      features: { ...projectServerInfo.features, factory: true },
    };
    renderButton([laptop]);

    const workingDirectory = screen.getByRole("button", {
      name: "Working directory (required)",
    });
    const factory = screen.getByRole("switch", { name: "Factory" });
    expect(workingDirectory).toHaveTextContent("Working directory (required)");
    expect(
      screen.getByRole("checkbox", { name: "Create a folder using the project name" }),
    ).toBeChecked();

    fireEvent.click(workingDirectory);
    expect(
      screen.queryByRole("checkbox", { name: "Create a folder using the project name" }),
    ).toBeNull();

    fireEvent.click(factory);
    expect(workingDirectory).toHaveTextContent("Working directory (optional)");
    chooseWorkspace();

    fireEvent.click(factory);
    expect(workingDirectory).toHaveTextContent("Working directory (required)");
    // A folder picked with Factory off is kept when Factory turns on.
    expect(
      screen.getByRole("checkbox", { name: "Create a folder using the project name" }),
    ).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Working directory: /work/repo" })).toBeVisible();
    expect(
      screen.getByRole("checkbox", { name: "Create a folder using the project name" }),
    ).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "New project" })).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "New project" }));
    expect(
      screen.getByRole("checkbox", { name: "Create a folder using the project name" }),
    ).toBeVisible();
  });

  it("turns Factory on once after the project is created", async () => {
    offerFactory();
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    await waitFor(() =>
      expect(mocks.onCreated).toHaveBeenCalledWith("Garden", { id: "new-project", factory: true }),
    );
    expect(mocks.createProject).toHaveBeenCalledTimes(1);
    expect(mocks.createProject).toHaveBeenCalledWith(
      expect.objectContaining({
        config: { host_id: "host_1", workspace: "/work/repo" },
        factoryEnabled: true,
      }),
      expect.any(Object),
    );
    expect(mocks.setFactoryEnabled).toHaveBeenCalledExactlyOnceWith("new-project", true);
    expect(screen.queryByRole("dialog", { name: "New project" })).toBeNull();
  });

  it.each([
    { outcome: "starts", startStatus: 200, sessionId: "conv_lead" },
    { outcome: "starts on retry", startStatus: 200, sessionId: "conv_lead", retry: true },
    { outcome: "only appears in the roster", startStatus: 200, sessionId: undefined },
    { outcome: "cannot start without a host", startStatus: 400 },
  ])(
    "uses the confirmed project and keeps Factory on when the Lead $outcome",
    async ({ startStatus, sessionId, retry }) => {
      const requests: string[] = [];
      vi.stubGlobal(
        "fetch",
        vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
          const { pathname } = new URL(String(input), "http://localhost");
          const method = init?.method ?? "GET";
          requests.push(`${method} ${pathname}`);
          if (
            method === "POST" &&
            pathname === "/v1/projects/new-project/identities/orchestrator/session"
          ) {
            if (retry && requests.length === 1)
              return Response.json(
                {
                  error: {
                    code: "runner_unavailable",
                    message: "The role session is still starting.",
                  },
                },
                { status: 503 },
              );
            const reply =
              startStatus === 200
                ? { identity_id: "orchestrator", session_id: sessionId, created: true }
                : {
                    error: {
                      code: "factory_role_agent_required",
                      message: "Connect a host to start the Lead",
                    },
                  };
            return new Response(JSON.stringify(reply), { status: startStatus });
          }
          return new Response(
            JSON.stringify({ error: { code: "not_found", message: "Not found." } }),
            {
              status: 404,
            },
          );
        }),
      );
      const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
      const identitiesKey = factoryKeys.identities("new-project");
      queryClient.setQueryData(identitiesKey, {
        data: [{ is_lead: true, active_session_id: "conv_cached" }],
        has_more: false,
      });
      offerFactory(queryClient);
      fireEvent.click(screen.getByTestId("new-project-confirm"));
      await waitFor(() =>
        expect(mocks.onCreated).toHaveBeenCalledWith("Garden", {
          id: "new-project",
          factory: true,
          leadSessionId: startStatus === 200 ? (sessionId ?? "conv_cached") : undefined,
        }),
      );
      expect(mocks.setFactoryEnabled).toHaveBeenCalledExactlyOnceWith("new-project", true);
      await waitFor(() =>
        expect(requests).toContain("POST /v1/projects/new-project/identities/orchestrator/session"),
      );
      expect(requests.filter((request) => request.startsWith("POST"))).toHaveLength(retry ? 2 : 1);
      if (retry) {
        const [name, created] = mocks.onCreated.mock.calls[0];
        expect(projectLeadLandingPath(name, created.id, created.leadSessionId, true)).toBe(
          "/c/conv_lead",
        );
      }
      // A started Lead marks the identities list stale so the Team panel refetches it.
      await waitFor(() =>
        expect(queryClient.getQueryState(identitiesKey)?.isInvalidated).toBe(startStatus === 200),
      );
      expect(screen.queryByRole("alert")).toBeNull();
      expect(screen.queryByRole("dialog", { name: "New project" })).toBeNull();
    },
  );

  it("keeps the legacy create body when the server lacks create-time validation", async () => {
    mocks.serverInfo = { features: { factory: true } };
    renderButton([laptop]);
    chooseName();
    chooseWorkspace();
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    await waitFor(() =>
      expect(mocks.onCreated).toHaveBeenCalledWith("Garden", { id: "new-project", factory: true }),
    );
    expect(mocks.createProject).toHaveBeenCalledWith(
      expect.not.objectContaining({ factoryEnabled: true }),
      expect.any(Object),
    );
    expect(mocks.setFactoryEnabled).toHaveBeenCalledExactlyOnceWith("new-project", true);
  });

  it("keeps Factory recovery when the palette command reopens a pending or failed setup", async () => {
    let rejectSetup!: (error: Error) => void;
    mocks.setFactoryEnabled.mockImplementationOnce(
      () =>
        new Promise((_resolve, reject) => {
          rejectSetup = reject;
        }),
    );
    usePaletteCommandsStore.setState({ groups: {} });
    mocks.serverInfo = {
      features: { factory: true, quick_pick_palette: true },
      factory_project_runtime_validation: true,
    };
    renderButton([], true);
    chooseName();
    chooseWorkspace();
    const command = registeredPaletteCommands().find((candidate) => candidate.id === "project.new");
    expect(command).toBeDefined();
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    expect(mocks.setFactoryEnabled).toHaveBeenCalledExactlyOnceWith("new-project", true);

    act(() => command!.run());
    await act(async () => rejectSetup(new Error("Unavailable")));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The project was created, but Factory setup could not be confirmed.",
    );
    act(() => command!.run());
    expect(screen.getByRole("alert")).toBeVisible();
    expect(screen.getByPlaceholderText("Project name…")).toHaveValue("Garden");
    expect(screen.getByPlaceholderText("Project name…")).toBeDisabled();
    expect(mocks.onCreated).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Retry Factory setup" }));
    await waitFor(() =>
      expect(mocks.onCreated).toHaveBeenCalledExactlyOnceWith("Garden", {
        id: "new-project",
        factory: true,
      }),
    );
    expect(mocks.setFactoryEnabled).toHaveBeenCalledTimes(2);
    expect(mocks.setFactoryEnabled).toHaveBeenNthCalledWith(2, "new-project", true);
    expect(mocks.createProject).toHaveBeenCalledTimes(1);

    act(() => command!.run());
    expect(screen.getByPlaceholderText("Project name…")).toHaveValue("");
    expect(screen.getByTestId("new-project-confirm")).toHaveTextContent("Create");
  });

  it.each(["rejected", "unconfirmed"])(
    "keeps the created project and retries a %s opt-in without creating another",
    async (failure) => {
      if (failure === "rejected") {
        mocks.setFactoryEnabled.mockRejectedValueOnce(new Error("Unavailable"));
      } else {
        mocks.setFactoryEnabled.mockResolvedValueOnce({ enabled: false });
      }
      offerFactory();
      fireEvent.click(screen.getByTestId("new-project-confirm"));
      expect(await screen.findByRole("alert")).toHaveTextContent(
        "The project was created, but Factory setup could not be confirmed.",
      );
      expect(screen.getByRole("alert")).not.toHaveTextContent("Unavailable");
      expect(screen.getByRole("dialog", { name: "New project" })).toBeVisible();
      expect(screen.getByPlaceholderText("Project name…")).toBeDisabled();
      expect(mocks.onCreated).not.toHaveBeenCalled();
      fireEvent.click(screen.getByRole("button", { name: "Retry Factory setup" }));
      await waitFor(() =>
        expect(mocks.onCreated).toHaveBeenCalledExactlyOnceWith("Garden", {
          id: "new-project",
          factory: true,
        }),
      );
      expect(mocks.setFactoryEnabled).toHaveBeenCalledTimes(2);
      expect(mocks.setFactoryEnabled).toHaveBeenNthCalledWith(2, "new-project", true);
      expect(mocks.createProject).toHaveBeenCalledTimes(1);
      expect(screen.queryByRole("dialog", { name: "New project" })).toBeNull();
    },
  );

  it("shows known Factory runtime guidance without exposing other setup errors", async () => {
    mocks.setFactoryEnabled.mockRejectedValueOnce(
      new Error("workspace must be an absolute path starting with /"),
    );
    offerFactory();
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Choose an absolute working directory on the selected host.",
    );
  });

  it.each(["unchanged", "cleared"])(
    "keeps the dialog open while creating a project that will opt in (%s draft)",
    async (draft) => {
      let saved!: () => void;
      mocks.createProject.mockImplementationOnce(
        (
          _input: unknown,
          options: {
            onSuccess: (project: {
              id: string;
              name: string;
              config: Record<string, unknown>;
            }) => void;
          },
        ) => {
          saved = () =>
            options.onSuccess({
              id: "new-project",
              name: "Garden",
              config: {},
            });
        },
      );
      mocks.setFactoryEnabled.mockRejectedValueOnce(new Error("Unavailable"));
      usePaletteCommandsStore.setState({ groups: {} });
      mocks.serverInfo = {
        ...projectServerInfo,
        features: { ...projectServerInfo.features, factory: true, quick_pick_palette: true },
      };
      const { rerenderHost } = renderButton([laptop, desktop], true);
      chooseName();
      chooseWorkspace();
      fireEvent.click(screen.getByTestId("new-project-confirm"));
      // A draft edit queued before the pending state renders must not disable recovery.
      if (draft === "cleared") {
        fireEvent.change(screen.getByPlaceholderText("Project name…"), { target: { value: "" } });
      }
      mocks.projectPending = true;
      rerenderHost("host_2");
      expect(screen.getByPlaceholderText("Project name…")).toBeDisabled();
      const runOn = screen.getByRole("combobox", { name: "Run on" });
      expect(runOn).toBeDisabled();
      fireEvent.pointerDown(runOn, { button: 0, pointerType: "mouse", ctrlKey: false });
      expect(screen.queryByRole("listbox")).toBeNull();
      expect(runOn).toHaveTextContent("Laptop");
      expect(screen.getByRole("radio", { name: "Folder" })).toBeDisabled();
      expect(screen.getByRole("radio", { name: "Repository" })).toBeDisabled();
      expect(screen.getByRole("radio", { name: "Folder" })).toBeChecked();
      expect(screen.getByRole("switch", { name: "Factory" })).toBeDisabled();
      expect(screen.getByRole("switch", { name: "Factory" })).toBeChecked();
      fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
      expect(screen.getByRole("dialog", { name: "New project" })).toBeVisible();
      const command = registeredPaletteCommands().find(
        (candidate) => candidate.id === "project.new",
      );
      expect(command).toBeDefined();
      act(() => command!.run());
      await act(async () => saved());
      mocks.projectPending = false;
      rerenderHost("host_2");
      expect(mocks.setFactoryEnabled).toHaveBeenCalledExactlyOnceWith("new-project", true);
      expect(await screen.findByRole("alert")).toHaveTextContent(
        "The project was created, but Factory setup could not be confirmed.",
      );
      expect(screen.getByPlaceholderText("Project name…")).toHaveValue(
        draft === "cleared" ? "" : "Garden",
      );
      expect(screen.getByRole("button", { name: "Retry Factory setup" })).toBeEnabled();
      fireEvent.click(screen.getByRole("button", { name: "Retry Factory setup" }));
      await waitFor(() =>
        expect(mocks.onCreated).toHaveBeenCalledExactlyOnceWith("Garden", {
          id: "new-project",
          factory: true,
        }),
      );
      expect(mocks.setFactoryEnabled).toHaveBeenCalledTimes(2);
      expect(mocks.setFactoryEnabled).toHaveBeenNthCalledWith(2, "new-project", true);
      expect(mocks.createProject).toHaveBeenCalledTimes(1);
      expect(screen.queryByRole("dialog", { name: "New project" })).toBeNull();
    },
  );

  it.each(["confirmed", "rejected"])(
    "waits for the opt-in before closing and blocks duplicate attempts (%s)",
    async (outcome) => {
      let confirm!: (value: { enabled: boolean }) => void;
      let rejectSetup!: (error: Error) => void;
      mocks.setFactoryEnabled.mockImplementationOnce(
        () =>
          new Promise((resolve, reject) => {
            confirm = resolve;
            rejectSetup = reject;
          }),
      );
      mocks.serverInfo = {
        ...projectServerInfo,
        features: { ...projectServerInfo.features, factory: true },
      };
      renderButton([laptop, desktop]);
      chooseName();
      chooseWorkspace();
      const runOn = screen.getByRole("combobox", { name: "Run on" });
      expect(runOn).toHaveTextContent("Laptop");
      fireEvent.click(screen.getByTestId("new-project-confirm"));
      expect(screen.getByRole("dialog", { name: "New project" })).toBeVisible();
      expect(screen.getByTestId("new-project-confirm")).toBeDisabled();
      expect(screen.getAllByRole("button", { name: "Close" })[0]).toBeDisabled();
      fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
      fireEvent.click(screen.getByTestId("new-project-confirm"));
      expect(mocks.onCreated).not.toHaveBeenCalled();
      expect(mocks.setFactoryEnabled).toHaveBeenCalledTimes(1);
      fireEvent.pointerDown(runOn, { button: 0, pointerType: "mouse", ctrlKey: false });
      expect(screen.queryByRole("listbox")).toBeNull();
      expect(screen.queryByRole("option", { name: "Desktop" })).toBeNull();
      expect(runOn).toHaveTextContent("Laptop");

      if (outcome === "confirmed") {
        await act(async () => confirm({ enabled: true }));
        expect(mocks.onCreated).toHaveBeenCalledExactlyOnceWith("Garden", {
          id: "new-project",
          factory: true,
        });
        expect(screen.queryByRole("dialog", { name: "New project" })).toBeNull();
      } else {
        await act(async () => rejectSetup(new Error("Unavailable")));
        expect(await screen.findByRole("alert")).toHaveTextContent(
          "The project was created, but Factory setup could not be confirmed.",
        );
        expect(screen.getByRole("button", { name: "Retry Factory setup" })).toBeEnabled();
        expect(mocks.onCreated).not.toHaveBeenCalled();
        fireEvent.pointerDown(runOn, { button: 0, pointerType: "mouse", ctrlKey: false });
        expect(screen.queryByRole("listbox")).toBeNull();
      }
      expect(mocks.setFactoryEnabled).toHaveBeenCalledExactlyOnceWith("new-project", true);
      expect(mocks.createProject).toHaveBeenCalledTimes(1);
      expect(mocks.cloneRepository).not.toHaveBeenCalled();
    },
  );

  it("creates normally without a Factory request when the toggle is turned off", async () => {
    offerFactory();
    fireEvent.click(screen.getByRole("switch", { name: "Factory" }));
    expect(screen.getByRole("switch", { name: "Factory" })).not.toBeChecked();
    expect(
      screen.getByText("A ticket board where a team of agents collaborate on your tickets."),
    ).toBeVisible();
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    await waitFor(() =>
      expect(mocks.onCreated).toHaveBeenCalledWith("Garden", { id: "new-project", factory: false }),
    );
    expect(mocks.setFactoryEnabled).not.toHaveBeenCalled();
    expect(mocks.getFactorySettings).not.toHaveBeenCalled();
  });

  it.each([
    ["an explicitly selected host", [laptop, desktop], true],
    ["the visible default host", [laptop], false],
  ] as const)(
    "gives a host-only Factory project a new folder with %s",
    async (_case, hosts, selectDesktop) => {
      mocks.serverInfo = {
        ...projectServerInfo,
        features: { ...projectServerInfo.features, factory: true },
      };
      renderButton([...hosts]);
      chooseName();
      if (selectDesktop) {
        fireEvent.pointerDown(screen.getByRole("combobox", { name: "Run on" }), {
          button: 0,
          pointerType: "mouse",
        });
        fireEvent.click(screen.getByRole("option", { name: "Desktop" }));
      }
      expect(screen.getByTestId("new-project-workspace")).toHaveTextContent(
        "~/omnigent-projects/garden",
      );
      fireEvent.click(screen.getByTestId("new-project-confirm"));

      const host = selectDesktop ? desktop.host_id : laptop.host_id;
      await waitFor(() =>
        expect(mocks.createProject).toHaveBeenCalledWith(
          expect.objectContaining({ config: { host_id: host, workspace: "/Users/me/Garden" } }),
          expect.anything(),
        ),
      );
      expect(mocks.createDirectory).toHaveBeenCalledWith({
        hostId: host,
        path: "~/omnigent-projects/garden",
      });
    },
  );

  it("does not expose an unrelated project error that mentions a host path", () => {
    mocks.projectError = new Error("Internal host path /private/service-state");
    renderButton();

    expect(screen.getByRole("alert")).toHaveTextContent(
      "The project couldn’t be created. Try again.",
    );
    expect(screen.getByRole("alert")).not.toHaveTextContent("/private/service-state");
  });

  it("accepts a managed Factory project without a physical host path", async () => {
    mocks.serverInfo = {
      ...projectServerInfo,
      features: { ...projectServerInfo.features, factory: true },
    };
    renderButton([]);
    chooseName();
    fireEvent.pointerDown(screen.getByRole("combobox", { name: "Run on" }), {
      button: 0,
      pointerType: "mouse",
    });
    fireEvent.click(screen.getByRole("option", { name: "Modal Sandbox" }));
    fireEvent.click(screen.getByTestId("new-project-confirm"));

    await waitFor(() =>
      expect(mocks.onCreated).toHaveBeenCalledWith("Garden", { id: "new-project", factory: true }),
    );
    expect(mocks.createProject).toHaveBeenCalledWith(
      expect.objectContaining({
        config: expect.objectContaining({ host_id: "__sandbox__" }),
        factoryEnabled: true,
      }),
      expect.any(Object),
    );
  });

  it("starts fresh after the owner closes an unconfirmed Factory setup", async () => {
    mocks.setFactoryEnabled.mockRejectedValueOnce(new Error("Unavailable"));
    offerFactory();
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    await screen.findByRole("alert");
    fireEvent.click(screen.getAllByRole("button", { name: "Close" })[0]);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "New project" }));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByPlaceholderText("Project name…")).toHaveValue("");
    expect(screen.getByPlaceholderText("Project name…")).toBeEnabled();
    expect(screen.getByTestId("new-project-confirm")).toHaveTextContent("Create");
    expect(mocks.createProject).toHaveBeenCalledTimes(1);
  });

  it("leaves creation unchanged and makes no Factory request with the flag off", async () => {
    mocks.serverInfo = { features: { factory: false } };
    renderButton();
    chooseName();
    expect(screen.queryByRole("switch", { name: "Factory" })).toBeNull();
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    await waitFor(() =>
      expect(mocks.onCreated).toHaveBeenCalledExactlyOnceWith("Garden", {
        id: "new-project",
        factory: false,
      }),
    );
    expect(mocks.createProject).toHaveBeenCalledExactlyOnceWith(
      { name: "Garden", config: undefined },
      expect.any(Object),
    );
    expect(mocks.setFactoryEnabled).not.toHaveBeenCalled();
    expect(mocks.getFactorySettings).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog", { name: "New project" })).toBeNull();
  });
});
