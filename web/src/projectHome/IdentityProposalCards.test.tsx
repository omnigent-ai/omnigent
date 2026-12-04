import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import * as api from "@/lib/projectsApi";
import { IdentityProposalCards } from "./IdentityProposalCards";

vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({ project_identity_proposals: true }),
}));
vi.mock("@/lib/projectsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof api>()),
  getProject: vi.fn(),
  listIdentityProposals: vi.fn(),
  acceptIdentityProposal: vi.fn(),
  dismissIdentityProposal: vi.fn(),
}));

const PROPOSAL: api.IdentityProposal = {
  id: "proposal",
  identity_id: "reviewer",
  identity_name: "Reviewer",
  instructions: "Review every change.\nCheck the docs too.",
  current_instructions: "Review every change.",
  reason: "The owner asked for docs checks.",
  stale: false,
  created_at: Math.floor(Date.now() / 1000),
  proposed_by: "Lead",
  session_id: "lead-session",
  ticket_id: "ticket",
};

const clients: QueryClient[] = [];
function renderCards(props: Partial<Parameters<typeof IdentityProposalCards>[0]> = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  clients.push(client);
  const onAccepted = vi.fn();
  const view = render(
    <IdentityProposalCards projectId="project" onAccepted={onAccepted} {...props} />,
    {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    },
  );
  return { ...view, onAccepted };
}

function viewAs(shared: boolean) {
  vi.mocked(api.getProject).mockResolvedValue({ id: "project", name: "Shipping", shared });
}

beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(api.listIdentityProposals).mockResolvedValue([PROPOSAL]);
  vi.mocked(api.acceptIdentityProposal).mockResolvedValue({
    id: "proposal",
    identity_id: "reviewer",
    accepted: true,
  });
  vi.mocked(api.dismissIdentityProposal).mockResolvedValue({
    id: "proposal",
    identity_id: "reviewer",
    accepted: false,
  });
});
afterEach(() => {
  cleanup();
  clients.splice(0).forEach((client) => client.clear());
});

describe("Identity proposal cards", () => {
  it("gives the owner the reason, the diff and one-click approval", async () => {
    viewAs(false);
    const { onAccepted } = renderCards({ ticketId: "ticket" });
    const card = await screen.findByRole("region", {
      name: "Proposed change to Reviewer's instructions",
    });
    expect(card).toHaveTextContent("The owner asked for docs checks.");
    expect(card).toHaveTextContent("Lead · just now");
    const added = screen.getByTestId("identity-proposal-diff").querySelector('[data-kind="added"]');
    expect(added).toHaveTextContent("Check the docs too.");
    await userEvent.click(screen.getByTestId("identity-proposal-approve"));
    await waitFor(() => expect(onAccepted).toHaveBeenCalledWith(PROPOSAL));
    expect(api.acceptIdentityProposal).toHaveBeenCalledWith("project", "proposal");
  });

  it("only lets the owner dismiss a proposal whose text changed", async () => {
    viewAs(false);
    vi.mocked(api.listIdentityProposals).mockResolvedValue([{ ...PROPOSAL, stale: true }]);
    const { onAccepted } = renderCards();
    expect(await screen.findByTestId("identity-proposal-stale")).toHaveTextContent(
      "can't be approved",
    );
    expect(screen.getByTestId("identity-proposal-approve")).toBeDisabled();
    await userEvent.click(screen.getByTestId("identity-proposal-dismiss"));
    await waitFor(() =>
      expect(api.dismissIdentityProposal).toHaveBeenCalledWith("project", "proposal"),
    );
    expect(onAccepted).not.toHaveBeenCalled();
  });

  it("shows members one quiet line with the change behind a toggle, and no buttons", async () => {
    viewAs(true);
    renderCards({ ticketId: "ticket" });
    const toggle = await screen.findByRole("button", {
      name: /Proposed change to Reviewer's instructions · Waiting for the project owner/,
    });
    await waitFor(() => expect(toggle).toHaveAttribute("aria-expanded", "false"));
    expect(screen.queryByTestId("identity-proposal-diff")).toBeNull();
    expect(screen.queryByTestId("identity-proposal-approve")).toBeNull();
    await userEvent.click(toggle);
    expect(screen.getByTestId("identity-proposal-diff")).toBeInTheDocument();
    expect(screen.queryByTestId("identity-proposal-approve")).toBeNull();
  });

  it("renders nothing, not even a wrapper, when no proposal matches", async () => {
    viewAs(false);
    const { container } = renderCards({ ticketId: "another-ticket" });
    await waitFor(() => expect(api.listIdentityProposals).toHaveBeenCalled());
    expect(container).toBeEmptyDOMElement();
  });

  it("holds Approve while the open editor has unsaved edits, and says why", async () => {
    viewAs(false);
    renderCards({ blockedReason: "Save or discard your edits to the instructions first." });
    expect(await screen.findByTestId("identity-proposal-blocked")).toHaveTextContent(
      "Save or discard your edits to the instructions first.",
    );
    expect(screen.getByTestId("identity-proposal-approve")).toBeDisabled();
    expect(screen.getByTestId("identity-proposal-dismiss")).toBeEnabled();
  });

  it("names the Lead's charter", async () => {
    viewAs(false);
    vi.mocked(api.listIdentityProposals).mockResolvedValue([
      { ...PROPOSAL, identity_id: "orchestrator", identity_name: "Lead" },
    ]);
    renderCards({ identityId: "orchestrator" });
    expect(
      await screen.findByRole("region", { name: "Proposed change to the Lead's charter" }),
    ).toHaveTextContent("It applies on the Lead's next turn or session start.");
  });
});
