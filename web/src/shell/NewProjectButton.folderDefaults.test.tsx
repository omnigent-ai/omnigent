// Guards per-host folder defaults and successful-create memory through the HTTP boundary.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { StrictMode } from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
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
