import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ProjectSlackSection } from "./ProjectSlackSection";
import type * as SlackApiModule from "@/lib/projectSlackApi";
import type { ProjectSlackLink } from "@/lib/projectSlackApi";

const slackApi = vi.hoisted(() => ({
  getProjectSlack: vi.fn(),
  setProjectSlackAnsweringRole: vi.fn(),
}));

vi.mock("@/lib/projectSlackApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SlackApiModule>()),
  getProjectSlack: slackApi.getProjectSlack,
  setProjectSlackAnsweringRole: slackApi.setProjectSlackAnsweringRole,
}));

vi.mock("@/projectHome/useProjectIdentities", () => ({
  useProjectIdentities: () => ({
    data: [
      { id: "orchestrator", name: "Lead", builtin: true },
      { id: "pm-id", name: "PM", builtin: false },
    ],
  }),
}));

function link(overrides: Partial<ProjectSlackLink>): ProjectSlackLink {
  return {
    object: "project.slack",
    linked: false,
    can_manage: true,
    answering_role: { id: "orchestrator", name: "Lead", is_default: true },
    ...overrides,
  };
}

function renderSection() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ProjectSlackSection projectId="p1" />
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("ProjectSlackSection answering role", () => {
  it("lets a manager choose the role that answers Slack", async () => {
    slackApi.getProjectSlack.mockResolvedValue(link({}));
    slackApi.setProjectSlackAnsweringRole.mockResolvedValue({
      id: "pm-id",
      name: "PM",
      is_default: false,
    });
    renderSection();
    const trigger = await screen.findByRole("combobox", { name: "Role that answers Slack" });
    expect(trigger).toHaveTextContent("Lead");
    trigger.focus();
    fireEvent.keyDown(trigger, { key: "Enter" });
    fireEvent.click(await screen.findByRole("option", { name: "PM" }));
    await waitFor(() =>
      expect(slackApi.setProjectSlackAnsweringRole).toHaveBeenCalledWith("p1", "pm-id"),
    );
    await waitFor(() => expect(trigger).toHaveTextContent("PM"));
  });

  it("shows a member which role answers, without a control", async () => {
    slackApi.getProjectSlack.mockResolvedValue(
      link({
        can_manage: false,
        answering_role: { id: "pm-id", name: "PM", is_default: false },
      }),
    );
    renderSection();
    expect(await screen.findByText("Answers as the PM.")).toBeInTheDocument();
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
  });
});
