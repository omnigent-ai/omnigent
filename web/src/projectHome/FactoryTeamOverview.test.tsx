// Guards Team overview metadata, fallbacks and role selection.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, expect, it, vi } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import type { ProjectIdentity } from "@/lib/factoryApi";
import { wireListRow } from "@/test/sessionListWire";
import { FactoryTeamOverview } from "./FactoryTeamOverview";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("shows roster metadata, unknown and absent sessions, retired roles last, and opens the selected editor", async () => {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(
    ["hosts", { includeSandbox: true }],
    [
      { host_id: "sandbox", name: "Build box", sandbox_provider: "modal", status: "online" },
      { host_id: "laptop", name: "Developer laptop", sandbox_provider: null, status: "online" },
      {
        host_id: "test-sandbox",
        name: "Work box",
        sandbox_provider: "test-sandbox",
        status: "online",
      },
    ],
  );
  const base: ProjectIdentity = {
    id: "builder",
    name: "Builder",
    is_lead: false,
    instructions: "",
    session_overrides: { model: "hidden-saved-model", host_id: "hidden-saved-host" },
    active_session_id: "build-session",
    created_by_session_id: null,
    router: false,
    retired: null,
    active_session: {
      id: "build-session",
      title: "Build",
      state: "running",
      updated_at: 1,
      pending_elicitations_count: 0,
      blocked_on: null,
      host_id: "sandbox",
      harness: "codex",
      model: "build-model",
    },
  };
  const roles: ProjectIdentity[] = [
    { ...base, id: "retired", name: "Former role", retired: { retired_at: 1, reason: "Finished" } },
    base,
    { ...base, id: "new", name: "New role", active_session_id: null, active_session: null },
    {
      ...base,
      id: "unknown",
      name: "Unknown role",
      active_session: {
        ...base.active_session!,
        state: "unknown",
        host_id: null,
        harness: "auto",
        model: null,
      },
    },
    {
      ...base,
      id: "lead",
      name: "Lead",
      is_lead: true,
      active_session: {
        ...base.active_session!,
        host_id: "laptop",
        state: "waiting for approval",
      },
    },
    {
      ...base,
      id: "reviewer",
      name: "Reviewer",
      active_session: {
        ...base.active_session!,
        host_id: "test-sandbox",
        state: "error",
      },
    },
    { ...base, id: "unreadable", name: "Unreadable role", active_session: null },
    {
      ...base,
      id: "older",
      name: "Older server role",
      active_session_id: "older-session",
      active_session: {
        id: "older-session",
        title: null,
        state: "unknown",
        updated_at: 1,
        pending_elicitations_count: 0,
        blocked_on: null,
      },
    },
    {
      ...base,
      id: "starting",
      name: "Starting role",
      active_session: {
        ...base.active_session!,
        host_id: null,
        sandbox_status: "starting",
        is_sandbox: true,
      },
    },
    {
      ...base,
      id: "failed-sandbox",
      name: "Failed sandbox role",
      active_session: {
        ...base.active_session!,
        host_id: null,
        sandbox_status: "failed",
        is_sandbox: true,
        state: "error",
      },
    },
    {
      ...base,
      id: "defaults",
      name: "Default role",
      active_session: {
        ...base.active_session!,
        host_id: null,
        harness: "auto",
        model: null,
        harness_uses_agent_default: true,
        model_uses_agent_default: true,
      },
    },
    {
      ...base,
      id: "remote",
      name: "Remote role",
      active_session: {
        ...base.active_session!,
        host_id: "unlisted-host",
        is_sandbox: false,
      },
    },
    {
      ...base,
      id: "shared-sandbox",
      name: "Shared sandbox role",
      active_session: {
        ...base.active_session!,
        host_id: "unlisted-sandbox",
        is_sandbox: true,
      },
    },
  ];
  const sessionRoles = roles.map((role) => ({
    ...role,
    active_session_id: role.active_session_id ? role.id : null,
    active_session: role.active_session
      ? { ...role.active_session, id: role.id }
      : role.active_session,
  }));
  const liveRows = new Map<string, Conversation | null>([
    ["builder", wireListRow("builder", { status: "running" })],
    ["lead", wireListRow("lead", { pending_elicitations_count: 1 })],
    ["unknown", wireListRow("unknown", { status: undefined })],
    ["reviewer", wireListRow("reviewer", { status: "failed" })],
    ["unreadable", null],
    ["older", wireListRow("older", { status: undefined })],
    ["starting", wireListRow("starting", { status: "running" })],
    ["failed-sandbox", wireListRow("failed-sandbox", { status: "failed" })],
    ["defaults", wireListRow("defaults")],
    ["remote", wireListRow("remote")],
    ["shared-sandbox", wireListRow("shared-sandbox", { status: "running" })],
  ]);
  function OverviewHarness() {
    const [selected, setSelected] = useState("");
    return (
      <>
        <FactoryTeamOverview identities={sessionRoles} rows={liveRows} onEditTeam={setSelected} />
        <output aria-label="Selected role">{selected}</output>
      </>
    );
  }
  const view = render(
    <QueryClientProvider client={client}>
      <OverviewHarness />
    </QueryClientProvider>,
  );
  const overview = screen.getByRole("list", { name: "Team overview" });
  const rows = within(overview).getAllByRole("button");
  expect(rows.map((row) => row.getAttribute("aria-label"))).toEqual([
    "Lead",
    "Builder",
    "New role",
    "Unknown role",
    "Reviewer",
    "Unreadable role",
    "Older server role",
    "Starting role",
    "Failed sandbox role",
    "Default role",
    "Remote role",
    "Shared sandbox role",
    "Former role",
  ]);
  expect(rows[0]).toHaveTextContent("Developer laptop");
  expect(rows[0]).toHaveTextContent("Needs response");
  for (const value of ["codex", "build-model", "Modal Sandbox", "Running"]) {
    expect(rows[1]).toHaveTextContent(value);
  }
  expect(rows[1]).toHaveAccessibleName("Builder");
  expect(rows[1]).toHaveAccessibleDescription(
    "Harness: codex. Model: build-model. Environment: Modal Sandbox. Status: Running",
  );
  expect(rows[2]).toHaveTextContent("No session");
  expect(within(rows[2]).getAllByText("—")).toHaveLength(3);
  expect(rows[3]).toHaveTextContent("Local machine");
  expect(within(rows[3]).getAllByText("Unknown")).toHaveLength(3);
  expect(rows[3]).toHaveAccessibleDescription(
    "Harness: Unknown. Model: Unknown. Environment: Local machine. Status: Unknown",
  );
  expect(rows[4]).toHaveTextContent("Test-sandbox Sandbox");
  expect(rows[4]).toHaveTextContent("Failed");
  expect(within(rows[4]).getByText("Failed")).toHaveAttribute("data-variant", "destructive");
  expect(within(rows[5]).getAllByText("Unknown")).toHaveLength(4);
  expect(within(rows[6]).getAllByText("Unknown")).toHaveLength(4);
  expect(rows[6]).not.toHaveTextContent("Local machine");
  expect(rows[7]).toHaveTextContent("Sandbox (starting)");
  expect(rows[7]).not.toHaveTextContent("Local machine");
  expect(rows[7]).toHaveAccessibleDescription(
    "Harness: codex. Model: build-model. Environment: Sandbox (starting). Status: Running",
  );
  expect(rows[8]).toHaveTextContent("Sandbox (failed)");
  expect(rows[8]).not.toHaveTextContent("Local machine");
  expect(within(rows[9]).getAllByText("Agent default")).toHaveLength(2);
  expect(rows[9]).toHaveAccessibleDescription(
    "Harness: Agent default. Model: Agent default. Environment: Local machine. Status: Idle",
  );
  expect(rows[10]).toHaveTextContent("Remote host");
  expect(rows[10]).not.toHaveTextContent("unlisted-host");
  expect(rows[11]).toHaveAccessibleDescription(
    "Harness: codex. Model: build-model. Environment: Sandbox. Status: Running",
  );
  expect(rows[11]).not.toHaveTextContent("unlisted-sandbox");
  expect(rows[11]).not.toHaveTextContent("Remote host");
  expect(rows[12]).toHaveTextContent("Retired");
  expect(screen.queryByText("hidden-saved-model")).not.toBeInTheDocument();
  expect(screen.queryByText("hidden-saved-host")).not.toBeInTheDocument();
  await userEvent.click(rows[1]);
  expect(screen.getByLabelText("Selected role")).toHaveTextContent("builder");
  rows[0].focus();
  await userEvent.keyboard("{Enter}");
  expect(screen.getByLabelText("Selected role")).toHaveTextContent("lead");
  view.unmount();
  client.clear();
});

