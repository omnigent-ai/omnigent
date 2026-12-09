import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { projectQueryKey } from "@/lib/projectQueryKey";
import * as api from "@/lib/projectsApi";
import type { MandateProposal, Project } from "@/lib/projectsApi";
import { MandateProposalBanner, mandateProposalMessage } from "./MandateProposalBanner";

const viewer = vi.hoisted(() => ({ id: null as string | null }));
vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => viewer.id }));
vi.mock("@/lib/projectsApi", async (importOriginal) => ({
  ...(await importOriginal<typeof api>()),
  getProject: vi.fn(),
}));

const proposal = (fields: Partial<MandateProposal> = {}): MandateProposal => ({
  id: "p1",
  text: "Add a rule.",
  created_at: 1,
  ...fields,
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("mandateProposalMessage", () => {
  const project = { id: "p", name: "P", main_session_id: "lead" } as Project;
  it.each([
    [
      "the Lead's change by its heading",
      [proposal({ text: "## Tests\nAdd one.", session_id: "lead" })],
      "Your Lead proposed a change to the mandate: “Tests”",
    ],
    [
      "a section replacement by its section",
      [proposal({ mode: "replace_section", section: "Reviews", text: "New.", session_id: "qa" })],
      "A change to the mandate was proposed: “Reviews”",
    ],
    [
      "a long first line, cut short",
      [proposal({ text: "x".repeat(80) })],
      `A change to the mandate was proposed: “${"x".repeat(59)}…”`,
    ],
    [
      "several changes by their count",
      [proposal(), proposal({ id: "p2" })],
      "2 proposed changes to the mandate",
    ],
  ])("names %s", (_case, proposals, message) => {
    expect(mandateProposalMessage(project, proposals)).toBe(message);
  });
});

describe("MandateProposalBanner", () => {
  function renderBanner(): QueryClient {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <CapabilitiesProvider info={{ ...FALLBACK_SERVER_INFO, project_mandate: true }}>
          <MandateProposalBanner projectId="p" projectName="P" />
        </CapabilitiesProvider>
      </QueryClientProvider>,
    );
    return client;
  }

  it("shows only to people who can accept the change", async () => {
    vi.mocked(api.getProject).mockResolvedValue({
      id: "p",
      name: "P",
      shared: true,
      config: { product_approvers: ["approver@example.com"] },
      mandate_proposals: [proposal()],
    } as Project);
    viewer.id = "approver@example.com";
    renderBanner();
    expect(await screen.findByTestId("project-mandate-proposal-banner")).toHaveTextContent(
      "Nothing changes until you accept it.",
    );
    cleanup();

    viewer.id = "member@example.com";
    const client = renderBanner();
    await waitFor(() => expect(client.getQueryData(projectQueryKey("p"))).toBeDefined());
    expect(screen.queryByTestId("project-mandate-proposal-banner")).toBeNull();
  });
});
