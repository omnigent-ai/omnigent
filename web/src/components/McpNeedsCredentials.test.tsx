import { cleanup, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { type McpServerRow, SlashCommandMenu } from "./SlashCommandMenu";

afterEach(cleanup);

// A copy of another user's agent drops its servers' headers and env; the /mcp panel says so,
// where the runner's "needs your credentials" failure would otherwise reach only its logs.
describe("/mcp rows copied without their credentials", () => {
  function renderPanel(servers: McpServerRow[]) {
    return render(
      <MemoryRouter>
        <SlashCommandMenu
          query=""
          activeIndex={-1}
          onSelect={vi.fn()}
          commands={{}}
          showMcpServers
          mcpServers={servers}
        />
      </MemoryRouter>,
    );
  }

  it("asks for the user's own credentials on a marked row only", () => {
    renderPanel([{ name: "github", needsCredentials: true }, { name: "docs" }]);

    expect(screen.getByTestId("mcp-needs-credentials-github")).toHaveTextContent(
      "Needs your credentials",
    );
    expect(screen.getByTestId("mcp-needs-credentials-github")).toHaveTextContent(
      "this agent's MCP servers",
    );
    expect(screen.queryByTestId("mcp-needs-credentials-docs")).toBeNull();
  });

  it("drops the note once the session's harness holds a connection", () => {
    renderPanel([
      { name: "github", needsCredentials: true, live: { status: "connected" }, liveName: "github" },
      {
        name: "search",
        needsCredentials: true,
        live: { status: "failed", error: "401 Unauthorized" },
        liveName: "search",
      },
    ]);

    expect(screen.queryByTestId("mcp-needs-credentials-github")).toBeNull();
    expect(screen.getByTestId("mcp-needs-credentials-search")).toBeInTheDocument();
  });
});
