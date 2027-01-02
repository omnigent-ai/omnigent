// Shared model + sidebar body for the Settings surface.
//
// Entering /settings doesn't swap out the conversations sidebar card — the
// SAME card just renders this nav in place of the conversation list, while
// the main area shows the selected section's content (SettingsPage). Section
// selection is URL-driven (/settings/<section>) so the nav (in the sidebar)
// and the content (in the outlet) stay in sync without shared state.

import { type ReactNode, useEffect } from "react";
import {
  ArchiveIcon,
  BellIcon,
  ArrowLeftIcon,
  BlocksIcon,
  BotIcon,
  BrainIcon,
  DownloadIcon,
  GitBranchIcon,
  KeyboardIcon,
  PaletteIcon,
  PanelRightOpenIcon,
  PlugIcon,
  SettingsIcon,
  Share2Icon,
  ShieldCheckIcon,
  TerminalIcon,
  UserCogIcon,
  UsersIcon,
  VectorSquareIcon,
} from "lucide-react";
import { joinTitle } from "@/lib/documentTitle";
import { Link, useLocation } from "@/lib/routing";
import { Button } from "@/components/ui/button";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  adminGeneralSettingsAvailable,
  customAgentsSettingsEnabled,
  isSingleUserMode,
  sharingSettingsAvailable,
  userDirectoryAvailable,
} from "@/lib/capabilities";
import { isBootFallbackInfo } from "@/lib/bootCapabilities";
import { useIsAdmin } from "@/hooks/useIsAdmin";
import { isElectronShell, isMacElectronShell } from "@/lib/nativeBridge";
import { cn } from "@/lib/utils";
import { SIDEBAR_ROW } from "./sidebarStyles";

export type SettingsSectionId =
  | "notifications"
  | "appearance"
  | "harnesses"
  | "custom-agents"
  | "general"
  | "git"
  | "integrations"
  | "mcp"
  | "shortcuts"
  | "import"
  | "managed-memory"
  | "account"
  | "admin"
  | "members"
  | "policies"
  | "sharing"
  | "archived"
  | "cli"
  | "updates";

const SECTION_IDS: readonly SettingsSectionId[] = [
  "notifications",
  "appearance",
  "harnesses",
  "custom-agents",
  "general",
  "git",
  "integrations",
  "mcp",
  "shortcuts",
  "import",
  "managed-memory",
  "account",
  "admin",
  "members",
  "policies",
  "sharing",
  "archived",
  "cli",
  "updates",
];

/** Where a section lives; the sidebar link and its ⌘K command both go here. */
export function settingsSectionPath(id: SettingsSectionId): string {
  return `/settings/${id}`;
}

export interface SettingsNavItem {
  id: SettingsSectionId;
  label: string;
  icon: typeof PaletteIcon;
  /** Hide this item on mobile (e.g. keyboard shortcuts on a touch device). */
  hideOnMobile?: boolean;
}

interface SettingsNavGroup {
  title: string;
  items: SettingsNavItem[];
}

/**
 * Nav groups for the current deploy. The Account section appears whenever the
 * deploy has a login session (accounts OR OIDC/SSO — i.e. a `login_url`
 * exists), so an SSO user can see who they're signed in as and sign out; it's
 * absent only in header single-user mode. The Admin group (Members / Policies)
 * appears for admins in ANY multi-user mode since both accounts and OIDC share
 * the `users.is_admin` flag and the server enforces admin on every route;
 * a `userDirectory` of false (no user directory to list) also hides Members, and
 * a `sharingSettings` of false (no sharing setting an admin can change) hides
 * Sharing. The Desktop group (Local CLI) appears only in the Electron shell.
 * Harnesses is left out when the deployment curated out every harness.
 */
