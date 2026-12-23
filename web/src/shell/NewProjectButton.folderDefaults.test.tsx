// Guards per-host folder defaults and successful-create memory through the HTTP boundary.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { StrictMode } from "react";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import type * as AvailableAgentsModule from "@/hooks/useAvailableAgents";
import type { Host } from "@/hooks/useHosts";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import {
  readLastProjectWorkspace,
  writeLastProjectWorkspace,
} from "@/lib/projectWorkspacePreferences";
import { NewProjectButton } from "./NewProjectButton";

// The agent picker reads the sidebar catalog, which this dialog-only test does not mount.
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
      ...["cursor", "devin", "kiro", "pi"].map((name) => ({
        id: `ag_${name}`,
        name: `${name}-native-ui`,
        display_name: name === "pi" ? "Pi" : name[0].toUpperCase() + name.slice(1),
        harness: `${name}-native`,
        description: null,
        skills: [],
      })),
    ],
    isPending: false,
    isError: false,
  }),
}));

const hosts = [
  { host_id: "host_1", name: "Laptop", status: "online" },
  { host_id: "host_2", name: "Desktop", status: "online" },
] as Host[];
const folderCheckbox = () =>
  screen.getByRole("checkbox", { name: "Create a folder using the project name" });

function openProject(factory = true) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  // StrictMode, as main.tsx renders, runs state updaters twice in development.
  render(
    <StrictMode>
      <QueryClientProvider client={client}>
        <CapabilitiesProvider
          info={{
            ...FALLBACK_SERVER_INFO,
            features: { factory, project_repository_creation: true },
            factory_project_permission_modes: true,
          }}
        >
          <TooltipProvider>
            <NewProjectButton
              onCreated={() => {}}
              hostId="host_1"
              hosts={hosts}
              hostsLoading={false}
            />
          </TooltipProvider>
        </CapabilitiesProvider>
      </QueryClientProvider>
    </StrictMode>,
  );
  fireEvent.click(screen.getByRole("button", { name: "New project" }));
  fireEvent.change(screen.getByPlaceholderText("Project name…"), {
    target: { value: "Garden" },
  });
}

function chooseHost(name: string) {
  fireEvent.click(screen.getByRole("combobox", { name: "Run on" }));
  fireEvent.click(screen.getByRole("option", { name }));
}

beforeEach(() => localStorage.clear());
afterEach(() => vi.unstubAllGlobals());

