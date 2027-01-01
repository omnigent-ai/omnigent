// Guards work rules proposal permissions, summaries and resolution states in chat.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ } from "@/lib/permissionsApi";
import { WorkRulesProposalCard } from "./WorkRulesProposalCard";

import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { ConversationScopeContext } from "@/components/chat/conversationScope";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

function show({
  owner = true,
  creatorControls = undefined as boolean | undefined,
  level = LEVEL_MANAGE,
  state = "pending",
  stale = false,
  missing = false,
  conflict = false,
  missingAfterMutation = false,
  changes = ["Renames the kind “Task” to “Chore”.", "Edits “Chore”'s start instructions."] as
    string[] | null,
} = {}) {
  let attempted = false;
  let outcome = state;
  const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    if (path.includes("/sessions/projects"))
      return Response.json(owner ? [{ id: "project", name: "Example" }] : []);
    if (path.includes("/factory/shared-projects"))
      return Response.json({ data: [{ id: "project", name: "Example" }], next_cursor: null });
    if (path.endsWith("/factory"))
      return Response.json({
        enabled: true,
        beta_available: true,
        permission_level: level,
        creator_controls: creatorControls,
      });
    if (init?.method === "POST") {
      attempted = true;
      if (missingAfterMutation)
        return Response.json(
          { error: { code: "not_found", message: "Proposal not found" } },
          { status: 404 },
        );
      if (conflict)
        return Response.json(
          {
            error: { code: "conflict", message: "The work rules changed after this was proposed." },
          },
          { status: 409 },
        );
      outcome = path.endsWith("/accept") ? "accepted" : "dismissed";
      return Response.json({ [outcome]: true });
    }
    if (missing || (missingAfterMutation && attempted))
      return Response.json(
        { error: { code: "not_found", message: "Proposal not found" } },
        { status: 404 },
      );
    return Response.json({
      id: "a".repeat(32),
      state: outcome,
      stale: stale || (conflict && attempted),
      base_revision: "b".repeat(64),
      reasons: ["Removes the approval “Risk approval”."],
      ...(changes === null ? {} : { changes }),
      rules: { format: 3, kinds: [{ name: "Task" }], approvals: [{ name: "Technical review" }] },
    });
  });
  vi.stubGlobal("fetch", fetcher);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  client.setQueryData(["session", "lead"], {
    id: "lead",
    projectId: "project",
    labels: { "omnigent.project_identity_id": "orchestrator" },
  });
  render(
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, factory_available: true, features: { factory: true } }}
      >
        <ConversationScopeContext.Provider value="lead">
          <WorkRulesProposalCard proposalId={"a".repeat(32)} fallback={<p>Code</p>} />
        </ConversationScopeContext.Provider>
      </CapabilitiesProvider>
    </QueryClientProvider>,
  );
  return fetcher;
}

it.each(["Accept", "Dismiss"])("lets the owner %s the proposed edit", async (action) => {
  const fetcher = show();
  expect(await screen.findByText("What it changes")).toBeTruthy();
  expect(screen.getByText(/Task/)).toBeTruthy();
  expect(screen.getByText(/Risk approval/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: action }));
  await screen.findByText(action === "Accept" ? "Accepted" : "Dismissed");
  expect(
    fetcher.mock.calls.some(
      ([url, init]) => String(url).endsWith(`/${action.toLowerCase()}`) && init?.method === "POST",
    ),
  ).toBe(true);
});

it.each([
  ["Viewer", LEVEL_READ],
  ["Editor", LEVEL_EDIT],
])("shows a %s the waiting message without actions", async (_role, level) => {
  show({ owner: false, level: Number(level) });
  await screen.findByText("Waiting for the project owner or a Manager to accept");
  expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Dismiss" })).toBeNull();
});

it("disables acceptance when the proposal is stale", async () => {
  show({ stale: true });
  await screen.findByText(/This change is out of date/);
  expect((screen.getByRole("button", { name: "Accept" }) as HTMLButtonElement).disabled).toBe(true);
});