export function settingsNavGroups(
  hasAuthSession: boolean,
  isDesktop: boolean,
  isAdmin = false,
  isSingleUser = false,
  integrationsEnabled = false,
  customAgentsEnabled = false,
  mcpEnabled = false,
  adminGeneralEnabled = false,
  harnessesOffered = true,
  isMacDesktop = false,
  memoryEnabled = false,
  userDirectory = true,
  sharingSettings = true,
): SettingsNavGroup[] {
  const harnesses: SettingsNavItem = {
    id: "harnesses",
    label: "Harnesses",
    icon: VectorSquareIcon,
  };
  const general: SettingsNavItem[] = [
    { id: "general", label: "General", icon: SettingsIcon },
    { id: "appearance", label: "Appearance", icon: PaletteIcon },
    { id: "git", label: "Git", icon: GitBranchIcon },
    { id: "shortcuts", label: "Keyboard shortcuts", icon: KeyboardIcon, hideOnMobile: true },
    { id: "import", label: "Import sessions", icon: DownloadIcon },
    ...(memoryEnabled
      ? [{ id: "managed-memory" as const, label: "Manage memory", icon: BrainIcon }]
      : []),
  ];
  if (!customAgentsEnabled && harnessesOffered) general.splice(2, 0, harnesses);
  // Provider credentials and MCP accounts have separate settings pages.
  if (integrationsEnabled) {
    general.splice(2, 0, {
      id: "integrations",
      label: "Sandbox Integrations",
      icon: BlocksIcon,
    });
  }
  if (mcpEnabled) {
    general.splice(2, 0, { id: "mcp", label: "MCP", icon: PlugIcon });
  }
  if (hasAuthSession) {
    // Account leads the group when present — it's the most-visited section
    // on a deploy with sign-in.
    general.unshift({ id: "account", label: "Account", icon: UserCogIcon });
  }
  const groups: SettingsNavGroup[] = [{ title: "General", items: general }];
  if (customAgentsEnabled) {
    groups.push({
      title: "Customize",
      items: [
        ...(harnessesOffered ? [harnesses] : []),
        { id: "custom-agents", label: "Custom agents", icon: BotIcon },
      ],
    });
  }
  // Keep shell-specific settings directly after the cross-platform preferences.
  if (isDesktop) {
    groups.push({
      title: "Desktop",
      items: [
        ...(isMacDesktop
          ? [{ id: "notifications" as const, label: "Notifications", icon: BellIcon }]
          : []),
        { id: "cli", label: "Local CLI", icon: TerminalIcon },
        { id: "updates", label: "Updates", icon: DownloadIcon },
      ],
    });
  }
  // Single-user servers permit these settings without an admin identity.
  const adminItems: SettingsNavItem[] = [];
  if ((isAdmin || isSingleUser) && adminGeneralEnabled) {
    adminItems.push({ id: "admin", label: "General", icon: SettingsIcon });
  }
  if (isAdmin) {
    // Members (manage other accounts) and Sharing (grant sessions to other
    // users) have no meaning in single-user mode — there are no other users —
    // so drop both from the nav there. Members also lists the server's user
    // directory, which header mode and a custom auth provider don't mount.
    // Sharing also needs a setting the deployment leaves to its admins.
    // Policies stays: global policies apply to a solo user's own sessions too.
    if (!isSingleUser && userDirectory) {
      adminItems.push({ id: "members", label: "Members", icon: UsersIcon });
    }
    adminItems.push({ id: "policies", label: "Policies", icon: ShieldCheckIcon });
    if (!isSingleUser && sharingSettings) {
      adminItems.push({ id: "sharing", label: "Sharing", icon: Share2Icon });
    }
  }
  if (adminItems.length > 0) groups.push({ title: "Admin", items: adminItems });
  groups.push({
    title: "Archived",
    items: [{ id: "archived", label: "Archived sessions", icon: ArchiveIcon }],
  });
  return groups;
}

/** A Settings section's tab title, e.g. "Appearance · Settings" or "Members · Admin settings". */
export function settingsSectionTitle(section: SettingsSectionId): string {
  // Every flag is on except isSingleUser (the fourth), which hides Members and Sharing,
  // so each id finds its label and group.
  const groups = settingsNavGroups(
    true,
    true,
    true,
    false,
    true,
    true,
    true,
    true,
    true,
    true,
    true,
  );
  for (const group of groups) {
    const item = group.items.find((entry) => entry.id === section);
    if (item) return joinTitle(item.label, group.title === "Admin" ? "Admin settings" : "Settings");
  }
  return "Settings";
}

/**
 * Parse the active route into a settings descriptor. `inSettings` gates the
 * sidebar body swap; `section` drives the content. Bare `/settings` (no
 * section segment) and unknown sections default to General. Basename-agnostic
 * — matches the `settings` segment wherever it lands, same approach as the
 * sidebar's top-level nav detection. `harness` is the third segment of
 * /settings/harnesses/<harness> (the harness details page), when present.
 */