describe("NewProjectButton remembered folder defaults", () => {
  it("preselects an existing remembered folder for a Factory project", async () => {
    writeLastProjectWorkspace("host_1", "/home/example/repo");
    const fetch = vi.fn(async (_input: RequestInfo | URL) =>
      Response.json({ data: [], has_more: false }),
    );
    vi.stubGlobal("fetch", fetch);
    openProject(true);

    await waitFor(() =>
      expect(screen.getByTestId("new-project-workspace")).toHaveAccessibleName(
        "Working directory: /home/example/repo",
      ),
    );
    expect(folderCheckbox()).not.toBeChecked();
    expect(fetch.mock.calls.filter(([url]) => String(url).includes("/filesystem/"))).toHaveLength(
      1,
    );
  });

  it("drops the preselected folder when Factory is turned off before create", async () => {
    writeLastProjectWorkspace("host_1", "/home/example/repo");
    let saved: unknown;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).startsWith("/v1/sessions/projects")) return Response.json([]);
        if (String(input) === "/v1/projects" && init?.method === "POST") {
          saved = JSON.parse(String(init.body));
          return Response.json({ id: "project_1", name: "Garden", config: {} });
        }
        return Response.json({ data: [], has_more: false });
      }),
    );
    openProject(true);
    await waitFor(() =>
      expect(screen.getByTestId("new-project-workspace")).toHaveAccessibleName(
        "Working directory: /home/example/repo",
      ),
    );
    fireEvent.click(screen.getByRole("switch", { name: "Factory" }));
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    await waitFor(() => expect(saved).toBeDefined());
    expect(saved).toEqual({ name: "Garden" });
  });

  it("leaves a plain project without a folder even when one is remembered", async () => {
    writeLastProjectWorkspace("host_1", "/home/example/repo");
    const fetch = vi.fn(async (_input: RequestInfo | URL) =>
      Response.json({ data: [], has_more: false }),
    );
    vi.stubGlobal("fetch", fetch);
    openProject(false);
    await waitFor(() => expect(screen.getByTestId("new-project-confirm")).toBeInTheDocument());
    expect(fetch.mock.calls.filter(([url]) => String(url).includes("/filesystem/"))).toHaveLength(
      0,
    );
    expect(screen.queryByText("/home/example/repo")).toBeNull();
  });

  it.each(["none", "missing", "offline", "network"])(
    "keeps the current project-named default when memory is %s",
    async (state) => {
      if (state !== "none") writeLastProjectWorkspace("host_1", "/home/example/repo");
      const requests: string[] = [];
      vi.stubGlobal(
        "fetch",
        vi.fn(async (input: RequestInfo | URL) => {
          const url = String(input);
          if (url.includes("/filesystem/")) {
            requests.push(url);
            if (state === "network") throw new TypeError("Failed to fetch");
            return Response.json({}, { status: state === "missing" ? 404 : 503 });
          }
          return Response.json({ data: [], has_more: false });
        }),
      );
      openProject();
      await act(async () => {});

      expect(folderCheckbox()).toBeChecked();
      expect(screen.getByTestId("new-project-workspace")).toHaveAccessibleName(
        "Working directory: ~/omnigent-projects/garden",
      );
      expect(requests).toHaveLength(state === "none" ? 0 : 1);
      expect(readLastProjectWorkspace("host_1")).toBe(
        state === "none" ? null : "/home/example/repo",
      );
    },
  );

  it("checks once per host per open and reapplies defaults when switching hosts", async () => {
    writeLastProjectWorkspace("host_1", "/home/example/repo");
    writeLastProjectWorkspace("host_2", "/home/example/other");
    const requests: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        if (String(input).includes("/filesystem/")) requests.push(String(input));
        return Response.json({ data: [], has_more: false });
      }),
    );
    openProject();
    await waitFor(() => expect(folderCheckbox()).not.toBeChecked());
    chooseHost("Desktop");
    await waitFor(() =>
      expect(screen.getByTestId("new-project-workspace")).toHaveAccessibleName(
        "Working directory: /home/example/other",
      ),
    );
    chooseHost("Laptop");
    await waitFor(() =>
      expect(screen.getByTestId("new-project-workspace")).toHaveAccessibleName(
        "Working directory: /home/example/repo",
      ),
    );
    expect(requests).toEqual([
      "/v1/hosts/host_1/filesystem/home/example/repo?limit=1",
      "/v1/hosts/host_2/filesystem/home/example/other?limit=1",
    ]);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByRole("button", { name: "New project" }));
    await waitFor(() => expect(requests).toHaveLength(3));
  });

  it("does not replace a checkbox choice when a delayed check finishes", async () => {
    writeLastProjectWorkspace("host_1", "/home/example/repo");
    let finish!: (response: Response) => void;
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL) => {
        if (String(input).includes("/filesystem/"))
          return new Promise<Response>((resolve) => {
            finish = resolve;
          });
        return Promise.resolve(Response.json({ data: [], has_more: false }));
      }),
    );
    openProject();
    fireEvent.click(folderCheckbox());
    await act(async () => finish(Response.json({ data: [], has_more: false })));
    expect(folderCheckbox()).not.toBeChecked();
    expect(screen.getByTestId("new-project-workspace")).toHaveAccessibleName(
      "Working directory: Not selected",
    );
  });

  it("keeps a newer pick when a preselected folder is accepted as is", async () => {
    writeLastProjectWorkspace("host_1", "/home/example/repo");
    let created = false;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).startsWith("/v1/sessions/projects")) return Response.json([]);
        if (String(input) === "/v1/projects" && init?.method === "POST") {
          created = true;
          return Response.json({ id: "project_1", name: "Garden", config: {} });
        }
        return Response.json({ data: [], has_more: false });
      }),
    );
    openProject(true);
    await waitFor(() =>
      expect(screen.getByTestId("new-project-workspace")).toHaveAccessibleName(
        "Working directory: /home/example/repo",
      ),
    );
    // Another tab picks a different folder while this dialog stays open.
    writeLastProjectWorkspace("host_1", "/home/example/other");
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    await waitFor(() => expect(created).toBe(true));
    expect(readLastProjectWorkspace("host_1")).toBe("/home/example/other");
  });

  it("does not remember a folder created for the project's name", async () => {
    let created = false;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).endsWith("/directories")) {
          return Response.json({ path: "/home/example/Garden" });
        }
        if (String(input).startsWith("/v1/sessions/projects")) return Response.json([]);
        if (String(input) === "/v1/projects" && init?.method === "POST") {
          created = true;
          return Response.json({ id: "project_1", name: "Garden", config: {} });
        }
        return Response.json({ data: [], has_more: false });
      }),
    );
    openProject(true);
    // A Factory project starts with the project-named folder checked.
    expect(folderCheckbox()).toBeChecked();
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    await waitFor(() => expect(created).toBe(true));
    expect(readLastProjectWorkspace("host_1")).toBeNull();
  });

  it("remembers a browsed existing folder after a successful create", async () => {
    let saved: unknown;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input).startsWith("/v1/sessions/projects")) return Response.json([]);
        if (String(input) === "/v1/projects" && init?.method === "POST") {
          saved = JSON.parse(String(init.body));
          return Response.json({ id: "project_1", name: "Garden", config: {} });
        }
        return Response.json({ data: [], has_more: false });
      }),
    );
    openProject(true);
    fireEvent.click(folderCheckbox());
    fireEvent.click(screen.getByTestId("new-project-workspace"));
    const path = screen.getByRole("textbox", { name: "Current folder path" });
    fireEvent.change(path, { target: { value: "/home/example/repo" } });
    fireEvent.keyDown(path, { key: "Enter" });
    await waitFor(() => expect(screen.getByRole("button", { name: "Confirm" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    await waitFor(() => expect(readLastProjectWorkspace("host_1")).toBe("/home/example/repo"));
    expect(saved).toMatchObject({
      name: "Garden",
      config: { host_id: "host_1", workspace: "/home/example/repo" },
    });
  });
});

