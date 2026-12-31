/**
 * Settings page (``/settings``).
 *
 * Renders into the AppShell chat outlet (see App.tsx) so the conversations
 * sidebar stays put when you enter settings — only the main area swaps to
 * this view. Inside, a section nav (left) drives a content panel (right),
 * modeled on a desktop-app settings window; a Back link
 * returns to the composer.
 *
 * Sections:
 *
 * - **General** — app-wide behavior preferences.
 * - **Appearance** — theme mode (System / Light / Dark), terminal theme,
 *   default transcript view, Workspace panel and tab defaults, and UI/code font
 *   controls.
 * - **Git** — Git behavior: the global "always use a random worktree" default
 *   and the default base branch pre-filled when naming a new worktree branch.
 * - **Keyboard shortcuts** — the full shortcuts reference, shown inline.
 * - **Account** — only when the accounts auth provider is active. Absorbs
 *   the old sidebar AccountMenu: signed-in identity, change password, and
 *   sign out.
 * - **Members** / **Policies** — admin-only, accounts deploys. Server-wide
 *   management surfaces rendered as settings sub-categories (previously
 *   standalone `/members` and `/policies` pages linked from Account) so
 *   entering them stays inside settings — the sidebar keeps the section nav
 *   instead of snapping back to the conversation list.
 * - **Archived sessions** — archived sessions, moved out of the sidebar
 *   list. Not clickable; each row reveals Delete / Unarchive on hover, and
 *   Unarchive opens the restored session.
 */

import { toast } from "sonner";
import {
  type ComponentType,
  lazy,
  type CSSProperties,
  type ReactNode,
  type SelectHTMLAttributes,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
} from "react";
import { pullRequestOpenDestinationSetting } from "@/shell/settingsCommands";
import { useTabsSidebar } from "@/shell/useTabsSidebar";
import { useViewerId } from "@/hooks/useViewerId";
import { useDebouncedValue } from "@/hooks/useDebouncedValue";
import { useProactiveAgentSettings } from "@/hooks/useProactiveAgentSettings";
import {
  ArchiveIcon,
  ArchiveRestoreIcon,
  AlertTriangleIcon,
  BotIcon,
  ChevronDownIcon,
  DownloadIcon,
  FileDiffIcon,
  FilesIcon,
  GitPullRequestIcon,
  KeyRoundIcon,
  ListChecksIcon,
  Loader2Icon,
  LogOutIcon,
  EyeIcon,
  EyeOffIcon,
  FoldVerticalIcon,
  MessagesSquareIcon,
  MinusIcon,
  PanelRightCloseIcon,
  PanelRightIcon,
  PinIcon,
  PlusIcon,
  SquareCheckIcon,
  SquareIcon,
  TerminalIcon,
  Trash2Icon,
  UploadIcon,
  UserCogIcon,
  XIcon,
  ClockIcon,
  SearchIcon,
} from "lucide-react";
import { useTheme } from "next-themes";
import { PageScroll } from "@/components/PageScroll";
import { SettingsGroup } from "@/components/SettingsGroup";
import { SettingsNotificationsSection } from "./settings/SettingsNotificationsSection";
import { SettingsLabel } from "@/components/SettingsLabel";
import { ProactiveAgentSettingControl } from "@/components/ProactiveAgentSettingControl";
import { LOCAL_CLI_ENTRY } from "@/pages/settings/search/catalog/cli";
import {
  CHECK_FOR_UPDATES_ENTRY,
  INSTALL_UPDATES_ON_QUIT_ENTRY,
  UPDATE_MODE_ENTRY,
  UPDATE_MODE_LABELS,
} from "@/pages/settings/search/catalog/updates";
import { SettingsEntryLabel, SettingsItem } from "@/pages/settings/search/SettingsItem";
import {
  settingsControlProps,
  settingsFileInputProps,
  settingsDescriptionId,
  settingsLabelId,
} from "@/pages/settings/search/settingsControl";
import {
  ARCHIVED_RETENTION_OPTIONS,
  ARCHIVED_SESSIONS_ENTRY,
} from "@/pages/settings/search/catalog/archived";
import {
  SETTINGS_NO_TOOLTIP,
  SettingsDataRegion,
  SettingsOwner,
  useSettingsOwnership,
  settingsOverlayProps,
  settingsRowOverlayProps,
} from "@/pages/settings/search/settingsOwnership";
import {
  ADMIN_VIEW_ENTRY,
  ALWAYS_STEER_ENTRY,
  BACKGROUND_SESSION_TITLES_ENTRY,
  HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_ENTRY,
  OPEN_IN_DESKTOP_APP_ENTRY,
  OPEN_LINKS_IN_APP_ENTRY,
  PULL_REQUEST_OPEN_DESTINATION_ENTRY,
  PULL_REQUEST_REFRESH_ENTRY,
  DEFAULT_BROWSER_ENTRY,
  OPEN_SUBAGENTS_IN_PANEL_ENTRY,
  PROACTIVE_AGENT_ENTRY,
  PROJECT_KANBAN_BOARD_ENTRY,
  PROJECT_KANBAN_NESTED_CARDS_ENTRY,
  SUBMIT_WITH_MOD_ENTER_ENTRY,
  TERMINAL_CLIPBOARD_ENTRY,
} from "@/pages/settings/search/catalog/general";
import {
  APPEARANCE_DATA_ENTRY,
  CODE_FONT_FAMILY_ENTRY,
  CODE_FONT_SIZE_ENTRY,
  CODE_FONT_WEIGHT_ENTRY,
  COLOR_THEME_ENTRY,
  FULL_WIDTH_CHAT_ENTRY,
  HIDE_UNCONFIGURED_HARNESSES_ENTRY,
  PEER_SESSION_MESSAGES_ENTRY,
  SHOW_FINAL_ANSWER_ENTRY,
  TERMINAL_THEME_ENTRY,
  THEME_MODE_ENTRY,
  TRANSCRIPT_VIEW_DEFAULT_ENTRY,
  DEFAULT_WORKSPACE_TAB_ENTRY,
  PROJECT_FOLDER_PAGINATION_ENTRY,
  SESSION_ROW_QUICK_ACTIONS_ENTRY,
  NESTED_AGENTS_PLACEMENT_ENTRY,
  SWIPE_ACTIONS_ENTRY,
  UI_FONT_FAMILY_ENTRY,
  UI_FONT_SIZE_ENTRY,
  WORKSPACE_PANEL_DEFAULT_ENTRY,
  WORKSPACE_TABS_ENTRY,
} from "@/pages/settings/search/catalog/appearance";
import { MCP_SERVICES_ENTRY } from "@/pages/settings/search/catalog/mcp";
import {
  ACCOUNT_PASSWORD_ENTRY,
  ACCOUNT_SIGN_OUT_ENTRY,
} from "@/pages/settings/search/catalog/account";
import {
  ALWAYS_USE_WORKTREE_ENTRY,
  DEFAULT_BASE_BRANCH_ENTRY,
  DELETE_WORKTREES_ON_ARCHIVE_ENTRY,
} from "@/pages/settings/search/catalog/git";
import {
  DATABRICKS_CONNECTION_ENTRY,
  GITHUB_CONNECTION_ENTRY,
} from "@/pages/settings/search/catalog/integrations";
import {
  DefaultSystemPromptControl,
  SessionTitleInstructionsControl,
} from "@/components/SessionTitleInstructionsControl";
import { McpRegistryConnections } from "@/components/McpRegistry";
import { ThemeColorPicker } from "@/components/theme/ThemeColorPicker";
import { CardRadioGroup, themeCardClass } from "@/components/theme/CardRadioGroup";
import { IconSegmentedControl } from "@/components/theme/IconSegmentedControl";
import {
  DARK_MODE_PREVIEW,
  LIGHT_MODE_PREVIEW,
  PaletteChip,
  PaletteSwatchPreview,
  SwipeActionPreview,
} from "@/components/theme/AppearancePreviews";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { BrowserAgentToolsSettingsGroup } from "@/components/BrowserPane/agentTools/BrowserAgentToolsSettingsGroup";
import { TrustedRemoteHostsSettingsGroup } from "@/components/BrowserPane/agentTools/TrustedRemoteHostsSettingsGroup";
import { ManagedMemorySettingsGroup } from "@/pages/settings/ManagedMemorySettingsGroup";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  Dialog,
  DialogClose,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { ALT_KEY, MOD_KEY } from "@/components/KeyboardShortcut";
import { changePassword, signOutOfBrowserSession } from "@/lib/accountsApi";
import {
  beginGithubConnect,
  disconnectGithub,
  fetchGithubStatus,
  type GithubConnectionStatus,
} from "@/lib/githubIntegration";
import {
  beginDatabricksConnect,
  disconnectDatabricks,
  fetchDatabricksStatus,
  type DatabricksConnectionStatus,
} from "@/lib/databricksIntegration";
import {
  getCurrentIsAdmin,
  getCurrentUserId,
  resolveIdentity,
  subscribeIdentity,
} from "@/lib/identity";
import { useAdminViewSwitchShown } from "@/hooks/useAdminViewSwitchShown";
import { isAdminViewEnabled, setAdminViewEnabled } from "@/lib/adminView";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { isBootFallbackInfo } from "@/lib/bootCapabilities";
import { useOmnigentAnalytics, useOmnigentPageView } from "@/lib/analytics";
import {
  type Conversation,
  useArchiveConversation,
  useArchivedProjectNames,
  useBulkArchiveConversations,
  useBulkDeleteConversations,
  useConversations,
  useStopAndDeleteConversation,
} from "@/hooks/useConversations";
import { conversationDisplayLabel } from "@/shell/sidebarNav";
import { absoluteTime } from "@/lib/relativeTime";
import { useLocation, useNavigate } from "@/lib/routing";
import { settingsSectionTitle, useSettingsRoute } from "@/shell/settingsNav";
import { useDocumentTitle } from "@/lib/documentTitle";
import { ImportSessionsPanel } from "@/shell/ImportSessionsPanel";
import { isThemeMode, normalizeThemeMode, type ThemeMode } from "@/components/theme/themeMode";
import { useResolvedThemeMode } from "@/components/theme/useResolvedThemeMode";
import {
  applyDesktopUiFontSize,
  applyStoredUiFontSize,
  applyUiFontFamily,
  clampUiFontSizePx,
  readAppliedUiFontSizePx,
  readUiFontFamily,
  UI_FONT_FAMILY_DEFAULT,
  UI_FONT_SIZE_MAX,
  UI_FONT_SIZE_MIN,
  UI_FONT_SIZE_MOBILE_QUERY,
  UI_FONT_SIZE_STEP,
  writeUiFontFamily,
  writeUiFontSizePx,
} from "@/lib/uiFontPreferences";
import {
  clampCodeFontSizePx,
  CODE_FONT_FAMILY_DEFAULT,
  CODE_FONT_SIZE_DEFAULT,
  CODE_FONT_SIZE_MAX,
  CODE_FONT_SIZE_MIN,
  CODE_FONT_SIZE_STEP,
  CODE_FONT_WEIGHT_DEFAULT,
  CODE_FONT_WEIGHT_HEAVIER,
  CODE_FONT_WEIGHT_NORMAL,
  readCodeFontFamily,
  readCodeFontSizePx,
  readCodeFontWeight,
  writeCodeFontFamily,
  writeCodeFontSizePx,
  writeCodeFontWeight,
} from "@/lib/codeFontPreferences";
import {
  CODE_BLOCK_WORD_WRAP_STORAGE_KEY,
  DEFAULT_CODE_BLOCK_WORD_WRAP,
  writeCodeBlockWordWrap,
} from "@/lib/codeWrapPreferences";
import {
  TERMINAL_THEME_DEFAULT,
  writeTerminalThemeMode,
  type TerminalThemeMode,
} from "@/lib/terminalThemePreferences";
import {
  canRememberTerminalClipboardPreference,
  readTerminalClipboardPreference,
  subscribeTerminalClipboardPreference,
  writeTerminalClipboardPreference,
  type TerminalClipboardPreference,
} from "@/lib/terminalClipboardPreferences";
import {
  readWorkspacePanelDefault,
  WORKSPACE_PANEL_DEFAULT,
  writeWorkspacePanelDefault,
  type WorkspacePanelDefault,
} from "@/lib/workspacePanelPreferences";
import {
  readTranscriptViewDefault,
  TRANSCRIPT_VIEW_DEFAULT,
  writeTranscriptViewDefault,
  type TranscriptViewDefault,
} from "@/lib/transcriptViewPreferences";
import {
  DEFAULT_PEER_SESSION_MESSAGE_DISPLAY,
  usePeerSessionMessageDisplay,
  writePeerSessionMessageDisplay,
  type PeerSessionMessageDisplay,
} from "@/lib/peerSessionMessagePreferences";
import {
  DEFAULT_FOLD_ASSISTANT_NARRATION,
  FOLD_ASSISTANT_NARRATION_STORAGE_KEY,
  useFoldAssistantNarration,
  writeFoldAssistantNarration,
} from "@/lib/foldNarrationPreferences";
import {
  DEFAULT_PROJECT_FOLDER_COLLAPSE,
  parseProjectFolderPageSize,
  PROJECT_FOLDER_COLLAPSE_STORAGE_KEY,
  PROJECT_FOLDER_PAGE_SIZE,
  PROJECT_FOLDER_PAGE_SIZE_MAX,
  PROJECT_FOLDER_PAGE_SIZE_MIN,
  PROJECT_FOLDER_PAGE_SIZE_STORAGE_KEY,
  useProjectFolderCollapse,
  useProjectFolderPageSize,
  writeProjectFolderCollapse,
  writeProjectFolderPageSize,
} from "@/lib/projectFolderPaginationPreferences";
import {
  DEFAULT_SESSION_ROW_QUICK_ACTIONS,
  SESSION_ROW_QUICK_ACTIONS_STORAGE_KEY,
  useSessionRowQuickActions,
  writeSessionRowQuickActions,
} from "@/lib/sessionRowQuickActionsPreferences";
import {
  DEFAULT_NESTED_AGENTS_PLACEMENT,
  NESTED_AGENTS_PLACEMENT_STORAGE_KEY,
  useNestedAgentsPlacement,
  writeNestedAgentsPlacement,
  type NestedAgentsPlacement,
} from "@/lib/nestedAgentsPlacementPreferences";
import {
  DEFAULT_WORKSPACE_TAB,
  defaultWorkspaceTabs,
  PINNED_WORKSPACE_TABS_STORAGE_KEY,
  readDefaultWorkspaceTab,
  readPinnedWorkspaceTabs,
  resetPinnedWorkspaceTabs,
  subscribeWorkspaceTabPreferences,
  writeDefaultWorkspaceTab,
  writePinnedWorkspaceTabs,
  type DefaultWorkspaceTab,
} from "@/lib/workspaceTabPreferences";
import { readDefaultBaseBranch, writeDefaultBaseBranch } from "@/lib/baseBranchPreferences";
import { useAlwaysSteer, writeAlwaysSteer } from "@/lib/alwaysSteerPreferences";
import {
  THEME_MODE_OPTIONS,
  TERMINAL_THEME_OPTIONS,
  themeModeLabel,
} from "@/components/theme/themeModeOptions";
import { useTerminalThemeMode } from "@/components/theme/useTerminalIsDark";
import {
  readOpenSubagentsInPanel,
  writeOpenSubagentsInPanel,
} from "@/lib/subagentPanelPreferences";
import {
  useHoldNotificationsForBackgroundWork,
  writeHoldNotificationsForBackgroundWork,
} from "@/lib/backgroundWorkNotifications";
import {
  useProjectKanbanBoardPreference,
  useProjectKanbanNestedCardsPreference,
  writeProjectKanbanBoard,
  writeProjectKanbanNestedCards,
} from "@/lib/projectKanbanPreferences";
import {
  readSubmitWithModEnter,
  writeSubmitWithModEnter,
} from "@/lib/composerSendShortcutPreferences";
import { readAlwaysUseWorktree, writeAlwaysUseWorktree } from "@/lib/worktreeDefaultPreferences";
import {
  readDeleteWorktreesOnArchive,
  writeDeleteWorktreesOnArchive,
} from "@/lib/archiveWorktreePreferences";
import {
  archivedAtSeconds,
  readRetentionDays,
  writeRetentionDays,
} from "@/lib/retentionPreferences";
import {
  DEFAULT_HIDE_UNCONFIGURED_HARNESSES,
  readHideUnconfiguredHarnesses,
  writeHideUnconfiguredHarnesses,
} from "@/lib/harnessVisibilityPreferences";
import {
  HIDDEN_PICKER_AGENTS_STORAGE_KEY,
  notifyHiddenPickerAgentsChanged,
} from "@/lib/pickerEntryVisibility";
import {
  applyFullWidthChat,
  DEFAULT_FULL_WIDTH_CHAT,
  FULL_WIDTH_CHAT_STORAGE_KEY,
  readFullWidthChat,
  writeFullWidthChat,
} from "@/lib/fullWidthChatPreferences";
import {
  DEFAULT_SWIPE_ACTIONS,
  isSwipeAction,
  type SwipeAction,
  swipeActions as swipeActionOptions,
  type SwipeDirection,
  useSwipeActions,
  writeSwipeActions,
} from "@/lib/swipeActionPreferences";
import {
  DEFAULT_PALETTE,
  isThemeSelection,
  PALETTES,
  type PaletteSwatch,
  type ThemeSelection,
} from "@/lib/themePalette";
import {
  commitThemePalette,
  reloadThemePalette,
  useThemePaletteSelection,
} from "@/store/themePalette";
import {
  applyCustomTheme,
  createCustomThemeFromPalette,
  customThemeSwatches,
  DEFAULT_CUSTOM_THEME,
  readCustomTheme,
  type CustomTheme,
  writeCustomTheme,
} from "@/lib/customTheme";
import { useHostTheme } from "@/lib/embedded";
import { getOmnigentThemeSettingsUrl } from "@/lib/host";
import {
  applyImportedSettings,
  collectSettings,
  downloadSettings,
  readSettingsFile,
} from "@/lib/settingsPortability";
import {
  type CliStatus,
  getCliStatus,
  isElectronShell,
  resetCliPath,
  supportsBrowser,
  supportsGlobalShortcut,
  supportsWidenWindowForRightSidebar,
  type UpdateConfig,
  type UpdateMode,
  updateBridge,
} from "@/lib/nativeBridge";
import { firstLine } from "@/lib/toolValue";
import {
  desktopAppHandoffSupported,
  readOpenInDesktopApp,
  writeOpenInDesktopApp,
} from "@/lib/desktopAppHandoff";
import { usePullRequestsV2 } from "@/lib/workspaceSurfaces";
import {
  readDefaultBrowser,
  readOpenLinksInApp,
  writeDefaultBrowser,
  writeOpenLinksInApp,
  type DefaultBrowser,
} from "@/lib/linkOpenPreferences";
import { usePullRequestOpenDestinationState } from "@/lib/pullRequestOpenDestination";
import {
  isPullRequestRefreshChoice,
  PULL_REQUEST_REFRESH_CHOICES,
  PULL_REQUEST_REFRESH_LABELS,
  pullRequestRefreshPreference,
} from "@/lib/pullRequestRefreshPreference";
import { PROACTIVE_AGENT_DISPLAY_NAME } from "@/lib/proactiveInbox";
import { cn } from "@/lib/utils";
import {
  readBackgroundSessionTitlesEnabled,
  writeBackgroundSessionTitlesEnabled,
} from "@/lib/backgroundSessionTitlesPreferences";
import { SettingsHarnessesSection } from "./settings/SettingsHarnessesSection";
import { ChromeBrowserSettingsGroup } from "./settings/ChromeBrowserSettingsGroup";
import { SettingsCustomAgentsSection } from "./settings/SettingsCustomAgentsSection";
import { SearchableShortcutsList } from "./settings/SearchableShortcutsList";
import { PickerVisibilitySetting } from "./settings/PickerVisibilitySetting";
import { GlobalShortcutControl } from "./settings/GlobalShortcutControl";
import { WidenWindowForRightSidebarControl } from "./settings/WidenWindowForRightSidebarControl";

// Admin-only management surfaces, rendered as the Members / Policies settings
// sub-categories. Visible to admins in all modes (accounts, OIDC, single-user).
// Lazy-loaded to keep the settings chunk small.
const MembersPage = lazy(() =>
  import("@/pages/MembersPage").then((m) => ({ default: m.MembersPage })),
);
const PoliciesPage = lazy(() =>
  import("@/pages/PoliciesPage").then((m) => ({ default: m.PoliciesPage })),
);
const SharingPage = lazy(() =>
  import("@/pages/SharingPage").then((m) => ({ default: m.SharingPage })),
);
const AdminGeneralPage = lazy(() =>
  import("@/pages/AdminGeneralPage").then((m) => ({ default: m.AdminGeneralPage })),
);

