// Tests for the Settings nav model + sidebar body (settingsNav).
//
// Covers the mobile-specific behavior: keyboard shortcuts is hidden on mobile
// (max-md:hidden), and "Back" does NOT close the sidebar overlay
// on a plain tap (no onNavClick) so mobile lands back on the conversation list
// instead of the homepage. Section links still close it.

import { cleanup, fireEvent, render, renderHook, screen } from "@testing-library/react";
import { SettingsIcon } from "lucide-react";
import type { ReactNode } from "react";
import { MemoryRouter, useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { TooltipProvider } from "@/components/ui/tooltip";
import { SERVER_INFO_OFFLINE_FALLBACK } from "@/lib/bootCapabilities";

const mocks = vi.hoisted(() => ({
  accountsEnabled: false,
  // login_url: non-null for any sign-in mode (accounts OR OIDC), null in
  // header mode. Gates the Account section.
  loginUrl: null as string | null,
  // single_user: the server's explicit single-user marker. A multi-user
  // header-auth deploy reports false even though it has no accounts / login,
  // so this is the ONLY signal that hides account/sharing chrome.
  singleUser: false,
  // user_directory_available: whether the server mounts GET /auth/users, which
  // Members reads. False in header mode and for a custom auth provider.
  userDirectory: true as boolean | undefined,
  // sharing_settings_editable: whether an admin can change any setting on the
  // Sharing page. False where the deployment sets every one of them itself.
  sharingSettings: true as boolean | undefined,
  isAdmin: false,
  agentInstall: false,
  enabledConnections: [] as string[],
  nestedAgents: false,
  advisor: false,
  memory: false as boolean | undefined,
  loading: false,
  // The embed's stand-in while a slow /v1/info boot probe hasn't answered.
  bootFallback: false,
}));

vi.mock("@/lib/CapabilitiesContext", () => ({
  useServerInfo: () =>
    mocks.loading
      ? "loading"
      : mocks.bootFallback
        ? SERVER_INFO_OFFLINE_FALLBACK
        : {
            accounts_enabled: mocks.accountsEnabled,
            login_url: mocks.loginUrl,
            single_user: mocks.singleUser,
            user_directory_available: mocks.userDirectory,
            sharing_settings_editable: mocks.sharingSettings,
            agent_install: mocks.agentInstall,
            enabled_connections: mocks.enabledConnections,
            sibling_sessions: mocks.nestedAgents,
            proactive_agent_available: mocks.advisor,
            memory: mocks.memory,
          },
}));
// Admin gating is now mode-agnostic, sourced from `/v1/me` via useIsAdmin
// (not the accounts-only `/auth/me` useMe hook), so the Admin group appears
// under OIDC too.
vi.mock("@/hooks/useIsAdmin", () => ({
  useIsAdmin: () => mocks.isAdmin,
}));

import {
  SettingsSidebarBody,
  settingsNavGroups,
  settingsSectionTitle,
  useSettingsRoute,
  useTrackSettingsReturn,
} from "./settingsNav";

function renderBody(opts: { onNavClick?: () => void; harnessesOffered?: boolean } = {}) {
  const onNavClick = opts.onNavClick ?? vi.fn();
  render(
    <TooltipProvider>
      <MemoryRouter initialEntries={["/settings/appearance"]}>
        <SettingsSidebarBody onNavClick={onNavClick} harnessesOffered={opts.harnessesOffered} />
      </MemoryRouter>
    </TooltipProvider>,
  );
  return { onNavClick };
}

beforeEach(() => {
  mocks.accountsEnabled = false;
  mocks.loginUrl = null;
  mocks.singleUser = false;
  mocks.userDirectory = true;
  mocks.sharingSettings = true;
  mocks.isAdmin = false;
  mocks.agentInstall = false;
  mocks.enabledConnections = [];
  mocks.nestedAgents = false;
  mocks.advisor = false;
  mocks.memory = false;
  mocks.loading = false;
  mocks.bootFallback = false;
});
afterEach(cleanup);

describe("settingsNavGroups", () => {
  it.each([false, true])("gates memory navigation and deep links: %s", (enabled) => {
    mocks.memory = enabled;
    renderBody();
    const item = screen.queryByRole("link", { name: "Manage memory" });
    expect(!!item).toBe(enabled);
    if (item) {
      expect(item).toHaveAttribute("href", "/settings/managed-memory");
      expect(
        screen.getByRole("link", { name: "Import sessions" }).compareDocumentPosition(item) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
    }
    expect(routeHook("/ml/omnigent-embed/settings/managed-memory").section).toBe(
      enabled ? "managed-memory" : "general",
    );
  });
  it("starts general preferences with a General gear entry", () => {
    const general = settingsNavGroups(false, false).find((group) => group.title === "General");
    expect(general?.items[0]).toMatchObject({
      id: "general",
      label: "General",
      icon: SettingsIcon,
    });
    expect(general?.items.slice(0, 3).map((item) => item.id)).toEqual([
      "general",
      "appearance",
      "harnesses",
    ]);
  });

  it("flags Keyboard shortcuts as hidden on mobile, but not the other items", () => {
    const items = settingsNavGroups(false, false).flatMap((g) => g.items);
    const shortcuts = items.find((i) => i.id === "shortcuts");
    expect(shortcuts?.hideOnMobile).toBe(true);
    for (const item of items) {
      if (item.id !== "shortcuts") expect(item.hideOnMobile).toBeFalsy();
    }
  });

  it("includes Account (leading) whenever a login session exists (accounts OR OIDC)", () => {
    // First arg is hasAuthSession (login_url != null), not accounts-specific.
    // Header single-user (no session) → no Account section.
    expect(
      settingsNavGroups(false, false)
        .flatMap((g) => g.items)
        .map((i) => i.id),
    ).not.toContain("account");
    // Any login session → Account appears and leads its group.
    const withAccount = settingsNavGroups(true, false)
      .flatMap((g) => g.items)
      .map((i) => i.id);
    expect(withAccount).toContain("account");
    expect(withAccount[0]).toBe("account");
  });

  it("includes the Local CLI section only in the desktop shell", () => {
    const ids = (isDesktop: boolean) =>
      settingsNavGroups(false, isDesktop)
        .flatMap((g) => g.items)
        .map((i) => i.id);
    expect(ids(false)).not.toContain("cli");
    expect(ids(false)).not.toContain("updates");
    expect(ids(true)).toContain("cli");
    expect(ids(true)).toContain("updates");
  });

  it("places Desktop immediately after General", () => {
    expect(settingsNavGroups(false, true).map((group) => group.title)).toEqual([
      "General",
      "Desktop",
      "Archived",
    ]);
  });

  it("shows Notifications only in the macOS desktop navigation", () => {
    const ids = (desktop: boolean, mac: boolean) =>
      settingsNavGroups(
        false,
        desktop,
        false,
        false,
        false,
        false,
        false,
        false,
        true,
        mac,
      ).flatMap((group) => group.items.map((item) => item.id));
    expect(ids(true, true)).toContain("notifications");
    expect(ids(true, false)).not.toContain("notifications");
    expect(ids(false, false)).not.toContain("notifications");
  });

  it("includes the Admin group (Members / Policies / Sharing) for any admin, in accounts OR OIDC mode", () => {
    const ids = (accountsEnabled: boolean, isAdmin: boolean) =>
      settingsNavGroups(accountsEnabled, false, isAdmin)
        .flatMap((g) => g.items)
        .map((i) => i.id);
    // Non-admin → no admin items, regardless of auth mode.
    expect(ids(true, false)).not.toContain("members");
    expect(ids(false, false)).not.toContain("members");
    // Admin on an accounts deploy → all appear, grouped under "Admin".
    const accountsAdmin = settingsNavGroups(true, false, true).find((g) => g.title === "Admin");
    expect(accountsAdmin?.items.map((i) => i.id)).toEqual(["members", "policies", "sharing"]);
    // Admin under OIDC (accountsEnabled false) → still appears. This is the
    // #1489 fix: OIDC previously had no admin chrome at all.
    const oidcAdmin = settingsNavGroups(false, false, true).find((g) => g.title === "Admin");
    expect(oidcAdmin?.items.map((i) => i.id)).toEqual(["members", "policies", "sharing"]);
  });

  it("drops Members and Sharing from the Admin group in single-user mode, keeping Policies", () => {
    // 4th arg is isSingleUser. Members (manage accounts) and Sharing (grant to
    // other users) are meaningless with no other users, so both are hidden;
    // Policies stays — global policies apply to the solo user's own sessions.
    const singleUserAdmin = settingsNavGroups(false, false, true, true).find(
      (g) => g.title === "Admin",
    );
    expect(singleUserAdmin?.items.map((i) => i.id)).toEqual(["policies"]);
  });

  it("drops Sharing from the Admin group where no sharing setting is left to admins", () => {
    // 13th arg is sharingSettings: false when the deployment sets every
    // setting on the Sharing page itself.
    const admin = (sharingSettings: boolean) =>
      settingsNavGroups(
        false,
        false,
        true,
        false,
        false,
        false,
        false,
        false,
        true,
        false,
        false,
        true,
        sharingSettings,
      ).find((g) => g.title === "Admin");
    expect(admin(true)?.items.map((i) => i.id)).toEqual(["members", "policies", "sharing"]);
    expect(admin(false)?.items.map((i) => i.id)).toEqual(["members", "policies"]);
  });

  it("includes the Sandbox Integrations item only when a connection is enabled", () => {
    // 5th arg is integrationsEnabled (enabled_connections non-empty). Absent when
    // the server has no GitHub App configured, so the nav item must not appear.
    const item = (integrationsEnabled: boolean) =>
      settingsNavGroups(false, false, false, false, integrationsEnabled)
        .flatMap((g) => g.items)
        .find((i) => i.id === "integrations");
    expect(item(false)).toBeUndefined();
    expect(item(true)).toMatchObject({ id: "integrations", label: "Sandbox Integrations" });
  });
});

describe("settingsSectionTitle", () => {
  it.each([
    ["general", "General · Settings"],
    ["appearance", "Appearance · Settings"],
    ["harnesses", "Harnesses · Settings"],
    ["custom-agents", "Custom agents · Settings"],
    ["git", "Git · Settings"],
    ["integrations", "Sandbox Integrations · Settings"],
    ["mcp", "MCP · Settings"],
    ["shortcuts", "Keyboard shortcuts · Settings"],
    ["import", "Import sessions · Settings"],
    ["managed-memory", "Manage memory · Settings"],
    ["account", "Account · Settings"],
    ["notifications", "Notifications · Settings"],
    ["cli", "Local CLI · Settings"],
    ["updates", "Updates · Settings"],
    // The Admin group has its own General, so its sections say which settings they are.
    ["admin", "General · Admin settings"],
    ["members", "Members · Admin settings"],
    ["policies", "Policies · Admin settings"],
    ["sharing", "Sharing · Admin settings"],
    ["archived", "Archived sessions · Settings"],
  ] as const)("titles %s as %s", (section, title) => {
    expect(settingsSectionTitle(section)).toBe(title);
  });
});

describe("SettingsSidebarBody", () => {
  it.each([
    { customAgents: false, harnessesOffered: true },
    { customAgents: false, harnessesOffered: false },
    { customAgents: true, harnessesOffered: true },
    { customAgents: true, harnessesOffered: false },
  ])(
    "lists Harnesses only while the deployment offers one: %o",
    ({ customAgents, harnessesOffered }) => {
      mocks.agentInstall = customAgents;
      renderBody({ harnessesOffered });
      expect(!!screen.queryByTestId("settings-nav-harnesses")).toBe(harnessesOffered);
      expect(!!screen.queryByTestId("settings-nav-custom-agents")).toBe(customAgents);
    },
  );

  it.each([
    [true, true, false, true],
    [true, false, false, false],
    [false, true, false, false],
    [false, true, true, true],
    [false, false, true, false],
  ])(
    "gates Admin General by admin=%s, nested agents=%s, single user=%s",
    (isAdmin, enabled, singleUser, visible) => {
      mocks.isAdmin = isAdmin;
      mocks.nestedAgents = enabled;
      mocks.singleUser = singleUser;
      renderBody();
      const entry = screen.queryByTestId("settings-nav-admin");
      expect(entry !== null).toBe(visible);
      if (entry) expect(entry).toHaveAttribute("href", "/settings/admin");
    },
  );

  it.each([
    [true, false, true],
    [false, false, false],
    [false, true, true],
  ])(
    "shows Admin General when only Omni Advisor is offered, for admin=%s, single user=%s",
    (isAdmin, singleUser, visible) => {
      mocks.isAdmin = isAdmin;
      mocks.singleUser = singleUser;
      mocks.nestedAgents = false;
      mocks.advisor = true;
      renderBody();
      expect(screen.queryByTestId("settings-nav-admin") !== null).toBe(visible);
    },
  );

  it.each([
    { connections: [], mcp: false, integrations: false },
    { connections: ["mcp"], mcp: true, integrations: false },
    { connections: ["github", "mcp"], mcp: true, integrations: true },
    { connections: ["github"], mcp: false, integrations: true },
  ])(
    "separates MCP navigation from sandbox accounts: $connections",
    ({ connections, mcp, integrations }) => {
      mocks.enabledConnections = connections;
      renderBody();
      expect(!!screen.queryByTestId("settings-nav-mcp")).toBe(mcp);
      expect(!!screen.queryByTestId("settings-nav-integrations")).toBe(integrations);
      if (mcp)
        expect(screen.getByTestId("settings-nav-mcp")).toHaveAttribute("href", "/settings/mcp");
    },
  );

  it("renders Back as a standard sidebar row without a collapse button", () => {
    renderBody();
    const backLink = screen.getByRole("link", { name: "Back" });
    expect(backLink.querySelector("svg")).toHaveClass("ui-icon");
    expect(backLink).toHaveClass(
      "sidebar-row",
      "h-auto",
      "min-h-0",
      "gap-2",
      "px-2",
      "py-1.5",
      "md:py-1",
      "rounded-[var(--radius-otto-button)]",
      "w-fit",
      "justify-start",
      "border-0",
      "font-normal",
    );
    expect(screen.queryByRole("button", { name: "Close sidebar" })).not.toBeInTheDocument();
    expect(screen.getByTestId("settings-nav-appearance").querySelector("svg")).toHaveClass(
      "ui-icon",
    );
    expect(screen.getByTestId("settings-nav-general")).toHaveAttribute("href", "/settings/general");
  });

  it("uses the shared row geometry with normal-weight labels", () => {
    renderBody();
    const selected = screen.getByTestId("settings-nav-appearance");
    const unselected = screen.getByTestId("settings-nav-git");
    expect(selected).toHaveClass(
      "sidebar-row",
      "h-auto",
      "min-h-0",
      "gap-2",
      "px-2",
      "py-1.5",
      "md:py-1",
      "rounded-[var(--radius-otto-button)]",
      "font-normal",
      "bg-[var(--sidebar-active)]",
      "text-[var(--sidebar-active-foreground)]",
      "dark:hover:bg-[var(--sidebar-active)]",
      "dark:hover:text-[var(--sidebar-active-foreground)]",
    );
    expect(selected).not.toHaveClass("bg-muted", "font-semibold");
    expect(unselected).toHaveClass("sidebar-row", "font-normal");
    expect(selected.querySelector("svg")).toHaveClass("text-[var(--sidebar-active-foreground)]");
    expect(selected.querySelector("svg")).not.toHaveClass("text-muted-foreground");
    expect(unselected.querySelector("svg")).toHaveClass("text-muted-foreground");
  });

  it("marks the Keyboard shortcuts nav item hidden on mobile via max-md:hidden", () => {
    renderBody();
    expect(screen.getByTestId("settings-nav-shortcuts").className).toContain("max-md:hidden");
    // Sibling items stay visible on every viewport.
    expect(screen.getByTestId("settings-nav-appearance").className).not.toContain("max-md:hidden");
    expect(screen.getByTestId("settings-nav-archived").className).not.toContain("max-md:hidden");
  });

  it("does NOT close the sidebar when Back is tapped", () => {
    // No onNavClick on the back link: on mobile the overlay stays open so the
    // sidebar swaps back to the conversation list rather than closing onto the
    // homepage behind it.
    const { onNavClick } = renderBody();
    fireEvent.click(screen.getByRole("link", { name: "Back" }));
    expect(onNavClick).not.toHaveBeenCalled();
  });

  it("Back returns to the conversation the user came from", () => {
    // Simulate the real flow: the sidebar (which stays mounted) tracks the
    // pre-settings location, then the user enters /settings. Back must point at
    // the conversation, not the home page.
    function Harness() {
      useTrackSettingsReturn();
      const navigate = useNavigate();
      const { inSettings } = useSettingsRoute();
      return (
        <>
          <button type="button" onClick={() => navigate("/settings")}>
            go-settings
          </button>
          {inSettings && <SettingsSidebarBody onNavClick={vi.fn()} />}
        </>
      );
    }
    render(
      <TooltipProvider>
        <MemoryRouter initialEntries={["/c/conv_123?file=foo.ts"]}>
          <Harness />
        </MemoryRouter>
      </TooltipProvider>,
    );
    fireEvent.click(screen.getByText("go-settings"));
    expect(screen.getByRole("link", { name: "Back" })).toHaveAttribute(
      "href",
      "/c/conv_123?file=foo.ts",
    );
    expect(screen.getByTestId("settings-nav-general")).toHaveAttribute("aria-current", "page");
  });

  it("DOES close the sidebar when a section is tapped (drills into content)", () => {
    const { onNavClick } = renderBody();
    fireEvent.click(screen.getByTestId("settings-nav-appearance"));
    expect(onNavClick).toHaveBeenCalledTimes(1);
  });

  it("renders Members / Policies sub-categories for an admin, linking under /settings", () => {
    mocks.accountsEnabled = true;
    mocks.isAdmin = true;
    renderBody();
    const members = screen.getByTestId("settings-nav-members");
    const policies = screen.getByTestId("settings-nav-policies");
    expect(members).toHaveAttribute("href", "/settings/members");
    expect(policies).toHaveAttribute("href", "/settings/policies");
  });

  it("renders the admin sub-categories for an admin under OIDC (accounts off)", () => {
    // #1489: admin chrome must surface under OIDC, where accounts is off. OIDC
    // advertises a login_url, so this is NOT single-user mode — Members shows.
    mocks.accountsEnabled = false;
    mocks.loginUrl = "/auth/login";
    mocks.isAdmin = true;
    renderBody();
    expect(screen.getByTestId("settings-nav-members")).toHaveAttribute("href", "/settings/members");
    expect(screen.getByTestId("settings-nav-policies")).toHaveAttribute(
      "href",
      "/settings/policies",
    );
  });

  it("hides Members and Sharing but keeps Policies for an admin in single-user mode", () => {
    // Explicit single-user local runtime (single_user marker set): there are
    // no other users to manage or share with, so Members and Sharing drop from
    // the nav. Policies stays — it's meaningful for a solo user's own sessions.
    mocks.accountsEnabled = false;
    mocks.loginUrl = null;
    mocks.singleUser = true;
    mocks.isAdmin = true;
    renderBody();
    expect(screen.queryByTestId("settings-nav-members")).toBeNull();
    expect(screen.queryByTestId("settings-nav-sharing")).toBeNull();
    expect(screen.getByTestId("settings-nav-policies")).toHaveAttribute(
      "href",
      "/settings/policies",
    );
  });

  it("hides Members but keeps Policies and Sharing for an admin on a server with no user directory", () => {
    // A multi-user header-auth deploy: no login_url, not single-user, and no
    // GET /auth/users, so the Members page would have nothing to list.
    mocks.loginUrl = null;
    mocks.singleUser = false;
    mocks.userDirectory = false;
    mocks.isAdmin = true;
    renderBody();
    expect(screen.queryByTestId("settings-nav-members")).toBeNull();
    expect(screen.getByTestId("settings-nav-policies")).toHaveAttribute(
      "href",
      "/settings/policies",
    );
    expect(screen.getByTestId("settings-nav-sharing")).toHaveAttribute("href", "/settings/sharing");
  });

  it("hides Sharing but keeps Members and Policies for an admin where the deployment sets every sharing setting", () => {
    mocks.loginUrl = "/auth/login";
    mocks.sharingSettings = false;
    mocks.isAdmin = true;
    renderBody();
    expect(screen.queryByTestId("settings-nav-sharing")).toBeNull();
    expect(screen.getByTestId("settings-nav-members")).toHaveAttribute("href", "/settings/members");
    expect(screen.getByTestId("settings-nav-policies")).toHaveAttribute(
      "href",
      "/settings/policies",
    );
  });

  it.each([
    ["an older header-auth server", null],
    ["an older accounts server", "/login"],
  ] as const)(
    "shows Members and Sharing to an admin on %s, which sends neither field",
    (_case, loginUrl) => {
      // Only an explicit false hides Members or Sharing; without one, an admin
      // on a server that isn't single-user keeps both.
      mocks.loginUrl = loginUrl;
      mocks.singleUser = false;
      mocks.userDirectory = undefined;
      mocks.sharingSettings = undefined;
      mocks.isAdmin = true;
      renderBody();
      expect(screen.getByTestId("settings-nav-members")).toHaveAttribute(
        "href",
        "/settings/members",
      );
      expect(screen.getByTestId("settings-nav-sharing")).toHaveAttribute(
        "href",
        "/settings/sharing",
      );
    },
  );

  it.each([
    ["while /v1/info loads", { loading: true, bootFallback: false }],
    ["on the embed's offline fallback", { loading: false, bootFallback: true }],
  ] as const)("keeps Members and Sharing out of an admin's nav %s", (_case, state) => {
    // Until the server answers, the app can't tell whether it has a user
    // directory or a sharing setting an admin can change. Listing either page
    // then would drop it again on a server without one.
    mocks.loading = state.loading;
    mocks.bootFallback = state.bootFallback;
    mocks.isAdmin = true;
    renderBody();
    expect(screen.queryByTestId("settings-nav-members")).toBeNull();
    expect(screen.queryByTestId("settings-nav-sharing")).toBeNull();
    expect(screen.getByTestId("settings-nav-policies")).toHaveAttribute(
      "href",
      "/settings/policies",
    );
  });

  it.each([
    ["a server without a user directory", false, "general"],
    ["a server with a user directory", true, "members"],
  ] as const)(
    "opens /settings/members once /v1/info answers on %s, without leaving the URL",
    (_case, available, answered) => {
      // One mounted router: the nav and the page section follow the answer, and
      // the address stays /settings/members throughout.
      function Probe() {
        const { pathname } = useLocation();
        const { section } = useSettingsRoute();
        return <output data-testid="route">{`${pathname} ${section}`}</output>;
      }
      mocks.loginUrl = null;
      mocks.isAdmin = true;
      mocks.loading = true;
      // A fresh element each time, so the rerender reaches the hooks again.
      const tree = () => (
        <TooltipProvider>
          <MemoryRouter initialEntries={["/settings/members"]}>
            <SettingsSidebarBody onNavClick={vi.fn()} />
            <Probe />
          </MemoryRouter>
        </TooltipProvider>
      );
      const view = render(tree());
      expect(screen.queryByTestId("settings-nav-members")).toBeNull();
      expect(screen.getByTestId("route")).toHaveTextContent("/settings/members members");

      mocks.loading = false;
      mocks.userDirectory = available;
      view.rerender(tree());
      expect(!!screen.queryByTestId("settings-nav-members")).toBe(available);
      expect(screen.getByTestId("route")).toHaveTextContent(`/settings/members ${answered}`);
    },
  );

  it.each([
    ["a server where the deployment sets every sharing setting", false, "general"],
    ["a server that leaves a sharing setting to admins", true, "sharing"],
  ] as const)(
    "opens /settings/sharing once /v1/info answers on %s, without leaving the URL",
    (_case, editable, answered) => {
      function Probe() {
        const { pathname } = useLocation();
        const { section } = useSettingsRoute();
        return <output data-testid="route">{`${pathname} ${section}`}</output>;
      }
      mocks.loginUrl = "/auth/login";
      mocks.isAdmin = true;
      mocks.loading = true;
      // A fresh element each time, so the rerender reaches the hooks again.
      const tree = () => (
        <TooltipProvider>
          <MemoryRouter initialEntries={["/settings/sharing"]}>
            <SettingsSidebarBody onNavClick={vi.fn()} />
            <Probe />
          </MemoryRouter>
        </TooltipProvider>
      );
      const view = render(tree());
      expect(screen.queryByTestId("settings-nav-sharing")).toBeNull();
      expect(screen.getByTestId("route")).toHaveTextContent("/settings/sharing sharing");

      mocks.loading = false;
      mocks.sharingSettings = editable;
      view.rerender(tree());
      expect(!!screen.queryByTestId("settings-nav-sharing")).toBe(editable);
      expect(screen.getByTestId("route")).toHaveTextContent(`/settings/sharing ${answered}`);
    },
  );

  it("hides the admin sub-categories for a non-admin", () => {
    mocks.accountsEnabled = true;
    mocks.isAdmin = false;
    renderBody();
    expect(screen.queryByTestId("settings-nav-members")).toBeNull();
    expect(screen.queryByTestId("settings-nav-policies")).toBeNull();
  });
});

describe("useSettingsRoute", () => {
  it("treats the memory route like an unknown route until the capability is enabled", () => {
    mocks.loading = true;
    const wrapper = ({ children }: { children: ReactNode }) => (
      <MemoryRouter initialEntries={["/settings/managed-memory"]}>{children}</MemoryRouter>
    );
    const route = renderHook(() => useSettingsRoute(), { wrapper });
    expect(route.result.current.section).toBe("general");

    mocks.loading = false;
    mocks.memory = undefined;
    route.rerender();
    expect(route.result.current.section).toBe("general");

    mocks.memory = true;
    route.rerender();
    expect(route.result.current.section).toBe("managed-memory");

    mocks.memory = false;
    route.rerender();
    expect(route.result.current.section).toBe("general");
    expect(routeHook("/settings/import").section).toBe("import");
    expect(routeHook("/settings/appearance").section).toBe("appearance");
    expect(routeHook("/settings/not-a-section").section).toBe("general");
  });

  it.each([false, true])("gates the admin general route on nesting=%s", (enabled) => {
    mocks.nestedAgents = enabled;
    expect(routeHook("/settings/admin")).toEqual({
      inSettings: true,
      section: enabled ? "admin" : "general",
    });
  });

  it("accepts the admin general route on an Omni Advisor-only deploy", () => {
    mocks.advisor = true;
    expect(routeHook("/settings/admin")).toEqual({ inSettings: true, section: "admin" });
  });

  it("treats /settings/members and /settings/policies as in-settings sections on an accounts deploy", () => {
    // The core of the fix: Members / Policies now live UNDER /settings, so the
    // sidebar's `inSettings` gate stays true and the settings nav stays put —
    // the old standalone /members and /policies fell through to inSettings:false
    // (see the bare-path case below), which snapped the sidebar back to the
    // conversation list.
    mocks.accountsEnabled = true;
    expect(routeHook("/settings/members")).toEqual({ inSettings: true, section: "members" });
    expect(routeHook("/settings/policies")).toEqual({ inSettings: true, section: "policies" });
  });

  it("treats the admin sections as valid destinations even when accounts is off (OIDC)", () => {
    // #1489: Members / Policies are admin sections valid in ANY multi-user
    // mode (accounts AND OIDC). They no longer fall back to the default
    // section off an accounts deploy — the nav gates them on is_admin and the
    // pages self-gate / the server 403s. OIDC has a login_url, so it's NOT
    // single-user mode and Members stays valid.
    mocks.accountsEnabled = false;
    mocks.loginUrl = "/auth/login";
    expect(routeHook("/settings/members")).toEqual({ inSettings: true, section: "members" });
    expect(routeHook("/settings/policies")).toEqual({ inSettings: true, section: "policies" });
  });

  it("keeps Sharing valid on a multi-user header-auth deploy (not single_user), but not Members", () => {
    // Header-auth multi-user (SSO proxy): accounts off AND no login_url, same
    // shape as single-user, but single_user is false so the admin sections
    // stay valid. This is the regression the single_user signal fixes.
    // Members is the exception: header mode mounts no GET /auth/users, so the
    // server reports no user directory and a direct hit falls back to General.
    mocks.accountsEnabled = false;
    mocks.loginUrl = null;
    mocks.singleUser = false;
    mocks.userDirectory = false;
    expect(routeHook("/settings/members")).toEqual({ inSettings: true, section: "general" });
    expect(routeHook("/settings/sharing")).toEqual({ inSettings: true, section: "sharing" });
  });

  it("sends /settings/members to General wherever the server reports no user directory", () => {
    // A custom auth provider can advertise a login_url and still get no /auth routes.
    mocks.loginUrl = "/custom/login";
    mocks.userDirectory = false;
    expect(routeHook("/settings/members")).toEqual({ inSettings: true, section: "general" });
    expect(routeHook("/settings/policies")).toEqual({ inSettings: true, section: "policies" });
  });

  it.each([
    ["while /v1/info loads", true, undefined],
    ["on an older server that doesn't send the field", false, undefined],
    ["where the server has a user directory", false, true],
  ] as const)("keeps /settings/members valid %s", (_case, loading, available) => {
    // Only an explicit false sends Members to General; otherwise the usual
    // single-user rule decides, as it did before the field.
    mocks.loginUrl = null;
    mocks.singleUser = false;
    mocks.loading = loading;
    mocks.userDirectory = available;
    expect(routeHook("/settings/members")).toEqual({ inSettings: true, section: "members" });
  });

  it("sends /settings/sharing to General where the deployment sets every sharing setting", () => {
    mocks.loginUrl = "/auth/login";
    mocks.sharingSettings = false;
    expect(routeHook("/settings/sharing")).toEqual({ inSettings: true, section: "general" });
    expect(routeHook("/settings/members")).toEqual({ inSettings: true, section: "members" });
    expect(routeHook("/settings/policies")).toEqual({ inSettings: true, section: "policies" });
  });

  it.each([
    ["while /v1/info loads", true, undefined],
    ["on an older server that doesn't send the field", false, undefined],
    ["where a sharing setting is left to admins", false, true],
  ] as const)("keeps /settings/sharing valid %s", (_case, loading, editable) => {
    // Only an explicit false sends Sharing to General; while loading the page
    // gates itself.
    mocks.loginUrl = "/auth/login";
    mocks.loading = loading;
    mocks.sharingSettings = editable;
    expect(routeHook("/settings/sharing")).toEqual({ inSettings: true, section: "sharing" });
  });

  it("redirects a direct /settings/members or /settings/sharing to the default section in single-user mode", () => {
    // Explicit single-user local runtime (single_user marker): Members and
    // Sharing are hidden, so a direct hit to either falls back to the default
    // section (General). Policies stays valid — it's functional single-user.
    mocks.accountsEnabled = false;
    mocks.loginUrl = null;
    mocks.singleUser = true;
    expect(routeHook("/settings/members")).toEqual({ inSettings: true, section: "general" });
    expect(routeHook("/settings/sharing")).toEqual({ inSettings: true, section: "general" });
    expect(routeHook("/settings/policies")).toEqual({ inSettings: true, section: "policies" });
  });

  it("reports NOT in settings for the legacy standalone /members and /policies paths", () => {
    // These paths only exist as redirects now; if one is ever hit directly it
    // must NOT read as in-settings (that was the bug's mechanism).
    expect(routeHook("/members").inSettings).toBe(false);
    expect(routeHook("/policies").inSettings).toBe(false);
  });

  it("keeps explicit settings sections and defaults bare or unknown sections to General", () => {
    expect(routeHook("/settings/appearance")).toEqual({
      inSettings: true,
      section: "appearance",
    });
    expect(routeHook("/settings/updates")).toEqual({
      inSettings: true,
      section: "updates",
    });
    expect(routeHook("/settings")).toEqual({ inSettings: true, section: "general" });
    expect(routeHook("/settings/not-a-section")).toEqual({
      inSettings: true,
      section: "general",
    });
    // A non-settings route is out of settings.
    expect(routeHook("/inbox").inSettings).toBe(false);
  });

  it("parses the harness details segment of the harnesses section", () => {
    expect(routeHook("/settings/harnesses")).toEqual({ inSettings: true, section: "harnesses" });
    expect(routeHook("/settings/harnesses/claude-native")).toEqual({
      inSettings: true,
      section: "harnesses",
      harness: "claude-native",
    });
  });

  it("keeps General as the bare settings default when a login session exists", () => {
    mocks.loginUrl = "/login";
    expect(routeHook("/settings")).toEqual({ inSettings: true, section: "general" });
  });

  it("matches the settings segment under an embed basename", () => {
    // Basename-agnostic: the sidebar rebases links behind the app's back in the
    // embed, so detection keys off the `settings` segment wherever it lands.
    mocks.accountsEnabled = true;
    expect(routeHook("/ml/omnigent-embed/settings/members")).toEqual({
      inSettings: true,
      section: "members",
    });
  });
});

function routeHook(path: string) {
  const w = ({ children }: { children: ReactNode }) => (
    <MemoryRouter initialEntries={[path]}>{children}</MemoryRouter>
  );
  return renderHook(() => useSettingsRoute(), { wrapper: w }).result.current;
}

describe("custom agent settings availability", () => {
  it.each(["agent/space %2F?#é", "a%percent", "simple-id"])(
    "decodes the agent ID once: %s",
    (agentId) => {
      mocks.agentInstall = true;
      expect(
        routeHook(`/ml/omnigent-embed/settings/custom-agents/${encodeURIComponent(agentId)}`),
      ).toEqual({
        inSettings: true,
        section: "custom-agents",
        agentId,
      });
    },
  );

  it("falls back to the agent list for malformed URL escapes", () => {
    mocks.agentInstall = true;
    expect(routeHook("/settings/custom-agents/%E0%A4%A")).toEqual({
      inSettings: true,
      section: "custom-agents",
    });
  });

  it.each([false, true])("gates nav and direct routes with API=%s", (api) => {
    mocks.agentInstall = api;
    renderBody();
    const enabled = api;
    expect(!!screen.queryByTestId("settings-nav-custom-agents")).toBe(enabled);
    expect(!!screen.queryByRole("heading", { name: "Customize" })).toBe(enabled);
    const group = screen.getByRole("heading", { name: enabled ? "Customize" : "General" });
    expect(group.parentElement).toContainElement(screen.getByTestId("settings-nav-harnesses"));
    if (enabled) {
      expect(group.parentElement).toContainElement(
        screen.getByTestId("settings-nav-custom-agents"),
      );
    }
    for (const suffix of ["", "/new", "/agent-1"]) {
      expect(routeHook(`/settings/custom-agents${suffix}`).section).toBe(
        api ? "custom-agents" : "general",
      );
    }
  });

  it("groups Harnesses and Custom agents under Customize and parses embedded detail routes", () => {
    mocks.agentInstall = true;
    const groups = settingsNavGroups(false, true, false, false, false, true);
    expect(groups.map((group) => group.title)).toEqual([
      "General",
      "Customize",
      "Desktop",
      "Archived",
    ]);
    expect(
      groups.find((group) => group.title === "Customize")?.items.map((item) => item.id),
    ).toEqual(["harnesses", "custom-agents"]);
    expect(
      groups.flatMap((group) => group.items).filter((item) => item.id === "harnesses"),
    ).toHaveLength(1);
    expect(routeHook("/ml/omnigent-embed/settings/custom-agents/agent-1")).toEqual({
      inSettings: true,
      section: "custom-agents",
      agentId: "agent-1",
    });
  });
});