async function chooseAgent(name: string) {
  await userEvent.click(
    within(screen.getByTestId("new-project-agent")).getByRole("button", {
      name: /No default|Claude Code|Codex|Cursor|Devin|Kiro|Pi/,
    }),
  );
  const item = `new-chat-landing-agent-ag_${name}`;
  if (!screen.queryByTestId(item)) {
    const more = screen.getByTestId("new-chat-landing-harness-more");
    fireEvent.click(more);
    fireEvent.keyDown(more, { key: "ArrowRight" });
  }
  await userEvent.click(await screen.findByTestId(item));
}

function chooseDefault(field: string, label: string) {
  fireEvent.pointerDown(screen.getByTestId(`new-project-${field}`), {
    button: 0,
    pointerType: "mouse",
  });
  fireEvent.click(screen.getByRole("option", { name: label }));
}

function factoryRequests(onCreate?: (body: unknown) => void) {
  return async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.startsWith("/v1/sessions/projects")) return Response.json([]);
    if (url === "/v1/harnesses")
      return Response.json({ data: [], factory_role_modes: { "pi-native": "ask" } });
    if (url.endsWith("/model-options")) return Response.json({ models: [] });
    if (url.endsWith("/directories")) return Response.json({ path: "/home/example/garden" });
    if (url === "/v1/projects" && init?.method === "POST") {
      onCreate?.(JSON.parse(String(init.body)));
      return Response.json({ id: "project_1", name: "Garden", config: {} });
    }
    return Response.json({ data: [], has_more: false, enabled: true });
  };
}

