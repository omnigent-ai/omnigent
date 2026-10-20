import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";
import { TooltipProvider } from "@/components/ui/tooltip";
import { MemoryRouter } from "react-router-dom";
import type { ServerInfo } from "@/lib/capabilities";
import { CapabilitiesContext } from "@/lib/CapabilitiesContext";
import { SidebarServerPicker } from "./SidebarServerPicker";

// Native server switching is capability-gated; browsers retain the profile
// footer with a read-only current-server section.
const getServerPicker = vi.fn();
const switchServer = vi.fn();
const openServerSetup = vi.fn();
const signOutOfServer = vi.fn();
const supportsNativeServerPicker = vi.fn();
const viewer = vi.hoisted(() => ({ id: "alice.smith@example.com" }));
const signOutOfBrowserSession = vi.hoisted(() => vi.fn());

vi.mock("@/lib/accountsApi", () => ({
  signOutOfBrowserSession: (accountsEnabled: boolean) => signOutOfBrowserSession(accountsEnabled),
}));
const runAuthDebugAction = vi.fn();

vi.mock("@/lib/nativeBridge", () => ({
  getServerPicker: () => getServerPicker(),
  switchServer: (url: string) => switchServer(url),
  openServerSetup: () => openServerSetup(),
  signOutOfServer: () => signOutOfServer(),
  supportsNativeServerPicker: () => supportsNativeServerPicker(),
  // Shortcut labels: a browser tab, without the desktop menu's Cmd/Ctrl+,.
  isNativeShell: () => false,
  supportsDesktopCommands: () => false,
  shellRoutesDesktopCommands: () => false,
  runAuthDebugAction: (id: number) => runAuthDebugAction(id),
}));

vi.mock("@/hooks/useViewerId", () => ({
  useViewerId: () => viewer.id,
}));

function renderPicker(initialEntries = ["/"], serverInfo: ServerInfo | "loading" = "loading") {
  return render(
    <CapabilitiesContext.Provider value={serverInfo}>
      <MemoryRouter initialEntries={initialEntries}>
        <TooltipProvider>
          <SidebarServerPicker />
        </TooltipProvider>
      </MemoryRouter>
    </CapabilitiesContext.Provider>,
  );
}

/** Browser server info with only the sign-in fields a test cares about. */
function browserServer(overrides: Partial<ServerInfo>): ServerInfo {
  return {
    accounts_enabled: false,
    comment_sharing_enabled: false,
    single_user: false,
    login_url: null,
    needs_setup: false,
    databricks_features: false,
    managed_sandboxes_enabled: false,
    sandbox_provider: null,
    sandbox_providers: [],
    enabled_connections: [],
    sharing_mode: "on",
    public_sharing_enabled: true,
    server_version: null,
    smart_routing_enabled: false,
    smart_routing_sources: { external: false, oss: false },
    features: {},
    harness_install_enabled: false,
    installable_harnesses: [],
    dictation_available: false,
    ...overrides,
  };
}

/**
 * Open the menu. Radix opens its dropdown on pointerdown (not click), which is
 * how the rest of the suite drives these triggers.
 */
async function openMenu() {
  const trigger = await screen.findByTestId("sidebar-server-picker");
  fireEvent.pointerDown(trigger, { button: 0, ctrlKey: false });
  return trigger;
}

