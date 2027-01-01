import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useSharing, useSetSharing } from "@/hooks/useSharing";
import { AdminGeneralPage } from "./AdminGeneralPage";

/** Settings rows read shell support through queries, as under the app. */
const queryClient = () => new QueryClient({ defaultOptions: { queries: { retry: false } } });

const mocks = vi.hoisted(() => ({
  isAdmin: true,
  singleUser: false,
  nestedAgents: true,
  advisorAvailable: false,
  advisor: undefined as { can_manage_workspace: boolean } | undefined,
}));
vi.mock("@/hooks/useIsAdmin", () => ({ useIsAdmin: () => mocks.isAdmin }));
vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () => ({ single_user: mocks.singleUser, sibling_sessions: mocks.nestedAgents }),
}));
vi.mock("@/hooks/useSharing", () => ({ useSharing: vi.fn(), useSetSharing: vi.fn() }));
vi.mock("@/hooks/useProactiveAgentSettings", () => ({
  useProactiveAgentSettings: () => ({
    available: mocks.advisorAvailable || mocks.advisor !== undefined,
    settings: mocks.advisor,
  }),
}));
vi.mock("@/components/ProactiveAgentAdminControls", () => ({
  ProactiveAgentAdminControls: () => <div data-testid="advisor-admin-controls" />,
}));
vi.mock("@/components/ProactiveAgentSettingControl", () => ({
  ProactiveAgentSettingControl: ({ scope, children }: { scope: string; children?: ReactNode }) => (
    <div data-testid={`advisor-control-${scope}`}>{children}</div>
  ),
}));
const mutate = vi.fn();

function renderPage() {
  return render(
    <QueryClientProvider client={queryClient()}>
      <MemoryRouter>
        <AdminGeneralPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.isAdmin = true;
  mocks.singleUser = false;
  mocks.nestedAgents = true;
  mocks.advisorAvailable = false;
  mocks.advisor = undefined;
  vi.mocked(useSharing).mockReturnValue({
    data: {
      sibling_session_destinations: "any_host",
      sibling_session_destinations_editable: true,
      sibling_session_destinations_options: [
        "current_host",
        "current_host_or_new_sandbox",
        "any_host",
      ],
    },
  } as never);
  vi.mocked(useSetSharing).mockReturnValue({ mutate, isPending: false } as never);
});
afterEach(cleanup);

describe("AdminGeneralPage", () => {
  it("shows the workspace Omni Advisor switch when the server offers it", () => {
    mocks.nestedAgents = false;
    mocks.advisor = { can_manage_workspace: true };
    renderPage();
    expect(screen.getByTestId("advisor-control-workspace")).toBeInTheDocument();
    expect(screen.getByTestId("advisor-admin-controls")).toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: "Nested agent destinations" })).toBeNull();
  });

  it("hides the Omni Advisor switch from callers who cannot manage it", () => {
    mocks.advisor = { can_manage_workspace: false };
    renderPage();
    expect(screen.queryByTestId("advisor-control-workspace")).toBeNull();
    expect(screen.queryByTestId("advisor-admin-controls")).toBeNull();
    expect(screen.queryByTestId("settings-group-admin-proactive-agent")).toBeNull();
  });

  it("keeps the Omni Advisor group while its settings are loading or failed to load", () => {
    // The control itself shows the loading or failure state; the page must not
    // drop the group just because the settings are not in hand yet.
    mocks.nestedAgents = false;
    mocks.advisorAvailable = true;
    renderPage();
    expect(screen.getByTestId("settings-group-admin-proactive-agent")).toBeInTheDocument();
    expect(screen.getByTestId("advisor-control-workspace")).toBeInTheDocument();
  });

  it.each(["disabled", "non-admin"])("does not expose destinations when %s", (mode) => {
    mocks.nestedAgents = mode !== "disabled";
    mocks.isAdmin = mode !== "non-admin";
    renderPage();
    expect(screen.queryByRole("combobox", { name: "Nested agent destinations" })).toBeNull();
    expect(useSharing).toHaveBeenLastCalledWith({ enabled: false });
  });

  it("permits the local single-user administrator", () => {
    mocks.isAdmin = false;
    mocks.singleUser = true;
    renderPage();
    expect(screen.getByRole("combobox", { name: "Nested agent destinations" })).toBeEnabled();
    expect(useSharing).toHaveBeenLastCalledWith({ enabled: true });
  });

  it("saves the selected destinations", async () => {
    renderPage();
    expect(screen.getByRole("heading", { name: "Admin settings" })).toBeInTheDocument();
    const trigger = screen.getByRole("combobox", { name: "Nested agent destinations" });
    expect(trigger).toHaveTextContent("Any available host");
    expect(trigger).not.toHaveAccessibleDescription(/Managed by this deployment/);
    fireEvent.click(trigger);
    fireEvent.click(await screen.findByRole("option", { name: /Current host or new sandbox/ }));
    expect(mutate).toHaveBeenCalledWith(
      { sibling_session_destinations: "current_host_or_new_sandbox" },
      expect.anything(),
    );
  });

  it("disables deployment-managed destinations", () => {
    const state = vi.mocked(useSharing)().data!;
    vi.mocked(useSharing).mockReturnValue({
      data: { ...state, sibling_session_destinations_editable: false },
    } as never);
    renderPage();
    const trigger = screen.getByRole("combobox", { name: "Nested agent destinations" });
    expect(trigger).toBeDisabled();
    expect(trigger).toHaveAccessibleDescription(/Managed by this deployment/);
    expect(mutate).not.toHaveBeenCalled();
  });

  it("shows a settings-load failure", () => {
    vi.mocked(useSharing).mockReturnValue({ error: new Error("Load failed") } as never);
    renderPage();
    expect(screen.getByRole("alert")).toHaveTextContent("Load failed");
  });

  it("offers only advertised choices and displays save errors", async () => {
    const state = vi.mocked(useSharing)().data!;
    vi.mocked(useSharing).mockReturnValue({
      data: { ...state, sibling_session_destinations_options: ["any_host", "current_host"] },
    } as never);
    mutate.mockImplementationOnce((_value, { onError }) => onError(new Error("Save failed")));
    renderPage();
    fireEvent.click(screen.getByRole("combobox", { name: "Nested agent destinations" }));
    expect(screen.queryByRole("option", { name: /Current host or new sandbox/ })).toBeNull();
    fireEvent.click(await screen.findByRole("option", { name: /Current host only/ }));
    expect(screen.getByRole("alert")).toHaveTextContent("Save failed");
  });
});