it("shows the accepted outcome", async () => {
  show({ state: "accepted" });
  await screen.findByText("Accepted");
});
it("shows unavailable for an unknown proposal or older server", async () => {
  show({ missing: true });
  await screen.findByText("This proposal is unavailable.");
});
it("refetches after a conflict and disables acceptance once the proposal is stale", async () => {
  const fetcher = show({ conflict: true });
  fireEvent.click(await screen.findByRole("button", { name: "Accept" }));
  await waitFor(() =>
    expect(screen.getByRole("alert").textContent).toContain(
      "The work rules changed after this was proposed.",
    ),
  );
  await screen.findByText(/This change is out of date/);
  expect((screen.getByRole("button", { name: "Accept" }) as HTMLButtonElement).disabled).toBe(true);
  expect(fetcher.mock.calls.filter(([, init]) => init?.method !== "POST").length).toBeGreaterThan(
    1,
  );
});

it("shows that a newer proposal replaced this one", async () => {
  show({ state: "replaced" });
  await screen.findByText("Replaced by a newer proposal");
  expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();
});

it("lets a Manager dismiss while waiting for the owner to accept", async () => {
  const fetcher = show({ owner: false, level: LEVEL_MANAGE });
  await screen.findByText("Waiting for the project owner or a Manager to accept");
  expect(
    screen.getByText("Work rules change for the project owner or a Manager to approve"),
  ).toBeTruthy();
  expect(screen.getByText("Needs the project owner or a Manager to accept because")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
  await screen.findByText("Dismissed");
  expect(
    fetcher.mock.calls.some(
      ([url, init]) => String(url).endsWith("/dismiss") && init?.method === "POST",
    ),
  ).toBe(true);
});

it("shows why acceptance is needed and the proposed changes", async () => {
  show();
  await screen.findByText("Needs your acceptance because");
  expect(screen.getByText("Work rules change for your approval")).toBeTruthy();
  expect(screen.getByText("Removes the approval “Risk approval”.")).toBeTruthy();
  expect(screen.getByText("What it changes")).toBeTruthy();
  expect(screen.getByText("Renames the kind “Task” to “Chore”.")).toBeTruthy();
  expect(screen.getByText("Edits “Chore”'s start instructions.")).toBeTruthy();
});

it("loads proposals from before change summaries were stored", async () => {
  show({ changes: null });
  await screen.findByText("Needs your acceptance because");
  expect(screen.queryByText("What it changes")).toBeNull();
  expect(screen.getByRole("button", { name: "Accept" })).toBeTruthy();
});

it("refetches a missing proposal after a failed action and hides acceptance", async () => {
  show({ missingAfterMutation: true });
  fireEvent.click(await screen.findByRole("button", { name: "Accept" }));
  await screen.findByText("This proposal is unavailable.");
  expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();
  expect(screen.getByText("Proposal not found")).toBeTruthy();
});

it.each([true, false])(
  "uses creator controls for a Manager's acceptance (%s)",
  async (creatorControls) => {
    const fetcher = show({ owner: false, creatorControls });
    await screen.findByText("What it changes");
    if (!creatorControls) {
      expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();
      expect(
        screen.getByText("Waiting for the project owner or a Manager to accept"),
      ).toBeVisible();
      return;
    }
    expect(screen.getByText("Work rules change for your approval")).toBeVisible();
    expect(screen.getByText("Needs your acceptance because")).toBeVisible();
    expect(screen.queryByText("Waiting for the project owner or a Manager to accept")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Accept" }));
    await screen.findByText("Accepted");
    expect(
      fetcher.mock.calls.some(
        ([url, init]) => String(url).endsWith("/accept") && init?.method === "POST",
      ),
    ).toBe(true);
  },
);

it("keeps the owner's acceptance when settings report creator controls false", async () => {
  const fetcher = show({ creatorControls: false });
  fireEvent.click(await screen.findByRole("button", { name: "Accept" }));
  await screen.findByText("Accepted");
  expect(
    fetcher.mock.calls.some(
      ([url, init]) => String(url).endsWith("/accept") && init?.method === "POST",
    ),
  ).toBe(true);
});