/** A choice of a Settings select; a runtime choice is one named from data, such as a project. */
interface SettingsSelectOption {
  value: string;
  label: string;
  testId?: string;
  runtimeChoice?: boolean;
}

interface SettingsSelectProps extends Omit<
  SelectHTMLAttributes<HTMLSelectElement>,
  "children" | "onChange"
> {
  componentId?: string;
  leadingContent?: ReactNode;
  onValueChange: (value: string) => void;
  options: readonly SettingsSelectOption[];
  valueHasNoPii?: boolean;
}

/**
 * Native select used by Settings so browser controls own their update lifecycle. Its choices are
 * `options`, not children: the source guard owns a choice only when it renders in the owned select.
 */
function SettingsSelect({
  className,
  componentId,
  leadingContent,
  onValueChange,
  options,
  valueHasNoPii,
  ...props
}: SettingsSelectProps) {
  const { trackValueChange } = useOmnigentAnalytics();
  // Under a Settings owner the select is that row's control, named by it. A runtime choice is
  // marked with the select's control id, as settingsRuntimeChoiceProps marks an overlay's options.
  const owned = useSettingsOwnership();
  const { "data-settings-control": controlId } = owned.control();

  return (
    <div className={cn("relative", className)}>
      <select
        {...props}
        {...owned.control({ ...SETTINGS_NO_TOOLTIP })}
        className={cn(
          "h-8 w-full appearance-none rounded-lg border border-input bg-transparent py-1 pr-8 text-ui outline-none transition-colors focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 disabled:cursor-not-allowed disabled:opacity-50 dark:bg-input/30",
          leadingContent ? "pl-9" : "pl-2.5",
        )}
        onChange={(event) => {
          if (componentId) {
            trackValueChange(componentId, "select", event.target.value, { valueHasNoPii });
          }
          onValueChange(event.target.value);
        }}
      >
        {options.map((option) => (
          <option
            key={option.value}
            value={option.value}
            data-testid={option.testId}
            data-settings-runtime-choice={option.runtimeChoice ? controlId : undefined}
          >
            {option.label}
          </option>
        ))}
      </select>
      {leadingContent && (
        <span className="pointer-events-none absolute inset-y-0 left-2.5 z-10 flex items-center">
          {leadingContent}
        </span>
      )}
      <ChevronDownIcon
        aria-hidden="true"
        className="pointer-events-none absolute top-1/2 right-2 size-4 -translate-y-1/2 text-muted-foreground"
      />
    </div>
  );
}

/**
 * Settings content panel. The section nav lives in the sidebar card
 * (SettingsSidebarBody); this renders only the selected section into the
 * AppShell main outlet. The active section is read from the URL so the two
 * stay in sync. PageScroll handles clearing the shell's absolute header and
 * the iOS native bars, matching the Inbox / Members pages.
 */
export function SettingsPage() {
  const info = useServerInfo();
  // A login session exists (accounts OR OIDC) when the server advertises a
  // login_url; gates the Account section so SSO users get it too.
  const hasAuthSession = info !== "loading" && info.login_url !== null;
  const { section } = useSettingsRoute();
  // Per-section page view: `settings.appearance`, `settings.account`, etc. The
  // hook re-keys on pathname, so switching sections re-fires under the new id.
  // `section` is a closed SettingsSectionId union (no PII / unbounded values).
  useOmnigentPageView(`settings.${section}`);
  useDocumentTitle(settingsSectionTitle(section));

  // Members / Policies are admin-only management surfaces that own their full
  // layout (their own PageScroll + admin gating), so they render directly —
  // NOT inside the shared section PageScroll below, which would nest two
  // scroll containers. Both self-gate to admins server-side and client-side.
  // Rendered in ANY multi-user mode (accounts AND OIDC), not gated on
  // `accountsEnabled` — the nav + pages handle admin gating, and Members runs
  // read-only under OIDC (no password actions).
  if (
    section === "admin" ||
    section === "members" ||
    section === "policies" ||
    section === "sharing"
  ) {
    return (
      <Suspense fallback={null}>
        {section === "admin" ? (
          <AdminGeneralPage />
        ) : section === "members" ? (
          <MembersPage />
        ) : section === "policies" ? (
          <PoliciesPage />
        ) : (
          <SharingPage />
        )}
      </Suspense>
    );
  }

  return (
    <PageScroll
      maxWidthClassName="max-w-4xl"
      contentClassName="px-4 md:px-8"
      extraBottom="2.5rem"
      // Reserve the scrollbar's width so the centered column doesn't shift when
      // switching between a page or tab that scrolls and one that doesn't.
      className="[scrollbar-gutter:stable]"
    >
      {section === "appearance" && <AppearanceSection />}
      {section === "general" && <GeneralSection />}
      {section === "notifications" && isElectronShell() && <SettingsNotificationsSection />}
      {section === "harnesses" && <SettingsHarnessesSection />}
      {section === "custom-agents" && <SettingsCustomAgentsSection />}
      {section === "git" && <GitSection />}
      {section === "integrations" && <IntegrationsSection />}
      {section === "mcp" && (
        <SettingsItem entry={MCP_SERVICES_ENTRY}>
          <Section title="MCP">
            {info !== "loading" && info.enabled_connections?.includes("mcp") ? (
              <McpRegistryConnections />
            ) : (
              <p className="text-sm text-muted-foreground">
                {info === "loading"
                  ? "Loading MCP services…"
                  : "MCP services are not configured on this server."}
              </p>
            )}
          </Section>
        </SettingsItem>
      )}
      {section === "shortcuts" && <ShortcutsSection />}
      {section === "import" && <ImportSection />}
      {section === "managed-memory" && info !== "loading" && info.memory === true && (
        <Section title="Manage memory">
          <ManagedMemorySettingsGroup />
        </Section>
      )}
      {section === "account" && hasAuthSession && <AccountSection />}
      {section === "archived" && <ArchivedSection />}
      {section === "cli" && isElectronShell() && <LocalCliSection />}
      {section === "updates" && isElectronShell() && <UpdatesSection />}
    </PageScroll>
  );
}

/** Shared section shell: a title + optional description above the body. */
function Section({
  title,
  description,
  children,
}: {
  title: string;
  description?: string;
  children: ReactNode;
}) {
  return (
    <section>
      <h1 className="text-2xl font-medium">{title}</h1>
      {description && (
        <p className="mt-1 text-sm text-muted-foreground max-md:hidden">{description}</p>
      )}
      <div className="mt-6">{children}</div>
    </section>
  );
}

const transcriptViewCards: {
  value: TranscriptViewDefault;
  label: string;
  icon: typeof MessagesSquareIcon;
}[] = [
  { value: "chat", label: "Chat", icon: MessagesSquareIcon },
  { value: "terminal", label: "Terminal", icon: TerminalIcon },
];

const peerSessionMessageCards: {
  value: PeerSessionMessageDisplay;
  label: string;
  icon: typeof MessagesSquareIcon;
}[] = [
  { value: "collapse", label: "Collapse", icon: FoldVerticalIcon },
  { value: "show", label: "Show", icon: EyeIcon },
  { value: "hide", label: "Hide", icon: EyeOffIcon },
];

const workspacePanelCards: {
  value: WorkspacePanelDefault;
  label: string;
  icon: typeof PanelRightIcon;
}[] = [
  { value: "open", label: "Open", icon: PanelRightIcon },
  { value: "collapsed", label: "Collapsed", icon: PanelRightCloseIcon },
];

const workspaceTabCards: {
  value: DefaultWorkspaceTab;
  label: string;
  icon: ComponentType<{ className?: string }>;
}[] = [
  { value: "files", label: "Files", icon: FilesIcon },
  { value: "changes", label: "Changes", icon: FileDiffIcon },
  { value: "github", label: "Pull Requests", icon: GitPullRequestIcon },
  { value: "subagents", label: "Agents", icon: BotIcon },
  { value: "tasks", label: "Tasks", icon: ListChecksIcon },
];

/** Each tab's pin control, named on the Sidebar tabs row. */
const WORKSPACE_TAB_PIN_PARTS: Record<
  DefaultWorkspaceTab,
  "pinFiles" | "pinChanges" | "pinPullRequests" | "pinAgents" | "pinTasks"
> = {
  files: "pinFiles",
  changes: "pinChanges",
  github: "pinPullRequests",
  subagents: "pinAgents",
  tasks: "pinTasks",
};

/** Inline icon and label for compact settings choices. */
function iconButtonBody(Icon: ComponentType<{ className?: string }>, label: string) {
  return (
    <>
      <Icon aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
      <span className="text-ui font-normal md:font-medium">{label}</span>
    </>
  );
}

/** Centered icon + label body for the swipe-action cards. */
function iconCardBody(
  Icon: ComponentType<{ className?: string }>,
  label: string,
  iconClassName?: string,
) {
  return (
    <>
      <Icon aria-hidden="true" className={cn("size-6 text-muted-foreground", iconClassName)} />
      <span className="text-ui font-normal md:font-medium">{label}</span>
    </>
  );
}

/** A labeled Appearance subsection: heading + one-line helper + its control. */
function ThemeSubsection({
  labelId,
  descriptionId,
  title,
  helper,
  children,
}: {
  labelId: string;
  descriptionId?: string;
  title: string;
  helper: string;
  children: ReactNode;
}) {
  return (
    <div className="flex flex-col gap-3">
      <SettingsLabel
        label={title}
        labelId={labelId}
        descriptionId={descriptionId}
        description={helper}
      />
      {children}
    </div>
  );
}

/** Appearance mode: System / Light / Dark. */
function ModeControl() {
  const { theme, setTheme } = useTheme();
  const mode = normalizeThemeMode(theme);
  const followsHost = useHostTheme() !== undefined;
  const themeSettingsUrl = followsHost ? getOmnigentThemeSettingsUrl() : undefined;
  return (
    <SettingsItem entry={THEME_MODE_ENTRY} className="flex items-center justify-between gap-4">
      <div className="flex-1">
        <SettingsEntryLabel
          entry={THEME_MODE_ENTRY}
          description={followsHost ? "Follow Databricks, or force light or dark." : undefined}
        />
        {themeSettingsUrl && (
          <a
            {...settingsControlProps(THEME_MODE_ENTRY, "databricksSettings")}
            href={themeSettingsUrl}
            target="_blank"
            rel="noreferrer"
            className="text-sm font-medium text-primary underline underline-offset-2 hover:text-primary/80"
          >
            Databricks appearance settings
          </a>
        )}
      </div>
      <SettingsOwner entry={THEME_MODE_ENTRY}>
        <IconSegmentedControl<ThemeMode>
          labelledBy={settingsLabelId(THEME_MODE_ENTRY)}
          value={mode}
          onSelect={(next) => setTheme(next)}
          componentId="settings.appearance.theme_mode"
          items={THEME_MODE_OPTIONS.map((option) => ({
            value: option.mode,
            testId: `theme-${option.mode}`,
            label: themeModeLabel(option.mode, followsHost),
            icon: option.icon,
          }))}
        />
      </SettingsOwner>
    </SettingsItem>
  );
}

/** Terminal light/dark/match-app theme — its own section. */
function TerminalThemeControl() {
  const mode = useTerminalThemeMode();
  return (
    <SettingsItem entry={TERMINAL_THEME_ENTRY} className="flex items-center justify-between gap-4">
      <SettingsEntryLabel entry={TERMINAL_THEME_ENTRY} className="flex-1" />
      <SettingsOwner entry={TERMINAL_THEME_ENTRY}>
        <IconSegmentedControl<TerminalThemeMode>
          labelledBy={settingsLabelId(TERMINAL_THEME_ENTRY)}
          value={mode}
          onSelect={writeTerminalThemeMode}
          componentId="settings.appearance.terminal_theme"
          items={TERMINAL_THEME_OPTIONS.map((option) => ({
            value: option.mode,
            testId: `terminal-theme-${option.mode}`,
            label: option.label,
            icon: option.icon,
          }))}
        />
      </SettingsOwner>
    </SettingsItem>
  );
}

/** Default surface for terminal-first transcripts without a per-tab choice. */
function TranscriptViewDefaultControl() {
  const [value, setValue] = useState(() => readTranscriptViewDefault());
  const choose = useCallback((next: TranscriptViewDefault) => {
    setValue(next);
    writeTranscriptViewDefault(next);
  }, []);
  return (
    <SettingsItem entry={TRANSCRIPT_VIEW_DEFAULT_ENTRY}>
      <ThemeSubsection
        labelId={settingsLabelId(TRANSCRIPT_VIEW_DEFAULT_ENTRY)}
        descriptionId={settingsDescriptionId(TRANSCRIPT_VIEW_DEFAULT_ENTRY)}
        title="Default transcript view"
        helper="Open terminal-backed chats in Chat or Terminal view. In-chat choices are remembered for the current tab."
      >
        <SettingsOwner entry={TRANSCRIPT_VIEW_DEFAULT_ENTRY}>
          <CardRadioGroup<TranscriptViewDefault>
            compact
            labelledBy={settingsLabelId(TRANSCRIPT_VIEW_DEFAULT_ENTRY)}
            value={value}
            onSelect={choose}
            componentId="settings.appearance.transcript_view"
            className="flex flex-wrap gap-2"
            items={transcriptViewCards.map((card) => ({
              value: card.value,
              testId: `transcript-view-default-${card.value}`,
              body: iconButtonBody(card.icon, card.label),
            }))}
          />
        </SettingsOwner>
      </ThemeSubsection>
    </SettingsItem>
  );
}

/**
 * Default open/collapsed state for the right Workspace rail on brand-new chats.
 * Only applies when a session has no saved per-chat open state — existing
 * sessions keep restoring whatever the user last left them as.
 */
function WorkspacePanelDefaultControl() {
  const [value, setValue] = useState(() => readWorkspacePanelDefault());
  const choose = useCallback((next: WorkspacePanelDefault) => {
    setValue(next);
    writeWorkspacePanelDefault(next);
  }, []);
  return (
    <SettingsItem entry={WORKSPACE_PANEL_DEFAULT_ENTRY}>
      <ThemeSubsection
        labelId={settingsLabelId(WORKSPACE_PANEL_DEFAULT_ENTRY)}
        descriptionId={settingsDescriptionId(WORKSPACE_PANEL_DEFAULT_ENTRY)}
        title="Workspace panel"
        helper="Show the Workspace panel in new chats. Opening or closing it updates this default; existing chats keep their layout."
      >
        <SettingsOwner entry={WORKSPACE_PANEL_DEFAULT_ENTRY}>
          <CardRadioGroup<WorkspacePanelDefault>
            compact
            labelledBy={settingsLabelId(WORKSPACE_PANEL_DEFAULT_ENTRY)}
            value={value}
            onSelect={choose}
            componentId="settings.appearance.workspace_panel"
            className="flex flex-wrap gap-2"
            items={workspacePanelCards.map((card) => ({
              value: card.value,
              testId: `workspace-panel-default-${card.value}`,
              body: iconButtonBody(card.icon, card.label),
            }))}
          />
        </SettingsOwner>
      </ThemeSubsection>
    </SettingsItem>
  );
}

/** Pinned pages and the first tab for sessions without a remembered selection. */
function WorkspaceTabsControl() {
  const [value, setValue] = useState(() => readDefaultWorkspaceTab());
  // The tabs sidebar starts with nothing pinned, so Settings shows that layout's default.
  const layout = useTabsSidebar() ? "tabs" : "classic";
  const pinnedKey = useSyncExternalStore(subscribeWorkspaceTabPreferences, () =>
    readPinnedWorkspaceTabs(layout).join(","),
  );
  const pinned = defaultWorkspaceTabs.filter((tab) => pinnedKey.split(",").includes(tab));
  const labelId = settingsLabelId(DEFAULT_WORKSPACE_TAB_ENTRY);
  const pinnedLabelId = settingsLabelId(WORKSPACE_TABS_ENTRY);
  const pinnedCards = workspaceTabCards.filter((card) => pinned.includes(card.value));
  const firstTab = pinnedCards.find((card) => card.value === value) ?? pinnedCards[0];
  const previewTabs = firstTab
    ? [firstTab, ...pinnedCards.filter((card) => card !== firstTab)]
    : [];
  const choose = useCallback((next: DefaultWorkspaceTab) => {
    setValue(next);
    writeDefaultWorkspaceTab(next);
  }, []);
  const togglePin = (tab: DefaultWorkspaceTab, checked: boolean) => {
    const next = defaultWorkspaceTabs.filter((item) =>
      item === tab ? checked : pinned.includes(item),
    );
    writePinnedWorkspaceTabs(next, layout);
  };
  return (
    <div className="flex flex-col gap-4">
      <SettingsItem entry={WORKSPACE_TABS_ENTRY}>
        <ThemeSubsection
          labelId={pinnedLabelId}
          descriptionId={settingsDescriptionId(WORKSPACE_TABS_ENTRY)}
          title="Sidebar tabs"
          helper="Pin the pages you use most. Everything else stays in the + menu."
        >
          <div
            role="img"
            aria-label={`Sidebar preview: ${previewTabs.length ? `${previewTabs.map((tab) => tab.label).join(", ")} pinned` : "all pages in the + menu"}.`}
            className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-border bg-muted/25 px-3 py-2.5"
          >
            <span className="text-sm text-muted-foreground">Sidebar preview</span>
            <div aria-hidden="true" className="flex shrink-0 items-center gap-1">
              {previewTabs.map(({ value: tab, icon: Icon }) => (
                <span
                  key={tab}
                  className={cn(
                    "flex size-7 items-center justify-center rounded-md text-muted-foreground",
                    tab === firstTab?.value && "bg-background text-foreground shadow-xs",
                  )}
                >
                  <Icon className="size-4" />
                </span>
              ))}
              {previewTabs.length > 0 && <span className="mx-1 h-4 w-px bg-border" />}
              <span className="flex size-7 items-center justify-center text-muted-foreground">
                <PlusIcon className="size-4" />
              </span>
            </div>
          </div>
          <div role="group" aria-labelledby={pinnedLabelId} className="divide-y divide-border">
            {workspaceTabCards.map(({ value: tab, label, icon: Icon }) => {
              const isPinned = pinned.includes(tab);
              return (
                <div key={tab} className="flex items-center gap-3 py-2.5">
                  <Icon aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
                  <span className="flex-1 text-ui">{label}</span>
                  <Button
                    type="button"
                    variant="ghost"
                    size="sm"
                    {...settingsControlProps(WORKSPACE_TABS_ENTRY, WORKSPACE_TAB_PIN_PARTS[tab])}
                    aria-pressed={isPinned}
                    title={`${isPinned ? "Unpin" : "Pin"} ${label}`}
                    onClick={() => togglePin(tab, !isPinned)}
                    className={cn(
                      "min-w-24",
                      isPinned
                        ? "bg-primary/8 text-primary hover:bg-primary/12"
                        : "text-muted-foreground",
                    )}
                    componentId={`settings.appearance.pin_workspace_${tab}`}
                  >
                    <PinIcon
                      aria-hidden="true"
                      className={cn("size-3.5", isPinned && "fill-current")}
                    />
                    {isPinned ? "Pinned" : "Pin"}
                  </Button>
                </div>
              );
            })}
          </div>
        </ThemeSubsection>
      </SettingsItem>
      {firstTab && (
        <div className="border-t border-border pt-4">
          <SettingsItem entry={DEFAULT_WORKSPACE_TAB_ENTRY}>
            <ThemeSubsection
              labelId={labelId}
              descriptionId={settingsDescriptionId(DEFAULT_WORKSPACE_TAB_ENTRY)}
              title="Default Workspace tab"
              helper="Open this tab first, including in existing chats after reopening or refreshing. Later choices are remembered; file links still open their target."
            >
              <SettingsOwner entry={DEFAULT_WORKSPACE_TAB_ENTRY}>
                <CardRadioGroup<DefaultWorkspaceTab>
                  compact
                  labelledBy={labelId}
                  value={firstTab.value}
                  onSelect={choose}
                  className="flex flex-wrap gap-2"
                  items={pinnedCards.map((card) => ({
                    value: card.value,
                    testId: `workspace-tab-default-${card.value}`,
                    body: iconButtonBody(card.icon, card.label),
                  }))}
                />
              </SettingsOwner>
            </ThemeSubsection>
          </SettingsItem>
        </div>
      )}
    </div>
  );
}