beforeEach(() => {
  getServerPicker.mockReset();
  switchServer.mockReset();
  openServerSetup.mockReset();
  signOutOfServer.mockReset();
  signOutOfBrowserSession.mockReset();
  supportsNativeServerPicker.mockReset();
  supportsNativeServerPicker.mockReturnValue(true);
  viewer.id = "alice.smith@example.com";
  runAuthDebugAction.mockReset();
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("SidebarServerPicker", () => {
  it("keeps the profile footer in a browser without native server actions", async () => {
    supportsNativeServerPicker.mockReturnValue(false);
    renderPicker();

    expect(await screen.findByTestId("sidebar-server-picker")).toBeInTheDocument();
    expect(screen.getByText(window.location.host)).toHaveClass("text-sm");
    await openMenu();
    expect(screen.getByTestId("sidebar-profile-menu-settings")).toHaveAttribute(
      "href",
      "/settings",
    );
    // A browser keeps Cmd/Ctrl+Alt+, because Cmd/Ctrl+, opens its own settings.
    expect(
      Array.from(
        screen.getByTestId("sidebar-profile-menu-settings").querySelectorAll("kbd"),
        (key) => key.textContent,
      ),
    ).toEqual(["Ctrl", "Alt", ","]);
    expect(screen.getByText("Server")).toBeInTheDocument();
    expect(screen.queryByText("Connect to new server…")).toBeNull();
    expect(getServerPicker).not.toHaveBeenCalled();
  });

  it("keeps the footer and Settings when the native shell returns no picker data", async () => {
    getServerPicker.mockResolvedValue(null);
    renderPicker();

    expect(await screen.findByTestId("sidebar-server-picker")).toBeInTheDocument();
    expect(screen.getByText(window.location.host)).toBeInTheDocument();
    expect(screen.getByTestId("sidebar-profile-settings")).toHaveAttribute("href", "/settings");
  });

  it("keeps the last server list when a refresh on open returns nothing", async () => {
    getServerPicker.mockResolvedValueOnce({
      currentOrigin: "https://omni.example",
      recentServers: [],
    });
    getServerPicker.mockResolvedValue(null);
    renderPicker();
    await openMenu();
    await waitFor(() => expect(getServerPicker).toHaveBeenCalledTimes(2));
    expect(screen.getByTestId("sidebar-server-picker")).toHaveAttribute("title", "omni.example");
  });

  it.each([
    ["accounts", true],
    ["OIDC", false],
  ])("signs a browser out through the %s flow", async (_mode, accountsEnabled) => {
    supportsNativeServerPicker.mockReturnValue(false);
    renderPicker(["/"], browserServer({ accounts_enabled: accountsEnabled, login_url: "/login" }));
    await openMenu();
    fireEvent.click(await screen.findByTestId("sidebar-server-sign-out"));
    expect(signOutOfBrowserSession).toHaveBeenCalledWith(accountsEnabled);
  });

  it("hides Sign out in a browser whose server has no sign-in", async () => {
    supportsNativeServerPicker.mockReturnValue(false);
    renderPicker(["/"], browserServer({ login_url: null }));
    await openMenu();
    expect(await screen.findByText("Server")).toBeInTheDocument();
    expect(screen.queryByTestId("sidebar-server-sign-out")).toBeNull();
  });

  it("turns the footer gear into a Home link without the Settings shortcut on /settings", async () => {
    supportsNativeServerPicker.mockReturnValue(false);
    renderPicker(["/settings"]);
    const home = await screen.findByTestId("sidebar-profile-settings");
    expect(home).toHaveAttribute("href", "/");
    const button = screen.getByRole("link", { name: "Home" });
    expect(button).not.toHaveAttribute("aria-keyshortcuts");
  });

  it("shows the current host on the row and lists recents in the menu", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "http://localhost:8000",
      recentServers: [
        "http://localhost:8000/",
        "https://omnigents-3272836215725701.aws.databricksapps.com/",
        "https://omnigents-9147263058412098.aws.databricksapps.com/",
      ],
    });
    renderPicker();

    const trigger = await openMenu();
    expect(trigger).toHaveAttribute(
      "aria-label",
      "alice.smith@example.com. Server: localhost:8000. Open profile menu",
    );

    expect(await screen.findByText("Recents")).toBeInTheDocument();
    // localhost:8000 shows twice by design — once as the row's own label, once
    // as the menu's leading checked entry — and NOT a third time from recents,
    // which collapses into that entry.
    expect(screen.getAllByText("localhost:8000")).toHaveLength(2);
    expect(
      screen.getByText("omnigents-3272836215725701.aws.databricksapps.com"),
    ).toBeInTheDocument();
    expect(
      screen.getByText("omnigents-9147263058412098.aws.databricksapps.com"),
    ).toBeInTheDocument();
  });

  it("shows the viewer and server in the profile control with direct Settings access", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "http://localhost:8000",
      recentServers: [],
    });
    renderPicker();

    const initials = await screen.findByText("AS");
    expect(initials).toHaveClass("bg-secondary", "text-secondary-foreground");
    expect(initials).toHaveClass("text-sm");
    expect(initials.parentElement).toHaveClass("size-7", "after:hidden");
    expect(screen.getByText("alice.smith@example.com")).toHaveClass(
      "text-left",
      "font-medium",
      "text-ui",
    );
    expect(screen.getByText("localhost:8000")).toHaveClass(
      "text-left",
      "text-sm",
      "text-muted-foreground",
    );
    expect(screen.getByTestId("sidebar-server-picker")).toHaveClass("h-9");
    expect(screen.getByTestId("sidebar-profile-settings")).toHaveClass("size-9");
    expect(screen.getByTestId("sidebar-profile-settings")).toHaveAttribute("href", "/settings");
  });

  it("uses both initials from the local user label", async () => {
    viewer.id = "local";
    getServerPicker.mockResolvedValue({
      currentOrigin: "http://localhost:8000",
      recentServers: [],
    });
    renderPicker();

    expect(await screen.findByText("LU")).toBeInTheDocument();
  });

  it("uses the footer Settings control to return home from Settings", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "http://localhost:8000",
      recentServers: [],
    });
    renderPicker(["/settings/general"]);

    const settingsToggle = await screen.findByTestId("sidebar-profile-settings");
    expect(settingsToggle).toHaveAttribute("href", "/");
    expect(settingsToggle).toHaveAttribute("aria-label", "Home");
  });

  it("orders Settings, server actions, and Sign out as three menu sections", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "http://localhost:8000",
      recentServers: [],
      canSignOut: true,
    });
    renderPicker();
    await openMenu();

    const menu = screen.getByRole("menu");
    expect(menu).toHaveClass("min-w-[var(--radix-dropdown-menu-trigger-width)]");
    const items = within(menu).getAllByRole("menuitem");
    expect(items[0]).toHaveTextContent("Settings");
    expect(items.at(-2)).toHaveTextContent("Connect to new server…");
    expect(items.at(-1)).toHaveTextContent("Sign out of localhost:8000");
    expect(screen.getByTestId("sidebar-profile-menu-settings")).toHaveAttribute(
      "href",
      "/settings",
    );
  });

  it("shows managed servers before recents and switches to one", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "https://personal.example.com",
      managedServers: ["https://managed.example.com/ml/omnigents"],
      recentServers: ["https://managed.example.com/old-mount", "https://recent.example.com/"],
    });
    renderPicker();

    await openMenu();
    expect(await screen.findByText("Provided by your organization")).toBeInTheDocument();
    expect(screen.getAllByText("managed.example.com")).toHaveLength(1);
    expect(screen.getByText("Recents")).toBeInTheDocument();
    expect(screen.getByText("recent.example.com")).toBeInTheDocument();

    fireEvent.click(screen.getByText("managed.example.com"));
    await waitFor(() =>
      expect(switchServer).toHaveBeenCalledWith("https://managed.example.com/ml/omnigents"),
    );
  });

  it("shows a managed current server only in the organization section", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "https://managed.example.com",
      managedServers: ["https://managed.example.com/ml/omnigents"],
      recentServers: [],
    });
    renderPicker();

    await openMenu();
    expect(await screen.findByText("Provided by your organization")).toBeInTheDocument();
    // Once on the sidebar row and once as the checked managed menu item.
    expect(screen.getAllByText("managed.example.com")).toHaveLength(2);
    expect(screen.queryByText("Recents")).toBeNull();
  });

  it("switches to a recent server on select", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "http://localhost:8000",
      recentServers: ["https://other.example.com/"],
    });
    renderPicker();

    await openMenu();
    fireEvent.click(await screen.findByText("other.example.com"));

    await waitFor(() => expect(switchServer).toHaveBeenCalledWith("https://other.example.com/"));
  });

  it("opens the shell's setup page from 'Connect to new server…'", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "http://localhost:8000",
      recentServers: [],
    });
    renderPicker();

    await openMenu();
    fireEvent.click(await screen.findByText("Connect to new server…"));

    await waitFor(() => expect(openServerSetup).toHaveBeenCalled());
  });

  it("still offers 'Connect to new server…' with no recents", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "http://localhost:8000",
      recentServers: [],
    });
    renderPicker();

    await openMenu();

    // Only the current server is listed — but the menu is never a dead end.
    expect(await screen.findByText("Connect to new server…")).toBeInTheDocument();
  });

  it("falls back to the raw string when an origin won't parse as a URL", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "not-a-url",
      recentServers: ["also-not-a-url"],
    });
    renderPicker();

    const trigger = await openMenu();
    expect(trigger).toHaveAttribute(
      "aria-label",
      "alice.smith@example.com. Server: not-a-url. Open profile menu",
    );

    // Unparseable recents survive as-is rather than being dropped, so a
    // hand-edited settings file stays switchable instead of invisible.
    expect(await screen.findByText("also-not-a-url")).toBeInTheDocument();
  });

  it("tells apart two workspaces behind one account host", async () => {
    // Sign-in moved this window to workspace 1's own host; the shell names the pick.
    getServerPicker.mockResolvedValue({
      currentOrigin: "https://dbc-1.cloud.databricks.com",
      currentServer: "https://accounts.example.com/omnigent?o=1",
      recentServers: ["https://accounts.example.com/?o=1", "https://accounts.example.com/?o=2"],
    });
    renderPicker();
    // The row names the picked host, not the workspace host sign-in moved to.
    expect(await screen.findByText("accounts.example.com")).toBeInTheDocument();
    await openMenu();
    // Workspace 2 stays a switch target even though it shares the account origin.
    const items = screen.getAllByRole("menuitem");
    const other = items.find(
      (item) =>
        !item.hasAttribute("data-disabled") &&
        /accounts\.example\.com/.test(item.textContent ?? ""),
    );
    expect(other).toBeDefined();
    fireEvent.click(other!);
    await waitFor(() =>
      expect(switchServer).toHaveBeenCalledWith("https://accounts.example.com/?o=2"),
    );
  });

  it("tells apart two workspaces on the page's own host", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "https://shared.example.com",
      currentServer: "https://shared.example.com/omnigent?o=1",
      recentServers: ["https://shared.example.com/?o=1", "https://shared.example.com/?o=2"],
    });
    renderPicker();
    await openMenu();
    const rows = screen
      .getAllByRole("menuitem")
      .filter((item) => /shared\.example\.com/.test(item.textContent ?? ""));
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveAttribute("data-disabled");
    expect(rows[0]).toHaveTextContent("shared.example.com · 1");
    expect(rows[1]).toHaveTextContent("shared.example.com · 2");
    fireEvent.click(rows[1]);
    await waitFor(() =>
      expect(switchServer).toHaveBeenCalledWith("https://shared.example.com/?o=2"),
    );
  });

  it.each([
    [
      "the current server names none",
      "https://shared.example.com/omnigent",
      "https://shared.example.com/?o=2",
    ],
    [
      "the saved server names none",
      "https://shared.example.com/omnigent?o=2",
      "https://shared.example.com/",
    ],
  ])("keeps another workspace on the page's own host when %s", async (_case, current, saved) => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "https://shared.example.com",
      currentServer: current,
      recentServers: [saved],
    });
    renderPicker();
    await openMenu();
    const savedRow = screen
      .getAllByRole("menuitem")
      .find(
        (item) =>
          !item.hasAttribute("data-disabled") &&
          /shared\.example\.com/.test(item.textContent ?? ""),
      );
    expect(savedRow).toBeDefined();
    fireEvent.click(savedRow!);
    await waitFor(() => expect(switchServer).toHaveBeenCalledWith(saved));
  });

  it("names a recent by the server the user picked for it", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "http://localhost:8000",
      recentServers: ["http://localhost:8000/", "https://dbc-1.cloud.databricks.com/omnigent"],
      recentLabels: {
        "https://dbc-1.cloud.databricks.com/omnigent": "https://accounts.example.com/omnigent?o=1",
      },
    });
    renderPicker();
    await openMenu();
    expect(screen.queryByText("dbc-1.cloud.databricks.com")).toBeNull();
    fireEvent.click(await screen.findByText("accounts.example.com"));
    // The switch still goes to the workspace host, where the sign-in is.
    await waitFor(() =>
      expect(switchServer).toHaveBeenCalledWith("https://dbc-1.cloud.databricks.com/omnigent"),
    );
  });

  it("folds a recent into the managed server it was reached through", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "http://localhost:8000",
      managedServers: ["https://accounts.example.com/omnigent?o=1"],
      recentServers: ["http://localhost:8000/", "https://dbc-1.cloud.databricks.com/omnigent"],
      recentLabels: {
        "https://dbc-1.cloud.databricks.com/omnigent": "https://accounts.example.com/omnigent?o=1",
      },
    });
    renderPicker();
    await openMenu();
    // Listed once, as managed; selecting it switches through the recent's host.
    expect(screen.getAllByText("accounts.example.com")).toHaveLength(1);
    fireEvent.click(screen.getByText("accounts.example.com"));
    await waitFor(() =>
      expect(switchServer).toHaveBeenCalledWith("https://dbc-1.cloud.databricks.com/omnigent"),
    );
  });

  it("names managed servers from the organization's server names", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "https://dbc-1.cloud.databricks.com",
      managedServers: ["https://dbc-1.cloud.databricks.com/?o=1", "https://two.example.com/"],
      managedServerNames: { "https://dbc-1.cloud.databricks.com/?o=1": "Engineering" },
      recentServers: [],
    });
    renderPicker();
    // The row names the current, managed server by its name.
    expect(await screen.findByText("Engineering")).toBeInTheDocument();
    await openMenu();
    expect(screen.getAllByText("Engineering").length).toBeGreaterThan(1);
    // An unnamed one keeps its host.
    expect(screen.getByText("two.example.com")).toBeInTheDocument();
  });

  it("shows names servers gave themselves, with their hosts", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "https://omni.example",
      recentServers: [
        "https://omni.example/",
        "https://staging.example/",
        "https://plain.example/",
      ],
      serverNames: {
        "https://omni.example": "Acme Engineering",
        "https://staging.example": "Acme Staging",
      },
    });
    renderPicker();
    const trigger = await openMenu();
    expect(trigger).toHaveAttribute(
      "aria-label",
      "alice.smith@example.com. Server: Acme Engineering (omni.example). Open profile menu",
    );
    // The current entry and the other named recent both keep their host visible.
    expect(screen.getAllByText("Acme Engineering").length).toBeGreaterThan(1);
    expect(screen.getByText("omni.example")).toBeInTheDocument();
    expect(screen.getByText("Acme Staging")).toBeInTheDocument();
    expect(screen.getByText("staging.example")).toBeInTheDocument();
    expect(screen.getByText("plain.example")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Acme Staging"));
    await waitFor(() => expect(switchServer).toHaveBeenCalledWith("https://staging.example/"));
  });

  it("doesn't repeat a name that is just the host", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "https://omni.example",
      recentServers: [],
      serverNames: { "https://omni.example": "omni.example" },
    });
    renderPicker();
    const trigger = await openMenu();
    expect(trigger).toHaveAttribute(
      "aria-label",
      "alice.smith@example.com. Server: omni.example. Open profile menu",
    );
  });

  it("names an unnamed managed server from its manifest, with its host", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "http://localhost:8000",
      managedServers: ["https://omni.example/"],
      serverNames: { "https://omni.example": "Acme Eng" },
      recentServers: [],
    });
    renderPicker();
    await openMenu();
    expect(screen.getByText("Acme Eng")).toBeInTheDocument();
    expect(screen.getByText("omni.example")).toBeInTheDocument();
  });

  it("prefers the organization's name over the server's own", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "https://omni.example",
      managedServers: ["https://omni.example/"],
      managedServerNames: { "https://omni.example/": "Engineering" },
      serverNames: { "https://omni.example": "Self-chosen" },
      recentServers: [],
    });
    renderPicker();
    expect(await screen.findByText("Engineering")).toBeInTheDocument();
    expect(screen.queryByText("Self-chosen")).toBeNull();
  });

  it("offers Sign out when the shell owns the server's sign-in", async () => {
    signOutOfServer.mockResolvedValue(true);
    getServerPicker.mockResolvedValue({
      currentOrigin: "https://omni.example",
      recentServers: [],
      canSignOut: true,
    });
    renderPicker();
    await openMenu();
    fireEvent.click(await screen.findByText("Sign out of omni.example"));
    await waitFor(() => expect(signOutOfServer).toHaveBeenCalledOnce());
  });

  it("reports a sign-out the shell couldn't complete", async () => {
    const errorToast = vi.spyOn(toast, "error").mockImplementation(() => "id");
    signOutOfServer.mockResolvedValue(false);
    getServerPicker.mockResolvedValue({
      currentOrigin: "https://omni.example",
      recentServers: [],
      canSignOut: true,
    });
    renderPicker();
    await openMenu();
    fireEvent.click(await screen.findByText("Sign out of omni.example"));
    await waitFor(() =>
      expect(errorToast).toHaveBeenCalledWith("Couldn't sign out of omni.example"),
    );
    errorToast.mockRestore();
  });

  it("hides Sign out when the shell can't sign the server out", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "http://localhost:8000",
      recentServers: [],
    });
    renderPicker();
    await openMenu();
    expect(await screen.findByText("Connect to new server…")).toBeInTheDocument();
    expect(screen.queryByTestId("sidebar-server-sign-out")).toBeNull();
    // Shells that don't ask for them get neither Reload nor debug faults.
    expect(screen.queryByTestId("sidebar-server-reload")).toBeNull();
    expect(screen.queryByText("Debug authentication")).toBeNull();
  });

  it("reloads the page when the shell offers Reload", async () => {
    const reload = vi.fn();
    vi.stubGlobal("location", { ...window.location, reload });
    getServerPicker.mockResolvedValue({
      currentOrigin: "https://omni.example",
      recentServers: [],
      offersReload: true,
    });
    renderPicker();
    await openMenu();
    fireEvent.click(await screen.findByTestId("sidebar-server-reload"));
    expect(reload).toHaveBeenCalledOnce();
  });

  it("lists the shell's debug faults and runs the picked one", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "https://omni.example",
      recentServers: [],
      canSignOut: true,
      debugActions: [
        { id: 20_101, label: "Clear Session Cookie" },
        { id: 20_102, label: "Clear Refresh Token" },
      ],
    });
    renderPicker();
    await openMenu();
    expect(await screen.findByText("Debug authentication")).toBeInTheDocument();
    expect(screen.getByText("Clear Session Cookie")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Clear Refresh Token"));
    expect(runAuthDebugAction).toHaveBeenCalledExactlyOnceWith(20_102);
  });

  it("doesn't offer the workspace host it moved to as another server", async () => {
    getServerPicker.mockResolvedValue({
      currentOrigin: "https://dbc-1.cloud.databricks.com",
      currentServer: "https://accounts.example.com/omnigent?o=1",
      managedServers: ["https://dbc-1.cloud.databricks.com/"],
      recentServers: ["https://accounts.example.com/?o=1"],
    });
    renderPicker();
    await openMenu();
    const managedRow = screen
      .getAllByRole("menuitem")
      .find((item) => /dbc-1\.cloud\.databricks\.com/.test(item.textContent ?? ""));
    expect(managedRow).toHaveAttribute("data-disabled");
  });
});