export function useSettingsRoute(): {
  inSettings: boolean;
  section: SettingsSectionId;
  harness?: string;
  agentId?: string;
} {
  const info = useServerInfo();
  const defaultSection: SettingsSectionId = "general";

  const segments = useLocation().pathname.split("/").filter(Boolean);
  const idx = segments.lastIndexOf("settings");
  if (idx === -1) return { inSettings: false, section: defaultSection };
  const next = segments[idx + 1];
  // Members / Policies / Sharing are admin sections valid in ANY multi-user
  // mode (accounts AND OIDC). They're gated in the nav on `is_admin` and the
  // pages self-gate + the server 403s, so no accounts-mode carve-out here.
  // Members and Sharing are the exception: single-user mode has no other
  // users, so a direct hit to either falls back to the default section.
  // Members falls back too where the server reports no user directory to list,
  // and Sharing where it reports no sharing setting an admin can change.
  const singleUser = isSingleUserMode(info);
  const isValidSection =
    (SECTION_IDS as readonly string[]).includes(next) &&
    !(singleUser && (next === "members" || next === "sharing")) &&
    !(next === "members" && !userDirectoryAvailable(info)) &&
    !(next === "sharing" && !sharingSettingsAvailable(info)) &&
    !(next === "admin" && !adminGeneralSettingsAvailable(info)) &&
    !(next === "custom-agents" && !customAgentsSettingsEnabled(info)) &&
    !(next === "managed-memory" && (info === "loading" || info.memory !== true));
  const section = isValidSection ? (next as SettingsSectionId) : defaultSection;
  const harness = section === "harnesses" ? segments[idx + 2] : undefined;
  if (section === "custom-agents" && segments[idx + 2]) {
    try {
      return { inSettings: true, section, agentId: decodeURIComponent(segments[idx + 2]) };
    } catch {
      // Malformed escapes in a bookmarked URL should not crash Settings.
      return { inSettings: true, section };
    }
  }
  return harness ? { inSettings: true, section, harness } : { inSettings: true, section };
}

// Last location the user was on before entering /settings — path + search so
// the conversation (and its ?file= etc.) is preserved. The Back row
// returns here instead of the home page. Module-scoped: the sidebar stays
// mounted across the settings transition, so the value captured on the last
// non-settings render survives into settings.
let settingsReturnPath = "/";

/**
 * Record the current location as the settings return target whenever the user
 * is NOT in settings. Call from a component that stays mounted across the
 * transition into /settings (the Sidebar) so the last conversation is captured
 * before the swap.
 */
export function useTrackSettingsReturn(): void {
  const { pathname, search } = useLocation();
  const { inSettings } = useSettingsRoute();
  useEffect(() => {
    if (!inSettings) settingsReturnPath = `${pathname}${search}`;
  }, [inSettings, pathname, search]);
}

/**
 * Settings nav rendered inside the sidebar card, replacing the conversation
 * list on /settings. Its Back row matches the navigation rows below it.
 */
/** The sections Settings shows here: this viewer's, this deploy's and this build's. */
export function useSettingsNavGroups(harnessesOffered = true): SettingsNavGroup[] {
  const info = useServerInfo();
  // Account section shows whenever there's a login session (accounts OR OIDC).
  const hasAuthSession = info !== "loading" && info.login_url !== null;
  // Admin gating for the Members / Policies sub-categories. Sourced from
  // `/v1/me` (mode-agnostic) so the group appears for admins under OIDC too,
  // not just accounts deploys. Non-admins never see it.
  const isAdmin = useIsAdmin();
  const integrationsEnabled =
    info !== "loading" && (info.enabled_connections ?? []).some((provider) => provider !== "mcp");
  const mcpEnabled = info !== "loading" && (info.enabled_connections ?? []).includes("mcp");
  return settingsNavGroups(
    hasAuthSession,
    isElectronShell(),
    isAdmin,
    isSingleUserMode(info),
    integrationsEnabled,
    customAgentsSettingsEnabled(info),
    mcpEnabled,
    adminGeneralSettingsAvailable(info),
    harnessesOffered,
    isMacElectronShell(),
    info !== "loading" && info.memory === true,
    // Members waits for the server's answer, like memory and integrations. Until
    // /v1/info answers, the app can't tell whether the server has a user
    // directory, and showing Members early makes it drop out again on a server
    // without one. A direct /settings/members link still keeps the Members
    // section while the probe loads (see useSettingsRoute).
    info !== "loading" && !isBootFallbackInfo(info) && userDirectoryAvailable(info),
    // Sharing waits for the answer too, so it doesn't drop out again where the
    // deployment sets every sharing setting itself.
    info !== "loading" && !isBootFallbackInfo(info) && sharingSettingsAvailable(info),
  );
}

