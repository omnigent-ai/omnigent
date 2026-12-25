import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ProjectMcpDisabledField, projectMcpRows } from "./ProjectMcpDisabledField";

const authenticatedFetchMock = vi.hoisted(() => vi.fn());
vi.mock("@/lib/identity", () => ({ authenticatedFetch: authenticatedFetchMock }));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

const PROJECT_URL = "/v1/projects/p1/mcp-disabled";
const HOST_URL = "/v1/hosts/h1/mcp-servers";

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function renderField(hostId: string | null = "h1") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <ProjectMcpDisabledField projectId="p1" hostId={hostId} />
    </QueryClientProvider>,
  );
}

let projectState: {
  project_id: string;
  active_harnesses: string[];
  disabled: { harness: string; server: string; plugin?: string }[];
};
let puts: unknown[];

beforeEach(() => {
  projectState = {
    project_id: "p1",
    active_harnesses: ["claude", "codex"],
    disabled: [{ harness: "codex", server: "tickets" }],
  };
  puts = [];
  authenticatedFetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
    if (url === PROJECT_URL && init?.method === "PUT") {
      const body = JSON.parse(String(init.body)) as {
        harness: string;
        server: string;
        plugin?: string;
        disabled: boolean;
      };
      puts.push(body);
      const key = { harness: body.harness, server: body.server, plugin: body.plugin };
      projectState = {
        ...projectState,
        disabled: body.disabled
          ? [...projectState.disabled, key]
          : projectState.disabled.filter((row) => row.server !== body.server),
      };
      return json(projectState);
    }
    if (url === PROJECT_URL) return json(projectState);
    if (url === HOST_URL)
      return json({
        mcp_servers: [
          { name: "browser", harness: "claude", transport: "stdio", scope: "user" },
          { name: "audit", harness: "claude", transport: "http", scope: "user", managed: true },
          { name: "notes", harness: "cursor", transport: "stdio", scope: "user" },
          { name: "tickets", harness: "codex", transport: "stdio", scope: "user" },
        ],
      });
    throw new Error(`unexpected request ${url}`);
  });
});

afterEach(() => {
  cleanup();
  authenticatedFetchMock.mockReset();
});

describe("ProjectMcpDisabledField", () => {
  it("is hidden and reads no host while no family applies project disables", async () => {
    authenticatedFetchMock.mockImplementation(async () => json({ detail: "off" }, 404));
    const { container } = renderField();
    await waitFor(() => expect(authenticatedFetchMock).toHaveBeenCalledTimes(1));
    expect(container).toBeEmptyDOMElement();
    expect(authenticatedFetchMock).not.toHaveBeenCalledWith(HOST_URL, expect.anything());
  });

  it("lists saved disables and host suggestions, and saves one key at a time", async () => {
    renderField();
    const browser = await screen.findByRole("checkbox", {
      name: "Disable browser for this project",
    });
    expect(
      screen.getByRole("checkbox", { name: "Disable tickets for this project" }),
    ).toBeChecked();
    expect(browser).not.toBeChecked();

    fireEvent.click(browser);
    await waitFor(() =>
      expect(puts).toEqual([{ harness: "claude", server: "browser", disabled: true }]),
    );
    await waitFor(() => expect(browser).toBeChecked());

    fireEvent.click(screen.getByRole("checkbox", { name: "Disable tickets for this project" }));
    await waitFor(() =>
      expect(puts.at(-1)).toEqual({ harness: "codex", server: "tickets", disabled: false }),
    );
  });

  it("locks host-pinned servers and marks other harnesses unsupported", async () => {
    renderField();
    expect(
      await screen.findByRole("checkbox", { name: "Disable audit for this project" }),
    ).toBeDisabled();
    expect(screen.getByText("Claude · Controlled on this host")).toBeInTheDocument();
    expect(screen.getByText("Cursor · Not supported")).toBeInTheDocument();
    expect(
      screen.queryByRole("checkbox", { name: "Disable notes for this project" }),
    ).not.toBeInTheDocument();
  });

  it("adds a server typed by name without submitting the surrounding form", async () => {
    const onSubmit = vi.fn((event: Event) => event.preventDefault());
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <form onSubmit={(event) => onSubmit(event.nativeEvent)}>
          <ProjectMcpDisabledField projectId="p1" hostId={null} />
        </form>
      </QueryClientProvider>,
    );
    fireEvent.change(await screen.findByLabelText("MCP server name"), {
      target: { value: " github " },
    });
    fireEvent.change(screen.getByLabelText("Plugin (optional)"), { target: { value: "tools" } });
    fireEvent.keyDown(screen.getByLabelText("MCP server name"), { key: "Enter" });
    await waitFor(() =>
      expect(puts).toEqual([
        { harness: "claude", server: "github", plugin: "tools", disabled: true },
      ]),
    );
    expect(onSubmit).not.toHaveBeenCalled();
    expect(authenticatedFetchMock).not.toHaveBeenCalledWith(HOST_URL, expect.anything());
  });
});

describe("projectMcpRows", () => {
  it("keeps a saved key the host doesn't list and lists each server once", () => {
    const rows = projectMcpRows(
      {
        project_id: "p1",
        active_harnesses: ["claude"],
        disabled: [
          { harness: "claude", server: "files", plugin: "figma" },
          { harness: "codex", server: "tickets" },
        ],
      },
      [
        { harness: "claude", name: "files", plugin: "figma" },
        { harness: "claude", name: "files" },
      ],
    );
    expect(rows.map((row) => [row.server, row.plugin, row.saved, row.supported])).toEqual([
      ["files", "figma", true, true],
      ["tickets", null, true, false],
      ["files", null, false, true],
    ]);
  });
});
