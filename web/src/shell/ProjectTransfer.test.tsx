import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  getProject,
  getProjectTransfer,
  listProjectShares,
  offerProjectTransfer,
  type ProjectTransfer,
  type ProjectTransferState,
  resolveProjectTransfer,
} from "@/lib/projectsApi";
import { ProjectTransferBanner, ProjectTransferSection } from "./ProjectTransfer";

vi.mock("@/lib/projectsApi", () => ({
  getProject: vi.fn(),
  getProjectTransfer: vi.fn(),
  listProjectShares: vi.fn(),
  offerProjectTransfer: vi.fn(),
  resolveProjectTransfer: vi.fn(),
}));
const serverInfo = vi.hoisted(() => ({ current: { project_transfers: true } as object }));
vi.mock("@/lib/CapabilitiesContext", () => ({ useServerInfo: () => serverInfo.current }));
vi.mock("./NewChatDialog", () => ({
  ConnectHostInstructions: () => <div data-testid="connect-host-instructions" />,
}));

const OWNER = "owner@example.com";
const MEMBER = "pat@example.com";

const offer: ProjectTransfer = {
  id: "t1",
  project_id: "proj_1",
  from_user_id: OWNER,
  to_user_id: MEMBER,
  old_owner_role: "manager",
  keep_old_owner_approver: true,
  status: "offered",
  created_at: 1_800_000_000,
  expires_at: 1_800_604_800,
};

function state(
  transfer: ProjectTransfer | null,
  blockers: ProjectTransferState["accept_blockers"] = [],
): ProjectTransferState {
  return { project_id: "proj_1", transfer, accept_blockers: blockers };
}

function viewAs(shared: boolean, transferState: ProjectTransferState) {
  vi.mocked(getProject).mockResolvedValue({
    id: "proj_1",
    name: "Demo board",
    owner_user_id: OWNER,
    shared,
  } as Awaited<ReturnType<typeof getProject>>);
  vi.mocked(getProjectTransfer).mockResolvedValue(transferState);
}

function renderWithClient(node: React.ReactNode) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={queryClient}>{node}</QueryClientProvider>);
}