export function SettingsSidebarBody({
  onNavClick,
  onCollapse,
  harnessesOffered = true,
  search,
  searching = false,
}: {
  onNavClick: (e: React.MouseEvent<HTMLAnchorElement>) => void;
  /** Shown while the menu docks beside the page, which leaves no strip to tap away. */
  onCollapse?: () => void;
  /** False when the deployment curated out every harness, which drops Harnesses. */
  harnessesOffered?: boolean;
  /** The search field, shown under Back; a search's results take the section nav's place. */
  search?: ReactNode;
  searching?: boolean;
}) {
  const { section } = useSettingsRoute();
  const groups = useSettingsNavGroups(harnessesOffered);

  return (
    <>
      {/* settings-sidebar-header carries the same traffic-light clearance the
      home sidebar's header row gets: with the sidebar now starting at the
      window's top edge on the macOS shell, this Back row would otherwise sit
      underneath the window controls (see index.css). Inert elsewhere. */}
      <div className="settings-sidebar-header flex items-center justify-between px-3 pt-3">
        <Button
          asChild
          variant="ghost"
          className={cn(
            SIDEBAR_ROW,
            "w-fit justify-start border-0 font-normal text-muted-foreground",
          )}
        >
          {/* Returns to wherever the user was before entering settings (the
          conversation they were viewing, or home) — see settingsReturnPath.
          No onNavClick here: on mobile the sidebar is an overlay.
          Leaving /settings swaps the sidebar back to the conversation list —
          but we keep the overlay OPEN so mobile lands on that list rather than
          closing onto the content behind it. On desktop onNavClick is a no-op
          (persistent card), so dropping it changes nothing there. */}
          <Link to={settingsReturnPath} componentId="settings.back_to_omnigent">
            <ArrowLeftIcon className="ui-icon" />
            Back
          </Link>
        </Button>
        {onCollapse && (
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label="Close sidebar"
            onClick={onCollapse}
            className="size-6 text-muted-foreground hover:text-foreground"
          >
            <PanelRightOpenIcon className="size-4" />
          </Button>
        )}
      </div>
      {search}
      {searching ? null : (
        <nav className="flex flex-1 flex-col gap-4 overflow-y-auto px-3 py-3">
          {groups.map((group) => (
            <div key={group.title} className="flex flex-col">
              <h2 className="flex h-7 items-center px-2 text-sm font-normal text-muted-foreground">
                {group.title}
              </h2>
              <div className="mt-1 flex flex-col gap-px">
                {group.items.map((item) => {
                  const Icon = item.icon;
                  const selected = section === item.id;
                  return (
                    <Button
                      key={item.id}
                      asChild
                      variant="ghost"
                      className={cn(
                        SIDEBAR_ROW,
                        "w-full justify-start border-0 font-normal",
                        selected &&
                          "bg-[var(--sidebar-active)] text-[var(--sidebar-active-foreground)] hover:bg-[var(--sidebar-active)] hover:text-[var(--sidebar-active-foreground)] dark:hover:bg-[var(--sidebar-active)] dark:hover:text-[var(--sidebar-active-foreground)]",
                        item.hideOnMobile && "max-md:hidden",
                      )}
                    >
                      <Link
                        to={settingsSectionPath(item.id)}
                        onClick={onNavClick}
                        data-testid={`settings-nav-${item.id}`}
                        componentId={`settings.nav.${item.id}`}
                        aria-current={selected ? "page" : undefined}
                      >
                        <Icon
                          className={cn(
                            "ui-icon",
                            selected
                              ? "text-[var(--sidebar-active-foreground)]"
                              : "text-muted-foreground",
                          )}
                        />
                        {item.label}
                      </Link>
                    </Button>
                  );
                })}
              </div>
            </div>
          ))}
        </nav>
      )}
    </>
  );
}
