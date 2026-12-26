import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { WorkRulesProposalCard } from "./WorkRulesProposalCard";

const project = vi.hoisted(() => ({ owner: true }));
vi.mock("./useFenceCardProject", () => ({
  useFenceCardProject: () => ({
    projectId: "project",
    owner: project.owner,
    loading: false,
    settings: { data: { enabled: true, beta_available: true } },
  }),
}));

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  project.owner = true;
});

function show({
  owner = true,
  state = "pending",
  stale = false,
  missing = false,
  conflict = false,
} = {}) {
  project.owner = owner;
  let outcome = state;
  const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = String(input);
    if (init?.method === "POST") {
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
    if (missing)
      return Response.json(
        { error: { code: "not_found", message: "Proposal not found" } },
        { status: 404 },
      );
    return Response.json({
      id: "a".repeat(32),
      state: outcome,
      stale,
      base_revision: "b".repeat(64),
      reasons: ["Removes the approval “Risk approval”."],
      rules: { format: 3, kinds: [{ name: "Task" }], approvals: [{ name: "Technical review" }] },
    });
  });
  vi.stubGlobal("fetch", fetcher);
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <WorkRulesProposalCard proposalId={"a".repeat(32)} fallback={<p>Code</p>} />
    </QueryClientProvider>,
  );
  return fetcher;
}

it.each(["Accept", "Dismiss"])("lets the owner %s the proposed edit", async (action) => {
  const fetcher = show();
  expect(await screen.findByText("Kinds:")).toBeTruthy();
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

it("shows other viewers who can accept", async () => {
  show({ owner: false });
  await screen.findByText("Waiting for the project owner");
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
it("shows the conflict message when rules change during acceptance", async () => {
  show({ conflict: true });
  fireEvent.click(await screen.findByRole("button", { name: "Accept" }));
  await waitFor(() =>
    expect(screen.getByRole("alert").textContent).toContain(
      "The work rules changed after this was proposed.",
    ),
  );
});

it("shows that a newer proposal replaced this one", async () => {
  show({ state: "replaced" });
  await screen.findByText("Replaced by a newer proposal");
  expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();
});