it.each([true, false])(
  "labels bound environments after the hosts read settles, succeeds: %s",
  async (succeeds) => {
    let finish!: (response: Response) => void;
    vi.stubGlobal(
      "fetch",
      () =>
        new Promise<Response>((resolve) => {
          finish = resolve;
        }),
    );
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const identities = [false, true].map((sandbox): ProjectIdentity => ({
      id: sandbox ? "sandbox" : "remote",
      name: sandbox ? "Sandbox role" : "Remote role",
      is_lead: false,
      instructions: "",
      session_overrides: {},
      active_session_id: "session",
      created_by_session_id: null,
      router: false,
      retired: null,
      active_session: {
        id: "session",
        title: null,
        state: "idle",
        updated_at: 1,
        pending_elicitations_count: 0,
        blocked_on: null,
        host_id: sandbox ? "sandbox-host" : "remote-host",
        is_sandbox: sandbox,
      },
    }));
    render(
      <QueryClientProvider client={client}>
        <FactoryTeamOverview
          identities={identities}
          rows={new Map([["session", wireListRow("session")]])}
          onEditTeam={() => {}}
        />
      </QueryClientProvider>,
    );
    const remote = screen.getByRole("button", { name: "Remote role" });
    const sandbox = screen.getByRole("button", { name: "Sandbox role" });
    expect(remote).toHaveTextContent("remote-host");
    expect(sandbox).toHaveTextContent("sandbox-host");
    await act(async () => {
      finish(
        succeeds ? Response.json({ hosts: [] }) : new Response("Unavailable", { status: 503 }),
      );
    });
    await waitFor(() =>
      expect(client.getQueryState(["hosts", { includeSandbox: true }])?.status).toBe(
        succeeds ? "success" : "error",
      ),
    );
    await waitFor(() => {
      expect(remote).toHaveAccessibleDescription(
        "Harness: Unknown. Model: Unknown. Environment: Remote host. Status: Idle",
      );
      expect(sandbox).toHaveAccessibleDescription(
        "Harness: Unknown. Model: Unknown. Environment: Sandbox. Status: Idle",
      );
    });
    expect(remote).not.toHaveTextContent("remote-host");
    expect(sandbox).not.toHaveTextContent("sandbox-host");
    client.clear();
  },
);