beforeEach(() => {
  serverInfo.current = { project_transfers: true };
  vi.mocked(listProjectShares).mockResolvedValue({
    owner_user_id: OWNER,
    viewer_role: "owner",
    data: [{ user_id: MEMBER, created_at: 1, role: "member" }],
  });
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("ProjectTransferSection", () => {
  it("lets the owner offer the project to a member with their choices", async () => {
    viewAs(false, state(null));
    vi.mocked(offerProjectTransfer).mockResolvedValue(state({ ...offer, old_owner_role: "leave" }));
    renderWithClient(<ProjectTransferSection projectId="proj_1" />);

    fireEvent.click(await screen.findByTestId("project-transfer-start"));
    const send = await screen.findByTestId("project-transfer-send");
    expect((send as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByTestId("project-transfer-recipient"));
    fireEvent.click(await screen.findByRole("option", { name: MEMBER }));
    fireEvent.click(screen.getByTestId("project-transfer-leave"));
    fireEvent.click(screen.getByTestId("project-transfer-keep-approver"));
    fireEvent.click(send);

    await waitFor(() =>
      expect(offerProjectTransfer).toHaveBeenCalledWith("proj_1", {
        user_id: MEMBER,
        old_owner_role: "leave",
        keep_old_owner_approver: false,
      }),
    );
    expect(await screen.findByTestId("project-transfer-pending")).toBeTruthy();
    expect(screen.getByText(/leaves the project/)).toBeTruthy();
  });

  it("lets the owner withdraw an open offer", async () => {
    viewAs(false, state(offer));
    vi.mocked(resolveProjectTransfer).mockResolvedValue(state(null));
    renderWithClient(<ProjectTransferSection projectId="proj_1" />);

    fireEvent.click(await screen.findByTestId("project-transfer-withdraw"));

    await waitFor(() =>
      expect(resolveProjectTransfer).toHaveBeenCalledWith("proj_1", "t1", "withdraw"),
    );
    expect(await screen.findByTestId("project-transfer-start")).toBeTruthy();
  });

  it("keeps Accept off until the recipient connects a host, and shows how", async () => {
    viewAs(true, state(offer, ["no_host"]));
    renderWithClient(<ProjectTransferSection projectId="proj_1" />);

    const accept = await screen.findByTestId("project-transfer-accept");
    expect((accept as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText(/Connect your Omnigent host first/)).toBeTruthy();
    fireEvent.click(screen.getByText("Show how"));
    expect(screen.getByTestId("connect-host-instructions")).toBeTruthy();
  });

  it("asks for a new name when the recipient already uses this one, then accepts", async () => {
    viewAs(true, state(offer, ["name_taken"]));
    vi.mocked(resolveProjectTransfer).mockResolvedValue(state({ ...offer, status: "accepted" }));
    renderWithClient(<ProjectTransferSection projectId="proj_1" />);

    const accept = await screen.findByTestId("project-transfer-accept");
    expect((accept as HTMLButtonElement).disabled).toBe(true);
    fireEvent.change(screen.getByTestId("project-transfer-new-name"), {
      target: { value: " Demo board 2 " },
    });
    fireEvent.click(accept);

    await waitFor(() =>
      expect(resolveProjectTransfer).toHaveBeenCalledWith("proj_1", "t1", "accept", "Demo board 2"),
    );
  });

  it("lets the recipient decline", async () => {
    viewAs(true, state(offer));
    vi.mocked(resolveProjectTransfer).mockResolvedValue(state({ ...offer, status: "declined" }));
    renderWithClient(<ProjectTransferSection projectId="proj_1" />);

    fireEvent.click(await screen.findByTestId("project-transfer-decline"));

    await waitFor(() =>
      expect(resolveProjectTransfer).toHaveBeenCalledWith("proj_1", "t1", "decline", undefined),
    );
  });

  it("lets the new owner finish a handover that was interrupted", async () => {
    viewAs(false, state({ ...offer, status: "accepted", summary: {} }));
    vi.mocked(resolveProjectTransfer).mockResolvedValue(
      state({ ...offer, status: "accepted", summary: { handover_complete: true } }),
    );
    renderWithClient(<ProjectTransferSection projectId="proj_1" />);

    fireEvent.click(await screen.findByTestId("project-transfer-finish"));

    await waitFor(() =>
      expect(resolveProjectTransfer).toHaveBeenCalledWith("proj_1", "t1", "accept"),
    );
    expect(await screen.findByTestId("project-transfer-accepted")).toBeTruthy();
  });

  it("shows nothing to other members or on a server without transfers", async () => {
    viewAs(true, state(null));
    const { container } = renderWithClient(<ProjectTransferSection projectId="proj_1" />);
    await waitFor(() => expect(getProjectTransfer).toHaveBeenCalled());
    expect(container.innerHTML).toBe("");
    cleanup();

    serverInfo.current = { project_transfers: false };
    viewAs(false, state(null));
    const older = renderWithClient(<ProjectTransferSection projectId="proj_1" />);
    await waitFor(() => expect(getProject).toHaveBeenCalled());
    expect(older.container.innerHTML).toBe("");
  });
});

describe("ProjectTransferBanner", () => {
  it("tells the recipient about the offer and opens it", async () => {
    viewAs(true, state(offer));
    const onReview = vi.fn();
    renderWithClient(<ProjectTransferBanner projectId="proj_1" onReview={onReview} />);

    expect((await screen.findByTestId("project-transfer-banner")).textContent).toContain(OWNER);
    fireEvent.click(screen.getByText("Review the offer"));
    expect(onReview).toHaveBeenCalled();
  });

  it("never asks the owner", async () => {
    viewAs(false, state(offer));
    const { container } = renderWithClient(
      <ProjectTransferBanner projectId="proj_1" onReview={() => {}} />,
    );
    await waitFor(() => expect(getProject).toHaveBeenCalled());
    expect(container.innerHTML).toBe("");
    expect(getProjectTransfer).not.toHaveBeenCalled();
  });
});
