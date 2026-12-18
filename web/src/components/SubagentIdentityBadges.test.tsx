import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { SubagentIdentityBadges, subagentIdentitySummary } from "./SubagentIdentityBadges";

afterEach(cleanup);

describe("SubagentIdentityBadges", () => {
  it("renders nothing when neither type nor model is known", () => {
    const { container } = render(<SubagentIdentityBadges agentType={null} model={null} />);
    expect(container).toBeEmptyDOMElement();
  });

  it("hides only the badge whose value is unknown", () => {
    render(<SubagentIdentityBadges agentType="explorer" model={null} />);
    expect(screen.getByTestId("subagent-type-badge").textContent).toBe("explorer");
    expect(screen.queryByTestId("subagent-model-badge")).toBeNull();
  });

  it("marks a model the parent also runs as inherited", () => {
    render(
      <SubagentIdentityBadges
        agentType="general-purpose"
        model="claude-opus-4-8"
        parentModel="databricks-claude-opus-4-8"
        hideAgentType
      />,
    );
    expect(screen.queryByTestId("subagent-type-badge")).toBeNull();
    const model = screen.getByTestId("subagent-model-badge");
    expect(model).toHaveAttribute("data-inherited", "true");
    expect(model).toHaveAttribute("title", "Model: claude-opus-4-8 (same as parent)");
  });
});

describe("subagentIdentitySummary", () => {
  it("names vendor, type and short model, marking inheritance", () => {
    expect(
      subagentIdentitySummary({
        leading: "Claude Code",
        agentType: "general-purpose",
        model: "claude-haiku-4-5",
        parentModel: "claude-opus-4-8",
      }),
    ).toBe("Claude Code · general-purpose · haiku");
    expect(
      subagentIdentitySummary({
        agentType: null,
        model: "gpt-5.4",
        parentModel: "gpt-5.4",
      }),
    ).toBe("gpt-5.4 (inherited)");
  });

  it("returns null without a type or model, even with a vendor", () => {
    expect(subagentIdentitySummary({ leading: "Codex", agentType: null, model: null })).toBeNull();
  });
});