function ColorThemeControl() {
  // Render each chip in the currently-resolved mode so it matches the app now
  // (honoring the embed's forced theme, not just next-themes' resolvedTheme).
  const isDark = useResolvedThemeMode() === "dark";
  // Shared with the theme picker, so a palette chosen there shows here.
  const selection = useThemePaletteSelection();
  const [customTheme, setCustomTheme] = useState<CustomTheme>(() => readCustomTheme());

  const choose = useCallback(
    (next: ThemeSelection) => {
      if (next === "custom") applyCustomTheme(customTheme);
      commitThemePalette(next);
    },
    [customTheme],
  );

  const selectedPalette =
    selection === "custom"
      ? null
      : (PALETTES.find((palette) => palette.id === selection) ?? PALETTES[0]);
  const editableTheme = selectedPalette
    ? createCustomThemeFromPalette(selectedPalette)
    : customTheme;
  const customSwatches = customThemeSwatches(customTheme);

  const updateCustomTheme = useCallback(
    (patch: Partial<CustomTheme>) => {
      const source =
        selection === "custom"
          ? customTheme
          : createCustomThemeFromPalette(
              PALETTES.find((palette) => palette.id === selection) ?? PALETTES[0],
            );
      const next = { ...source, ...patch };
      setCustomTheme(next);
      writeCustomTheme(next);
      applyCustomTheme(next);
      commitThemePalette("custom");
    },
    [customTheme, selection],
  );

  const selected =
    selection === "custom"
      ? {
          label: "Custom",
          light: customSwatches.light,
          dark: customSwatches.dark,
        }
      : selectedPalette!;
  const paletteDescription =
    selection === "custom"
      ? `Based on ${PALETTES.find((palette) => palette.id === customTheme.basePalette)?.label ?? "Omnigent"}`
      : selectedPalette?.blurb;

  return (
    <SettingsItem entry={COLOR_THEME_ENTRY}>
      <ThemeSubsection
        labelId={settingsLabelId(COLOR_THEME_ENTRY)}
        descriptionId={settingsDescriptionId(COLOR_THEME_ENTRY)}
        title="Color theme"
        helper="Choose a preset, then tune it across light and dark mode."
      >
        <div
          data-testid="color-theme-editor"
          className="overflow-hidden rounded-xl border bg-transparent"
        >
          <div className="flex flex-col gap-3 border-b bg-muted/30 p-4 sm:flex-row sm:items-center sm:justify-between">
            <div className="flex min-w-0 items-center gap-3">
              <div className="w-28 shrink-0 overflow-hidden rounded-lg shadow-sm">
                <PaletteSwatchPreview swatch={isDark ? selected.dark : selected.light} />
              </div>
              <SettingsLabel
                label="Theme palette"
                description={paletteDescription}
                descriptionClassName="truncate"
              />
            </div>
            <SettingsOwner entry={COLOR_THEME_ENTRY}>
              <SettingsSelect
                value={selection}
                onValueChange={(next) => {
                  if (isThemeSelection(next)) choose(next);
                }}
                componentId="settings.appearance.color_theme"
                valueHasNoPii
                options={[
                  ...PALETTES.map((palette) => ({
                    value: palette.id,
                    label: palette.label,
                    testId: `palette-${palette.id}`,
                  })),
                  { value: "custom", label: "Custom", testId: "palette-custom" },
                ]}
                data-testid="color-theme-select"
                className="w-full sm:w-48"
                leadingContent={<PaletteChip swatch={isDark ? selected.dark : selected.light} />}
              />
            </SettingsOwner>
          </div>

          <div className="px-4">
            <SettingsOwner entry={COLOR_THEME_ENTRY} part="accent">
              <ThemeColorPicker
                label="Accent"
                value={isDark ? editableTheme.darkAccent : editableTheme.accent}
                testId="custom-theme-accent"
                onChange={(accent) =>
                  updateCustomTheme(isDark ? { darkAccent: accent } : { accent })
                }
              />
            </SettingsOwner>
            <SettingsOwner entry={COLOR_THEME_ENTRY} part="tint">
              <ThemeColorPicker
                label="Background tint"
                value={isDark ? editableTheme.darkTint : editableTheme.tint}
                testId="custom-theme-tint"
                onChange={(tint) => updateCustomTheme(isDark ? { darkTint: tint } : { tint })}
              />
            </SettingsOwner>
            <div className="flex items-center justify-between gap-4 border-b border-border/70 py-4">
              <SettingsLabel
                label="Contrast"
                description="Separates text, borders, and surfaces."
              />
              <div className="flex w-52 items-center gap-3">
                <input
                  id="custom-theme-contrast"
                  type="range"
                  min="0"
                  max="100"
                  value={editableTheme.contrast}
                  {...settingsControlProps(COLOR_THEME_ENTRY, "contrast")}
                  data-testid="custom-theme-contrast"
                  onChange={(event) => updateCustomTheme({ contrast: Number(event.target.value) })}
                  className="theme-contrast-range min-w-0 flex-1 cursor-pointer"
                  style={{ "--range-progress": `${editableTheme.contrast}%` } as CSSProperties}
                />
                <output
                  htmlFor="custom-theme-contrast"
                  data-testid="custom-theme-contrast-value"
                  className="w-7 text-right text-sm font-medium tabular-nums"
                >
                  {editableTheme.contrast}
                </output>
              </div>
            </div>
            <div className="flex items-center justify-between gap-4 py-4">
              <SettingsLabel
                label="Translucent sidebars"
                description="Show the canvas through the conversation and Workspace sidebars."
              />
              <Switch
                {...settingsControlProps(COLOR_THEME_ENTRY, "translucentSidebars")}
                checked={editableTheme.translucentSidebar}
                onCheckedChange={(translucentSidebar) => updateCustomTheme({ translucentSidebar })}
                data-testid="custom-theme-translucent-sidebar"
                componentId="settings.appearance.translucent_sidebar"
              />
            </div>
          </div>
        </div>
      </ThemeSubsection>
    </SettingsItem>
  );
}

/**
 * Opt-in filter for the new-chat harness picker: when on, harnesses that
 * aren't set up on the selected host (missing CLI / auth) are hidden instead
 * of badged. Off by default so the picker keeps surfacing harnesses to set up.
 * Fails open — with no connected host or readiness info, nothing is hidden.
 */
