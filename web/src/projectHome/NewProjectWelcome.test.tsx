import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { ProjectIdentity } from "@/lib/projectsApi";
import type * as SessionsApi from "@/lib/sessionsApi";
import { postEvent, sendUserMessage } from "@/lib/sessionsApi";
import { resetProjectSetupSends, runProjectSetup } from "./askLead";
import { NewProjectWelcome } from "./ProjectTicketBoard";

const state = vi.hoisted(() => ({
  project: { id: "p1", name: "P", main_session_id: "lead-session" } as Record<string, unknown>,
  team: [] as Partial<ProjectIdentity>[],
  harness: "claude-native",
}));
vi.mock("./useProjectAgentSession", () => ({
  useProjectRecord: () => ({ data: state.project }),
}));
vi.mock("./useProjectIdentities", () => ({
  useProjectIdentities: () => ({ data: state.team }),
}));
vi.mock("@/lib/sessionsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof SessionsApi>()),
  sendUserMessage: vi.fn(async () => ({ queued: false })),
  getSessionSlim: vi.fn(async () => ({ id: "lead-session", harness: state.harness })),
  postEvent: vi.fn(async () => ({ queued: false })),
}));
vi.mock("@/components/TidePool", () => ({ TidePoolScene: () => null }));

const lead = { id: "orchestrator", name: "Lead", builtin: true };

function LocationProbe() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname + location.search}</output>;
}

function renderWelcome() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={["/projects/p1"]}>
        <NewProjectWelcome projectId="p1" />
        <LocationProbe />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  resetProjectSetupSends();
  state.project = { id: "p1", name: "P", main_session_id: "lead-session" };
  state.team = [];
  state.harness = "claude-native";
});

describe("a new project's welcome", () => {
  it("offers the Lead's setup while only the Lead is on the team", async () => {
    state.team = [lead];
    renderWelcome();
    expect(screen.getByTestId("new-project-welcome")).toHaveTextContent(
      "Describe the first job, or have the Lead set up the team first.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Set up the team" }));
    await waitFor(() =>
      expect(sendUserMessage).toHaveBeenCalledExactlyOnceWith("lead-session", "/project-setup"),
    );
    expect(screen.getByTestId("location")).toHaveTextContent("/projects/p1/orchestrator");
  });

  it("runs the setup skill as a skill event for an in-process Lead", async () => {
    state.team = [lead];
    state.harness = "claude-sdk";
    renderWelcome();
    fireEvent.click(screen.getByRole("button", { name: "Set up the team" }));
    // An in-process harness doesn't read "/project-setup" from a plain message.
    await waitFor(() =>
      expect(postEvent).toHaveBeenCalledExactlyOnceWith("lead-session", {
        type: "slash_command",
        data: { kind: "skill", name: "project-setup", arguments: "" },
      }),
    );
    expect(sendUserMessage).not.toHaveBeenCalled();
  });

  it.each([
    ["a native Lead reads the command", "claude-native", sendUserMessage],
    ["an in-process Lead gets the skill event", "claude-sdk", postEvent],
  ])("clears the offer once the server accepts, when %s", async (_case, harness, sendMock) => {
    state.team = [lead];
    state.harness = harness;
    let accept!: () => void;
    vi.mocked(sendMock).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          accept = () => resolve({ queued: false });
        }),
    );
    renderWelcome();
    fireEvent.click(screen.getByRole("button", { name: "Set up the team" }));
    await waitFor(() => expect(sendMock).toHaveBeenCalledOnce());
    expect(screen.getByRole("button", { name: "Set up the team" })).toBeDisabled();
    accept();
    // The Lead chat may not show the message yet, but the offer never comes back enabled.
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Set up the team" })).toBeNull(),
    );
    expect(screen.getByTestId("new-project-welcome")).toHaveTextContent(
      "Describe the first job, and the factory takes it from there.",
    );
  });

  it("brings the offer back when the send fails", async () => {
    state.team = [lead];
    vi.mocked(sendUserMessage).mockRejectedValueOnce(new Error("Lead is offline"));
    renderWelcome();
    fireEvent.click(screen.getByRole("button", { name: "Set up the team" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Lead is offline");
    expect(screen.getByRole("button", { name: "Set up the team" })).toBeEnabled();
  });

  it("waits on a setup the new project already sent", async () => {
    state.team = [lead];
    let accept!: () => void;
    vi.mocked(sendUserMessage).mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          accept = () => resolve({ queued: false });
        }),
    );
    const sent = runProjectSetup("lead-session");
    renderWelcome();
    expect(screen.getByRole("button", { name: "Set up the team" })).toBeDisabled();
    await waitFor(() => expect(sendUserMessage).toHaveBeenCalledOnce());
    accept();
    await sent;
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Set up the team" })).toBeNull(),
    );
  });

  it.each([
    ["the team has roles", () => (state.team = [lead, { id: "pm", name: "PM", builtin: false }])],
    ["the viewer isn't the owner", () => (state.project = { ...state.project, shared: true })],
    [
      "the owner removed the Lead",
      () => (state.project = { ...state.project, lead_removed: true }),
    ],
  ])("keeps the plain welcome when %s", (_case, arrange) => {
    state.team = [lead];
    arrange();
    renderWelcome();
    expect(screen.getByTestId("new-project-welcome")).toHaveTextContent(
      "Describe the first job, and the factory takes it from there.",
    );
    expect(screen.queryByRole("button", { name: "Set up the team" })).toBeNull();
  });
});