describe("Factory project shared agent defaults", () => {
  it.each([
    ["claude", true, true, true],
    ["codex", true, true, true],
    ["cursor", true, false, true],
    ["devin", false, false, true],
    ["pi", true, true, true],
    ["kiro", false, false, false],
  ])("shows the supported fields for %s", async (agent, model, effort, permission) => {
    vi.stubGlobal("fetch", vi.fn(factoryRequests()));
    openProject();
    expect(screen.queryByTestId("new-project-model")).toBeNull();
    expect(screen.queryByTestId("new-project-effort")).toBeNull();
    expect(screen.queryByTestId("new-project-permission-mode")).toBeNull();
    await chooseAgent(String(agent));
    await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
    expect(Boolean(screen.queryByTestId("new-project-model"))).toBe(model);
    expect(Boolean(screen.queryByTestId("new-project-effort"))).toBe(effort);
    expect(Boolean(screen.queryByTestId("new-project-permission-mode"))).toBe(permission);
    expect(screen.getByTestId("new-project-agent-icon")).toBeInTheDocument();
    if (model && agent !== "claude") {
      expect(screen.getByTestId("new-project-model")).toBeDisabled();
      expect(
        screen.getByText(/No model catalog available — connect a host to choose from its models/),
      ).toBeInTheDocument();
      expect(screen.queryByText(/pick a Host default/)).toBeNull();
    }
  });

  it("saves all selected launch defaults through project creation", async () => {
    let saved: unknown;
    vi.stubGlobal(
      "fetch",
      vi.fn(
        factoryRequests((body) => {
          saved = body;
        }),
      ),
    );
    openProject();
    await chooseAgent("claude");
    chooseDefault("model", "Opus");
    chooseDefault("effort", "High");
    chooseDefault("permission-mode", "Plan");
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    await waitFor(() => expect(saved).toBeDefined());
    expect(saved).toMatchObject({
      config: {
        agent_id: "ag_claude",
        model: "opus",
        effort: "high",
        harness: "claude-native",
        permission_mode: "plan",
      },
    });
  });

  it("uses the host model catalog and saves its model-specific effort", async () => {
    let saved: unknown;
    const fallback = factoryRequests((body) => {
      saved = body;
    });
    const fetch = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      if (String(input).includes("/codex-native/model-options"))
        return Promise.resolve(
          Response.json({
            models: [
              {
                id: "example-large",
                displayName: "Example large",
                isDefault: true,
                supportedReasoningEfforts: [
                  { reasoningEffort: "low" },
                  { reasoningEffort: "high" },
                ],
              },
              {
                id: "example-small",
                displayName: "Example small",
                supportedReasoningEfforts: [{ reasoningEffort: "low" }],
              },
            ],
          }),
        );
      return fallback(input, init);
    });
    vi.stubGlobal("fetch", fetch);
    openProject();
    await chooseAgent("codex");
    await waitFor(() => expect(screen.getByTestId("new-project-model")).toBeEnabled());
    chooseDefault("model", "Example large");
    chooseDefault("effort", "High");
    chooseDefault("model", "Example small");
    expect(screen.getByTestId("new-project-effort")).toHaveTextContent("No default");
    chooseDefault("effort", "Low");
    chooseDefault("permission-mode", "Ask for approval");
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    await waitFor(() => expect(saved).toBeDefined());
    expect(saved).toMatchObject({
      config: {
        agent_id: "ag_codex",
        model: "example-small",
        effort: "low",
        harness: "codex-native",
        permission_mode: "ask-for-approval",
      },
    });
    await waitFor(() =>
      expect(
        fetch.mock.calls.some(([input]) =>
          String(input).endsWith("/identities/orchestrator/session"),
        ),
      ).toBe(true),
    );
    const create = fetch.mock.calls.findIndex(
      ([input, init]) => String(input) === "/v1/projects" && init?.method === "POST",
    );
    const enable = fetch.mock.calls.findIndex(
      ([input, init]) => String(input).endsWith("/factory") && init?.method === "PUT",
    );
    const startLead = fetch.mock.calls.findIndex(([input]) =>
      String(input).endsWith("/identities/orchestrator/session"),
    );
    expect(create).toBeGreaterThanOrEqual(0);
    expect(enable).toBeGreaterThan(create);
    expect(startLead).toBeGreaterThan(enable);
  });

  it.each(["codex", "kiro"])("requires repair after Claude Plan changes to %s", async (agent) => {
    let saved: { config: Record<string, unknown> } | undefined;
    const fetch = vi.fn(
      factoryRequests((body) => {
        saved = body as typeof saved;
      }),
    );
    vi.stubGlobal("fetch", fetch);
    openProject();
    await chooseAgent("claude");
    chooseDefault("permission-mode", "Plan");
    await chooseAgent(agent);
    if (agent === "codex") {
      expect(screen.getByTestId("new-project-permission-mode")).toHaveTextContent("Unavailable");
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Choose a permission mode for this agent",
      );
    } else {
      expect(screen.queryByTestId("new-project-permission-mode")).toBeNull();
      expect(screen.getByRole("alert")).toHaveTextContent(
        "This agent doesn't use a permission mode. Clear the previous choice to continue.",
      );
      expect(screen.queryByText(/Choose a permission mode for this agent/)).toBeNull();
    }
    expect(screen.getByTestId("new-project-confirm")).toBeDisabled();
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    fireEvent.keyDown(screen.getByPlaceholderText("Project name…"), { key: "Enter" });
    expect(saved).toBeUndefined();
    expect(fetch.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
    if (agent === "codex") {
      chooseDefault("permission-mode", "Read Only");
      expect(screen.getByTestId("new-project-permission-mode")).toHaveTextContent("Read Only");
    } else {
      fireEvent.click(screen.getByRole("button", { name: /^Clear saved permission mode$/ }));
      expect(screen.queryByRole("alert")).toBeNull();
      await chooseAgent("claude");
      expect(screen.getByTestId("new-project-permission-mode")).toHaveTextContent(
        "Agent / harness default",
      );
    }
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByTestId("new-project-confirm")).toBeEnabled();
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    await waitFor(() => expect(saved).toBeDefined());
    expect(saved?.config).toMatchObject({ agent_id: agent === "codex" ? "ag_codex" : "ag_claude" });
    if (agent === "codex") {
      expect(saved?.config).toMatchObject({
        harness: "codex-native",
        permission_mode: "read-only",
      });
    } else {
      expect(saved?.config).not.toHaveProperty("permission_mode");
      expect(saved?.config).not.toHaveProperty("harness");
    }
  });

  it("resets model and effort on agent changes and clears the selected agent", async () => {
    vi.stubGlobal("fetch", vi.fn(factoryRequests()));
    openProject();
    await chooseAgent("claude");
    chooseDefault("model", "Opus");
    chooseDefault("effort", "High");
    await chooseAgent("codex");
    await chooseAgent("claude");
    expect(screen.getByTestId("new-project-model")).toHaveTextContent("No default");
    expect(screen.getByTestId("new-project-effort")).toHaveTextContent("No default");
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(screen.queryByTestId("new-project-model")).toBeNull();
    expect(screen.queryByTestId("new-project-effort")).toBeNull();
  });

  it.each([
    ["pi", "Ask before Pi’s changes", "ask"],
    ["cursor", "Ask", "ask"],
    ["devin", "Accept edits", "accept-edits"],
  ])(
    "saves the offered %s permission mode without stale model defaults",
    async (agent, label, mode) => {
      let saved: { config: Record<string, unknown> } | undefined;
      const fetch = vi.fn(
        factoryRequests((body) => {
          saved = body as typeof saved;
        }),
      );
      vi.stubGlobal("fetch", fetch);
      openProject();
      await chooseAgent("claude");
      chooseDefault("model", "Opus");
      chooseDefault("effort", "High");
      await chooseAgent(agent);
      await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
      if (agent !== "pi") {
        fireEvent.click(screen.getByTestId("new-project-confirm"));
        expect(screen.getByRole("alert")).toHaveTextContent(
          new RegExp(
            `A project’s Lead on ${agent === "cursor" ? "Cursor" : "Devin"} needs the .+ permission mode`,
          ),
        );
        expect(saved).toBeUndefined();
        expect(fetch.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
      }
      chooseDefault("permission-mode", label);
      fireEvent.click(screen.getByTestId("new-project-confirm"));
      await waitFor(() => expect(saved).toBeDefined());
      expect(saved).toMatchObject({
        config: {
          agent_id: `ag_${agent}`,
          harness: `${agent}-native`,
          permission_mode: mode,
        },
      });
      expect(saved?.config).not.toHaveProperty("model");
      expect(saved?.config).not.toHaveProperty("effort");
    },
  );

  it.each(["cursor", "devin"])(
    "saves no permission mode for %s's default when the server declares a role default",
    async (agent) => {
      let saved: { config: Record<string, unknown> } | undefined;
      const fallback = factoryRequests((body) => {
        saved = body as typeof saved;
      });
      vi.stubGlobal(
        "fetch",
        vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
          if (String(input) === "/v1/harnesses")
            return Promise.resolve(
              Response.json({
                data: [],
                factory_role_modes: {
                  [`${agent}-native`]: agent === "cursor" ? "ask" : "accept-edits",
                },
              }),
            );
          return fallback(input, init);
        }),
      );
      openProject();
      await chooseAgent(agent);
      await waitFor(() => expect(screen.getByTestId("new-project-confirm")).toBeEnabled());
      chooseDefault("permission-mode", agent === "cursor" ? "Ask" : "Accept edits");
      chooseDefault("permission-mode", "Agent / harness default");
      fireEvent.click(screen.getByTestId("new-project-confirm"));
      await waitFor(() => expect(saved).toBeDefined());
      expect(saved?.config).toMatchObject({ agent_id: `ag_${agent}` });
      expect(saved?.config).not.toHaveProperty("permission_mode");
      expect(saved?.config).not.toHaveProperty("harness");
    },
  );

  it("waits for the role-mode catalog without showing an unsupported-agent error", async () => {
    let resolveCatalog!: (response: Response) => void;
    const catalog = new Promise<Response>((resolve) => {
      resolveCatalog = resolve;
    });
    const fallback = factoryRequests();
    let saved: unknown;
    vi.stubGlobal(
      "fetch",
      vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
        if (String(input) === "/v1/harnesses") return catalog;
        if (String(input) === "/v1/projects" && init?.method === "POST") saved = init.body;
        return fallback(input, init);
      }),
    );
    openProject();
    await chooseAgent("cursor");
    expect(screen.getByRole("status")).toHaveTextContent("Loading agent permissions");
    expect(screen.getByTestId("new-project-confirm")).toBeDisabled();
    fireEvent.click(screen.getByTestId("new-project-confirm"));
    expect(saved).toBeUndefined();
    expect(screen.queryByRole("alert")).toBeNull();
    await act(async () => resolveCatalog(Response.json({ data: [] })));
    await waitFor(() => expect(screen.getByTestId("new-project-confirm")).toBeEnabled());
    expect(screen.queryByRole("status")).toBeNull();
  });
});
