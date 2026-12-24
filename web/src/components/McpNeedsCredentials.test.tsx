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

  it("notes the missing credentials on a marked row only", () => {
    renderPanel([{ name: "github", needsCredentials: true }, { name: "docs" }]);

    expect(screen.getByTestId("mcp-needs-credentials-github")).toHaveTextContent(
      "Copied without credentials",
    );
    expect(screen.getByTestId("mcp-needs-credentials-github")).toHaveTextContent(
      "this agent's MCP servers",
    );
    expect(screen.queryByTestId("mcp-needs-credentials-docs")).toBeNull();
  });
});
