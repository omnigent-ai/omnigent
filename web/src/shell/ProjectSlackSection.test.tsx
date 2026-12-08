import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ProjectSlackSection } from "./ProjectSlackSection";
import type * as SlackApiModule from "@/lib/projectSlackApi";
import type { ProjectSlackLink, ProjectSlackOutboxItem } from "@/lib/projectSlackApi";

const slackApi = vi.hoisted(() => ({
  cancelProjectSlackItem: vi.fn(),
  getProjectSlack: vi.fn(),
  setProjectSlackAnsweringRole: vi.fn(),
  setProjectSlackAudience: vi.fn(),
}));

vi.mock("@/lib/projectSlackApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SlackApiModule>()),
  cancelProjectSlackItem: slackApi.cancelProjectSlackItem,
  getProjectSlack: slackApi.getProjectSlack,
  setProjectSlackAnsweringRole: slackApi.setProjectSlackAnsweringRole,
  setProjectSlackAudience: slackApi.setProjectSlackAudience,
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

  it("lets a manager say the channel includes people outside the project", async () => {
    slackApi.getProjectSlack.mockResolvedValue(link({}));
    slackApi.setProjectSlackAudience.mockResolvedValue({ members_only: false });
    renderSection();
    const toggle = await screen.findByRole("switch", {
      name: "Only project members are in this channel",
    });
    expect(toggle).toBeChecked();
    fireEvent.click(toggle);
    await waitFor(() => expect(slackApi.setProjectSlackAudience).toHaveBeenCalledWith("p1", false));
    expect(await screen.findByText(/answers use only the thread's own ticket/)).toBeInTheDocument();
  });

  it("tells a member when the channel includes outsiders", async () => {
    slackApi.getProjectSlack.mockResolvedValue(link({ can_manage: false, members_only: false }));
    renderSection();
    expect(await screen.findByText(/includes people outside the project/)).toBeInTheDocument();
    expect(screen.queryByRole("switch")).not.toBeInTheDocument();
  });
});

describe("ProjectSlackSection setup progress", () => {
  const failed = "Couldn't create the channel watcher: the automation service didn't answer";

  it("shows a failure that is retried by itself as Retrying…", async () => {
    slackApi.getProjectSlack.mockResolvedValue(
      link({
        linked: true,
        channel_id: "C0456",
        channel_name: "eng",
        state: "error",
        last_error: `${failed}. Trying again shortly`,
        retrying_at: 1_800_000_000,
      }),
    );
    renderSection();
    expect(await screen.findByTestId("project-slack-state")).toHaveTextContent("Retrying…");
    expect(screen.getByTestId("project-slack-error")).not.toHaveAttribute("role");
    expect(screen.getByTestId("project-slack-toggle")).toHaveTextContent("Retry now");
  });

  it("can't be retried again while a setup is still running", async () => {
    slackApi.getProjectSlack.mockResolvedValue(
      link({ linked: true, channel_id: "C0456", state: "claimed", setting_up: true }),
    );
    renderSection();
    expect(await screen.findByTestId("project-slack-state")).toHaveTextContent(
      "Setting up the channel watcher…",
    );
    expect(screen.getByTestId("project-slack-toggle")).toBeDisabled();
  });

  it("names the failed step once retries are over", async () => {
    slackApi.getProjectSlack.mockResolvedValue(
      link({
        linked: true,
        channel_id: "C0456",
        state: "error",
        last_error: `${failed}. Check that the project Lead's host is online, then click Retry`,
        retrying_at: null,
      }),
    );
    renderSection();
    expect(await screen.findByTestId("project-slack-state")).toHaveTextContent("Setup failed");
    expect(screen.getByRole("alert")).toHaveTextContent("then click Retry");
    expect(screen.getByTestId("project-slack-toggle")).toHaveTextContent("Retry");
    expect(screen.getByTestId("project-slack-toggle")).toBeEnabled();
  });
});

describe("ProjectSlackSection posts not yet in Slack", () => {
  const refused: ProjectSlackOutboxItem = {
    id: "item-1",
    kind: "post",
    thread: null,
    state: "pending",
    posted: false,
    queued_at: 1,
    waited_s: 120,
    attempts: 1,
    stuck: false,
    reason: "bot_not_in_channel",
    preview: "Build 41 is out.",
    note: "Not posted yet; queued 2 minutes ago. The last try failed: the @omni bot isn't in the channel; invite it to the channel.",
  };
  const linked = { linked: true, state: "active" as const, channel_name: "zz-eng" };

  it("shows why a post was refused and lets a manager cancel it", async () => {
    slackApi.getProjectSlack.mockResolvedValue(link({ ...linked, outbox: [refused] }));
    slackApi.cancelProjectSlackItem.mockResolvedValue({ ...refused, state: "cancelled" });
    renderSection();
    const note = await screen.findByTestId("project-slack-outbox-note");
    expect(note).toHaveTextContent("invite it to the channel");
    expect(note).toHaveClass("text-destructive");
    expect(screen.getByText("Build 41 is out.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Cancel: Build 41 is out." }));
    await waitFor(() =>
      expect(slackApi.cancelProjectSlackItem).toHaveBeenCalledWith("p1", "item-1"),
    );
    await waitFor(() => expect(screen.queryByTestId("project-slack-outbox")).toBeNull());
  });

  it("warns that the watcher stopped checking in, with the usual fix", async () => {
    slackApi.getProjectSlack.mockResolvedValue(
      link({
        ...linked,
        can_manage: false,
        watcher: {
          checking_in: false,
          last_call_at: 1_800_000_000,
          waiting: 2,
          waiting_since: 1_799_999_000,
          note: "The channel watcher hasn't checked in.",
        },
      }),
    );
    renderSection();
    const warning = await screen.findByTestId("project-slack-watcher-quiet");
    expect(warning).toHaveTextContent("2 posts or replies wait");
    expect(warning).toHaveTextContent("databricks auth login --profile oss");
  });

  it("shows nothing waiting to a member, who can't cancel", async () => {
    slackApi.getProjectSlack.mockResolvedValue(link({ ...linked, can_manage: false }));
    renderSection();
    await screen.findByTestId("project-slack-link");
    expect(screen.queryByTestId("project-slack-outbox")).toBeNull();
    expect(screen.queryByTestId("project-slack-watcher-quiet")).toBeNull();
  });
});