function HideUnconfiguredHarnessesControl() {
  const [value, setValue] = useState(() => readHideUnconfiguredHarnesses());
  const toggle = useCallback((next: boolean) => {
    setValue(next);
    writeHideUnconfiguredHarnesses(next);
  }, []);
  return (
    <SettingsItem
      entry={HIDE_UNCONFIGURED_HARNESSES_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel entry={HIDE_UNCONFIGURED_HARNESSES_ENTRY} />
      <Switch
        {...settingsControlProps(HIDE_UNCONFIGURED_HARNESSES_ENTRY)}
        checked={value}
        onCheckedChange={toggle}
        data-testid="hide-unconfigured-harnesses-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.appearance.hide_unconfigured_harnesses"
      />
    </SettingsItem>
  );
}

/** How messages other sessions send appear in a chat, e.g. a supervisor's. */
function PeerSessionMessageDisplayControl() {
  const value = usePeerSessionMessageDisplay();
  return (
    <SettingsItem entry={PEER_SESSION_MESSAGES_ENTRY}>
      <ThemeSubsection
        labelId={settingsLabelId(PEER_SESSION_MESSAGES_ENTRY)}
        descriptionId={settingsDescriptionId(PEER_SESSION_MESSAGES_ENTRY)}
        title="Messages from other sessions"
        helper="Collapse or hide messages that agents in other sessions send to a chat. The agent still reads them in full."
      >
        <SettingsOwner entry={PEER_SESSION_MESSAGES_ENTRY}>
          <CardRadioGroup<PeerSessionMessageDisplay>
            compact
            labelledBy={settingsLabelId(PEER_SESSION_MESSAGES_ENTRY)}
            value={value}
            onSelect={writePeerSessionMessageDisplay}
            componentId="settings.appearance.peer_session_messages"
            className="flex flex-wrap gap-2"
            items={peerSessionMessageCards.map((card) => ({
              value: card.value,
              testId: `peer-session-messages-${card.value}`,
              body: iconButtonBody(card.icon, card.label),
            }))}
          />
        </SettingsOwner>
      </ThemeSubsection>
    </SettingsItem>
  );
}

/** Opt-in: fold other agents' progress messages the way Codex turns fold. */
function FoldAssistantNarrationControl() {
  const enabled = useFoldAssistantNarration();
  return (
    <SettingsItem
      entry={SHOW_FINAL_ANSWER_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel entry={SHOW_FINAL_ANSWER_ENTRY} />
      <Switch
        {...settingsControlProps(SHOW_FINAL_ANSWER_ENTRY)}
        checked={enabled}
        onCheckedChange={writeFoldAssistantNarration}
        data-testid="fold-assistant-narration-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.appearance.fold_assistant_narration"
      />
    </SettingsItem>
  );
}

/** On by default: expanded project folders list a page of sessions behind "Show more". */
function ProjectFolderPaginationControl() {
  const collapse = useProjectFolderCollapse();
  const pageSize = useProjectFolderPageSize();
  // The text being typed; null shows the saved size, so a bad entry reverts on blur.
  const [draft, setDraft] = useState<string | null>(null);
  return (
    <SettingsItem entry={PROJECT_FOLDER_PAGINATION_ENTRY}>
      <div className="flex items-start justify-between gap-6">
        <SettingsEntryLabel entry={PROJECT_FOLDER_PAGINATION_ENTRY} />
        <Switch
          {...settingsControlProps(PROJECT_FOLDER_PAGINATION_ENTRY)}
          checked={collapse}
          onCheckedChange={writeProjectFolderCollapse}
          data-testid="project-folder-collapse-toggle"
          className="mt-0.5 shrink-0"
          componentId="settings.appearance.project_folder_collapse"
        />
      </div>
      {collapse && (
        <div className="mt-4 flex items-center justify-between gap-6 border-t border-border pt-4">
          <SettingsLabel
            label='Sessions to show before "Show more"'
            description={`Each Show more click reveals this many more. Use a whole number from ${PROJECT_FOLDER_PAGE_SIZE_MIN} to ${PROJECT_FOLDER_PAGE_SIZE_MAX}.`}
          />
          <Input
            type="number"
            inputMode="numeric"
            min={PROJECT_FOLDER_PAGE_SIZE_MIN}
            max={PROJECT_FOLDER_PAGE_SIZE_MAX}
            step={1}
            {...settingsControlProps(PROJECT_FOLDER_PAGINATION_ENTRY, "pageSize")}
            data-testid="project-folder-page-size-input"
            className="h-9 w-20 shrink-0 tabular-nums"
            value={draft ?? String(pageSize)}
            onChange={(e) => {
              setDraft(e.target.value);
              const next = parseProjectFolderPageSize(e.target.value);
              if (next !== undefined) writeProjectFolderPageSize(next);
            }}
            onBlur={() => setDraft(null)}
            onKeyDown={(e) => {
              if (e.key === "Enter") e.currentTarget.blur();
            }}
          />
        </div>
      )}
    </SettingsItem>
  );
}

/** On by default: sidebar rows show hover Pin and Archive buttons beside the "…" menu. */
function SessionRowQuickActionsControl() {
  const shown = useSessionRowQuickActions();
  return (
    <SettingsItem
      entry={SESSION_ROW_QUICK_ACTIONS_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel entry={SESSION_ROW_QUICK_ACTIONS_ENTRY} />
      <Switch
        {...settingsControlProps(SESSION_ROW_QUICK_ACTIONS_ENTRY)}
        checked={shown}
        onCheckedChange={writeSessionRowQuickActions}
        data-testid="session-row-quick-actions-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.appearance.session_row_quick_actions"
      />
    </SettingsItem>
  );
}

const nestedAgentsPlacementChoices: { value: NestedAgentsPlacement; label: string }[] = [
  { value: "sidebar", label: "In the sidebar" },
  { value: "title", label: "In the session title" },
];

/** Where to switch between a session and its nested agents: the sidebar, or a title menu. */
function NestedAgentsPlacementControl() {
  const placement = useNestedAgentsPlacement();
  const current = nestedAgentsPlacementChoices.find((choice) => choice.value === placement);
  return (
    <SettingsItem
      entry={NESTED_AGENTS_PLACEMENT_ENTRY}
      className="flex items-center justify-between gap-4"
    >
      <SettingsEntryLabel entry={NESTED_AGENTS_PLACEMENT_ENTRY} className="flex-1" />
      <SettingsOwner entry={NESTED_AGENTS_PLACEMENT_ENTRY}>
        <Select
          value={placement}
          onValueChange={(next) => {
            const choice = nestedAgentsPlacementChoices.find((option) => option.value === next);
            if (choice) writeNestedAgentsPlacement(choice.value);
          }}
          componentId="settings.appearance.nested_agents_placement"
          valueHasNoPii
        >
          <SelectTrigger
            {...settingsControlProps(NESTED_AGENTS_PLACEMENT_ENTRY)}
            data-testid="nested-agents-placement-select"
            className="w-full sm:w-56"
          >
            <SelectValue>{current?.label}</SelectValue>
          </SelectTrigger>
          <SelectContent {...settingsOverlayProps(NESTED_AGENTS_PLACEMENT_ENTRY)}>
            {nestedAgentsPlacementChoices.map((choice) => (
              <SelectItem
                key={choice.value}
                value={choice.value}
                data-testid={`nested-agents-placement-${choice.value}`}
              >
                {choice.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </SettingsOwner>
    </SettingsItem>
  );
}

/** Let the chat column and assistant prose span the full pane width. */
function FullWidthChatControl() {
  const [value, setValue] = useState(() => readFullWidthChat());
  const toggle = useCallback((next: boolean) => {
    setValue(next);
    writeFullWidthChat(next);
    applyFullWidthChat(next);
  }, []);
  return (
    <SettingsItem entry={FULL_WIDTH_CHAT_ENTRY} className="flex items-start justify-between gap-6">
      <SettingsEntryLabel entry={FULL_WIDTH_CHAT_ENTRY} />
      <Switch
        {...settingsControlProps(FULL_WIDTH_CHAT_ENTRY)}
        checked={value}
        onCheckedChange={toggle}
        data-testid="full-width-chat-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.appearance.full_width_chat"
      />
    </SettingsItem>
  );
}

const SWIPE_ACTION_LABELS: Record<SwipeAction, string> = {
  archive: "Archive",
  delete: "Delete",
  none: "None",
};

/**
 * Archive is always blue and Delete always red, whatever the colour palette. These
 * shades keep AA contrast on every built-in palette's card, hover, open and menu surfaces.
 */
const SWIPE_ACTION_TONES: Record<SwipeAction, string | undefined> = {
  archive: "text-blue-700 dark:text-blue-300",
  delete: "text-red-800 dark:text-red-200",
  none: undefined,
};

// Menu items reset highlighted text to foreground; keep the tone on the checked item.
const SWIPE_ACTION_FOCUS_TONES: Record<SwipeAction, string | undefined> = {
  archive: "focus:text-blue-700 dark:focus:text-blue-300",
  delete: "focus:text-red-800 dark:focus:text-red-200",
  none: undefined,
};

const SWIPE_ACTION_ICONS: Record<SwipeAction, ComponentType<{ className?: string }>> = {
  archive: ArchiveIcon,
  delete: Trash2Icon,
  none: MinusIcon,
};

/**
 * Per-device swipe actions for sidebar session rows on touch devices. One
 * card per direction, laid out like the Default transcript view cards; each
 * opens a menu of Archive / Delete / None. Delete stays behind the row's
 * confirm dialog; None makes that direction inert.
 */
function SwipeActionsControl() {
  // Live subscription so the cards reflect writes from anywhere (other tabs,
  // and the shared source every session row reads). writeSwipeActions notifies.
  const actions = useSwipeActions();
  const swatch = useResolvedThemeMode() === "dark" ? DARK_MODE_PREVIEW : LIGHT_MODE_PREVIEW;
  const [openDirection, setOpenDirection] = useState<SwipeDirection | null>(null);
  const labelId = settingsLabelId(SWIPE_ACTIONS_ENTRY);

  const choose = useCallback(
    (direction: SwipeDirection, next: SwipeAction) => {
      writeSwipeActions({ ...actions, [direction]: next });
    },
    [actions],
  );
  const menuState = (direction: SwipeDirection) => ({
    open: openDirection === direction,
    onOpenChange: (next: boolean) => setOpenDirection(next ? direction : null),
  });
  const cardClass = (direction: SwipeDirection) =>
    // The border shows "selected" only while this card's menu is open.
    themeCardClass(openDirection === direction, false, "items-center gap-2 p-4");

  // One card per finger direction. Each names its own catalog part, so Settings search can
  // reveal it, which is why the two are written out rather than mapped.
  return (
    <SettingsItem entry={SWIPE_ACTIONS_ENTRY}>
      <ThemeSubsection
        labelId={labelId}
        descriptionId={settingsDescriptionId(SWIPE_ACTIONS_ENTRY)}
        title="Swipe actions"
        helper="Choose what swiping a session in the sidebar does. Delete always asks first."
      >
        <div role="group" aria-labelledby={labelId} className="grid grid-cols-2 gap-3">
          <DropdownMenu {...menuState("right")}>
            <DropdownMenuTrigger asChild>
              <button
                type="button"
                {...settingsControlProps(SWIPE_ACTIONS_ENTRY, "right", {
                  runtime: SWIPE_ACTION_LABELS[actions.right],
                })}
                data-testid="swipe-action-right"
                className={cardClass("right")}
              >
                <SwipeActionCardBody direction="right" action={actions.right} />
              </button>
            </DropdownMenuTrigger>
            {/* Radix names the menu after its card, e.g. "Swipe right: Archive". */}
            <DropdownMenuContent
              {...settingsOverlayProps(SWIPE_ACTIONS_ENTRY, "right")}
              className="min-w-(--radix-dropdown-menu-trigger-width)"
            >
              <SwipeActionMenuItems
                direction="right"
                action={actions.right}
                swatch={swatch}
                onChoose={(next) => choose("right", next)}
              />
            </DropdownMenuContent>
          </DropdownMenu>
          <DropdownMenu {...menuState("left")}>
            <DropdownMenuTrigger asChild>
              <button
                type="button"
                {...settingsControlProps(SWIPE_ACTIONS_ENTRY, "left", {
                  runtime: SWIPE_ACTION_LABELS[actions.left],
                })}
                data-testid="swipe-action-left"
                className={cardClass("left")}
              >
                <SwipeActionCardBody direction="left" action={actions.left} />
              </button>
            </DropdownMenuTrigger>
            <DropdownMenuContent
              {...settingsOverlayProps(SWIPE_ACTIONS_ENTRY, "left")}
              className="min-w-(--radix-dropdown-menu-trigger-width)"
            >
              <SwipeActionMenuItems
                direction="left"
                action={actions.left}
                swatch={swatch}
                onChoose={(next) => choose("left", next)}
              />
            </DropdownMenuContent>
          </DropdownMenu>
        </div>
      </ThemeSubsection>
    </SettingsItem>
  );
}

/** A swipe card's face: the current action's icon and name, toned by action. */
function SwipeActionCardBody({
  direction,
  action,
}: {
  direction: SwipeDirection;
  action: SwipeAction;
}) {
  const tone = SWIPE_ACTION_TONES[action];
  return (
    <>
      {iconCardBody(SWIPE_ACTION_ICONS[action], `Swipe ${direction}`, tone)}
      <span
        data-testid={`swipe-action-${direction}-label`}
        className={cn("flex items-center gap-1 text-sm text-muted-foreground", tone)}
      >
        {SWIPE_ACTION_LABELS[action]}
        <ChevronDownIcon aria-hidden="true" className="size-4 text-muted-foreground" />
      </span>
    </>
  );
}

/** A swipe card's menu: Archive / Delete / None, each with a preview of the swiped row. */
function SwipeActionMenuItems({
  direction,
  action,
  swatch,
  onChoose,
}: {
  direction: SwipeDirection;
  action: SwipeAction;
  swatch: PaletteSwatch;
  onChoose: (next: SwipeAction) => void;
}) {
  return (
    <DropdownMenuRadioGroup
      value={action}
      onValueChange={(next) => {
        if (isSwipeAction(next)) onChoose(next);
      }}
    >
      {swipeActionOptions.map((option) => (
        <DropdownMenuRadioItem
          key={option}
          value={option}
          data-testid={`swipe-action-${direction}-${option}`}
          className={cn(
            "gap-3 [&_svg]:text-current",
            option === action && [SWIPE_ACTION_TONES[option], SWIPE_ACTION_FOCUS_TONES[option]],
          )}
        >
          <span className="w-24 shrink-0">
            <SwipeActionPreview swatch={swatch} direction={direction} action={option} />
          </span>
          {SWIPE_ACTION_LABELS[option]}
        </DropdownMenuRadioItem>
      ))}
    </DropdownMenuRadioGroup>
  );
}

function AppearanceSection() {
  const { setTheme } = useTheme();
  const workspaceTabsLayout = useTabsSidebar() ? "tabs" : "classic";
  const [resetKey, setResetKey] = useState(0);
  const [isResetDialogOpen, setIsResetDialogOpen] = useState(false);
  const [isImportDialogOpen, setIsImportDialogOpen] = useState(false);
  const [importError, setImportError] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  const resetAppearance = () => {
    // Reset every appearance preference back to the product default.
    setTheme("system");

    writeTerminalThemeMode(TERMINAL_THEME_DEFAULT);

    commitThemePalette(DEFAULT_PALETTE);
    writeCustomTheme(DEFAULT_CUSTOM_THEME);
    applyCustomTheme(DEFAULT_CUSTOM_THEME);

    writeTranscriptViewDefault(TRANSCRIPT_VIEW_DEFAULT);

    writeWorkspacePanelDefault(WORKSPACE_PANEL_DEFAULT);

    writeDefaultWorkspaceTab(DEFAULT_WORKSPACE_TAB);
    resetPinnedWorkspaceTabs(workspaceTabsLayout);

    writeHideUnconfiguredHarnesses(DEFAULT_HIDE_UNCONFIGURED_HARNESSES);
    writeFoldAssistantNarration(DEFAULT_FOLD_ASSISTANT_NARRATION);
    writePeerSessionMessageDisplay(DEFAULT_PEER_SESSION_MESSAGE_DISPLAY);
    writeProjectFolderCollapse(DEFAULT_PROJECT_FOLDER_COLLAPSE);
    writeProjectFolderPageSize(PROJECT_FOLDER_PAGE_SIZE);
    writeSessionRowQuickActions(DEFAULT_SESSION_ROW_QUICK_ACTIONS);
    writeNestedAgentsPlacement(DEFAULT_NESTED_AGENTS_PLACEMENT);

    writeFullWidthChat(DEFAULT_FULL_WIDTH_CHAT);
    applyFullWidthChat(DEFAULT_FULL_WIDTH_CHAT);

    writeSwipeActions(DEFAULT_SWIPE_ACTIONS);

    applyUiFontFamily(UI_FONT_FAMILY_DEFAULT);

    writeCodeFontSizePx(CODE_FONT_SIZE_DEFAULT);
    writeCodeFontFamily(CODE_FONT_FAMILY_DEFAULT);
    writeCodeFontWeight(CODE_FONT_WEIGHT_DEFAULT);
    writeCodeBlockWordWrap(DEFAULT_CODE_BLOCK_WORD_WRAP);

    // Remove the persisted keys so this device has no appearance overrides at
    // all. Some write helpers already remove the key for the default value;
    // clearing the list here makes the intent explicit and keeps the reset
    // behavior consistent even if a helper changes later.
    if (typeof window !== "undefined") {
      try {
        for (const key of [
          "omnigent:ui-font-size",
          "omnigent:ui-font-family",
          "omnigent:code-font-size",
          "omnigent:code-font-family",
          "omnigent:code-font-weight",
          CODE_BLOCK_WORD_WRAP_STORAGE_KEY,
          "omnigent:terminal-theme",
          "omnigent:ui-theme-palette",
          "omnigent:custom-theme",
          "omnigent:default-transcript-view",
          "omnigent:default-workspace-panel",
          "omnigent:default-workspace-tab",
          PINNED_WORKSPACE_TABS_STORAGE_KEY,
          "omnigent:hide-unconfigured-harnesses",
          FOLD_ASSISTANT_NARRATION_STORAGE_KEY,
          PROJECT_FOLDER_COLLAPSE_STORAGE_KEY,
          PROJECT_FOLDER_PAGE_SIZE_STORAGE_KEY,
          SESSION_ROW_QUICK_ACTIONS_STORAGE_KEY,
          NESTED_AGENTS_PLACEMENT_STORAGE_KEY,
          HIDDEN_PICKER_AGENTS_STORAGE_KEY,
          FULL_WIDTH_CHAT_STORAGE_KEY,
          "omnigent:swipe-actions",
        ]) {
          window.localStorage.removeItem(key);
        }
      } catch {
        // localStorage access errors are non-fatal.
      }
      // As with import: a same-tab write fires no storage event.
      notifyHiddenPickerAgentsChanged();
    }
    applyStoredUiFontSize();

    // Remount the controls so they re-read the freshly-cleared defaults from
    // localStorage rather than keeping their stale seeded state.
    setResetKey((k) => k + 1);
  };

  const confirmResetAppearance = () => {
    resetAppearance();
    setIsResetDialogOpen(false);
  };

  const exportSettings = () => {
    const exported = collectSettings();
    if (exported) downloadSettings(exported);
  };

  const handleImportFile = async (file: File) => {
    setImportError(null);
    try {
      const imported = await readSettingsFile(file);
      applyImportedSettings(imported, workspaceTabsLayout);

      // Apply DOM side-effects so imported settings take effect immediately.
      // Note: web-theme is stored as plain string by next-themes, not JSON.
      const themeMode = imported.settings["web-theme"];
      if (themeMode && isThemeMode(themeMode)) setTheme(themeMode);
      applyStoredUiFontSize();
      applyUiFontFamily(readUiFontFamily());
      reloadThemePalette();
      applyCustomTheme(readCustomTheme());
      applyFullWidthChat(readFullWidthChat());

      setIsImportDialogOpen(false);
      setResetKey((k) => k + 1);
    } catch (err) {
      setImportError(err instanceof Error ? err.message : "Import failed.");
    }
  };

  return (
    <Section title="Appearance" description="Choose how Omnigent looks on this device.">
      <div className="flex flex-col gap-6">
        <div key={resetKey} className="flex flex-col gap-6">
          <SettingsGroup title="Theme" testId="settings-group-theme">
            <ModeControl />
            <div className="mt-4 border-t border-border pt-4">
              <TerminalThemeControl />
            </div>
            <div className="mt-4 border-t border-border pt-4">
              <ColorThemeControl />
            </div>
          </SettingsGroup>

          <SettingsGroup title="Chat defaults" testId="settings-group-chat">
            <TranscriptViewDefaultControl />
            <div className="mt-4 border-t border-border pt-4">
              <HideUnconfiguredHarnessesControl />
            </div>
            <div className="mt-4 border-t border-border pt-4">
              <PickerVisibilitySetting />
            </div>
            <div className="mt-4 border-t border-border pt-4">
              <FoldAssistantNarrationControl />
            </div>
            <div className="mt-4 border-t border-border pt-4">
              <PeerSessionMessageDisplayControl />
            </div>
            <div className="mt-4 border-t border-border pt-4">
              <FullWidthChatControl />
            </div>
          </SettingsGroup>

          <SettingsGroup title="Workspace" testId="settings-group-workspace">
            <WorkspacePanelDefaultControl />
            <div className="mt-4 border-t border-border pt-4">
              <WorkspaceTabsControl />
            </div>
          </SettingsGroup>

          <SettingsGroup title="Sidebar" testId="settings-group-sidebar">
            <SessionRowQuickActionsControl />
            <div className="mt-4 border-t border-border pt-4">
              <ProjectFolderPaginationControl />
            </div>
            <div className="mt-4 border-t border-border pt-4">
              <NestedAgentsPlacementControl />
            </div>
          </SettingsGroup>

          <SettingsGroup title="Interface typography" testId="settings-group-interface-type">
            <UiFontSizeControl />
            <div className="mt-4 border-t border-border pt-4">
              <UiFontFamilyControl />
            </div>
          </SettingsGroup>

          <SettingsGroup title="Code typography" testId="settings-group-code-type">
            <UiCodeFontSizeControl />
            <div className="mt-4 border-t border-border pt-4">
              <UiCodeFontFamilyControl />
            </div>
            <div className="mt-4 border-t border-border pt-4">
              <UiCodeFontWeightControl />
            </div>
          </SettingsGroup>

          <SettingsGroup title="Touch & mobile" testId="settings-group-touch">
            <SwipeActionsControl />
          </SettingsGroup>
        </div>

        <SettingsGroup title="Settings data" testId="settings-group-data">
          <SettingsItem
            entry={APPEARANCE_DATA_ENTRY}
            className="flex flex-col gap-2 md:flex-row md:flex-wrap md:items-center md:justify-end"
          >
            <Button
              variant="outline"
              size="sm"
              {...settingsControlProps(APPEARANCE_DATA_ENTRY, "export")}
              data-testid="export-settings-button"
              onClick={exportSettings}
            >
              <DownloadIcon className="size-4" />
              Export
            </Button>
            <Button
              variant="outline"
              size="sm"
              {...settingsControlProps(APPEARANCE_DATA_ENTRY, "import")}
              data-testid="import-settings-button"
              onClick={() => {
                setImportError(null);
                setIsImportDialogOpen(true);
              }}
            >
              <UploadIcon className="size-4" />
              Import
            </Button>
            <Dialog open={isResetDialogOpen} onOpenChange={setIsResetDialogOpen}>
              <DialogTrigger asChild>
                <Button
                  variant="outline"
                  size="sm"
                  {...settingsControlProps(APPEARANCE_DATA_ENTRY, "reset")}
                  data-testid="reset-appearance-button"
                  componentId="settings.appearance.open_reset_dialog"
                >
                  Reset to defaults
                </Button>
              </DialogTrigger>
              <DialogContent {...settingsOverlayProps(APPEARANCE_DATA_ENTRY, "reset")}>
                <DialogHeader>
                  <DialogTitle>Reset appearance?</DialogTitle>
                  <DialogDescription>
                    This will reset every appearance choice back to its default.
                  </DialogDescription>
                </DialogHeader>
                <DialogFooter>
                  <DialogClose asChild>
                    <Button data-settings-dialog-action="Cancel" variant="outline">
                      Cancel
                    </Button>
                  </DialogClose>
                  <Button
                    variant="default"
                    onClick={confirmResetAppearance}
                    {...settingsControlProps(APPEARANCE_DATA_ENTRY, "confirmReset")}
                    data-testid="reset-appearance-confirm"
                    componentId="settings.appearance.reset"
                  >
                    Reset
                  </Button>
                </DialogFooter>
              </DialogContent>
            </Dialog>
            <input
              ref={fileInputRef}
              type="file"
              accept=".json"
              hidden
              {...settingsFileInputProps(APPEARANCE_DATA_ENTRY, "chooseFile")}
              data-testid="import-settings-file-input"
              onChange={(e) => {
                const file = e.target.files?.[0];
                if (file) void handleImportFile(file);
                e.target.value = "";
              }}
            />
          </SettingsItem>
        </SettingsGroup>
      </div>

      <Dialog open={isImportDialogOpen} onOpenChange={setIsImportDialogOpen}>
        <DialogContent {...settingsOverlayProps(APPEARANCE_DATA_ENTRY, "import")}>
          <DialogHeader>
            <DialogTitle>Import settings</DialogTitle>
            <DialogDescription>
              Choose an exported Omnigent settings file to apply. This will overwrite your current
              appearance and preference settings.
            </DialogDescription>
          </DialogHeader>
          {importError && (
            <div
              role="alert"
              className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive"
            >
              {importError}
            </div>
          )}
          <DialogFooter>
            <DialogClose asChild>
              <Button data-settings-dialog-action="Cancel" variant="outline">
                Cancel
              </Button>
            </DialogClose>
            <Button
              variant="default"
              {...settingsControlProps(APPEARANCE_DATA_ENTRY, "chooseFile")}
              data-testid="import-settings-choose-file"
              onClick={() => fileInputRef.current?.click()}
            >
              Choose file
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </Section>
  );
}

/** Git behavior settings. */
function GitSection() {
  const info = useServerInfo();
  const archiveWorktreeCleanup = info !== "loading" && info.archive_worktree_cleanup === true;
  return (
    <Section title="Git" description="Configure how Omnigent works with Git.">
      <SettingsGroup title="Worktrees" testId="settings-group-worktrees">
        <AlwaysUseWorktreeControl />
        <div className="mt-4 border-t border-border pt-4">
          <DefaultBaseBranchControl />
        </div>
        {archiveWorktreeCleanup && (
          <div className="mt-4 border-t border-border pt-4">
            <DeleteWorktreesOnArchiveControl />
          </div>
        )}
      </SettingsGroup>
    </Section>
  );
}

/** GitHub brand mark (lucide dropped brand icons, so inline the glyph). */
function GithubMark({ className }: { className?: string }) {
  return (
    <svg viewBox="0 0 16 16" aria-hidden className={className} fill="currentColor">
      <path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8Z" />
    </svg>
  );
}

/**
 * Which panel connects/disconnects each provider. The server's
 * ``enabled_connections`` list says WHICH panels to show; this map says HOW to
 * render each. Adding a provider is one entry here plus one string server-side.
 */
const CONNECTION_PANELS: Record<string, ComponentType> = {
  github: GithubIntegrationControl,
  databricks: DatabricksIntegrationControl,
};

/**
 * Sandbox Integrations settings. Renders one connect/disconnect panel per
 * provider the server reports in ``enabled_connections``, in that order. The
 * MCP accounts have their own page; the nav hides this section without other providers.
 */
function IntegrationsSection() {
  const info = useServerInfo();
  const providers = info === "loading" ? [] : (info.enabled_connections ?? []);
  return (
    <Section
      title="Sandbox Integrations"
      description="External accounts your sandboxes use on your behalf."
    >
      <SettingsGroup title="Connections" testId="settings-group-integrations">
        {providers.map((provider, index) => {
          const Panel = CONNECTION_PANELS[provider];
          return Panel ? (
            <div key={provider} className={cn(index > 0 && "mt-4 border-t border-border pt-4")}>
              <Panel />
            </div>
          ) : null;
        })}
      </SettingsGroup>
    </Section>
  );
}

/**
 * Connect / disconnect a GitHub account. Once connected, a managed
 * sandbox launched by this user authenticates ``gh`` / git as them and
 * receives their public SSH keys (so they can SSH into their own box).
 * The connect action is a full-page redirect to GitHub; on return the
 * callback lands back here with ``?github=connected|error``.
 */
function GithubIntegrationControl() {
  const [status, setStatus] = useState<GithubConnectionStatus | null | "loading">("loading");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<"connected" | "error" | null>(null);

  const refresh = useCallback(async () => {
    try {
      setStatus(await fetchGithubStatus());
    } catch {
      setStatus(null);
    }
  }, []);

  useEffect(() => {
    void refresh();
    // Surface the callback outcome carried back in the URL, then strip it
    // so a reload doesn't re-show the banner.
    const params = new URLSearchParams(window.location.search);
    const outcome = params.get("github");
    if (outcome === "connected" || outcome === "error") {
      setNotice(outcome);
      params.delete("github");
      const qs = params.toString();
      window.history.replaceState({}, "", `${window.location.pathname}${qs ? `?${qs}` : ""}`);
    }
  }, [refresh]);

  const onDisconnect = useCallback(async () => {
    setBusy(true);
    try {
      await disconnectGithub();
      await refresh();
    } finally {
      setBusy(false);
    }
  }, [refresh]);

  const returnTo = `${window.location.pathname}${window.location.search}`;

  if (status === "loading" || status === null) {
    return (
      <SettingsItem entry={GITHUB_CONNECTION_ENTRY}>
        <SettingsEntryLabel entry={GITHUB_CONNECTION_ENTRY} labelClassName="text-sm" />
        <p className="text-sm text-muted-foreground">
          {status === "loading" ? "Checking…" : "GitHub status is unavailable."}
        </p>
      </SettingsItem>
    );
  }

  return (
    <SettingsItem entry={GITHUB_CONNECTION_ENTRY} className="flex flex-col gap-4">
      {notice === "connected" && (
        <div
          role="status"
          className="rounded-md border border-success/40 bg-success/10 px-3 py-2 text-sm"
        >
          GitHub account connected.
        </div>
      )}
      {notice === "error" && (
        <div
          role="alert"
          className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive"
        >
          Couldn't connect your GitHub account. Please try again.
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-3">
        <SettingsEntryLabel
          entry={GITHUB_CONNECTION_ENTRY}
          labelClassName="text-sm"
          className="flex-1"
          description={
            status.connected && status.login
              ? `Connected as ${status.login}. New sandboxes use your gh and git credentials and add your public SSH keys for SSH access.`
              : GITHUB_CONNECTION_ENTRY.description
          }
        />
        <div className="flex shrink-0 items-center gap-2">
          {status.connected ? (
            <Button
              variant="ghost"
              size="sm"
              className="h-9"
              {...settingsControlProps(GITHUB_CONNECTION_ENTRY, "disconnect")}
              disabled={busy}
              data-testid="github-disconnect"
              onClick={() => void onDisconnect()}
            >
              Disconnect
            </Button>
          ) : (
            <Button
              size="sm"
              className="h-9 gap-2"
              {...settingsControlProps(GITHUB_CONNECTION_ENTRY, "connect")}
              disabled={busy}
              data-testid="github-connect"
              onClick={() => beginGithubConnect(returnTo)}
            >
              <GithubMark className="size-4" />
              Connect GitHub
            </Button>
          )}
        </div>
      </div>

      {status.install_url && (
        <p className="text-xs text-muted-foreground">
          The app may need to be installed on your repositories.{" "}
          <a
            {...settingsControlProps(GITHUB_CONNECTION_ENTRY, "manageInstallation")}
            href={status.install_url}
            target="_blank"
            rel="noreferrer"
            className="underline underline-offset-2"
          >
            Manage installation
          </a>
          .
        </p>
      )}
    </SettingsItem>
  );
}

/**
 * Global default: start every new session in a git workspace in a fresh
 * randomly-named worktree, regardless of which folder the composer lands in.
 * Per-project "Random worktree" settings override this in either direction —
 * this only decides the default for workspaces a project hasn't set a choice on.
 */
function AlwaysUseWorktreeControl() {
  const [value, setValue] = useState(() => readAlwaysUseWorktree());
  const toggle = useCallback((next: boolean) => {
    setValue(next);
    writeAlwaysUseWorktree(next);
  }, []);
  return (
    <SettingsItem
      entry={ALWAYS_USE_WORKTREE_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel entry={ALWAYS_USE_WORKTREE_ENTRY} className="flex-1" />
      <Switch
        {...settingsControlProps(ALWAYS_USE_WORKTREE_ENTRY)}
        checked={value}
        onCheckedChange={toggle}
        data-testid="settings-always-use-worktree-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.git.always_use_worktree"
      />
    </SettingsItem>
  );
}

/**
 * Remove a session's git worktree when it's archived. Off until chosen; while
 * unset, the first archive of a worktree session asks instead.
 */
function DeleteWorktreesOnArchiveControl() {
  const [value, setValue] = useState(() => readDeleteWorktreesOnArchive() === true);
  const toggle = useCallback((next: boolean) => {
    setValue(next);
    writeDeleteWorktreesOnArchive(next);
  }, []);
  return (
    <SettingsItem
      entry={DELETE_WORKTREES_ON_ARCHIVE_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel entry={DELETE_WORKTREES_ON_ARCHIVE_ENTRY} className="flex-1" />
      <Switch
        {...settingsControlProps(DELETE_WORKTREES_ON_ARCHIVE_ENTRY)}
        checked={value}
        onCheckedChange={toggle}
        data-testid="settings-delete-worktrees-on-archive-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.git.delete_worktrees_on_archive"
      />
    </SettingsItem>
  );
}

/**
 * Connect / disconnect a Databricks workspace. Once connected, a managed
 * sandbox launched by this user reaches the Databricks Unity Gateway (MCP + model
 * serving) as them, using their per-user OAuth token. Databricks is
 * multi-workspace, so the user supplies their workspace URL. The connect action
 * is a full-page redirect to the workspace OAuth consent; on return the callback
 * lands here with ``?databricks=connected|error``.
 */
function DatabricksIntegrationControl() {
  const [status, setStatus] = useState<DatabricksConnectionStatus | null | "loading">("loading");
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<"connected" | "error" | null>(null);
  const [workspace, setWorkspace] = useState("");

  const refresh = useCallback(async () => {
    try {
      setStatus(await fetchDatabricksStatus());
    } catch {
      setStatus(null);
    }
  }, []);

  useEffect(() => {
    void refresh();
    const params = new URLSearchParams(window.location.search);
    const outcome = params.get("databricks");
    if (outcome === "connected" || outcome === "error") {
      setNotice(outcome);
      params.delete("databricks");
      const qs = params.toString();
      window.history.replaceState({}, "", `${window.location.pathname}${qs ? `?${qs}` : ""}`);
    }
  }, [refresh]);

  const onDisconnect = useCallback(async () => {
    setBusy(true);
    try {
      await disconnectDatabricks();
      await refresh();
    } finally {
      setBusy(false);
    }
  }, [refresh]);

  const returnTo = `${window.location.pathname}${window.location.search}`;

  // Feature not configured on this server: render nothing (like a build without it).
  if (status !== "loading" && status !== null && !status.enabled) {
    return null;
  }
  if (status === "loading" || status === null) {
    return (
      <SettingsItem entry={DATABRICKS_CONNECTION_ENTRY}>
        <SettingsEntryLabel entry={DATABRICKS_CONNECTION_ENTRY} labelClassName="text-sm" />
        <p className="text-sm text-muted-foreground">
          {status === "loading" ? "Checking…" : "Databricks status is unavailable."}
        </p>
      </SettingsItem>
    );
  }

  return (
    <SettingsItem entry={DATABRICKS_CONNECTION_ENTRY} className="flex flex-col gap-4">
      {notice === "connected" && (
        <div
          role="status"
          className="rounded-md border border-success/40 bg-success/10 px-3 py-2 text-sm"
        >
          Databricks workspace connected.
        </div>
      )}
      {notice === "error" && (
        <div
          role="alert"
          className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-sm text-destructive"
        >
          Couldn't connect your Databricks workspace. Please try again.
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-x-6 gap-y-3">
        <SettingsEntryLabel
          entry={DATABRICKS_CONNECTION_ENTRY}
          labelClassName="text-sm"
          className="flex-1"
          description={
            status.connected && status.workspace_host
              ? `Connected to ${status.workspace_host}${status.databricks_user ? ` as ${status.databricks_user}` : ""}. New sandboxes access Unity Gateway (MCP and model serving) as you.`
              : DATABRICKS_CONNECTION_ENTRY.description
          }
        />
        <div className="flex shrink-0 items-center gap-2">
          {status.connected ? (
            <Button
              variant="ghost"
              size="sm"
              className="h-9"
              {...settingsControlProps(DATABRICKS_CONNECTION_ENTRY, "disconnect")}
              disabled={busy}
              data-testid="databricks-disconnect"
              onClick={() => void onDisconnect()}
            >
              Disconnect
            </Button>
          ) : (
            <>
              <Input
                {...settingsControlProps(DATABRICKS_CONNECTION_ENTRY, "workspace")}
                type="text"
                inputMode="url"
                placeholder="workspace-host.cloud.databricks.com"
                className="h-9 w-64"
                value={workspace}
                onChange={(e) => setWorkspace(e.target.value)}
                data-testid="databricks-workspace"
              />
              <Button
                size="sm"
                className="h-9"
                {...settingsControlProps(DATABRICKS_CONNECTION_ENTRY, "connect")}
                disabled={busy || workspace.trim() === ""}
                data-testid="databricks-connect"
                onClick={() => beginDatabricksConnect(workspace.trim(), returnTo)}
              >
                Connect Databricks
              </Button>
            </>
          )}
        </div>
      </div>
    </SettingsItem>
  );
}

/**
 * Dispatch for messages sent while the agent is working (on by default).
 */
function AlwaysSteerControl() {
  const value = useAlwaysSteer();
  return (
    <SettingsItem entry={ALWAYS_STEER_ENTRY} className="flex items-start justify-between gap-6">
      <SettingsEntryLabel entry={ALWAYS_STEER_ENTRY} className="flex-1" />
      <Switch
        {...settingsControlProps(ALWAYS_STEER_ENTRY)}
        checked={value}
        onCheckedChange={writeAlwaysSteer}
        data-testid="always-steer-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.general.always_steer"
      />
    </SettingsItem>
  );
}

function ComposerSendShortcutControl() {
  const [enabled, setEnabled] = useState(() => readSubmitWithModEnter());
  const toggle = useCallback((next: boolean) => {
    setEnabled(next);
    writeSubmitWithModEnter(next);
  }, []);

  return (
    <SettingsItem
      entry={SUBMIT_WITH_MOD_ENTER_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel
        entry={SUBMIT_WITH_MOD_ENTER_ENTRY}
        className="flex-1"
        description={
          <>
            <p>Off: Enter submits and Shift+Enter or {ALT_KEY}+Enter inserts a newline.</p>
            <p>On: Enter inserts a newline and {MOD_KEY}+Enter submits.</p>
          </>
        }
      />
      <Switch
        {...settingsControlProps(SUBMIT_WITH_MOD_ENTER_ENTRY)}
        checked={enabled}
        onCheckedChange={toggle}
        data-testid="composer-submit-with-mod-enter-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.general.submit_with_mod_enter"
      />
    </SettingsItem>
  );
}

/** On by default: clicking a project opens its sessions board. */
function ProjectKanbanBoardControl() {
  const enabled = useProjectKanbanBoardPreference();
  return (
    <SettingsItem
      entry={PROJECT_KANBAN_BOARD_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel entry={PROJECT_KANBAN_BOARD_ENTRY} className="flex-1" />
      <Switch
        {...settingsControlProps(PROJECT_KANBAN_BOARD_ENTRY)}
        checked={enabled}
        onCheckedChange={writeProjectKanbanBoard}
        data-testid="project-kanban-board-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.general.project_kanban_board"
      />
    </SettingsItem>
  );
}

/** Off by default: a family shares one card, in its most urgent member's lane. */
function ProjectKanbanNestedCardsControl() {
  const enabled = useProjectKanbanNestedCardsPreference();
  // Only boards show cards, so the switch waits until boards are on.
  const boardsOn = useProjectKanbanBoardPreference();
  return (
    <SettingsItem
      entry={PROJECT_KANBAN_NESTED_CARDS_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel entry={PROJECT_KANBAN_NESTED_CARDS_ENTRY} className="flex-1" />
      <Switch
        {...settingsControlProps(PROJECT_KANBAN_NESTED_CARDS_ENTRY)}
        checked={enabled}
        onCheckedChange={writeProjectKanbanNestedCards}
        disabled={!boardsOn}
        data-testid="project-kanban-nested-cards-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.general.project_kanban_nested_cards"
      />
    </SettingsItem>
  );
}

/**
 * Where a plain click on a web link in chat content opens — desktop shells
 * with the embedded browser only. Off keeps the current behavior (the
 * default external browser); on routes the link into the conversation's
 * in-app browser tabs. Shift-click always stays external.
 */
function OpenLinksInAppControl() {
  const [enabled, setEnabled] = useState(readOpenLinksInApp);
  const toggle = useCallback((next: boolean) => {
    setEnabled(next);
    writeOpenLinksInApp(next);
  }, []);

  return (
    <SettingsItem
      entry={OPEN_LINKS_IN_APP_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel entry={OPEN_LINKS_IN_APP_ENTRY} className="flex-1" />
      <Switch
        {...settingsControlProps(OPEN_LINKS_IN_APP_ENTRY)}
        checked={enabled}
        onCheckedChange={toggle}
        data-testid="open-links-in-app-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.general.open_links_in_app"
      />
    </SettingsItem>
  );
}

/** How often the open pull request refreshes on this device, with the read budget on. */
function PullRequestRefreshControl() {
  const choice = pullRequestRefreshPreference.use();
  return (
    <SettingsItem
      entry={PULL_REQUEST_REFRESH_ENTRY}
      className="flex items-center justify-between gap-4"
    >
      <SettingsEntryLabel entry={PULL_REQUEST_REFRESH_ENTRY} className="flex-1" />
      <SettingsOwner entry={PULL_REQUEST_REFRESH_ENTRY}>
        <Select
          value={choice}
          onValueChange={(next) => {
            if (isPullRequestRefreshChoice(next)) pullRequestRefreshPreference.write(next);
          }}
          componentId="settings.general.pull_request_refresh"
          valueHasNoPii
        >
          <SelectTrigger
            {...settingsControlProps(PULL_REQUEST_REFRESH_ENTRY)}
            data-testid="pull-request-refresh-select"
            className="w-full sm:w-56"
          >
            <SelectValue>{PULL_REQUEST_REFRESH_LABELS[choice]}</SelectValue>
          </SelectTrigger>
          <SelectContent {...settingsOverlayProps(PULL_REQUEST_REFRESH_ENTRY)}>
            {PULL_REQUEST_REFRESH_CHOICES.map((value) => (
              <SelectItem key={value} value={value} data-testid={`pull-request-refresh-${value}`}>
                {PULL_REQUEST_REFRESH_LABELS[value]}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </SettingsOwner>
    </SettingsItem>
  );
}

/** Where a click on a chat's pull request link opens it; the same setting as ⌘K's row. */
function PullRequestOpenDestinationControl() {
  const setting = pullRequestOpenDestinationSetting(usePullRequestOpenDestinationState());
  const current = setting.choices.find((choice) => choice.value === setting.current);
  return (
    <SettingsItem
      entry={PULL_REQUEST_OPEN_DESTINATION_ENTRY}
      className="flex items-center justify-between gap-4"
    >
      <SettingsEntryLabel entry={PULL_REQUEST_OPEN_DESTINATION_ENTRY} className="flex-1" />
      <SettingsOwner entry={PULL_REQUEST_OPEN_DESTINATION_ENTRY}>
        <Select
          value={setting.current}
          onValueChange={(next) => void setting.choose(next)}
          componentId="settings.general.pull_request_open_destination"
          valueHasNoPii
        >
          <SelectTrigger
            {...settingsControlProps(PULL_REQUEST_OPEN_DESTINATION_ENTRY)}
            data-testid="pull-request-open-destination-select"
            className="w-full sm:w-56"
          >
            <SelectValue>{current?.label}</SelectValue>
          </SelectTrigger>
          <SelectContent {...settingsOverlayProps(PULL_REQUEST_OPEN_DESTINATION_ENTRY)}>
            {setting.choices.map((choice) => (
              <SelectItem
                key={choice.value}
                value={choice.value}
                data-testid={`pull-request-open-destination-${choice.value}`}
              >
                {choice.label}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </SettingsOwner>
    </SettingsItem>
  );
}

/**
 * Where omnigent opens a page for the user, with the Chrome browser on: chat links and the
 * workspace's new browser tab. A plain browser has no in-app browser, so it offers two choices,
 * and a choice this build can't use shows as the one it falls back to.
 */
function DefaultBrowserControl({ inAppBrowser }: { inAppBrowser: boolean }) {
  const [choice, setChoice] = useState<DefaultBrowser>(() => {
    const stored = readDefaultBrowser();
    return stored === "in-app" && !inAppBrowser ? "system" : stored;
  });
  const update = (value: string) => {
    if (value !== "system" && value !== "in-app" && value !== "chrome") return;
    setChoice(value);
    writeDefaultBrowser(value);
  };

  return (
    <SettingsItem
      entry={DEFAULT_BROWSER_ENTRY}
      className="flex flex-wrap items-start justify-between gap-x-6 gap-y-3"
    >
      <SettingsEntryLabel entry={DEFAULT_BROWSER_ENTRY} className="min-w-0 flex-1" />
      <Select
        value={choice}
        onValueChange={update}
        componentId="settings.general.default_browser"
        valueHasNoPii
      >
        <SelectTrigger
          {...settingsControlProps(DEFAULT_BROWSER_ENTRY)}
          data-testid="default-browser-select"
          className="w-48 shrink-0"
        >
          <SelectValue />
        </SelectTrigger>
        <SelectContent {...settingsOverlayProps(DEFAULT_BROWSER_ENTRY)}>
          <SelectItem value="system">System browser</SelectItem>
          {inAppBrowser && <SelectItem value="in-app">In-app browser</SelectItem>}
          <SelectItem value="chrome">Chrome browser</SelectItem>
        </SelectContent>
      </Select>
    </SettingsItem>
  );
}

/**
 * Whether a conversation link opened in this browser moves to the running
 * desktop app. Ordinary browsers only; off until the user accepts the page's offer.
 */
function OpenInDesktopAppControl() {
  const [enabled, setEnabled] = useState(readOpenInDesktopApp);
  const toggle = useCallback((next: boolean) => {
    setEnabled(next);
    writeOpenInDesktopApp(next);
  }, []);

  return (
    <SettingsItem
      entry={OPEN_IN_DESKTOP_APP_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel entry={OPEN_IN_DESKTOP_APP_ENTRY} className="flex-1" />
      <Switch
        {...settingsControlProps(OPEN_IN_DESKTOP_APP_ENTRY)}
        checked={enabled}
        onCheckedChange={toggle}
        data-testid="open-in-desktop-app-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.general.open_in_desktop_app"
      />
    </SettingsItem>
  );
}

function BackgroundSessionTitlesControl() {
  const [enabled, setEnabled] = useState(readBackgroundSessionTitlesEnabled);

  const toggle = useCallback((next: boolean) => {
    setEnabled(next);
    writeBackgroundSessionTitlesEnabled(next);
  }, []);

  return (
    <SettingsItem
      entry={BACKGROUND_SESSION_TITLES_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel entry={BACKGROUND_SESSION_TITLES_ENTRY} className="flex-1" />
      <Switch
        {...settingsControlProps(BACKGROUND_SESSION_TITLES_ENTRY)}
        checked={enabled}
        onCheckedChange={toggle}
        data-testid="background-session-titles-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.general.background_session_titles"
      />
    </SettingsItem>
  );
}

function OpenSubagentsInPanelControl() {
  const [enabled, setEnabled] = useState(readOpenSubagentsInPanel);

  const toggle = useCallback((next: boolean) => {
    // Sub-agent clicks read the stored value, so only show what was saved.
    if (writeOpenSubagentsInPanel(next)) setEnabled(next);
    else toast.error("Couldn't save this setting. Check that your browser allows site storage.");
  }, []);

  return (
    <SettingsItem
      entry={OPEN_SUBAGENTS_IN_PANEL_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel entry={OPEN_SUBAGENTS_IN_PANEL_ENTRY} className="flex-1" />
      <Switch
        {...settingsControlProps(OPEN_SUBAGENTS_IN_PANEL_ENTRY)}
        checked={enabled}
        onCheckedChange={toggle}
        data-testid="open-subagents-in-panel-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.general.open_subagents_in_panel"
      />
    </SettingsItem>
  );
}

function HoldNotificationsForBackgroundWorkControl() {
  const enabled = useHoldNotificationsForBackgroundWork();

  const toggle = useCallback((next: boolean) => {
    if (!writeHoldNotificationsForBackgroundWork(next)) {
      toast.error("Couldn't save this setting. Check that your browser allows site storage.");
    }
  }, []);

  return (
    <SettingsItem
      entry={HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_ENTRY}
      className="flex items-start justify-between gap-6"
    >
      <SettingsEntryLabel entry={HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_ENTRY} className="flex-1" />
      <Switch
        {...settingsControlProps(HOLD_NOTIFICATIONS_FOR_BACKGROUND_WORK_ENTRY)}
        checked={enabled}
        onCheckedChange={toggle}
        data-testid="hold-notifications-for-background-work-toggle"
        className="mt-0.5 shrink-0"
        componentId="settings.general.hold_notifications_for_background_work"
      />
    </SettingsItem>
  );
}

function TerminalClipboardControl() {
  const canRemember = canRememberTerminalClipboardPreference();
  const [preference, setPreference] = useState<TerminalClipboardPreference>(
    readTerminalClipboardPreference,
  );
  const [saveFailed, setSaveFailed] = useState(false);

  useEffect(
    () =>
      subscribeTerminalClipboardPreference((value) => {
        setPreference(value);
        setSaveFailed(false);
      }),
    [],
  );

  const update = (value: string) => {
    if (!canRemember) return;
    if (value !== "ask" && value !== "allow" && value !== "block") return;
    const saved = writeTerminalClipboardPreference(value);
    if (saved) setPreference(value);
    setSaveFailed(!saved);
  };

  return (
    <SettingsItem
      entry={TERMINAL_CLIPBOARD_ENTRY}
      className="flex flex-wrap items-start justify-between gap-x-6 gap-y-3"
    >
      <div className="min-w-0 flex-1">
        <SettingsEntryLabel
          entry={TERMINAL_CLIPBOARD_ENTRY}
          description={
            canRemember
              ? "Control copying from all sessions and terminals on this server, in this browser or app. Allowing it lets terminal programs silently replace your clipboard with unwanted text or commands."
              : "This connection can’t remember clipboard permissions. You can still allow or block copying for each open terminal."
          }
        />
        {saveFailed && (
          <span role="alert" className="text-sm text-destructive">
            Couldn&apos;t save this preference in this browser or app. Your previous setting is
            unchanged.
          </span>
        )}
      </div>
      <SettingsOwner entry={TERMINAL_CLIPBOARD_ENTRY}>
        <SettingsSelect
          value={preference}
          disabled={!canRemember}
          onValueChange={update}
          componentId="settings.general.terminal_clipboard"
          valueHasNoPii
          options={[
            { value: "ask", label: "Ask before copying" },
            { value: "allow", label: "Allow copying" },
            { value: "block", label: "Block copying" },
          ]}
          data-testid="terminal-clipboard-preference-select"
          className="w-48 shrink-0"
        />
      </SettingsOwner>
    </SettingsItem>
  );
}

function AdminViewControl() {
  if (!useAdminViewSwitchShown()) return null;
  return (
    <SettingsGroup title="Administration">
      <SettingsItem entry={ADMIN_VIEW_ENTRY} className="flex items-center justify-between gap-4">
        <SettingsEntryLabel entry={ADMIN_VIEW_ENTRY} />
        <Switch
          {...settingsControlProps(ADMIN_VIEW_ENTRY)}
          checked={isAdminViewEnabled()}
          onCheckedChange={(enabled) => {
            try {
              setAdminViewEnabled(enabled);
            } catch (error) {
              toast.error(error instanceof Error ? error.message : "Could not change admin view.");
            }
          }}
          componentId="settings.general.admin_view"
        />
      </SettingsItem>
    </SettingsGroup>
  );
}

/** App-wide behavior settings. */
/** The viewer's Omni Advisor switch, where the server offers it. */
function ProactiveAgentGroup() {
  const { available } = useProactiveAgentSettings();
  if (!available) return null;
  return (
    <SettingsGroup title={PROACTIVE_AGENT_DISPLAY_NAME} testId="settings-group-proactive-agent">
      <ProactiveAgentSettingControl scope="me" entry={PROACTIVE_AGENT_ENTRY} />
    </SettingsGroup>
  );
}

function GeneralSection() {
  const info = useServerInfo();
  const titleInstructions = info !== "loading" && info.session_title_instructions === true;
  const chromeBrowserOffered = isFeatureEnabled(info, "chrome_browser");
  const globalShortcut = supportsGlobalShortcut();
  const widenWindowForRightSidebar = supportsWidenWindowForRightSidebar();
  const pullRequestsV2 = usePullRequestsV2();
  const githubReadBudget = isFeatureEnabled(info, "github_read_budget");
  return (
    <Section title="General" description="Configure general Omnigent behavior.">
      <div className="flex flex-col gap-6">
        <SettingsGroup title="Composer" testId="settings-group-composer">
          <ComposerSendShortcutControl />
          <div className="mt-4 border-t border-border pt-4">
            <AlwaysSteerControl />
          </div>
        </SettingsGroup>
        {isFeatureEnabled(info, "project_kanban") && (
          <SettingsGroup title="Projects" testId="settings-group-projects">
            <ProjectKanbanBoardControl />
            <div className="mt-4 border-t border-border pt-4">
              <ProjectKanbanNestedCardsControl />
            </div>
          </SettingsGroup>
        )}
        <SettingsGroup title="Sessions" testId="settings-group-sessions">
          <BackgroundSessionTitlesControl />
          {titleInstructions && (
            <div className="mt-4 border-t border-border pt-4">
              <SessionTitleInstructionsControl />
            </div>
          )}
          {isFeatureEnabled(info, "default_system_prompt") && (
            <div className="mt-4 border-t border-border pt-4">
              <DefaultSystemPromptControl />
            </div>
          )}
          <div className="mt-4 border-t border-border pt-4">
            <OpenSubagentsInPanelControl />
          </div>
        </SettingsGroup>
        <SettingsGroup title="Notifications" testId="settings-group-notifications">
          <HoldNotificationsForBackgroundWorkControl />
        </SettingsGroup>
        <SettingsGroup title="Terminal" testId="settings-group-terminal">
          <TerminalClipboardControl />
        </SettingsGroup>
        <ProactiveAgentGroup />
        {(chromeBrowserOffered || supportsBrowser() || pullRequestsV2) && (
          <SettingsGroup title="Links" testId="settings-group-links">
            {chromeBrowserOffered ? (
              <DefaultBrowserControl inAppBrowser={supportsBrowser()} />
            ) : (
              supportsBrowser() && <OpenLinksInAppControl />
            )}
            {pullRequestsV2 && <PullRequestOpenDestinationControl />}
          </SettingsGroup>
        )}
        {githubReadBudget && (
          <SettingsGroup title="Pull requests" testId="settings-group-pull-requests">
            <PullRequestRefreshControl />
          </SettingsGroup>
        )}
        {chromeBrowserOffered && <ChromeBrowserSettingsGroup />}
        {desktopAppHandoffSupported() && (
          <SettingsGroup title="Conversation links" testId="settings-group-conversation-links">
            <OpenInDesktopAppControl />
          </SettingsGroup>
        )}
        <BrowserAgentToolsSettingsGroup />
        <TrustedRemoteHostsSettingsGroup />
        {(globalShortcut || widenWindowForRightSidebar) && (
          <SettingsGroup title="Desktop app" testId="settings-group-desktop-app">
            {globalShortcut && <GlobalShortcutControl />}
            {globalShortcut && isFeatureEnabled(info, "floating_composer") && (
              // Empty, and hidden, unless the shell can change the panel's shortcut by id.
              <div className="mt-4 border-t border-border pt-4 empty:hidden">
                <GlobalShortcutControl shortcutId="floatingComposer" />
              </div>
            )}
            {widenWindowForRightSidebar && (
              <div className={cn(globalShortcut && "mt-4 border-t border-border pt-4")}>
                <WidenWindowForRightSidebarControl />
              </div>
            )}
          </SettingsGroup>
        )}
        <AdminViewControl />
      </div>
    </Section>
  );
}

/**
 * Default base branch for new worktrees. When set, the new-session composer
 * pre-fills the base-branch field as you name a new branch, so the worktree
 * branches off it. Leave blank to keep the field empty (worktrees default to
 * the current branch).
 */
function DefaultBaseBranchControl() {
  const [branch, setBranch] = useState(() => readDefaultBaseBranch() ?? "");

  const update = useCallback((next: string) => {
    setBranch(next);
    writeDefaultBaseBranch(next);
  }, []);

  return (
    <SettingsItem
      entry={DEFAULT_BASE_BRANCH_ENTRY}
      className="flex flex-wrap items-center justify-between gap-x-6 gap-y-3"
    >
      <SettingsEntryLabel entry={DEFAULT_BASE_BRANCH_ENTRY} className="flex-1" />
      <Input
        {...settingsControlProps(DEFAULT_BASE_BRANCH_ENTRY)}
        type="text"
        data-testid="settings-default-base-branch-input"
        placeholder="e.g. main"
        spellCheck={false}
        autoCapitalize="off"
        autoCorrect="off"
        className="h-9 w-56 shrink-0"
        value={branch}
        onChange={(e) => update(e.target.value)}
        componentId="settings.git.default_branch"
      />
    </SettingsItem>
  );
}

/** Interface and conversation font size stepper. Updates --desktop-ui-font-size
 * without resizing layout or icons. */
function UiFontSizeControl() {
  // `px` is the committed value: clamped, persisted, and applied to the UI.
  // `draft` is the raw text in the box, kept separate so mid-edit states the
  // committed value can't hold — a transient out-of-range number (e.g. "1" on
  // the way to "18") or an empty field while retyping — don't get clamped on
  // every keystroke. We only commit while typing when the draft is already a
  // valid in-range size; blur/Enter clamps and re-syncs the text.
  const [px, setPx] = useState(() => readAppliedUiFontSizePx());
  const [draft, setDraft] = useState(() => String(px));

  useEffect(() => {
    if (typeof window.matchMedia !== "function") return;
    const media = window.matchMedia(UI_FONT_SIZE_MOBILE_QUERY);
    const syncViewportDefault = () => {
      const next = readAppliedUiFontSizePx();
      setPx(next);
      setDraft(String(next));
    };
    media.addEventListener("change", syncViewportDefault);
    return () => media.removeEventListener("change", syncViewportDefault);
  }, []);

  const commit = useCallback((next: number) => {
    const clamped = clampUiFontSizePx(next);
    setPx(clamped);
    setDraft(String(clamped));
    writeUiFontSizePx(clamped);
    applyDesktopUiFontSize(clamped);
  }, []);

  const onDraftChange = useCallback((text: string) => {
    setDraft(text);
    // Apply live only once the field holds a valid, in-range whole number;
    // leave partial/out-of-range/empty drafts untouched until blur.
    if (/^\d+$/.test(text)) {
      const value = Number(text);
      if (value >= UI_FONT_SIZE_MIN && value <= UI_FONT_SIZE_MAX) {
        setPx(value);
        writeUiFontSizePx(value);
        applyDesktopUiFontSize(value);
      }
    }
  }, []);

  // Clamp and re-sync the text to the committed value. An empty or invalid
  // draft reverts to the last committed size rather than a bogus one.
  const commitDraft = useCallback(() => {
    const value = Number(draft);
    const next = Number.isFinite(value) && draft.trim() !== "" ? clampUiFontSizePx(value) : px;
    if (next !== px) commit(next);
    else setDraft(String(px));
  }, [commit, draft, px]);

  const atMin = px <= UI_FONT_SIZE_MIN;
  const atMax = px >= UI_FONT_SIZE_MAX;

  return (
    <SettingsItem entry={UI_FONT_SIZE_ENTRY} className="flex items-center justify-between gap-6">
      <SettingsEntryLabel entry={UI_FONT_SIZE_ENTRY} className="flex-1" />
      {/* One cohesive pill: [ −  | value px |  + ]. Segments share the pill
          border via inner dividers rather than floating as separate boxes. */}
      <div
        role="group"
        aria-label="Interface font size"
        className={cn(
          "inline-flex h-9 shrink-0 items-stretch overflow-hidden rounded-lg border border-input bg-background transition-colors dark:bg-input",
          "focus-within:border-ring focus-within:ring-3 focus-within:ring-ring/50",
        )}
      >
        <SettingsOwner entry={UI_FONT_SIZE_ENTRY} part="decrease">
          <StepperButton
            testId="ui-font-size-dec"
            disabled={atMin}
            onClick={() => commit(px - UI_FONT_SIZE_STEP)}
            componentId="settings.appearance.ui_font_decrease"
          >
            <MinusIcon className="ui-icon" />
          </StepperButton>
        </SettingsOwner>
        <div className="flex items-center border-x border-input px-2 tabular-nums">
          <input
            type="number"
            inputMode="numeric"
            min={UI_FONT_SIZE_MIN}
            max={UI_FONT_SIZE_MAX}
            step={UI_FONT_SIZE_STEP}
            {...settingsControlProps(UI_FONT_SIZE_ENTRY, "field")}
            data-testid="ui-font-size-input"
            className="w-8 bg-transparent text-center text-ui font-medium tabular-nums outline-none [appearance:textfield] [&::-webkit-inner-spin-button]:appearance-none [&::-webkit-outer-spin-button]:appearance-none"
            value={draft}
            onChange={(e) => onDraftChange(e.target.value)}
            onBlur={commitDraft}
            onKeyDown={(e) => {
              if (e.key === "Enter") e.currentTarget.blur();
            }}
          />
        </div>
        <SettingsOwner entry={UI_FONT_SIZE_ENTRY} part="increase">
          <StepperButton
            testId="ui-font-size-inc"
            disabled={atMax}
            onClick={() => commit(px + UI_FONT_SIZE_STEP)}
            componentId="settings.appearance.ui_font_increase"
          >
            <PlusIcon className="ui-icon" />
          </StepperButton>
        </SettingsOwner>
      </div>
    </SettingsItem>
  );
}

/**
 * UI font family picker. Free-text (Cursor-style): type any font installed on
 * this device; blank means "System default", which falls back to the existing
 * --font-sans stack. Applies live and persists on every change via the
 * --ui-font-family variable (see lib/uiFontPreferences.ts). Like the size
 * control it stays visible when embedded — a per-device readability pref that
 * doesn't conflict with host theming.
 */
function UiFontFamilyControl() {
  const [family, setFamily] = useState(() => readUiFontFamily());

  const update = useCallback((next: string) => {
    setFamily(next);
    writeUiFontFamily(next);
    applyUiFontFamily(next);
  }, []);

  const isDefault = family.trim() === UI_FONT_FAMILY_DEFAULT;

  return (
    <SettingsItem
      entry={UI_FONT_FAMILY_ENTRY}
      role="group"
      aria-label="Font family"
      className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-2 gap-y-3 md:grid-cols-[minmax(0,1fr)_auto_auto]"
    >
      <SettingsEntryLabel entry={UI_FONT_FAMILY_ENTRY} className="md:mr-4" />
      <Button
        type="button"
        variant="ghost"
        size="sm"
        {...settingsControlProps(UI_FONT_FAMILY_ENTRY, "reset")}
        data-testid="ui-font-family-reset"
        disabled={isDefault}
        className={cn("h-9", isDefault && "invisible")}
        onClick={() => update(UI_FONT_FAMILY_DEFAULT)}
        componentId="settings.appearance.ui_font_family_reset"
      >
        Reset
      </Button>
      <Input
        type="text"
        {...settingsControlProps(UI_FONT_FAMILY_ENTRY, "field")}
        data-testid="ui-font-family-input"
        placeholder="System default"
        spellCheck={false}
        autoCapitalize="off"
        autoCorrect="off"
        className="col-span-2 h-9 w-full md:col-span-1 md:w-56"
        value={family}
        onChange={(e) => update(e.target.value)}
      />
    </SettingsItem>
  );
}

/**
 * Code font size stepper. Sizes the code editor (Monaco) and terminal (xterm)
 * — fixed-pixel widgets that don't inherit the desktop UI typography tokens, so
 * writing the pref emits to already-mounted editors/terminals (see
 * lib/codeFontPreferences.ts). Same free-editing draft/commit + blur-clamp
 * behavior as UiFontSizeControl; only the bounds and storage differ.
 */
function UiCodeFontSizeControl() {
  // `px` is the committed value; `draft` is the raw text in the box, kept
  // separate so a transient out-of-range/empty mid-edit state isn't clamped or
  // persisted on every keystroke. We only commit while typing when the draft is
  // already a valid in-range size; blur/Enter clamps and re-syncs the text.
  const [px, setPx] = useState(() => readCodeFontSizePx());
  const [draft, setDraft] = useState(() => String(px));

  const commit = useCallback((next: number) => {
    const clamped = clampCodeFontSizePx(next);
    setPx(clamped);
    setDraft(String(clamped));
    writeCodeFontSizePx(clamped);
  }, []);

  const onDraftChange = useCallback((text: string) => {
    setDraft(text);
    // Apply live only once the field holds a valid, in-range whole number;
    // leave partial/out-of-range/empty drafts untouched until blur.
    if (/^\d+$/.test(text)) {
      const value = Number(text);
      if (value >= CODE_FONT_SIZE_MIN && value <= CODE_FONT_SIZE_MAX) {
        setPx(value);
        writeCodeFontSizePx(value);
      }
    }
  }, []);

  // Clamp and re-sync the text to the committed value. An empty or invalid
  // draft reverts to the last committed size rather than a bogus one.
  const commitDraft = useCallback(() => {
    const value = Number(draft);
    commit(Number.isFinite(value) && draft.trim() !== "" ? value : px);
  }, [commit, draft, px]);

  const atMin = px <= CODE_FONT_SIZE_MIN;
  const atMax = px >= CODE_FONT_SIZE_MAX;

  return (
    <SettingsItem entry={CODE_FONT_SIZE_ENTRY} className="flex items-center justify-between gap-6">
      <SettingsEntryLabel entry={CODE_FONT_SIZE_ENTRY} className="flex-1" />
      {/* One cohesive pill: [ −  | value px |  + ] — same shell as the UI
          font-size control. */}
      <div
        role="group"
        aria-label="Code font size"
        className={cn(
          "inline-flex h-9 shrink-0 items-stretch overflow-hidden rounded-lg border border-input bg-background transition-colors dark:bg-input",
          "focus-within:border-ring focus-within:ring-3 focus-within:ring-ring/50",
        )}
      >
        <SettingsOwner entry={CODE_FONT_SIZE_ENTRY} part="decrease">
          <StepperButton
            testId="code-font-size-dec"
            disabled={atMin}
            onClick={() => commit(px - CODE_FONT_SIZE_STEP)}
            componentId="settings.appearance.code_font_decrease"
          >
            <MinusIcon className="ui-icon" />
          </StepperButton>
        </SettingsOwner>
        <div className="flex items-center border-x border-input px-2 tabular-nums">
          <input
            type="number"
            inputMode="numeric"
            min={CODE_FONT_SIZE_MIN}
            max={CODE_FONT_SIZE_MAX}
            step={CODE_FONT_SIZE_STEP}
            {...settingsControlProps(CODE_FONT_SIZE_ENTRY, "field")}
            data-testid="code-font-size-input"
            className="w-8 bg-transparent text-center text-ui font-medium tabular-nums outline-none [appearance:textfield] [&::-webkit-inner-spin-button]:appearance-none [&::-webkit-outer-spin-button]:appearance-none"
            value={draft}
            onChange={(e) => onDraftChange(e.target.value)}
            onBlur={commitDraft}
            onKeyDown={(e) => {
              if (e.key === "Enter") e.currentTarget.blur();
            }}
          />
        </div>
        <SettingsOwner entry={CODE_FONT_SIZE_ENTRY} part="increase">
          <StepperButton
            testId="code-font-size-inc"
            disabled={atMax}
            onClick={() => commit(px + CODE_FONT_SIZE_STEP)}
            componentId="settings.appearance.code_font_increase"
          >
            <PlusIcon className="ui-icon" />
          </StepperButton>
        </SettingsOwner>
      </div>
    </SettingsItem>
  );
}

/**
 * Code font family picker. Free-text (Cursor-style): type any monospace font
 * installed on this device; blank means the editor/terminal default (the shared
 * mono stack). Applies live and persists on every change via the code-font
 * pub/sub (see lib/codeFontPreferences.ts). Mirrors UiFontFamilyControl.
 */
function UiCodeFontFamilyControl() {
  const [family, setFamily] = useState(() => readCodeFontFamily());

  const update = useCallback((next: string) => {
    setFamily(next);
    writeCodeFontFamily(next);
  }, []);

  const isDefault = family.trim() === CODE_FONT_FAMILY_DEFAULT;

  return (
    <SettingsItem
      entry={CODE_FONT_FAMILY_ENTRY}
      role="group"
      aria-label="Code font family"
      className="grid grid-cols-[minmax(0,1fr)_auto] items-center gap-x-2 gap-y-3 md:grid-cols-[minmax(0,1fr)_auto_auto]"
    >
      <SettingsEntryLabel entry={CODE_FONT_FAMILY_ENTRY} className="md:mr-4" />
      <Button
        type="button"
        variant="ghost"
        size="sm"
        {...settingsControlProps(CODE_FONT_FAMILY_ENTRY, "reset")}
        data-testid="code-font-family-reset"
        disabled={isDefault}
        className={cn("h-9", isDefault && "invisible")}
        onClick={() => update(CODE_FONT_FAMILY_DEFAULT)}
        componentId="settings.appearance.code_font_family_reset"
      >
        Reset
      </Button>
      <Input
        type="text"
        {...settingsControlProps(CODE_FONT_FAMILY_ENTRY, "field")}
        data-testid="code-font-family-input"
        placeholder="Editor default"
        spellCheck={false}
        autoCapitalize="off"
        autoCorrect="off"
        className="col-span-2 h-9 w-full md:col-span-1 md:w-56"
        value={family}
        onChange={(e) => update(e.target.value)}
      />
    </SettingsItem>
  );
}

/** Font weight preset shared by Monaco and xterm code surfaces. */
function UiCodeFontWeightControl() {
  const [heavier, setHeavier] = useState(() => readCodeFontWeight() === CODE_FONT_WEIGHT_HEAVIER);

  const toggle = (enabled: boolean) => {
    setHeavier(enabled);
    writeCodeFontWeight(enabled ? CODE_FONT_WEIGHT_HEAVIER : CODE_FONT_WEIGHT_NORMAL);
  };

  return (
    <SettingsItem
      entry={CODE_FONT_WEIGHT_ENTRY}
      className="flex items-center justify-between gap-6"
      data-testid="code-font-weight-control"
    >
      <SettingsEntryLabel entry={CODE_FONT_WEIGHT_ENTRY} className="flex-1" />
      <Switch
        {...settingsControlProps(CODE_FONT_WEIGHT_ENTRY, "toggle")}
        checked={heavier}
        onCheckedChange={toggle}
        data-testid="heavier-code-text-toggle"
        className="shrink-0"
        componentId="settings.appearance.heavier_code_text"
      />
    </SettingsItem>
  );
}

/** Flanking +/- segment of the font-size pill: square, ghost-hover, no border. */
function StepperButton({
  testId,
  disabled,
  onClick,
  componentId,
  children,
}: {
  testId: string;
  disabled: boolean;
  onClick: () => void;
  componentId?: string;
  children: ReactNode;
}) {
  const { trackClick } = useOmnigentAnalytics();
  const owned = useSettingsOwnership();
  return (
    <button
      type="button"
      {...owned.control()}
      data-testid={testId}
      disabled={disabled}
      onClick={() => {
        if (componentId) trackClick(componentId, "button");
        onClick();
      }}
      className={cn(
        "flex w-9 cursor-pointer items-center justify-center text-muted-foreground transition-colors",
        "hover:bg-muted hover:text-foreground dark:hover:bg-muted/50",
        "disabled:pointer-events-none disabled:opacity-40",
      )}
    >
      {children}
    </button>
  );
}

function ShortcutsSection() {
  return (
    <Section title="Keyboard shortcuts" description="Speed up common actions with the keyboard.">
      <SearchableShortcutsList />
    </Section>
  );
}

/**
 * Desktop-only: shows which Omnigent CLI binary the shell resolved
 * (auto-detected or a custom override). Read-only — setting a custom path is
 * done on the connect/setup screen (the trusted surface that allows free-text
 * entry); the SPA exposes no path setter. A safe "reset to auto-detected" stays
 * here since it chooses no path.
 */
function LocalCliSection() {
  const [status, setStatus] = useState<CliStatus | null | "loading">("loading");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    void getCliStatus().then(setStatus);
  }, []);

  const onReset = useCallback(async () => {
    setBusy(true);
    const next = await resetCliPath();
    setBusy(false);
    if (next) setStatus(next); // null only when the bridge is missing (old shell)
  }, []);

  if (status === "loading") {
    return (
      <Section title="Local CLI">
        <SettingsGroup title="CLI status">
          <p className="text-ui text-muted-foreground">Checking…</p>
        </SettingsGroup>
      </Section>
    );
  }

  return (
    <Section
      title="Local CLI"
      description="Run a local server and connect this machine as a runner with the Omnigent CLI."
    >
      <SettingsGroup title="CLI status">
        {status === null ? (
          <p className="text-ui text-muted-foreground">CLI status is unavailable.</p>
        ) : (
          <SettingsItem entry={LOCAL_CLI_ENTRY} className="flex flex-col gap-4">
            <div className="flex items-center gap-2 text-ui">
              <span
                aria-hidden
                className={cn(
                  "size-2 rounded-full",
                  status.installed ? "bg-success" : "bg-muted-foreground/40",
                )}
              />
              <span>
                {status.installed
                  ? `Found${status.version ? ` · ${status.version}` : ""}`
                  : "Not found"}
              </span>
            </div>

            {status.path ? (
              <div className="flex flex-col gap-1">
                <span className="text-sm text-muted-foreground">
                  {status.source === "configured" ? "Path (custom)" : "Path (auto-detected)"}
                </span>
                <code className="block overflow-x-auto rounded-md border border-border bg-muted/40 px-3 py-2 text-sm">
                  {status.path}
                </code>
              </div>
            ) : (
              <div className="flex flex-col gap-2">
                <p className="text-sm text-muted-foreground">
                  Install the Omnigent CLI, then set its path from the connect screen:
                </p>
                {status.installCommand && (
                  <code className="block overflow-x-auto rounded-md border border-border bg-muted/40 px-3 py-2 text-sm">
                    {status.installCommand}
                  </code>
                )}
              </div>
            )}

            {status.customizationDisabled ? (
              <p className="text-sm text-muted-foreground">
                Managed by your organization. Host enrollment uses <code>isaac omni</code>.
              </p>
            ) : (
              <>
                <p className="text-sm text-muted-foreground">
                  Set a custom path from Server → Change Server… → settings gear. This keeps
                  connected servers from changing the app's CLI binary.
                </p>

                {status.source === "configured" && (
                  <div>
                    <Button
                      {...settingsControlProps(LOCAL_CLI_ENTRY, "reset")}
                      variant="ghost"
                      size="sm"
                      disabled={busy}
                      onClick={() => void onReset()}
                    >
                      Reset to auto-detected
                    </Button>
                  </div>
                )}
              </>
            )}
          </SettingsItem>
        )}
      </SettingsGroup>
    </Section>
  );
}

// Electron prefixes errors thrown by shell IPC handlers, and older shells pass
// electron-updater's whole HTTP error (response page and headers) through.
const IPC_ERROR_PREFIX = /^Error invoking remote method '[^']*': (?:Error: )?/;
const OLDER_SHELL_HTTP_STATUS = /^(?:HttpError: )?([45]\d\d)\b/;
const MAX_UPDATE_ERROR_LENGTH = 300;

function updateErrorText(message: string): string {
  const line = firstLine(message.replace(IPC_ERROR_PREFIX, ""));
  const httpStatus = OLDER_SHELL_HTTP_STATUS.exec(line);
  if (httpStatus) {
    const statusCode = Number(httpStatus[1]);
    const retryHint = statusCode === 429 || statusCode >= 500 ? " Try again later." : "";
    return `The update server returned HTTP ${statusCode}.${retryHint}`;
  }
  if (!line) return "No details were reported.";
  return line.length > MAX_UPDATE_ERROR_LENGTH
    ? `${line.slice(0, MAX_UPDATE_ERROR_LENGTH - 1)}…`
    : line;
}

function UpdatesSection() {
  const bridge = updateBridge();
  const [config, setConfig] = useState<UpdateConfig | null | "loading">("loading");
  const [saving, setSaving] = useState(false);
  const [checking, setChecking] = useState(false);
  const [lastCheckError, setLastCheckError] = useState<string | null>(null);

  useEffect(() => {
    if (!bridge) {
      setConfig(null);
      return undefined;
    }
    let alive = true;
    void bridge
      .getConfig()
      .then((nextConfig) => {
        if (alive) setConfig(nextConfig);
      })
      .catch((err) => {
        console.warn("[SettingsPage] update config read failed:", err);
        if (alive) setConfig(null);
      });
    const unsubscribe = bridge.onStatus((status) => {
      if (status.state === "error-security") {
        setLastCheckError(updateErrorText(status.lastError ?? "Security verification failed."));
      } else if (status.state === "idle" && status.lastError) {
        setLastCheckError(updateErrorText(status.lastError));
      } else if (
        status.state === "checking" ||
        status.state === "available" ||
        status.state === "none"
      ) {
        setLastCheckError(null);
      }
    });
    return () => {
      alive = false;
      unsubscribe();
    };
  }, [bridge]);

  const persistConfig = useCallback(
    async (patch: Partial<UpdateConfig>) => {
      if (!bridge) return;
      setSaving(true);
      try {
        const next = await bridge.setConfig(patch);
        setConfig(next);
      } finally {
        setSaving(false);
      }
    },
    [bridge],
  );

  const onCheck = useCallback(async () => {
    if (!bridge) return;
    setChecking(true);
    setLastCheckError(null);
    try {
      await bridge.check();
    } catch (err) {
      setLastCheckError(updateErrorText(err instanceof Error ? err.message : String(err)));
    } finally {
      setChecking(false);
    }
  }, [bridge]);

  if (config === "loading") {
    return (
      <Section title="Updates">
        <SettingsGroup title="Preferences">
          <p className="text-ui text-muted-foreground">Checking…</p>
        </SettingsGroup>
      </Section>
    );
  }

  return (
    <Section title="Updates" description="Manage desktop app updates on this device.">
      {config === null ? (
        <SettingsGroup title="Preferences">
          <p className="text-ui text-muted-foreground">Update settings are unavailable.</p>
        </SettingsGroup>
      ) : (
        <div className="flex max-w-2xl flex-col gap-6">
          <SettingsGroup title="Preferences" testId="settings-group-update-preferences">
            <SettingsItem entry={UPDATE_MODE_ENTRY}>
              <div className="flex flex-col gap-2">
                <label className="flex flex-col gap-2">
                  <span
                    id={settingsLabelId(UPDATE_MODE_ENTRY)}
                    className="text-ui font-normal md:font-medium"
                  >
                    {UPDATE_MODE_ENTRY.label}
                  </span>
                  <SettingsOwner entry={UPDATE_MODE_ENTRY}>
                    <SettingsSelect
                      value={config.mode}
                      onValueChange={(value) => void persistConfig({ mode: value as UpdateMode })}
                      disabled={saving}
                      componentId="settings.updates.mode"
                      valueHasNoPii
                      options={(Object.keys(UPDATE_MODE_LABELS) as UpdateMode[]).map((mode) => ({
                        value: mode,
                        label: UPDATE_MODE_LABELS[mode],
                      }))}
                      data-testid="update-mode-select"
                      className="w-full max-w-md"
                    />
                  </SettingsOwner>
                </label>
                <span
                  id={settingsDescriptionId(UPDATE_MODE_ENTRY)}
                  className="text-sm text-muted-foreground"
                >
                  {UPDATE_MODE_ENTRY.description}
                </span>
              </div>
            </SettingsItem>

            <div className="mt-4 border-t border-border pt-4">
              <SettingsItem
                entry={INSTALL_UPDATES_ON_QUIT_ENTRY}
                className="flex items-center justify-between gap-4"
              >
                <SettingsLabel
                  label={INSTALL_UPDATES_ON_QUIT_ENTRY.label}
                  labelId={settingsLabelId(INSTALL_UPDATES_ON_QUIT_ENTRY)}
                  descriptionId={settingsDescriptionId(INSTALL_UPDATES_ON_QUIT_ENTRY)}
                  description={INSTALL_UPDATES_ON_QUIT_ENTRY.description}
                />
                <Switch
                  {...settingsControlProps(INSTALL_UPDATES_ON_QUIT_ENTRY)}
                  checked={config.autoInstall}
                  onCheckedChange={(checked) => void persistConfig({ autoInstall: checked })}
                  disabled={saving}
                  componentId="settings.updates.auto_install"
                />
              </SettingsItem>
            </div>
          </SettingsGroup>

          <SettingsGroup title="Actions" testId="settings-group-update-actions">
            <SettingsItem
              entry={CHECK_FOR_UPDATES_ENTRY}
              className="flex flex-wrap items-center gap-3"
            >
              <Button
                {...settingsControlProps(CHECK_FOR_UPDATES_ENTRY, "check")}
                onClick={() => void onCheck()}
                loading={checking}
                componentId="settings.updates.check_now"
              >
                Check for updates now
              </Button>
              {saving && <span className="text-sm text-muted-foreground">Saving…</span>}
            </SettingsItem>
          </SettingsGroup>

          {lastCheckError && (
            <div className="flex items-start gap-2 rounded-lg border border-border bg-muted/50 px-3 py-2 text-ui">
              <AlertTriangleIcon className="mt-0.5 size-4 shrink-0 text-muted-foreground" />
              <div>
                <div className="font-medium">Last check failed</div>
                <div className="text-muted-foreground">{lastCheckError}</div>
              </div>
            </div>
          )}
        </div>
      )}
    </Section>
  );
}

function AccountSection() {
  const info = useServerInfo();
  const capabilitiesLoading = info === "loading" || isBootFallbackInfo(info);
  const accountsEnabled = info !== "loading" && info.accounts_enabled;
  // Identity for display. Sourced from the mode-agnostic `/v1/me` probe so it
  // works under OIDC too (the accounts-only `/auth/me` doesn't exist there).
  const [me, setMe] = useState<{ id: string; is_admin: boolean } | null | "unknown">("unknown");

  // Change-password dialog state (lifted verbatim from the old AccountMenu).
  // Only used in accounts mode — OIDC identities have no local password.
  const [pwOpen, setPwOpen] = useState(false);
  const [oldPw, setOldPw] = useState("");
  const [newPw, setNewPw] = useState("");
  const [confirmPw, setConfirmPw] = useState("");
  const [pwBusy, setPwBusy] = useState(false);
  const [pwError, setPwError] = useState<string | null>(null);
  const [pwDone, setPwDone] = useState(false);

  useEffect(() => {
    if (capabilitiesLoading) return;
    let active = true;
    const update = (userId: string | null) => {
      if (!active) return;
      setMe(userId === null ? null : { id: userId, is_admin: getCurrentIsAdmin() });
    };
    const unsubscribe = subscribeIdentity(() => update(getCurrentUserId()));
    void resolveIdentity().then(update);
    return () => {
      active = false;
      unsubscribe();
    };
  }, [capabilitiesLoading]);

  const onSignOut = useCallback(() => signOutOfBrowserSession(accountsEnabled), [accountsEnabled]);

  const resetPwForm = useCallback(() => {
    setOldPw("");
    setNewPw("");
    setConfirmPw("");
    setPwError(null);
    setPwDone(false);
    setPwBusy(false);
  }, []);

  const onSubmitPassword = useCallback(async () => {
    if (newPw !== confirmPw) {
      setPwError("New passwords don't match.");
      return;
    }
    setPwBusy(true);
    setPwError(null);
    const result = await changePassword({ old_password: oldPw, new_password: newPw });
    setPwBusy(false);
    if (result.ok) {
      setPwDone(true);
      setOldPw("");
      setNewPw("");
      setConfirmPw("");
    } else {
      setPwError(result.error);
    }
  }, [oldPw, newPw, confirmPw]);

  if (me === "unknown" || me === null) {
    return <Section title="Account">{null}</Section>;
  }

  return (
    <Section title="Account">
      <div className="flex flex-col gap-6">
        <div className="flex items-center gap-3">
          <span className="flex size-10 shrink-0 items-center justify-center rounded-md border border-border">
            <UserCogIcon className="size-5" />
          </span>
          <div className="min-w-0">
            <div className="truncate font-medium">
              {me.id}
              {me.is_admin && (
                <span className="ml-1 text-sm font-normal text-muted-foreground">(admin)</span>
              )}
            </div>
          </div>
        </div>

        {/* Members / Policies used to live here as links to standalone pages.
            They're now first-class settings sub-categories in the sidebar nav
            (Admin group), so entering them keeps the settings surface put
            instead of navigating away from /settings. */}

        <div className="flex flex-col gap-1">
          {/* Change password is accounts-only — an OIDC identity's password
              lives with the IdP, so there's nothing to change here. */}
          {accountsEnabled && (
            <SettingsItem entry={ACCOUNT_PASSWORD_ENTRY}>
              <Button
                {...settingsControlProps(ACCOUNT_PASSWORD_ENTRY, "change")}
                variant="ghost"
                className="w-full justify-start gap-2"
                onClick={() => {
                  resetPwForm();
                  setPwOpen(true);
                }}
                componentId="settings.account.change_password"
              >
                <KeyRoundIcon className="size-4" /> Change password
              </Button>
            </SettingsItem>
          )}
          <SettingsItem entry={ACCOUNT_SIGN_OUT_ENTRY}>
            <Button
              {...settingsControlProps(ACCOUNT_SIGN_OUT_ENTRY, "signOut")}
              variant="ghost"
              className="w-full justify-start gap-2"
              onClick={() => void onSignOut()}
              componentId="settings.account.sign_out"
            >
              <LogOutIcon className="size-4" /> Sign out
            </Button>
          </SettingsItem>
        </div>
      </div>

      <Dialog
        open={pwOpen}
        onOpenChange={(open) => {
          setPwOpen(open);
          if (!open) resetPwForm();
        }}
      >
        <DialogContent {...settingsOverlayProps(ACCOUNT_PASSWORD_ENTRY, "change")}>
          <DialogHeader>
            <DialogTitle>Change password</DialogTitle>
            <DialogDescription>
              {pwDone
                ? "Your password has been changed."
                : "Enter your current password and choose a new one."}
            </DialogDescription>
          </DialogHeader>

          {!pwDone && (
            <form
              className="space-y-3"
              onSubmit={(e) => {
                e.preventDefault();
                void onSubmitPassword();
              }}
            >
              <Input
                {...settingsControlProps(ACCOUNT_PASSWORD_ENTRY, "currentPassword")}
                type="password"
                autoComplete="current-password"
                placeholder="Current password"
                value={oldPw}
                onChange={(e) => setOldPw(e.target.value)}
                disabled={pwBusy}
                required
              />
              <Input
                {...settingsControlProps(ACCOUNT_PASSWORD_ENTRY, "newPassword")}
                type="password"
                autoComplete="new-password"
                placeholder="New password"
                value={newPw}
                onChange={(e) => setNewPw(e.target.value)}
                disabled={pwBusy}
                required
              />
              <Input
                {...settingsControlProps(ACCOUNT_PASSWORD_ENTRY, "confirmPassword")}
                type="password"
                autoComplete="new-password"
                placeholder="Confirm new password"
                value={confirmPw}
                onChange={(e) => setConfirmPw(e.target.value)}
                disabled={pwBusy}
                required
              />
              {pwError !== null && (
                <div
                  role="alert"
                  className="rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-ui text-destructive"
                >
                  {pwError}
                </div>
              )}
              <DialogFooter>
                <Button
                  {...settingsControlProps(
                    ACCOUNT_PASSWORD_ENTRY,
                    "submit",
                    pwBusy ? { alternative: "busy" } : undefined,
                  )}
                  type="submit"
                  disabled={
                    pwBusy || oldPw.length === 0 || newPw.length === 0 || confirmPw.length === 0
                  }
                  componentId="settings.account.update_password"
                >
                  {pwBusy ? "Changing…" : "Change password"}
                </Button>
              </DialogFooter>
            </form>
          )}

          {pwDone && (
            <DialogFooter>
              <Button
                {...settingsControlProps(ACCOUNT_PASSWORD_ENTRY, "done")}
                onClick={() => setPwOpen(false)}
              >
                Done
              </Button>
            </DialogFooter>
          )}
        </DialogContent>
      </Dialog>
    </Section>
  );
}

// Discriminated Select values so the "no filter" sentinel can never collide
// with a real project name: the reset option is a fixed token that no project
// value can equal, and every project is namespaced under a prefix so its name
// carries through verbatim. A project literally named "all" (or "__all__")
// therefore still filters correctly instead of clearing the filter.
const ALL_PROJECTS_VALUE = "all";
const PROJECT_VALUE_PREFIX = "project:";

function projectToSelectValue(project: string | undefined): string {
  return project === undefined ? ALL_PROJECTS_VALUE : PROJECT_VALUE_PREFIX + project;
}

function selectValueToProject(value: string): string | undefined {
  if (value === ALL_PROJECTS_VALUE) return undefined;
  return value.slice(PROJECT_VALUE_PREFIX.length);
}

function dateGroupLabel(timestampSec: number, now: Date = new Date()): string {
  const date = new Date(timestampSec * 1000);
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate());

  const yesterday = new Date(startOfToday);
  yesterday.setDate(yesterday.getDate() - 1);

  const sevenDaysAgo = new Date(startOfToday);
  sevenDaysAgo.setDate(sevenDaysAgo.getDate() - 7);

  const thirtyDaysAgo = new Date(startOfToday);
  thirtyDaysAgo.setDate(thirtyDaysAgo.getDate() - 30);

  if (date >= startOfToday) return "Today";
  if (date >= yesterday) return "Yesterday";
  if (date >= sevenDaysAgo) return "Previous 7 days";
  if (date >= thirtyDaysAgo) return "Previous 30 days";
  return date.toLocaleDateString(undefined, { month: "long", year: "numeric" });
}

function retentionDaysToSelectValue(days: number | null): string {
  if (days === null) return "never";
  return String(days);
}

function selectValueToRetentionDays(value: string): number | null {
  if (value === "never") return null;
  const parsed = parseInt(value, 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
}

function ImportSection() {
  return (
    <Section
      title="Import sessions"
      description="Import existing agent sessions from your machine into Omnigent. Sessions that have already been imported will be skipped."
    >
      <div className="flex flex-col gap-3">
        <h2 className="text-ui font-medium">Import from a machine</h2>
        <div className="rounded-xl border border-border bg-card p-4">
          <ImportSessionsPanel />
        </div>
      </div>
    </Section>
  );
}

/** Wait after the last keystroke before searching archived sessions. */
const ARCHIVED_SEARCH_DEBOUNCE_MS = 300;

/** The Archived list's empty state for the active search and project filter. */
function archivedEmptyMessage(searchQuery: string, project: string | undefined): string {
  if (searchQuery) {
    return project
      ? `No archived sessions in this project match “${searchQuery}”.`
      : `No archived sessions match “${searchQuery}”.`;
  }
  return project ? "No archived sessions in this project." : "No archived sessions.";
}

/** The Archived list's message when the loaded page holds no archived rows but more pages exist. */
function archivedPageEmptyMessage(searchQuery: string, project: string | undefined): string {
  if (searchQuery) return "No matching archived sessions on this page.";
  return project
    ? "No archived sessions in this project on this page."
    : "No archived sessions on this page.";
}

/** What went wrong loading the Archived list, given what it still shows. */
function archivedLoadErrorMessage(
  searchQuery: string,
  hasRows: boolean,
  loadingMore: boolean,
): string {
  if (loadingMore) return "Couldn't load more archived sessions.";
  if (hasRows) {
    return searchQuery ? "Couldn't refresh this search." : "Couldn't refresh archived sessions.";
  }
  return searchQuery ? "Couldn't search archived sessions." : "Couldn't load archived sessions.";
}

/** `checkpoint()` returns a check that holds while the user stays put and this stays mounted. */
function useLocationCheckpoint(): () => () => boolean {
  const { key } = useLocation();
  const currentKey = useRef<string | null>(key);
  useEffect(() => {
    currentKey.current = key;
    return () => {
      currentKey.current = null;
    };
  }, [key]);
  return useCallback(() => {
    const keyAtCheckpoint = currentKey.current;
    return () => keyAtCheckpoint !== null && currentKey.current === keyAtCheckpoint;
  }, []);
}

function ArchivedSection() {
  // `undefined` = all projects; a name scopes the list to that project.
  const [project, setProject] = useState<string | undefined>(undefined);
  // Matches titles and message text server-side, as the sidebar and ⌘K search do.
  const [searchInput, setSearchInput] = useState("");
  const searchQuery = useDebouncedValue(searchInput.trim(), ARCHIVED_SEARCH_DEBOUNCE_MS);
  const locationCheckpoint = useLocationCheckpoint();
  const [retentionDays, setRetentionDays] = useState<number | null>(() => readRetentionDays());
  const [deleteExpiredOpen, setDeleteExpiredOpen] = useState(false);
  const bulkDelete = useBulkDeleteConversations();
  const viewerId = useViewerId();

  // Picker options: every project that has an archived session. Sourced from a
  // dedicated hook that pages through ALL archived sessions server-side —
  // `useProjects()` omits all-archived projects, and deriving options from only
  // the visible list's loaded first page would hide archived-only projects
  // whose sessions sit on later pages.
  const namesQuery = useArchivedProjectNames();
  const projectNames = useMemo(() => namesQuery.data ?? [], [namesQuery.data]);

  // A picked project can vanish from the option set for good (its last
  // archived session deleted or restored, possibly by another client). Once
  // the scan settles without it, fall back to "All projects" rather than
  // pinning a defunct filter with a project-scoped empty state.
  useEffect(() => {
    if (
      project !== undefined &&
      namesQuery.isSuccess &&
      !namesQuery.isFetching &&
      !projectNames.includes(project)
    ) {
      setProject(undefined);
    }
  }, [project, projectNames, namesQuery.isSuccess, namesQuery.isFetching]);

  // Named projects need the owner-scoped "all" query, including archived rows.
  // The unfiltered view can request only archives across all accessible sessions.
  // Keep includeArchived for older servers that ignore visibility.
  const listQuery = useConversations(
    searchQuery,
    true,
    undefined,
    project,
    project === undefined ? "archived" : undefined,
  );
  const archived = useMemo(
    () => (listQuery.data?.pages ?? []).flatMap((p) => p.data).filter((c) => c.archived === true),
    [listQuery.data],
  );

  const cutoff = useMemo(() => {
    if (retentionDays === null) return null;
    return Math.floor(Date.now() / 1000) - retentionDays * 86400;
  }, [retentionDays]);

  const expiredSessions = useMemo(() => {
    if (cutoff === null) return [];
    return archived.filter((c) => archivedAtSeconds(c) < cutoff);
  }, [archived, cutoff]);

  // Filter expired sessions to only owned ones (same pattern as ArchivedBulkActionBar)
  const ownedExpiredSessions = useMemo(() => {
    return expiredSessions.filter((c) => {
      const owner = c.owner;
      return owner === null || owner === viewerId;
    });
  }, [expiredSessions, viewerId]);

  const groupedArchived = useMemo(() => {
    const now = new Date();
    const groups: { label: string; conversations: typeof archived }[] = [];
    let currentLabel = "";
    for (const conv of archived) {
      const label = dateGroupLabel(conv.updated_at, now);
      if (label !== currentLabel) {
        currentLabel = label;
        groups.push({ label, conversations: [] });
      }
      groups[groups.length - 1].conversations.push(conv);
    }
    return groups;
  }, [archived]);

  // Keep a picked project listed even if it drops out of the option set (its
  // last archived session was just unarchived) so the trigger never shows a
  // blank, orphaned value while the refetch settles.
  const items =
    project && !projectNames.includes(project) ? [project, ...projectNames] : projectNames;

  // ── Bulk selection ──
  const [selectionMode, setSelectionMode] = useState(false);
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());

  const toggleSelected = useCallback((id: string) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }, []);

  const selectAll = useCallback(() => {
    setSelectedIds(new Set(archived.map((c) => c.id)));
  }, [archived]);

  const deselectAll = useCallback(() => {
    setSelectedIds(new Set());
  }, []);

  const exitSelectionMode = useCallback(() => {
    setSelectionMode(false);
    setSelectedIds(new Set());
  }, []);

  // Prune stale selections when archived list changes (rows deleted/unarchived).
  useEffect(() => {
    setSelectedIds((prev) => {
      const ids = new Set(archived.map((c) => c.id));
      const next = new Set([...prev].filter((id) => ids.has(id)));
      return next.size === prev.size ? prev : next;
    });
  }, [archived]);

  // A failed search must not read as "no matches", nor stale rows as current ones.
  const loadError = listQuery.isError && (
    <div className="mb-3 flex items-center gap-3">
      <p className="text-ui text-muted-foreground">
        {archivedLoadErrorMessage(searchQuery, archived.length > 0, listQuery.isFetchNextPageError)}
      </p>
      <Button
        {...settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "retry")}
        type="button"
        variant="outline"
        size="sm"
        data-testid="archived-retry"
        onClick={() =>
          void (listQuery.isFetchNextPageError ? listQuery.fetchNextPage() : listQuery.refetch())
        }
      >
        Retry
      </Button>
    </div>
  );

  /** What shows in place of the list, if anything; an error wins over "no matches". */
  function archivedListStatus(): ReactNode {
    if (listQuery.isLoading) {
      return (
        <p className="text-ui text-muted-foreground">{searchQuery ? "Searching…" : "Loading…"}</p>
      );
    }
    if (listQuery.isError && archived.length === 0) return loadError;
    // Definitive empty only when there are no archived rows and no further pages to fetch.
    if (archived.length === 0 && !listQuery.hasNextPage) {
      return (
        <p className="text-ui text-muted-foreground">
          {archivedEmptyMessage(searchQuery, project)}
        </p>
      );
    }
    return null;
  }
  const listStatus = archivedListStatus();

  return (
    <SettingsItem entry={ARCHIVED_SESSIONS_ENTRY}>
      <Section
        title={ARCHIVED_SESSIONS_ENTRY.label}
        description={ARCHIVED_SESSIONS_ENTRY.description}
      >
        <div className="mb-3 flex h-8 max-w-md items-center gap-2 rounded-lg border border-border px-2.5">
          <SearchIcon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
          <input
            {...settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "search")}
            type="search"
            data-testid="archived-search"
            placeholder="Search archived sessions…"
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
            className="min-w-0 flex-1 bg-transparent text-ui outline-none placeholder:text-muted-foreground/50"
          />
        </div>
        <div className="mb-4 flex flex-wrap items-center gap-x-6 gap-y-2">
          <div className="flex items-center gap-2">
            <label htmlFor="archived-retention" className="text-ui text-muted-foreground">
              Mark as expired after
            </label>
            <SettingsOwner entry={ARCHIVED_SESSIONS_ENTRY} part="retention">
              <SettingsSelect
                value={retentionDaysToSelectValue(retentionDays)}
                onValueChange={(value) => {
                  const days = selectValueToRetentionDays(value);
                  setRetentionDays(days);
                  writeRetentionDays(days);
                }}
                options={ARCHIVED_RETENTION_OPTIONS}
                id="archived-retention"
                data-testid="archived-retention"
                className="w-40"
              />
            </SettingsOwner>
          </div>
          {items.length > 0 && (
            <div className="flex items-center gap-2">
              <label htmlFor="archived-project-filter" className="text-ui text-muted-foreground">
                Project
              </label>
              <SettingsOwner entry={ARCHIVED_SESSIONS_ENTRY} part="projectFilter">
                <SettingsSelect
                  value={projectToSelectValue(project)}
                  onValueChange={(value) => setProject(selectValueToProject(value))}
                  options={[
                    { value: ALL_PROJECTS_VALUE, label: "All projects" },
                    ...items.map((name) => ({
                      value: projectToSelectValue(name),
                      label: name,
                      testId: `archived-project-option-${name}`,
                      runtimeChoice: true,
                    })),
                  ]}
                  id="archived-project-filter"
                  data-testid="archived-project-filter"
                  className="w-56"
                />
              </SettingsOwner>
            </div>
          )}
          {!selectionMode && archived.length > 0 && (
            <Button
              {...settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "select")}
              type="button"
              variant="outline"
              size="sm"
              data-testid="archived-toggle-selection"
              onClick={() => setSelectionMode(true)}
            >
              Select
            </Button>
          )}
        </div>

        {selectionMode && (
          <ArchivedBulkActionBar
            selectedIds={selectedIds}
            allArchived={archived}
            onSelectAll={selectAll}
            onDeselectAll={deselectAll}
            onExit={exitSelectionMode}
          />
        )}

        {ownedExpiredSessions.length > 0 && (
          <div className="mb-4 flex items-center gap-3 rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2">
            <ClockIcon className="size-4 shrink-0 text-destructive" />
            <span className="text-ui flex-1">
              {ownedExpiredSessions.length === 1
                ? "1 expired session"
                : `${ownedExpiredSessions.length} expired sessions`}{" "}
              {listQuery.hasNextPage ? "on loaded pages " : ""}past the {retentionDays}-day
              retention period.
            </span>
            <Button
              {...settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "deleteExpired")}
              type="button"
              variant="destructive"
              size="sm"
              data-testid="delete-expired"
              disabled={bulkDelete.isPending}
              onClick={() => setDeleteExpiredOpen(true)}
            >
              Delete expired
            </Button>
            <Dialog open={deleteExpiredOpen} onOpenChange={setDeleteExpiredOpen}>
              <DialogContent {...settingsOverlayProps(ARCHIVED_SESSIONS_ENTRY, "deleteExpired")}>
                <DialogHeader>
                  <DialogTitle>Delete expired sessions?</DialogTitle>
                  <DialogDescription>
                    {ownedExpiredSessions.length === 1
                      ? "1 owned archived session"
                      : `${ownedExpiredSessions.length} owned archived sessions`}{" "}
                    older than {retentionDays} days{" "}
                    {listQuery.hasNextPage ? "on loaded pages " : ""}
                    will be permanently deleted. This cannot be undone.
                    {listQuery.hasNextPage && (
                      <span className="mt-2 block text-sm">
                        Note: More archived sessions may exist on unfetched pages. Click "Load more"
                        to see all expired sessions before deleting.
                      </span>
                    )}
                  </DialogDescription>
                </DialogHeader>
                <DialogFooter>
                  <Button
                    data-settings-dialog-action="Cancel"
                    variant="ghost"
                    onClick={() => setDeleteExpiredOpen(false)}
                    disabled={bulkDelete.isPending}
                  >
                    Cancel
                  </Button>
                  <Button
                    {...settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "expiredConfirm", {
                      runtime: String(ownedExpiredSessions.length),
                      variant: ownedExpiredSessions.length === 1 ? "one" : undefined,
                    })}
                    variant="destructive"
                    disabled={bulkDelete.isPending}
                    onClick={() => {
                      bulkDelete.mutate({ ids: ownedExpiredSessions.map((c) => c.id) });
                      setDeleteExpiredOpen(false);
                    }}
                  >
                    Delete{" "}
                    {ownedExpiredSessions.length === 1
                      ? "1 session"
                      : `${ownedExpiredSessions.length} sessions`}
                  </Button>
                </DialogFooter>
              </DialogContent>
            </Dialog>
          </div>
        )}

        {listStatus ?? (
          <>
            {loadError}
            {archived.length > 0 && (
              <div className="flex flex-col gap-4">
                {groupedArchived.map((group) => (
                  <div key={group.label}>
                    <h3 className="mb-1 px-3 text-sm font-medium text-muted-foreground">
                      {group.label}
                    </h3>
                    <SettingsDataRegion entry={ARCHIVED_SESSIONS_ENTRY} region="sessions">
                      <ul className="flex flex-col gap-0.5">
                        {group.conversations.map((conv) => (
                          <ArchivedRow
                            key={conv.id}
                            conversation={conv}
                            cutoff={cutoff}
                            selectionMode={selectionMode}
                            isSelected={selectedIds.has(conv.id)}
                            onToggleSelected={toggleSelected}
                            locationCheckpoint={locationCheckpoint}
                          />
                        ))}
                      </ul>
                    </SettingsDataRegion>
                  </div>
                ))}
              </div>
            )}
            {archived.length === 0 && (
              // The list fetches a mixed page (active + archived rows) and filters
              // to archived client-side; archived sessions are older and can sort
              // onto later pages, so a page with none isn't the end. Offer to page
              // forward instead of dead-ending on the definitive empty state.
              <p className="text-ui text-muted-foreground">
                {archivedPageEmptyMessage(searchQuery, project)}
              </p>
            )}
            {/* Keep the pager visible whenever more pages exist, independent of the
              current page's archived count — otherwise a first page of only
              active rows would hide the archived rows on later pages. */}
            {listQuery.hasNextPage && (
              <div className="mt-3">
                <Button
                  {...settingsControlProps(
                    ARCHIVED_SESSIONS_ENTRY,
                    "loadMore",
                    listQuery.isFetchingNextPage ? { alternative: "loading" } : undefined,
                  )}
                  type="button"
                  variant="ghost"
                  size="sm"
                  data-testid="archived-load-more"
                  disabled={listQuery.isFetchingNextPage}
                  onClick={() => void listQuery.fetchNextPage()}
                >
                  {listQuery.isFetchingNextPage ? "Loading…" : "Load more"}
                </Button>
              </div>
            )}
          </>
        )}
      </Section>
    </SettingsItem>
  );
}

/**
 * Bulk action bar for the archived-sessions settings section. Modeled on the
 * sidebar's BulkActionBar but scoped to archived rows — offers Delete and
 * Unarchive, plus Select all / Deselect all / exit controls.
 */
function ArchivedBulkActionBar({
  selectedIds,
  allArchived,
  onSelectAll,
  onDeselectAll,
  onExit,
}: {
  selectedIds: Set<string>;
  allArchived: Conversation[];
  onSelectAll: () => void;
  onDeselectAll: () => void;
  onExit: () => void;
}) {
  const bulkArchive = useBulkArchiveConversations();
  const bulkDelete = useBulkDeleteConversations();
  const viewerId = useViewerId();

  const ownedSelected = useMemo(() => {
    return allArchived.filter((c) => {
      if (!selectedIds.has(c.id)) return false;
      const owner = c.owner ?? null;
      return owner === null || owner === viewerId;
    });
  }, [allArchived, selectedIds, viewerId]);

  const count = selectedIds.size;
  const allSelected = count > 0 && count === allArchived.length;
  const isBusy = bulkArchive.isPending || bulkDelete.isPending;
  const [confirmDeleteOpen, setConfirmDeleteOpen] = useState(false);
  // How many owned sessions an action applies to; with none, its name is the plain verb.
  const ownedCount = ownedSelected.length > 0 ? String(ownedSelected.length) : "";

  function handleUnarchive() {
    if (ownedSelected.length === 0) return;
    bulkArchive.mutate(
      { ids: ownedSelected.map((c) => c.id), archived: false },
      { onSuccess: onDeselectAll },
    );
  }

  function handleDelete() {
    const ids = ownedSelected.map((c) => c.id);
    if (ids.length === 0) return;
    setConfirmDeleteOpen(false);
    bulkDelete.mutate({ ids }, { onSuccess: onDeselectAll });
  }

  return (
    <>
      <div className="relative mb-4 flex flex-col gap-1.5 rounded-md border bg-muted/50 p-2">
        <div className="relative flex min-h-8 items-center gap-1.5 pr-9">
          <span className="shrink-0 whitespace-nowrap text-sm text-muted-foreground">
            {count === 0 ? "None selected" : `${count} selected`}
          </span>
          <Button
            {...settingsControlProps(
              ARCHIVED_SESSIONS_ENTRY,
              "selectAll",
              allSelected ? { alternative: "deselect" } : undefined,
            )}
            type="button"
            variant="ghost"
            size="sm"
            className="h-6 px-1.5 text-sm"
            onClick={allSelected ? onDeselectAll : onSelectAll}
          >
            {allSelected ? "Deselect all" : "Select all"}
          </Button>
          <Button
            {...settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "exitSelection")}
            type="button"
            variant="secondary"
            size="icon-sm"
            className="-translate-y-1/2 absolute top-1/2 right-1 shrink-0 rounded-full"
            data-testid="archived-exit-selection"
            onClick={onExit}
          >
            <XIcon className="size-3.5" />
          </Button>
        </div>

        <div className="flex items-center gap-1.5">
          <Button
            {...settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "bulkUnarchive", {
              runtime: ownedCount,
            })}
            type="button"
            variant="outline"
            size="sm"
            className="h-7 gap-1.5 text-xs"
            disabled={isBusy || ownedSelected.length === 0}
            onClick={handleUnarchive}
            data-testid="archived-bulk-unarchive"
          >
            {bulkArchive.isPending ? (
              <Loader2Icon className="size-3 animate-spin" />
            ) : (
              <ArchiveRestoreIcon className="size-3" />
            )}
            Unarchive {ownedSelected.length > 0 ? ownedSelected.length : ""}
          </Button>
          <Button
            {...settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "bulkDelete", {
              runtime: ownedCount,
            })}
            type="button"
            variant="outline"
            size="sm"
            className={cn("h-7 gap-1.5 text-xs", ownedSelected.length > 0 && "text-destructive")}
            disabled={isBusy || ownedSelected.length === 0}
            onClick={() => setConfirmDeleteOpen(true)}
            data-testid="archived-bulk-delete"
          >
            {bulkDelete.isPending ? (
              <Loader2Icon className="size-3 animate-spin" />
            ) : (
              <Trash2Icon className="size-3" />
            )}
            Delete {ownedSelected.length > 0 ? ownedSelected.length : ""}
          </Button>
        </div>

        {(bulkArchive.isError || bulkDelete.isError) && (
          <p className="text-xs text-destructive" role="alert">
            Some actions failed. Retry or dismiss.
          </p>
        )}
      </div>

      <Dialog open={confirmDeleteOpen} onOpenChange={setConfirmDeleteOpen}>
        <DialogContent {...settingsOverlayProps(ARCHIVED_SESSIONS_ENTRY, "bulkDelete")}>
          <DialogHeader>
            <DialogTitle>Delete {ownedSelected.length} session(s)?</DialogTitle>
            <DialogDescription>
              This will permanently delete the selected sessions and all their history. This cannot
              be undone.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              data-settings-dialog-action="Cancel"
              type="button"
              variant="ghost"
              onClick={() => setConfirmDeleteOpen(false)}
              disabled={bulkDelete.isPending}
            >
              Cancel
            </Button>
            <Button
              {...settingsControlProps(ARCHIVED_SESSIONS_ENTRY, "bulkConfirm", {
                runtime: String(ownedSelected.length),
              })}
              type="button"
              variant="destructive"
              onClick={handleDelete}
              disabled={bulkDelete.isPending}
            >
              Delete {ownedSelected.length} session(s)
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}

/**
 * One archived-session row. Not clickable (archived sessions aren't a
 * navigation target here); the title + timestamp read as a record, and the
 * Delete / Unarchive controls reveal on hover (always visible on touch).
 * In selection mode, clicking the row toggles its checkbox.
 * Unarchive navigates to the restored session once the PATCH lands.
 */
function ArchivedRow({
  conversation,
  cutoff,
  selectionMode,
  isSelected,
  onToggleSelected,
  locationCheckpoint,
}: {
  conversation: Conversation;
  cutoff: number | null;
  selectionMode: boolean;
  isSelected: boolean;
  onToggleSelected: (id: string) => void;
  /** From the Archived list, which stays mounted after this row leaves it. */
  locationCheckpoint: () => () => boolean;
}) {
  const isExpired = cutoff !== null && archivedAtSeconds(conversation) < cutoff;
  const navigate = useNavigate();
  const archive = useArchiveConversation();
  const del = useStopAndDeleteConversation();
  const [deleteOpen, setDeleteOpen] = useState(false);
  const label = conversationDisplayLabel(conversation);
  const busy = archive.isPending || del.isPending;

  return (
    <li
      data-testid="archived-row"
      className={cn(
        "group relative flex items-center gap-2 rounded-md px-3 py-2 hover:bg-muted",
        selectionMode && "cursor-pointer",
        isSelected && "bg-muted",
      )}
      onClick={selectionMode ? () => onToggleSelected(conversation.id) : undefined}
    >
      {selectionMode && (
        <span className="flex shrink-0 items-center">
          {isSelected ? (
            <SquareCheckIcon className="size-4 text-primary" />
          ) : (
            <SquareIcon className="size-4 text-muted-foreground" />
          )}
        </span>
      )}
      <div className="min-w-0 flex-1">
        <div className="truncate text-ui font-medium" title={label}>
          {label}
        </div>
        <div className="flex items-center gap-1.5 text-sm text-muted-foreground">
          <span>{absoluteTime(conversation.updated_at * 1000)}</span>
          {isExpired && (
            <span className="rounded bg-destructive/10 px-1.5 py-0.5 text-xs font-medium text-destructive">
              Expired
            </span>
          )}
        </div>
      </div>
      {/* Actions reveal on hover (desktop) / always shown on touch.
          Hidden in selection mode — bulk bar owns the actions. */}
      {!selectionMode && (
        <div className="flex shrink-0 items-center gap-1 transition-opacity md:opacity-0 md:group-hover:opacity-100 md:group-focus-within:opacity-100">
          <Button
            data-settings-row-action="delete"
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label="Delete session"
            data-testid="delete-archived"
            disabled={busy}
            onClick={() => setDeleteOpen(true)}
          >
            <Trash2Icon className="size-4 text-destructive" />
          </Button>
          <Button
            data-settings-row-action="unarchive"
            type="button"
            variant="ghost"
            size="sm"
            // No background in light mode (ghost). Dark mode needs a fill so the
            // button reads against the dark row — borrow the secondary tokens
            // there only, without touching the text color.
            className="gap-1.5 dark:bg-secondary dark:hover:bg-secondary/80"
            data-testid="unarchive-conversation"
            disabled={busy}
            onClick={() => {
              // The row leaves the list before the request settles, so react-query would skip
              // mutate's callbacks. Open the session only if the user is still on Archived.
              const stillOnArchived = locationCheckpoint();
              void archive.mutateAsync({ id: conversation.id, archived: false }).then(
                () => {
                  if (stillOnArchived()) navigate(`/c/${conversation.id}`);
                },
                // useArchiveConversation already reports the failure.
                () => undefined,
              );
            }}
          >
            <ArchiveRestoreIcon className="size-3.5" />
            Unarchive
          </Button>
        </div>
      )}

      <Dialog open={deleteOpen} onOpenChange={setDeleteOpen}>
        <DialogContent {...settingsRowOverlayProps(ARCHIVED_SESSIONS_ENTRY, "sessions", "delete")}>
          <DialogHeader>
            <DialogTitle>Delete session?</DialogTitle>
            <DialogDescription>
              <span className="font-medium break-all">{label}</span> and all of its history will be
              removed. This cannot be undone.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              data-settings-row-action="cancel"
              variant="ghost"
              onClick={() => setDeleteOpen(false)}
              disabled={del.isPending}
            >
              Cancel
            </Button>
            <Button
              data-settings-row-action="delete"
              variant="destructive"
              disabled={del.isPending}
              onClick={() => {
                del.mutate({ id: conversation.id });
                setDeleteOpen(false);
              }}
            >
              Delete
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </li>
  );
}
