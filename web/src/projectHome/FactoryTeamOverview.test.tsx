import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import type { ProjectIdentity } from "@/lib/factoryApi";
import { FactoryTeamOverview } from "./FactoryTeamOverview";

afterEach(cleanup);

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
  const onEditTeam = vi.fn();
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
        harness: null,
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
  ];
  const view = render(
    <QueryClientProvider client={client}>
      <FactoryTeamOverview identities={roles} onEditTeam={onEditTeam} />
    </QueryClientProvider>,
  );
  const overview = screen.getByRole("list", { name: "Team overview" });
  const rows = within(overview).getAllByRole("button");
  expect(rows.map((row) => row.getAttribute("aria-label"))).toEqual([
    "Edit team: Lead",
    "Edit team: Builder",
    "Edit team: New role",
    "Edit team: Unknown role",
    "Edit team: Reviewer",
    "Edit team: Unreadable role",
    "Edit team: Older server role",
    "Edit team: Former role",
  ]);
  expect(rows[0]).toHaveTextContent("Developer laptop");
  expect(rows[0]).toHaveTextContent("Needs response");
  for (const value of ["codex", "build-model", "Modal Sandbox", "Running"]) {
    expect(rows[1]).toHaveTextContent(value);
  }
  expect(rows[2]).toHaveTextContent("No session");
  expect(within(rows[2]).getAllByText("—")).toHaveLength(3);
  expect(rows[3]).toHaveTextContent("Local machine");
  expect(within(rows[3]).getAllByText("Unknown")).toHaveLength(3);
  expect(rows[4]).toHaveTextContent("Test-sandbox Sandbox");
  expect(rows[4]).toHaveTextContent("Failed");
  expect(within(rows[5]).getAllByText("Unknown")).toHaveLength(4);
  expect(within(rows[6]).getAllByText("Unknown")).toHaveLength(4);
  expect(rows[6]).not.toHaveTextContent("Local machine");
  expect(rows[7]).toHaveTextContent("Retired");
  expect(screen.queryByText("hidden-saved-model")).not.toBeInTheDocument();
  expect(screen.queryByText("hidden-saved-host")).not.toBeInTheDocument();
  await userEvent.click(rows[1]);
  expect(onEditTeam).toHaveBeenLastCalledWith("builder");
  rows[0].focus();
  await userEvent.keyboard("{Enter}");
  expect(onEditTeam).toHaveBeenLastCalledWith("lead");
  expect(onEditTeam).toHaveBeenCalledTimes(2);
  view.unmount();
  client.clear();
});
