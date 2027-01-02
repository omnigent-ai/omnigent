import {
  addNestedSessionDraft,
  updateNestedSessionDraft,
  removeNestedSessionDraft,
} from "@/lib/nestedSessionDrafts";
import { PROMPT_APPEND_PARAM, SPACE_START_PARAM } from "@/spaces/host/spacePages";
import { landingDrafts } from "./landingDrafts";
import { NewSessionFactory, NewSessionGreeting } from "./newSessionHome/NewSessionHome";
import {
  HomeProjectCloseButton,
  HomeProjectFolderMenu,
  HomeProjectName,
  HomeProjectNote,
  HomeProjectSendButton,
} from "./newSessionHome/HomeProjectControls";
import { homeProjectFallbackMode, homeProjectLeadIssue } from "./newSessionHome/homeProjectLead";
import {
  type HomeProjectIdea,
  type HomeProjectRequest,
  useHomeProject,
} from "./newSessionHome/useHomeProject";
import { useSiblingSessionDestinations } from "@/hooks/useSharing";
import { useLoadedConversations } from "@/hooks/useSidebarData";
import { useStableCallback } from "@/hooks/useStableCallback";
import { useComposerContext } from "@/hooks/useComposerContext";
import { useSlashCompletion } from "@/hooks/useSlashCompletion";
import { useMcpRegistrySelection } from "@/hooks/useMcpRegistry";
import { McpRegistryLaunchPicker } from "./McpRegistryLaunchPicker";
import {
  HarnessPicker,
  HarnessPickerEntry,
  HarnessPickerConfigPage,
  HarnessPickerSubContent,
} from "@/components/composer/HarnessPicker";
import {
  type ReactNode,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { useNavigate, useReplaceSearchParams, useSearchParams } from "@/lib/routing";
import { MAIN_CANVAS_ID } from "@/canvas/canvasLayout";
import { CANVAS_QUERY_PARAM, canvasLocation } from "@/canvas/canvasNavigation";
import { projectHomePath, projectLeadHomePath } from "@/projectHome/projectHomeNavigation";
import { identityPermissionModes } from "@/projectHome/FactoryIdentitySettings";
import { MobileHeaderControlPortal, SessionControlPortal } from "./MobileHeaderControlsSlot";
import { OmniGlassSurface } from "@/components/OmniGlassSurface";
import {
  ComposerWorkspaceBar,
  ComposerWorkspaceTrigger,
  ComposerHostTrigger,
  ComposerPermissionPicker,
  ComposerConfigTooltipRows,
  ComposerMenuTooltip,
} from "@/components/composer/ComposerControls";
import { ComposerAddMenu } from "@/components/composer/ComposerAddMenu";
import { ComposerFileInput } from "@/components/composer/ComposerFileInput";
import { WorkflowDialog } from "@/components/composer/WorkflowDialog";
import { type SavedWorkflow, useSavedWorkflows } from "@/hooks/useSavedWorkflows";
import {
  filterWorkflowSkills,
  offersWorkflow,
  savedWorkflowMessage,
  workflowMessage,
} from "@/lib/workflow";
import {
  COMPOSER_HARNESS_MENU_SIZE,
  HarnessMenuNavigationLabel,
  PickerSectionHeader,
} from "@/components/composer/HarnessMenuRow";
import {
  ComposerConfigSections,
  type ComposerConfigSection,
} from "@/components/composer/ComposerConfigSections";
import { useComposerConfigCycleHotkeys } from "@/hooks/useComposerConfigCycleHotkeys";
import { buildFusionSections } from "@/components/composer/fusionSections";
import {
  compactModelTriggerLabel,
  nativeModelTooltip,
  normalizeEffortLabel,
} from "@/lib/composerModelLabel";
import { applyCodexApprovalSelection } from "@/lib/codexApprovalOptions";
import {
  ChatComposer,
  COMPOSER_COLUMN_WIDTH,
  COMPOSER_WORKSPACE_COLLAPSED_LABEL_CLASS,
  ComposerFeedbackRow,
  ComposerSendButton,
} from "@/components/composer/ChatComposer";
import { useRequestedComposerEngine } from "@/components/composer/engine/composerEnginePolicy";
import {
  isComposerTextarea,
  type ComposerTextTarget,
} from "@/components/composer/engine/composerInput";
import {
  SHELL_MENTION_REFUSAL,
  useComposerHighlight,
} from "@/components/composer/composerHighlight";
import {
  SandboxProfilePicker,
  useSandboxProfileCatalog,
  type SandboxProfileSelection,
} from "@/components/SandboxProfilePicker";
import { SANDBOX_PROFILES_QUERY_KEY } from "@/lib/sandboxProfilesApi";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  MonitorCloudIcon,
  CircleHelpIcon,
  ChevronDownIcon,
  ChevronLeftIcon,
  ChevronRightIcon,
  GitBranchIcon,
  FileTextIcon,
  FolderGit2Icon,
  FolderIcon,
  FolderOpenIcon,
  PlusIcon,
  ShuffleIcon,
  WandSparklesIcon,
  TriangleAlertIcon,
  XIcon,
} from "lucide-react";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { iconForAgent } from "@/components/agentIcon";
import claudeCodeLogo from "@/assets/claude-code-logo.svg";
import genieCodeLogo from "@/assets/genie-code-logo.svg";
import { showToast } from "@/components/ui/toast";
import {
  CLAUDE_NATIVE_EFFORTS,
  PI_NATIVE_EFFORTS,
  EFFORT_SELECT_NONE,
  EFFORT_UNAVAILABLE_PLACEHOLDER,
  MODEL_SELECT_DEFAULT,
  MODEL_SELECT_SMART,
  defaultModelLabel,
  nativeEffortOptions,
  nativeModelLabel,
} from "@/components/HarnessConfigControls";
import { ProjectLandingIcon } from "@/components/ProjectIconPicker";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuCheckboxItem,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuSub,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { MenuItem } from "@/components/ui/menu-item";
import { Tabs, TabsList, TabsTrigger, TabsContent } from "@/components/ui/tabs";
import { authenticatedFetch, getCurrentUserId, resolveIdentity } from "@/lib/identity";
import { backgroundSessionTitlesRequestHeaders } from "@/lib/backgroundSessionTitlesPreferences";
import { timezoneRequestHeaders } from "@/lib/timezones";
import { composerContextToLabels } from "@/lib/composerContextAdapters";
import { managedSandboxHostId } from "@/lib/managedSandboxHost";
import { randomUUID } from "@/lib/randomUUID";
import { sessionRoutingHostId, setSessionHost } from "@/lib/sessionHost";
import { readSubmitWithModEnter } from "@/lib/composerSendShortcutPreferences";
import { ComposerAttachments } from "@/components/ComposerAttachments";
import { recordOptimisticTitle } from "@/lib/optimisticTitles";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  MAX_SANDBOX_REPOS,
  SANDBOX_WORKSPACE_LENGTH_MESSAGE,
  composeSandboxWorkspaces,
  deriveRepoName,
  isValidSandboxBranch,
  isValidSandboxRepoUrl,
  isValidSandboxWorkspaceLength,
} from "@/lib/sandboxRepositories";

export {
  SANDBOX_REPO_LABEL_KEY,
  composeSandboxWorkspace,
  composeSandboxWorkspaces,
  deriveRepoName,
  isValidSandboxRepoUrl,
  splitSandboxWorkspace,
} from "@/lib/sandboxRepositories";
import { SandboxRepositoryPicker } from "./SandboxRepositoryPicker";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { HarnessFixDialog } from "@/pages/settings/HarnessFixDialog";
import { applyHarnessFixResult, harnessFixMode, harnessStatus } from "@/lib/harnessFix";
import { HarnessSetupDialog } from "@/shell/HarnessSetupDialog";
import {
  harnessReadinessOnHost,
  harnessUnavailableReasonOnHost,
  harnessUnconfiguredOnHost,
  harnessWarningBadgeText,
  isCodexHarness,
  isNativeCursorHarness,
  isNativeOpenCodeHarness,
  isSdkHarness,
  MIN_TMUX_VERSION,
  skillInvocationPrefix,
  supportsNativeShellInput,
} from "@/lib/harnessSetup";

// Re-exported for tests that import the readiness helpers from this module.
export { harnessUnavailableReasonOnHost, harnessUnconfiguredOnHost, harnessWarningBadgeText };
import {
  isFeatureEnabled,
  pickerCuration,
  sandboxOptionLabel,
  sandboxProviderOptions,
  sandboxProfilesEnabled,
} from "@/lib/capabilities";
import { isBootFallbackInfo } from "@/lib/bootCapabilities";
import { useBranding, useHeading, usePoweredBy } from "@/lib/branding";
import {
  isSlashCommandText,
  matchSlashCommandInvocation,
  skillDisplayNames,
  skillMenuDescription,
  SlashCommandMenu,
} from "@/components/SlashCommandMenu";
import {
  type PendingInitialPrompt,
  beginLocalConversation,
  hasPendingLocalMessage,
  hydrateLocalConversation,
  removeLocalConversation,
  setPendingInitialPrompt,
} from "@/store/chatStore";
import { markSessionCreated } from "@/store/interactionTelemetry";
import {
  beginSessionCreation,
  noteSessionCreatedHere,
  noteSessionCreationFailed,
  noteFirstInputAccepted,
} from "@/lib/sessionCreations";
import { useSpaceRailRequest } from "@/lib/spaceRailTabs";
import { appendPromptHistoryEntry } from "@/hooks/usePromptHistory";
import { DesktopWindowContext, useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { MODEL_PICKER_KEYS, useModelPickerHotkey } from "@/hooks/useModelPickerHotkey";
import { CliCommandBlock, renderTextWithInlineCode } from "./CliCommandBlock";
import { isHostAbsolutePath, isNavigablePath } from "./WorkspacePicker";
import { WorkspacePickerDialog } from "./WorkspacePickerDialog";
import { RecentWorkspaceList } from "./RecentWorkspaceList";
import {
  WORKTREE_RADIO_SELECTOR_INPUT_CLASS,
  WORKTREE_RADIO_SELECTOR_ROW_CLASS,
  WorktreeRadioRow,
  worktreeDisplayName,
} from "./WorktreeRadioRow";
import {
  initialPrefillState,
  prefillDone,
  projectPrefillStep,
  projectRepository,
  withProjectLaunchDefaults,
  type ProjectPrefillConfig,
  type ProjectPrefillState,
} from "./projectPrefill";
import {
  getCliServerUrl,
  getOmnigentConnectHostCommand,
  getOmnigentHostConfig,
  getOmnigentServerIdentity,
} from "@/lib/host";
import { quoteShellArgument } from "@/lib/shell";
import { readLastAgentId, writeLastAgentId } from "@/lib/agentPreferences";
import {
  onProjectLaunchDefaultsCleared,
  readProjectLaunchDefaults,
  writeProjectLaunchDefaults,
} from "@/lib/projectLaunchPreferences";
import {
  readLastHostChoice,
  writeLastHostChoice,
  readLastSandboxProvider,
  writeLastSandboxProvider,
  SANDBOX_HOST_CHOICE,
} from "@/lib/hostPreferences";
import {
  readLastHarness,
  resolveHarnessPreference,
  writeLastHarness,
} from "@/lib/harnessPreferences";
import { readHideUnconfiguredHarnesses } from "@/lib/harnessVisibilityPreferences";
import { useHiddenPickerAgents } from "@/hooks/useHiddenPickerAgents";
import { readDefaultBaseBranch } from "@/lib/baseBranchPreferences";
import { readAlwaysUseWorktree } from "@/lib/worktreeDefaultPreferences";
import {
  type LastSandboxRepo,
  readLastSandboxRepos,
  writeLastSandboxRepos,
} from "@/lib/repoPreferences";
import { readLastSandboxProfile, writeLastSandboxProfile } from "@/lib/sandboxProfilePreferences";
import {
  readHarnessOptions,
  readSmartRoutingApproval,
  writeHarnessOption,
  writeSmartRoutingApproval,
  type HarnessOptions,
} from "@/lib/modePreferences";
import {
  getNewChatPickerCacheKey,
  readNewChatPermissionCache,
  readNewChatPickerCache,
  readNewChatPickerOptionsCache,
  readNewChatWorkspaceCache,
  writeNewChatPermissionCache,
  writeNewChatPickerCache,
  writeNewChatPickerOptionsCache,
  writeNewChatWorkspaceCache,
  type NewChatPermissionPreview,
  type NewChatPickerPreview,
  type NewChatPickerOptions,
  type NewChatWorkspacePreview,
} from "@/lib/newChatPickerCache";
import {
  AUTO_HARNESS_DESCRIPTION,
  AUTO_HARNESS_ID,
  AUTO_NATIVE_HARNESS_ID,
  isAutoHarness,
  SMART_ROUTING_LABEL,
  useBrainHarnessLabels,
  useWorkspaceTrustPreAnsweredHarnesses,
  useFactoryRoleModes,
} from "@/lib/agentLabels";
import {
  SMART_ROUTING_ARMS,
  hostBacksHarnessWithGateway,
  smartRoutingDroppedMessage,
  smartRoutingSourceFor,
  smartRoutingUnavailableReason,
  type SmartRoutingUnavailableCause,
} from "@/lib/smartRoutingAvailability";
import {
  isAcpHarnessAgent,
  isBuiltInGenie,
  partitionAgentsByKind,
  partitionPickerEntries,
  selectableSessionAgents,
} from "@/lib/agentGrouping";
import { cn } from "@/lib/utils";
import { useOmnigentAnalytics } from "@/lib/analytics";
import { isCurrentServerLocal } from "@/lib/serverOrigin";
import {
  hostCatalogModelHarness,
  isNamedAgentOnNativeHarness,
  isNativeCodingAgent,
  nativeAgentHasCapability,
  nativeAgentHasModelSettings,
  nativeCodingAgentForAvailableAgent,
  nativeCodingAgentForHarness,
  nativeWrapperLabelsForAgent,
} from "@/lib/nativeCodingAgents";
import {
  workspaceTrustDisclosureCopy,
  workspaceTrustFolderKey,
  workspaceTrustPreAnswered,
} from "@/lib/workspaceTrustDisclosure";
import { WorkspaceTrustNotice } from "@/components/composer/WorkspaceTrustNotice";
import {
  CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE,
  CLAUDE_NATIVE_PERMISSION_MODES,
} from "@/lib/claudePermissionMode";
import {
  AGY_NATIVE_DEFAULT_SKIP_MODE,
  AGY_NATIVE_SKIP_MODES,
  AGY_NATIVE_SKIP_VALUE,
  APPROVAL_SKIPPING_PERMISSION_MODES,
  AUTO_PERMISSION_MODE,
  nativePermissionOptions,
  CODEX_NATIVE_APPROVAL_MODES,
  GENIE_DEFAULT_PERMISSION_MODE,
  GENIE_PERMISSION_MODES,
  genieCreatePermissionMode,
  CODEX_NATIVE_BYPASS_APPROVAL_OPTION,
  CODEX_NATIVE_BYPASS_APPROVAL_VALUE,
  CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
  CODEX_NATIVE_DEFAULT_APPROVAL_MODE,
  CURSOR_NATIVE_DEFAULT_EXEC_MODE,
  CURSOR_NATIVE_EXEC_MODES,
  DEVIN_NATIVE_DEFAULT_PERMISSION_MODE,
  DEVIN_NATIVE_PERMISSION_MODES,
  SMART_ROUTING_APPROVAL_OPTIONS,
  SMART_ROUTING_MANUAL,
  type SmartRoutingApproval,
} from "@/lib/nativeHarnessModes";
import { profileHarnessId } from "@/lib/harnessAliases";
import { CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY } from "@/lib/codexPlanMode";
import {
  fetchHostsNow,
  useHostFileMentions,
  useHostModelOptions,
  useHosts,
  withoutSandboxHosts,
  type Host,
} from "@/hooks/useHosts";
import {
  sandboxModelOptionsKey,
  useSandboxUnsupportedAgents,
} from "@/hooks/useSandboxModelOptions";
import {
  newSandboxModelOptions,
  noReachableModelsMessage,
  useNewSandboxModelCatalog,
} from "@/hooks/useNewSandboxModelCatalog";
import { markSandboxLaunch } from "@/hooks/useSandboxLaunchSelectionCheck";
import { useSkills } from "@/hooks/useSkills";
import { useOnboardingRunnerHost } from "@/hooks/useOnboardingRunnerHost";
import { findConnectedArcaHost, readArcaHostId, writeArcaHostId } from "@/lib/arcaHost";
import {
  connectArcaHost,
  controlHost,
  getDesktopFeatures,
  getHostIdentity,
  isElectronShell,
  onHostStatusChanged,
  type HostIdentity,
} from "@/lib/nativeBridge";
import { SshConnectForm, useSshConnectAvailable } from "./SshConnectForm";
import {
  fetchUserAgents,
  USER_AGENTS_QUERY_KEY,
  useAvailableAgents,
  prefetchAvailableAgentDetails,
  type AvailableAgent,
} from "@/hooks/useAvailableAgents";
import { useAutoGrowTextarea } from "@/hooks/useAutoGrowTextarea";
import { useComposerAttachments } from "@/hooks/useComposerAttachments";
import { useFileDropTarget } from "@/hooks/useFileDropTarget";
import { useDictationInsert } from "@/hooks/useDictationInsert";
import { useRecentHarnesses } from "@/hooks/useRecentHarnesses";
import { useRecentWorkspaces } from "@/hooks/useRecentWorkspaces";
import { useDirectorySessions } from "@/hooks/useDirectorySessions";
import { useRunnerHealthRegistration } from "@/hooks/RunnerHealthProvider";
import { useHostFilesystem, type HostFilesystemEntry } from "@/hooks/useHostFilesystem";
import {
  matchWorktree,
  useHostWorktrees,
  useVerifiedGitWorktrees,
  type HostWorktree,
} from "@/hooks/useHostWorktrees";
import { useNativeServerSwitcherForMainSurface } from "@/hooks/useNativeServerSwitcher";
import type { WorkspaceFile } from "@/hooks/useWorkspaceChangedFiles";
import type { Conversation } from "@/hooks/useConversations";
import type { NativeModelOption } from "@/lib/types";
import { codexEffortLevelsForModel } from "@/lib/codexNativeModels";
import {
  currentFusionCombo,
  fusionModelLabel,
  fusionOption,
  isFusionModelUid,
} from "@/lib/devinFusion";
import { modelConfigurationSourceRows } from "@/lib/modelConfigurationSource";
import { useProjectConfig, useProjects, useProjectNameResolution } from "@/hooks/useConversations";
import { createProject as apiCreateProject, projectAfterCreateConflict } from "@/lib/projectsApi";
import { ApiError } from "@/lib/apiError";
import type { SessionListWireItem } from "@/lib/sessionListCache";
import { nextPushedSession } from "@/lib/sessionUpdatesSocket";
import { CLIENT_CREATE_TOKEN_LABEL, newTempConversation } from "@/lib/tempConversationId";
import { FileMentionMenu } from "@/components/FileMentionMenu";
import { FileDropOverlay } from "@/components/FileDropOverlay";
import { useMentionBrowser } from "@/hooks/useMentionBrowser";
import { useDebouncedValue } from "@/hooks/useDebouncedValue";
import {
  MENTION_SEARCH_DEBOUNCE_MS,
  useSessionMentionEntries,
} from "@/hooks/useSessionMentionEntries";
import {
  composerInlineMentions,
  expandMentionTokens,
  hostAllowsAcpFileMentions,
  presentMentions,
  presentTaggedMentions,
  readTaggedMentions,
  type TaggedMentions,
  withSessionMentionHint,
  detectMentionAt,
  type MentionState,
  parseMentionToken,
  rankMentionEntries,
} from "@/lib/composerMentions";
import { BrandLogo } from "@/components/BrandLogo";
import { PoweredByOmnigent } from "@/components/PoweredByOmnigent";
import { SkillPills } from "@/components/SkillPills";
import { ComposerMicButton } from "@/components/ComposerMicButton";
import type { CostControlMode } from "@/components/CostRoutingControl";
import {
  ARIA_MOD_KEY,
  composerSendShortcutKeys,
  CompactShortcutKeys,
  KeyboardShortcutTooltipContent,
} from "@/components/KeyboardShortcut";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { CreateAgentDialog } from "./CreateAgentDialog";
import { useComposerPresentation, type ComposerAppPage } from "./composerPresentation";
import { panelAllowsHost, panelDestinations } from "./floatingComposer/panelDestinations";
import { buildAgentBundle, type AgentBundleInput } from "@/lib/agentBundle";
import { installAgentBundle } from "@/lib/agentsApi";
import {
  createBundledSession,
  getSessionSlim,
  launchRunner,
  parseRetryAfterMs,
} from "@/lib/sessionsApi";
import { createWithRateLimitRetries, rateLimitedCreateMessage } from "./rateLimitedCreate";
import { promoteSessionDraft, recoverFailedSessionDraft } from "@/lib/sessionDrafts";
import {
  NEW_SESSION_HANDOFF_PARAM,
  forgetNewSessionHandoff,
  newSessionLocation,
  peekNewSessionHandoff,
} from "@/lib/newSessionHandoff";

// Short picker-row blurbs — the spec descriptions are long paragraphs that
// truncate badly in the dropdown; other dialogs keep the server values.
const AGENT_PICKER_DESCRIPTIONS: Record<string, string> = {
  polly: "Multi-agent coding",
  debby: "Multi-agent debate",
};

// Agents whose bundled skills render as always-visible pills under the
// landing composer. Deliberately an allowlist while the pattern proves
// out — other agents keep the "/" menu as the only skill surface.
const SKILL_PILL_AGENTS = new Set(["polly", "debby"]);

function createdHarnessOptions({
  harness,
  supportsPermissionMode,
  supportsApprovalMode,
  supportsCursorMode,
  supportsAgySkipPermissions,
  supportsDevinMode,
  supportsModelPicker,
  supportsEffortPicker,
  permissionMode,
  approvalMode,
  bypassSandbox,
  cursorExecMode,
  agySkipMode,
  devinPermissionMode,
  pickedModel,
  pickedEffort,
  smartRoutingEligible,
  costControlMode,
}: {
  harness: string | null;
  supportsPermissionMode: boolean;
  supportsApprovalMode: boolean;
  supportsCursorMode: boolean;
  supportsAgySkipPermissions: boolean;
  supportsDevinMode: boolean;
  supportsModelPicker: boolean;
  supportsEffortPicker: boolean;
  permissionMode: string;
  approvalMode: string;
  bypassSandbox: boolean;
  cursorExecMode: string;
  agySkipMode: string;
  devinPermissionMode: string;
  pickedModel: string;
  pickedEffort: string;
  smartRoutingEligible: boolean;
  costControlMode: CostControlMode;
}): HarnessOptions | null {
  if (harness === null) return null;

  const options: HarnessOptions = {};
  if (supportsModelPicker) options.model = pickedModel;
  if (supportsEffortPicker && !supportsPermissionMode) options.effort = pickedEffort;
  if (supportsPermissionMode) {
    options.mode = permissionMode;
    options.effort = pickedEffort;
  } else if (supportsApprovalMode) {
    options.mode = bypassSandbox ? CODEX_NATIVE_BYPASS_APPROVAL_VALUE : approvalMode;
  } else if (supportsCursorMode) {
    options.mode = cursorExecMode;
  } else if (supportsAgySkipPermissions) {
    options.mode = agySkipMode;
  } else if (supportsDevinMode) {
    // Devin's permission mode rides `terminal_launch_args`, not the gated
    // `permission_mode` field, so it is remembered like any other mode knob.
    options.mode = devinPermissionMode;
    options.model = pickedModel;
    options.effort = pickedEffort;
  }

  if (smartRoutingEligible) {
    options.routing = costControlMode === "on" ? "on" : "off";
  }
  return Object.keys(options).length > 0 ? options : null;
}

/** Why a sandbox target can't run a harness row: a short badge and the full explanation. */
interface HarnessBlockedReason {
  badge: string;
  message: string;
}

function notInstalledOnProfileMessage(
  name: string | undefined,
  profileName: string | undefined,
): string {
  return `${name ?? "This harness"} isn't installed on the ${profileName ?? "selected"} sandbox profile. Choose another harness or profile.`;
}

/** Use a local-friendly label only when the desktop shell proves the host id is this machine. */
export function displayNameForHost(
  host: Pick<Host, "host_id" | "name">,
  thisMachineHostId: string | null,
  userAgent: string,
): string {
  if (thisMachineHostId === null || host.host_id !== thisMachineHostId) return host.name;
  return localMachineLabel(userAgent, host.name);
}

/** Name the current device without claiming a platform the browser cannot identify. */
export function localMachineLabel(userAgent: string, fallback = "This machine"): string {
  if (/iPhone/i.test(userAgent)) return "This iPhone";
  if (/iPad/i.test(userAgent)) return "This iPad";
  if (/Android/i.test(userAgent)) return "This Android";
  if (/Windows/i.test(userAgent)) return "This Windows";
  if (/Macintosh|Mac OS X/i.test(userAgent)) return "This Mac";
  if (/Linux|X11/i.test(userAgent)) return "This machine";
  return fallback;
}

/** Resolve this machine exactly from Electron, or conservatively in a browser from a local single-host server. */
export function resolveThisMachineHostId(
  desktopHostId: string | null,
  serverIsLocal: boolean,
  onlineHostIds: readonly string[],
): string | null {
  // The desktop shell reads this machine's host config, so its missing id means no host here.
  if (desktopHostId !== null || isElectronShell()) return desktopHostId;
  // A loopback dev UI that proxies to another machine's server can't vouch for its hosts.
  if (import.meta.env.VITE_OMNIGENT_REMOTE_DEV_PROXY === "true") return null;
  return serverIsLocal && onlineHostIds.length === 1 ? onlineHostIds[0] : null;
}

function HostOption({
  host,
  displayName = host.name,
  subtitle,
  action,
  cloud = false,
}: {
  host: Host;
  displayName?: string;
  subtitle?: string;
  action?: ReactNode;
  cloud?: boolean;
}) {
  const isOnline = host.status === "online";
  return (
    <span className="flex w-full min-w-0 items-center gap-1">
      <span className="flex size-4 shrink-0 items-center justify-center">
        {cloud ? (
          <MonitorCloudIcon className="size-3.5 text-muted-foreground" />
        ) : (
          <span
            aria-hidden
            className={cn(
              "size-2 rounded-full",
              isOnline ? "bg-success" : "border-[1.5px] border-muted-foreground",
            )}
          />
        )}
      </span>
      <span className="min-w-0 flex-1 truncate">
        {displayName}
        {displayName !== host.name && (
          <span className="text-xs text-muted-foreground"> • {host.name}</span>
        )}
        {subtitle && <span className="text-xs text-muted-foreground"> • {subtitle}</span>}
      </span>
      {action}
      <span className="sr-only">{host.status}</span>
    </span>
  );
}

function ConnectingText({ className }: { className?: string }) {
  return (
    <span className={className}>
      Connecting<span className="animate-pulse">…</span>
    </span>
  );
}

export function ConnectHostDialog({
  open,
  onOpenChange,
  serverUrl,
  onSshConnected,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  serverUrl: string;
  onSshConnected?: (hostId: string) => void;
}) {
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="sm:max-w-lg" data-testid="connect-host-dialog">
        <DialogHeader>
          <DialogTitle>Connect a host</DialogTitle>
        </DialogHeader>
        <ConnectHostInstructions
          serverUrl={serverUrl}
          label="Run this on the machine you want to use, then pick it from the host menu:"
          onSshConnected={onSshConnected}
        />
      </DialogContent>
    </Dialog>
  );
}

export function ConnectHostInstructions({
  serverUrl,
  label,
  onSshConnected,
}: {
  serverUrl: string;
  label?: string;
  /** After the desktop shell connects a machine over SSH, with its host id. */
  onSshConnected?: (hostId: string) => void;
}) {
  // Managed servers add the Lakebox connect path. Other builds show only the
  // plain `omni host` command. Driven by /v1/info.
  const info = useServerInfo();
  // "loading" counts as no managed hints until the probe resolves, so the
  // Lakebox option never flashes in.
  const databricksFeatures = info !== "loading" && info.databricks_features;
  const quotedServerUrl = quoteShellArgument(serverUrl);
  // A host-configured connect command is the whole command, shown as is.
  const hostCommand =
    getOmnigentConnectHostCommand()?.trim() || `omni host --server ${quotedServerUrl}`;
  const sshConnectAvailable = useSshConnectAvailable();
  return (
    <div className="flex flex-col gap-4 rounded-lg border border-dashed border-border p-4">
      {label && <p className="text-sm text-muted-foreground">{label}</p>}
      {databricksFeatures ? (
        <Tabs defaultValue="local" componentId="new_chat.host_tabs">
          <TabsList className="w-full">
            <TabsTrigger value="local" className="text-sm">
              Local machine
            </TabsTrigger>
            <TabsTrigger value="lakebox" className="text-sm">
              Databricks Lakebox
            </TabsTrigger>
          </TabsList>
          <TabsContent value="local">
            <CliCommandBlock command={hostCommand} testIdPrefix="connect-host" />
          </TabsContent>
          <TabsContent value="lakebox" className="flex flex-col gap-1.5">
            <CliCommandBlock
              command="omni sandbox create --provider lakebox"
              testIdPrefix="connect-lakebox-create"
            />
            <CliCommandBlock
              command={`omni sandbox connect --provider lakebox --sandbox-id <id> --server ${quotedServerUrl}`}
              testIdPrefix="connect-lakebox-connect"
            />
          </TabsContent>
        </Tabs>
      ) : (
        <CliCommandBlock command={hostCommand} testIdPrefix="connect-host" />
      )}
      {sshConnectAvailable && <SshConnectForm onConnected={onSshConnected} />}
    </div>
  );
}

/**
 * Match session-create validation: accept absolute POSIX or drive-letter paths.
 * The host must expand tilde and relative paths before submission.
 */
export function isValidWorkspace(workspace: string): boolean {
  return isHostAbsolutePath(workspace.trim());
}

/**
 * Normalize a host filesystem path for equality comparison.
 *
 * Trims whitespace and strips trailing slashes so ``"/repo/"`` and
 * ``"/repo"`` compare equal, preserving the root ``"/"``. Blank/whitespace
 * input returns ``null`` (no path), never the root. Lexical only — no ``..``
 * or symlink resolution — which suffices because the server stores canonical
 * absolute workspaces, so a freshly typed absolute path matches directly.
 *
 * @param path A host path, e.g. ``"/Users/me/repo/"``.
 * @returns The normalized path, e.g. ``"/Users/me/repo"``; ``null`` for blank.
 */
export function normalizeWorkspacePath(path: string): string | null {
  const trimmed = path.trim();
  if (trimmed === "") return null;
  const stripped = trimmed.replace(/\/+$/, "");
  // All-slashes input (e.g. "///") collapses to the root.
  return stripped === "" ? "/" : stripped;
}

/**
 * Shorten an absolute path to its last two segments with a leading
 * ellipsis, so worktree rows show the disambiguating tail (e.g.
 * ``"…/myrepo-worktrees/feature-x"``) instead of a shared prefix that
 * truncates to the same string for every entry.
 *
 * @param path Absolute path, e.g. ``"/Users/me/myrepo-worktrees/feature-x"``.
 * @returns The tail, prefixed with ``"…/"`` when segments were dropped;
 *   the original path when it already has two or fewer segments.
 */
export function worktreePathTail(path: string): string {
  const segments = path.replace(/\/+$/, "").split("/").filter(Boolean);
  if (segments.length <= 2) return path;
  return `…/${segments.slice(-2).join("/")}`;
}

interface ComposerWorktreeHeaderInput {
  workspace: string;
  worktrees: HostWorktree[];
  worktreesResolved: boolean;
  branchName: string;
  autoSeededBranch: string;
}

export interface ComposerWorktreeHeaderState {
  repositoryLabel: string;
  branchLabel: string;
  branchDescription: string;
}

export function composerWorktreeHeaderState({
  workspace,
  worktrees,
  worktreesResolved,
  branchName,
  autoSeededBranch,
}: ComposerWorktreeHeaderInput): ComposerWorktreeHeaderState {
  const currentWorktrees = worktreesResolved ? worktrees : [];
  const mainWorktree = currentWorktrees.find((worktree) => worktree.is_main) ?? null;
  const selectedWorktree = matchWorktree(currentWorktrees, workspace);
  const selectedDirectoryLabel =
    workspace.split("/").filter(Boolean).pop() ?? (workspace.trim() || "Working directory");
  const repositoryLabel =
    mainWorktree?.path.split("/").filter(Boolean).pop() ?? selectedDirectoryLabel;
  const requestedBranch = branchName.trim();
  const autoGeneratedRequest =
    requestedBranch !== "" && requestedBranch === autoSeededBranch.trim();

  if (requestedBranch !== "") {
    return {
      repositoryLabel,
      branchLabel: requestedBranch,
      branchDescription: autoGeneratedRequest
        ? `New auto-generated worktree branch: ${requestedBranch}`
        : `New worktree branch: ${requestedBranch}`,
    };
  }

  if (!worktreesResolved) {
    return {
      repositoryLabel: selectedDirectoryLabel,
      branchLabel: "None",
      branchDescription: "Worktree status loading",
    };
  }

  if (selectedWorktree !== null && !selectedWorktree.is_main) {
    if (selectedWorktree.detached || selectedWorktree.branch === null) {
      return {
        repositoryLabel,
        branchLabel: worktreeDisplayName(selectedWorktree.path),
        branchDescription: `Existing detached worktree: ${selectedWorktree.path}`,
      };
    }
    return {
      repositoryLabel,
      branchLabel: worktreeDisplayName(selectedWorktree.path),
      branchDescription: `Existing worktree branch: ${selectedWorktree.branch}`,
    };
  }

  if (selectedWorktree?.is_main) {
    const mainState = selectedWorktree.detached
      ? "detached main repository"
      : `main repository${selectedWorktree.branch ? ` branch: ${selectedWorktree.branch}` : ""}`;
    return {
      repositoryLabel,
      branchLabel: "None",
      branchDescription: `Create or select a worktree from ${mainState}`,
    };
  }

  return {
    repositoryLabel,
    branchLabel: "None",
    branchDescription: "Create or select a worktree",
  };
}

/**
 * Existing sessions that would share an on-disk working directory with a new
 * session created in ``workspace`` on ``hostId``.
 *
 * Matches on host plus normalized workspace path: a session whose stored
 * ``workspace`` equals the picked directory works in that same directory.
 * Branch sessions live in isolated worktree dirs (a different ``workspace``),
 * so they only match when the user explicitly picked that worktree path.
 *
 * Only *connected* sessions count — ``isRunnerOnline(s.id)`` must hold. An
 * offline or unbound session has no live process that could write the
 * directory, so it isn't a conflict. The caller backs this predicate with
 * the shared runner-health poll — the same ``/health`` signal as the
 * sidebar's connectivity dots — so the hint agrees with what the sidebar
 * shows.
 * Deleted sessions (≈ openui's archived) are already filtered out
 * server-side. An errored (``failed``) session whose runner is still online
 * counts, mirroring openui: only *disconnected* agents are excluded, not
 * merely errored ones.
 *
 * Returns ``[]`` when ``hostId`` is unset or ``workspace`` is blank.
 *
 * @param sessions The caller's sessions from ``useDirectorySessions``.
 * @param hostId The selected host id, or ``null`` when none is picked.
 * @param workspace The picked absolute directory, e.g. ``"/Users/me/repo"``.
 * @param isRunnerOnline Predicate: is this session's runner online right now?
 *   Backed by the shared runner-health poll in the component.
 * @returns Matching connected sessions; callers use ``.length`` for the count.
 */
export function sessionsSharingDirectory(
  sessions: Conversation[],
  hostId: string | null,
  workspace: string,
  isRunnerOnline: (sessionId: string) => boolean,
): Conversation[] {
  if (!hostId) return [];
  const target = normalizeWorkspacePath(workspace);
  if (target === null) return [];
  // TODO: headless agents (no `os_env`, no filesystem access) still get a
  // workspace via the web flow, so they count here — a false positive, since
  // they can't write. SessionListItem doesn't expose filesystem capability to
  // filter on; revisit (expose a flag + skip them) if headless agents with
  // working directories become common.
  return sessions.filter(
    (s) =>
      s.host_id === hostId &&
      s.workspace != null &&
      normalizeWorkspacePath(s.workspace) === target &&
      // Only a session whose runner is actually online has a live process
      // that could write here — same connectivity signal as the sidebar.
      isRunnerOnline(s.id),
  );
}

/**
 * Best-effort human-readable message for a failed POST /v1/sessions.
 *
 * Recognizes the OmnigentError shape (``{error: {message}}``) and
 * FastAPI's ``{detail}``; falls back to the status code otherwise.
 *
 * @param res Non-OK response from the session-create call.
 * @returns A message to show the user; falls back to the status code
 *   when the body isn't a recognizable error shape.
 */
export async function describeCreateError(res: Response): Promise<string> {
  // A refusal by the rate limiter, from its status and Retry-After alone.
  if (res.status === 429) {
    return rateLimitedCreateMessage(parseRetryAfterMs(res.headers?.get("Retry-After") ?? null));
  }
  try {
    const body: unknown = await res.json();
    if (body && typeof body === "object") {
      // FastAPI HTTPException → {detail}; OpenResponses → {error:{message}}.
      const b = body as Record<string, unknown>;
      if (typeof b.detail === "string") return b.detail;
      if (
        b.detail &&
        typeof b.detail === "object" &&
        "message" in b.detail &&
        typeof b.detail.message === "string"
      ) {
        return b.detail.message;
      }
      if (
        Array.isArray(b.detail) &&
        b.detail.length > 0 &&
        typeof (b.detail[0] as Record<string, unknown>)?.msg === "string"
      ) {
        return (b.detail[0] as Record<string, unknown>).msg as string;
      }
      if (typeof b.message === "string") return b.message;
      const err = b.error;
      if (typeof err === "string") return err;
      if (
        err &&
        typeof err === "object" &&
        typeof (err as Record<string, unknown>).message === "string"
      ) {
        return (err as Record<string, unknown>).message as string;
      }
    }
  } catch {
    // Non-JSON body — fall through to the generic message.
  }
  return `Couldn't create the session (HTTP ${res.status}).`;
}

/**
 * The pre-feature "run omni setup" guidance (ReactNode), shown under the
 * composer when the UI-driven setup feature is OFF.
 *
 * The ``needs-auth`` / ``binary-missing`` copy is Codex-specific ("run codex
 * login" / "set OMNIGENT_CODEX_PATH"), so it's gated on {@link isCodexHarness}.
 * Other harnesses that report those structured reasons (claude-native /
 * opencode-native now do) fall through to the generic "run omni setup"
 * message — matching the pre-feature behavior, where only Codex ever produced
 * these reasons and everything else showed the generic text.
 */
function harnessWarningMessage(
  agentName: string | undefined,
  hostName: string | undefined,
  reason: string | null,
  harness: string | null | undefined,
): ReactNode {
  const isCodex = !!harness && isCodexHarness(harness);
  if (reason === "needs-auth" && isCodex) {
    return (
      <>
        {agentName} needs Codex authentication on {hostName} — run <code>codex login</code> on that
        machine.
      </>
    );
  }
  if (reason === "needs-auth" && !!harness && isNativeCursorHarness(harness)) {
    return (
      <>
        {agentName} needs Cursor login on {hostName} — run <code>cursor-agent login</code> on that
        machine.
      </>
    );
  }
  // OpenCode 2.x ships as a new npm package; an in-place 1.x upgrade can't reach it.
  if (reason === "version-too-low" && !!harness && isNativeOpenCodeHarness(harness)) {
    return (
      <>
        {agentName} needs OpenCode 2.0 on {hostName} — run{" "}
        <code>npm i -g @opencode/cli@2.0.32</code> (after <code>npm rm -g opencode-ai</code>) or{" "}
        <code>omni setup</code> on that machine.
      </>
    );
  }
  // Native harnesses run in tmux on the host. The desktop app keeps the PATH it
  // started with, so a tmux installed later may need an app restart to be seen.
  if (reason === "tmux-unavailable") {
    return (
      <>
        {agentName} needs tmux {MIN_TMUX_VERSION} or newer on {hostName}. Install it (macOS:{" "}
        <code>brew install tmux</code>), then check again. If Omnigent still can&apos;t find it,
        quit and reopen the Omnigent app.
      </>
    );
  }
  // ``version-too-low`` is a uniform state across all CLI harnesses now that
  // the server checks supported version ranges. Keep the message generic so
  // the user is nudged toward setup rather than being told the CLI is missing.
  if (reason === "version-too-low") {
    return (
      <>
        {agentName} has an outdated CLI on {hostName} — run <code>omni setup</code>, or upgrade the
        CLI directly on that machine.
      </>
    );
  }
  if (reason === "cli-unresponsive") {
    return (
      <>
        {agentName}&apos;s CLI on {hostName} did not respond to a version check — run it on that
        machine and finish any setup prompt it shows.
      </>
    );
  }
  return (
    <>
      {agentName} isn&apos;t configured on {hostName} — run <code>omni setup</code> on that machine.
    </>
  );
}

/**
 * Amber "harness not ready on this host" notice under the composer, for the
 * currently-selected agent (case A: surfaced without opening the picker).
 *
 * Gated on the setup feature: when OFF, renders the original "run omnigent
 * setup" guidance so the flag-off UI is unchanged. When ON, offers a "Set up
 * <agent>" action that repairs native agents on user hosts in place, or opens
 * the setup checklist for other agents and managed hosts. An unresponsive CLI
 * keeps its timeout explanation, since setup would not change it.
 */
function HarnessSetupNotice({
  agentName,
  hostName,
  harness,
  reason,
  featureEnabled,
  onSetup,
}: {
  agentName: string | undefined;
  hostName: string | undefined;
  harness: string | null | undefined;
  reason: string | null;
  featureEnabled: boolean;
  onSetup: () => void;
}) {
  const { trackClick } = useOmnigentAnalytics();
  return (
    <p
      // pl-2 lines the icon up with the chips tray directly above (which has
      // pl-2), so the notice reads as part of the composer, not indented left.
      className="flex items-center gap-2 pl-2 text-sm text-amber-600 dark:text-amber-500"
      data-testid="new-chat-landing-harness-warning"
    >
      <TriangleAlertIcon className="size-3.5 shrink-0" />
      {featureEnabled && reason !== "cli-unresponsive" ? (
        <>
          <span>
            {agentName} isn&apos;t ready on {hostName}.
          </span>
          {/* Compact bordered chip — small enough to sit on the sentence's line
              (h-5, text-sm), so it reads as part of the notice. */}
          <button
            type="button"
            data-testid="new-chat-landing-harness-setup"
            className="inline-flex h-5 shrink-0 items-center rounded-md border border-amber-300 px-2 text-sm font-medium text-amber-700 hover:bg-amber-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-amber-400 dark:border-amber-500/40 dark:text-amber-400 dark:hover:bg-amber-500/20"
            onClick={() => {
              trackClick("new_chat.setup", "button");
              onSetup();
            }}
          >
            Set up {agentName}
          </button>
        </>
      ) : (
        <span>{harnessWarningMessage(agentName, hostName, reason, harness)}</span>
      )}
    </p>
  );
}

/**
 * Sanitize a user-typed initial prompt before it is sent.
 *
 * Strips C0/C1 control characters that could corrupt a terminal
 * agent's input when the runner injects the text via ``tmux
 * send-keys`` (Claude Code / Codex native), while preserving newlines
 * (``\n``) and tabs (``\t``) so multi-line prompts survive. Mirrors
 * openui's server-side terminal-input sanitization. Preserve Markdown
 * indentation; whitespace-only prompts still collapse to "".
 *
 * @param prompt Raw textarea value the user typed, e.g.
 *   ``"read the README\nand summarize"``.
 * @returns The sanitized prompt; ``""`` when there's nothing to send.
 */
export function sanitizeInitialPrompt(prompt: string): string {
  // Intentional control-char class: strips C0 (\x00-\x1f) and C1
  // (\x7f-\x9f) ranges EXCEPT \t (\x09) and \n (\x0a), which multi-line
  // prompts need. The control chars in the class are the point of the
  // rule, so suppress no-control-regex here (oxlint honors this).
  // eslint-disable-next-line no-control-regex
  const sanitized = prompt.replace(/[\x00-\x08\x0b-\x1f\x7f-\x9f]/g, "");
  return isSlashCommandText(sanitized) ? sanitized.trim() : sanitized.trimEnd();
}

/**
 * Match a first message against the available bundled and host skills.
 *
 * The message must be ``/`` plus an available skill's full name (which may
 * contain spaces or punctuation), followed by nothing or by whitespace and
 * args that may carry anything, including paths and URLs, e.g.
 * ``"/review-pr https://github.com/..."``. File paths like ``/etc/hosts``
 * never match because no skill has that name; unknown commands are sent as
 * plain text.
 *
 * @param text The sanitized first message, e.g. ``"/review-pr 123"``.
 * @param skills The chosen agent's bundled skills and the selected host's catalog.
 * @returns The skill name and argument string, or ``null`` when the
 *   text is not an invocation of an available skill.
 */
export function matchSkillInvocation(
  text: string,
  skills: readonly { name: string }[],
): { name: string; args: string } | null {
  const match = matchSlashCommandInvocation(
    text,
    skills.map((s) => `/${s.name}`),
  );
  return match && { name: match.command.slice(1), args: match.args };
}

/**
 * Derive a host's home directory from a listing of its home contents.
 *
 * The filesystem endpoint returns home's entries with absolute paths (e.g.
 * ``"/Users/you/projects"``), so home is the parent of any entry. Returns
 * ``null`` for an empty listing — a literally empty home dir is the one case
 * this can't resolve, and the caller falls back to a blank field (the picker
 * still opens straight onto home).
 *
 * @param entries Entries from listing the host's home directory.
 * @returns The home directory path, or ``null`` when it can't be derived.
 */
export function deriveHomeDir(entries: HostFilesystemEntry[]): string | null {
  const first = entries[0];
  if (!first) return null;
  const slash = first.path.lastIndexOf("/");
  if (slash < 0) return null;
  return slash === 0 ? "/" : first.path.slice(0, slash);
}

/**
 * The home-page ("/") landing composer.
 *
 * Owns session creation end-to-end: the textarea is the first message and the
 * workspace shell plus the compact host, permission, and agent controls supply
 * every required parameter. Hitting send POSTs /v1/sessions and
 * navigates to the new session — there is no modal.
 */
const COMPOSER_HARNESS_ICONS: Record<
  string,
  { src: string; invertInDark: boolean; className?: string }
> = {
  genie: { src: genieCodeLogo, invertInDark: false },
  claude: {
    src: claudeCodeLogo,
    invertInDark: false,
    className: "-translate-y-[0.5px]",
  },
  cursor: {
    src: "data:image/svg+xml,%3csvg%20fill='currentColor'%20fill-rule='evenodd'%20height='1em'%20style='flex:none;line-height:1'%20viewBox='0%200%2024%2024'%20width='1em'%20xmlns='http://www.w3.org/2000/svg'%3e%3ctitle%3eCursor%3c/title%3e%3cpath%20d='M22.106%205.68L12.5.135a.998.998%200%2000-.998%200L1.893%205.68a.84.84%200%2000-.419.726v11.186c0%20.3.16.577.42.727l9.607%205.547a.999.999%200%2000.998%200l9.608-5.547a.84.84%200%2000.42-.727V6.407a.84.84%200%2000-.42-.726zm-.603%201.176L12.228%2022.92c-.063.108-.228.064-.228-.061V12.34a.59.59%200%2000-.295-.51l-9.11-5.26c-.107-.062-.063-.228.062-.228h18.55c.264%200%20.428.286.296.514z'%3e%3c/path%3e%3c/svg%3e",
    invertInDark: true,
  },
  codex: {
    src: "data:image/svg+xml,%3csvg%20fill='none'%20fill-rule='evenodd'%20height='1em'%20style='flex:none;line-height:1'%20viewBox='0%200%2024%2024'%20width='1em'%20xmlns='http://www.w3.org/2000/svg'%3e%3ctitle%3eCodex%3c/title%3e%3cpath%20clip-rule='evenodd'%20d='M8.086.457a6.105%206.105%200%20013.046-.415c1.333.153%202.521.72%203.564%201.7a.117.117%200%2000.107.029c1.408-.346%202.762-.224%204.061.366l.063.03.154.076c1.357.703%202.33%201.77%202.918%203.198.278.679.418%201.388.421%202.126a5.655%205.655%200%2001-.18%201.631.167.167%200%2000.04.155%205.982%205.982%200%20011.578%202.891c.385%201.901-.01%203.615-1.183%205.14l-.182.22a6.063%206.063%200%2001-2.934%201.851.162.162%200%2000-.108.102c-.255.736-.511%201.364-.987%201.992-1.199%201.582-2.962%202.462-4.948%202.451-1.583-.008-2.986-.587-4.21-1.736a.145.145%200%2000-.14-.032c-.518.167-1.04.191-1.604.185a5.924%205.924%200%2001-2.595-.622%206.058%206.058%200%2001-2.146-1.781c-.203-.269-.404-.522-.551-.821a7.74%207.74%200%2001-.495-1.283%206.11%206.11%200%2001-.017-3.064.166.166%200%2000.008-.074.115.115%200%2000-.037-.064%205.958%205.958%200%2001-1.38-2.202%205.196%205.196%200%2001-.333-1.589%206.915%206.915%200%2001.188-2.132c.45-1.484%201.309-2.648%202.577-3.493.282-.188.55-.334.802-.438.286-.12.573-.22.861-.304a.129.129%200%2000.087-.087A6.016%206.016%200%20015.635%202.31C6.315%201.464%207.132.846%208.086.457zm-.804%207.85a.848.848%200%2000-1.473.842l1.694%202.965-1.688%202.848a.849.849%200%20001.46.864l1.94-3.272a.849.849%200%2000.007-.854l-1.94-3.393zm5.446%206.24a.849.849%200%20000%201.695h4.848a.849.849%200%20000-1.696h-4.848z'%20fill='url(%23codex-gradient)'%3e%3c/path%3e%3cdefs%3e%3clinearGradient%20gradientUnits='userSpaceOnUse'%20id='codex-gradient'%20x1='12'%20x2='12'%20y1='0'%20y2='24'%3e%3cstop%20stop-color='%23B1A7FF'%3e%3c/stop%3e%3cstop%20offset='.5'%20stop-color='%237A9DFF'%3e%3c/stop%3e%3cstop%20offset='1'%20stop-color='%233941FF'%3e%3c/stop%3e%3c/linearGradient%3e%3c/defs%3e%3c/svg%3e",
    invertInDark: false,
  },
  opencode: {
    src: "data:image/svg+xml,%3csvg%20fill='currentColor'%20fill-rule='evenodd'%20height='1em'%20style='flex:none;line-height:1'%20viewBox='0%200%2024%2024'%20width='1em'%20xmlns='http://www.w3.org/2000/svg'%3e%3ctitle%3eopencode%3c/title%3e%3cpath%20d='M16%206H8v12h8V6zm4%2016H4V2h16v20z'%3e%3c/path%3e%3c/svg%3e",
    invertInDark: true,
  },
  pi: {
    src: "data:image/svg+xml,%3csvg%20fill='currentColor'%20fill-rule='evenodd'%20height='1em'%20style='flex:none;line-height:1'%20viewBox='0%200%2024%2024'%20width='1em'%20xmlns='http://www.w3.org/2000/svg'%3e%3ctitle%3ePi%3c/title%3e%3cpath%20clip-rule='evenodd'%20d='M1%201h16.5v11H12v5.5H6.5V23H1V1zm5.5%205.5V12H12V6.5H6.5z'%3e%3c/path%3e%3cpath%20d='M17.5%2012H23v11h-5.5V12z'%3e%3c/path%3e%3c/svg%3e",
    invertInDark: true,
  },
};

export function ComposerAgentIcon({
  agent,
  className,
}: {
  agent: Pick<AvailableAgent, "name" | "harness">;
  className?: string;
}) {
  if (agent.name === "polly" || agent.name === "debby") {
    return (
      <svg viewBox="0 0 16 16" className={cn("size-4 shrink-0", className)} aria-hidden="true">
        <path
          fill="#FF3621"
          d="M14.9371 6.58407L7.899 10.308L0.362478 6.3292L0 6.51327V9.40177L7.899 13.5646L14.9371 9.85487V11.3841L7.899 15.108L0.362478 11.1292L0 11.3133V11.8088L7.899 15.9717L15.7829 11.8088V8.92035L15.4204 8.73628L7.899 12.7009L0.845781 8.99115V7.46195L7.899 11.1717L15.7829 7.00885V4.16283L15.3902 3.95044L7.899 7.90089L1.20826 4.38938L7.899 0.863717L13.3966 3.76637L13.8799 3.5115V3.15752L7.899 0L0 4.16283V4.61593L7.899 8.77876L14.9371 5.05487V6.58407Z"
        />
      </svg>
    );
  }
  const nativeAgent = nativeCodingAgentForAvailableAgent(agent);
  // Only the built-in Genie draws in color, as custom agents on Claude or Codex stay mono.
  const iconKind = isBuiltInGenie(agent) ? "genie" : nativeAgent?.iconKind;
  const product = iconKind ? COMPOSER_HARNESS_ICONS[iconKind] : undefined;
  const FallbackIcon = iconForAgent(agent);
  return product ? (
    <img
      src={product.src}
      alt=""
      aria-hidden="true"
      className={cn(
        "size-4 shrink-0 object-contain",
        product.className,
        product.invertInDark && "dark:invert",
        className,
      )}
    />
  ) : (
    <FallbackIcon className={cn("size-4 shrink-0", className)} aria-hidden="true" />
  );
}

function visibleModelLabel(label: string): string {
  return label.replaceAll("`", "");
}

const EMPTY_HARNESS_TRIGGER_DETAILS: readonly { label: string; value: string }[] = [];
type ModelCatalogAvailability = "available" | "unavailable" | "unknown";

// Harness icon kinds preferred for the picker's inline list, in display order.
// A deployment that seeds none of these (OMNIGENT_SEEDED_AGENTS) backfills the
// list from whatever is launchable rather than showing an empty group.
const PRIMARY_HARNESS_ORDER: readonly string[] = ["claude", "cursor", "codex"];
// Preferred order within the "Other..." submenu.
const SECONDARY_HARNESS_ORDER: readonly string[] = ["opencode", "pi", "genie"];
// How many rows the backfill promotes — matches the inline list's usual size.
const INLINE_HARNESS_FALLBACK = PRIMARY_HARNESS_ORDER.length;

// The key a harness row is ordered by. The built-in Genie isn't a native coding agent.
function harnessOrderKey(agent: AvailableAgent): string {
  return isBuiltInGenie(agent)
    ? "genie"
    : (nativeCodingAgentForAvailableAgent(agent)?.iconKind ?? "");
}

function agentHasAdvancedSettings(
  agent: AvailableAgent | undefined,
  brainHarnessLabels: Readonly<Record<string, string>>,
): boolean {
  return (
    agent?.harness != null &&
    agent.harness in brainHarnessLabels &&
    !nativeAgentHasCapability(agent, "permissionMode") &&
    !nativeAgentHasCapability(agent, "approvalMode") &&
    !nativeAgentHasCapability(agent, "cursorMode") &&
    !nativeAgentHasCapability(agent, "skipPermissions") &&
    !nativeAgentHasCapability(agent, "devinPermission") &&
    // A builtin ACP CLI row (Grok Build) is the vendor CLI, not a swappable SDK brain.
    !(isAcpHarnessAgent(agent) && !agent.mine)
  );
}

function NewChatPickerLoading({
  label,
  testId,
  className,
}: {
  label: string;
  testId: string;
  className?: string;
}) {
  return (
    <span
      role="status"
      aria-label={label}
      aria-busy="true"
      data-testid={testId}
      className={cn("flex h-8 items-center px-2 text-muted-foreground md:h-7", className)}
    >
      <Spinner className="size-4" aria-hidden="true" />
    </span>
  );
}

/**
 * Unified two-level agent/harness picker for the landing composer.
 *
 * Groups harnesses and agents, with Edit flyouts for model, effort, and SDK
 * selection where supported. Entries without those settings are plain
 * selectable rows; permissions live in the composer's hand menu. Rows select
 * directly, while Edit selects the entry before opening its settings.

 */
export function AgentHarnessPicker({
  appearance = "composer",
  agentEntries,
  harnessEntries,
  effectiveAgentId,
  agentLabel,
  hasAgents,
  loading = false,
  interactiveWhileLoading = false,
  disabled = false,
  disabledLabel,
  cacheKey = null,
  host,
  onSelectAgent,
  pendingAgent,
  pendingAgentId,
  onSelectPending,
  onCreateCustomAgent,
  sandboxSelected,
  allowCreateCustomAgent = true,
  onOpenChange,
  open: controlledOpen,
  dropdownModal = false,
  contentClassName,
  contentAlign = "end",
  triggerClassName,
  triggerLabelClassName,
  triggerTooltip,
  triggerTooltipRows,
  triggerDetails = EMPTY_HARNESS_TRIGGER_DETAILS,
  modelCatalogAvailability,
  triggerIcon,
  selectedConfigContent,
  isEntryConfigurable,
  entrySummaries,
  autoHarnessAvailable = false,
  autoHarnessActive = false,
  onSelectAutoHarness,
  openNonce = 0,
  shortcutKeys,
  cyclePreview,
  onDismissCyclePreview,
  blockedReasons,
  onPrefetchEntries,
  curatedEntries,
  entriesFailed = false,
}: {
  appearance?: "composer" | "header";
  agentEntries: AvailableAgent[];
  harnessEntries: AvailableAgent[];
  effectiveAgentId: string | null;
  agentLabel: string;
  hasAgents: boolean;
  loading?: boolean;
  interactiveWhileLoading?: boolean;
  /** Shows the selection but can't be opened. */
  disabled?: boolean;
  /** Non-interactive placeholder when no execution target is selected. */
  disabledLabel?: string;
  cacheKey?: string | null;
  host: Host | undefined | null;
  onSelectAgent: (agent: AvailableAgent) => void;
  pendingAgent: AgentBundleInput | null;
  pendingAgentId: string;
  onSelectPending: () => void;
  onCreateCustomAgent: () => void;
  sandboxSelected: boolean;
  /** Whether to offer the "Create custom agent" action. Defaults true; an
   *  embedder that only picks an existing agent (e.g. project settings) can
   *  hide it since it has no interactive create flow. */
  allowCreateCustomAgent?: boolean;
  // ── Optional reuse hooks (all default-undefined) ─────────────────────────
  // These let a host OTHER than the composer footer embed the picker without
  // changing its default behavior. The interactive New Chat call site passes
  // none of them, so it renders exactly as before. The scheduled-task create
  // dialog passes them to: forward the dropdown open/close into its own
  // outside-click dismiss guard (`onOpenChange`), bound + left-align the menu
  // in a tall modal (`contentClassName` / `contentAlign`), and style the
  // trigger to match sibling <Select> fields (`triggerClassName` /
  // `triggerLabelClassName`).
  /** Notified when the picker dropdown opens/closes. */
  onOpenChange?: (open: boolean) => void;
  /** Controlled visibility; pair with onOpenChange and update open when it fires.
   * Omit open to let the picker manage its own visibility. */
  open?: boolean;
  /** Whether the dropdown blocks outside interaction. Defaults false so composer clicks reach their target. */
  dropdownModal?: boolean;
  /** Extra classes merged onto the dropdown content (e.g. a tighter max-h). */
  contentClassName?: string;
  /** Dropdown alignment. Defaults to "end" (composer footer). */
  contentAlign?: "start" | "center" | "end";
  /** Extra classes merged onto the trigger Button. */
  triggerClassName?: string;
  /** Extra classes merged onto the trigger's label span. */
  triggerLabelClassName?: string;
  /** Hover text explaining the current pick, when the label alone doesn't say
   *  what runs (e.g. "Auto"). Omitted → no tooltip, as before. */
  triggerTooltip?: string;
  /** Structured label/value rows for the trigger's hover tooltip — the same
   *  merged config summary the session composer's pill shows, with bold keys.
   *  Takes precedence over `triggerTooltip`. */
  triggerTooltipRows?: readonly { label: string; value: string }[];
  /** Model / effort values joined inside the harness trigger. */
  triggerDetails?: readonly { label: string; value: string }[];
  /** Explicit status for the selected model catalog. `unknown` means there is
   * no known catalog because lookup is disabled or still loading; omit it for
   * consumers without catalog state. */
  modelCatalogAvailability?: ModelCatalogAvailability;
  /** Harness glyph rendered before the joined model / effort label. */
  triggerIcon?: ReactNode;
  /** Integrated configuration menu for the currently selected entry. */
  selectedConfigContent?: ReactNode;
  /** Whether an entry has model settings or a configurable agent harness. */
  isEntryConfigurable?: (agent: AvailableAgent) => boolean;
  entrySummaries?: Readonly<Record<string, string>>;
  /** Whether the top-level Smart Routing row is offered (routing enabled and
   *  both native CLIs ready). Defaults off, so an embedder that doesn't wire
   *  routing never shows it. */
  autoHarnessAvailable?: boolean;
  /** Whether Smart Routing is the current pick. It rides a placeholder agent,
   *  so this also suppresses that agent's row highlight — otherwise two rows
   *  would look selected at once. */
  autoHarnessActive?: boolean;
  onSelectAutoHarness?: () => void;
  /** Bump to open the menu imperatively (the landing's model-picker hotkey). */
  openNonce?: number;
  /** The chord that opens this picker, for callers that bind one (the landing). */
  shortcutKeys?: readonly string[];
  cyclePreview?: ComposerConfigSection;
  onDismissCyclePreview?: () => void;
  /** Agent id → why the target can't run it; those rows render disabled. */
  blockedReasons?: ReadonlyMap<string, HarnessBlockedReason>;
  /** Called with the ids of rows the menu is about to show. */
  onPrefetchEntries?: (agentIds: string[]) => void;
  /** Set when the deployment curates New Chat: exactly these rows, in this
   *  order, as one flat list. Other embedders leave it unset. */
  curatedEntries?: AvailableAgent[];
  /** Whether the roster could not be loaded, so an empty curated list is a
   *  failed fetch rather than the deployment's doing. */
  entriesFailed?: boolean;
}) {
  // Controlled so picking a row can close the menu.
  const [internalOpen, setInternalOpen] = useState(false);
  const open = controlledOpen ?? internalOpen;
  const changeOpen = useCallback(
    (next: boolean) => {
      setInternalOpen(next);
      onOpenChange?.(next);
    },
    [onOpenChange],
  );
  // Tracks the last-applied openNonce so the imperative-open effect (below,
  // after the drill-in state it drives) skips the initial value.
  const appliedOpenNonce = useRef(0);
  const pendingConfigAgentId = useRef<string | null>(null);
  const queryClient = useQueryClient();
  const info = useServerInfo();
  // Feature ON → single "needs setup" badge; OFF → per-reason original text.
  const collapsedBadge = isFeatureEnabled(info, "harness_install");
  const triggerSdk = triggerDetails.find((detail) => detail.label === "SDK");
  const triggerModel = triggerDetails.find((detail) => detail.label === "Model");
  const triggerEffort = triggerDetails.find(
    (detail) => detail.label === "Effort" || detail.label === "Thinking level",
  );
  const selectedEntry = [...harnessEntries, ...agentEntries].find(
    (agent) => agent.id === effectiveAgentId,
  );
  const selectedReadiness = harnessReadinessOnHost(selectedEntry?.harness, host);
  const selectedUnavailable =
    selectedEntry != null && !selectedReadiness.selectable && selectedReadiness.fallbackRelevant;
  const selectedWarningMessage = selectedUnavailable
    ? harnessWarningMessage(
        selectedEntry.display_name,
        host?.name,
        selectedReadiness.reason,
        selectedEntry.harness,
      )
    : null;
  const triggerModelText = triggerModel ? compactModelTriggerLabel(triggerModel.value) : "";
  const triggerEffortText = triggerEffort ? compactModelTriggerLabel(triggerEffort.value) : "";
  const modelCatalogUnavailable = modelCatalogAvailability === "unavailable";
  const visibleModelText = selectedUnavailable
    ? ""
    : modelCatalogUnavailable
      ? "Models unavailable"
      : triggerModelText;
  const visibleEffortText =
    triggerEffortText === "Default" || triggerEffortText === "—" ? "" : triggerEffortText;
  const triggerAccessibleDetails = triggerDetails
    .map((detail) =>
      detail.label === "Model" && modelCatalogUnavailable
        ? "Model unavailable"
        : `${detail.label} ${compactModelTriggerLabel(detail.value)}`,
    )
    .join(", ");
  const triggerAccessibleName = [
    hasAgents ? agentLabel : "No agents",
    selectedUnavailable ? "unavailable" : triggerAccessibleDetails,
  ]
    .filter(Boolean)
    .join(", ");
  const triggerText = triggerSdk
    ? agentLabel
    : visibleModelText ||
      (triggerModel === undefined ? (hasAgents ? agentLabel : "No agents") : "");
  const triggerSecondaryText = triggerSdk
    ? compactModelTriggerLabel(triggerSdk.value)
    : visibleEffortText;
  // An agent on a harness would otherwise read as the bare harness (its glyph
  // plus the model), so name the agent ahead of the model.
  const selectedIsAgent =
    !autoHarnessActive &&
    (agentEntries.some((agent) => agent.id === effectiveAgentId) ||
      isNamedAgentOnNativeHarness(selectedEntry) ||
      (pendingAgent != null && effectiveAgentId === pendingAgentId));
  const triggerAgentText =
    selectedIsAgent && hasAgents && triggerText !== agentLabel ? agentLabel : undefined;
  const previewOnly = loading && !interactiveWhileLoading;
  const cachedPreview = previewOnly ? readNewChatPickerCache(cacheKey) : null;
  const visibleCachedPreview =
    selectedUnavailable || modelCatalogUnavailable ? null : cachedPreview;
  const visibleAgentText = visibleCachedPreview ? visibleCachedPreview.agentName : triggerAgentText;
  const resolvedPreview = useMemo<NewChatPickerPreview | null>(
    () =>
      selectedEntry &&
      hasAgents &&
      !selectedUnavailable &&
      modelCatalogAvailability !== "unavailable" &&
      modelCatalogAvailability !== "unknown"
        ? {
            agent: { name: selectedEntry.name, harness: selectedEntry.harness },
            label: triggerAccessibleName,
            agentName: triggerAgentText,
            model: triggerText,
            effort: triggerSecondaryText,
            smartRouting: autoHarnessActive,
          }
        : null,
    [
      selectedEntry,
      hasAgents,
      selectedUnavailable,
      modelCatalogAvailability,
      triggerAccessibleName,
      triggerAgentText,
      triggerText,
      triggerSecondaryText,
      autoHarnessActive,
    ],
  );
  useEffect(() => {
    if (!loading) writeNewChatPickerCache(cacheKey, resolvedPreview);
  }, [cacheKey, loading, resolvedPreview]);

  const isMobile = useIsMobileViewport();
  const hasSelectedConfig = selectedConfigContent != null;
  const [menuPage, setMenuPage] = useState<"more" | "custom" | "config" | null>(null);
  const [configAgentId, setConfigAgentId] = useState<string | null>(null);
  const [focusConfigAgentId, setFocusConfigAgentId] = useState<string | null>(null);
  const [inlineHarnessId, setInlineHarnessId] = useState(effectiveAgentId);
  // Keep desktop rows anchored while a config flyout is open; promote on reopen.
  useEffect(() => {
    if (!open) setInlineHarnessId(autoHarnessActive ? null : effectiveAgentId);
  }, [open, autoHarnessActive, effectiveAgentId]);
  const promotedHarnessId = isMobile
    ? autoHarnessActive
      ? null
      : effectiveAgentId
    : inlineHarnessId;
  // Reset to the main list whenever the menu closes so it never reopens on a
  // stale drill-in page.
  useEffect(() => {
    if (!open) {
      setMenuPage(null);
      setConfigAgentId(null);
      pendingConfigAgentId.current = null;
      setFocusConfigAgentId(null);
    }
  }, [open]);

  // The landing's model-picker hotkey (Ctrl+Shift+M) bumps openNonce. Open the menu and
  // drill straight into the selected harness's edit submenu (Models / Effort),
  // the same jump the row's Edit affordance performs, so the chord lands on the
  // model list rather than the harness list. Falls back to the list when the
  // selected entry has no config to edit.
  useEffect(() => {
    if (!openNonce || openNonce === appliedOpenNonce.current) return;
    appliedOpenNonce.current = openNonce;
    if (disabled) return;
    pendingConfigAgentId.current = null;
    setFocusConfigAgentId(null);
    if (effectiveAgentId && hasSelectedConfig) {
      if (isMobile) {
        setConfigAgentId(effectiveAgentId);
        setMenuPage("config");
      } else if (open) {
        setFocusConfigAgentId(effectiveAgentId);
        setConfigAgentId(effectiveAgentId);
      } else {
        setFocusConfigAgentId(effectiveAgentId);
        pendingConfigAgentId.current = effectiveAgentId;
      }
    }
    changeOpen(true);
  }, [openNonce, disabled, effectiveAgentId, hasSelectedConfig, isMobile, open, changeOpen]);

  const renderEntry = (agent: AvailableAgent): ReactNode => {
    const active = !autoHarnessActive && agent.id === effectiveAgentId;
    const blurb = AGENT_PICKER_DESCRIPTIONS[agent.name];
    const details = active
      ? triggerDetails
          .map((detail) => compactModelTriggerLabel(detail.value))
          .filter((value) => value !== "Default" && value !== EFFORT_UNAVAILABLE_PLACEHOLDER)
          .join(" ")
      : "";
    const summary = details || entrySummaries?.[agent.id] || "Default";
    const editable = selectedConfigContent !== undefined && (isEntryConfigurable?.(agent) ?? true);
    const readiness = harnessReadinessOnHost(agent.harness, host);
    const blockedReason = blockedReasons?.get(agent.id);
    const unavailable =
      blockedReason !== undefined || (!readiness.selectable && readiness.fallbackRelevant);
    const warning =
      blockedReason !== undefined
        ? blockedReason.badge
        : harnessWarningBadgeText(readiness.reason, collapsedBadge);
    const warningMessage =
      blockedReason?.message ??
      harnessWarningMessage(agent.display_name, host?.name, readiness.reason, agent.harness);
    return (
      <HarnessPickerEntry
        key={agent.id}
        open={configAgentId === agent.id}
        onOpenChange={(next) => {
          if (next) {
            onSelectAgent(agent);
            setConfigAgentId(agent.id);
            if (isMobile) setMenuPage("config");
          } else {
            setConfigAgentId((current) => (current === agent.id ? null : current));
          }
        }}
        onSelect={() => onSelectAgent(agent)}
        configContent={active ? selectedConfigContent : null}
        focusConfig={focusConfigAgentId === agent.id}
        onConfigFocused={() => {
          setFocusConfigAgentId((current) => (current === agent.id ? null : current));
        }}
        testId={`new-chat-landing-agent-${agent.id}`}
        icon={<ComposerAgentIcon agent={agent} />}
        label={agent.display_name}
        summary={summary}
        description={blurb}
        active={active}
        editable={editable && !unavailable}
        isMobile={isMobile}
        disabled={unavailable}
        tooltip={unavailable ? warningMessage : undefined}
        tooltipTestId={unavailable ? `new-chat-landing-agent-tooltip-${agent.id}` : undefined}
        summaryTestId={`new-chat-landing-agent-summary-${agent.id}`}
        editTestId={`new-chat-landing-agent-config-${agent.id}`}
        warning={
          unavailable && (
            <span
              aria-label={warning}
              data-testid={`new-chat-landing-agent-warning-${agent.id}`}
              className="flex size-4 shrink-0 items-center justify-center text-amber-700 dark:text-amber-300"
            >
              <TriangleAlertIcon className="size-3.5" aria-hidden="true" />
            </span>
          )
        }
      />
    );
  };

  // Opt-in "hide unconfigured harnesses" filter (Settings › Appearance). When
  // on, drop harness rows that can't launch on the selected host. Fails open:
  // harnessUnconfiguredOnHost returns false with no host / no readiness map, so
  // nothing is hidden in those cases, and unrecognized harnesses stay visible.
  const hideUnconfigured = useMemo(() => readHideUnconfiguredHarnesses(), []);
  // Per-entry hides from Settings › Appearance; the selected entry is never
  // hidden, so a stored pick can't vanish from its own picker.
  const hiddenAgents = useHiddenPickerAgents();
  const isHiddenEntry = useCallback(
    (agent: AvailableAgent) => agent.id !== effectiveAgentId && hiddenAgents.has(agent.name),
    [hiddenAgents, effectiveAgentId],
  );
  const { readyHarnessEntries, moreHarnessEntries, hidOfferedHarness } = useMemo(() => {
    const ready: AvailableAgent[] = [];
    let more: AvailableAgent[] = [];
    let hidOffered = false;
    // Recorded during the split so the backfill below asks the same question
    // rather than restating it inverted.
    const unavailableIds = new Set<string>();
    for (const agent of harnessEntries) {
      const selected = agent.id === effectiveAgentId;
      const readiness = harnessReadinessOnHost(agent.harness, host);
      const unavailable = !readiness.selectable && readiness.fallbackRelevant;
      if (!selected && hideUnconfigured && unavailable) continue;
      // Readiness runs first, so this records only hides that removed an offered row.
      if (isHiddenEntry(agent)) {
        hidOffered = true;
        continue;
      }
      if (unavailable) unavailableIds.add(agent.id);
      const primary =
        PRIMARY_HARNESS_ORDER.includes(harnessOrderKey(agent)) || agent.id === promotedHarnessId;
      // Unavailable primaries demote to "Other..." — the main list stays
      // launch-ready; the selected harness always keeps its slot.
      if (primary && (selected || !unavailable)) {
        ready.push(agent);
      } else more.push(agent);
    }
    const rank = (agent: AvailableAgent, order: readonly string[]) => {
      const index = order.indexOf(harnessOrderKey(agent));
      return index < 0 ? order.length : index;
    };
    ready.sort(
      (first, second) => rank(first, PRIMARY_HARNESS_ORDER) - rank(second, PRIMARY_HARNESS_ORDER),
    );
    more.sort(
      (first, second) =>
        rank(first, SECONDARY_HARNESS_ORDER) - rank(second, SECONDARY_HARNESS_ORDER),
    );
    // No preferred harness survived: promote the best launchable ones inline.
    if (ready.length === 0) {
      const promoted = more
        .filter((agent) => !unavailableIds.has(agent.id))
        .slice(0, INLINE_HARNESS_FALLBACK);
      if (promoted.length > 0) {
        ready.push(...promoted);
        const promotedIds = new Set(promoted.map((agent) => agent.id));
        more = more.filter((agent) => !promotedIds.has(agent.id));
      }
    }
    return { readyHarnessEntries: ready, moreHarnessEntries: more, hidOfferedHarness: hidOffered };
  }, [harnessEntries, host, hideUnconfigured, isHiddenEntry, effectiveAgentId, promotedHarnessId]);
  // A curated list keeps the deployment's order but honours the same per-entry
  // hides and "hide unconfigured harnesses" preference as the grouped menu, with
  // the selected row always kept so the trigger's choice stays in the list.
  const visibleCuratedEntries = useMemo(() => {
    if (curatedEntries === undefined) return undefined;
    const harnessIds = new Set(harnessEntries.map((agent) => agent.id));
    return curatedEntries.filter((agent) => {
      if (isHiddenEntry(agent)) return false;
      if (agent.id === effectiveAgentId || !hideUnconfigured || !harnessIds.has(agent.id)) {
        return true;
      }
      const readiness = harnessReadinessOnHost(agent.harness, host);
      return readiness.selectable || !readiness.fallbackRelevant;
    });
  }, [curatedEntries, harnessEntries, hideUnconfigured, isHiddenEntry, effectiveAgentId, host]);
  // Why a curated list is empty, which is not always the deployment's doing:
  // a failed roster fetch and a harness this host lacks read differently.
  const curatedEmptyState = entriesFailed
    ? { title: "Agents could not be loaded.", detail: "Check your connection and try again." }
    : curatedEntries?.some(isHiddenEntry)
      ? {
          title: "Every entry is hidden.",
          detail: "Turn some back on in Settings, under Appearance.",
        }
      : {
          title: "No agents are available here.",
          detail:
            curatedEntries?.length === 0
              ? "This deployment limits which agents New Chat offers."
              : "The offered harnesses are not set up on this host and are hidden by your settings.",
        };
  // What a menu open prefetches sandbox support for: every harness row it shows.
  const prefetchIds = useMemo(
    () =>
      (visibleCuratedEntries ?? readyHarnessEntries)
        .filter((agent) => harnessEntries.some((entry) => entry.id === agent.id))
        .map((agent) => agent.id),
    [visibleCuratedEntries, readyHarnessEntries, harnessEntries],
  );
  const prefetchedOpenNonce = useRef<number | null>(null);
  useEffect(() => {
    if (!open) {
      prefetchedOpenNonce.current = null;
      return;
    }
    if (prefetchedOpenNonce.current === openNonce) return;
    prefetchedOpenNonce.current = openNonce;
    for (const agent of [...harnessEntries, ...agentEntries]) {
      void prefetchAvailableAgentDetails(agent, queryClient);
    }
    onPrefetchEntries?.(prefetchIds);
  }, [open, openNonce, harnessEntries, agentEntries, queryClient, onPrefetchEntries, prefetchIds]);
  const selectedOtherHarness = moreHarnessEntries.find((agent) => agent.id === effectiveAgentId);
  const otherHarnessLabel =
    selectedOtherHarness && !autoHarnessActive
      ? `Other... (${selectedOtherHarness.display_name})`
      : "Other...";

  // Split the agents group: built-in bundle agents (Polly / Debby) stay inline
  // in the main list; user-registered custom agents fold into an "Other..."
  // submenu so a long roster doesn't crowd out the recommended picks.
  const { builtins: bundleEntries, customs: customEntries } = useMemo(
    () => partitionAgentsByKind(agentEntries.filter((agent) => !isHiddenEntry(agent))),
    [agentEntries, isHiddenEntry],
  );

  // Curated deployments get one flat list in config order.
  const curated = curatedEntries !== undefined;

  // Existing custom / pending agents fold into an "Other..." submenu so a
  // long roster doesn't crowd the recommended picks. When there are none, the
  // submenu would hold only the create action — which is a poor place to
  // discover it — so we surface "Create custom agent" as a top-level row
  // instead (see below). The submenu therefore renders only when there is at
  // least one custom / pending agent to group.
  const hasCustomAgents = customEntries.length > 0 || pendingAgent != null;
  // "Create custom agent" is reachable on any non-sandbox target (a managed
  // sandbox has no create path for an uploaded bundle), unless the embedder
  // opts out (it has no create flow to route the action to).
  const canCreateAgent = !sandboxSelected && allowCreateCustomAgent;
  const createAgentItem = canCreateAgent ? (
    <DropdownMenuItem
      data-testid="new-chat-landing-create-agent"
      onSelect={onCreateCustomAgent}
      className="mobile-touch-target text-muted-foreground"
    >
      <PlusIcon className="size-3.5" />
      Create custom agent
    </DropdownMenuItem>
  ) : null;
  const hasCustomGroup = hasCustomAgents || canCreateAgent;
  // Shared body for the custom-agents submenu (desktop flyout + mobile page):
  // the custom agents, the pending upload, and the create action.
  const customAgentsBody = (
    <>
      {customEntries.map(renderEntry)}
      {pendingAgent && (
        <DropdownMenuItem
          key={pendingAgentId}
          data-testid="new-chat-landing-agent-pending"
          data-active={effectiveAgentId === pendingAgentId ? "true" : undefined}
          onSelect={onSelectPending}
          className="mobile-touch-target items-start data-[active=true]:bg-muted data-[active=true]:text-foreground dark:data-[active=true]:bg-muted/50"
        >
          <div className="flex min-w-0 flex-1 items-baseline gap-2.5">
            <span className="truncate">{pendingAgent.name}</span>
            <span className="truncate text-sm text-muted-foreground/70">Custom</span>
          </div>
        </DropdownMenuItem>
      )}
      {canCreateAgent && (
        <>
          {hasCustomAgents && <DropdownMenuSeparator />}
          {createAgentItem}
        </>
      )}
    </>
  );
  // Nothing is left to pick and the per-entry hides removed at least one row,
  // so point at Settings ("Create custom agent" may still render).
  const allEntriesHidden =
    (hidOfferedHarness || agentEntries.some(isHiddenEntry)) &&
    !autoHarnessAvailable &&
    readyHarnessEntries.length === 0 &&
    moreHarnessEntries.length === 0 &&
    bundleEntries.length === 0 &&
    customEntries.length === 0 &&
    pendingAgent == null;
  const showMore = isMobile && menuPage === "more" && moreHarnessEntries.length > 0;
  const showCustom = isMobile && menuPage === "custom" && hasCustomGroup;
  const showConfig = isMobile && menuPage === "config" && selectedConfigContent != null;
  // If the open page's group disappears (or the viewport grows to desktop),
  // fall back to the main list so a reopened menu never lands on an empty page.
  useEffect(() => {
    if (menuPage === "more" && !showMore) setMenuPage(null);
    if (menuPage === "custom" && !showCustom) setMenuPage(null);
    if (menuPage === "config" && !showConfig) setMenuPage(null);
  }, [menuPage, showMore, showCustom, showConfig]);

  // Structured rows (bold keys, like the session composer's pill) win over
  // prose; either renders as a real tooltip surface, never the unstyled
  // native `title` hover.
  const triggerTooltipContent = selectedWarningMessage ? (
    <span className="text-xs leading-5 text-popover-foreground">{selectedWarningMessage}</span>
  ) : triggerTooltipRows?.length ? (
    <ComposerConfigTooltipRows rows={triggerTooltipRows} />
  ) : (
    triggerTooltip || null
  );

  if (previewOnly && cachedPreview === null) {
    return (
      <NewChatPickerLoading
        label="Loading session configuration"
        testId="new-chat-landing-picker-loading"
        className={appearance === "header" ? "size-11 justify-center" : undefined}
      />
    );
  }

  return (
    <HarnessPicker
      modal={dropdownModal}
      cyclePreview={cyclePreview}
      onDismissCyclePreview={onDismissCyclePreview}
      open={open}
      onOpenChange={changeOpen}
      trigger={{
        appearance,
        disabled:
          disabled || disabledLabel !== undefined || previewOnly || (!hasAgents && !curated),
        "aria-busy": loading || undefined,
        label: disabledLabel ?? visibleCachedPreview?.label ?? triggerAccessibleName,
        agent: disabledLabel === undefined ? visibleAgentText : undefined,
        model: disabledLabel ?? visibleCachedPreview?.model ?? triggerText,
        effort:
          disabledLabel === undefined
            ? (visibleCachedPreview?.effort ?? triggerSecondaryText)
            : undefined,
        icon:
          disabledLabel !== undefined ? (
            appearance === "header" ? (
              (triggerIcon ?? <WandSparklesIcon className="size-5" aria-hidden="true" />)
            ) : undefined
          ) : selectedUnavailable ? (
            <span
              className={cn(
                "flex shrink-0 items-center justify-center text-amber-700 dark:text-amber-300",
                appearance === "header" ? "size-5" : "size-4",
              )}
              data-testid="new-chat-landing-agent-warning"
            >
              <TriangleAlertIcon className="size-3.5" aria-hidden="true" />
            </span>
          ) : visibleCachedPreview ? (
            <span
              className={cn(
                "flex shrink-0 items-center justify-center",
                appearance === "header" ? "size-5" : "size-4",
              )}
              data-testid="new-chat-landing-agent-icon"
            >
              {visibleCachedPreview.smartRouting ? (
                <WandSparklesIcon
                  className={appearance === "header" ? "size-5" : "size-4"}
                  aria-hidden="true"
                />
              ) : (
                <ComposerAgentIcon
                  agent={visibleCachedPreview.agent}
                  className={appearance === "header" ? "size-5" : undefined}
                />
              )}
            </span>
          ) : (
            triggerIcon
          ),
        className: cn(
          triggerClassName,
          (loading || disabledLabel !== undefined) && "disabled:opacity-100",
        ),
        labelClassName: triggerLabelClassName,
        testIdPrefix: "new-chat-landing",
        "data-testid": "new-chat-landing-agent-select",
      }}
      // The shortcut row joins the content only when there is a shortcut, so a picker
      // with neither keeps no tooltip.
      tooltip={
        disabledLabel === undefined && shortcutKeys ? (
          <>
            {visibleCachedPreview?.label ?? triggerTooltipContent}
            <span className="flex items-center gap-2 pt-1 text-muted-foreground">
              Open model picker
              <CompactShortcutKeys keys={shortcutKeys} />
            </span>
          </>
        ) : (
          (disabledLabel ?? visibleCachedPreview?.label ?? triggerTooltipContent)
        )
      }
      tooltipTestId="new-chat-landing-agent-tooltip"
      tooltipVariant="session-info"
      contentAlign={contentAlign}
      contentSide="bottom"
      contentSideOffset={6}
      contentClassName={cn(showConfig && "composer-agent-config-menu", contentClassName)}
      configOpen={configAgentId !== null}
      onInitialSelectionFocus={
        focusConfigAgentId === null
          ? undefined
          : () => {
              const agentId = pendingConfigAgentId.current;
              if (!agentId) return;
              pendingConfigAgentId.current = null;
              setConfigAgentId(agentId);
            }
      }
    >
      {showConfig ? (
        <HarnessPickerConfigPage
          backTestId="new-chat-landing-page-back"
          onBack={() => setMenuPage(null)}
        >
          {selectedConfigContent}
        </HarnessPickerConfigPage>
      ) : showMore ? (
        // Mobile drill-in page for the remaining harnesses.
        <div className="animate-in fade-in-0 slide-in-from-right-2 duration-150">
          <DropdownMenuItem
            data-testid="new-chat-landing-page-back"
            onSelect={(e) => {
              e.preventDefault();
              setMenuPage(null);
            }}
            className="mobile-touch-target items-center font-medium"
          >
            <ChevronLeftIcon className="size-4 shrink-0 opacity-70" />
            <span className="truncate">Other...</span>
          </DropdownMenuItem>
          <DropdownMenuSeparator />
          {moreHarnessEntries.map(renderEntry)}
        </div>
      ) : showCustom ? (
        // Mobile drill-in page for custom agents.
        <div className="animate-in fade-in-0 slide-in-from-right-2 duration-150">
          <DropdownMenuItem
            data-testid="new-chat-landing-page-back"
            onSelect={(e) => {
              e.preventDefault();
              setMenuPage(null);
            }}
            className="mobile-touch-target items-center font-medium"
          >
            <ChevronLeftIcon className="size-4 shrink-0 opacity-70" />
            <span className="truncate">Other</span>
          </DropdownMenuItem>
          <DropdownMenuSeparator />
          {customAgentsBody}
        </div>
      ) : curated ? (
        // One flat list: the agents this deployment offers, in its order.
        <div data-testid="new-chat-landing-curated">
          {visibleCuratedEntries?.length === 0 ? (
            <div
              data-testid="new-chat-landing-no-agents"
              role="status"
              // The menu is whitespace-nowrap; this copy is a sentence and has to wrap.
              className="px-2 py-3 text-ui whitespace-normal text-muted-foreground"
            >
              {curatedEmptyState.title}
              <div className="text-xs leading-4">{curatedEmptyState.detail}</div>
            </div>
          ) : (
            visibleCuratedEntries?.map(renderEntry)
          )}
        </div>
      ) : allEntriesHidden ? (
        <>
          <div
            data-testid="new-chat-landing-all-hidden"
            role="status"
            className="px-2 py-3 text-ui whitespace-normal text-muted-foreground"
          >
            Every entry is hidden.
            <div className="text-xs leading-4">
              Turn some back on in Settings, under Appearance.
            </div>
          </div>
          {createAgentItem}
        </>
      ) : (
        <>
          {/* Smart Routing sits in its own unlabeled group above the
            harnesses: it routes over them rather than being one of them. */}
          {autoHarnessAvailable && (
            <>
              <DropdownMenuItem
                data-testid="new-chat-landing-harness-smart-routing"
                data-active={autoHarnessActive ? "true" : undefined}
                onSelect={() => {
                  if (!autoHarnessAvailable) return;
                  onSelectAutoHarness?.();
                }}
                className="mobile-touch-target group/routing items-center text-13 data-[active=true]:bg-muted data-[active=true]:text-foreground dark:data-[active=true]:bg-muted/50"
              >
                <WandSparklesIcon className="size-4" aria-hidden="true" />
                <span
                  data-harness-menu-choice-label=""
                  className="min-w-0 flex-1 truncate text-left"
                >
                  {SMART_ROUTING_LABEL}
                </span>
                <span className="min-w-0 truncate text-right text-xs text-muted-foreground opacity-0 group-hover/routing:opacity-100 group-focus/routing:opacity-100">
                  Harness + model
                </span>
              </DropdownMenuItem>
              <DropdownMenuSeparator />
            </>
          )}
          {/* Primary harnesses and the selected harness stay inline;
            the remaining harnesses fold into Other. */}
          {(readyHarnessEntries.length > 0 || moreHarnessEntries.length > 0) && (
            <>
              <PickerSectionHeader>Harnesses</PickerSectionHeader>
              {readyHarnessEntries.map(renderEntry)}
              {moreHarnessEntries.length > 0 &&
                (isMobile ? (
                  // Touch: drill into a "More" page in place (with Back).
                  <DropdownMenuItem
                    data-testid="new-chat-landing-harness-more"
                    onSelect={(e) => {
                      e.preventDefault();
                      onPrefetchEntries?.(moreHarnessEntries.map((agent) => agent.id));
                      setMenuPage("more");
                    }}
                    className="mobile-touch-target items-center"
                  >
                    <HarnessMenuNavigationLabel>{otherHarnessLabel}</HarnessMenuNavigationLabel>
                    <ChevronRightIcon className="size-4 shrink-0 text-muted-foreground/70" />
                  </DropdownMenuItem>
                ) : (
                  // Desktop: hover flyout submenu.
                  <DropdownMenuSub
                    onOpenChange={(next) => {
                      if (next) onPrefetchEntries?.(moreHarnessEntries.map((agent) => agent.id));
                    }}
                  >
                    <DropdownMenuSubTrigger
                      data-testid="new-chat-landing-harness-more"
                      className="mobile-touch-target cursor-pointer items-center"
                      onPointerLeave={(event) => {
                        const target = event.relatedTarget;
                        if (
                          target instanceof Element &&
                          target.closest('[role="menu"]')?.getAttribute("aria-labelledby") ===
                            event.currentTarget.id
                        ) {
                          event.preventDefault();
                        }
                      }}
                    >
                      <HarnessMenuNavigationLabel>{otherHarnessLabel}</HarnessMenuNavigationLabel>
                    </DropdownMenuSubTrigger>
                    <HarnessPickerSubContent
                      sideOffset={-4}
                      className="composer-agent-menu max-h-[var(--radix-dropdown-menu-content-available-height)] w-[17.5rem] min-w-0 max-w-[calc(100vw-2rem)] overflow-y-auto p-2"
                    >
                      {moreHarnessEntries.map(renderEntry)}
                    </HarnessPickerSubContent>
                  </DropdownMenuSub>
                ))}
              {/* Only when something follows it. A trimmed deployment can have
                no bundle agents and no custom group, and a rule closing the
                menu with nothing under it is the same leftover the Agents
                header below avoids. */}
              {(bundleEntries.length > 0 || hasCustomGroup) && <DropdownMenuSeparator />}
            </>
          )}
          {/* Agents group — bundle agents inline; header only when the group
            has content, like "Harnesses" above. */}
          {(bundleEntries.length > 0 || hasCustomGroup) && (
            <PickerSectionHeader>Agents</PickerSectionHeader>
          )}
          {bundleEntries.map(renderEntry)}
          {/* Existing custom agents fold into an "Other..." submenu (with
            the pending upload and the create action). With no custom agents the
            submenu would hold only "Create custom agent", so we surface that as
            a top-level row instead — otherwise creation is invisible on a fresh
            server. A managed sandbox has no create path, so neither appears. */}
          {hasCustomGroup &&
            (isMobile ? (
              // Touch: drill into the custom-agent page in place (with Back).
              <DropdownMenuItem
                data-testid="new-chat-landing-custom-agents"
                onSelect={(e) => {
                  e.preventDefault();
                  setMenuPage("custom");
                }}
                className="mobile-touch-target items-center"
              >
                <HarnessMenuNavigationLabel>Other...</HarnessMenuNavigationLabel>
                <ChevronRightIcon className="size-4 shrink-0 text-muted-foreground/70" />
              </DropdownMenuItem>
            ) : (
              // Desktop: hover flyout submenu.
              <DropdownMenuSub>
                <DropdownMenuSubTrigger
                  data-testid="new-chat-landing-custom-agents"
                  className="mobile-touch-target cursor-pointer items-center"
                >
                  <HarnessMenuNavigationLabel>Other...</HarnessMenuNavigationLabel>
                </DropdownMenuSubTrigger>
                <HarnessPickerSubContent
                  sideOffset={-4}
                  className="composer-agent-menu max-h-[var(--radix-dropdown-menu-content-available-height)] w-[17.5rem] min-w-0 max-w-[calc(100vw-2rem)] overflow-y-auto p-2"
                >
                  {customAgentsBody}
                </HarnessPickerSubContent>
              </DropdownMenuSub>
            ))}
          {/* No custom agents to group: surface the create action directly so
            it stays discoverable instead of hiding behind an empty submenu. */}
          {!hasCustomGroup && createAgentItem}
        </>
      )}
    </HarnessPicker>
  );
}

// Drafts survive navigation within this page load, with one slot per source; a
// refresh keeps only the text and its tags. Successful creation clears only its slot.
export interface LandingDraft {
  /** Parked when a link or idea fills the composer; kept in step with edits. */
  fromLink?: boolean;
  /**
   * The space whose start message a link put in this draft. A link from anywhere else, or a
   * copied message, replaces the text and clears it.
   */
  spaceId?: string;
  mcpRegistryServices: string[];
  // `?project=` context the draft was composed under ("" = plain visit).
  // A draft restored under a DIFFERENT project only brings back its text and
  // attachments — the agent/host/workspace slots are discarded so the new
  // project's stored defaults win (the prefill writes are fill-empty-only).
  project: string;
  message: string;
  files: File[];
  /** Files and sessions tagged with "@" in ``message``. */
  mentions?: TaggedMentions;
  pickedAgentId: string | null;
  selectedHostId: string | null;
  sandboxSelected: boolean;
  sandboxProvider: string | null;
  sandboxProfile: SandboxProfileSelection | null;
  sandboxRepoSelections: LastSandboxRepo[];
  workspace: string;
  branchName: string;
  autoSeededBranch: string;
  permissionMode: string;
  approvalMode: string;
  bypassSandbox: boolean;
  codexPlanMode: boolean;
  cursorExecMode: string;
  agySkipMode: string;
  devinPermissionMode: string;
  pickedHarness: string | null;
  pickedModel: string;
  pickedEffort: string;
  costControlMode: CostControlMode;
  // Whether the agent / workspace slots still hold an untouched project-config
  // seed (drives the create's field omission). Parked so a same-project detour
  // neither turns an untouched seed into an "explicit" value nor the reverse.
  agentFromConfig: boolean;
  workspaceFromConfig: boolean;
}

const LANDING_IMPORT_DISMISSED_STORAGE_KEY = "omnigent:landing-import-dismissed";
export interface LandingDraftState {
  draft: LandingDraft | null;
  /** Reuse a successful project create if session creation needs another attempt. */
  createdProject?: { id: string; name: string; projectsUpdatedAt: number };
  revision: number;
  nestedProvisional?: ReturnType<typeof newTempConversation>;
  /** The composer whose text the stored draft holds; a failed create stores only into its own. */
  storedBy?: symbol;
  /** Who a prompt kept before the viewer was known belongs to; nobody else stores its text. */
  keptPromptOwner?: string;
}

function writeLandingDraft(state: LandingDraftState, draft: LandingDraft | null): void {
  state.draft = draft;
  state.revision += 1;
}

// Test-only: clears the preserved landing draft so each case starts from a
// clean module state (the draft is module-scoped and survives unmount by
// design, which would otherwise leak between tests).
export function resetLandingDraft(): void {
  landingDrafts.clear();
  submittedKeptPromptIds.clear();
  waitingDraftStores.clear();
}

// An embedding host can remount or reload the page right after the composer
// strips `?prompt=`, and a remount renders before the old composer parks its
// draft, so the consumed prompt is parked at once and kept briefly here.
const LINKED_PROMPT_TTL_MS = 60_000;

// Kept prompts whose create is in flight in this document: another composer
// must not restore them, but a failed create hands them back (and a reload
// starts with an empty set, so recovery still works).
const submittedKeptPromptIds = new Set<string>();

interface KeptLinkedPrompt {
  /** Identifies this consumption; `at` only drives expiry. */
  id: string;
  text: string;
  at: number;
}

// Scoped to the server and composer (sibling partition); nothing is kept
// without a server identity. A known viewer mismatch drops it, but identity
// resolves after first render, so an unknown viewer is not tied to it.
function linkedPromptStorageKey(siblingSourceId: string | null): string | null {
  const server = getOmnigentServerIdentity();
  return server === null
    ? null
    : `omnigent:linked-prompt:${JSON.stringify([server, siblingSourceId])}`;
}

function keepLinkedPrompt(siblingSourceId: string | null, text: string): KeptLinkedPrompt | null {
  const key = linkedPromptStorageKey(siblingSourceId);
  if (key === null) return null;
  const kept = {
    id: `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`,
    text,
    at: Date.now(),
  };
  try {
    sessionStorage.setItem(key, JSON.stringify({ ...kept, user: getCurrentUserId() }));
  } catch {
    // Nothing was kept for this prompt, and an older one must not outlive it.
    try {
      sessionStorage.removeItem(key);
    } catch {
      // Storage is unusable; only the reload case is lost.
    }
    return null;
  }
  return kept;
}

function parseKeptLinkedPrompt(raw: string | null): (KeptLinkedPrompt & { user?: unknown }) | null {
  if (raw === null) return null;
  const kept: unknown = JSON.parse(raw);
  return typeof kept === "object" &&
    kept !== null &&
    "id" in kept &&
    "text" in kept &&
    "at" in kept &&
    typeof kept.id === "string" &&
    typeof kept.text === "string" &&
    typeof kept.at === "number"
    ? { id: kept.id, text: kept.text, at: kept.at, user: "user" in kept ? kept.user : undefined }
    : null;
}

function readKeptLinkedPrompt(
  siblingSourceId: string | null,
): (KeptLinkedPrompt & { user?: unknown }) | null {
  const key = linkedPromptStorageKey(siblingSourceId);
  if (key === null) return null;
  try {
    const raw = sessionStorage.getItem(key);
    if (raw === null) return null;
    const kept = parseKeptLinkedPrompt(raw);
    const viewer = getCurrentUserId();
    if (
      kept !== null &&
      kept.text.trim() !== "" &&
      Date.now() - kept.at < LINKED_PROMPT_TTL_MS &&
      !(viewer !== null && typeof kept.user === "string" && kept.user !== viewer)
    ) {
      return submittedKeptPromptIds.has(kept.id) ? null : kept;
    }
    sessionStorage.removeItem(key);
  } catch {
    // Unreadable storage means there is nothing to restore.
  }
  return null;
}

/** Forget the kept prompt; with `owned`, only if it is still that record. */
function forgetKeptLinkedPrompt(
  siblingSourceId: string | null,
  owned: KeptLinkedPrompt | null,
): void {
  const key = linkedPromptStorageKey(siblingSourceId);
  if (key === null) return;
  try {
    if (owned !== null) {
      const stored = parseKeptLinkedPrompt(sessionStorage.getItem(key));
      if (stored === null || stored.id !== owned.id) return;
    }
    sessionStorage.removeItem(key);
  } catch {
    // Nothing was kept.
  }
}

type StoredLandingDraft = Pick<LandingDraft, "message" | "mentions">;

// Scoped to the server, viewer and composer; nothing is stored or read until the viewer is known.
function landingDraftStorageKey(
  siblingSourceId: string | null,
  viewer: string | null,
): string | null {
  const server = getOmnigentServerIdentity();
  return server === null || viewer === null
    ? null
    : `omnigent:new-session-draft:${JSON.stringify([server, viewer, siblingSourceId])}`;
}

// A write made before the viewer is known applies once identity resolves; a later one replaces it.
const waitingDraftStores = new Map<string | null, StoredLandingDraft | null>();

/** Keep unsent text and its tags for a reload, which never parks the draft; `null` forgets them. */
function storeLandingDraft(
  siblingSourceId: string | null,
  viewer: string | null,
  draft: StoredLandingDraft | null,
): void {
  if (viewer === null) {
    if (!waitingDraftStores.has(siblingSourceId)) {
      void resolveIdentity().then((resolved) => {
        if (!waitingDraftStores.has(siblingSourceId)) return;
        const waiting = waitingDraftStores.get(siblingSourceId) ?? null;
        waitingDraftStores.delete(siblingSourceId);
        if (resolved !== null) storeLandingDraft(siblingSourceId, resolved, waiting);
      });
    }
    waitingDraftStores.set(siblingSourceId, draft);
    return;
  }
  waitingDraftStores.delete(siblingSourceId);
  const owner = landingDrafts.get(siblingSourceId)?.keptPromptOwner;
  const key = landingDraftStorageKey(siblingSourceId, viewer);
  if (key === null || (draft !== null && owner !== undefined && owner !== viewer)) return;
  try {
    if (draft === null || draft.message.trim() === "") {
      sessionStorage.removeItem(key);
      return;
    }
    const mentions = readTaggedMentions(draft.mentions);
    sessionStorage.setItem(key, JSON.stringify({ message: draft.message, mentions }));
  } catch {
    // An older draft must not outlive the text that failed to store.
    try {
      sessionStorage.removeItem(key);
    } catch {
      // Storage is unusable; only the reload case is lost.
    }
  }
}

function readStoredLandingDraft(
  siblingSourceId: string | null,
  viewer: string | null,
): StoredLandingDraft | null {
  const key = landingDraftStorageKey(siblingSourceId, viewer);
  if (key === null) return null;
  try {
    const raw = sessionStorage.getItem(key);
    if (raw === null) return null;
    const stored: unknown = JSON.parse(raw);
    if (
      typeof stored === "object" &&
      stored !== null &&
      "message" in stored &&
      typeof stored.message === "string"
    ) {
      return {
        message: stored.message,
        mentions: readTaggedMentions("mentions" in stored ? stored.mentions : undefined),
      };
    }
    sessionStorage.removeItem(key);
  } catch {
    // Unreadable storage means there is nothing to restore.
  }
  return null;
}

function NewChatWorkspaceControls({ children }: { children: ReactNode }) {
  const isMobile = useIsMobileViewport();
  if (!isMobile) return children;
  return (
    <fieldset className="new-chat-workspace-controls relative isolate z-30 min-w-0 max-w-full self-center rounded-[20px] [--omni-glass-drop-shadow:0_0_#0000]">
      <OmniGlassSurface borderRadius={20} className="-z-10" />
      {children}
    </fieldset>
  );
}

/**
 * `projectName` scopes the composer to a project, as `?project=` does, for the
 * project home's floating composer; `onSessionStarted` hides it after a start.
 */
export function NewChatLandingScreen({
  projectName,
  onSessionStarted,
  onClose,
}: { projectName?: string; onSessionStarted?: () => void; onClose?: () => void } = {}) {
  const floating = useComposerPresentation().kind === "floating";
  const [params] = useSearchParams();
  const navigate = useNavigate();
  const siblingSourceId = params.get("sibling");
  const info = useServerInfo();
  const supportsNested = info !== "loading" && info.sibling_sessions === true;
  const source = useQuery({
    queryKey: ["sibling-source", siblingSourceId],
    queryFn: () => getSessionSlim(siblingSourceId!),
    enabled: siblingSourceId !== null && supportsNested,
  });
  if (siblingSourceId && info !== "loading" && !supportsNested)
    return (
      <div role="alert" className="p-6">
        Nested agents are not available on this server.
      </div>
    );
  if (siblingSourceId && source.isPending)
    return (
      <div role="status" className="p-6">
        Loading source session…
      </div>
    );
  if (siblingSourceId && source.isError)
    return (
      <div role="alert" className="space-y-3 p-6">
        <p>Source session is unavailable.</p>
        <Button
          variant="outline"
          onClick={() => {
            const draft = landingDrafts.get(siblingSourceId)?.draft;
            navigate(draft ? newSessionLocation(draft.message, draft.files) : "/");
          }}
        >
          Continue in a new session
        </Button>
      </div>
    );
  const content = (
    <NewChatLandingContent
      key={siblingSourceId ?? "standalone"}
      siblingSourceId={siblingSourceId}
      siblingSource={source.data}
      projectHomeName={projectName}
      onSessionStarted={onSessionStarted}
      onClose={onClose}
    />
  );
  // The panel is a desktop window narrower than the mobile breakpoint by design.
  return floating ? (
    <DesktopWindowContext.Provider value>{content}</DesktopWindowContext.Provider>
  ) : (
    content
  );
}

/** Stands in for the custom agent a draft is still creating. */
const PENDING_AGENT_ID = "__pending_custom_agent__";

function NewChatLandingContent({
  siblingSourceId,
  siblingSource,
  projectHomeName,
  onSessionStarted,
  onClose,
}: {
  siblingSourceId: string | null;
  siblingSource?: Awaited<ReturnType<typeof getSessionSlim>>;
  projectHomeName?: string;
  onSessionStarted?: () => void;
  onClose?: () => void;
}) {
  const [draftState] = useState<LandingDraftState>(() => {
    const state = landingDrafts.get(siblingSourceId) ?? { draft: null, revision: 0 };
    landingDrafts.set(siblingSourceId, state);
    return state;
  });
  const landingDraft = draftState.draft;
  const navigate = useNavigate();
  const replaceSearchParams = useReplaceSearchParams();
  const [searchParams] = useSearchParams();
  const linkedPrompt = searchParams.get("prompt");
  // Text to add after the message already here (a space's later Reply); without one, the prompt.
  const linkedAppend = searchParams.get(PROMPT_APPEND_PARAM);
  const handoffToken = searchParams.get(NEW_SESSION_HANDOFF_PARAM);
  // A copied message replaces the whole draft, even with no text or files. Read
  // once: the link effect below releases the token.
  const [handoff] = useState(() => peekNewSessionHandoff(handoffToken));
  const queryClient = useQueryClient();
  const isMobileViewport = useIsMobileViewport();
  const preventsKeyboardSubmit = isMobileViewport;
  // The floating New Agent panel renders this same screen with its own chrome.
  const presentation = useComposerPresentation();
  const floating = presentation.kind === "floating" ? presentation : null;
  const openAppPage = (page: ComposerAppPage) =>
    floating ? floating.openAppPage(page) : navigate(page);
  const [savedSubmitWithModEnter] = useState(() => readSubmitWithModEnter());
  // A panel prompt is often drafted across lines, so only ⌘↵ sends there.
  const submitWithModEnter = floating !== null || savedSubmitWithModEnter;
  // Single send-telemetry point (see handleCreate). Emitting there rather than
  // via the Start button's componentId covers Enter-key sends too, which never
  // submit the form and would otherwise bypass the Button entirely.
  const { trackClick } = useOmnigentAnalytics();
  const heading = useHeading();
  const branding = useBranding();
  const poweredBy = usePoweredBy();
  const serverUrl = getCliServerUrl();

  // Project driving this visit: the project home's, or the `?project=` param the
  // sidebar's per-project "new session" button lands with. Empty otherwise.
  const projectParam = projectHomeName ?? searchParams.get("project") ?? "";
  // The project home keeps its board in view, so starting a session stays put.
  const onProjectHome = projectHomeName !== undefined;
  const [cacheUser, setCacheUser] = useState(getCurrentUserId);
  useEffect(() => {
    if (cacheUser !== null) return;
    let cancelled = false;
    // Share the boot identity probe; never read another account's preview.
    void resolveIdentity().then((user) => {
      if (!cancelled) setCacheUser(user);
    });
    return () => {
      cancelled = true;
    };
  }, [cacheUser]);
  const pickerCacheKey = getNewChatPickerCacheKey(
    siblingSourceId ? `sibling:${siblingSourceId}` : projectParam,
    cacheUser,
  );
  // Snapshot once per scope: editing a cached menu changes the saved preferences.
  const cachedPickerOptions = useMemo(
    () => readNewChatPickerOptionsCache(pickerCacheKey),
    [pickerCacheKey],
  );
  // Project prefill source: a project-driven visit seeds the composer from the
  // project's stored defaults, overlaid with its last start (localStorage).
  // `?project=` carries the project NAME, so resolve it to the first-class id
  // the config endpoint needs. Resolve before the agent catalog below so the
  // configured agent can be pinned into discovery.
  const {
    data: projectList,
    isLoading: projectListLoading,
    dataUpdatedAt: projectsUpdatedAt = 0,
  } = useProjects();
  useEffect(() => {
    const retained = draftState.createdProject;
    if (!retained) return;
    const removed =
      projectsUpdatedAt > retained.projectsUpdatedAt &&
      Array.isArray(projectList) &&
      !projectList.some((project) => project.id === retained.id);
    if (retained.name !== projectParam || removed) draftState.createdProject = undefined;
  }, [draftState, projectParam, projectList, projectsUpdatedAt]);
  const resolvedProject = useProjectNameResolution(projectParam, projectList);
  const configProjectId = projectParam !== "" ? (resolvedProject?.id ?? null) : null;
  const { data: storedProjectConfig, isLoading: projectConfigLoading } =
    useProjectConfig(configProjectId);
  // The project's last start wins until its stored defaults are saved after it;
  // a Project settings save clears it, so re-read it then.
  const [launchClears, setLaunchClears] = useState(0);
  useEffect(() => onProjectLaunchDefaultsCleared(() => setLaunchClears((count) => count + 1)), []);
  const projectLaunch = useMemo(() => {
    void launchClears;
    return configProjectId === null || projectConfigLoading
      ? null
      : readProjectLaunchDefaults(configProjectId, storedProjectConfig ?? {});
  }, [configProjectId, projectConfigLoading, storedProjectConfig, launchClears]);
  // Option keys picked per harness during this visit. A pick also updates the
  // app-global memory, so those keys keep coming from there.
  const pickedOptionKeysRef = useRef(new Map<string, Set<string>>());
  // The options the last start's harness launched with outrank the app-global
  // per-harness memory for that harness, except keys picked during this visit.
  const readRememberedHarnessOptions = useCallback(
    (harness: string | null | undefined): HarnessOptions => {
      const remembered = readHarnessOptions(harness);
      if (harness == null || projectLaunch?.harness !== harness) return remembered;
      const picked = pickedOptionKeysRef.current.get(harness);
      const launched = Object.entries(projectLaunch.harnessOptions ?? {}).filter(
        ([key]) => !picked?.has(key),
      );
      return { ...remembered, ...Object.fromEntries(launched) };
    },
    [projectLaunch],
  );
  // Normalize into the machine's shape. `undefined` = still loading (the machine
  // waits so a generic default can't win the race); `{}` = nothing to wait for
  // (plain visit or empty config), so it settles
  // immediately and the generic defaults take over.
  const prefillConfig = useMemo<ProjectPrefillConfig | undefined>(() => {
    // A project-scoped visit must resolve name → id via the projects list
    // before we know whether there's a config to read — until it loads, the id
    // is falsely null, so wait rather than settle prematurely.
    if (projectParam !== "" && projectListLoading) return undefined;
    if (configProjectId !== null && projectConfigLoading) return undefined;
    const c = storedProjectConfig;
    const stored: ProjectPrefillConfig = c
      ? {
          hostId: c.host_id,
          workspace: c.workspace,
          agentId: c.agent_id,
          useWorktree: c.use_worktree,
          model: c.model,
          effort: c.effort,
          sandboxProvider: c.sandbox_provider,
          repository: projectRepository(c.repository),
        }
      : {};
    return withProjectLaunchDefaults(stored, projectLaunch);
  }, [
    projectParam,
    projectListLoading,
    configProjectId,
    projectConfigLoading,
    storedProjectConfig,
    projectLaunch,
  ]);

  // The remembered agent a visit seeds from, read per visit (mount and project reset)
  // rather than per render, so the lookup pins and the selection share one source and
  // another tab's later pick doesn't change which agent this visit waits on.
  const [rememberedAgentId, setRememberedAgentId] = useState(readLastAgentId);
  // Preserve a configured agent through name deduplication when it is in the
  // catalog or first 30 Mine sessions. Templates render while Mine is loading.
  // The draft's selection this visit restored; a project reset discards it with the pick.
  const [restoredPickedAgentId, setRestoredPickedAgentId] = useState(() =>
    landingDraft?.project === projectParam ? landingDraft.pickedAgentId : null,
  );
  const {
    data: agents,
    isLoading: agentsLoading,
    isError: agentsError,
    isPlaceholderData: agentsAreCatalogOnly,
    pinnedAgentsResolved,
    pinnedAgentStatus,
  } = useAvailableAgents({
    pinnedAgentIds: [
      prefillConfig?.agentId,
      prefillConfig?.launchAgentId,
      rememberedAgentId,
      // Only a draft this visit restores; another project's selection is discarded.
      restoredPickedAgentId,
    ].filter((id): id is string => id != null && id !== "" && id !== PENDING_AGENT_ID),
  });
  // Wait only for the highest-priority unresolved choice, skipping absent hints. An absent
  // explicit project agent remains unavailable instead of being replaced.
  const startingAgentIds = [
    restoredPickedAgentId,
    prefillConfig?.launchAgentId,
    prefillConfig?.agentId,
    rememberedAgentId,
  ].filter((id): id is string => id != null && id.trim() !== "" && id !== PENDING_AGENT_ID);
  const startingAgentStatus = startingAgentIds
    .map((id) => ({ id, status: pinnedAgentStatus?.[id] }))
    .find(({ id, status }) => status !== "absent" || id === prefillConfig?.agentId)?.status;
  const hasStartingAgent = startingAgentIds.length > 0;
  const agentsArePlaceholder = hasStartingAgent
    ? startingAgentStatus === "pending"
    : agentsAreCatalogOnly && !pinnedAgentsResolved;
  const info = useServerInfo();
  // refetchOnFocus: returning from a terminal `omni setup` must clear the
  // readiness badge even if the live push was missed while the tab was hidden.
  const {
    data: destinationHosts,
    isLoading: hostsLoading,
    isError: hostsError,
  } = useHosts({ refetchOnFocus: true, sourceHostId: siblingSource?.hostId });
  const { data: liveSiblingDestinations } = useSiblingSessionDestinations(
    !!siblingSourceId && info !== "loading" && info.sibling_sessions === true,
  );
  const siblingDestinationPolicy =
    liveSiblingDestinations ??
    (info !== "loading" ? (info.sibling_session_destinations ?? "any_host") : "current_host");
  const bundleWorkspacesSupported = info !== "loading" && info.session_bundle_workspaces === true;
  const siblingMayUseOtherHosts = !siblingSourceId || siblingDestinationPolicy === "any_host";
  const hosts = useMemo(
    () =>
      siblingSourceId && siblingDestinationPolicy !== "any_host"
        ? destinationHosts?.filter((host) => host.host_id === siblingSource?.hostId)
        : destinationHosts,
    [destinationHosts, siblingDestinationPolicy, siblingSource?.hostId, siblingSourceId],
  );

  // Offer an import affordance on the empty landing: a brand-new user with no
  // Omnigent sessions can pull in their existing local CLI history. Same query
  // key ChatPage already holds, so this reuses the cache. Wait for data before
  // deciding so the button doesn't flash for returning users.
  const { data: conversationsData } = useLoadedConversations();
  const hasNoSessions =
    conversationsData !== undefined &&
    conversationsData.pages.every((page) => page.data.length === 0);
  const [importPromptDismissed, setImportPromptDismissed] = useState(() => {
    try {
      return localStorage.getItem(LANDING_IMPORT_DISMISSED_STORAGE_KEY) === "true";
    } catch {
      return false;
    }
  });

  // Filter and order selectable agents by deployment curation.
  const curation = pickerCuration(info);
  const agentList = useMemo(
    () =>
      selectableSessionAgents(
        (agentsLoading ? cachedPickerOptions?.agents : undefined) ?? agents ?? [],
        curation.restrictToAgentNames,
      ),
    [agents, agentsLoading, cachedPickerOptions, curation.restrictToAgentNames],
  );

  // Split the picker into "Harnesses" (harness-backed picks — the native
  // terminal CLIs plus generic-ACP harness agents like Grok / Devin / Kilocode)
  // and "Agents" (composed SDK / bundle agents like Polly & Debby plus custom
  // user-registered agents). Harness-backed vs composed, NOT the builtins/customs
  // split: Polly & Debby are built-ins but are composed agents, so they stay
  // under "Agents". ACP agents aren't native, so they fold into "More". The
  // user's own agents stay under "Agents" even on a native harness, so one never
  // passes for a harness row (or for the Claude Code wrapper Smart Routing binds).
  const { harnesses: harnessEntries, agents: agentEntries } = useMemo(
    () => partitionPickerEntries(agentList),
    [agentList],
  );

  // "Create custom agent" dialog state and pending bundle. When the user
  // creates a custom agent via the dialog, the bundle input is stored
  // here and the picker switches to a virtual "pending" agent entry. On
  // form submit, handleCreate detects the pending bundle, builds the
  // tar.gz, and uses multipart POST instead of the normal JSON path.
  const [createAgentOpen, setCreateAgentOpen] = useState(false);
  const [pendingAgent, setPendingAgent] = useState<AgentBundleInput | null>(null);
  // Sentinel id for the pending custom agent in the picker dropdown.

  // Surface element backing the iOS native server switcher overlay, which
  // the in-session view shows too — the picker stays reachable while starting
  // a new session. The hook hides it whenever the sidebar covers the surface.
  const [landingSurface, setLandingSurface] = useState<HTMLElement | null>(null);
  useNativeServerSwitcherForMainSurface(landingSurface, true);

  // Draft restore is project-scoped: the user's text and attachments always
  // come back, but agent/host/workspace slots parked under another project's
  // visit (or a plain one) must not beat THIS visit's project defaults —
  // strip them so the prefill machine (fill-empty-only) can seed. Read once
  // per mount; only the lazy state initializers below consume it.
  const restoredDraft: LandingDraft | null =
    landingDraft === null || landingDraft.project === projectParam
      ? landingDraft
      : {
          ...landingDraft,
          pickedAgentId: null,
          pickedHarness: null,
          selectedHostId: null,
          sandboxSelected: false,
          sandboxProvider: null,
          sandboxProfile: null,
          // The repo inputs compose the managed create's workspace string, so
          // they are location state too — keeping them would clone another
          // project's repository into this project's sandbox.
          sandboxRepoSelections: [],
          workspace: "",
          branchName: "",
          // The branch may be the worktree-default's auto-seed, generated for
          // the other visit's workspace — drop the marker with it so the
          // seed/retract machinery starts clean for this visit.
          autoSeededBranch: "",
        };

  // Restore from storage only without a parked draft. A parked draft with the
  // same text takes over cleanup of the kept copy; a different one (e.g. a
  // failed create's recovered text) supersedes it.
  const [keptLinkedPrompt] = useState(() =>
    handoff === null && !linkedPrompt?.trim() ? readKeptLinkedPrompt(siblingSourceId) : null,
  );
  const restoresKeptLinkedPrompt = keptLinkedPrompt !== null && landingDraft === null;
  const [ownsKeptLinkedPrompt] = useState(
    () => restoresKeptLinkedPrompt || landingDraft?.message === keptLinkedPrompt?.text,
  );
  const keptLinkedRef = useRef<KeptLinkedPrompt | null>(
    ownsKeptLinkedPrompt ? keptLinkedPrompt : null,
  );
  const submittedLinkedPromptRef = useRef<KeptLinkedPrompt | null>(null);
  // A prompt restored from storage joins the same lifecycle as a consumed link.
  const syncsParkedDraftRef = useRef(landingDraft?.fromLink === true || restoresKeptLinkedPrompt);
  useEffect(() => {
    if (keptLinkedPrompt !== null && !ownsKeptLinkedPrompt) {
      forgetKeptLinkedPrompt(siblingSourceId, keptLinkedPrompt);
    }
  }, [keptLinkedPrompt, ownsKeptLinkedPrompt, siblingSourceId]);
  // Restored before the viewer is known, the prompt is checked against its owner once it is.
  const [keptPromptOwner] = useState(() =>
    restoresKeptLinkedPrompt && cacheUser === null && typeof keptLinkedPrompt.user === "string"
      ? keptLinkedPrompt.user
      : undefined,
  );
  useEffect(() => {
    if (keptPromptOwner !== undefined) draftState.keptPromptOwner = keptPromptOwner;
  }, [draftState, keptPromptOwner]);
  // A handoff or prompt link replaces the parked draft's text, and with it the
  // tags that text's tokens pointed at.
  const restoresDraftText = handoff === null && !linkedPrompt?.trim() && !restoresKeptLinkedPrompt;
  const restoresStoredDraft = landingDraft === null && restoresDraftText;
  const [storedDraft] = useState(() =>
    restoresStoredDraft ? readStoredLandingDraft(siblingSourceId, cacheUser) : null,
  );
  // Unknown viewer: restore once identity resolves, unless the composer is used first.
  const storedDraftPendingRef = useRef(restoresStoredDraft && cacheUser === null);
  const draftViewerRef = useRef(cacheUser);
  draftViewerRef.current = cacheUser;
  const [composerId] = useState(() => Symbol("new session composer"));
  // A link that adds text after the parked message keeps that message, and so its tags.
  const appendsToRestoredDraft =
    handoff === null &&
    Boolean(linkedPrompt?.trim()) &&
    Boolean(linkedAppend?.trim()) &&
    (restoredDraft?.message ?? "").trim() !== "";
  const [message, setMessage] = useState<string>(() => {
    if (handoff !== null) return handoff.text;
    // Its tags only survive if the parked text is in the box from the start.
    if (appendsToRestoredDraft)
      return `${(restoredDraft?.message ?? "").trimEnd()}\n\n${linkedAppend}`;
    if (linkedPrompt?.trim()) return linkedPrompt;
    if (restoresKeptLinkedPrompt) return keptLinkedPrompt?.text ?? "";
    return (restoredDraft ?? storedDraft)?.message ?? "";
  });
  // The message a link mounting this composer found here, before its prompt took the box: what
  // the link's added text goes after. Null once used, or when the composer mounted without one.
  const messageBeforeLinkRef = useRef<string | null>(
    handoff === null && linkedPrompt?.trim() ? (restoredDraft?.message ?? "") : null,
  );
  // Filled in once the mention browser below owns the tags.
  const resetTaggedMentionsRef = useRef<(mentions?: TaggedMentions) => void>(() => {});
  // The link last taken: React's development replay of this effect, before the link's query is
  // removed, must not add its text a second time. Another navigation, even with the same text,
  // is a new link.
  const consumedLinkRef = useRef<URLSearchParams | null>(null);
  // The space whose start message is in the draft; see `LandingDraft.spaceId`.
  const linkSpaceRef = useRef<string | undefined>(restoredDraft?.spaceId);
  useEffect(() => {
    if (!searchParams.has("prompt") && handoffToken === null) return;
    if (consumedLinkRef.current === searchParams) return;
    consumedLinkRef.current = searchParams;
    if (linkedPrompt?.trim()) {
      const current = messageBeforeLinkRef.current ?? draftRef.current.message;
      messageBeforeLinkRef.current = null;
      const appending = Boolean(linkedAppend?.trim()) && current.trim() !== "";
      const next = appending ? `${current.trimEnd()}\n\n${linkedAppend}` : linkedPrompt;
      // Added text keeps the draft's space; a replacing link's text is from its own.
      if (!appending) linkSpaceRef.current = searchParams.get(SPACE_START_PARAM) ?? undefined;
      setMessage(next);
      if (!appending) draftState.keptPromptOwner = undefined;
      // Added text keeps the message's tags; a replacing link's text is literal, so the parked
      // copy carries none of the old tags.
      if (!appending) resetTaggedMentionsRef.current();
      writeLandingDraft(draftState, {
        ...draftRef.current,
        message: next,
        ...(appending ? {} : { mentions: undefined }),
        fromLink: true,
        spaceId: linkSpaceRef.current,
      });
      syncsParkedDraftRef.current = true;
      keptLinkedRef.current = keepLinkedPrompt(siblingSourceId, next);
    } else if (handoff !== null) {
      // The handoff replaced the draft, so a prompt kept for this composer is stale.
      linkSpaceRef.current = undefined;
      draftState.keptPromptOwner = undefined;
      keptLinkedRef.current = null;
      forgetKeptLinkedPrompt(siblingSourceId, null);
    }
    // Consume the link once so returning to the composer preserves edits.
    const remaining = new URLSearchParams(searchParams);
    remaining.delete("prompt");
    remaining.delete(PROMPT_APPEND_PARAM);
    remaining.delete(NEW_SESSION_HANDOFF_PARAM);
    forgetNewSessionHandoff(handoffToken);
    replaceSearchParams(remaining);
  }, [
    linkedPrompt,
    linkedAppend,
    handoffToken,
    handoff,
    searchParams,
    replaceSearchParams,
    draftState,
    siblingSourceId,
  ]);
  // Once the user acts on the prompt, a reload must not bring the link's text
  // back over their work. Any change to the text counts (typing, dictation,
  // slash completion, clearing).
  useEffect(() => {
    const kept = keptLinkedRef.current;
    if (kept === null || message === kept.text) return;
    keptLinkedRef.current = null;
    forgetKeptLinkedPrompt(siblingSourceId, kept);
  }, [message, siblingSourceId]);
  // A draft parked at link consumption is the only copy a same-commit remount can
  // read, so it follows every edit; a submitted draft stays spent.
  useEffect(() => {
    if (
      !syncsParkedDraftRef.current ||
      submittedRef.current ||
      (siblingSourceId && draftState.nestedProvisional !== nestedProvisionalRef.current)
    )
      return;
    // The render's snapshot can predate the link that just set the draft's space.
    writeLandingDraft(draftState, {
      ...draftRef.current,
      fromLink: true,
      spaceId: linkSpaceRef.current,
    });
  }, [message, draftState, siblingSourceId]);
  const [mcpAuthorizing, setMcpAuthorizing] = useState(false);
  // Composer text captured when voice dictation starts, so Esc can revert to it.
  const voiceSnapshotRef = useRef("");
  // Stable, so typing doesn't re-render the memoized mic button.
  const handleVoiceStart = useStableCallback(() => {
    voiceSnapshotRef.current = message;
  });
  const handleVoiceDiscard = useStableCallback(() => setMessage(voiceSnapshotRef.current));
  const textareaRef = useRef<ComposerTextTarget | null>(null);
  // Held as state too, so an engine switch that replaces the input re-binds the mention mirror.
  const [textareaNode, setTextareaNode] = useState<ComposerTextTarget | null>(null);
  const bindTextarea = useCallback((element: ComposerTextTarget | null) => {
    textareaRef.current = element;
    setTextareaNode(element);
  }, []);
  const composerEngine = useRequestedComposerEngine();
  const submitTooltipTriggerRef = useRef<HTMLSpanElement>(null);
  const [submitTooltipState, setSubmitTooltipState] = useState<"closed" | "open" | "pinned">(
    "closed",
  );
  // Declared after textareaRef so dictation can place the caret after the
  // text it inserts (and insert at the caret rather than the draft's end).
  const dictation = useDictationInsert(message, setMessage, textareaRef);

  // The chip inserter comes from useMentionBrowser, set up further down.
  const attachPastedFilesRef = useRef<
    (
      files: File[],
      target: ComposerTextTarget,
      trayFiles: File[],
    ) => { placed: File[]; refused: File[] }
  >(() => ({ placed: [], refused: [] }));
  const chipTokensRef = useRef<() => readonly string[]>(() => []);
  const dechipFileRef = useRef<(file: File) => void>(() => {});

  // Attachments for the first message — same affordances as the in-session
  // composer (paperclip + paste); carried to ChatPage via the pending
  // initial prompt and sent with the auto-dispatched first turn. Validation
  // rejects unsupported types and oversized files before the session exists
  // — without it the upload only fails after the session is created and
  // navigated into, where the first turn's 415 strands the typed message in
  // a session the user never wanted.
  const {
    files,
    attachmentError,
    accept: fileAccept,
    addFiles,
    removeFile,
    restoreFiles,
    onPaste,
    clearError,
  } = useComposerAttachments({
    initialFiles: handoff?.files ?? restoredDraft?.files ?? [],
    // A file leaving the tray turns its chips back into plain text.
    onRemoved: (removed) => {
      for (const file of removed) dechipFileRef.current(file);
    },
    onPasteChips:
      composerEngine === "codemirror"
        ? (pasted, target, trayFiles) => attachPastedFilesRef.current(pasted, target, trayFiles)
        : undefined,
    chipTokens: () => chipTokensRef.current(),
  });
  const fileInputRef = useRef<HTMLInputElement>(null);
  // The panel's prompt takes the keyboard each time the panel does, after any kept draft.
  useEffect(() => {
    if (!floating) return;
    return floating.subscribeShown(() => {
      const input = textareaRef.current;
      if (!input) return;
      const end = input.value.length;
      input.setSelectionRange(end, end);
      input.focus({ preventScroll: true });
      // Setting the caret doesn't scroll, so a long draft shows its end where typing goes.
      if (isComposerTextarea(input)) input.scrollTop = input.scrollHeight;
      else input.revealCaret();
    });
  }, [floating]);
  // A cancelled native picker fires `cancel`, which React has no prop for.
  useEffect(() => {
    const input = fileInputRef.current;
    if (!floating || !input) return;
    const closed = () => floating.onFilePicker("closed");
    input.addEventListener("cancel", closed);
    return () => input.removeEventListener("cancel", closed);
  }, [floating]);

  // Drag-and-drop — as in the in-session composer, a file dropped anywhere on
  // the landing surface attaches here. Declared after ``landingSurface``.
  const isDragActive = useFileDropTarget(landingSurface, addFiles);

  // Gates the sandbox host option: only servers whose sandbox
  // config can actually serve a managed launch advertise it. "loading"
  // fails closed (option hidden) until the boot probe resolves.
  const profilesEnabled = sandboxProfilesEnabled(info);
  const managedSandboxesEnabled =
    info !== "loading" &&
    info.managed_sandboxes_enabled &&
    (!siblingSourceId || siblingDestinationPolicy !== "current_host");
  const mcpRegistryEnabled = info !== "loading" && !!info.enabled_connections?.includes("mcp");
  const {
    selected: mcpRegistryServices,
    toggle: toggleMcpRegistryService,
    catalog: mcpRegistryCatalog,
    selectionError: mcpSelectionError,
    servicesForLaunch: mcpServicesForLaunch,
  } = useMcpRegistrySelection(restoredDraft?.mcpRegistryServices, mcpRegistryEnabled);
  const smartRoutingEnabled = info !== "loading" && info.smart_routing_enabled;
  // Which router can answer a pick. The external AI-Gateway router only covers
  // a family the host runs through the gateway; the built-in judge covers any
  // family. Read once here and reused by every routing gate below. "loading"
  // reads as neither, so no routing surface flashes in before the probe lands.
  const externalRoutingConfigured = info !== "loading" && info.smart_routing_sources.external;
  const ossRoutingConfigured = info !== "loading" && info.smart_routing_sources.oss;
  // Gates the whole UI-driven setup experience (Set up affordance + dialog +
  // collapsed badge). OFF → the composer/picker fall back to the original
  // "run omni setup" guidance, so a disabled flag is a no-op on the UI.
  const harnessInstallEnabled = isFeatureEnabled(info, "harness_install");
  // Unfiltered brain-harness labels: safe for membership checks and for
  // labelling an existing pick, but the OPTIONS offered in the gear modal use
  // the gated `brainHarnessLabels` below, which drops the fully-auto row when
  // neither router can back both arms.
  const brainHarnessLabelsAll = useBrainHarnessLabels(smartRoutingEnabled);
  // Provider-named label for the sandbox option (e.g. "Modal Sandbox"),
  // falling back to the generic "New Sandbox" when the server names no
  // provider.
  const sandboxLabel = sandboxOptionLabel(info !== "loading" ? info.sandbox_provider : null);
  // One picker row per configured provider; a single-provider server
  // yields exactly one.
  const sandboxProviderRows = useMemo(
    () => (info !== "loading" ? sandboxProviderOptions(info) : []),
    [info],
  );
  // The provider a sandbox pick defaults to: the sticky last pick when the
  // server still offers it, else the first offered row. Mirrors the sticky
  // host choice — the composer reopens on the provider used last. Null until
  // the rows load (info still resolving) so callers hold off seeding.
  const defaultSandboxProvider = useCallback((): string | null => {
    if (sandboxProviderRows.length === 0) return null;
    const stored = readLastSandboxProvider();
    if (stored !== null && sandboxProviderRows.includes(stored)) return stored;
    return sandboxProviderRows[0];
  }, [sandboxProviderRows]);
  // Embed-only docs seam: when the host passes additional docs and managed
  // sandboxes are unavailable, keep the sandbox row visible but disabled and
  // attach a help tooltip with a clickable link.
  const docsLinks = getOmnigentHostConfig().docsLinks;
  const newSandboxTooltipContent = docsLinks?.newSandbox;
  // Embed-only docs seam for Databricks git auth setup. Standalone leaves this
  // undefined, so no tooltip is rendered.
  const databricksGitCredentialsTooltipContent = docsLinks?.databricksGitCredentials;
  const showDisabledSandboxWithDocs =
    !managedSandboxesEnabled &&
    !!newSandboxTooltipContent &&
    (!siblingSourceId || siblingDestinationPolicy !== "current_host");

  // Seeded from the persisted last pick so a returning user starts on the
  // agent they used last; validated against the live list in
  // effectiveAgentId below (a stale id falls back to the default). A
  // project-driven visit defers to the project-prefill effect instead
  // (which falls back to the same last pick).
  const [pickedAgentId, setPickedAgentId] = useState<string | null>(
    () => restoredDraft?.pickedAgentId ?? (projectParam !== "" ? null : rememberedAgentId),
  );
  const agentExplicitlySelectedRef = useRef(false);
  const [selectedHostId, setSelectedHostId] = useState<string | null>(
    () => restoredDraft?.selectedHostId ?? siblingSource?.hostId ?? null,
  );
  // Sessions on the selected host — fetched only when a host is selected,
  // to avoid registering hundreds of sessions into the health poll at idle.
  const { data: directorySessions } = useDirectorySessions(selectedHostId !== null);
  // True when the user picked the sandbox option instead of a connected
  // host — the server provisions a sandbox host at create time
  // (host_type: "managed"), so no host_id or workspace is sent.
  const [sandboxSelected, setSandboxSelected] = useState(
    () => restoredDraft?.sandboxSelected ?? false,
  );
  // Provider the sandbox pick launches on. Seeded to the sticky last pick (or
  // the first offered row) once the picker rows load; null both before that
  // seed and for a single-provider server that names no provider.
  const [sandboxProvider, setSandboxProvider] = useState<string | null>(
    () => restoredDraft?.sandboxProvider ?? null,
  );
  const [sandboxProfile, setSandboxProfile] = useState<SandboxProfileSelection | null>(
    () => restoredDraft?.sandboxProfile ?? null,
  );
  useEffect(() => {
    if (info !== "loading" && !profilesEnabled) setSandboxProfile(null);
  }, [info, profilesEnabled]);
  const hostSelected = !sandboxSelected && selectedHostId !== null;
  const rememberedHostChoice = readLastHostChoice();
  const executionTargetSelectionPending =
    !sandboxSelected &&
    selectedHostId === null &&
    (hostsLoading ||
      info === "loading" ||
      (rememberedHostChoice === SANDBOX_HOST_CHOICE
        ? managedSandboxesEnabled
        : rememberedHostChoice
          ? (hosts ?? []).some((host) => host.host_id === rememberedHostChoice)
          : managedSandboxesEnabled || (hosts ?? []).some((host) => host.status === "online")));
  const noExecutionTargetSelected =
    !sandboxSelected && selectedHostId === null && !executionTargetSelectionPending;
  // Desktop-shell host status for THIS machine (null outside Electron), so the
  // picker can tag the current machine and offer to auto-connect it.
  const [desktopHost, setDesktopHost] = useState<HostIdentity | null>(null);
  // Whether the shell has answered, so the floating panel can wait for that answer.
  const [desktopHostAnswered, setDesktopHostAnswered] = useState(false);
  // The runner picked during desktop onboarding, preselected once it's online.
  const onboardingHost = useOnboardingRunnerHost(hosts);
  // Applied (or given up) once, after the first prefill; later resets use the usual defaults.
  const onboardingHostSettled = useRef(false);
  const [connectingThisMachine, setConnectingThisMachine] = useState(false);
  const [hostMenuOpen, setHostMenuOpen] = useState(false);
  // Error surfaced when "Run on this machine" fails (sign-in needed, enrollment
  // declined, server unreachable). Rendered in the composer body with a retry,
  // so the failure isn't silently swallowed and the user isn't stranded on the
  // "No hosts" state.
  const [connectError, setConnectError] = useState<string | null>(null);
  // Defer the connect until the dropdown has actually closed (set on select,
  // consumed in the menu's onOpenChange) — connecting while the menu is open
  // looks janky. A ref so the close handler sees it synchronously.
  const pendingConnectRef = useRef(false);
  // The desktop shell reports whether Arca is enabled. When it is, the picker
  // offers connecting the user's Arca instance as a host.
  const [arcaEnabled, setArcaEnabled] = useState(false);
  const [arcaPreviewRecovery, setArcaPreviewRecovery] = useState(false);
  const [connectingArca, setConnectingArca] = useState(false);
  const [arcaError, setArcaError] = useState<string | null>(null);
  // Mirrors pendingConnectRef for the Arca row: connect after the menu closes.
  const pendingArcaConnectRef = useRef(false);
  // Sandbox repository inputs — composed into the managed create's
  // `workspace` string (`<url>[#<branch>]`); both blank = empty
  // server-created workspace.
  // Seed from the in-session draft, else the last repos the user launched with
  // (remembered across visits) so returning users don't re-pick them. The repo
  // combobox derives its selection from each URL, so a remembered repo the
  // account can no longer access just shows unselected.
  const [sandboxRepoSelections, setSandboxRepoSelections] = useState<LastSandboxRepo[]>(
    () => restoredDraft?.sandboxRepoSelections ?? readLastSandboxRepos(),
  );
  // Whether the launch provider clones several repos (server-declared per
  // provider via /v1/info). A single-repo provider caps the picker at one, so
  // it reads as a plain single-repo picker and never offers a multi-repo menu.
  // Falls back to the server's default provider when none is picked yet, which
  // is what the launch will use.
  const effectiveSandboxProvider =
    sandboxProvider ?? (info !== "loading" ? info.sandbox_provider : null);
  // The profile last picked on this provider seeds the picker, like the last provider.
  // Reread after each pick, so a composer reset in place (another project) starts on it.
  const [sandboxProfilePicks, setSandboxProfilePicks] = useState(0);
  const rememberedSandboxProfileId = useMemo(
    () => readLastSandboxProfile(effectiveSandboxProvider),
    // eslint-disable-next-line react-hooks/exhaustive-deps -- a pick changes the stored value
    [effectiveSandboxProvider, sandboxProfilePicks],
  );
  const {
    launchError: sandboxProfileError,
    selection: selectedSandboxProfile,
    current: composerSandboxProfile,
  } = useSandboxProfileCatalog(
    sandboxSelected ? effectiveSandboxProvider : null,
    sandboxProfile,
    rememberedSandboxProfileId,
  );
  const sandboxMultiRepo =
    info !== "loading" &&
    effectiveSandboxProvider !== null &&
    info.sandbox_provider_capabilities?.[effectiveSandboxProvider]?.multi_repo === true;
  const maxSandboxRepos = sandboxMultiRepo ? MAX_SANDBOX_REPOS : 1;
  const [pendingRepoUrl, setPendingRepoUrl] = useState("");
  const [sandboxRepoPopoverOpen, setSandboxRepoPopoverOpen] = useState(false);
  const sandboxRepoPopoverRef = useRef<HTMLDivElement>(null);
  const [workspace, setWorkspace] = useState<string>(
    () => restoredDraft?.workspace ?? siblingSource?.workspace ?? "",
  );
  useEffect(() => {
    if (!siblingSourceId || !siblingSource || info === "loading") return;
    if (
      (siblingDestinationPolicy === "current_host" && sandboxSelected) ||
      (siblingDestinationPolicy !== "any_host" &&
        !sandboxSelected &&
        selectedHostId !== siblingSource.hostId)
    ) {
      if (siblingDestinationPolicy === "current_host") setSandboxSelected(false);
      setSelectedHostId(siblingSource.hostId ?? null);
      setWorkspace(siblingSource.workspace ?? "");
    }
  }, [
    info,
    siblingDestinationPolicy,
    siblingSourceId,
    siblingSource,
    selectedHostId,
    sandboxSelected,
  ]);

  // Source tracking for the create's field-omission contract: true while the
  // slot's value is the untouched seed the project-prefill effect wrote from
  // the config. ANY other write — a picker selection, browsing, a host
  // switch, a generic default — flips it false, so a user re-picking even the
  // exact config value counts as explicit and is SENT with the create.
  const agentFromConfigRef = useRef<boolean>(restoredDraft?.agentFromConfig ?? false);
  const workspaceFromConfigRef = useRef<boolean>(restoredDraft?.workspaceFromConfig ?? false);
  const [branchName, setBranchName] = useState<string>(() => restoredDraft?.branchName ?? "");
  // Branch the worktree-default effect auto-seeded (empty = none), so it can
  // retract its own seed when the default turns off. In the preserved draft so
  // it survives the composer unmounting (e.g. a trip to Settings) and remounting.
  const [autoSeededBranch, setAutoSeededBranch] = useState<string>(
    () => restoredDraft?.autoSeededBranch ?? "",
  );
  // The base branch auto-fills from the configured default (Settings › Git)
  // when the user names a worktree branch, and is left alone once the user
  // touches it — clearing the branch name re-arms the auto-fill (see the effect
  // below). `baseBranchEdited` tracks that hand-off; any edit (including
  // clearing the field) sets it so a later re-seed won't clobber the choice.
  const [baseBranch, _setBaseBranch] = useState<string>("");
  const [baseBranchEdited, setBaseBranchEdited] = useState<boolean>(false);
  const setBaseBranch = useCallback((next: string) => {
    _setBaseBranch(next);
    setBaseBranchEdited(true);
  }, []);

  // The sidebar project link preselects atomic project_id filing at create.
  const [selectedProject, setSelectedProject] = useState<string>(() => projectParam);
  // The landing screen stays mounted while the `?project=` param changes (e.g.
  // clicking a different project's pencil), so the lazy initializer above won't
  // re-run — sync the selection to the param whenever it changes.
  useEffect(() => {
    setSelectedProject(projectParam);
  }, [projectParam]);
  // Smart Routing's approval pick, shown only to servers that start it in automatic review.
  const smartRoutingApprovalSupported =
    info !== "loading" && info.smart_routing_automatic_approval === true;
  const [smartRoutingApproval, setSmartRoutingApproval] =
    useState<SmartRoutingApproval>(readSmartRoutingApproval);
  // Claude Code permission mode, selected from the composer permissions menu.
  const [permissionMode, setPermissionMode] = useState<string>(
    () => restoredDraft?.permissionMode ?? CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE,
  );
  // Codex approval preset, selected from the composer permissions menu.
  const [approvalMode, setApprovalMode] = useState<string>(
    () => restoredDraft?.approvalMode ?? CODEX_NATIVE_DEFAULT_APPROVAL_MODE,
  );
  // Codex's full-bypass approval option uses a conversation label instead of
  // preset CLI flags; the runner ignores the preset while bypass is enabled.
  const [bypassSandbox, setBypassSandbox] = useState<boolean>(
    () => restoredDraft?.bypassSandbox ?? false,
  );
  // Codex Plan mode armed before the first prompt; sent as the session's
  // collaboration-mode label, which the in-session Plan toggle also drives.
  const [codexPlanMode, setCodexPlanMode] = useState<boolean>(
    () => restoredDraft?.codexPlanMode ?? false,
  );
  // Execution mode for Cursor (cursor-agent --mode / --yolo). Only meaningful
  // for the cursor-native wrapper; ignored otherwise.
  const [cursorExecMode, setCursorExecMode] = useState<string>(
    () => restoredDraft?.cursorExecMode ?? CURSOR_NATIVE_DEFAULT_EXEC_MODE,
  );
  // agy's all-or-nothing `--dangerously-skip-permissions` toggle. Only
  // meaningful for the antigravity-native wrapper; ignored otherwise.
  const [agySkipMode, setAgySkipMode] = useState<string>(
    () => restoredDraft?.agySkipMode ?? AGY_NATIVE_DEFAULT_SKIP_MODE,
  );
  // Devin's `--permission-mode`. Only meaningful for the devin-native wrapper.
  const [devinPermissionMode, setDevinPermissionMode] = useState<string>(
    () => restoredDraft?.devinPermissionMode ?? DEVIN_NATIVE_DEFAULT_PERMISSION_MODE,
  );
  // Per-session brain-harness override for bundle agents (polly / debby).
  // null = the agent spec's declared harness (no override sent). On agent
  // switch, seeded from the user's last stored pick for that agent.
  const [pickedHarness, setPickedHarness] = useState<string | null>(
    () =>
      restoredDraft?.pickedHarness ??
      readLastHarness(restoredDraft?.pickedAgentId ?? readLastAgentId()),
  );
  // Per-session model + reasoning effort for the claude-native model picker.
  // "" = unselected: nothing is checked and `model_override` / `reasoning_effort`
  // are omitted from the create, so Claude Code uses its own configured model.
  // An explicit pick rides along and is remembered (seeded back on a later visit
  // via the harness-seed effect below).
  const [pickedModel, _setPickedModel] = useState<string>(() => restoredDraft?.pickedModel ?? "");
  const [pickedEffort, setPickedEffort] = useState<string>(() => restoredDraft?.pickedEffort ?? "");
  const [pickerEdits, setPickerEdits] = useState<{
    agentId: string | null;
    harness: string | null;
    options: HarnessOptions;
    pendingValidation: boolean;
  } | null>(null);
  // Per-session cost-control switch ("Cost Optimized" pill). Unset
  // (null) defers to the agent spec's default and is omitted from
  // the create body.
  const [costControlMode, _setCostControlMode] = useState<CostControlMode>(
    () => restoredDraft?.costControlMode ?? null,
  );
  // Model selection and smart routing are mutually exclusive: enabling
  // routing clears the explicit model pick, and picking a model turns
  // routing off.
  const setPickedModel = useCallback((model: string) => {
    _setPickedModel(model);
    if (model) _setCostControlMode(null);
  }, []);
  const setCostControlMode = useCallback((mode: CostControlMode) => {
    _setCostControlMode(mode);
    if (mode === "on") _setPickedModel("");
  }, []);
  // Controls the working-directory popover so picking a directory closes it.
  const [workspacePopoverOpen, setWorkspacePopoverOpen] = useState(false);
  const [workspacePickerOpen, setWorkspacePickerOpen] = useState(false);
  const [workspacePickerInitialPath, setWorkspacePickerInitialPath] = useState<string | undefined>(
    undefined,
  );
  // Controlled so selecting an existing worktree can close the popover.
  const [worktreePopoverOpen, setWorktreePopoverOpen] = useState(false);
  const [creatingSession, setCreating] = useState(false);
  const createAttemptRef = useRef<symbol | null>(null);
  const [createError, setCreateError] = useState<string | null>(null);
  // "Connect a host" instructions modal, opened from the host dropdown.
  const [connectOpen, setConnectOpen] = useState(false);
  const [offlineHostLimit, setOfflineHostLimit] = useState(0);
  // Harness "Set up" dialog target, opened from the composer notice or a picker
  // row; null when closed. One dialog serves every entry point.
  const [setupTarget, setSetupTarget] = useState<{
    agentName: string | undefined;
    nativeAgent: ReturnType<typeof nativeCodingAgentForAvailableAgent>;
    harness: string | null;
    host: Host | undefined | null;
  } | null>(null);

  const fixStatus = setupTarget?.nativeAgent
    ? harnessStatus(setupTarget.nativeAgent.harness, setupTarget.host ?? null)
    : null;
  const fixTarget =
    harnessInstallEnabled &&
    setupTarget?.host &&
    !setupTarget.host.sandbox_provider &&
    setupTarget.nativeAgent &&
    fixStatus?.needsSetup
      ? {
          host: setupTarget.host,
          harness: setupTarget.nativeAgent.harness,
          label: setupTarget.nativeAgent.displayName,
          mode: harnessFixMode(fixStatus.reason),
        }
      : null;

  // Ctrl+Shift+M opens the agent/model picker here, the keyboard equivalent of the
  // existing-chat model-picker shortcut. The picker owns model selection on the
  // landing, so the hotkey bumps a nonce the picker opens on.
  const [modelPickerOpenNonce, setModelPickerOpenNonce] = useState(0);
  useModelPickerHotkey(() => setModelPickerOpenNonce((n) => n + 1));

  // Mirror the current draft fields into a ref every render so the unmount
  // cleanup below can snapshot the latest values without re-subscribing.
  // `submittedRef` is flipped once the draft is submitted, so the
  // snapshot is dropped instead of resurrected.
  const submittedRef = useRef(false);
  const [nestedProvisional, setNestedProvisional] = useState(
    () => (draftState.nestedProvisional ??= newTempConversation()),
  );
  const nestedProvisionalRef = useRef(nestedProvisional);
  nestedProvisionalRef.current = nestedProvisional;
  const clearNestedDraft = useCallback(
    (id: string) => {
      if (draftState.nestedProvisional?.id !== id) return;
      draftState.nestedProvisional = undefined;
      writeLandingDraft(draftState, null);
      storeLandingDraft(siblingSourceId, draftViewerRef.current, null);
      forgetKeptLinkedPrompt(siblingSourceId, null);
    },
    [draftState, siblingSourceId],
  );
  const siblingSourceRef = useRef(siblingSource);
  siblingSourceRef.current = siblingSource;
  const siblingSourceKey = siblingSource?.id;
  useEffect(() => {
    const source = siblingSourceRef.current;
    if (!source || draftState.nestedProvisional !== nestedProvisional) return;
    addNestedSessionDraft(queryClient, nestedProvisional.id, source, clearNestedDraft);
  }, [queryClient, nestedProvisional, siblingSourceKey, clearNestedDraft, draftState]);
  const submittedDraftRevisionRef = useRef<number | null>(null);
  // Whether this composer is still on screen. The create POST can outlive
  // it — the user opens another session while the session bootstraps — and
  // the post-create navigation must not follow them there.
  const onScreenRef = useRef(true);
  const draftRef = useRef<LandingDraft>(null as unknown as LandingDraft);
  draftRef.current = {
    mcpRegistryServices,
    project: projectParam,
    message,
    files,
    pickedAgentId,
    selectedHostId,
    sandboxSelected,
    sandboxProvider,
    sandboxProfile,
    sandboxRepoSelections,
    workspace,
    branchName,
    autoSeededBranch,
    permissionMode,
    approvalMode,
    bypassSandbox,
    codexPlanMode,
    cursorExecMode,
    agySkipMode,
    devinPermissionMode,
    pickedHarness,
    pickedModel,
    pickedEffort,
    costControlMode,
    agentFromConfig: agentFromConfigRef.current,
    workspaceFromConfig: workspaceFromConfigRef.current,
    spaceId: linkSpaceRef.current,
  };
  useEffect(() => {
    // Re-set on setup so StrictMode's setup→cleanup→setup double-invoke
    // doesn't leave the screen marked gone.
    onScreenRef.current = true;
    return () => {
      onScreenRef.current = false;
      if (!submittedRef.current) {
        if (!siblingSourceId || draftState.nestedProvisional === nestedProvisionalRef.current) {
          writeLandingDraft(draftState, { ...draftRef.current, spaceId: linkSpaceRef.current });
        }
      } else if (submittedDraftRevisionRef.current === draftState.revision) {
        writeLandingDraft(draftState, null);
      }
    };
  }, [draftState, siblingSourceId]);

  const isPlainNewSession = !floating && !onProjectHome && !siblingSourceId && !selectedProject;
  const showNewSessionHome = isPlainNewSession && !isMobileViewport;
  // Factory must be on for this viewer, not only somewhere on the server.
  const factoryOnForViewer =
    info !== "loading" && info.factory_available === true && isFeatureEnabled(info, "factory");
  // The starter cards lead into Factory setup: a card names a project Send creates.
  const showFactoryIdeas =
    showNewSessionHome && factoryOnForViewer && isFeatureEnabled(info, "factory_home_ideas");
  const homeProject = useHomeProject({
    projects: projectList ?? [],
    factoryOn: factoryOnForViewer,
    onCreated: (project) => {
      // The prompt went to the Lead, so spend the draft as a started session does.
      if (draftState.draft !== null) writeLandingDraft(draftState, null);
      storeLandingDraft(siblingSourceId, draftViewerRef.current, null);
      draftState.storedBy = composerId;
      submittedDraftRevisionRef.current = draftState.revision;
      submittedRef.current = true;
      if (onScreenRef.current) navigate(projectLeadHomePath(project.name, project.id));
    },
  });
  // The chosen card's project, while the cards are on offer or once its create has started,
  // so a create the flags turn off under keeps its progress, notice and locks.
  const homeProjectDraft =
    showFactoryIdeas || (showNewSessionHome && (homeProject.busy || homeProject.saved))
      ? homeProject.draft
      : null;
  // A saved project whose setup failed keeps the settings it was saved with until its retry.
  const homeProjectSaved = homeProjectDraft !== null && homeProject.saved;
  // A project's sandboxes use the provider's default profile, not the composer's pick.
  const projectSandboxProvider =
    homeProjectDraft !== null && sandboxSelected ? effectiveSandboxProvider : null;
  const projectSandboxProfiles = useSandboxProfileCatalog(projectSandboxProvider, null);
  // The profile a launch runs on: a project's default, not the composer's pick.
  const currentSandboxProfile =
    homeProjectDraft !== null ? projectSandboxProfiles.current : composerSandboxProfile;
  // A default the provider no longer lists counts as none.
  const projectProfileIssue =
    projectSandboxProvider !== null &&
    projectSandboxProfiles.required &&
    projectSandboxProfiles.query.isSuccess &&
    (projectSandboxProfiles.query.data.default_profile_ids?.[projectSandboxProvider] == null ||
      projectSandboxProfiles.defaultMissing)
      ? "A project’s sandboxes use the provider’s default profile, and this provider has none. Choose another sandbox provider or a host."
      : null;
  // The profile issue that blocks this composer's launch, and the notice that explains it.
  const launchProfileError =
    homeProjectDraft === null
      ? sandboxProfileError
      : (projectProfileIssue ?? projectSandboxProfiles.launchError);
  // A card click rings the composer briefly, so the eye follows the prompt up.
  const [homeProjectFlash, setHomeProjectFlash] = useState<number | null>(null);
  // The prompt the last starter card put in the composer; Custom clears it while it's unchanged.
  const cardPromptRef = useRef<string | null>(null);
  useEffect(() => {
    if (homeProjectFlash === null) return;
    const timer = window.setTimeout(() => setHomeProjectFlash(null), 700);
    return () => window.clearTimeout(timer);
  }, [homeProjectFlash]);
  const creating = creatingSession || homeProject.busy;

  const { recent, addRecent } = useRecentWorkspaces(selectedHostId);
  const { addRecentHarness } = useRecentHarnesses();

  const allHosts = hosts ?? [];
  const onlineHosts = allHosts.filter((h) => h.status === "online");
  const offlineHosts = allHosts.filter((h) => h.status === "offline");

  // Identify this machine exactly through Electron. A standalone browser cannot
  // read local host config, so a loopback server with exactly one online host
  // uses that host as a conservative local-development fallback.
  const thisMachineHostId = resolveThisMachineHostId(
    desktopHost?.hostId ?? null,
    isCurrentServerLocal(),
    onlineHosts.map((host) => host.host_id),
  );
  // When it's already in the host list (online or offline) we connect via that
  // row. With another live host there is already a valid place to run, so do
  // not add a competing local-machine action.
  const thisMachineInList =
    thisMachineHostId != null && allHosts.some((h) => h.host_id === thisMachineHostId);
  const canConnectThisMachine = Boolean(desktopHost?.cliInstalled);
  // The floating panel offers online hosts, this Mac and new sandboxes. In the desktop shell
  // only the shell's own answer names this Mac, never the loopback guess, and a missing
  // identity names no host; outside the shell only the loopback rule applies.
  const panel = panelDestinations({
    thisMacHostId: !isElectronShell()
      ? thisMachineHostId
      : desktopHostAnswered
        ? (desktopHost?.hostId ?? null)
        : undefined,
    hosts: hostsLoading ? null : allHosts,
    sandboxesOffered: info === "loading" ? null : managedSandboxesEnabled,
  });
  const panelHostId = panel.thisMac?.hostId ?? null;
  // The panel labels a host as this Mac only on the shell's word.
  const thisMachineLabelHostId = floating ? panelHostId : thisMachineHostId;
  const showConnectThisMachine =
    siblingMayUseOtherHosts &&
    canConnectThisMachine &&
    (floating
      ? // The panel trusts only the shell's identity, and offers this Mac beside other hosts.
        !panel.pending && panel.thisMac === null
      : !thisMachineInList && onlineHosts.length === 0);

  // Track this machine's host status from the desktop shell (no-op in a browser).
  useEffect(() => {
    if (!isElectronShell()) return;
    let cancelled = false;
    const refresh = () => {
      void getHostIdentity().then((s) => {
        if (cancelled) return;
        setDesktopHost(s);
        setDesktopHostAnswered(true);
      });
    };
    refresh();
    const unsubscribe = onHostStatusChanged(refresh);
    return () => {
      cancelled = true;
      unsubscribe();
    };
  }, []);

  // Desktop feature gates. Read once per mount, so reopening the composer
  // picks up a change.
  useEffect(() => {
    if (!isElectronShell()) return;
    let cancelled = false;
    void getDesktopFeatures().then((features) => {
      if (!cancelled) {
        setArcaEnabled(features?.databricksInternalFeatures === true);
        setArcaPreviewRecovery(features?.arcaPreviewRecovery === true);
      }
    });
    return () => {
      cancelled = true;
    };
  }, []);

  // State machine driving the project prefill: a location seed (host +
  // workspace from config) plus an independent agent seed. The generic
  // host/workspace defaults below hold off until it settles so they can't win
  // the race against the project's stored values.
  const [prefill, setPrefill] = useState<ProjectPrefillState>(() =>
    initialPrefillState(projectParam),
  );
  // The generic defaults gate on the location track only — the agent seed
  // waits on its own fetch and must not hold up the host/workspace fill.
  const prefillSettled = prefill.phase === "settled";
  // Host whose workspace was already seeded once, so a host re-pick doesn't
  // clobber the field (used by the per-host seeding effect below).
  const seededHostRef = useRef<string | null>(null);
  // Workspace the opt-in worktree effect already acted on, so it fires at most
  // once per settled workspace (and can't loop once it sets a branch name).
  const worktreeSeededForRef = useRef<string | null>(null);

  // Signature of the stored config the machine last settled from. Lets a later
  // save be noticed even when the pencil re-opens the SAME project — the config
  // content changes while `projectParam` does not. `null` = not yet seeded.
  const seededConfigSigRef = useRef<string | null>(null);
  const prefillConfigSig = useMemo(
    () => (prefillConfig === undefined ? null : JSON.stringify(prefillConfig)),
    [prefillConfig],
  );

  // The landing screen stays mounted while `?project=` changes (clicking
  // another project's pencil), so re-create a fresh visit by hand: clear
  // every seedable slot and restart the machine. Values the user set are
  // reset too — a pencil click means "set me up for this project". Also
  // restart when the SAME project's stored defaults change (the user edited
  // its settings, then re-opened its composer): `projectParam` stays put, so
  // without this the already-settled machine would keep the stale seeds.
  useEffect(() => {
    const projectChanged = prefill.project !== projectParam;
    const configChanged =
      !projectChanged &&
      projectParam !== "" &&
      prefillConfigSig !== null &&
      seededConfigSigRef.current !== null &&
      prefillConfigSig !== seededConfigSigRef.current;
    if (!projectChanged && !configChanged) return;
    setSandboxSelected(false);
    setSandboxProfile(null);
    setSelectedHostId(null);
    const remembered = readLastAgentId();
    setRememberedAgentId(remembered);
    setRestoredPickedAgentId(null);
    setPickedAgentId(projectParam !== "" ? null : remembered);
    agentExplicitlySelectedRef.current = false;
    setWorkspace("");
    setBranchName("");
    setAutoSeededBranch("");
    // Drafted sandbox repo fields are location state too — left in place they
    // would clone the previous project's repo into this project's sandbox.
    setSandboxRepoSelections([]);
    setPendingRepoUrl("");
    agentFromConfigRef.current = false;
    workspaceFromConfigRef.current = false;
    seededHostRef.current = null;
    worktreeSeededForRef.current = null;
    setPickerEdits(null);
    pickedOptionKeysRef.current.clear();
    seededConfigSigRef.current = prefillConfigSig;
    setPrefill(initialPrefillState(projectParam));
  }, [projectParam, prefill.project, prefillConfigSig]);

  // Record the config the machine settled from, once it's loaded and the
  // machine is done, so the reseed effect above can spot a later change to it
  // (the reseed on a project switch runs before the config has loaded, leaving
  // the signature `null` until this fills it in).
  useEffect(() => {
    if (prefill.project !== projectParam) return;
    if (prefillConfigSig === null || !prefillDone(prefill)) return;
    seededConfigSigRef.current = prefillConfigSig;
  }, [prefill, projectParam, prefillConfigSig]);

  // Auto-select an option so a session can be started without an explicit
  // pick. Prefer the user's last explicit choice (persisted across visits);
  // otherwise fall back to the FIRST AVAILABLE option in menu order — the
  // sandbox when the server supports it (it's pinned first in the picker),
  // else the first online host. Only fills an empty slot; an explicit choice
  // already in state (or restored from the in-memory draft) is never
  // overridden. Holds off while a project prefill is deciding.
  useEffect(() => {
    if (siblingSourceId && siblingSource?.hostId) return;
    if (!prefillSettled) return;
    // The panel waits to learn which host is this Mac before it picks any place.
    if (floating && panel.pending) return;
    if (!onboardingHostSettled.current) {
      if (onboardingHost.pending) return;
      onboardingHostSettled.current = true;
      const onboardingTarget = (hosts ?? []).find((h) => h.host_id === onboardingHost.hostId);
      if (
        onboardingHost.hostId &&
        !sandboxSelected &&
        selectedHostId === null &&
        // The panel takes only a host it offers, like the remembered pick below.
        (!floating || (onboardingTarget && panelAllowsHost(panelHostId, onboardingTarget)))
      ) {
        writeLastHostChoice(onboardingHost.hostId);
        setSelectedHostId(onboardingHost.hostId);
        return;
      }
    }
    if (sandboxSelected) return;
    if (selectedHostId !== null) return;

    // Read the persisted pick once, as a mount-time seed — deliberately NOT a
    // dependency: it only matters until the slot is filled, and re-running on
    // its value would fight an explicit in-session selection.
    const lastChoice = readLastHostChoice();
    if (lastChoice === SANDBOX_HOST_CHOICE) {
      // Wait for the server-info probe before acting on a sandbox pick: until
      // it resolves we don't know whether the sandbox is offered, and falling
      // through to a connected host would strand the returning sandbox user
      // (this effect wouldn't re-run to correct it once a host is set).
      if (info === "loading") return;
      if (managedSandboxesEnabled) {
        setSandboxSelected(true);
        setSandboxProvider(defaultSandboxProvider());
        return;
      }
      // Sandbox no longer offered (e.g. the server dropped it) — fall through.
    } else if (lastChoice) {
      // Restore offline hosts too; availability gates creation, not selection.
      // Wait for the list so a remembered host cannot lose to a default.
      if (hostsLoading) return;
      const stored = (hosts ?? []).find((h) => h.host_id === lastChoice);
      if (stored && (!floating || panelAllowsHost(panelHostId, stored))) {
        setSelectedHostId(stored.host_id);
        return;
      }
      // A transient host-list gap must not replace the saved VM with the local
      // or sandbox default. Leave the slot empty until it returns or the user picks again.
      // The panel hides that host, so it takes its default.
      if (!floating) return;
    }

    if (info === "loading") return;
    if (managedSandboxesEnabled) {
      setSandboxSelected(true);
      setSandboxProvider(defaultSandboxProvider());
      return;
    }
    const online = (hosts ?? []).filter((h) => h.status === "online");
    // Prefer this Mac so the panel's default matches the shell's identity.
    const firstOnline =
      (floating ? online.find((h) => h.host_id === panelHostId) : undefined) ?? online[0];
    if (firstOnline) setSelectedHostId(firstOnline.host_id);
  }, [
    hosts,
    hostsLoading,
    selectedHostId,
    sandboxSelected,
    managedSandboxesEnabled,
    info,
    prefillSettled,
    defaultSandboxProvider,
    onboardingHost.pending,
    onboardingHost.hostId,
    siblingSourceId,
    siblingSource?.hostId,
    floating,
    panel.pending,
    panelHostId,
  ]);

  // Fall back to the host's home directory when it has no recorded recents, so
  // the working-directory field is pre-filled and the user can send in one
  // click. Derived from the same home listing the picker uses (entries carry
  // absolute paths); only fetched when there's no recent to fall back to.
  const needsHomeFallback = selectedHostId !== null && recent.length === 0;
  const {
    data: homeListing,
    isLoading: homeListingLoading,
    isPlaceholderData: homeListingIsPlaceholder,
  } = useHostFilesystem(selectedHostId, needsHomeFallback ? "" : null);
  // The hook serves the PREVIOUS query's data as a placeholder while a new
  // fetch is in flight (an anti-flicker nicety for the picker), so right
  // after a host switch the listing briefly belongs to the old host.
  // Deriving home from it would seed the old host's path and lock the
  // once-per-host guard below — treat placeholder data as not-yet-loaded.
  const derivedHome = useMemo(
    () => (homeListingIsPlaceholder ? null : deriveHomeDir(homeListing?.entries ?? [])),
    [homeListing, homeListingIsPlaceholder],
  );

  // Fill the branch field with a unique auto-generated name so the user can
  // spin up a throwaway worktree without inventing one. Uses the secure-context-
  // safe UUID helper (a plain-http self-hosted origin has no `crypto.randomUUID`);
  // the short prefix keeps the dir/branch readable (worktree-1a2b3c4d).
  const generateBranchName = useCallback(() => {
    const suffix = randomUUID().replace(/-/g, "").slice(0, 8);
    const name = `worktree-${suffix}`;
    setBranchName(name);
    return name;
  }, []);
  // The project's stored default base branch (Project settings), trimmed. Wins
  // over the user-global default (Settings › Git); an unset project default
  // falls through to the global one, then to blank (fork from current branch).
  const projectBaseBranch = storedProjectConfig?.base_branch?.trim() || null;

  // The path the once-per-host auto-seed WOULD land on: the most-recent path,
  // else the derived home. Exposed as a memo so we can probe its repo for
  // worktrees before committing to it (see the fork-fresh redirect below).
  const autoSeedCandidate = useMemo(() => recent[0] ?? derivedHome ?? null, [recent, derivedHome]);
  // "Fork fresh from default": when the project defines a default base branch,
  // a fresh new-chat must NOT silently continue in the last-used worktree — it
  // should fork a new branch off that default. The auto-seed can land on a
  // linked worktree (a recent path that happens to be one), which prefills its
  // branch and suppresses the base-branch fill. So when a default is set, probe
  // the seed candidate's repo and redirect the seed to the MAIN work tree. Only
  // armed until the host is seeded (the once-per-host guard), and skipped for
  // sandboxes (no host worktrees).
  const forkFreshArmed =
    !siblingSourceId &&
    prefillSettled &&
    selectedHostId !== null &&
    !sandboxSelected &&
    projectBaseBranch !== null &&
    seededHostRef.current !== selectedHostId &&
    autoSeedCandidate !== null;
  const {
    data: seedWorktrees,
    isPlaceholderData: seedWorktreesArePlaceholder,
    isError: seedWorktreesErrored,
  } = useHostWorktrees(
    forkFreshArmed ? selectedHostId : null,
    forkFreshArmed ? autoSeedCandidate : null,
  );
  // Resolve the fork-fresh redirect to a STABLE value so the seed effect can
  // depend on the decision, not the worktree array (whose identity churns every
  // render). `undefined` = probe still loading (wait); `null` = not armed or no
  // redirect (seed the candidate as-is); a string = the MAIN repo path to
  // redirect the seed to (the candidate is a linked worktree we should fork off
  // the project default instead of reusing).
  const forkFreshMainPath = useMemo<string | null | undefined>(() => {
    if (!forkFreshArmed) return null;
    // A failed probe leaves no data. Keep the candidate as-is instead of
    // waiting forever and leaving the workspace blank.
    if (seedWorktreesErrored) return null;
    if (seedWorktreesArePlaceholder || seedWorktrees === undefined) return undefined;
    const norm = normalizeWorkspacePath(autoSeedCandidate);
    const candIsLinkedWorktree = seedWorktrees.some(
      (w) => !w.is_main && normalizeWorkspacePath(w.path) === norm,
    );
    const mainPath = seedWorktrees.find((w) => w.is_main)?.path ?? null;
    return candIsLinkedWorktree && mainPath !== null ? mainPath : null;
  }, [
    forkFreshArmed,
    seedWorktrees,
    seedWorktreesArePlaceholder,
    seedWorktreesErrored,
    autoSeedCandidate,
  ]);

  // Seed the working directory once per host, into an empty field only, so an
  // explicit pick isn't clobbered. Prefer the most-recent path; else the
  // derived home (which can arrive a render later, hence the dep). Holds
  // off while a project prefill is deciding on a workspace of its own.
  useEffect(() => {
    if (!prefillSettled) return;
    if (selectedHostId === null) return;
    if (seededHostRef.current === selectedHostId) return;
    if (autoSeedCandidate === null) return;
    // Fork-fresh redirect pending: wait for the probe rather than seeding the
    // wrong path (and locking the once-per-host guard).
    if (forkFreshMainPath === undefined) return;

    const didForkFresh = forkFreshMainPath !== null;
    const candidate = didForkFresh ? forkFreshMainPath : autoSeedCandidate;
    seededHostRef.current = selectedHostId;
    // Seed into an empty field only, so a config-supplied (or explicitly
    // picked) workspace isn't clobbered.
    const seededWorkspace = workspace === "";
    if (seededWorkspace) {
      workspaceFromConfigRef.current = false;
      setWorkspace((current) => current || candidate);
    }
    // Fork fresh only when we actually seeded the redirect AND no branch is set
    // — a project that supplies its own workspace keeps a plain launch, and a
    // branch typed/picked while the probe was loading isn't overwritten (the
    // same guards the opt-in-worktree effect below enforces).
    if (didForkFresh && seededWorkspace && branchName === "") {
      // Preempt the opt-in-worktree effect so it can't also seed a branch, then
      // name one here to fork fresh off the project default. Store the ref in
      // the raw representation that effect compares against (workspaceTrimmed).
      worktreeSeededForRef.current = candidate;
      // Not tracked as a retractable auto-seed: this fork-fresh branch is driven
      // by the project's base_branch (to fork off it), independent of the
      // worktree default, so it must survive the default being toggled off.
      generateBranchName();
    }
  }, [
    selectedHostId,
    autoSeedCandidate,
    prefillSettled,
    forkFreshMainPath,
    workspace,
    branchName,
    generateBranchName,
  ]);

  // A pick only wins while it exists in the list — a persisted id whose
  // agent has since been unregistered (or hidden) falls back to the default.
  // The pending custom agent sentinel also wins when set.
  // A configured agent absent from templates and the first 30 Mine sessions
  // stays unavailable until the user explicitly chooses another agent.
  const configuredAgentUnavailable =
    projectParam !== "" &&
    prefillConfig?.agentId != null &&
    agents !== undefined &&
    !agentsArePlaceholder &&
    !agentList.some((a) => a.id === prefillConfig.agentId);
  // While the list is catalog-only placeholder data, a persisted pick that
  // isn't in it yet may be a scan-discovered agent still loading — hold the
  // selection empty instead of silently defaulting to the first catalog row.
  const pickUnresolvedOnPlaceholder =
    agentsArePlaceholder &&
    pickedAgentId !== null &&
    pickedAgentId !== PENDING_AGENT_ID &&
    !agentList.some((a) => a.id === pickedAgentId);
  const selectedHost = allHosts.find((host) => host.host_id === selectedHostId);
  // Readiness is meaningful only for a connected host; managed sandboxes
  // provision their own tooling and should not drive fallback warnings.
  const harnessWarningHost = !sandboxSelected ? selectedHost : undefined;
  const rememberedNativeAgent = harnessEntries.find((agent) => agent.id === pickedAgentId);
  const rememberedHarnessResolution = useMemo(
    () =>
      resolveHarnessPreference(
        harnessEntries.map((agent) => ({
          harness: nativeCodingAgentForAvailableAgent(agent)?.harness ?? agent.harness ?? "",
          readiness: harnessReadinessOnHost(agent.harness, harnessWarningHost),
          value: agent,
        })),
        rememberedNativeAgent?.harness,
      ),
    [harnessEntries, harnessWarningHost, rememberedNativeAgent?.harness],
  );
  const automaticHarnessFallback =
    projectParam === "" &&
    !sandboxSelected &&
    !agentExplicitlySelectedRef.current &&
    rememberedNativeAgent != null &&
    rememberedHarnessResolution.source === "fallback"
      ? rememberedHarnessResolution
      : null;
  const pendingAgentAllowedOnTarget = !sandboxSelected || bundleWorkspacesSupported;
  const defaultEffectiveAgentId =
    pickedAgentId === PENDING_AGENT_ID && pendingAgent !== null && pendingAgentAllowedOnTarget
      ? PENDING_AGENT_ID
      : agentList.some((a) => a.id === pickedAgentId)
        ? pickedAgentId
        : configuredAgentUnavailable || pickUnresolvedOnPlaceholder
          ? null
          : (agentsLoading || prefillConfig === undefined) &&
              agentList.some((agent) => agent.id === cachedPickerOptions?.agent.id)
            ? cachedPickerOptions!.agent.id
            : // No remembered pick: use the configured default, else the first agent.
              (agentList.find((agent) => agent.name === curation.defaultAgentName)?.id ??
              agentList[0]?.id ??
              null);
  const effectiveAgentId = automaticHarnessFallback?.candidate?.value.id ?? defaultEffectiveAgentId;
  // The remembered agent is not one this deployment offers, so the configured
  // default runs in its place. Drives the harness re-seed below: an override
  // belongs to the agent it was stored under, not to whatever runs instead.
  const curationRejectedTheRememberedPick =
    curation.restrictToAgentNames.size > 0 &&
    agents !== undefined &&
    !agentsArePlaceholder &&
    pickedAgentId !== null &&
    pickedAgentId !== PENDING_AGENT_ID &&
    !agentList.some((agent) => agent.id === pickedAgentId);
  const selectedAgent = useMemo(
    () =>
      effectiveAgentId === PENDING_AGENT_ID && pendingAgent
        ? ({
            id: PENDING_AGENT_ID,
            name: pendingAgent.name,
            display_name: pendingAgent.name,
            description: pendingAgent.description ?? null,
            harness: pendingAgent.harness ?? null,
            skills: [],
          } satisfies AvailableAgent)
        : agentList.find((a) => a.id === effectiveAgentId),
    [agentList, effectiveAgentId, pendingAgent],
  );
  // The selected native harness persists and restores harness-specific model,
  // effort, and permission knobs.
  const selectedNativeHarness = nativeCodingAgentForAvailableAgent(selectedAgent)?.harness ?? null;
  const selectedNativeCodingAgent = nativeCodingAgentForAvailableAgent(selectedAgent);
  // Only harnesses whose workspace trust Omnigent answers at launch show the notice.
  const workspaceTrustPreAnsweredHarnesses = useWorkspaceTrustPreAnsweredHarnesses();
  const workspaceTrustDisclosure =
    selectedNativeCodingAgent &&
    workspaceTrustPreAnswered(selectedNativeCodingAgent.harness, workspaceTrustPreAnsweredHarnesses)
      ? workspaceTrustDisclosureCopy(selectedNativeCodingAgent.displayName)
      : null;
  // The harness this start runs: a brain-harness pick over the agent's own. Headless Genie
  // offers create-time permission modes through the same picker and the same submit.
  const effectiveHarness = pickedHarness ?? selectedAgent?.harness ?? null;
  const isGenieAgent = effectiveHarness === "genie";
  const permissionHarness = selectedNativeHarness ?? (isGenieAgent ? "genie" : null);
  const approvalModeTable = isGenieAgent ? GENIE_PERMISSION_MODES : CODEX_NATIVE_APPROVAL_MODES;
  // Probe only the selected, available harness. Older hosts without readiness
  // metadata remain eligible, matching the picker's setup warnings. A CLI that
  // missed its version check still launches, so its catalog stays loadable.
  const hostModelsBlocked = (harness: string) => {
    const unavailableReason = harnessUnavailableReasonOnHost(harness, selectedHost);
    return unavailableReason !== null && unavailableReason !== "cli-unresponsive";
  };
  // Native agy and model-capable ACP rows (Grok Build) read the host's generic catalog.
  const hostCatalogHarness = hostCatalogModelHarness(selectedAgent);
  const canLoadHostModels = (harness: string) =>
    (selectedNativeHarness ?? hostCatalogHarness) === harness &&
    hostSelected &&
    selectedHost?.status === "online" &&
    !hostModelsBlocked(harness);
  const {
    data: hostClaudeModelOptions,
    isLoading: hostClaudeModelsLoading,
    error: hostClaudeModelsError,
  } = useHostModelOptions(selectedHostId, "claude-native", canLoadHostModels("claude-native"), {
    poll: selectedNativeHarness === "claude-native",
  });
  const {
    data: hostCodexModelOptions,
    isLoading: hostCodexModelsLoading,
    error: hostCodexModelsError,
  } = useHostModelOptions(selectedHostId, "codex-native", canLoadHostModels("codex-native"), {
    poll: selectedNativeHarness === "codex-native",
  });
  const { data: hostPiModelOptions, isLoading: hostPiModelsLoading } = useHostModelOptions(
    selectedHostId,
    "pi-native",
    canLoadHostModels("pi-native"),
    { poll: selectedNativeHarness === "pi-native" },
  );
  const {
    data: hostCursorModelOptions,
    isLoading: hostCursorModelsLoading,
    error: hostCursorModelsError,
  } = useHostModelOptions(selectedHostId, "cursor-native", canLoadHostModels("cursor-native"), {
    poll: selectedNativeHarness === "cursor-native",
  });
  // Keep this host's cached choices while requests wait for readiness.
  // A fetched catalog, including an empty one, takes precedence.
  const cachedHostModels =
    cachedPickerOptions &&
    !sandboxSelected &&
    !cachedPickerOptions.sandboxSelected &&
    (selectedHostId === cachedPickerOptions.hostId ||
      (selectedHostId === null &&
        (hostsLoading || hosts?.some((host) => host.host_id === cachedPickerOptions.hostId))))
      ? cachedPickerOptions.models
      : undefined;
  const hostReadinessPending = hostSelected && (hostsLoading || selectedHost?.status === "offline");
  const availableHostModels = (
    harness: string,
    models: NativeModelOption[] | undefined,
    loading: boolean,
    cached?: NativeModelOption[],
  ) =>
    models ??
    (selectedNativeHarness !== harness ||
    loading ||
    hostReadinessPending ||
    hostModelsBlocked(harness) ||
    selectedHostId === null
      ? cached
      : undefined);
  const availableClaudeModels = availableHostModels(
    "claude-native",
    hostClaudeModelOptions,
    hostClaudeModelsLoading,
    cachedHostModels?.claude,
  );
  const availableCodexModels = availableHostModels(
    "codex-native",
    hostCodexModelOptions,
    hostCodexModelsLoading,
    cachedHostModels?.codex,
  );
  const availablePiModels = availableHostModels(
    "pi-native",
    hostPiModelOptions,
    hostPiModelsLoading,
    cachedHostModels?.pi,
  );
  const availableCursorModels = availableHostModels(
    "cursor-native",
    hostCursorModelOptions,
    hostCursorModelsLoading,
    cachedHostModels?.cursor,
  );
  const {
    data: hostDevinModelOptions,
    isLoading: hostDevinModelsLoading,
    error: hostDevinModelsError,
  } = useHostModelOptions(selectedHostId, "devin-native", canLoadHostModels("devin-native"), {
    poll: selectedNativeHarness === "devin-native",
  });
  const {
    data: hostCatalogModelRows,
    isLoading: hostCatalogModelsLoading,
    error: hostCatalogModelsError,
  } = useHostModelOptions(
    selectedHostId,
    hostCatalogHarness ?? "",
    hostCatalogHarness !== null && canLoadHostModels(hostCatalogHarness),
    { poll: hostCatalogHarness !== null },
  );
  const previewHarness = selectedNativeHarness ?? pickedHarness ?? selectedAgent?.harness ?? null;
  const previewSandboxProvider =
    sandboxProvider ?? (info !== "loading" ? info.sandbox_provider : null);
  const {
    preview: sandboxModels,
    previewsOffered: sandboxPreviewsOffered,
    previewEnabled: sandboxPreviewEnabled,
    defaultModelsEnabled: sandboxDefaultModelsEnabled,
    sessionCatalog: sandboxSessionCatalog,
    inferenceConfigured: sandboxInferenceConfigured,
    pending: sandboxCatalogPending,
    unsupported: sandboxSelectedUnsupported,
    boundCatalogError: sandboxBoundCatalogError,
    defaultCatalogError: sandboxDefaultCatalogError,
    catalog: sandboxCatalog,
  } = useNewSandboxModelCatalog(
    previewSandboxProvider,
    previewHarness,
    effectiveAgentId,
    cacheUser,
    sandboxSelected,
  );
  // Only harness rows gray out; agents can switch brains, so the submit check blocks them.
  const sandboxPreviewEntries = useMemo(
    () =>
      harnessEntries.flatMap((agent) => {
        const harness = nativeCodingAgentForAvailableAgent(agent)?.harness ?? agent.harness;
        return harness ? [{ agentId: agent.id, harness }] : [];
      }),
    [harnessEntries],
  );
  const { unsupported: sandboxUnsupportedAgents, prefetch: prefetchSandboxPreviews } =
    useSandboxUnsupportedAgents(
      previewSandboxProvider,
      sandboxPreviewEntries,
      cacheUser,
      sandboxPreviewsOffered,
    );
  // Harnesses the selected profile declares; null when it doesn't say, so nothing is gated.
  const sandboxProfileHarnesses = useMemo(() => {
    const declared = sandboxSelected ? currentSandboxProfile?.harnesses : null;
    return declared ? new Set(declared.map(profileHarnessId)) : null;
  }, [sandboxSelected, currentSandboxProfile]);
  const sandboxProfileName = currentSandboxProfile?.name;
  // Gates only harnesses the client can name: native-registry rows, in-process SDK
  // harnesses and SDK labels. Plugin and acp:<slug> ids stay ungated here; the server
  // checks the same list at create.
  const profileGatedHarness = useCallback(
    (harness: string | null | undefined): string | null => {
      if (!harness || harness === AUTO_HARNESS_ID) return null;
      const canonical = profileHarnessId(harness);
      return nativeCodingAgentForHarness(canonical) ||
        isSdkHarness(canonical) ||
        Object.hasOwn(brainHarnessLabelsAll, canonical)
        ? canonical
        : null;
    },
    [brainHarnessLabelsAll],
  );
  const sandboxHarnessBlocked = (harness: string | null | undefined): boolean => {
    const gated = profileGatedHarness(harness);
    return (
      sandboxProfileHarnesses !== null && gated !== null && !sandboxProfileHarnesses.has(gated)
    );
  };
  const sandboxBlockedReasons = useMemo(
    () =>
      new Map(
        harnessEntries.flatMap((agent): [string, HarnessBlockedReason][] => {
          const harness = profileGatedHarness(
            nativeCodingAgentForAvailableAgent(agent)?.harness ?? agent.harness,
          );
          if (
            sandboxProfileHarnesses !== null &&
            harness !== null &&
            !sandboxProfileHarnesses.has(harness)
          ) {
            return [
              [
                agent.id,
                {
                  badge: "Not installed",
                  message: notInstalledOnProfileMessage(agent.display_name, sandboxProfileName),
                },
              ],
            ];
          }
          if (!sandboxUnsupportedAgents.has(agent.id)) return [];
          const reason = sandboxUnsupportedAgents.get(agent.id);
          return [
            [
              agent.id,
              {
                badge: "No models available",
                message: reason ?? noReachableModelsMessage(agent.display_name),
              },
            ],
          ];
        }),
      ),
    [
      sandboxUnsupportedAgents,
      harnessEntries,
      sandboxProfileHarnesses,
      sandboxProfileName,
      profileGatedHarness,
    ],
  );

  const sandboxHasModelCatalog = sandboxInferenceConfigured || sandboxDefaultModelsEnabled;
  const sandboxBlockedName =
    selectedNativeHarness === null && pickedHarness !== null
      ? (brainHarnessLabelsAll[pickedHarness] ?? pickedHarness)
      : selectedAgent?.display_name;
  // Agents can switch brains, so the submit check covers the harness that would launch.
  const sandboxProfileHarnessError = sandboxHarnessBlocked(previewHarness)
    ? notInstalledOnProfileMessage(sandboxBlockedName, sandboxProfileName)
    : null;
  const sandboxCatalogError = sandboxSelectedUnsupported
    ? (sandboxModels.data?.error ?? noReachableModelsMessage(sandboxBlockedName))
    : sandboxBoundCatalogError;
  // Saved session rows keep the harness's in-session effort ladder.
  const sandboxEffortLevels = useCallback(
    (models: readonly NativeModelOption[], model: string | null | undefined): readonly string[] =>
      sandboxSessionCatalog !== undefined
        ? (nativeEffortOptions(previewHarness, models, model) ?? []).map((option) => option.value)
        : codexEffortLevelsForModel(models, model),
    [sandboxSessionCatalog, previewHarness],
  );
  // With no sandbox catalog for the harness, a bare launch runs the harness's own default.
  const sandboxUsesHarnessDefault =
    sandboxSelected &&
    info !== "loading" &&
    !sandboxCatalogError &&
    (!sandboxPreviewEnabled || sandboxModels.data?.status === "unconfigured");
  const claudeModelOptions = useMemo(
    () =>
      sandboxSelected
        ? newSandboxModelOptions(
            "claude-native",
            sandboxCatalog,
            sandboxCatalogPending || Boolean(sandboxCatalogError),
          )
        : (availableClaudeModels ?? []).map((option) => ({
            id: option.id,
            model: option.model,
            displayName: nativeModelLabel(option),
            // Keep the catalog's default marker: the Default row names the
            // model a bare launch truly runs, for claude exactly as codex.
            isDefault: option.isDefault,
            source: option.source,
          })),
    [
      availableClaudeModels,
      sandboxSelected,
      sandboxCatalog,
      sandboxCatalogPending,
      sandboxCatalogError,
    ],
  );
  const codexModelOptions = useMemo(
    () => (sandboxSelected ? (sandboxCatalog ?? []) : (availableCodexModels ?? [])),
    [availableCodexModels, sandboxSelected, sandboxCatalog],
  );
  // Devin model *families* (claude-opus-5, swe-2, …). Effort is a separate
  // axis Omnigent carries as reasoning_effort and the runner recombines onto
  // the id at launch (resolve_devin_launch_model), so the list stays short
  // instead of enumerating every effort variant.
  const devinModelOptions = useMemo(
    () => (sandboxSelected ? (sandboxCatalog ?? []) : (hostDevinModelOptions ?? [])),
    [hostDevinModelOptions, sandboxSelected, sandboxCatalog],
  );
  const hostCatalogModelOptions = useMemo(
    () => (sandboxSelected ? [] : (hostCatalogModelRows ?? [])),
    [hostCatalogModelRows, sandboxSelected],
  );
  const piModelOptions = useMemo(
    () =>
      sandboxSelected
        ? (sandboxCatalog ?? [])
        : (availablePiModels ?? []).map((option) => ({
            id: option.id,
            model: option.model,
            displayName: nativeModelLabel(option),
            isDefault: option.isDefault,
            source: option.source,
          })),
    [availablePiModels, sandboxSelected, sandboxCatalog],
  );
  // Base Cursor models from the host's `cursor-agent models`; each id is a
  // valid `--model` value for the first cursor-agent process.
  const cursorModelOptions = useMemo(
    () => (sandboxSelected ? (sandboxCatalog ?? []) : (availableCursorModels ?? [])),
    [availableCursorModels, sandboxSelected, sandboxCatalog],
  );
  const supportsPermissionMode = nativeAgentHasCapability(selectedAgent, "permissionMode");
  const supportsDevinMode = nativeAgentHasCapability(selectedAgent, "devinMode");
  const supportsApprovalMode =
    nativeAgentHasCapability(selectedAgent, "approvalMode") || isGenieAgent;
  // The agent and harness the Genie mode was last seeded for. A restored Genie draft starts
  // seeded for its own agent, so its mode stays; Codex drafts share the same mode values.
  const genieSeededForRef = useRef<string | null>(
    GENIE_PERMISSION_MODES.some((mode) => mode.value === restoredDraft?.approvalMode)
      ? `${restoredDraft?.pickedAgentId ?? ""}|${pickedHarness ?? ""}`
      : null,
  );
  const readRememberedRef = useRef(readRememberedHarnessOptions);
  readRememberedRef.current = readRememberedHarnessOptions;
  const selectedAgentId = selectedAgent?.id;
  useEffect(() => {
    // Until the agent resolves, its harness isn't known, so a restored seed stays.
    if (selectedAgentId === undefined) return;
    if (!isGenieAgent) {
      genieSeededForRef.current = null;
      return;
    }
    const seedKey = `${selectedAgentId}|${pickedHarness ?? ""}`;
    if (genieSeededForRef.current === seedKey) return;
    genieSeededForRef.current = seedKey;
    const remembered = readRememberedRef.current("genie").mode;
    setApprovalMode(
      GENIE_PERMISSION_MODES.some((mode) => mode.value === remembered)
        ? (remembered as string)
        : GENIE_DEFAULT_PERMISSION_MODE,
    );
    setBypassSandbox(false);
  }, [isGenieAgent, selectedAgentId, pickedHarness]);
  const supportsCursorMode = nativeAgentHasCapability(selectedAgent, "cursorMode");
  const supportsDevinPermission = nativeAgentHasCapability(selectedAgent, "devinPermission");
  const supportsAgySkipPermissions = nativeAgentHasCapability(selectedAgent, "skipPermissions");
  const supportsModelPicker = nativeAgentHasCapability(selectedAgent, "modelPicker");
  const hideUnconfiguredHarnesses = useMemo(() => readHideUnconfiguredHarnesses(), []);
  // Smart Routing as a Model choice is offered on the two native harnesses
  // whose running CLI accepts a per-turn model switch (the server injects
  // ``/model`` when cost_control_mode_override is "on"). Everything else routes
  // via the fully-auto harness instead, which picks harness + model up front.
  // Each family gates on its OWN source: the external router's apply layer
  // rewrites the model through the workspace Unity Gateway, so a host whose Claude
  // Code runs off something else falls back to the built-in judge for that
  // family instead of losing the row — and loses it only when neither router
  // can answer.
  const smartRoutingEligible =
    !sandboxHasModelCatalog &&
    smartRoutingEnabled &&
    selectedNativeHarness !== null &&
    SMART_ROUTING_ARMS.some((harness) => harness === selectedNativeHarness) &&
    smartRoutingSourceFor({
      externalConfigured: externalRoutingConfigured,
      ossConfigured: ossRoutingConfigured,
      gatewayBacked: hostBacksHarnessWithGateway(harnessWarningHost, selectedNativeHarness),
    }) !== null;
  // Top-level Smart Routing (the "Harnesses" row, no bundle agent): the router
  // picks native Claude Code or Codex per task. It rides a placeholder wrapper
  // agent for the create call, so the pick lives in pickedHarness alone.
  const smartRoutingHarnessSelected = pickedHarness === AUTO_NATIVE_HARNESS_ID;
  const selectedAgentHasAdvancedSettings = agentHasAdvancedSettings(
    selectedAgent,
    brainHarnessLabelsAll,
  );
  const brainRoutable = SMART_ROUTING_ARMS.every(
    (harness) =>
      smartRoutingSourceFor({
        externalConfigured: externalRoutingConfigured,
        ossConfigured: ossRoutingConfigured,
        gatewayBacked: hostBacksHarnessWithGateway(harnessWarningHost, harness),
      }) !== null,
  );
  const brainHarnessLabels = useMemo(() => {
    if (brainRoutable) return brainHarnessLabelsAll;
    const { [AUTO_HARNESS_ID]: _dropped, ...rest } = brainHarnessLabelsAll;
    return rest;
  }, [brainHarnessLabelsAll, brainRoutable]);
  const isEntryConfigurable = (agent: AvailableAgent) =>
    (sandboxHasModelCatalog && agent.id === effectiveAgentId) ||
    nativeAgentHasModelSettings(agent) ||
    hostCatalogModelHarness(agent) !== null ||
    agentHasAdvancedSettings(agent, brainHarnessLabelsAll);
  // Only an eligible harness can display active per-turn Smart Routing.
  const routingOn = smartRoutingEligible && costControlMode === "on";
  // Both fully-auto flavors own harness and model, but only top-level Smart
  // Routing changes the composer identity; a bundle keeps its agent identity.
  const autoRoutingSelected =
    smartRoutingHarnessSelected ||
    (pickedHarness === AUTO_HARNESS_ID &&
      selectedAgent?.harness != null &&
      selectedAgent.harness in brainHarnessLabelsAll);
  const configSummary = useMemo((): { label: string; value: string }[] => {
    const sourceRows = (options: readonly NativeModelOption[]) => {
      if (routingOn) return [];
      if (sandboxHasModelCatalog && sandboxModels.data?.provider_label) {
        return [{ label: "Connection", value: sandboxModels.data.provider_label }];
      }
      const source =
        options.find((option) => option.id === pickedModel)?.source ??
        options.find((option) => option.source)?.source;
      return modelConfigurationSourceRows(source);
    };
    if (sandboxHasModelCatalog && selectedNativeHarness === null) {
      const model = sandboxCatalog?.find((row) => row.id === pickedModel);
      return [
        {
          label: "Model",
          value: model ? nativeModelLabel(model) : defaultModelLabel(sandboxCatalog ?? []),
        },
        ...(pickedEffort ? [{ label: "Effort", value: normalizeEffortLabel(pickedEffort) }] : []),
        ...(sandboxModels.data?.provider_label
          ? [{ label: "Connection", value: sandboxModels.data.provider_label }]
          : []),
        // The provider owns the model rows, but Genie's mode is still the user's pick.
        ...(isGenieAgent && !smartRoutingHarnessSelected
          ? [
              {
                label: "Permission mode",
                value:
                  approvalModeTable.find((m) => m.value === approvalMode)?.label ?? approvalMode,
              },
            ]
          : []),
      ];
    }
    if (smartRoutingHarnessSelected) {
      // Routing doesn't carry a previous harness's mode. A server that predates the
      // Smart Routing approval choice leaves each routed CLI on its own default.
      const approval = SMART_ROUTING_APPROVAL_OPTIONS.find(
        (option) => option.value === smartRoutingApproval,
      );
      return [
        {
          label: "Permission mode",
          value:
            smartRoutingApprovalSupported && approval ? approval.label : AUTO_PERMISSION_MODE.label,
        },
      ];
    }
    if (supportsModelPicker && !supportsPermissionMode && !supportsCursorMode) {
      const modelValue =
        piModelOptions.find((model) => model.id === pickedModel)?.displayName ??
        defaultModelLabel(piModelOptions);
      const thinkingLevelValue = normalizeEffortLabel(pickedEffort);
      return [
        { label: "Model", value: modelValue },
        ...(selectedNativeHarness === "pi-native" && thinkingLevelValue
          ? [{ label: "Thinking level", value: thinkingLevelValue }]
          : []),
        ...sourceRows(piModelOptions),
      ];
    }
    if (supportsPermissionMode) {
      const modelValue = visibleModelLabel(
        routingOn
          ? SMART_ROUTING_LABEL
          : (claudeModelOptions.find((m) => m.id === pickedModel)?.displayName ??
              defaultModelLabel(claudeModelOptions)),
      );
      // Routing owns effort per turn, so the summary shows an em-dash.
      const effortValue = routingOn
        ? EFFORT_UNAVAILABLE_PLACEHOLDER
        : normalizeEffortLabel(pickedEffort);
      const permissionValue =
        CLAUDE_NATIVE_PERMISSION_MODES.find((m) => m.value === permissionMode)?.label ??
        permissionMode;
      return [
        { label: "Model", value: modelValue },
        ...(effortValue ? [{ label: "Effort", value: effortValue }] : []),
        { label: "Permission mode", value: permissionValue },
        ...sourceRows(claudeModelOptions),
      ];
    }
    // Codex folds routing into its Model row, so report it the same way Claude
    // does above rather than as a separate toggle row.
    const routingRow: { label: string; value: string }[] = routingOn
      ? [{ label: "Model", value: SMART_ROUTING_LABEL }]
      : [];
    if (supportsApprovalMode) {
      const isCodex = nativeCodingAgentForAvailableAgent(selectedAgent)?.harness === "codex-native";
      // Bypass takes precedence over the underlying approval preset in the hand menu.
      const approvalValue =
        isCodex && bypassSandbox
          ? CODEX_NATIVE_BYPASS_APPROVAL_OPTION.label
          : (approvalModeTable.find((m) => m.value === approvalMode)?.label ?? approvalMode);
      const pickedCodexRow = codexModelOptions.find((m) => m.id === pickedModel);
      const modelRows =
        routingOn || !isCodex
          ? routingRow
          : [
              {
                label: "Model",
                value: visibleModelLabel(
                  pickedCodexRow
                    ? nativeModelLabel(pickedCodexRow)
                    : defaultModelLabel(codexModelOptions),
                ),
              },
            ];
      const effortRows =
        !isCodex || (!routingOn && !pickedEffort)
          ? []
          : [
              {
                label: "Effort",
                value: routingOn
                  ? EFFORT_UNAVAILABLE_PLACEHOLDER
                  : normalizeEffortLabel(pickedEffort),
              },
            ];
      // A Default agent running Genie keeps the SDK row its approval-mode branch would drop.
      const genieSdkRows = isGenieAgent
        ? [{ label: "SDK", value: brainHarnessLabelsAll[effectiveHarness ?? ""] ?? "Genie" }]
        : [];
      return [
        ...genieSdkRows,
        ...modelRows,
        ...effortRows,
        { label: "Permission mode", value: approvalValue },
        ...(isCodex ? sourceRows(codexModelOptions) : []),
      ];
    }
    if (supportsCursorMode) {
      const modeValue =
        CURSOR_NATIVE_EXEC_MODES.find((m) => m.value === cursorExecMode)?.label ?? cursorExecMode;
      // Cursor is not a Smart Routing arm, so its Model row never shows routing.
      const pickedCursorRow = cursorModelOptions.find((m) => m.id === pickedModel);
      return [
        {
          label: "Model",
          value: visibleModelLabel(
            pickedCursorRow
              ? nativeModelLabel(pickedCursorRow)
              : defaultModelLabel(cursorModelOptions),
          ),
        },
        { label: "Mode", value: modeValue },
        ...sourceRows(cursorModelOptions),
      ];
    }
    // Native agy and model-capable ACP rows name the host catalog's model.
    const hostCatalogSummaryRows =
      hostCatalogHarness === null
        ? []
        : [
            {
              label: "Model",
              value: visibleModelLabel(
                hostCatalogModelOptions.find((m) => m.id === pickedModel)?.displayName ??
                  defaultModelLabel(hostCatalogModelOptions),
              ),
            },
          ];
    if (supportsAgySkipPermissions) {
      const skipValue =
        AGY_NATIVE_SKIP_MODES.find((m) => m.value === agySkipMode)?.label ?? agySkipMode;
      return [
        ...hostCatalogSummaryRows,
        { label: "Permission mode", value: skipValue },
        ...routingRow,
      ];
    }
    if (hostCatalogSummaryRows.length > 0) return hostCatalogSummaryRows;
    // A builtin ACP CLI row has no SDK to name.
    if (isAcpHarnessAgent(selectedAgent) && !selectedAgent?.mine) return routingRow;
    if (supportsDevinPermission) {
      const devinValue =
        DEVIN_NATIVE_PERMISSION_MODES.find((m) => m.value === devinPermissionMode)?.label ??
        devinPermissionMode;
      return [{ label: "Permission mode", value: devinValue }, ...routingRow];
    }
    if (selectedAgent?.harness != null && selectedAgent.harness in brainHarnessLabelsAll) {
      const active = pickedHarness ?? selectedAgent.harness;
      return [{ label: "SDK", value: brainHarnessLabelsAll[active] ?? active }, ...routingRow];
    }
    return routingRow;
  }, [
    sandboxHasModelCatalog,
    sandboxCatalog,
    sandboxModels.data?.provider_label,
    smartRoutingHarnessSelected,
    smartRoutingApprovalSupported,
    smartRoutingApproval,
    supportsPermissionMode,
    supportsApprovalMode,
    supportsCursorMode,
    supportsAgySkipPermissions,
    supportsDevinPermission,
    devinPermissionMode,
    supportsModelPicker,
    selectedAgent,
    brainHarnessLabelsAll,
    routingOn,
    pickedModel,
    claudeModelOptions,
    codexModelOptions,
    piModelOptions,
    cursorModelOptions,
    pickedEffort,
    permissionMode,
    approvalMode,
    approvalModeTable,
    effectiveHarness,
    isGenieAgent,
    bypassSandbox,
    cursorExecMode,
    agySkipMode,
    pickedHarness,
    selectedNativeHarness,
    hostCatalogHarness,
    hostCatalogModelOptions,
  ]);
  const harnessTriggerDetails = configSummary.filter(
    (row) =>
      row.label === "SDK" ||
      row.label === "Model" ||
      row.label === "Effort" ||
      row.label === "Thinking level",
  );
  const permissionConfigRow = configSummary.find(
    (row) => row.label === "Permission mode" || row.label === "Mode",
  );
  const pickerModelOptions: readonly NativeModelOption[] = sandboxHasModelCatalog
    ? (sandboxCatalog ?? [])
    : supportsPermissionMode
      ? claudeModelOptions
      : selectedNativeHarness === "devin-native"
        ? devinModelOptions
        : selectedNativeHarness === "pi-native"
          ? piModelOptions
          : selectedNativeHarness === "cursor-native"
            ? cursorModelOptions
            : selectedNativeHarness === "codex-native"
              ? codexModelOptions
              : hostCatalogHarness !== null
                ? hostCatalogModelOptions
                : [];
  const pickerModelsLoading =
    sandboxCatalogPending ||
    (!sandboxSelected &&
      selectedHostId !== null &&
      (selectedNativeHarness === "claude-native"
        ? hostClaudeModelsLoading
        : selectedNativeHarness === "codex-native"
          ? hostCodexModelsLoading
          : selectedNativeHarness === "pi-native"
            ? hostPiModelsLoading
            : selectedNativeHarness === "devin-native"
              ? hostDevinModelsLoading
              : selectedNativeHarness === "cursor-native"
                ? hostCursorModelsLoading
                : hostCatalogHarness !== null
                  ? hostCatalogModelsLoading
                  : false));
  const pickerModelsError = sandboxSelected
    ? sandboxCatalogError || sandboxDefaultCatalogError
      ? new Error((sandboxCatalogError ?? sandboxDefaultCatalogError)!)
      : null
    : selectedNativeHarness === "claude-native"
      ? hostClaudeModelsError
      : selectedNativeHarness === "codex-native"
        ? hostCodexModelsError
        : selectedNativeHarness === "devin-native"
          ? hostDevinModelsError
          : selectedNativeHarness === "cursor-native"
            ? hostCursorModelsError
            : hostCatalogHarness !== null
              ? hostCatalogModelsError
              : null;
  const modelLookupHarness = selectedNativeHarness ?? hostCatalogHarness;
  const modelCatalogLookupEnabled = sandboxSelected
    ? sandboxPreviewEnabled && sandboxInferenceConfigured
    : modelLookupHarness !== null && canLoadHostModels(modelLookupHarness);
  const modelCatalogAvailability: ModelCatalogAvailability | undefined =
    harnessTriggerDetails.some((row) => row.label === "Model") && !routingOn
      ? pickerModelOptions.length > 0
        ? "available"
        : !modelCatalogLookupEnabled || pickerModelsLoading
          ? "unknown"
          : "unavailable"
      : undefined;
  const pickerDataLoadingBesidesCatalog =
    agentsLoading ||
    (cachedPickerOptions !== null && (hostsLoading || info === "loading")) ||
    (projectParam !== "" &&
      (projectListLoading ||
        projectConfigLoading ||
        ((!prefillDone(prefill) || prefill.project !== projectParam) &&
          !agentsError &&
          !hostsError))) ||
    (!sandboxSelected &&
      !autoRoutingSelected &&
      !routingOn &&
      harnessTriggerDetails.some((row) => row.label === "Model") &&
      (hostsLoading || info === "loading" || pickerModelsLoading));
  const pickerDataLoading = sandboxCatalogPending || pickerDataLoadingBesidesCatalog;
  const pickerTarget = JSON.stringify([
    projectParam,
    selectedHostId,
    sandboxSelected,
    sandboxPreviewEnabled ? previewSandboxProvider : null,
    sandboxPreviewEnabled ? previewHarness : null,
  ]);
  const [pickerReadyTarget, setPickerReadyTarget] = useState<string | null>(null);
  // Keep one placeholder through host selection and saved-model restoration.
  // Cached background refreshes have data, so they never reset this readiness.
  useEffect(() => {
    setPickerReadyTarget(pickerDataLoading ? null : pickerTarget);
  }, [pickerDataLoading, pickerTarget]);
  // The embed shows an offline fallback after 1.5s; it carries no curation.
  const curationPending = info === "loading" || isBootFallbackInfo(info);
  const pickerLoading = pickerDataLoading || pickerReadyTarget !== pickerTarget || curationPending;
  const [interactiveCacheKey, setInteractiveCacheKey] = useState<string | null>(null);
  useEffect(() => {
    setInteractiveCacheKey(cachedPickerOptions ? pickerCacheKey : null);
  }, [cachedPickerOptions, pickerCacheKey]);
  // A cached roster is only safe to open once the server's curation is known:
  // before that it could show agents this deployment does not offer.
  const interactiveWhileLoading =
    cachedPickerOptions !== null &&
    interactiveCacheKey === pickerCacheKey &&
    !curationPending &&
    selectedAgent !== undefined &&
    (!harnessTriggerDetails.some((row) => row.label === "Model") ||
      pickerModelOptions.length > 0 ||
      routingOn);
  // Keep the menu open while only the sandbox catalog loads; submit stays gated.
  const pickerInteractiveWhileLoading =
    interactiveWhileLoading ||
    (sandboxPreviewEnabled && selectedAgent !== undefined && !pickerDataLoadingBesidesCatalog);
  const pickerOptions = useMemo<NewChatPickerOptions | null>(
    () =>
      selectedAgent && selectedAgent.id !== PENDING_AGENT_ID
        ? {
            agent: selectedAgent,
            agents: agentList,
            hostId: selectedHostId,
            sandboxSelected,
            model: pickedModel,
            models: {
              claude: availableClaudeModels,
              codex: availableCodexModels,
              pi: availablePiModels,
              cursor: availableCursorModels,
            },
          }
        : null,
    [
      selectedAgent,
      agentList,
      selectedHostId,
      sandboxSelected,
      pickedModel,
      availableClaudeModels,
      availableCodexModels,
      availablePiModels,
      availableCursorModels,
    ],
  );
  useEffect(() => {
    if (!pickerLoading) writeNewChatPickerOptionsCache(pickerCacheKey, pickerOptions);
  }, [
    pickerCacheKey,
    pickerLoading,
    pickerOptions,
    pickedAgentId,
    pickedHarness,
    pickedEffort,
    permissionMode,
    approvalMode,
    bypassSandbox,
    cursorExecMode,
    agySkipMode,
    costControlMode,
  ]);
  const cachedPermission = pickerLoading ? readNewChatPermissionCache(pickerCacheKey) : null;
  const permissionPreview = useMemo<NewChatPermissionPreview | null>(
    () =>
      selectedAgent
        ? {
            agent: { name: selectedAgent.name, harness: selectedAgent.harness },
            row: permissionConfigRow ?? null,
          }
        : null,
    [selectedAgent, permissionConfigRow],
  );
  useEffect(() => {
    if (!pickerLoading) writeNewChatPermissionCache(pickerCacheKey, permissionPreview);
  }, [pickerCacheKey, pickerLoading, permissionPreview]);
  const visiblePermissionRow =
    pickerLoading && !interactiveWhileLoading ? cachedPermission?.row : permissionConfigRow;
  const pickerEffortOptions = sandboxDefaultModelsEnabled
    ? sandboxEffortLevels(pickerModelOptions, pickedModel).map((value) => ({
        value,
        label: normalizeEffortLabel(value),
      }))
    : (nativeEffortOptions(selectedNativeHarness, pickerModelOptions, pickedModel) ?? []);
  const rememberPickerOptions = (harness: string, options: HarnessOptions) => {
    const picked = pickedOptionKeysRef.current.get(harness) ?? new Set<string>();
    for (const key of Object.keys(options)) picked.add(key);
    pickedOptionKeysRef.current.set(harness, picked);
    const previous = pickerEdits;
    setPickerEdits({
      agentId: effectiveAgentId,
      harness,
      pendingValidation: pickerLoading || previous?.pendingValidation === true,
      options: {
        ...(previous?.agentId === effectiveAgentId && previous.harness === harness
          ? previous.options
          : {}),
        ...options,
      },
    });
    writeHarnessOption(harness, options);
  };
  const selectPickerModel = (model: string) => {
    const selectionHarness =
      selectedNativeHarness ??
      hostCatalogHarness ??
      (sandboxHasModelCatalog ? previewHarness : null);
    if (!selectionHarness) return;
    // Every model-picker commit also settles the effort (routing and Fusion clear it).
    userPickedModelRef.current = true;
    userPickedEffortRef.current = true;
    if (model === MODEL_SELECT_SMART) {
      setPickedModel("");
      setPickedEffort("");
      setCostControlMode("on");
      rememberPickerOptions(selectionHarness, { routing: "on", model: "", effort: "" });
      return;
    }
    // Picking the Fusion family lands on its default combo id, which the Lead /
    // Effort / Sidekick selectors then refine.
    const fusionDescriptor = fusionOption(pickerModelOptions)?.fusion;
    if (fusionDescriptor !== undefined && model === fusionOption(pickerModelOptions)?.id) {
      setPickedModel(fusionDescriptor.default);
      setPickedEffort("");
      setCostControlMode(null);
      rememberPickerOptions(selectionHarness, {
        model: fusionDescriptor.default,
        effort: "",
        routing: "off",
      });
      return;
    }
    const picked = model === MODEL_SELECT_DEFAULT ? "" : model;
    // Gateway catalogs carry no default row, so Default keeps no effort.
    const effortModel = sandboxDefaultModelsEnabled
      ? picked
      : picked || codexModelOptions.find((option) => option.isDefault)?.id;
    const effort =
      (sandboxDefaultModelsEnabled || selectedNativeHarness === "codex-native") &&
      !(
        sandboxDefaultModelsEnabled
          ? sandboxEffortLevels(pickerModelOptions, effortModel)
          : codexEffortLevelsForModel(codexModelOptions, effortModel)
      ).includes(pickedEffort)
        ? ""
        : pickedEffort;
    setPickedModel(picked);
    setPickedEffort(effort);
    setCostControlMode(null);
    rememberPickerOptions(selectionHarness, { model: picked, effort, routing: "off" });
  };
  const selectPickerEffort = (effort: string) => {
    const selectionHarness =
      selectedNativeHarness ??
      hostCatalogHarness ??
      (sandboxHasModelCatalog ? previewHarness : null);
    if (!selectionHarness) return;
    const picked = effort === EFFORT_SELECT_NONE ? "" : effort;
    userPickedEffortRef.current = true;
    setPickedEffort(picked);
    // Record the visible routing "off" so the remembered-routing restore can't
    // turn it back on (and drop this effort) once the project pin is released.
    rememberPickerOptions(
      selectionHarness,
      smartRoutingEligible && costControlMode !== "on"
        ? { effort: picked, routing: "off" }
        : { effort: picked },
    );
  };
  const handleSetPickedHarness = useCallback(
    (harness: string | null, agentId?: string) => {
      setSmartRoutingDropped(null);
      setPickerEdits(null);
      setPickedHarness(harness);
      writeLastHarness(agentId ?? effectiveAgentId, harness);
      _setCostControlMode(isAutoHarness(harness) ? "on" : null);
    },
    [effectiveAgentId],
  );
  const activeSdk = selectedAgentHasAdvancedSettings
    ? (pickedHarness ?? selectedAgent?.harness ?? null)
    : null;
  const sdkEntries = selectedAgentHasAdvancedSettings
    ? Object.entries(brainHarnessLabels).filter(
        ([id]) =>
          id === activeSdk ||
          !hideUnconfiguredHarnesses ||
          !harnessUnconfiguredOnHost(id, harnessWarningHost),
      )
    : [];
  // Devin Fusion: the composed `fusion-…` variant id IS the model, so it lands
  // in pickedModel with no separate effort (the lead effort is baked in).
  const pickerFusion = fusionOption(pickerModelOptions)?.fusion;
  const pickerFusionIsDefault = fusionOption(pickerModelOptions)?.isDefault === true;
  const fusionSelected =
    pickerFusion !== undefined &&
    (isFusionModelUid(pickedModel) || (pickedModel === "" && pickerFusionIsDefault));
  const fusionModelUid = isFusionModelUid(pickedModel)
    ? pickedModel
    : (pickerFusion?.default ?? "");
  const selectFusionModel = (modelUid: string) => {
    if (!selectedNativeHarness) return;
    userPickedModelRef.current = true;
    userPickedEffortRef.current = true;
    setPickedModel(modelUid);
    setPickedEffort("");
    setCostControlMode(null);
    rememberPickerOptions(selectedNativeHarness, { model: modelUid, effort: "", routing: "off" });
  };
  // Smart Routing owns the model while it is on, so the menu keeps
  // "Models unavailable" and offers no harness Default row.
  const sandboxOffersHarnessDefault = sandboxUsesHarnessDefault && !routingOn;
  const modelSection: ComposerConfigSection | undefined =
    sandboxHasModelCatalog ||
    supportsModelPicker ||
    supportsPermissionMode ||
    supportsDevinMode ||
    hostCatalogHarness !== null ||
    selectedNativeHarness === "codex-native"
      ? {
          testId: "new-chat-landing-agent-models",
          header: "Models",
          leading: (
            <>
              {sandboxHasModelCatalog &&
                !sandboxSelectedUnsupported &&
                sandboxModels.data?.provider_label && (
                  <div
                    className="px-2 py-1 text-xs text-muted-foreground"
                    data-testid="sandbox-model-provider"
                  >
                    {sandboxModels.data.provider_label}
                  </div>
                )}
              {pickerModelsLoading && pickerModelOptions.length === 0 && (
                <div className="px-2 py-1 text-xs text-muted-foreground">Loading models…</div>
              )}
              {!pickerModelsLoading &&
                pickerModelOptions.length === 0 &&
                !sandboxOffersHarnessDefault && (
                  <div className="whitespace-normal px-2 py-1 text-xs text-muted-foreground">
                    {pickerModelsError?.message ?? "Models unavailable"}
                  </div>
                )}
            </>
          ),
          choices: [
            // Default can't launch once the provider rules the harness out.
            ...((sandboxDefaultModelsEnabled && !sandboxSelectedUnsupported) ||
            (!sandboxInferenceConfigured &&
              (pickerModelOptions.length > 0 || sandboxOffersHarnessDefault) &&
              !pickerModelOptions.some((option) => option.isDefault))
              ? [
                  {
                    key: "__default__",
                    label: "Default",
                    checked: !routingOn && pickedModel === "",
                    onSelect: () => selectPickerModel(MODEL_SELECT_DEFAULT),
                    testId: "new-chat-landing-agent-model-default",
                  },
                ]
              : []),
            ...pickerModelOptions.map((option) => ({
              key: option.id,
              label: visibleModelLabel(nativeModelLabel(option)),
              checked:
                !routingOn &&
                (option.fusion !== undefined
                  ? isFusionModelUid(pickedModel) ||
                    (pickedModel === "" && option.isDefault === true)
                  : pickedModel === option.id || (pickedModel === "" && option.isDefault === true)),
              // The Fusion row always opens its Lead/Sidekick selectors,
              // even when Fusion is the catalog default (routing it
              // through MODEL_SELECT_DEFAULT would hide them).
              onSelect: option.fusion
                ? () => selectFusionModel(option.fusion!.default)
                : () => selectPickerModel(option.isDefault ? MODEL_SELECT_DEFAULT : option.id),
              testId: `new-chat-landing-agent-model-${option.id}`,
              title: nativeModelTooltip(option),
              className: "whitespace-normal break-words [&>span:last-child]:min-w-0",
              modelOption: option,
            })),
          ],
        }
      : undefined;
  const effortSection: ComposerConfigSection | undefined =
    pickerEffortOptions.length > 0
      ? {
          testId: "new-chat-landing-agent-efforts",
          header: selectedNativeHarness === "pi-native" ? "Thinking level" : "Effort",
          unselectedLabel: routingOn ? SMART_ROUTING_LABEL : undefined,
          choices: [
            {
              key: "__default__",
              label: "Default",
              checked: !routingOn && pickedEffort === "",
              disabled: routingOn,
              onSelect: () => selectPickerEffort(EFFORT_SELECT_NONE),
              testId: "new-chat-landing-agent-effort-default",
            },
            ...pickerEffortOptions.map((option) => ({
              key: option.value,
              label: option.label,
              checked: !routingOn && pickedEffort === option.value,
              disabled: routingOn,
              onSelect: () => selectPickerEffort(option.value),
              testId: `new-chat-landing-agent-effort-${option.value}`,
            })),
          ],
        }
      : undefined;
  const fusionSections: readonly ComposerConfigSection[] | undefined =
    pickerFusion !== undefined && fusionSelected && !routingOn
      ? buildFusionSections({
          descriptor: pickerFusion,
          modelUid: fusionModelUid,
          testIdPrefix: "new-chat-landing-agent",
          onChange: selectFusionModel,
        })
      : undefined;
  const { preview, dismissPreview } = useComposerConfigCycleHotkeys(
    modelSection?.choices,
    effortSection?.choices ?? fusionSections?.[1]?.choices,
    !!selectedAgent &&
      isEntryConfigurable(selectedAgent) &&
      !noExecutionTargetSelected &&
      !creating &&
      !homeProjectSaved &&
      (!pickerLoading || pickerInteractiveWhileLoading),
  );
  const selectedConfigContent =
    selectedAgent && isEntryConfigurable(selectedAgent) ? (
      <>
        {smartRoutingEligible && (
          <>
            <DropdownMenuCheckboxItem
              checked={routingOn}
              // Unchecking returns to the harness default, so the pick stays
              // reversible even when the Models list below has no row to click.
              onCheckedChange={(checked) =>
                selectPickerModel(checked ? MODEL_SELECT_SMART : MODEL_SELECT_DEFAULT)
              }
              onSelect={(event) => event.preventDefault()}
              data-testid="new-chat-landing-agent-model-smart-routing"
            >
              <WandSparklesIcon className="size-4" aria-hidden="true" />
              {SMART_ROUTING_LABEL}
            </DropdownMenuCheckboxItem>
            <DropdownMenuSeparator />
          </>
        )}
        <ComposerConfigSections
          sdk={
            selectedAgentHasAdvancedSettings && selectedAgent
              ? {
                  testId: "new-chat-landing-config-harness",
                  header: "Agent SDK",
                  choices: sdkEntries.map(([id, label]) => ({
                    key: id,
                    label: (
                      <span className="flex min-w-0 items-center gap-2">
                        <span className="truncate">{label}</span>
                        {id === AUTO_HARNESS_ID && (
                          <span className="truncate text-[11px] text-muted-foreground/70">
                            {AUTO_HARNESS_DESCRIPTION}
                          </span>
                        )}
                        {sandboxHarnessBlocked(id) && (
                          <Badge
                            variant="outline"
                            className="text-sm"
                            data-testid={`new-chat-landing-harness-not-installed-${id}`}
                          >
                            Not installed
                          </Badge>
                        )}
                        {harnessUnconfiguredOnHost(id, harnessWarningHost) && (
                          <Badge
                            variant="outline"
                            className="border-amber-300 bg-amber-50 text-sm text-amber-700 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-400"
                            data-testid={`new-chat-landing-harness-warning-${id}`}
                          >
                            {harnessWarningBadgeText(
                              harnessUnavailableReasonOnHost(id, harnessWarningHost),
                              harnessInstallEnabled,
                            )}
                          </Badge>
                        )}
                      </span>
                    ),
                    checked: id === activeSdk,
                    disabled: sandboxHarnessBlocked(id),
                    title: sandboxHarnessBlocked(id)
                      ? notInstalledOnProfileMessage(label, sandboxProfileName)
                      : undefined,
                    onSelect: () =>
                      handleSetPickedHarness(
                        id === selectedAgent.harness ? null : id,
                        selectedAgent.id,
                      ),
                    testId: `new-chat-landing-harness-${id}`,
                    className: "whitespace-normal [&>span:last-child]:min-w-0",
                  })),
                }
              : undefined
          }
          models={modelSection}
          efforts={effortSection}
          extra={fusionSections}
        />
      </>
    ) : null;
  const hostModelCatalogs: Record<string, NativeModelOption[] | undefined> = {
    "claude-native": availableClaudeModels,
    "codex-native": availableCodexModels,
    "pi-native": availablePiModels,
    "devin-native": hostDevinModelOptions,
    "cursor-native": availableCursorModels,
  };
  const pickerEntrySummaries = Object.fromEntries(
    [...harnessEntries, ...agentEntries].map((agent) => {
      const native = nativeCodingAgentForAvailableAgent(agent);
      // Only the selected entry's host catalog is loaded; others show their saved id.
      const catalogHarness = hostCatalogModelHarness(agent);
      const hostCatalogLoaded =
        catalogHarness !== null &&
        catalogHarness === hostCatalogHarness &&
        hostCatalogModelRows !== undefined;
      if (!native && catalogHarness !== null) {
        const savedModel = readRememberedHarnessOptions(catalogHarness).model;
        const catalog = hostCatalogLoaded ? hostCatalogModelOptions : [];
        const row = catalog.find((option) => option.id === savedModel);
        const label =
          row !== undefined
            ? nativeModelLabel(row)
            : savedModel && !hostCatalogLoaded
              ? savedModel
              : defaultModelLabel(catalog);
        return [agent.id, compactModelTriggerLabel(visibleModelLabel(label))];
      }
      // A builtin ACP CLI row runs the vendor's own model, not an SDK brain.
      if (!native && isAcpHarnessAgent(agent) && !agent.mine) return [agent.id, "Default"];
      if (!native) {
        const harness = agent.id === effectiveAgentId ? pickedHarness : readLastHarness(agent.id);
        return [agent.id, brainHarnessLabelsAll[harness ?? agent.harness ?? ""] ?? "Default"];
      }
      const saved = readRememberedHarnessOptions(native.harness);
      if (saved.routing === "on") return [agent.id, SMART_ROUTING_LABEL];
      const catalogSuppressed = sandboxHasModelCatalog && native.harness !== previewHarness;
      const catalog = catalogSuppressed
        ? []
        : native.iconKind === "claude"
          ? claudeModelOptions
          : native.iconKind === "codex"
            ? codexModelOptions
            : native.iconKind === "pi"
              ? piModelOptions
              : native.iconKind === "devin"
                ? devinModelOptions
                : native.iconKind === "cursor"
                  ? cursorModelOptions
                  : hostCatalogLoaded
                    ? hostCatalogModelOptions
                    : [];
      const savedFusion = fusionOption(catalog)?.fusion;
      // Preserve saved IDs while host data is absent; an empty result is authoritative.
      const hostCatalogUnavailable =
        !sandboxSelected &&
        ((native.harness in hostModelCatalogs && hostModelCatalogs[native.harness] === undefined) ||
          (catalogHarness !== null && !hostCatalogLoaded));
      const model =
        catalog.find((option) => option.id === saved.model) ??
        (hostCatalogUnavailable && saved.model ? { id: saved.model } : undefined);
      const label = visibleModelLabel(
        savedFusion !== undefined && isFusionModelUid(saved.model)
          ? // A fusion id isn't a catalog row id, so label it from the combo.
            fusionModelLabel(savedFusion, saved.model ?? "")
          : model
            ? nativeModelLabel(model)
            : defaultModelLabel(catalog),
      );
      const efforts = native.iconKind === "pi" ? PI_NATIVE_EFFORTS : CLAUDE_NATIVE_EFFORTS;
      const effort =
        native.iconKind === "codex"
          ? normalizeEffortLabel(saved.effort ?? "")
          : efforts.find((option) => option.value === saved.effort)?.label;
      return [agent.id, [compactModelTriggerLabel(label), effort].filter(Boolean).join(" ")];
    }),
  );
  const directModeOptions: readonly { value: string; label: string }[] = smartRoutingHarnessSelected
    ? smartRoutingApprovalSupported
      ? SMART_ROUTING_APPROVAL_OPTIONS
      : []
    : nativePermissionOptions(permissionHarness);
  // Unsaved custom agents launch through the host runners route, which cannot
  // refuse a host too old to start Codex in Plan mode.
  const codexPlanLaunchEnabled = isFeatureEnabled(info, "codex_plan_at_launch");
  const codexPlanModeSelectable =
    codexPlanLaunchEnabled &&
    !smartRoutingHarnessSelected &&
    selectedNativeHarness === "codex-native" &&
    effectiveAgentId !== PENDING_AGENT_ID;
  const toggleCodexPlanMode = codexPlanModeSelectable
    ? () => setCodexPlanMode((armed) => !armed)
    : undefined;
  const codexPlanToggleLabel = codexPlanMode ? "Exit Plan mode" : "Enter Plan mode";
  // `remember: false` changes only this composer, leaving the saved pick for later sessions.
  const selectDirectMode = (mode: string, remember = true) => {
    if (smartRoutingHarnessSelected) {
      const approval = SMART_ROUTING_APPROVAL_OPTIONS.find((option) => option.value === mode);
      if (approval) {
        setSmartRoutingApproval(approval.value);
        writeSmartRoutingApproval(approval.value);
      }
      return;
    }
    if (!permissionHarness) return;
    if (supportsPermissionMode) setPermissionMode(mode);
    else if (supportsApprovalMode) {
      if (selectedNativeHarness === "codex-native") {
        // Bypass is launch-only and preserves the underlying approval preset.
        const selection = applyCodexApprovalSelection(mode, approvalMode);
        setApprovalMode(selection.approvalMode);
        setBypassSandbox(selection.bypass);
        if (remember) {
          rememberPickerOptions(selectedNativeHarness, {
            mode: selection.bypass ? CODEX_NATIVE_BYPASS_APPROVAL_VALUE : selection.approvalMode,
          });
        }
        return;
      }
      setApprovalMode(mode);
      setBypassSandbox(false);
    } else if (supportsCursorMode) setCursorExecMode(mode);
    else if (supportsAgySkipPermissions) setAgySkipMode(mode);
    else if (supportsDevinPermission) setDevinPermissionMode(mode);
    if (remember && permissionHarness) rememberPickerOptions(permissionHarness, { mode });
  };
  const selectedDirectMode = smartRoutingHarnessSelected
    ? smartRoutingApproval
    : isGenieAgent
      ? approvalMode
      : selectedNativeHarness === "claude-native"
        ? permissionMode
        : selectedNativeHarness === "codex-native"
          ? bypassSandbox
            ? CODEX_NATIVE_BYPASS_APPROVAL_VALUE
            : approvalMode
          : selectedNativeHarness === "cursor-native"
            ? cursorExecMode
            : selectedNativeHarness === "antigravity-native"
              ? agySkipMode
              : selectedNativeHarness === "devin-native"
                ? devinPermissionMode
                : undefined;
  const projectLeadHarness = smartRoutingHarnessSelected ? null : selectedNativeHarness;
  const projectModesSaved = info !== "loading" && info.factory_project_permission_modes === true;
  // Read while the starter cards show, so a card's project rarely waits on them.
  const factoryRoleModes = useFactoryRoleModes(showFactoryIdeas || homeProjectDraft !== null);
  // Factory projects don't skip approvals, so project mode trades a skipping mode for a reviewed one.
  const projectFallbackMode =
    homeProjectDraft !== null &&
    projectLeadHarness !== null &&
    selectedDirectMode !== undefined &&
    APPROVAL_SKIPPING_PERMISSION_MODES.has(selectedDirectMode)
      ? homeProjectFallbackMode(projectLeadHarness, projectModesSaved)
      : null;
  // Roles take only the modes Factory offers them, on a server that can save one;
  // otherwise the project keeps the harness default.
  const rolePermissionMode =
    projectModesSaved &&
    identityPermissionModes(projectLeadHarness, factoryRoleModes).some(
      ({ value }) => value === selectedDirectMode,
    )
      ? selectedDirectMode
      : undefined;
  const projectLeadIssue =
    homeProjectDraft === null
      ? null
      : homeProjectLeadIssue({
          harness: projectLeadHarness,
          agentName: nativeCodingAgentForAvailableAgent(selectedAgent)?.displayName ?? "this agent",
          permissionMode: rolePermissionMode,
          modesSaved: projectModesSaved,
          roleModes: factoryRoleModes,
        });
  // The skipping mode project mode set aside, which ✕ puts back unless the user picked another.
  const projectReplacedModeRef = useRef<{ harness: string; mode: string } | null>(null);
  const applyProjectFallbackMode = useStableCallback(() => {
    if (projectFallbackMode === null || selectedDirectMode === undefined) return;
    if (!selectedNativeHarness) return;
    const replaced = directModeOptions.find((option) => option.value === selectedDirectMode);
    projectReplacedModeRef.current = { harness: selectedNativeHarness, mode: selectedDirectMode };
    selectDirectMode(projectFallbackMode, false);
    homeProject.setModeReset(replaced?.label ?? selectedDirectMode);
  });
  useEffect(() => {
    if (projectFallbackMode !== null) applyProjectFallbackMode();
  }, [projectFallbackMode, applyProjectFallbackMode]);
  const permissionOptions =
    homeProjectDraft === null
      ? directModeOptions
      : directModeOptions.map((option) =>
          APPROVAL_SKIPPING_PERMISSION_MODES.has(option.value)
            ? {
                ...option,
                disabled: true,
                description: "Not available in Factory projects, which don’t skip approvals",
              }
            : option,
        );
  const selectPermissionOption = (mode: string) => {
    projectReplacedModeRef.current = null;
    selectDirectMode(mode);
    homeProject.setModeReset(null);
  };
  const restoreReplacedMode = useStableCallback(() => {
    const replaced = projectReplacedModeRef.current;
    if (replaced === null) return;
    projectReplacedModeRef.current = null;
    homeProject.setModeReset(null);
    if (replaced.harness === selectedNativeHarness) selectDirectMode(replaced.mode, false);
  });
  // Project mode also ends when a flag turns off, and that exit puts the mode back as ✕ does.
  const projectModeOn = homeProjectDraft !== null;
  useEffect(() => {
    if (!projectModeOn) restoreReplacedMode();
  }, [projectModeOn, restoreReplacedMode]);
  const leaveHomeProject = () => {
    restoreReplacedMode();
    homeProject.leave();
    textareaRef.current?.focus();
  };
  // Clear shared state on agent changes; the harness seed restores its own
  // saved options. Initial agent resolution must preserve the landing draft.
  const prevAgentIdRef = useRef<string | null | undefined>(undefined);
  // Tracks an explicit model pick the user committed in this composer visit
  // (via the model picker). Once set, an async project-config arrival or
  // cache refresh must not reseed the project default over the user's choice;
  // an agent switch starts a fresh visit and re-arms the seed.
  const userPickedModelRef = useRef(false);
  // Same guard for an explicit effort pick against the project's default effort.
  const userPickedEffortRef = useRef(false);
  useEffect(() => {
    const prev = prevAgentIdRef.current;
    prevAgentIdRef.current = effectiveAgentId;
    if (prev === undefined || prev === null || prev === effectiveAgentId) return;
    userPickedModelRef.current = false;
    userPickedEffortRef.current = false;
    setBypassSandbox(false);
    setCodexPlanMode(false);
    setCostControlMode(null);
  }, [effectiveAgentId, setCostControlMode]);
  // A project-configured default model (Project settings) outranks the user's
  // remembered per-harness pick — but only while the composer sits on the
  // project's configured agent; switching to another agent falls back to the
  // remembered pick / harness default.
  const projectDefaultModel =
    prefillConfig?.model != null &&
    prefillConfig.agentId != null &&
    effectiveAgentId === prefillConfig.agentId
      ? prefillConfig.model
      : prefillConfig === undefined && cachedPickerOptions?.agent.id === effectiveAgentId
        ? cachedPickerOptions.model
        : null;
  // The same default validated against the selected harness's current vocab.
  // An unknown/retired stored id must behave as "no project default": the
  // model seed falls back to the remembered pick, and the remembered-routing
  // seed below stays live (an invalid pin must not suppress it).
  const projectModelVocab =
    selectedNativeHarness === "pi-native"
      ? piModelOptions
      : selectedNativeHarness === "claude-native"
        ? claudeModelOptions
        : selectedNativeHarness === "devin-native"
          ? devinModelOptions
          : selectedNativeHarness === "cursor-native"
            ? cursorModelOptions
            : selectedNativeHarness === "codex-native"
              ? codexModelOptions
              : [];
  const projectDefaultModelValid =
    projectDefaultModel != null && projectModelVocab.some((m) => m.id === projectDefaultModel)
      ? projectDefaultModel
      : null;
  // A project-configured default effort, scoped to the project's agent like the
  // model. The seeds below validate it against the harness's effort ladder.
  const projectDefaultEffort =
    prefillConfig?.effort != null &&
    prefillConfig.agentId != null &&
    effectiveAgentId === prefillConfig.agentId
      ? prefillConfig.effort
      : null;
  const projectDefaultEffortValid =
    projectDefaultEffort != null &&
    (
      nativeEffortOptions(selectedNativeHarness, projectModelVocab, projectDefaultModelValid) ?? []
    ).some((option) => option.value === projectDefaultEffort)
      ? projectDefaultEffort
      : null;
  // Host-catalog harnesses (native agy, Grok Build) restore only their model, and
  // leaving one clears it so its id can't ride into the next harness's launch. Runs
  // before the native seed below, which then sets the next harness's own model.
  const previousHostCatalogHarness = useRef<string | null>(null);
  useEffect(() => {
    const previous = previousHostCatalogHarness.current;
    previousHostCatalogHarness.current = hostCatalogHarness;
    if (hostCatalogHarness === null || sandboxSelected) {
      if (previous !== null) {
        setPickedModel("");
        setPickedEffort("");
      }
      return;
    }
    const edited =
      pickerEdits?.agentId === effectiveAgentId && pickerEdits.harness === hostCatalogHarness
        ? pickerEdits.options
        : {};
    const stored = { ...readRememberedHarnessOptions(hostCatalogHarness), ...edited };
    setPickedModel(
      stored.model != null && hostCatalogModelOptions.some((model) => model.id === stored.model)
        ? stored.model
        : "",
    );
    setPickedEffort("");
    // Reseed on harness or catalog changes only, like the native seed below.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hostCatalogHarness, hostCatalogModelOptions, sandboxSelected, readRememberedHarnessOptions]);
  // A builtin ACP CLI row runs its vendor CLI: drop an Agent SDK pick an older
  // picker stored for it, so it can't ride the launch as a harness override.
  useEffect(() => {
    if (
      selectedAgent &&
      isAcpHarnessAgent(selectedAgent) &&
      !selectedAgent.mine &&
      pickedHarness !== null
    ) {
      handleSetPickedHarness(null, selectedAgent.id);
    }
  }, [selectedAgent, pickedHarness, handleSetPickedHarness]);
  // Seed the harness's knobs from the user's last picks when the selected
  // harness changes (including the first mount), so a returning user starts a
  // new session on the options they used last for that harness instead of the
  // default. Keyed on the harness so an in-composer edit isn't clobbered on
  // re-render — only a harness switch reseeds.
  useEffect(() => {
    if (!selectedNativeHarness) return;
    // In-memory edits survive late catalogs even when persistence is unavailable.
    const editedOptions =
      pickerEdits?.agentId === effectiveAgentId && pickerEdits.harness === selectedNativeHarness
        ? pickerEdits.options
        : {};
    const stored = {
      ...readRememberedHarnessOptions(selectedNativeHarness),
      ...editedOptions,
    };
    // Resolve the mode to the stored value when it's still valid for this
    // harness, else the harness default. The else branch must RESET (not
    // early-return) because codex-native and opencode-native share the single
    // approvalMode state: returning early would leave the previously-selected
    // harness's mode in place — e.g. codex's "full-access" carried onto
    // OpenCode — and flow into the launch args unchanged. A stale value not in
    // the current list resolves to the default for the same reason.
    const resolve = (modes: readonly { value: string }[], dflt: string) =>
      stored.mode != null && modes.some((m) => m.value === stored.mode) ? stored.mode : dflt;
    // A remembered "route every turn" outranks a remembered concrete model: the
    // two are mutually exclusive, and sending both makes the server treat the
    // session as model-pinned and never route. Read from storage (not state) so
    // this holds on every run of this effect — including the re-run when the
    // model catalog resolves, which lands after the routing seed below.
    const storedRoutingOn = stored.routing === "on";
    // The project's configured default model (validated against the current
    // vocab) outranks both the remembered pick and remembered routing while
    // the composer sits on the project's configured agent — unless the user
    // already committed an explicit pick this visit, which always wins.
    const projectSeed = (options: readonly { id: string }[]) =>
      !userPickedModelRef.current &&
      projectDefaultModel != null &&
      options.some((m) => m.id === projectDefaultModel)
        ? projectDefaultModel
        : null;
    // Project effort outranks the remembered effort when the seeded model's ladder offers it.
    const projectEffortSeed = (
      modelOptions: readonly NativeModelOption[],
      model: string,
    ): string | null =>
      !userPickedEffortRef.current &&
      projectDefaultEffort != null &&
      (nativeEffortOptions(selectedNativeHarness, modelOptions, model) ?? []).some(
        (option) => option.value === projectDefaultEffort,
      )
        ? projectDefaultEffort
        : null;
    // A seeded project effort is an explicit pin like the project model, so it
    // turns off a routing "on" restored from a parked draft.
    const seedEffort = (projectEffort: string | null, fallback: string) => {
      if (projectEffort != null) _setCostControlMode((mode) => (mode === "on" ? null : mode));
      setPickedEffort(projectEffort ?? fallback);
    };
    if (selectedNativeHarness === "pi-native") {
      setPickedModel(
        projectSeed(piModelOptions) ??
          (stored.model != null && piModelOptions.some((model) => model.id === stored.model)
            ? stored.model
            : ""),
      );
      seedEffort(
        projectEffortSeed(piModelOptions, ""),
        stored.effort != null && PI_NATIVE_EFFORTS.some((e) => e.value === stored.effort)
          ? stored.effort
          : "",
      );
    }
    if (supportsPermissionMode) {
      setPermissionMode(
        resolve(CLAUDE_NATIVE_PERMISSION_MODES, CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE),
      );
      // The model + effort picker remembers its own last pick (same per-harness
      // snapshot the mode knob uses), validated against the current vocab. With
      // nothing stored (or a retired id) it resolves to "" — unselected, so the
      // create omits the override and Claude Code uses its own configured model.
      setPickedModel(
        projectSeed(claudeModelOptions) ??
          (!storedRoutingOn &&
          stored.model != null &&
          claudeModelOptions.some((m) => m.id === stored.model)
            ? stored.model
            : ""),
      );
      seedEffort(
        projectEffortSeed(claudeModelOptions, ""),
        !storedRoutingOn &&
          stored.effort != null &&
          CLAUDE_NATIVE_EFFORTS.some((e) => e.value === stored.effort)
          ? stored.effort
          : "",
      );
    } else if (supportsApprovalMode) {
      setBypassSandbox(
        selectedNativeHarness === "codex-native" &&
          stored.mode === CODEX_NATIVE_BYPASS_APPROVAL_VALUE,
      );
      setApprovalMode(resolve(CODEX_NATIVE_APPROVAL_MODES, CODEX_NATIVE_DEFAULT_APPROVAL_MODE));
      // A remembered routing "on" outranks a remembered concrete model, and
      // also drops any model/effort left in the shared state (e.g. seeded for
      // Claude Code before the harness switch).
      const seededCodexModel =
        (selectedNativeHarness === "codex-native" ? projectSeed(codexModelOptions) : null) ??
        (!storedRoutingOn &&
        selectedNativeHarness === "codex-native" &&
        stored.model != null &&
        codexModelOptions.some((m) => m.id === stored.model)
          ? stored.model
          : "");
      setPickedModel(seededCodexModel);
      // Restore the remembered Codex effort only while the seeded model's
      // ladder (the catalog default's when no model is pinned) still offers
      // it — anything else resolves to "" so a level another harness left in
      // the shared state never rides a Codex create.
      seedEffort(
        projectEffortSeed(codexModelOptions, seededCodexModel),
        !storedRoutingOn &&
          selectedNativeHarness === "codex-native" &&
          stored.effort != null &&
          codexEffortLevelsForModel(
            codexModelOptions,
            seededCodexModel || (codexModelOptions.find((m) => m.isDefault)?.id ?? null),
          ).includes(stored.effort)
          ? stored.effort
          : "",
      );
    } else if (supportsCursorMode) {
      setCursorExecMode(resolve(CURSOR_NATIVE_EXEC_MODES, CURSOR_NATIVE_DEFAULT_EXEC_MODE));
      // Only a row from this host's Cursor catalog may seed; another harness's
      // pick left in the shared state must not ride a Cursor create.
      setPickedModel(
        projectSeed(cursorModelOptions) ??
          (stored.model != null && cursorModelOptions.some((m) => m.id === stored.model)
            ? stored.model
            : ""),
      );
      setPickedEffort("");
    } else if (supportsAgySkipPermissions) {
      setAgySkipMode(resolve(AGY_NATIVE_SKIP_MODES, AGY_NATIVE_DEFAULT_SKIP_MODE));
    } else if (supportsDevinPermission) {
      setDevinPermissionMode(
        resolve(DEVIN_NATIVE_PERMISSION_MODES, DEVIN_NATIVE_DEFAULT_PERMISSION_MODE),
      );
    }
    // Reseed on harness, host-catalog, and async project model/effort or
    // last-start changes; capability flags derive from the harness.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    sandboxInferenceConfigured,
    selectedNativeHarness,
    claudeModelOptions,
    codexModelOptions,
    piModelOptions,
    cursorModelOptions,
    projectDefaultModel,
    projectDefaultEffort,
    readRememberedHarnessOptions,
  ]);
  useEffect(() => {
    if (!sandboxDefaultModelsEnabled || !previewHarness) return;
    const edited =
      pickerEdits?.agentId === effectiveAgentId && pickerEdits.harness === previewHarness
        ? pickerEdits.options
        : {};
    const saved = { ...readRememberedHarnessOptions(previewHarness), ...edited };
    const candidate =
      !userPickedModelRef.current && projectDefaultModel != null
        ? projectDefaultModel
        : saved.model;
    const model = sandboxCatalog?.find((row) => row.id === candidate);
    setPickedModel(model?.id ?? "");
    const effortLevels = sandboxEffortLevels(sandboxCatalog ?? [], model?.id);
    const effortCandidate =
      !userPickedEffortRef.current &&
      projectDefaultEffort != null &&
      effortLevels.includes(projectDefaultEffort)
        ? projectDefaultEffort
        : saved.effort;
    setPickedEffort(
      effortCandidate && effortLevels.includes(effortCandidate) ? effortCandidate : "",
    );
  }, [
    sandboxDefaultModelsEnabled,
    previewHarness,
    effectiveAgentId,
    sandboxCatalog,
    sandboxEffortLevels,
    pickerEdits,
    projectDefaultModel,
    projectDefaultEffort,
    readRememberedHarnessOptions,
    setPickedModel,
  ]);
  useEffect(() => {
    if (!sandboxInferenceConfigured || sandboxModels.data?.status !== "ready") return;
    if (pickedModel && !sandboxCatalog?.some((row) => row.id === pickedModel)) {
      setPickedModel("");
      setPickedEffort("");
    }
  }, [
    sandboxInferenceConfigured,
    sandboxModels.data?.configuration_revision,
    sandboxModels.data?.status,
    sandboxCatalog,
    pickedModel,
    setPickedModel,
  ]);
  // Smart Routing is remembered per harness alongside the mode/model
  // knobs, in its own effect because eligibility depends on the server flag
  // (which resolves after mount — this must reseed when it lands). A stored
  // "on" on a server without routing resolves to Default, so the create sends
  // no override. Nothing stored → leave the current value alone, so a restored
  // landing draft isn't downgraded.
  // Keyed on the agent too (not just the harness) so it re-runs after the
  // agent-change reset above, which clears routing for every agent switch —
  // including one between two agents on the same harness. Fully-auto owns the
  // switch itself (the router always routes), so it's left alone.
  useEffect(() => {
    if (!selectedNativeHarness || autoRoutingSelected) return;
    // A valid project model or effort is an explicit pin that remembered routing
    // would drop; an invalid stored value seeds no pin and doesn't suppress it.
    if (projectDefaultModelValid != null && !userPickedModelRef.current) return;
    if (projectDefaultEffortValid != null && !userPickedEffortRef.current) return;
    const storedRouting =
      (pickerEdits?.agentId === effectiveAgentId && pickerEdits.harness === selectedNativeHarness
        ? pickerEdits.options.routing
        : undefined) ?? readRememberedHarnessOptions(selectedNativeHarness).routing;
    if (storedRouting === undefined) return;
    setCostControlMode(smartRoutingEligible && storedRouting === "on" ? "on" : null);
  }, [
    selectedNativeHarness,
    smartRoutingEligible,
    effectiveAgentId,
    autoRoutingSelected,
    projectDefaultModelValid,
    projectDefaultEffortValid,
    setCostControlMode,
    pickerEdits,
    readRememberedHarnessOptions,
  ]);
  // Top-level Smart Routing pins permissions to Default (no override sent), so
  // entering it resets the mode rather than restoring one: nothing is remembered
  // for the sentinel, and a value left over from a previously selected native
  // harness must not ride along into the router's pick. The bundle-agent flavor
  // is untouched — its create call (claude-sdk) carries no permission field, and
  // resetting would clobber the mode of whatever native harness comes next.
  useEffect(() => {
    if (pickedHarness !== AUTO_NATIVE_HARNESS_ID) return;
    setPermissionMode(CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE);
  }, [pickedHarness]);
  // Native harnesses receive skill invocations as plain text for their CLI to interpret.
  const isNativeTerminalAgent = isNativeCodingAgent(selectedAgent);
  const selectedAgentUnconfigured = harnessUnconfiguredOnHost(
    selectedAgent?.harness,
    harnessWarningHost,
  );
  // What Create session in a full screen space's menu sends: the composer's own text, which
  // full screen hides, however it got there (typed, a prompt link, or the space). The menu
  // shows it unless that same menu already shows the same text as one its space wrote.
  const spaceWrittenReview = useSpaceRailRequest((state) => state.createSessionReview);
  const spaceReviewShownFor = useSpaceRailRequest((state) => state.createSessionReviewShownFor);
  const spaceCreateDraft = message.trim();
  const spaceCreateDraftShown =
    spaceCreateDraft !== "" &&
    !(
      spaceWrittenReview !== null &&
      spaceReviewShownFor === spaceWrittenReview.spaceId &&
      spaceWrittenReview.prompt.trim() === spaceCreateDraft
    );
  // New session only warns about a harness the host can't run (the host re-checks at launch),
  // but a full screen space's menu hides that warning: there Create session waits for one the
  // host can run, and says why.
  const spaceCreateHarnessBlocker =
    selectedAgentUnconfigured &&
    harnessWarningHost != null &&
    !harnessReadinessOnHost(selectedAgent?.harness, harnessWarningHost).selectable
      ? harnessWarningMessage(
          selectedAgent?.display_name,
          harnessWarningHost.name,
          harnessUnavailableReasonOnHost(selectedAgent?.harness, harnessWarningHost),
          selectedAgent?.harness,
        )
      : null;
  // Smart Routing routes between native Claude Code and Codex, so both wrapper
  // agents must be registered and both CLIs ready on the target host — a router
  // with one arm is just that arm. The Claude wrapper is the placeholder the
  // create binds; the server rebinds to whichever the router picks.
  const smartRoutingWrappers = useMemo(() => {
    const byHarness = (harness: string) =>
      harnessEntries.find((a) => nativeCodingAgentForAvailableAgent(a)?.harness === harness);
    return {
      claude: byHarness("claude-native"),
      codex: byHarness("codex-native"),
    };
  }, [harnessEntries]);
  // Why Smart Routing can't be offered right now, or null when it can. The
  // notice below quotes this, so "unavailable" is never reported as the wrong
  // cause (a server with routing off is not a host missing a CLI).
  const smartRoutingUnavailableCause = useMemo(
    (): SmartRoutingUnavailableCause | null =>
      smartRoutingUnavailableReason({
        routingEnabled: smartRoutingEnabled,
        wrappersRegistered:
          smartRoutingWrappers.claude != null && smartRoutingWrappers.codex != null,
        unreadyHarnesses: SMART_ROUTING_ARMS.filter((harness) =>
          harnessUnconfiguredOnHost(harness, harnessWarningHost),
        ),
        // Picking the harness is the external router's job alone, so the row
        // needs it configured AND both families on the gateway its apply layer
        // rewrites through. The built-in judge routes a model inside one
        // harness and can't stand in here.
        externalRoutingAvailable: externalRoutingConfigured,
        notGatewayBackedHarnesses: SMART_ROUTING_ARMS.filter(
          (harness) => !hostBacksHarnessWithGateway(harnessWarningHost, harness),
        ),
      }),
    [smartRoutingEnabled, smartRoutingWrappers, harnessWarningHost, externalRoutingConfigured],
  );
  // The curated menu has no Smart Routing row, so a remembered pick of it has
  // nothing behind it either.
  const smartRoutingCuratedAway = curation.restrictToAgentNames.size > 0;
  const smartRoutingHarnessAvailable =
    smartRoutingUnavailableCause === null && !smartRoutingCuratedAway;
  // The fully-auto brain needs SOME router able to answer for both model
  // families — the router may land the session's work on either, and an arm the
  // external router can't reach (off the workspace Unity Gateway) is only a loss
  // when the built-in judge can't cover it either. The judge picks the bundle
  // brain's harness as well as its model, so unlike the native-pane row above
  // this surface stays on a judge-only deployment. Source availability ONLY:
  // the bundle brain routes across SDK harnesses, so the native wrappers/CLIs
  // are deliberately not required here. Gates the OPTIONS map only — membership
  // checks and the summary label for an existing pick keep reading
  // `brainHarnessLabelsAll`.
  // Whether we know enough to judge availability: before the agent list, the
  // server flags, and the target (host or sandbox) land, "unavailable" only
  // means "not loaded yet". The target matters as much as the rest — with no
  // host resolved the arms read as ready, so judging early would report the
  // auto-selected host's own arms as a loss the user caused.
  const smartRoutingAvailabilityKnown =
    agents !== undefined &&
    info !== "loading" &&
    !hostsLoading &&
    (sandboxSelected || selectedHost !== undefined || allHosts.length === 0);
  // A restored (or newly unsupported) Smart Routing pick with no row behind it —
  // routing disabled server-side, or either native arm missing on this host —
  // would strand a "Smart Routing" chip the user can't switch away from. Drop
  // back to the default pick, as if nothing had been stored; the stored value
  // stays put, since the arm may come back.
  // Silently swapping a pick the user just made reads as the UI forgetting it,
  // so a loss of availability *while the landing is open* (a host switch) is
  // announced in the harness-readiness slot. A pick restored from localStorage
  // onto a host that never had routing is dropped quietly: the user did nothing
  // to lose it, and the row they'd be told about isn't in the picker either.
  const [smartRoutingDropped, setSmartRoutingDropped] =
    useState<SmartRoutingUnavailableCause | null>(null);
  const routingWasAvailable = useRef(false);
  useEffect(() => {
    if (!smartRoutingAvailabilityKnown) return;
    const wasAvailable = routingWasAvailable.current;
    routingWasAvailable.current = smartRoutingHarnessAvailable;
    if (!smartRoutingHarnessSelected || smartRoutingHarnessAvailable) return;
    setPickedHarness(null);
    _setCostControlMode(null);
    // The placeholder wrapper was picked only to carry Smart Routing; under
    // curation the configured default decides instead of that leftover.
    if (smartRoutingCuratedAway) setPickedAgentId(null);
    if (wasAvailable && smartRoutingUnavailableCause !== null) {
      setSmartRoutingDropped(smartRoutingUnavailableCause);
    }
  }, [
    smartRoutingHarnessSelected,
    smartRoutingAvailabilityKnown,
    smartRoutingHarnessAvailable,
    smartRoutingUnavailableCause,
    smartRoutingCuratedAway,
  ]);
  // Routing came back (host switched again, or the missing arm installed) —
  // there is nothing left to explain. An explicit pick clears it too, from the
  // pick handlers (a state-derived clear would race the drop's own re-render).
  useEffect(() => {
    if (smartRoutingHarnessAvailable) setSmartRoutingDropped(null);
  }, [smartRoutingHarnessAvailable]);
  // Same degrade for the bundle-agent flavor: a remembered fully-auto brain pick
  // on Polly / Debby has no row behind it once the server switches routing off,
  // so the harness select would show a blank value with no way back while the
  // create still sent harness_override "auto". Quiet, like the top-level flavor —
  // the user did nothing this visit to lose it, and the stored pick stays put in
  // case routing returns.
  useEffect(() => {
    if (info === "loading" || smartRoutingEnabled) return;
    if (pickedHarness !== AUTO_HARNESS_ID) return;
    setPickedHarness(null);
    _setCostControlMode(null);
  }, [info, smartRoutingEnabled, pickedHarness]);
  // Curation replaced the remembered agent: re-seed brain and cost control
  // from the agent that runs.
  useEffect(() => {
    if (!curationRejectedTheRememberedPick || effectiveAgentId === null) return;
    const remembered = readLastHarness(effectiveAgentId);
    // Top-level Smart Routing has no curated row either, so its sentinel is no
    // more adopted here than it is restored above.
    const inherited = remembered === AUTO_NATIVE_HARNESS_ID ? null : remembered;
    setPickedHarness(inherited);
    _setCostControlMode(isAutoHarness(inherited) ? "on" : null);
  }, [curationRejectedTheRememberedPick, effectiveAgentId]);
  const workspaceTrimmed = workspace.trim();
  const workspaceValid = isValidWorkspace(workspace);
  const isCloudHost =
    sandboxSelected || (selectedHost?.name?.toLowerCase().includes("cloud") ?? false);

  // Only register loaded owned sessions on the selected host with a workspace
  // for live directory-conflict checks.
  const conflictCandidates = useMemo(
    () =>
      (directorySessions ?? []).filter((s) => s.host_id === selectedHostId && s.workspace != null),
    [directorySessions, selectedHostId],
  );
  const runnerHealth = useRunnerHealthRegistration(conflictCandidates);
  // Count of live agents per normalized directory on this host. The file
  // browser uses this to warn when you navigate into an occupied directory.
  const occupancyByDir = useMemo(() => {
    const counts = new Map<string, number>();
    for (const s of conflictCandidates) {
      if (s.workspace == null || runnerHealth.get(s.id) !== true) continue;
      const dir = normalizeWorkspacePath(s.workspace);
      if (dir === null) continue;
      counts.set(dir, (counts.get(dir) ?? 0) + 1);
    }
    return counts;
  }, [conflictCandidates, runnerHealth]);

  // Existing git worktrees of the picked directory's repo, for the
  // worktree picker. Skipped for sandbox sessions (server-managed) and
  // when no directory is picked. A non-git path resolves to [].
  const worktreesEnabled = !sandboxSelected && selectedHostId !== null && workspaceTrimmed !== "";
  const {
    data: hostWorktrees,
    isLoading: hostWorktreesLoading,
    isPlaceholderData: hostWorktreesArePlaceholder,
  } = useHostWorktrees(
    worktreesEnabled ? selectedHostId : null,
    worktreesEnabled ? workspaceTrimmed : null,
  );
  const verifiedGitWorktrees = useVerifiedGitWorktrees({
    hostId: selectedHostId,
    requestedPath: worktreesEnabled ? workspaceTrimmed : null,
    worktrees: hostWorktrees,
    resolved: !hostWorktreesArePlaceholder && hostWorktrees !== undefined,
  });
  const workspaceIsGit = verifiedGitWorktrees.length > 0;
  const workspaceIsNonGit =
    worktreesEnabled && !hostWorktreesArePlaceholder && hostWorktrees?.length === 0;

  // Discard worktree choices only after the current directory is confirmed non-Git.
  useEffect(() => {
    if (!workspaceIsNonGit) return;
    setBranchName("");
    setAutoSeededBranch("");
    worktreeSeededForRef.current = null;
    setWorktreePopoverOpen(false);
  }, [workspaceIsNonGit]);
  // Linked worktrees (exclude the main work tree — "starting in the main
  // repo" is just picking that directory, not selecting a worktree).
  const linkedWorktrees = useMemo(
    () => verifiedGitWorktrees.filter((worktree) => !worktree.is_main),
    [verifiedGitWorktrees],
  );
  const mainWorktree = useMemo(
    () => verifiedGitWorktrees.find((worktree) => worktree.is_main) ?? null,
    [verifiedGitWorktrees],
  );
  // The worktree the picked directory currently points at, if any. Set when
  // the user navigated the picker straight into a worktree folder, or clicked
  // one in the list below.
  const currentWorktree = useMemo(
    () => matchWorktree(verifiedGitWorktrees, workspaceTrimmed),
    [verifiedGitWorktrees, workspaceTrimmed],
  );
  const activeWorktree = currentWorktree?.is_main ? null : currentWorktree;
  // An empty New field means the selected workspace itself is authoritative.
  // A non-empty field is exclusively a request to create a new worktree.
  const startInExistingWorktree =
    workspaceIsGit &&
    activeWorktree !== null &&
    activeWorktree.branch !== null &&
    branchName.trim() === "";
  // A new, isolated worktree is created only when a branch is named and the
  // workspace isn't already sitting on that existing worktree.
  const shouldCreateWorktree =
    workspaceIsGit && branchName.trim() !== "" && !startInExistingWorktree;
  const { state: composerContextState, setState: setComposerContextState } = useComposerContext({
    workingDirectoryGitState: workspaceIsNonGit ? "not_git" : workspaceIsGit ? "git" : "unknown",
  });
  useEffect(() => {
    setComposerContextState({
      workingDirectory:
        workspaceTrimmed === "" ? { kind: "unset" } : { kind: "selected", path: workspaceTrimmed },
      worktree: startInExistingWorktree
        ? {
            kind: "existing",
            path: activeWorktree!.path,
            branch: activeWorktree!.branch!,
          }
        : shouldCreateWorktree
          ? {
              kind: "new",
              branchName: branchName.trim(),
              baseBranch: baseBranch.trim() || null,
            }
          : { kind: "none" },
    });
  }, [
    activeWorktree,
    baseBranch,
    branchName,
    setComposerContextState,
    shouldCreateWorktree,
    startInExistingWorktree,
    workspaceTrimmed,
  ]);
  const worktreeVerificationPending =
    worktreesEnabled &&
    !workspaceIsNonGit &&
    !workspaceIsGit &&
    (hostWorktreesArePlaceholder || hostWorktrees === undefined);
  // Auto-fill the base branch when a new-worktree branch is named, but only
  // until the user touches the base field — then their choice (including a
  // cleared field) stands. Clearing the branch name (so the base field goes
  // away) re-arms the auto-fill, so naming a branch again starts fresh from the
  // current default. Nested agents use the selected checkout's branch; other
  // sessions use the project default, then the user-global preference.
  useEffect(() => {
    if (!shouldCreateWorktree) {
      if (worktreeVerificationPending && branchName.trim() !== "") return;
      // No base field shown: reset so the next named branch re-seeds cleanly.
      setBaseBranchEdited(false);
      _setBaseBranch("");
      return;
    }
    if (!baseBranchEdited) {
      _setBaseBranch(
        siblingSourceId
          ? (currentWorktree?.branch ?? "")
          : (projectBaseBranch ?? readDefaultBaseBranch() ?? ""),
      );
    }
  }, [
    shouldCreateWorktree,
    worktreeVerificationPending,
    branchName,
    baseBranchEdited,
    projectBaseBranch,
    siblingSourceId,
    currentWorktree?.branch,
  ]);
  // Existing worktrees stay visible while a new branch name is drafted. The
  // two actions are deliberately separate: radio selection binds an existing
  // worktree; the text field requests a new one.
  // Project prefill: seed host / workspace / agent from the project's stored
  // config, then settle so the generic defaults fill any slot the config left
  // unset. An opt-in worktree is generated by the dedicated effect below once
  // the workspace is in place.
  useEffect(() => {
    if (prefill.project !== projectParam || prefillDone(prefill)) return;
    const step = projectPrefillStep(prefill, {
      hosts,
      // The pickable list, not the raw one — a hidden agent's id would seed
      // a pick that effectiveAgentId rejects. Raw undefined = still loading;
      // placeholder (catalog-only) data counts as loading too, so the prefill
      // never seeds or validates a pick against a partial list.
      agents: agents === undefined || agentsArePlaceholder ? undefined : agentList,
      sandboxSelected,
      managedSandboxesEnabled,
      selectedHostId,
      lastAgentId: rememberedAgentId,
      config: prefillConfig,
    });
    if (step === null) return;
    const { writes } = step;
    if (writes.selectSandbox) {
      setSandboxSelected(true);
      // A stored provider the server no longer offers falls back to the default.
      const storedProvider = writes.sandboxProvider;
      setSandboxProvider(
        storedProvider !== undefined && sandboxProviderRows.includes(storedProvider)
          ? storedProvider
          : defaultSandboxProvider(),
      );
    }
    if (writes.sandboxRepos !== undefined) {
      setSandboxRepoSelections(writes.sandboxRepos);
    }
    if (writes.hostId !== undefined) setSelectedHostId((cur) => cur ?? writes.hostId!);
    if (writes.agentId !== undefined) {
      setPickedAgentId((cur) => cur ?? writes.agentId!);
      if (pickedAgentId === null) {
        // The last start's own harness pick (e.g. Smart Routing) outranks the
        // app-global one, which another project's start may have changed.
        setPickedHarness(
          writes.agentId === projectLaunch?.agentId && projectLaunch.pickedHarness !== undefined
            ? projectLaunch.pickedHarness
            : readLastHarness(writes.agentId),
        );
        // Config-sourced seed into an empty slot (as opposed to the last-agent
        // fallback): the create omits the field until any other write flips this.
        agentFromConfigRef.current = writes.agentId === prefillConfig?.agentId;
      }
    }
    if (writes.workspace !== undefined) {
      setWorkspace((cur) => {
        if (cur !== "") return cur;
        // Config-sourced seed into an empty slot (locationStep only ever
        // writes the config workspace); idempotent under a re-run.
        workspaceFromConfigRef.current = true;
        return writes.workspace!;
      });
    }
    setPrefill(step.state);
  }, [
    prefill,
    projectParam,
    hosts,
    agents,
    agentsArePlaceholder,
    rememberedAgentId,
    agentList,
    sandboxSelected,
    managedSandboxesEnabled,
    selectedHostId,
    pickedAgentId,
    prefillConfig,
    projectLaunch,
    defaultSandboxProvider,
    sandboxProviderRows,
  ]);

  // Nested agents reuse their source checkout unless a new worktree is explicitly chosen.
  const defaultUseWorktree =
    !siblingSourceId && (prefillConfig?.useWorktree ?? readAlwaysUseWorktree()) === true;
  // Seed a fresh worktree branch once the workspace settles, from the effective
  // default (project `use_worktree` wins, else the user-global setting).
  // Ref-guarded to fire once per workspace and only into an empty branch.
  useEffect(() => {
    if (prefill.project !== projectParam || !prefillDone(prefill)) return;
    if (!defaultUseWorktree) return;
    if (sandboxSelected || selectedHostId === null || workspaceTrimmed === "") return;
    if (branchName !== "" || activeWorktree !== null) return;
    if (worktreeSeededForRef.current === workspaceTrimmed) return;
    // Need the git-ness probe for the CURRENT workspace resolved (not the
    // anti-flicker placeholder from a previous path).
    if (hostWorktreesArePlaceholder || hostWorktrees === undefined) return;
    if (!workspaceIsGit) return;
    worktreeSeededForRef.current = workspaceTrimmed;
    if (hostWorktrees.some((w) => w.is_main)) setAutoSeededBranch(generateBranchName());
  }, [
    defaultUseWorktree,
    prefill,
    projectParam,
    sandboxSelected,
    selectedHostId,
    workspaceTrimmed,
    branchName,
    activeWorktree,
    hostWorktrees,
    hostWorktreesArePlaceholder,
    workspaceIsGit,
    generateBranchName,
  ]);

  // Retract our own auto-seeded branch when the effective default is now off
  // (the seed effect only fills, never clears) — e.g. after flipping the global
  // default off in Settings. Only clears while the field still holds OUR seed.
  useEffect(() => {
    if (autoSeededBranch === "" || branchName !== autoSeededBranch) return;
    if (defaultUseWorktree) return;
    setBranchName("");
    setAutoSeededBranch("");
    // Re-arm the seed guard so flipping the default back on can seed again.
    worktreeSeededForRef.current = null;
  }, [defaultUseWorktree, branchName, autoSeededBranch]);

  // Keep provider changes and unfinished URL edits from silently dropping repositories.
  const sandboxRepoOverCap = sandboxRepoSelections.length > maxSandboxRepos;
  const sandboxRepoPending = pendingRepoUrl.trim() !== "";
  const sandboxBranchesValid = sandboxRepoSelections.every((repo) =>
    isValidSandboxBranch(repo.branch),
  );
  const sandboxWorkspaceLengthsValid = sandboxRepoSelections.every((repo) =>
    isValidSandboxWorkspaceLength(repo.url, repo.branch),
  );
  const sandboxRepoValid =
    sandboxRepoSelections.every((repo) => isValidSandboxRepoUrl(repo.url)) &&
    sandboxBranchesValid &&
    sandboxWorkspaceLengthsValid &&
    !sandboxRepoOverCap &&
    !sandboxRepoPending;

  const skillsHarness = autoRoutingSelected
    ? null
    : (selectedNativeHarness ?? pickedHarness ?? selectedAgent?.harness ?? null);
  // Native prompts stay plain text; SDK skill invocations require the sandbox's catalog.
  const arcletSkills =
    sandboxSelected && effectiveSandboxProvider === "arclet" && isNativeTerminalAgent;
  function getSkillsHost() {
    if (!sandboxSelected) return selectedHost;
    if (arcletSkills) return findConnectedArcaHost(allHosts, readArcaHostId());
    return undefined;
  }
  const skillsHost = getSkillsHost();
  const skillsHostId = sandboxSelected ? skillsHost?.host_id : selectedHostId;
  const skillsPath = sandboxSelected ? "~" : workspaceTrimmed;
  function getSkillsUnavailableMessage() {
    if (sandboxSelected && !arcletSkills) {
      return "Host skills will be available after the sandbox starts.";
    }
    if (selectedAgent?.id === PENDING_AGENT_ID) {
      return "Skills will be available after this session starts.";
    }
    if (!skillsHostId) {
      if (arcletSkills) return "Connect your Arca to discover skills before the sandbox starts.";
      return "Choose a host to discover skills.";
    }
    if (!sandboxSelected && skillsHost?.status !== "online") {
      return "Skills unavailable while the host is offline.";
    }
    if (!sandboxSelected && !workspaceValid) {
      return "Choose a working directory to discover skills.";
    }
    if (!skillsHarness) return "Choose a harness to discover host skills.";
    return undefined;
  }
  const skillsUnavailableMessage = getSkillsUnavailableMessage();
  const canDiscoverHostSkills = skillsUnavailableMessage === undefined;
  const {
    skills: hostSkills,
    skillsWarnings,
    skillsStatus,
    refetch: refreshSkills,
  } = useSkills({
    target:
      skillsHostId && skillsHarness && skillsPath
        ? {
            hostId: skillsHostId,
            harness: skillsHarness,
            path: skillsPath,
            agentId: selectedAgent?.id,
          }
        : null,
    enabled: canDiscoverHostSkills,
    starting: (!sandboxSelected || arcletSkills) && (hostsLoading || agentsLoading),
  });
  const workflowsEnabled = isFeatureEnabled(info, "workflows");
  const availableSkills = useMemo(
    () =>
      filterWorkflowSkills(
        skillsStatus === "ready" ? hostSkills : (selectedAgent?.skills ?? []),
        workflowsEnabled,
      ),
    [skillsStatus, hostSkills, selectedAgent?.skills, workflowsEnabled],
  );

  // Pre-session suggestions contain skills; built-ins such as /model need a live session.
  const [inputFocused, setInputFocused] = useState(false);
  const skillPrefix = skillInvocationPrefix(skillsHarness);
  const canStartWorkflow = offersWorkflow(availableSkills);
  const savedWorkflows = useSavedWorkflows({ enabled: canStartWorkflow, includeShared: true });
  const [workflowDialogOpen, setWorkflowDialogOpen] = useState(false);
  // Run a workflow starts from the draft, or from text typed in the saved-workflow search.
  const [workflowDialogDescription, setWorkflowDialogDescription] = useState<string | null>(null);
  const [savedWorkflowToRun, setSavedWorkflowToRun] = useState<SavedWorkflow | null>(null);
  const openWorkflowDialog = (description?: string, savedWorkflow: SavedWorkflow | null = null) => {
    setWorkflowDialogDescription(description || null);
    setSavedWorkflowToRun(savedWorkflow);
    setWorkflowDialogOpen(true);
  };
  // A workflow from the dialog becomes the first message, then starts the session.
  const [workflowToSend, setWorkflowToSend] = useState<string | null>(null);
  const skillCommands = useMemo(
    () =>
      Object.fromEntries(
        availableSkills.map((skill) => [
          `${skillPrefix}${skill.name}`,
          skillMenuDescription(skill),
        ]),
      ),
    [availableSkills, skillPrefix],
  );
  const skillLabels = useMemo(
    () => skillDisplayNames(availableSkills, skillPrefix),
    [availableSkills, skillPrefix],
  );
  // Insert the selected skill at the caret while preserving surrounding text.
  function applySlashSelection(cmd: string) {
    setMessage(slashCompletion.complete(cmd).text);
  }
  const slashCompletion = useSlashCompletion({
    text: message,
    commands: skillCommands,
    skills: skillCommands,
    labels: skillLabels,
    textareaRef,
    prefix: skillPrefix,
    status: skillsStatus,
    mobile: isMobileViewport,
    mobileEnterCompletes: true,
    escapeClearsOnlyWithContent: false,
    allowOpen: inputFocused,
    onSelect: applySlashSelection,
    clearText: () => setMessage(""),
  });
  const pendingSkillCompletion = slashCompletion.pendingCompletion;

  // Measure after slash completion restores the caret. React briefly puts it at the end.
  // CSS caps the growing textarea at 180px.
  useAutoGrowTextarea(textareaRef, message, 9);

  // Always-visible skill pills for the allowlisted orchestrators, fed by
  // the same bundled-skills list as the "/" menu.
  const pillSkills =
    selectedAgent && SKILL_PILL_AGENTS.has(selectedAgent.name) ? selectedAgent.skills : [];

  // Pills only render over an empty draft, so there's never args to preserve.
  function applySkillPill(name: string) {
    setMessage(`/${name} `);
    textareaRef.current?.focus();
  }

  // ── "@"-file-mention browser (parity with the in-session composer) ────────
  // Only for native terminal agents on a real local host with an absolute
  // workspace. No session/runner exists yet, so the listing comes from the
  // host filesystem endpoint (absolute paths) rather than the session-scoped
  // workspace API; each tagged path is delivered as an "[Attached: …]" marker
  // prepended to the first message, which the runner reads from that workspace.
  const [mention, setMention] = useState<MentionState | null>(null);
  // The harness this chat launches with; only a custom ACP agent (acp:<slug>) can opt in.
  const mentionHarness =
    selectedAgentHasAdvancedSettings && pickedHarness !== null
      ? pickedHarness
      : (selectedAgent?.harness ?? null);
  const advertisedMentions = useHostFileMentions(
    mentionHarness?.startsWith("acp:") && !sandboxSelected && workspaceValid
      ? selectedHostId
      : null,
  );
  const mentionEnabled =
    (isNativeTerminalAgent || hostAllowsAcpFileMentions(mentionHarness, advertisedMentions)) &&
    !sandboxSelected &&
    !!selectedHostId &&
    workspaceValid;
  const { dir: mentionDir, filter: mentionFilter } = parseMentionToken(mention?.query ?? "");
  const workspaceRoot = workspaceTrimmed.replace(/\/+$/, "");
  // Absolute dir to list = workspace root + the drilled sub-path.
  const mentionAbsDir =
    mentionEnabled && mention
      ? mentionDir
        ? `${workspaceRoot}/${mentionDir}`
        : workspaceRoot
      : null;
  const mentionFsQuery = useHostFilesystem(
    mentionEnabled && mention ? selectedHostId : null,
    mentionAbsDir,
  );
  // Map host entries (absolute paths) to workspace-relative WorkspaceFile rows,
  // then rank (folders-first, filtered, capped) via the shared helper.
  const mentionEntries: WorkspaceFile[] = useMemo(() => {
    if (!mentionEnabled || !mention) return [];
    // ``useHostFilesystem`` keeps the previous directory's rows as placeholder
    // data (no flicker on navigate). When the user drills into a folder a new
    // fetch starts but ``data`` still holds the *parent's* entries — ``isLoading``
    // is false, only ``isPlaceholderData`` is true. Returning those stale rows
    // here would show the parent's files while purporting to be inside the
    // child, so a click/Enter could attach the wrong entry. Suppress them until
    // the current directory's own listing arrives.
    if (mentionFsQuery.isPlaceholderData) return [];
    const rows = (mentionFsQuery.data?.entries ?? [])
      .filter((e) => e.type === "directory" || e.type === "file")
      .map((e): WorkspaceFile => ({
        path: e.path.startsWith(workspaceRoot)
          ? e.path.slice(workspaceRoot.length).replace(/^\/+/, "")
          : e.name,
        name: e.name,
        type: e.type === "directory" ? "directory" : "file",
        bytes: e.bytes,
        modified_at: e.modified_at,
      }));
    return rankMentionEntries(rows, mentionFilter);
  }, [
    mentionEnabled,
    mention,
    mentionFsQuery.data,
    mentionFsQuery.isPlaceholderData,
    mentionFilter,
    workspaceRoot,
  ]);
  // Other sessions are taggable for every agent (no session exists yet, so
  // there are no subagents to list).
  const sessionEntries = useSessionMentionEntries({
    mention,
    debouncedQuery: useDebouncedValue(mention?.query ?? "", MENTION_SEARCH_DEBOUNCE_MS),
    currentSessionId: null,
  });
  // Closed-but-loading window: don't let Enter send the half-typed "@dir/".
  // ``isPlaceholderData`` covers the drill-down window where react-query is
  // still serving the previous directory's rows (``isLoading`` stays false).
  const mentionListingPending =
    mentionEnabled &&
    mention != null &&
    (mentionFsQuery.isLoading || mentionFsQuery.isPlaceholderData);

  // Shared selection/chip/keyboard glue — see useMentionBrowser. Only the
  // host-filesystem source + token state above are launcher-specific.
  const {
    mentionIndex,
    mentionOpen,
    sessionMenu,
    mentionedItems,
    attachMention,
    openMentionDir,
    mentionedSessions,
    attachSession,
    attachPastedFiles,
    mentionedAttachments,
    dechipFile,
    mentionTokens,
    ownedChipTokens,
    resetMentions,
    noteTextChange: noteMentionTextChange,
    handleTokenBackspace,
    handleKeyDown: handleMentionKeyDown,
    dismiss: dismissMention,
  } = useMentionBrowser({
    mention,
    setMention,
    mentionEntries,
    sessionEntries,
    text: message,
    setText: setMessage,
    textareaRef,
    initialMentions:
      restoresDraftText || appendsToRestoredDraft
        ? (restoredDraft ?? storedDraft)?.mentions
        : undefined,
  });
  resetTaggedMentionsRef.current = resetMentions;
  // The draft snapshot is built above the hook; add the tags it owns.
  draftRef.current.mentions = { files: mentionedItems, sessions: mentionedSessions };
  useEffect(() => {
    const keptOwner = draftState.keptPromptOwner;
    if (keptOwner !== undefined) {
      if (cacheUser === null) return;
      draftState.keptPromptOwner = undefined;
      // Another viewer's prompt is dropped, as if they had been known when it was read.
      if (keptOwner !== cacheUser && !submittedRef.current) {
        keptLinkedRef.current = null;
        forgetKeptLinkedPrompt(siblingSourceId, null);
        linkSpaceRef.current = undefined;
        const stored = readStoredLandingDraft(siblingSourceId, cacheUser);
        setMessage(stored?.message ?? "");
        resetTaggedMentionsRef.current(stored?.mentions);
        return;
      }
    }
    if (storedDraftPendingRef.current && (message !== "" || submittedRef.current)) {
      storedDraftPendingRef.current = false;
    } else if (storedDraftPendingRef.current) {
      if (cacheUser === null) return;
      storedDraftPendingRef.current = false;
      const stored = readStoredLandingDraft(siblingSourceId, cacheUser);
      if (stored !== null) {
        setMessage(stored.message);
        resetTaggedMentionsRef.current(stored.mentions);
        return;
      }
    }
    if (
      submittedRef.current ||
      (siblingSourceId && draftState.nestedProvisional !== nestedProvisionalRef.current)
    )
      return;
    draftState.storedBy = composerId;
    storeLandingDraft(siblingSourceId, cacheUser, {
      message,
      mentions: { files: mentionedItems, sessions: mentionedSessions },
    });
  }, [
    message,
    mentionedItems,
    mentionedSessions,
    draftState,
    siblingSourceId,
    cacheUser,
    composerId,
  ]);
  attachPastedFilesRef.current = attachPastedFiles;
  chipTokensRef.current = ownedChipTokens;
  dechipFileRef.current = dechipFile;
  const skillCommandNames = useMemo(() => Object.keys(skillCommands), [skillCommands]);
  const taggedMentions = useMemo(
    () =>
      presentMentions(
        composerInlineMentions(
          { files: mentionedItems, sessions: mentionedSessions, attachments: mentionedAttachments },
          selectedAgent?.harness ?? null,
        ),
        [message],
      ),
    [mentionedItems, mentionedSessions, mentionedAttachments, selectedAgent?.harness, message],
  );
  /** The prompt as the agent receives it, each tag replaced by its marker. */
  const outgoingPrompt = () =>
    withSessionMentionHint(
      expandMentionTokens(sanitizeInitialPrompt(message), taggedMentions),
      taggedMentions.some((m) => m.marker.startsWith("[Session: ")),
    );
  const highlight = useComposerHighlight({
    value: message,
    commandNames: skillCommandNames,
    enabled: files.length === 0,
    nativeShell: supportsNativeShellInput(skillsHarness) ? skillsHarness : null,
    classifyValue: sanitizeInitialPrompt(message),
    mentionTokens,
    textareaRef,
    textareaNode,
    sendContext: { mentions: taggedMentions },
  });
  // However the tag goes (an edit, Backspace over its token), its refusal goes with it.
  useEffect(() => {
    if (highlight.refusal === null && createError === SHELL_MENTION_REFUSAL) setCreateError(null);
  }, [highlight.refusal, createError]);

  const workspaceTarget = JSON.stringify([projectParam, selectedHostId, sandboxSelected]);
  const [workspaceReadyTarget, setWorkspaceReadyTarget] = useState<string | null>(null);
  const workspaceSettling = workspaceReadyTarget !== workspaceTarget;
  const worktreeDiscoveryPending =
    worktreesEnabled && (hostWorktreesLoading || hostWorktreesArePlaceholder);
  // What a session start waits for. Worktree discovery is left out: a host
  // whose `git worktree list` is slow must not hold the start, so it only
  // drives the chip's loading state and the worktree control.
  const workspaceStartLoading =
    !sandboxSelected &&
    (hostsLoading ||
      info === "loading" ||
      (projectParam !== "" &&
        (projectListLoading ||
          projectConfigLoading ||
          ((!prefillSettled || prefill.project !== projectParam) && !hostsError))) ||
      (workspaceSettling &&
        selectedHostId !== null &&
        workspaceTrimmed === "" &&
        (autoSeedCandidate !== null ||
          (needsHomeFallback && (homeListingLoading || homeListingIsPlaceholder)))));
  const workspaceDataLoading =
    workspaceStartLoading || (!sandboxSelected && workspaceSettling && worktreeDiscoveryPending);
  // Directory and worktree defaults settle independently of the model catalog.
  useEffect(() => {
    setWorkspaceReadyTarget(workspaceDataLoading ? null : workspaceTarget);
  }, [workspaceDataLoading, workspaceTarget]);
  const workspaceLoading = workspaceDataLoading || workspaceSettling;
  // A drafted branch needs the discovery result unless the repository is
  // already verified; the always-use-worktree default needs it to seed one.
  const worktreeRequestPending =
    worktreeDiscoveryPending && (branchName.trim() !== "" ? !workspaceIsGit : defaultUseWorktree);
  const worktreeHeader = composerWorktreeHeaderState({
    workspace: workspaceTrimmed,
    worktrees: hostWorktrees ?? [],
    worktreesResolved: !hostWorktreesArePlaceholder && hostWorktrees !== undefined,
    branchName,
    autoSeededBranch,
  });
  const workspacePreview = useMemo<NewChatWorkspacePreview | null>(
    () =>
      !sandboxSelected && selectedHostId !== null && workspaceValid
        ? {
            hostId: selectedHostId,
            workspace: workspaceTrimmed,
            repositoryLabel: worktreeHeader.repositoryLabel,
            branchLabel: worktreeHeader.branchLabel,
            branchDescription: worktreeHeader.branchDescription,
          }
        : null,
    [
      sandboxSelected,
      selectedHostId,
      workspaceValid,
      workspaceTrimmed,
      worktreeHeader.repositoryLabel,
      worktreeHeader.branchLabel,
      worktreeHeader.branchDescription,
    ],
  );
  const workspaceMetadataReady =
    !worktreesEnabled || (!hostWorktreesArePlaceholder && hostWorktrees !== undefined);
  useEffect(() => {
    if (!workspaceLoading && workspaceMetadataReady) {
      writeNewChatWorkspaceCache(pickerCacheKey, workspacePreview);
    }
  }, [pickerCacheKey, workspaceLoading, workspaceMetadataReady, workspacePreview]);
  const storedWorkspacePreview = workspaceLoading
    ? readNewChatWorkspaceCache(pickerCacheKey)
    : null;
  const cachedWorkspace =
    storedWorkspacePreview &&
    (selectedHostId === null || selectedHostId === storedWorkspacePreview.hostId) &&
    (workspaceTrimmed === "" || workspaceTrimmed === storedWorkspacePreview.workspace)
      ? storedWorkspacePreview
      : null;
  const visibleWorkspace = cachedWorkspace?.workspace ?? workspaceTrimmed;
  const visibleWorktreeHeader = cachedWorkspace ?? worktreeHeader;

  const pickerSelectionError =
    sandboxDefaultModelsEnabled &&
    !pickerLoading &&
    pickerEdits?.agentId === effectiveAgentId &&
    pickerEdits.harness === previewHarness &&
    pickerEdits.options.model &&
    !pickerModelOptions.some((option) => option.id === pickerEdits.options.model)
      ? "The selected model is unavailable. Choose another model or Default."
      : pickerLoading || !pickerEdits?.pendingValidation
        ? null
        : pickerEdits && pickerEdits.agentId !== effectiveAgentId
          ? "The selected agent is no longer available. Choose an agent to continue."
          : pickerEdits?.options.model &&
              !pickerModelOptions.some((option) => option.id === pickerEdits.options.model)
            ? "The selected model is no longer available. Choose a model to continue."
            : null;
  useEffect(() => {
    if (!pickerLoading && pickerSelectionError === null && pickerEdits?.pendingValidation) {
      setPickerEdits({ ...pickerEdits, pendingValidation: false });
    }
  }, [pickerLoading, pickerSelectionError, pickerEdits]);

  // Keep the disabled reason and its recovery target in the same priority order.
  const submitBlocker = ((): {
    field: "sandboxRepo" | "other";
    message: string | null;
  } | null => {
    if (
      isGenieAgent &&
      !smartRoutingHarnessSelected &&
      genieCreatePermissionMode(approvalMode) !== undefined
    ) {
      if (effectiveAgentId === PENDING_AGENT_ID) {
        return { field: "other", message: "Save this agent or choose Full Access to start." };
      }
    }
    if (
      effectiveAgentId === PENDING_AGENT_ID &&
      siblingSourceId &&
      (shouldCreateWorktree || startInExistingWorktree) &&
      !bundleWorkspacesSupported
    ) {
      return {
        field: "other",
        message:
          "This server needs an update to create a custom agent in a worktree. Choose an existing agent or use the current folder.",
      };
    }
    if (mcpAuthorizing || mcpSelectionError !== null) {
      return {
        field: "other",
        message: mcpSelectionError ?? "Finish signing in to the MCP service…",
      };
    }
    if (pendingSkillCompletion) return { field: "other", message: "Loading skills…" };
    if (pickerLoading || workspaceStartLoading || worktreeRequestPending) {
      return { field: "other", message: "Loading session configuration…" };
    }
    if (
      pickerSelectionError !== null ||
      sandboxProfileHarnessError !== null ||
      sandboxCatalogError !== null ||
      launchProfileError !== null
    ) {
      return {
        field: "other",
        message:
          pickerSelectionError ??
          sandboxProfileHarnessError ??
          sandboxCatalogError ??
          launchProfileError,
      };
    }
    if (floating && panel.pending)
      return { field: "other", message: "Finding where this can run…" };
    // The previous host stays selected until this machine connects and is
    // selected, so sending now would start the session on the host the user left.
    if (connectingThisMachine) {
      return { field: "other", message: "Connecting to this machine…" };
    }
    if (sandboxSelected) {
      if (sandboxRepoOverCap) {
        return {
          field: "sandboxRepo",
          message: `This sandbox provider clones at most ${maxSandboxRepos} ${maxSandboxRepos === 1 ? "repository" : "repositories"} — remove the extras`,
        };
      }
      if (sandboxRepoPending) {
        return {
          field: "sandboxRepo",
          message: "Finish or clear the repository URL before starting",
        };
      }
      if (!sandboxWorkspaceLengthsValid) {
        return { field: "sandboxRepo", message: SANDBOX_WORKSPACE_LENGTH_MESSAGE };
      }
      if (!sandboxBranchesValid) {
        return { field: "sandboxRepo", message: "Please enter a valid repository branch" };
      }
      if (!sandboxRepoValid) {
        return { field: "sandboxRepo", message: "Please enter a valid repository URL" };
      }
    } else {
      if (selectedHostId && selectedHost?.status !== "online") {
        return {
          field: "other",
          message: "Selected host is unavailable. Reconnect it or choose another host.",
        };
      }
      if (!selectedHostId) {
        return { field: "other", message: "Please choose a host and working directory" };
      }
      // A project without a folder of its own gets a new one.
      if (!workspaceValid && homeProjectDraft === null) {
        return { field: "other", message: "Please choose a host and working directory" };
      }
    }
    if (configuredAgentUnavailable && selectedAgent == null) {
      return {
        field: "other",
        message: "This project's configured agent is unavailable — pick an agent to continue",
      };
    }
    if (message.trim().length === 0 && files.length === 0) {
      return { field: "other", message: "Enter a message to get started" };
    }
    if (homeProjectDraft !== null) {
      if (files.length > 0) {
        return {
          field: "other",
          message: "The project’s Lead gets your text only. Remove the attachments to continue.",
        };
      }
      if (effectiveAgentId === PENDING_AGENT_ID) {
        return {
          field: "other",
          message: "A project can’t start with an unsaved custom agent. Choose a saved agent.",
        };
      }
      if (projectLeadIssue !== null) return { field: "other", message: projectLeadIssue };
      // Whether the Lead can start waits on the server's declared role modes.
      if (factoryRoleModes === undefined) {
        return { field: "other", message: "Loading session configuration…" };
      }
      // A saved project whose setup can't run now, such as while Factory is off.
      if (homeProjectSaved && homeProject.error?.retryable === false) {
        return { field: "other", message: homeProject.error.message };
      }
      // Tagged files are paths in the composer's folder, which only that placement keeps.
      const keepsFolder =
        !sandboxSelected && homeProjectDraft.folder === "current" && workspaceValid;
      const taggedFiles = presentTaggedMentions({ files: mentionedItems, sessions: [] }, [
        message,
      ])?.files;
      if (!keepsFolder && (taggedFiles?.length ?? 0) > 0) {
        return {
          field: "other",
          message: sandboxSelected
            ? "A sandboxed project can’t open the files you tagged. Remove the file tags to continue."
            : "A new project folder doesn’t have the files you tagged. Remove the file tags, or use the current folder.",
        };
      }
    }
    if (selectedAgent == null || creating) return { field: "other", message: null };
    return null;
  })();
  const canSubmit = submitBlocker === null;
  const submitDisabledReason = submitBlocker?.message ?? null;
  useLayoutEffect(() => {
    if (submitDisabledReason !== null) return;
    setSubmitTooltipState("closed");
    if (document.activeElement === submitTooltipTriggerRef.current) {
      submitTooltipTriggerRef.current
        ?.querySelector<HTMLButtonElement>("button:not(:disabled)")
        ?.focus();
    }
  }, [submitDisabledReason]);

  function focusSandboxRepositoryIssue(): boolean {
    const field = sandboxRepoPopoverRef.current?.querySelector<HTMLElement>(
      sandboxRepoPending ? "#new-chat-landing-repo-input" : '[aria-invalid="true"]',
    );
    field?.focus();
    return field !== undefined && field !== null;
  }

  function handleBlockedSubmit(): void {
    if (submitBlocker?.field === "sandboxRepo") {
      setSubmitTooltipState("closed");
      setSandboxRepoPopoverOpen(true);
      focusSandboxRepositoryIssue();
    } else if (submitDisabledReason !== null) {
      setSubmitTooltipState("pinned");
    }
  }

  // Names the picked provider, else the server's default label.
  const selectedSandboxLabel =
    sandboxProvider !== null ? sandboxOptionLabel(sandboxProvider) : sandboxLabel;
  const selectedHostDisplayName = selectedHost
    ? displayNameForHost(selectedHost, thisMachineLabelHostId, navigator.userAgent)
    : null;
  // The Arca row is remembered by host ID, never inferred from its machine hostname.
  // A recovery-capable desktop restores preview identity on demand. Older
  // shells keep Run on Arca visible because reconnecting is their only recovery.
  const arcaHostId = arcaEnabled ? readArcaHostId() : null;
  const arcaHostOnline = arcaHostId !== null && onlineHosts.some((h) => h.host_id === arcaHostId);
  const showArcaOption =
    !floating &&
    arcaEnabled &&
    (siblingMayUseOtherHosts || arcaHostId === siblingSource?.hostId) &&
    (!arcaPreviewRecovery || !arcaHostOnline);
  const hostLabel = connectingThisMachine
    ? "Connecting…"
    : connectingArca
      ? "Connecting to Arca…"
      : sandboxSelected
        ? selectedSandboxLabel
        : (selectedHostDisplayName ?? "No host selected");
  const hostTooltipRows =
    connectingThisMachine || connectingArca
      ? [
          {
            label: "Host",
            value: connectingArca ? "Arca" : localMachineLabel(navigator.userAgent),
          },
          { label: "Status", value: "Connecting…" },
        ]
      : sandboxSelected
        ? [
            { label: "Host", value: selectedSandboxLabel },
            { label: "Status", value: "Starts when you send" },
          ]
        : selectedHostDisplayName !== null
          ? [
              { label: "Host", value: selectedHostDisplayName },
              {
                label: "Status",
                value: selectedHost?.status === "online" ? "Connected" : "Disconnected",
              },
            ]
          : [{ label: "Host", value: "None" }];
  const hostChipStatus =
    sandboxSelected || connectingThisMachine || connectingArca ? undefined : selectedHost?.status;
  const hostChipLabel = hostChipStatus
    ? `Host: ${hostLabel}, ${hostChipStatus === "online" ? "Online" : "Offline"}`
    : `Host: ${hostLabel}`;
  const worktreeControlAvailable =
    !sandboxSelected &&
    workspaceIsGit &&
    (branchName.trim() !== "" ||
      (worktreesEnabled && (hostWorktrees === undefined || hostWorktrees.length > 0)));
  // Sandbox repository chip label: the single repo's name[#branch] (server's
  // clone-dir rule), a count when several, or a placeholder when none.
  const sandboxRepoLabel =
    sandboxRepoSelections.length === 0
      ? "Repository"
      : sandboxRepoSelections.length === 1
        ? ((only) => {
            const name = deriveRepoName(only.url) ?? "repository";
            return only.branch.trim() ? `${name}#${only.branch.trim()}` : name;
          })(sandboxRepoSelections[0])
        : `${sandboxRepoSelections.length} repositories`;
  // The trigger label is just the agent name; the run-config knobs live in
  // the picker's per-entry submenu, so duplicating their values here would be
  // redundant. Top-level Smart Routing is the exception: it has no agent of its
  // own (the wrapper it binds is a placeholder), so naming that wrapper would
  // misreport what runs. A bundle agent whose brain is routed still runs as that
  // agent, so the chip keeps naming it — the routed brain is a knob, not a
  // different selection.
  const agentLabel = smartRoutingHarnessSelected
    ? SMART_ROUTING_LABEL
    : selectedAgent
      ? selectedAgent.display_name
      : configuredAgentUnavailable
        ? "Agent unavailable"
        : "Select agent";
  // Tooltip rows, as in the session composer's pill: the pick, the harness a
  // named agent runs on, then model/effort/connection (native-harness picks only).
  const selectedAgentHarnessName =
    !smartRoutingHarnessSelected &&
    selectedAgent != null &&
    (agentEntries.some((agent) => agent.id === selectedAgent.id) ||
      isNamedAgentOnNativeHarness(selectedAgent))
      ? nativeCodingAgentForAvailableAgent(selectedAgent)?.displayName
      : undefined;
  const harnessTriggerTooltipRows = [
    {
      label:
        selectedAgentHasAdvancedSettings || selectedAgentHarnessName !== undefined
          ? "Agent"
          : "Harness",
      value: agentLabel,
    },
    ...(selectedAgentHarnessName === undefined
      ? []
      : [{ label: "Harness", value: selectedAgentHarnessName }]),
    ...harnessTriggerDetails,
    ...configSummary.filter((detail) => detail.label === "Connection"),
  ];

  // Pick top-level Smart Routing. The create call needs a concrete agent_id, so
  // bind the Claude wrapper as a placeholder — the server routes from the first
  // message and rebinds to the wrapper it picked, which is why the picker
  // suppresses that row's highlight while this sentinel is active.
  // Persisted as the placeholder's last harness, like every other harness pick,
  // so a return visit starts on Smart Routing again. A restored sentinel with no
  // row behind it degrades to the default pick (see the guard above).
  const handleSelectSmartRoutingHarness = () => {
    agentExplicitlySelectedRef.current = true;
    setSmartRoutingDropped(null);
    const placeholder = smartRoutingWrappers.claude;
    if (placeholder == null) return;
    setPickerEdits(null);
    agentFromConfigRef.current = false;
    setPickedAgentId(placeholder.id);
    writeLastAgentId(placeholder.id);
    setPickedHarness(AUTO_NATIVE_HARNESS_ID);
    writeLastHarness(placeholder.id, AUTO_NATIVE_HARNESS_ID);
    _setCostControlMode("on");
  };

  // Select an agent/harness from the picker. Switching agents seeds the
  // harness override from the user's last pick for that agent (so a
  // returning user lands on the harness they used last); explicit picks
  // persist via localStorage.
  const handleSelectAgent = (agent: AvailableAgent) => {
    agentExplicitlySelectedRef.current = true;
    setSmartRoutingDropped(null);
    if (agent.id !== effectiveAgentId) {
      const remembered = readLastHarness(agent.id);
      // Smart Routing is stored under the wrapper it binds as a placeholder, but
      // clicking that wrapper's own row is a pick of the wrapper — clear the
      // sentinel so the explicit choice is what survives a reload.
      if (remembered === AUTO_NATIVE_HARNESS_ID) handleSetPickedHarness(null, agent.id);
      else setPickedHarness(remembered);
    }
    // Re-picking the placeholder leaves top-level Smart Routing. A bundle's
    // routed brain stays configured until changed through Agent Harness.
    else if (pickedHarness === AUTO_NATIVE_HARNESS_ID) handleSetPickedHarness(null, agent.id);
    // An explicit pick — even of the value the config seeded — is the user's
    // own choice: send it with the create rather than default-filling.
    agentFromConfigRef.current = false;
    setPickedAgentId(agent.id);
    writeLastAgentId(agent.id);
    if (pickerEdits?.agentId !== agent.id) {
      setPickerEdits(
        pickerLoading
          ? {
              agentId: agent.id,
              harness: nativeCodingAgentForAvailableAgent(agent)?.harness ?? agent.harness,
              options: {},
              pendingValidation: true,
            }
          : null,
      );
    }
  };
  const handleSelectPending = () => {
    agentExplicitlySelectedRef.current = true;
    setPickerEdits(null);
    agentFromConfigRef.current = false;
    setPickedAgentId(PENDING_AGENT_ID);
    setPickedHarness(null);
  };

  function selectHost(hostId: string) {
    // Persist the explicit pick even when it matches the current selection, so
    // clicking the auto-selected host still records it as the sticky default
    // for the next visit.
    if (!hosts?.find((host) => host.host_id === hostId)?.sandbox_provider) {
      writeLastHostChoice(hostId);
    }
    // Re-selecting the current host is a no-op. Clearing the workspace here
    // would empty the field for good: the seeding effect's deps (host id,
    // recents, derived home) are all unchanged on a same-host pick, so it
    // never re-runs to fill the field back in — and a host the user already
    // has selected (e.g. the auto-picked first online host) is exactly the
    // one they're most likely to click in the menu.
    if (hostId === selectedHostId) return;
    setSandboxSelected(false);
    setSelectedHostId(hostId);
    // Returning to the source host restores its checkout, not an unrelated recent path.
    setWorkspace(hostId === siblingSource?.hostId ? (siblingSource.workspace ?? "") : "");
    if (siblingSourceId) setBranchName("");
    workspaceFromConfigRef.current = false;
    seededHostRef.current = null;
  }

  function selectSandbox(provider: string | null = null) {
    if (provider !== sandboxProvider) setSandboxProfile(null);
    // Persist the explicit sandbox pick (as the reserved sentinel) even when
    // it's already selected, mirroring selectHost — so the sandbox becomes the
    // sticky default for the next visit, on the provider just picked.
    writeLastHostChoice(SANDBOX_HOST_CHOICE);
    writeLastSandboxProvider(provider);
    // Recorded even when already selected, so re-picking a different
    // provider still switches which one launches.
    setSandboxProvider(provider);
    if (sandboxSelected) return;
    // Mirror selectHost: a managed session's host and workspace are both
    // server-chosen, so clear any prior host pick and its workspace.
    setSandboxSelected(true);
    setSelectedHostId(null);
    setWorkspace("");
    workspaceFromConfigRef.current = false;
    seededHostRef.current = null;
  }

  // Connect THIS desktop machine as a host for the current server, then select
  // it — so the user doesn't have to run `omni host` in a terminal first. The
  // bridge's controlHost resolves once the host is connected; we then read its
  // id, refresh the host list, and pick it.
  async function connectThisMachine() {
    if (connectingThisMachine) return;
    setConnectingThisMachine(true);
    setConnectError(null);
    try {
      // A single controlHost("start") blocks through the whole enrollment →
      // sign-in (browser OAuth) → connect sequence, so on success the machine is
      // already authed and connected — no separate retry needed. On failure we
      // MUST surface it: this used to `return` silently, dropping the user back
      // on "No hosts" with no clue why. An auth failure gets sign-in-flavored
      // copy; the rendered error carries a "Try again" affordance.
      const res = await controlHost("start");
      if (!res.ok) {
        setConnectError(
          res.authError
            ? (res.error ??
                "Sign-in didn't complete. A browser should have opened — finish signing in, then try again.")
            : (res.error ?? "Couldn't run on this machine."),
        );
        return;
      }
      const identity = await getHostIdentity();
      setDesktopHost(identity);
      await queryClient.invalidateQueries({ queryKey: ["hosts"] });
      if (identity?.hostId) selectHost(identity.hostId);
    } finally {
      setConnectingThisMachine(false);
    }
  }

  // Connect the user's Arca instance as a host, then select it. The bridge
  // resolves once the remote daemon starts. The daemon registers a moment
  // later, so poll the host list briefly for the host that came online.
  async function connectArca() {
    if (connectingArca) return;
    setConnectingArca(true);
    setArcaError(null);
    const onlineBefore = new Set(
      allHosts.filter((h) => h.status === "online").map((h) => h.host_id),
    );
    try {
      const res = await connectArcaHost();
      if (!res.ok) {
        // Deliberate dismissals are not failures, and failures the connect
        // console already displayed must not be echoed as a second error —
        // this strip is only for gate failures with no other surface (e.g.
        // the feature being unavailable to this window).
        if (!res.canceled && !res.shownInConsole) {
          setArcaError(res.error ?? "Couldn't connect to Arca.");
        }
        return;
      }
      if (res.identity) {
        writeArcaHostId(res.identity.hostId);
        await queryClient.invalidateQueries({ queryKey: ["hosts"] });
        selectHost(res.identity.hostId);
        return;
      }
      // The box's daemon was already connected — its host has been in the
      // list all along (just not recognized as Arca, e.g. enrolled before
      // this app remembered ids), so waiting for a NEW online host would
      // hang out the full grace window and then mislead.
      if (res.alreadyRunning) {
        await queryClient.invalidateQueries({ queryKey: ["hosts"] });
        showToast("Arca is already connected to this server — pick its host from the list.");
        return;
      }
      // Sequential by design: each poll must see the previous one's result.
      /* oxlint-disable no-await-in-loop */
      const deadline = Date.now() + 30_000;
      while (Date.now() < deadline) {
        const hostList = withoutSandboxHosts(await fetchHostsNow(queryClient));
        const fresh = hostList.find((h) => h.status === "online" && !onlineBefore.has(h.host_id));
        if (fresh) {
          // Remember which host is the Arca instance so the picker can tag it.
          writeArcaHostId(fresh.host_id);
          selectHost(fresh.host_id);
          return;
        }
        await new Promise((resolve) => {
          setTimeout(resolve, 1500);
        });
      }
      /* oxlint-enable no-await-in-loop */
      // The daemon started but its registration hasn't landed — soft-fail so
      // the user knows to look at the host list rather than re-running.
      setArcaError(
        "Arca started, but the host hasn't appeared yet — it should show up in the host list shortly.",
      );
    } finally {
      setConnectingArca(false);
    }
  }

  // No session was created after all, so the draft is the user's again —
  // including when they navigated away and the unmount cleanup already
  // dropped it on the strength of the submit.
  function returnDraftToUser(temporaryConversationId?: string) {
    if (
      siblingSource &&
      !submittedRef.current &&
      draftState.nestedProvisional !== nestedProvisional
    )
      return;
    submittedRef.current = false;
    if (submittedLinkedPromptRef.current !== null) {
      submittedKeptPromptIds.delete(submittedLinkedPromptRef.current.id);
      submittedLinkedPromptRef.current = null;
    }
    submittedDraftRevisionRef.current = null;
    removeNestedSessionDraft(queryClient, nestedProvisional.id);
    if (siblingSource) {
      const provisional = (draftState.nestedProvisional ??= newTempConversation());
      addNestedSessionDraft(queryClient, provisional.id, siblingSource, clearNestedDraft);
      if (onScreenRef.current) setNestedProvisional(provisional);
    }
    const originalDraft =
      temporaryConversationId && !hasPendingLocalMessage(temporaryConversationId)
        ? { ...draftRef.current, message: "", files: [] }
        : draftRef.current;
    const returnedDraft = recoverFailedSessionDraft(originalDraft, temporaryConversationId);
    // A composer opened since the submit keeps its own stored text.
    if (draftState.storedBy === composerId) {
      storeLandingDraft(siblingSourceId, draftViewerRef.current, returnedDraft);
    }
    if (onScreenRef.current) {
      setMessage(returnedDraft.message);
      // The draft's files were validated when the user attached them, so
      // they come back verbatim rather than through a re-validating replace.
      restoreFiles(returnedDraft.files);
      // Merged tags, so recovered tokens still expand to their own targets.
      if (returnedDraft.mentions) resetMentions(returnedDraft.mentions);
    } else {
      writeLandingDraft(draftState, returnedDraft);
    }
  }

  /** The routing, model and effort a launch on *agent* pins. */
  const launchModelSettings = (agent: (typeof agentList)[number] | undefined) => {
    const nativeHarness = nativeCodingAgentForAvailableAgent(agent)?.harness;
    // The fully-auto harness always routes; elsewhere routing rides along only
    // where it's eligible, so a stale "on" can't stick with no control to clear it.
    const costControlOverride =
      pickedHarness === AUTO_HARNESS_ID || smartRoutingHarnessSelected
        ? "on"
        : smartRoutingEligible
          ? (costControlMode ?? undefined)
          : undefined;
    // The server routes only while no model is pinned, so routing pins no model or effort.
    const routingOwnsModel = costControlOverride === "on";
    // Resolve a stale Fusion id as the picker shows it, so Create sends the combo on screen.
    const submittedModel =
      fusionSelected && pickerFusion !== undefined
        ? currentFusionCombo(pickerFusion, fusionModelUid).modelUid
        : pickedModel;
    const normalizedModelOverride =
      !smartRoutingHarnessSelected &&
      !routingOwnsModel &&
      // Codex and Devin pick models outside `modelPicker`, so their pick is pinned by harness.
      (sandboxHasModelCatalog ||
        nativeAgentHasCapability(agent, "modelPicker") ||
        hostCatalogModelHarness(agent) !== null ||
        nativeHarness === "codex-native" ||
        nativeHarness === "devin-native") &&
      submittedModel
        ? submittedModel
        : null;
    const normalizedReasoningEffort =
      !smartRoutingHarnessSelected &&
      !routingOwnsModel &&
      (sandboxDefaultModelsEnabled ||
        nativeAgentHasCapability(agent, "permissionMode") ||
        selectedNativeHarness === "pi-native" ||
        nativeHarness === "codex-native" ||
        nativeHarness === "devin-native") &&
      pickedEffort
        ? pickedEffort
        : null;
    return {
      costControlOverride,
      routingOwnsModel,
      model: normalizedModelOverride,
      effort: normalizedReasoningEffort,
    };
  };

  /** What Create project saves as the project's placement and session defaults. */
  const homeProjectRequest = (): HomeProjectRequest => {
    const { model, effort } = launchModelSettings(
      agentList.find((entry) => entry.id === effectiveAgentId),
    );
    return {
      brief: outgoingPrompt().trim(),
      sandbox: sandboxSelected
        ? { provider: effectiveSandboxProvider ?? null, repositories: sandboxRepoSelections }
        : null,
      hostId: selectedHostId,
      workspace: workspaceValid ? workspaceTrimmed : null,
      launch: {
        ...(effectiveAgentId ? { agentId: effectiveAgentId } : {}),
        harness: projectLeadHarness,
        ...(model ? { model } : {}),
        ...(effort ? { effort } : {}),
        ...(rolePermissionMode ? { permissionMode: rolePermissionMode } : {}),
      },
    };
  };

  async function handleCreate() {
    if (siblingSource && draftState.nestedProvisional !== nestedProvisional) return;
    // Captured before any await: a newer prompt link can replace the kept record
    // while an earlier submit is still waiting on a pre-create check.
    const submittedLinkedPrompt = keptLinkedRef.current;
    // Mirror the Send button's disabled condition (canSubmit) so the Enter-key
    // and form-submit paths that call this directly can't create a session with
    // a blank message, host, agent, or workspace.
    if (!canSubmit) {
      handleBlockedSubmit();
      return;
    }
    if (highlight.refusal !== null) {
      setCreateError(highlight.refusal);
      return;
    }
    if (homeProjectDraft !== null) {
      void homeProject.submit(homeProjectRequest());
      return;
    }
    if (createAttemptRef.current !== null) return;
    const createAttempt = Symbol();
    createAttemptRef.current = createAttempt;
    // BrowserRouter may defer its React update even though history already
    // changed. Remember the submit location so a late create cannot redirect
    // after the user has navigated elsewhere while this component is still
    // mounted in the outgoing transition tree.
    const createLocation = window.location.href;
    if (siblingSourceId && (!siblingSource || info === "loading" || !info.sibling_sessions)) return;
    const returnToCanvas = searchParams.has(CANVAS_QUERY_PARAM) && isFeatureEnabled(info, "canvas");
    let createdCanvasId = selectedProject ? (configProjectId ?? MAIN_CANVAS_ID) : MAIN_CANVAS_ID;
    const sessionLocation = (sessionId: string) =>
      returnToCanvas ? canvasLocation(createdCanvasId, sessionId) : `/c/${sessionId}`;
    const stillViewingLocalSession = (sessionId: string) => {
      const destination = sessionLocation(sessionId);
      return window.location.pathname.endsWith(
        typeof destination === "string" ? destination : destination.pathname,
      );
    };
    setCreating(true);
    setCreateError(null);
    let localConv: {
      tempConvId: string;
      pendingMsgTempId: string;
      createToken: string;
    } | null = null;
    let createdSessionId: string | undefined;
    // A page waiting on this create (a space's New session) learns of the session only once
    // it took its first message; any other end of this call reports the attempt failed.
    const creationAttempt = beginSessionCreation();
    let creationNoted = false;
    let undeliveredPrompt: PendingInitialPrompt | null = null;
    // Single teardown for EVERY create-failure exit (the `catch` and the
    // `"error" in created` early return): drop the client-only conversation and,
    // if the user is still on it, send them back to landing so the restored
    // draft (and the create error) have somewhere to surface. Without this, a
    // failure after the navigate-first jump strands a read-only phantom chat.
    const tearDownLocalConversation = () => {
      if (localConv === null) return;
      const stillOnTempRoute = stillViewingLocalSession(localConv.tempConvId);
      const wasViewing = removeLocalConversation(localConv.tempConvId);
      // Gated on `wasViewing` (not `onScreenRef` — the landing already unmounted).
      if (wasViewing && stillOnTempRoute) {
        // Back where the create started, keeping a space's New session (and full screen):
        // a failed create is not the viewer leaving the space behind.
        navigate(
          returnToCanvas || siblingSourceId || searchParams.has(SPACE_START_PARAM)
            ? { pathname: "/", search: `?${searchParams.toString()}` }
            : "/",
        );
      }
    };
    try {
      if (siblingSource && draftState.nestedProvisional !== nestedProvisional) return;
      // Spend the draft only once provisioning starts.
      // A composer remounted in this commit would otherwise restore the submitted text.
      if (draftState.draft !== null) writeLandingDraft(draftState, null);
      storeLandingDraft(siblingSourceId, draftViewerRef.current, null);
      draftState.storedBy = composerId;
      submittedDraftRevisionRef.current = draftState.revision;
      submittedRef.current = true;
      draftState.nestedProvisional = undefined;
      submittedLinkedPromptRef.current = submittedLinkedPrompt;
      if (submittedLinkedPrompt !== null) submittedKeptPromptIds.add(submittedLinkedPrompt.id);
      if (siblingSource) updateNestedSessionDraft(queryClient, nestedProvisional.id);
      trackClick("new_chat.start_session", "button");
      if (sandboxRepoSelections.length > 0) {
        writeLastSandboxRepos(sandboxRepoSelections);
      }
      const trimmedBranch = branchName.trim();
      const composerContextLabels = composerContextToLabels(composerContextState);
      // `shouldCreateWorktree` (component scope): true only when a branch is
      // named and the workspace isn't already an existing worktree. Starting
      // in an existing worktree sends no git opts — the workspace is bound
      // straight to that dir, which also sidesteps the "branch already
      // exists" guard.
      const agent = agentList.find((a) => a.id === effectiveAgentId);
      const nativeAgent = nativeCodingAgentForAvailableAgent(agent);
      const nativeLabels = nativeWrapperLabelsForAgent(agent);
      const agentSupportsPermissionMode = nativeAgentHasCapability(agent, "permissionMode");
      const agentSupportsApprovalMode =
        nativeAgentHasCapability(agent, "approvalMode") || isGenieAgent;
      const agentSupportsCursorMode = nativeAgentHasCapability(agent, "cursorMode");
      const agentSupportsAgySkip = nativeAgentHasCapability(agent, "skipPermissions");
      const agentSupportsDevinPermission = nativeAgentHasCapability(agent, "devinPermission");
      const agentSupportsModelPicker = nativeAgentHasCapability(agent, "modelPicker");
      const agentHostCatalogHarness = hostCatalogModelHarness(agent);
      const {
        costControlOverride,
        routingOwnsModel,
        model: normalizedModelOverride,
        effort: normalizedReasoningEffort,
      } = launchModelSettings(agent);
      // A pinned native pane routes its MODEL at create too: the terminal
      // launches with the session row and its turns start in the TUI, so
      // routing after the fact means blocking the first prompt and replaying
      // it. Sending the prompt here pins `model_override` before the pane
      // exists. Bundle agents are excluded — they route on the first message
      // event by design.
      const pinnedNativeRoutes =
        routingOwnsModel &&
        !smartRoutingHarnessSelected &&
        SMART_ROUTING_ARMS.some((harness) => harness === nativeAgent?.harness);

      // Resolved default (shown when nothing is pinned): the catalog's default
      // row's provider-facing model id, else its row id.
      const defaultModelRow = pickerModelOptions.find((option) => option.isDefault);
      const resolvedDefaultModel = defaultModelRow?.model ?? defaultModelRow?.id ?? null;

      // Prepend each "@"-tagged path as an attachment marker on its own line —
      // the same wording the native executors emit and that title-seeding
      // strips. The runner, rooted at this workspace, reads the on-disk file
      // from the marker; no upload happens. Folders carry a trailing "/".
      // Computed BEFORE the create so `smart_routing_message` classifies the
      // prompt the agent actually receives, not the raw textarea value.
      const initialPrompt = outgoingPrompt();
      // Native terminal agents open terminal-first: `omnigent.ui: terminal`
      // tells the UI to render the terminal wrapper, and `omnigent.wrapper`
      // selects which CLI bridge the runner launches — the values are the
      // registered wrapper ids the runner keys off, not the display name. The
      // DANGEROUS codex full-bypass opt-in rides along as an extra label (only
      // when the toggle is armed for a codex-native agent) so the runner
      // launches with --dangerously-bypass-approvals-and-sandbox and the choice
      // survives reload.
      const baseLabels = {
        ...(nativeLabels ?? {}),
        ...(agentSupportsApprovalMode && !isGenieAgent && bypassSandbox
          ? { [CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY]: "1" }
          : {}),
        ...(codexPlanModeSelectable && codexPlanMode
          ? { [CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY]: "plan" }
          : {}),
      };
      // File atomically into the selected project.
      let createProjectId = selectedProject !== "" ? configProjectId : null;
      if (selectedProject && createProjectId === null) {
        const project =
          draftState.createdProject?.name === selectedProject
            ? draftState.createdProject
            : await apiCreateProject(selectedProject).catch((error: unknown) =>
                projectAfterCreateConflict(selectedProject, error),
              );
        draftState.createdProject = { id: project.id, name: selectedProject, projectsUpdatedAt };
        createProjectId = project.id;
        createdCanvasId = project.id;
        void queryClient.invalidateQueries({ queryKey: ["projects"] });
      }
      const localProject =
        createProjectId !== null ? { id: createProjectId, name: selectedProject } : undefined;
      // Server-side default-fill: a slot still holding its untouched project-
      // config seed (per the source refs) is OMITTED so the server fills it
      // from the config. Any user interaction — even re-picking the exact
      // config value — cleared the ref, so an explicit choice is always SENT
      // (the server treats it as authoritative and only warns on mismatch).
      // The value-equality guard checks the server's config, so it also sends last-start seeds.
      const agentFromProjectConfig =
        createProjectId !== null &&
        agentFromConfigRef.current &&
        storedProjectConfig?.agent_id != null &&
        effectiveAgentId === storedProjectConfig.agent_id;
      const workspaceFromProjectConfig =
        createProjectId !== null &&
        workspaceFromConfigRef.current &&
        storedProjectConfig?.workspace != null &&
        workspaceTrimmed === storedProjectConfig.workspace;
      const createLabels: Record<string, string> = { ...baseLabels, ...composerContextLabels };

      if (siblingSource) createLabels[CLIENT_CREATE_TOKEN_LABEL] = nestedProvisional.token;
      const skill = isNativeTerminalAgent
        ? null
        : matchSkillInvocation(initialPrompt, availableSkills);
      const serverOwnsInitialInput =
        sandboxSelected && info !== "loading" && info.durable_initial_input === true;
      if (!serverOwnsInitialInput) {
        undeliveredPrompt = { text: initialPrompt, skill, files: files };
      }
      const initialInput =
        skill !== null
          ? {
              type: "slash_command",
              data: { kind: "skill", name: skill.name, arguments: skill.args },
            }
          : {
              type: "message",
              data: { role: "user", content: [{ type: "input_text", text: initialPrompt }] },
            };
      let data: { id: string };
      // The agent the create ran; a custom agent's id comes back from its create.
      let launchedAgentId = effectiveAgentId;

      if (effectiveAgentId === PENDING_AGENT_ID && pendingAgent) {
        // Custom agents upload their bundle with the session. Sibling and managed
        // creates launch server-side; ordinary connected-host creates launch below.
        const bundle = await buildAgentBundle(pendingAgent);
        let bundledGitOptions: Parameters<typeof launchRunner>[3];
        if (shouldCreateWorktree) {
          bundledGitOptions = {
            branchName: trimmedBranch,
            baseBranch: baseBranch.trim() || undefined,
          };
        } else if (startInExistingWorktree) {
          bundledGitOptions = { branchName: activeWorktree!.branch!, existingWorktree: true };
        }
        const metadata: Parameters<typeof createBundledSession>[1] = { labels: createLabels };
        if (siblingSourceId) metadata.sibling_source_id = siblingSourceId;
        // The new sandbox's host id, minted client-side as the JSON create does.
        const managedBundleHostId = sandboxSelected ? await managedSandboxHostId(info) : undefined;
        if (sandboxSelected) {
          metadata.host_type = "managed";
          if (managedBundleHostId) metadata.host_id = managedBundleHostId;
          metadata.workspaces = composeSandboxWorkspaces(sandboxRepoSelections);
          if (sandboxProvider !== null) metadata.sandbox_provider = sandboxProvider;
          if (selectedSandboxProfile !== null) {
            metadata.sandbox_profile_id = selectedSandboxProfile.id;
            metadata.sandbox_profile_revision = selectedSandboxProfile.revision;
          }
          if (createProjectId !== null) {
            metadata.workspace = null;
            metadata.git = null;
          }
          if (serverOwnsInitialInput) metadata.initial_input = initialInput;
        } else if (siblingSourceId && selectedHostId) {
          metadata.host_id = selectedHostId;
          if (bundledGitOptions) {
            metadata.git = {
              branch_name: bundledGitOptions.branchName,
              base_branch: bundledGitOptions.baseBranch,
              existing_worktree: bundledGitOptions.existingWorktree,
            };
          }
        }
        if (mcpServicesForLaunch.length) {
          metadata.mcp_registry_services = mcpServicesForLaunch;
        }
        // A config-seeded workspace is omitted on a `project_id` create so the
        // server default-fills it (same field semantics as the JSON path).
        if (
          !sandboxSelected &&
          workspaceTrimmed &&
          (siblingSourceId || !workspaceFromProjectConfig)
        ) {
          metadata.workspace = workspaceTrimmed;
        }
        if (createProjectId !== null) {
          // Atomic filing: the server sets first-class `project_id` at create.
          metadata.project_id = createProjectId;
        }
        const bundled = await createBundledSession(
          bundle,
          metadata,
          serverOwnsInitialInput ? files : [],
        );
        data = { id: bundled.id };
        createdSessionId = data.id;
        if (draftState.createdProject?.id === createProjectId)
          draftState.createdProject = undefined;
        launchedAgentId = bundled.agentId ?? null;
        // Route the new session's first requests by the host id it was created with.
        if (managedBundleHostId) setSessionHost(data.id, managedBundleHostId);
        // Register create_session for the custom-agent (bundled) path too —
        // otherwise both sandbox and computer bundled creates emit nothing. Split
        // by the picked host; interactionTelemetry completes/settles the span.
        markSessionCreated(data.id, sandboxSelected ? "sandbox" : "computer");
        if (!siblingSourceId && !sandboxSelected && selectedHostId && workspaceTrimmed) {
          await launchRunner(selectedHostId, data.id, workspaceTrimmed, bundledGitOptions);
        }
        // Only now does the session exist for this create: a runner that failed to launch
        // leaves the draft with the viewer, and nothing counts it delivered.
        noteSessionCreatedHere(data.id, initialPrompt, creationAttempt);
        creationNoted = true;
        // A create that carried the first message is its acceptance; otherwise the first send is.
        if (serverOwnsInitialInput) noteFirstInputAccepted(data.id, initialPrompt);
        // Clear pending agent after successful creation.
        setPendingAgent(null);
      } else {
        // Normal path: bind to an existing registered agent.
        const provisional = siblingSource ? nestedProvisional : newTempConversation();
        try {
          // The floating panel delivers the first message itself; no window shows a temp chat.
          localConv = floating
            ? null
            : beginLocalConversation(initialPrompt, files, provisional, localProject, {
                // Seed the temp session with the NORMALIZED create identity so the
                // optimistic composer shows the model/effort/harness/routing being
                // created, not state projected from the previously active session.
                modelOverride: normalizedModelOverride,
                llmModel: resolvedDefaultModel,
                reasoningEffort: normalizedReasoningEffort,
                // The RESOLVED native wrapper harness (e.g. "codex-native"), not the
                // usually-null pickedHarness for a native agent — so the temp page
                // adapter can re-derive the native model/effort/permission identity.
                harness: smartRoutingHarnessSelected
                  ? null
                  : (selectedNativeHarness ?? pickedHarness ?? null),
                costControlModeOverride: costControlOverride ?? null,
                boundAgentId: effectiveAgentId,
                // Name (not just id) so the in-session temp composer can evaluate
                // routing eligibility (isCostRoutingSession needs a bound agent).
                boundAgentName: agent?.display_name ?? agent?.name ?? null,
                // Chosen host so temp routing's per-family gateway guard uses the
                // real host (null for a sandbox create).
                hostId: sandboxSelected ? null : selectedHostId,
              });
          if (localConv !== null && !onProjectHome) {
            navigate(sessionLocation(localConv.tempConvId));
          }
        } catch {
          /* non-fatal: the response still opens the server session */
        }
        const createToken = localConv?.createToken ?? provisional.token;
        const matchOwnCreate = (item: SessionListWireItem) =>
          item.parent_session_id == null &&
          item.labels?.[CLIENT_CREATE_TOKEN_LABEL] === createToken;
        const managedHostId = sandboxSelected ? await managedSandboxHostId(info) : undefined;
        const createPayload = JSON.stringify({
          ...(siblingSourceId ? { sibling_source_id: siblingSourceId } : {}),
          ...(serverOwnsInitialInput ? { initial_input: initialInput } : {}),
          // Config-seeded agent on a `project_id` create: omitted so the
          // server default-fills it from the project config.
          ...(agentFromProjectConfig ? {} : { agent_id: effectiveAgentId }),
          ...(mcpServicesForLaunch.length ? { mcp_registry_services: mcpServicesForLaunch } : {}),
          ...(createProjectId !== null ? { project_id: createProjectId } : {}),
          ...(sandboxSelected
            ? {
                host_type: "managed",
                // The repos to clone in parallel; the agent starts in the one
                // repo, or the parent that holds them all. Empty = empty
                // sandbox workspace.
                workspaces: composeSandboxWorkspaces(sandboxRepoSelections),
                // On a `project_id` create an ABSENT (path) workspace would be
                // default-filled with the config's path workspace, which a
                // managed create rejects — pin an explicit null (explicit
                // values are never replaced by project hints). Same guard for
                // a config-stored `git` block: a sandbox has no host for the
                // server to create a worktree on.
                ...(createProjectId !== null ? { workspace: null, git: null } : {}),
                // Omitted when null so a default create is unchanged.
                ...(sandboxProvider !== null ? { sandbox_provider: sandboxProvider } : {}),
                ...(selectedSandboxProfile !== null
                  ? {
                      sandbox_profile_id: selectedSandboxProfile.id,
                      sandbox_profile_revision: selectedSandboxProfile.revision,
                    }
                  : {}),
                // The new sandbox host's id, in the server's minted shape;
                // keys the create and the session's requests until it binds.
                ...(managedHostId ? { host_id: managedHostId } : {}),
                ...(sandboxPreviewEnabled && sandboxModels.data?.configuration_revision
                  ? {
                      inference_configuration_revision: sandboxModels.data.configuration_revision,
                    }
                  : {}),
              }
            : {
                host_id: selectedHostId,
                // Config-seeded workspace on a `project_id` create: omitted
                // so the server default-fills it (see agent_id above).
                ...(workspaceFromProjectConfig ? {} : { workspace: workspaceTrimmed }),
                // Create a new worktree, or bind an existing one
                // (`existing_worktree` records the branch for the sidebar +
                // delete flow without creating anything), or neither. Always
                // explicit when set: the branch name is generated (or typed)
                // client-side, so the server cannot default-fill it.
                git: shouldCreateWorktree
                  ? { branch_name: trimmedBranch, base_branch: baseBranch.trim() || undefined }
                  : startInExistingWorktree
                    ? { branch_name: activeWorktree!.branch!, existing_worktree: true }
                    : createProjectId !== null && workspaceIsNonGit
                      ? null
                      : undefined,
              }),
          // Native-wrapper labels and the selected harness options.
          // Smart Routing sends none of these: the bound agent is only a
          // placeholder, so the placeholder's wrapper labels, launch args and
          // model would all describe a CLI the router may not pick. The
          // server stamps the routed wrapper's labels once it has rebound.
          labels: {
            ...(smartRoutingHarnessSelected ? {} : createLabels),
            [CLIENT_CREATE_TOKEN_LABEL]: createToken,
          },
          ...(isGenieAgent &&
          !smartRoutingHarnessSelected &&
          genieCreatePermissionMode(approvalMode) !== undefined
            ? { permission_mode: genieCreatePermissionMode(approvalMode) }
            : {}),
          // Native wrapper mode flags are persisted as terminal launch args.
          terminal_launch_args:
            smartRoutingHarnessSelected || isGenieAgent
              ? undefined
              : agentSupportsPermissionMode &&
                  permissionMode !== CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE
                ? ["--permission-mode", permissionMode]
                : agentSupportsApprovalMode && approvalMode !== CODEX_NATIVE_DEFAULT_APPROVAL_MODE
                  ? (approvalModeTable.find((m) => m.value === approvalMode)?.args ?? [])
                  : agentSupportsCursorMode && cursorExecMode !== CURSOR_NATIVE_DEFAULT_EXEC_MODE
                    ? (CURSOR_NATIVE_EXEC_MODES.find((m) => m.value === cursorExecMode)?.args ?? [])
                    : agentSupportsAgySkip && agySkipMode !== AGY_NATIVE_DEFAULT_SKIP_MODE
                      ? (AGY_NATIVE_SKIP_MODES.find((m) => m.value === agySkipMode)?.args ?? [])
                      : agentSupportsDevinPermission &&
                          devinPermissionMode !== DEVIN_NATIVE_DEFAULT_PERMISSION_MODE
                        ? (DEVIN_NATIVE_PERMISSION_MODES.find(
                            (m) => m.value === devinPermissionMode,
                          )?.args ?? [])
                        : undefined,
          // Smart Routing starts the routed CLI in automatic review; Manual asks the
          // server for the routed CLI's explicit manual mode.
          ...(smartRoutingHarnessSelected &&
          smartRoutingApprovalSupported &&
          smartRoutingApproval === SMART_ROUTING_MANUAL
            ? { automatic_approval: false }
            : {}),
          // Model + reasoning effort, persisted on the session row before
          // the runner launches. An unselected ("") knob is omitted so the
          // harness keeps its own configured/default value.
          model_override: normalizedModelOverride ?? undefined,
          reasoning_effort: normalizedReasoningEffort ?? undefined,
          cost_control_mode_override: costControlOverride,
          // Top-level Smart Routing sends the same "auto" sentinel the bundle
          // path does; the server tells them apart by the bound agent being a
          // native wrapper, and routes at create time (the terminal launches
          // with the row, so there is no first message to wait for). The
          // routing hint is separate from first-input delivery.
          harness_override: smartRoutingHarnessSelected
            ? AUTO_HARNESS_ID
            : (pickedHarness ?? undefined),
          smart_routing_message:
            smartRoutingHarnessSelected || pinnedNativeRoutes ? initialPrompt : undefined,
        });
        const createForm = serverOwnsInitialInput && files.length > 0 ? new FormData() : null;
        if (createForm !== null) {
          createForm.append("metadata", createPayload);
          for (const file of files) createForm.append("initial_files", file, file.name);
        }
        // A rate-limited create goes again on its own; the server never saw it.
        const createRequest = createWithRateLimitRetries(
          () =>
            authenticatedFetch("/v1/sessions", {
              method: "POST",
              // createWithRateLimitRetries resends a 429 itself, with its countdown.
              retryRateLimited: false,
              headers: {
                ...(createForm === null ? { "Content-Type": "application/json" } : {}),
                ...backgroundSessionTitlesRequestHeaders(),
                ...timezoneRequestHeaders(),
              },
              body: createForm ?? createPayload,
            }),
          `create-rate-limited-${createToken}`,
        );
        // Managed launch validation continues after the row is announced, so
        // only its HTTP response can resolve the temp chat.
        const abortPush = new AbortController();
        const pushedRow = sandboxSelected
          ? Promise.resolve(null)
          : nextPushedSession(matchOwnCreate, abortPush.signal);
        const confirmed = (async (): Promise<{ id: string } | { error: string }> => {
          const response = await createRequest;
          if (!response.ok) {
            if (sandboxSelected) {
              void queryClient.invalidateQueries({ queryKey: SANDBOX_PROFILES_QUERY_KEY });
            }
            if (sandboxPreviewEnabled && response.status === 409) {
              void queryClient.invalidateQueries({
                queryKey: sandboxModelOptionsKey(
                  previewSandboxProvider,
                  previewHarness,
                  effectiveAgentId,
                  cacheUser,
                ),
              });
            }
            return { error: await describeCreateError(response) };
          }
          const created = (await response.json()) as {
            id: string;
            labels?: Record<string, string>;
          };
          // Route the new session's first requests by its chosen host id
          // before any snapshot of it loads. Only seeds: a null here would
          // erase a host the session's snapshot already recorded.
          const requestedHostId = sessionRoutingHostId(null, created.labels);
          if (requestedHostId !== null) setSessionHost(created.id, requestedHostId);
          return { id: created.id };
        })();
        // Once the create answers, its id is authoritative — stop listening.
        void confirmed.finally(() => abortPush.abort()).catch(() => {});
        const created = await new Promise<{ id: string } | { error: string }>((resolve, reject) => {
          // Only a match settles this; an abort resolves null and leaves the
          // response to decide.
          void pushedRow.then((row) => {
            if (row !== null) resolve({ id: row.id });
          });
          confirmed.then(resolve, reject);
        });
        abortPush.abort();
        // A row is only written (and announced) after the create has validated
        // the workspace and agent, so winning on the push can't skip past an
        // error the user needed to see on this screen.
        if ("error" in created) {
          returnDraftToUser(localConv?.tempConvId);
          // On the navigate-first path the landing screen is unmounted, so tear
          // down the phantom chat, return to landing, and surface the error as a
          // toast (survives the remount); inline error only when still on landing.
          tearDownLocalConversation();
          if (localConv !== null) showToast(created.error);
          else setCreateError(created.error);
          return;
        }
        data = { id: created.id };
        createdSessionId = data.id;
        if (draftState.createdProject?.id === createProjectId)
          draftState.createdProject = undefined;
        // Register create_session (created → first AI activity), split by host.
        // New Chat is the only create path that can produce a managed sandbox;
        // interactionTelemetry completes/settles the span once the session runs.
        markSessionCreated(created.id, sandboxSelected ? "sandbox" : "computer");
        noteSessionCreatedHere(created.id, initialPrompt, creationAttempt);
        creationNoted = true;
        if (serverOwnsInitialInput) noteFirstInputAccepted(created.id, initialPrompt);
        if (sandboxSelected) {
          const launchedRow = sandboxCatalog?.find((row) => row.id === normalizedModelOverride);
          markSandboxLaunch(created.id, {
            model: normalizedModelOverride ?? null,
            effort: normalizedReasoningEffort ?? null,
            modelLabel: launchedRow ? nativeModelLabel(launchedRow) : null,
          });
        }
      }
      // Persist the configuration that actually launched. Modal Save updates
      // storage eagerly so an immediate Send cannot observe stale state; this
      // successful-create snapshot also covers restored drafts and every
      // harness-specific creation path.
      let launchedOptions: HarnessOptions | null = null;
      if (!smartRoutingHarnessSelected) {
        launchedOptions = createdHarnessOptions({
          harness: permissionHarness ?? agentHostCatalogHarness,
          supportsPermissionMode: agentSupportsPermissionMode,
          supportsDevinMode,
          supportsApprovalMode: agentSupportsApprovalMode,
          supportsCursorMode: agentSupportsCursorMode,
          supportsAgySkipPermissions: agentSupportsAgySkip,
          supportsModelPicker:
            agentSupportsModelPicker ||
            agentHostCatalogHarness !== null ||
            nativeAgent?.harness === "codex-native",
          supportsEffortPicker:
            selectedNativeHarness === "pi-native" || selectedNativeHarness === "codex-native",
          permissionMode,
          approvalMode,
          bypassSandbox,
          cursorExecMode,
          agySkipMode,
          devinPermissionMode,
          pickedModel,
          pickedEffort,
          smartRoutingEligible: effectiveAgentId !== PENDING_AGENT_ID && smartRoutingEligible,
          costControlMode,
        });
        if (launchedOptions !== null) {
          writeHarnessOption(permissionHarness ?? agentHostCatalogHarness, launchedOptions);
        }
      }
      const launchProjectId = createProjectId;
      if (createProjectId !== null) {
        // The create filed the session atomically via first-class
        // `project_id` — no follow-up move. Still refresh the project lists:
        // the target folder fetches its own paginated list
        // (useProjectSessions), separate from the global conversations list.
        void queryClient.invalidateQueries({ queryKey: ["projects"] });
        void queryClient.invalidateQueries({ queryKey: ["project-sessions"] });
      }
      // This start becomes the project's default for its next session.
      if (launchProjectId !== null) {
        writeProjectLaunchDefaults(
          launchProjectId,
          {
            ...(launchedAgentId !== null && launchedAgentId !== PENDING_AGENT_ID
              ? {
                  agentId: launchedAgentId,
                  pickedHarness,
                  ...(launchedOptions !== null
                    ? {
                        harness: selectedNativeHarness ?? undefined,
                        harnessOptions: launchedOptions,
                      }
                    : {}),
                }
              : {}),
            hostId: sandboxSelected ? SANDBOX_HOST_CHOICE : (selectedHostId ?? undefined),
            workspace: sandboxSelected ? undefined : workspaceTrimmed,
          },
          storedProjectConfig ?? {},
        );
      }
      // Sandbox creates have no user-picked workspace to remember.
      if (!sandboxSelected) addRecent(workspaceTrimmed);
      // Remember the launched harness so the picker promotes it out of "More"
      // next time. Recorded only on a successful create, so a harness the user
      // merely browsed past never earns a primary slot.
      if (selectedNativeHarness !== null) addRecentHarness(selectedNativeHarness);
      // SDK invocations resolve on the runner after create; native CLIs receive plain text.
      // Scope the recall entry to the new session id so ArrowUp surfaces it in
      // the freshly-opened chat. Sanitized text so recall reproduces what was sent.
      appendPromptHistoryEntry(initialPrompt, data.id);
      // The session was created — drop any draft a detour back to this
      // screen stashed, so the next visit starts clean.
      if (submittedLinkedPrompt !== null) {
        if (keptLinkedRef.current === submittedLinkedPrompt) keptLinkedRef.current = null;
        forgetKeptLinkedPrompt(siblingSourceId, submittedLinkedPrompt);
        submittedKeptPromptIds.delete(submittedLinkedPrompt.id);
      }
      if (submittedDraftRevisionRef.current === draftState.revision) {
        writeLandingDraft(draftState, null);
      }

      if (siblingSource) updateNestedSessionDraft(queryClient, nestedProvisional.id, data.id);
      // `localConv` is set only when a real agent id was resolved up front.
      if (localConv !== null && effectiveAgentId !== null) {
        const tempConvId = localConv.tempConvId;
        promoteSessionDraft(localConv.tempConvId, data.id);
        // Hydrate the temp id, binding server-owned input or sending on older servers.
        hydrateLocalConversation(
          localConv.tempConvId,
          data.id,
          effectiveAgentId,
          initialPrompt,
          files,
          localConv.pendingMsgTempId,
          skill,
          returnToCanvas
            ? (_to, options) => navigate(sessionLocation(data.id), options)
            : // Still on the temporary session's page: its requests, such as a cited file, move too.
              (to, options) => navigate(`${to}${window.location.search}`, options),
          () => stillViewingLocalSession(tempConvId),
          localProject,
          serverOwnsInitialInput,
        );
        void queryClient.refetchQueries({ queryKey: ["conversations"] });
      } else {
        // Server-first: a pending custom agent (or no client cache in tests).
        // Keep a browser delivery draft only when the create did not accept the input.
        recordOptimisticTitle(data.id, initialPrompt);
        void queryClient.refetchQueries({ queryKey: ["conversations"] });
        if (floating) {
          // The panel opens the session in a main window and delivers the first message.
          floating.launch({
            sessionId: data.id,
            text: initialPrompt,
            skill,
            files: files,
            inputAccepted: serverOwnsInitialInput,
          });
        } else {
          if (!serverOwnsInitialInput)
            setPendingInitialPrompt(data.id, { text: initialPrompt, skill, files: files });
          // Only the full chat delivers a pending prompt, so the project home hands off to it.
          if (
            (!onProjectHome || !serverOwnsInitialInput) &&
            onScreenRef.current &&
            window.location.href === createLocation
          ) {
            navigate(sessionLocation(data.id));
          }
        }
      }
      if (onProjectHome && onScreenRef.current) onSessionStarted?.();
    } catch (error) {
      if (siblingSource && createdSessionId) {
        const stillViewing = localConv
          ? stillViewingLocalSession(localConv.tempConvId)
          : onScreenRef.current && window.location.href === createLocation;
        if (
          undeliveredPrompt &&
          (localConv === null || hasPendingLocalMessage(localConv.tempConvId))
        ) {
          setPendingInitialPrompt(createdSessionId, undeliveredPrompt);
        }
        if (localConv) removeLocalConversation(localConv.tempConvId);
        updateNestedSessionDraft(queryClient, nestedProvisional.id, createdSessionId);
        void queryClient.refetchQueries({ queryKey: ["conversations"] });
        showToast("Session created, but setup didn't finish. Open the session to continue.");
        if (stillViewing) {
          navigate(sessionLocation(createdSessionId));
        }
        return;
      }
      const msg =
        error instanceof ApiError
          ? error.message
          : "Couldn't reach the server. Check your connection and try again.";
      returnDraftToUser(localConv?.tempConvId);
      tearDownLocalConversation();
      // Toast when the landing screen is gone (navigate-first); inline otherwise.
      if (localConv !== null) showToast(msg);
      else setCreateError(msg);
    } finally {
      if (!creationNoted) noteSessionCreationFailed(creationAttempt);
      if (createAttemptRef.current === createAttempt) {
        createAttemptRef.current = null;
        setCreating(false);
      }
    }
  }

  const handleCreateRef = useRef(handleCreate);
  handleCreateRef.current = handleCreate;
  useEffect(() => {
    if (workflowToSend === null || message !== workflowToSend) return;
    setWorkflowToSend(null);
    void handleCreateRef.current();
  }, [workflowToSend, message]);

  const sendLabel = homeProjectDraft !== null ? "Create project" : "Start session";
  const placeholderText = siblingSourceId
    ? "What should this agent work on?"
    : homeProjectDraft?.custom
      ? "Describe what your factory should do…"
      : homeProjectDraft !== null
        ? "Describe what this project should do…"
        : isMobileViewport
          ? "Describe a task..."
          : selectedProject
            ? `Start a new session in ${selectedProject}`
            : "Describe a task to start a new session…";

  const isCloudHostEntry = (host: Host) =>
    !!host.sandbox_provider || host.name.toLowerCase().includes("cloud");
  const isReconnectRow = (host: Host) =>
    host.status === "offline" && host.host_id === thisMachineHostId && canConnectThisMachine;
  // The panel hides offline hosts other than this Mac; the main window offers them.
  // The selected host stays listed (disabled while offline) so the chip's choice is visible.
  const pickable = (host: Host) =>
    !floating || host.host_id === selectedHostId || panelAllowsHost(panelHostId, host);
  const hidesOfflineHosts = offlineHosts.some((host) => !pickable(host));
  // Keep the selected host and this machine's reconnect action above the fold.
  const listedHosts = [
    ...onlineHosts,
    ...offlineHosts.filter((host) => host.host_id === selectedHostId || isReconnectRow(host)),
  ].filter(pickable);
  // Preserve /v1/hosts order: most recently updated first.
  const otherOfflineHosts = offlineHosts.filter(
    (host) => host.host_id !== selectedHostId && !isReconnectRow(host) && pickable(host),
  );
  const cloudHosts = listedHosts.filter(isCloudHostEntry);
  const localHosts = listedHosts.filter((host) => !isCloudHostEntry(host));
  const myMachines = allHosts.filter((host) => !isCloudHostEntry(host) && pickable(host));
  let myMachinesEmptyText: string | null = null;
  if (myMachines.length === 0) {
    myMachinesEmptyText = "No hosts connected yet.";
  } else if (!myMachines.some((host) => host.status === "online")) {
    myMachinesEmptyText = "No hosts online.";
  }
  const hasCloudOptions =
    managedSandboxesEnabled ||
    showDisabledSandboxWithDocs ||
    cloudHosts.length > 0 ||
    showArcaOption;
  const renderHostMenuItem = (host: Host) => {
    const reconnect = isReconnectRow(host);
    return (
      <DropdownMenuItem
        key={host.host_id}
        onSelect={() => {
          if (reconnect) pendingConnectRef.current = true;
          else selectHost(host.host_id);
        }}
        disabled={reconnect ? connectingThisMachine : host.status !== "online"}
        data-testid={
          reconnect
            ? "new-chat-landing-run-on-this-machine"
            : `new-chat-landing-host-${host.host_id}`
        }
        data-active={!sandboxSelected && host.host_id === selectedHostId ? "true" : undefined}
        title={`${host.name} — ${host.status}`}
        className={cn("mobile-touch-target", reconnect ? "group" : undefined)}
      >
        <HostOption
          host={host}
          cloud={isCloudHostEntry(host)}
          displayName={displayNameForHost(host, thisMachineLabelHostId, navigator.userAgent)}
          subtitle={host.host_id === arcaHostId ? "Arca instance" : undefined}
          action={
            reconnect ? (
              <span
                className="inline-flex h-6 shrink-0 items-center rounded-md px-2 text-xs font-medium text-muted-foreground group-hover:text-foreground"
                data-testid="new-chat-landing-use-this-machine"
              >
                {connectingThisMachine ? <ConnectingText /> : "Use this machine"}
              </span>
            ) : undefined
          }
        />
      </DropdownMenuItem>
    );
  };

  const mcpRegistryPicker = mcpRegistryEnabled ? (
    <McpRegistryLaunchPicker
      key="mcp-registry-picker"
      selected={mcpRegistryServices}
      catalog={mcpRegistryCatalog}
      disabled={creating}
      onAuthorizingChange={setMcpAuthorizing}
      onToggle={toggleMcpRegistryService}
    />
  ) : null;

  // The two compact triggers preserve the existing directory and worktree
  // actions while exposing their distinct state truthfully.
  const workspaceChip = (
    <ComposerWorkspaceTrigger
      kind="directory"
      label={noExecutionTargetSelected ? "No host selected" : visibleWorktreeHeader.repositoryLabel}
      iconOnly={noExecutionTargetSelected}
      icon={
        workspaceIsGit ? (
          <FolderGit2Icon
            className="size-3.5 shrink-0"
            data-testid="new-chat-landing-workspace-icon-git"
          />
        ) : (
          <FolderIcon
            className="size-3.5 shrink-0"
            data-testid="new-chat-landing-workspace-icon-folder"
          />
        )
      }
      aria-label={
        noExecutionTargetSelected
          ? "Working directory: No host selected"
          : `Working directory: ${visibleWorkspace || "Not selected"}`
      }
      tooltip={
        noExecutionTargetSelected
          ? "No host selected"
          : visibleWorkspace
            ? `Working directory: ${visibleWorkspace}`
            : "Working directory not selected"
      }
      menuOpen={workspacePopoverOpen}
      disabled={noExecutionTargetSelected || workspaceLoading}
      aria-busy={workspaceLoading || undefined}
      className={noExecutionTargetSelected || workspaceLoading ? "disabled:opacity-100" : undefined}
      data-testid="new-chat-landing-workspace-chip"
    />
  );

  const workspaceTrailingContent = (
    <>
      {mcpRegistryPicker}
      {onClose && (
        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              className="ml-auto shrink-0 text-muted-foreground"
              aria-label="Close new session composer"
              onClick={onClose}
            >
              <XIcon />
            </Button>
          </TooltipTrigger>
          <TooltipContent>Close</TooltipContent>
        </Tooltip>
      )}
    </>
  );
  const homeProjectClose = (
    <HomeProjectCloseButton disabled={creating || homeProjectSaved} onClick={leaveHomeProject} />
  );
  const workspaceControls = (
    <NewChatWorkspaceControls>
      {/* Keep the tray mounted while the execution target changes. */}
      {sandboxSelected && (
        <ComposerWorkspaceBar
          key="workspace-controls"
          className="px-2 py-0.5 mobile-app:[--composer-context-padding-block:2px] md:h-[37px] md:px-3 md:py-1.5"
          data-testid="new-chat-landing-workspace-controls"
          trailingContent={homeProjectDraft !== null ? homeProjectClose : workspaceTrailingContent}
        >
          {homeProjectDraft !== null && (
            <HomeProjectName
              name={homeProjectDraft.name}
              disabled={creating || homeProjectSaved}
              onRename={homeProject.rename}
            />
          )}
          {/* Sandbox repository chip — the sandbox counterpart of the
        working-directory chip. There is no filesystem to browse
        before the sandbox exists, so the workspace is specified as
        a git repository URL (+ optional branch) the server clones
        at create time. Blank = empty server-created workspace. */}
          <Popover open={sandboxRepoPopoverOpen} onOpenChange={setSandboxRepoPopoverOpen}>
            <PopoverTrigger asChild>
              <button
                type="button"
                aria-label={`Sandbox repositories: ${
                  sandboxRepoSelections.length > 0 ? sandboxRepoLabel : "None selected"
                }`}
                className="relative inline-flex h-6 min-w-10 mobile-touch-target mobile-app:h-auto max-w-[calc(50%-0.25rem)] cursor-pointer items-center gap-1 rounded-md border border-transparent bg-transparent px-1 text-xs leading-4 font-normal text-muted-foreground transition-colors enabled:hover:bg-muted enabled:hover:text-foreground disabled:cursor-default disabled:opacity-50 md:min-w-11"
                disabled={homeProjectSaved}
                data-testid="new-chat-landing-repo-chip"
              >
                <GitBranchIcon className="ui-icon" />
                <span
                  data-workspace-collapse-label=""
                  className={cn(
                    "min-w-0 truncate text-left",
                    COMPOSER_WORKSPACE_COLLAPSED_LABEL_CLASS,
                  )}
                >
                  {sandboxRepoLabel}
                </span>
                <ChevronDownIcon className="size-3.5 shrink-0 opacity-60" />
              </button>
            </PopoverTrigger>
            <PopoverContent
              ref={sandboxRepoPopoverRef}
              align="start"
              side="top"
              className="w-96 mobile-app:max-w-[calc(100vw-1rem)] p-3"
              onOpenAutoFocus={(event) => {
                if (focusSandboxRepositoryIssue()) event.preventDefault();
              }}
              onPointerDownOutside={(event) => {
                if (
                  !sandboxRepoValid &&
                  submitTooltipTriggerRef.current?.contains(event.target as Node)
                ) {
                  event.preventDefault();
                }
              }}
            >
              <div className="flex flex-col gap-2">
                <div className="flex items-center gap-1.5">
                  <span className="text-sm font-medium text-foreground">
                    Repositories (optional)
                  </span>
                  {databricksGitCredentialsTooltipContent && (
                    <Tooltip>
                      <TooltipTrigger asChild>
                        <button
                          type="button"
                          className="inline-flex size-4 items-center justify-center rounded-sm text-muted-foreground transition-colors hover:text-foreground"
                          aria-label="How to set up Databricks git credentials"
                        >
                          <CircleHelpIcon className="size-3.5" />
                        </button>
                      </TooltipTrigger>
                      <TooltipContent className="max-w-64">
                        {databricksGitCredentialsTooltipContent}
                      </TooltipContent>
                    </Tooltip>
                  )}
                </div>
                <SandboxRepositoryPicker
                  selections={sandboxRepoSelections}
                  onChange={setSandboxRepoSelections}
                  maxRepos={maxSandboxRepos}
                  pendingUrl={pendingRepoUrl}
                  onPendingUrlChange={setPendingRepoUrl}
                />
                <p className="text-sm text-muted-foreground">
                  {maxSandboxRepos > 1
                    ? "Cloned into the sandbox at startup. Several repos are cloned side by side and the agent starts in the parent that holds them; pick one and it starts directly inside it. Leave empty for a blank workspace."
                    : "Cloned into the sandbox at startup as the working directory. Leave empty for a blank workspace."}
                </p>
              </div>
            </PopoverContent>
          </Popover>
          {workspaceTrustDisclosure && selectedNativeCodingAgent && (
            <WorkspaceTrustNotice
              disclosure={workspaceTrustDisclosure}
              displayName={selectedNativeCodingAgent.displayName}
              testId="new-chat-landing-workspace-trust"
              folderKey={workspaceTrustFolderKey({
                repoUrls: sandboxRepoSelections.map((repo) => repo.url),
              })}
            />
          )}
          {/* Project mode hides the picker: a project's sandboxes use the provider's default profile. */}
          {homeProjectDraft === null && (
            <SandboxProfilePicker
              provider={effectiveSandboxProvider}
              value={sandboxProfile}
              onChange={(profile) => {
                setSandboxProfile(profile);
                // Saved on pick, like the agent, harness and sandbox provider.
                if (profile) {
                  writeLastSandboxProfile(profile.provider, profile.id);
                  setSandboxProfilePicks((picks) => picks + 1);
                }
              }}
              rememberedProfileId={rememberedSandboxProfileId}
            />
          )}
        </ComposerWorkspaceBar>
      )}
      {!sandboxSelected && homeProjectDraft !== null && (
        <ComposerWorkspaceBar
          key="workspace-controls"
          className="px-2 py-0.5 md:h-[37px] md:px-3 md:py-1.5"
          data-testid="new-chat-landing-workspace-controls"
          trailingContent={homeProjectClose}
        >
          <HomeProjectName
            name={homeProjectDraft.name}
            disabled={creating || homeProjectSaved}
            onRename={homeProject.rename}
          />
          <HomeProjectFolderMenu
            draft={homeProjectDraft}
            currentFolder={workspaceValid ? workspaceTrimmed : null}
            disabled={creating || homeProjectSaved}
            onChoose={homeProject.setFolder}
            onBrowse={() => {
              setWorkspacePickerInitialPath(
                isNavigablePath(workspaceTrimmed) ? workspaceTrimmed : undefined,
              );
              setWorkspacePickerOpen(true);
            }}
          />
        </ComposerWorkspaceBar>
      )}
      {!sandboxSelected && homeProjectDraft === null && (
        <ComposerWorkspaceBar
          key="workspace-controls"
          className="px-2 py-0.5 md:h-[37px] md:px-3 md:py-1.5"
          data-testid="new-chat-landing-workspace-controls"
          trailingContent={workspaceTrailingContent}
        >
          {workspaceLoading && cachedWorkspace === null && (
            <NewChatPickerLoading
              label="Loading working directory"
              testId="new-chat-landing-workspace-loading"
              className="h-6 md:h-6"
            />
          )}
          <Popover open={workspacePopoverOpen} onOpenChange={setWorkspacePopoverOpen}>
            {(!workspaceLoading || cachedWorkspace !== null) && (
              <PopoverTrigger asChild>{workspaceChip}</PopoverTrigger>
            )}
            <PopoverContent
              align="start"
              side={isMobileViewport ? "top" : "bottom"}
              sideOffset={4}
              collisionPadding={isMobileViewport ? 16 : undefined}
              className="w-[31rem] max-w-[calc(100vw-2rem)] gap-1 p-1.5 max-md:w-[calc(100vw-2rem)] max-md:rounded-[16px]"
            >
              {recent.length > 0 && (
                <>
                  <div className="px-2 py-0.5 text-xs font-medium text-muted-foreground">
                    Recents
                  </div>
                  <RecentWorkspaceList
                    hostId={selectedHostId}
                    paths={recent}
                    selectedPath={workspaceTrimmed}
                    onSelect={(path) => {
                      workspaceFromConfigRef.current = false;
                      setWorkspace(path);
                      addRecent(path);
                      setWorkspacePopoverOpen(false);
                    }}
                    onBrowse={(path) => {
                      setWorkspacePopoverOpen(false);
                      setWorkspacePickerInitialPath(isNavigablePath(path) ? path : undefined);
                      setWorkspacePickerOpen(true);
                    }}
                  />
                  <div className="my-1 h-px bg-border" />
                </>
              )}
              <MenuItem
                asChild
                density="compact"
                className="max-md:hover:bg-transparent max-md:focus:bg-transparent max-md:focus-visible:ring-2 max-md:focus-visible:ring-ring/50"
              >
                <button
                  type="button"
                  className="w-full text-left"
                  onClick={() => {
                    setWorkspacePopoverOpen(false);
                    setWorkspacePickerInitialPath(
                      isNavigablePath(workspaceTrimmed) ? workspaceTrimmed : undefined,
                    );
                    setWorkspacePickerOpen(true);
                  }}
                  data-testid="new-chat-landing-workspace-open-folder"
                >
                  <FolderOpenIcon
                    className="size-4 shrink-0 text-muted-foreground"
                    data-testid="new-chat-landing-workspace-open-folder-icon"
                  />
                  Open folder
                </button>
              </MenuItem>
            </PopoverContent>
          </Popover>
          {workspaceTrustDisclosure && selectedNativeCodingAgent && (
            <WorkspaceTrustNotice
              disclosure={workspaceTrustDisclosure}
              displayName={selectedNativeCodingAgent.displayName}
              testId="new-chat-landing-workspace-trust"
              folderKey={workspaceTrustFolderKey({
                hostId: selectedHostId,
                folderPath: workspaceTrimmed,
              })}
            />
          )}
          {/* Worktree selection stays a separate real action from the directory picker. */}
          {(!workspaceLoading || cachedWorkspace !== null) &&
            (noExecutionTargetSelected || workspaceIsGit) && (
              <Popover open={worktreePopoverOpen} onOpenChange={setWorktreePopoverOpen}>
                <PopoverTrigger asChild>
                  <ComposerWorkspaceTrigger
                    kind="worktree"
                    label={
                      noExecutionTargetSelected
                        ? "No host selected"
                        : visibleWorktreeHeader.branchLabel
                    }
                    iconOnly={noExecutionTargetSelected}
                    aria-label={
                      noExecutionTargetSelected
                        ? "No host selected"
                        : visibleWorktreeHeader.branchDescription
                    }
                    tooltip={
                      noExecutionTargetSelected
                        ? "No host selected"
                        : workspaceLoading || worktreeControlAvailable
                          ? visibleWorktreeHeader.branchDescription
                          : "Choose a Git working directory to use worktrees"
                    }
                    menuOpen={worktreePopoverOpen}
                    disabled={
                      noExecutionTargetSelected || workspaceLoading || !worktreeControlAvailable
                    }
                    aria-busy={workspaceLoading || undefined}
                    className={workspaceLoading ? "disabled:opacity-100" : undefined}
                    data-testid="new-chat-landing-branch-chip"
                  />
                </PopoverTrigger>
                <PopoverContent
                  align="start"
                  collisionPadding={16}
                  className="flex max-h-[var(--radix-popover-content-available-height)] w-[min(20rem,calc(100vw-2rem))] flex-col gap-0 overflow-hidden rounded-xl p-2"
                >
                  <div className="flex min-h-0 flex-1 flex-col gap-0">
                    <div
                      className="flex min-h-0 flex-1 flex-col"
                      role="radiogroup"
                      aria-label="Choose a worktree"
                    >
                      <MenuItem
                        asChild
                        active={branchName.trim() === "" && activeWorktree === null}
                        density="compact"
                      >
                        <label
                          className={cn("cursor-pointer", WORKTREE_RADIO_SELECTOR_ROW_CLASS)}
                          data-testid="new-chat-landing-no-worktree-option"
                        >
                          <input
                            type="radio"
                            name="new-chat-existing-worktree"
                            checked={branchName.trim() === "" && activeWorktree === null}
                            onChange={() => {
                              workspaceFromConfigRef.current = false;
                              if (activeWorktree !== null && mainWorktree !== null) {
                                setWorkspace(mainWorktree.path);
                              }
                              setBranchName("");
                              setAutoSeededBranch("");
                              setWorktreePopoverOpen(false);
                            }}
                            className={cn(
                              "size-4 shrink-0 accent-primary",
                              WORKTREE_RADIO_SELECTOR_INPUT_CLASS,
                            )}
                          />
                          <span className="font-normal text-foreground">No worktree</span>
                        </label>
                      </MenuItem>
                      {linkedWorktrees.length > 0 && (
                        <>
                          <div className="my-1 h-px shrink-0 bg-border" />
                          <div
                            className="flex min-h-0 flex-1 flex-col"
                            data-testid="new-chat-landing-worktree-section"
                          >
                            <span
                              className="shrink-0 px-2 py-1 text-xs font-medium leading-4 text-muted-foreground"
                              data-testid="new-chat-landing-worktree-heading"
                            >
                              Worktrees
                            </span>
                            <div
                              className="flex min-h-0 max-h-80 flex-1 flex-col gap-px overflow-y-auto [scrollbar-width:thin] [&::-webkit-scrollbar]:w-2 [&::-webkit-scrollbar-thumb]:rounded-full [&::-webkit-scrollbar-thumb]:bg-border [&::-webkit-scrollbar-track]:bg-transparent"
                              data-testid="new-chat-landing-worktree-dropdown"
                            >
                              <TooltipProvider>
                                {linkedWorktrees.map((worktree) => (
                                  <WorktreeRadioRow
                                    key={worktree.path}
                                    worktree={worktree}
                                    checked={
                                      branchName.trim() === "" &&
                                      activeWorktree?.path === worktree.path
                                    }
                                    name="new-chat-existing-worktree"
                                    onSelect={() => {
                                      workspaceFromConfigRef.current = false;
                                      setWorkspace(worktree.path);
                                      setBranchName("");
                                      setAutoSeededBranch("");
                                      setWorktreePopoverOpen(false);
                                    }}
                                    testId="new-chat-landing-worktree-option"
                                    variant="selector"
                                  />
                                ))}
                              </TooltipProvider>
                            </div>
                          </div>
                        </>
                      )}
                    </div>
                    <div className="my-1 h-px shrink-0 bg-border" />
                    <label
                      htmlFor="landing-branch-name"
                      className="shrink-0 px-2 py-1 text-sm leading-5 text-muted-foreground"
                    >
                      New
                    </label>
                    <div className="relative flex shrink-0 flex-col">
                      <input
                        id="landing-branch-name"
                        type="text"
                        value={branchName}
                        onChange={(e) => setBranchName(e.target.value)}
                        placeholder="feature/my-branch"
                        // Suppress the browser's native autofill dropdown so it
                        // doesn't overlay our worktree combobox. `off` alone is
                        // ignored by some browsers, so also disable spellcheck /
                        // autocorrect and give it an unrecognized name.
                        autoComplete="off"
                        autoCorrect="off"
                        autoCapitalize="off"
                        spellCheck={false}
                        name="omnigent-worktree-branch"
                        // pr-9 leaves room for the generate button overlaid at
                        // the right edge.
                        className="rounded-md border border-input bg-background py-2 pr-9 pl-3 text-sm outline-none transition-colors focus-visible:border-ring"
                        data-testid="new-chat-landing-branch-input"
                      />
                      {/* Fill a unique branch name for a throwaway worktree.
                  onMouseDown so it fires before the input's blur closes
                  the combobox and preventDefault keeps focus on the
                  input. */}
                      <button
                        type="button"
                        onMouseDown={(e) => {
                          e.preventDefault();
                          generateBranchName();
                        }}
                        title="Generate a unique branch name"
                        aria-label="Generate a unique branch name"
                        className="absolute top-0 right-0 flex h-9 w-9 items-center justify-center text-muted-foreground transition-colors hover:text-foreground"
                        data-testid="new-chat-landing-branch-generate"
                      >
                        <ShuffleIcon className="size-4" />
                      </button>
                    </div>
                    {branchName.trim() !== "" && (
                      <input
                        type="text"
                        value={baseBranch}
                        onChange={(e) => setBaseBranch(e.target.value)}
                        placeholder="Base branch (defaults to current)"
                        aria-label="Base branch"
                        className="shrink-0 rounded-md border border-input bg-background px-3 py-2 text-sm outline-none transition-colors focus-visible:border-ring"
                        data-testid="new-chat-landing-base-branch-input"
                      />
                    )}
                  </div>
                </PopoverContent>
              </Popover>
            )}
        </ComposerWorkspaceBar>
      )}
    </NewChatWorkspaceControls>
  );

  // The chord the panel advertises beside Send, in ARIA's spelling.
  const sendKeyShortcuts = submitWithModEnter ? `${ARIA_MOD_KEY}+Enter` : "Enter";
  let composerAppearance: "panel" | "glass" | "default" = "default";
  // Center immediately; only confirmed starter cards opt into the top-aligned layout.
  const centerNewSessionHome = showNewSessionHome && !showFactoryIdeas;
  if (floating) composerAppearance = "panel";
  else if (showNewSessionHome) composerAppearance = "default";
  else if (isMobileViewport) composerAppearance = "glass";
  // The panel's prompt sits under the window's top edge, so suggestions open below it.
  const suggestionPlacement = floating ? "below" : "above";

  // A starter option's text replaces the draft, and with it the tags and link it came with.
  const replaceHomePrompt = (prompt: string) => {
    setMessage(prompt);
    resetTaggedMentionsRef.current();
    linkSpaceRef.current = undefined;
    keptLinkedRef.current = null;
    forgetKeptLinkedPrompt(siblingSourceId, null);
    syncsParkedDraftRef.current = true;
  };
  const chooseHomeIdea = (idea: HomeProjectIdea) => {
    homeProject.enter(idea);
    setHomeProjectFlash(performance.now());
    textareaRef.current?.focus();
    landingSurface?.scrollTo?.({ top: 0, behavior: "auto" });
  };

  const factoryIdeas = showFactoryIdeas && (
    <NewSessionFactory
      chosenTitle={homeProjectDraft?.ideaTitle ?? null}
      // A saved project whose setup failed keeps the composer until its retry succeeds.
      disabled={creating || homeProjectSaved}
      onChooseIdea={(idea) => {
        replaceHomePrompt(idea.prompt);
        cardPromptRef.current = idea.prompt;
        chooseHomeIdea(idea);
      }}
      onChooseCustom={(idea) => {
        // A card's prompt goes; text the person wrote stays, with its tags.
        if (message === cardPromptRef.current) replaceHomePrompt("");
        cardPromptRef.current = null;
        chooseHomeIdea(idea);
      }}
    />
  );

  const poweredByFooter = poweredBy ? (
    <footer className="pointer-events-none absolute inset-x-0 bottom-0 flex justify-center pb-4">
      <div className="pointer-events-auto">
        <PoweredByOmnigent />
      </div>
    </footer>
  ) : null;

  return (
    // The full-page home scrolls as one column; project and floating composers
    // keep their existing placement.
    <div
      ref={setLandingSurface}
      className={cn(
        "relative flex",
        floating
          ? "min-h-0 flex-1 overflow-y-auto"
          : !onProjectHome &&
              (showNewSessionHome
                ? "new-session-home min-h-0 flex-1 items-start justify-center overflow-y-auto"
                : "min-h-0 flex-1 items-stretch justify-center md:items-center md:pb-24"),
      )}
      data-testid="new-chat-landing"
      data-presentation={presentation.kind}
    >
      {/* The composer uses the shared 768px column width, with 16px gutters
          keeping it clear of the viewport edges on phones. */}
      <div
        className={cn(
          "flex min-h-0 w-full flex-col",
          !showNewSessionHome && "md:select-none",
          floating
            ? "flex-1"
            : showNewSessionHome
              ? cn(
                  "new-session-home-content",
                  centerNewSessionHome && "new-session-home-content-centered",
                )
              : !onProjectHome &&
                "max-w-[800px] items-center px-4 pt-8 pb-[max(16px,env(safe-area-inset-bottom))] md:pb-16",
        )}
      >
        {/* The panel has its own header, so it shows no heading. */}
        {floating ? null : onProjectHome ? (
          isMobileViewport && workspaceControls
        ) : showNewSessionHome ? (
          <NewSessionGreeting heading={heading} showGreeting={branding.heading === null} />
        ) : (
          /* On phones the heading yields its height first, so a long draft cannot
            push Send below the keyboard. */
          <div className="mb-6 flex w-full flex-1 flex-col items-center justify-center gap-3.5 max-md:min-h-0 max-md:overflow-hidden md:flex-none">
            {siblingSourceId ? (
              <div aria-hidden="true" className="flex h-16 shrink-0 items-center">
                <span className="flex size-14 items-center justify-center rounded-xl bg-tag-pink">
                  <PlusIcon className="size-6 text-brand-accent" />
                </span>
              </div>
            ) : selectedProject ? (
              // Landing inside a project: swap Otto's eyes for the project's
              // icon — the default pink folder, or a chosen emoji — and name the
              // project. Sized to Otto's h-16 box so the centered composer doesn't
              // shift when toggling between the two landings.
              <ProjectLandingIcon
                projectId={configProjectId}
                projectName={selectedProject}
                config={storedProjectConfig}
                // Wait for the complete config before replacing it with an icon edit.
                configReady={configProjectId !== null && storedProjectConfig !== undefined}
              />
            ) : (
              <BrandLogo variant="eyes" className="h-14 w-auto shrink-0" />
            )}
            {siblingSourceId || isMobileViewport || selectedProject || heading ? (
              <h1 className="min-w-0 break-words text-center text-[28px] md:text-[2.15em] font-normal tracking-[-0.05em] text-foreground line-clamp-2 sm:text-left">
                {siblingSourceId
                  ? "Add nested agent"
                  : isMobileViewport
                    ? "Start a new session in"
                    : selectedProject || heading}
              </h1>
            ) : null}
            {siblingSourceId && (
              <p
                className="max-w-full break-words text-center text-sm text-muted-foreground line-clamp-2"
                data-testid="sibling-composer-context"
              >
                A new conversation alongside{" "}
                <span className="font-medium text-foreground">
                  {siblingSource?.title?.trim() || "Untitled"}
                </span>
              </p>
            )}
            {isMobileViewport && workspaceControls}
          </div>
        )}
        {/* Drop cue, spanning the landing surface. */}
        {isDragActive && landingSurface ? <FileDropOverlay container={landingSurface} /> : null}
        <fieldset
          className={cn(
            "relative flex min-w-0 flex-col gap-0",
            floating ? "min-h-0 w-full flex-1" : COMPOSER_COLUMN_WIDTH,
            showNewSessionHome && "new-session-home-surface",
          )}
          data-home-project={
            homeProjectDraft === null ? undefined : homeProjectFlash !== null ? "flash" : ""
          }
          data-testid="new-chat-landing-composer-surface"
        >
          {!isMobileViewport && workspaceControls}
          <form
            onSubmit={(e) => {
              e.preventDefault();
              void handleCreate();
            }}
            className={cn("relative z-30", floating && "flex min-h-0 flex-1 flex-col")}
          >
            <ChatComposer
              engine={composerEngine}
              dictating={dictation.hasInterim}
              onActiveInputChange={bindTextarea}
              appearance={composerAppearance}
              hasContent={
                files.length > 0 ||
                mentionedItems.length > 0 ||
                mentionedSessions.length > 0 ||
                attachmentError !== null
              }
              keyboard={{ submitWithModEnter, preventsKeyboardSubmit }}
              className={cn(isDragActive && "ring-2 ring-ring ring-inset", highlight.cardClassName)}
              data-testid="new-chat-landing-composer"
              input={{
                ref: bindTextarea,
                value: message,
                ...highlight.input,
                mentionTokens,
                onSelect: (e) => slashCompletion.onSelectionChange(e.currentTarget),
                onChange: (e) => {
                  noteMentionTextChange(e);
                  slashCompletion.onSelectionChange(e.currentTarget);
                  setMessage(e.currentTarget.value);
                  // A rejected attachment is never added, so there's no chip to
                  // remove and nothing else would ever clear this. Left sticky it
                  // reads as a blocker on a composer the user can actually submit.
                  if (attachmentError !== null) clearError();
                  // The refusal names the draft as typed, so any edit makes it stale.
                  if (createError === SHELL_MENTION_REFUSAL) setCreateError(null);
                  // Recompute the active "@"-mention from the caret each keystroke.
                  // Sessions are taggable for every agent; files need ``mentionEnabled``.
                  setMention(
                    detectMentionAt(
                      e.currentTarget.value,
                      e.currentTarget.selectionStart ?? e.currentTarget.value.length,
                      sessionEntries.map((session) => session.title),
                    ),
                  );
                },
                onFocus: () => {
                  setInputFocused(true);
                  // From here the textarea's caret is one the user placed, so
                  // dictation inserts there instead of at the end of the draft.
                  dictation.noteFocus();
                },
                onBlur: () => {
                  // Menu rows preventDefault on mousedown so selecting one keeps focus.
                  setInputFocused(false);
                  dismissMention();
                },
                onKeyDown: (e, { shouldSubmitFromKeyboard, shouldPreferSendOverCompletion }) => {
                  // "@"-mention menu navigation (shared useMentionBrowser) —
                  // mutually exclusive with the slash menu (a token can't be both)
                  // and takes priority over submission.
                  if (!shouldPreferSendOverCompletion && handleMentionKeyDown(e)) return;
                  if (handleTokenBackspace(e)) return;

                  // Slash-completion menu keys (shared useSlashCompletion) —
                  // navigate, complete, or dismiss; takes priority over
                  // submission (same UX as the in-session composer).
                  if (slashCompletion.handleKey(e, { shouldPreferSendOverCompletion })) return;

                  if (shouldSubmitFromKeyboard) {
                    e.preventDefault();
                    // The mention menu is briefly closed while its listing loads;
                    // swallow Enter so the in-progress "@dir/" token isn't sent.
                    if (mentionListingPending) return;
                    void handleCreate();
                  }
                },
                onPaste,
                placeholder: pillSkills.length > 0 ? "" : placeholderText,
                "aria-label": placeholderText,
                rows: 1,
                autoFocus: !isMobileViewport,
                "data-testid": "new-chat-landing-input",
              }}
              slots={{
                inputBackdrop: highlight.backdrop,
                beforeInput: (
                  <>
                    {/* Skill suggestions — floats above the composer box. */}
                    {slashCompletion.open && (
                      <SlashCommandMenu
                        query={slashCompletion.query}
                        activeIndex={slashCompletion.index}
                        placement={suggestionPlacement}
                        onSelect={applySlashSelection}
                        commands={slashCompletion.commands}
                        builtinNames={slashCompletion.builtinNames}
                        labels={slashCompletion.labels}
                        skillsStatus={skillsStatus}
                        skillsWarnings={skillsWarnings}
                        skillsUnavailableMessage={skillsUnavailableMessage}
                        onRetrySkills={() => void refreshSkills()}
                      />
                    )}
                    {/* "@"-file-mention browser — native terminal agents with a workspace */}
                    {(mentionOpen || mentionListingPending) && (
                      <FileMentionMenu
                        currentDir={mentionDir}
                        query={mention?.query ?? ""}
                        fileQuery={mentionFilter}
                        activeIndex={mentionIndex}
                        placement={suggestionPlacement}
                        entries={mentionEntries}
                        loading={mentionListingPending}
                        onOpenDir={openMentionDir}
                        onAttach={attachMention}
                        sessionMenu={sessionMenu}
                        onAttachSession={attachSession}
                      />
                    )}
                  </>
                ),
                inputHint: (
                  <>
                    {highlight.hint}
                    {/* Gated on an empty draft so it reads as the placeholder.
                  pointer-events-none lets clicks fall through to focus the
                  textarea; the pills themselves opt back in. */}
                    {pillSkills.length > 0 && message.length === 0 && (
                      <div className="pointer-events-none absolute inset-x-3 top-3 flex flex-wrap items-center gap-2 max-md:inset-x-4 max-md:top-4">
                        <span className="composer-input-text text-ui text-muted-foreground">
                          {isMobileViewport ? placeholderText : "Describe a task, or try a skill"}
                        </span>
                        <SkillPills skills={pillSkills} onPick={applySkillPill} />
                      </div>
                    )}
                  </>
                ),
                attachments: (
                  <>
                    {/* Pending attachments — image thumbnails (click to view) + file rows. */}
                    <ComposerAttachments files={files} onRemove={removeFile} />
                    {/* Rejected-attachment feedback: unsupported type or too large */}
                    {attachmentError !== null && (
                      <ComposerFeedbackRow
                        tone="error"
                        data-testid="new-chat-landing-attachment-error"
                      >
                        {attachmentError}
                      </ComposerFeedbackRow>
                    )}
                    {/* No own bg — the pill paints the surface. An explicit bg-card
                here would also catch the .dark .bg-card glass rule (border +
                shadow) and visually split the pill in half. */}
                  </>
                ),
              }}
              actions={{
                leading: (
                  <>
                    <div className="relative flex shrink-0 items-center">
                      {/* A project's Lead gets the prompt text only, so nothing attaches. */}
                      {homeProjectDraft === null && (
                        <ComposerAddMenu
                          testIdPrefix="new-chat-landing"
                          disabled={creating}
                          onAttach={() => {
                            // The panel stays up while the native picker is open.
                            floating?.onFilePicker("open");
                            fileInputRef.current?.click();
                          }}
                          onPlan={
                            directModeOptions.some((mode) => mode.value === "plan")
                              ? () => selectDirectMode("plan")
                              : toggleCodexPlanMode
                          }
                          planActive={
                            (supportsPermissionMode && permissionMode === "plan") ||
                            (supportsCursorMode && cursorExecMode === "plan") ||
                            (codexPlanModeSelectable && codexPlanMode)
                          }
                          planLabel={codexPlanModeSelectable ? codexPlanToggleLabel : undefined}
                          planUnavailableReason={
                            selectedNativeHarness === "codex-native"
                              ? !codexPlanLaunchEnabled
                                ? "This server does not support starting Codex in Plan mode"
                                : effectiveAgentId === PENDING_AGENT_ID
                                  ? "Turn Plan mode on after this custom agent's session starts"
                                  : undefined
                              : undefined
                          }
                          projects={projectList ?? []}
                          onProjectSelect={(name) => {
                            if (projectHomeName !== undefined) {
                              navigate(projectHomePath(name));
                            } else {
                              const params = new URLSearchParams(searchParams);
                              params.set("project", name);
                              navigate(`/?${params.toString()}`);
                            }
                            requestAnimationFrame(() => textareaRef.current?.focus());
                          }}
                          onWorkflow={canStartWorkflow ? openWorkflowDialog : undefined}
                          savedWorkflows={savedWorkflows.workflows}
                          workflowPagination={savedWorkflows.pagination}
                          onRunSavedWorkflow={
                            canStartWorkflow
                              ? (workflow) => openWorkflowDialog(undefined, workflow)
                              : undefined
                          }
                          onOpen={savedWorkflows.refresh}
                        />
                      )}
                      {canStartWorkflow && (
                        <WorkflowDialog
                          open={workflowDialogOpen}
                          onOpenChange={setWorkflowDialogOpen}
                          // The draft becomes the description, since the workflow replaces it.
                          initialDescription={workflowDialogDescription ?? message}
                          savedWorkflow={savedWorkflowToRun}
                          onRunWorkflow={({ description, reviewPlanFirst, savedWorkflow }) => {
                            const text = savedWorkflow
                              ? savedWorkflowMessage(
                                  skillPrefix,
                                  savedWorkflow,
                                  description,
                                  reviewPlanFirst,
                                )
                              : workflowMessage(skillPrefix, description, reviewPlanFirst);
                            setMessage(text);
                            setWorkflowToSend(text);
                          }}
                        />
                      )}
                      <ComposerFileInput
                        ref={fileInputRef}
                        multiple
                        accept={fileAccept}
                        data-testid="new-chat-landing-file-input"
                        onChange={(e) => {
                          floating?.onFilePicker("closed");
                          if (e.target.files) {
                            addFiles(Array.from(e.target.files));
                            // Reset so the same file can be re-selected.
                            e.target.value = "";
                          }
                        }}
                      />
                    </div>
                    {/* Host chip */}
                    <MobileHeaderControlPortal sessionId={null} popoverSlot="host">
                      <DropdownMenu
                        onOpenChange={(open) => {
                          setHostMenuOpen(open);
                          if (!open) setOfflineHostLimit(0);
                          // Run a requested "connect this machine" only once the menu
                          // has closed.
                          if (!open && pendingConnectRef.current) {
                            pendingConnectRef.current = false;
                            void connectThisMachine();
                          }
                          if (!open && pendingArcaConnectRef.current) {
                            pendingArcaConnectRef.current = false;
                            void connectArca();
                          }
                        }}
                      >
                        <ComposerMenuTooltip
                          menuOpen={hostMenuOpen}
                          content={<ComposerConfigTooltipRows rows={hostTooltipRows} />}
                          variant="session-info"
                          testId="new-chat-landing-host-tooltip"
                          className="shrink-0"
                          // Two short rows: size to the text, wrapping at the pill's width.
                          contentClassName="w-max max-w-64"
                        >
                          <DropdownMenuTrigger asChild disabled={homeProjectSaved}>
                            <ComposerHostTrigger
                              appearance={isMobileViewport ? "header" : "composer"}
                              label={hostChipLabel}
                              status={
                                sandboxSelected ? undefined : (selectedHost?.status ?? "offline")
                              }
                              cloud={isCloudHost}
                              className={cn(
                                connectingThisMachine &&
                                  "w-auto gap-1 pr-2 after:animate-pulse after:text-xs after:font-normal after:content-['Connecting…']",
                              )}
                              testIdPrefix="new-chat-landing"
                              data-testid="new-chat-landing-host-chip"
                            />
                          </DropdownMenuTrigger>
                        </ComposerMenuTooltip>
                        <DropdownMenuContent
                          // On mobile the chip sits at the header's trailing edge, so the menu
                          // opens inward from it instead of running to the screen edge, where
                          // a corner status cluster can cover it (as HostBadge's header menu).
                          align={isMobileViewport ? "end" : "start"}
                          sideOffset={6}
                          className="composer-host-menu min-w-[220px] max-w-[min(360px,calc(100vw-24px))]"
                          data-testid="new-chat-landing-host-menu"
                        >
                          {hasCloudOptions && (
                            <div className="px-2 py-1 text-xs leading-[18px] text-muted-foreground/75">
                              Cloud
                            </div>
                          )}
                          {/* Server-provisioned sandbox — only advertised when
                    /v1/info reports managed_sandboxes_enabled. Pinned
                    first, above the connected-host list. */}
                          {(managedSandboxesEnabled || showDisabledSandboxWithDocs) &&
                            (managedSandboxesEnabled ? (
                              sandboxProviderRows.map((provider, index) => (
                                <DropdownMenuItem
                                  key={provider ?? "default"}
                                  onSelect={() => selectSandbox(provider)}
                                  // First row keeps the original testid; later
                                  // rows get a scoped one.
                                  data-testid={
                                    index === 0
                                      ? "new-chat-landing-sandbox-option"
                                      : `new-chat-landing-sandbox-option-${provider}`
                                  }
                                  data-active={
                                    sandboxSelected && sandboxProvider === provider
                                      ? "true"
                                      : undefined
                                  }
                                  className="mobile-touch-target text-sm data-[active=true]:bg-muted dark:data-[active=true]:bg-muted/50"
                                >
                                  <span className="flex items-center gap-1">
                                    <span className="flex size-4 shrink-0 items-center justify-center">
                                      <MonitorCloudIcon className="size-3.5 text-muted-foreground" />
                                    </span>
                                    <span className="text-sm">{sandboxOptionLabel(provider)}</span>
                                  </span>
                                </DropdownMenuItem>
                              ))
                            ) : (
                              <DropdownMenuItem
                                aria-disabled="true"
                                onSelect={(e) => e.preventDefault()}
                                className="mobile-touch-target flex items-center justify-between px-2 py-1.5 text-sm text-muted-foreground opacity-60"
                                data-testid="new-chat-landing-sandbox-option-disabled"
                              >
                                <span className="flex items-center gap-1">
                                  <span className="flex size-4 shrink-0 items-center justify-center">
                                    <MonitorCloudIcon className="size-3.5 text-muted-foreground" />
                                  </span>
                                  <span className="text-sm">New Sandbox</span>
                                </span>
                                <Tooltip>
                                  <TooltipTrigger asChild>
                                    <button
                                      type="button"
                                      className="inline-flex size-4 items-center justify-center rounded-sm text-muted-foreground/80 hover:text-foreground"
                                      aria-label="Why New Sandbox is unavailable"
                                      onClick={(e) => e.stopPropagation()}
                                      onKeyDown={(e) => {
                                        if (e.key === "Enter" || e.key === " ") e.stopPropagation();
                                      }}
                                    >
                                      <CircleHelpIcon className="size-3.5" />
                                    </button>
                                  </TooltipTrigger>
                                  <TooltipContent className="max-w-64">
                                    {newSandboxTooltipContent}
                                  </TooltipContent>
                                </Tooltip>
                              </DropdownMenuItem>
                            ))}
                          {cloudHosts.map(renderHostMenuItem)}
                          {showArcaOption && (
                            <DropdownMenuItem
                              className="mobile-touch-target"
                              onSelect={() => {
                                pendingArcaConnectRef.current = true;
                              }}
                              disabled={connectingArca}
                              data-testid="new-chat-landing-run-on-arca"
                            >
                              <span className="flex size-4 shrink-0 items-center justify-center">
                                <MonitorCloudIcon className="size-3.5 text-muted-foreground" />
                              </span>
                              <span>{connectingArca ? "Connecting to Arca…" : "Run on Arca"}</span>
                            </DropdownMenuItem>
                          )}
                          {hasCloudOptions && <DropdownMenuSeparator />}
                          <div className="px-2 py-1 text-xs leading-[18px] text-muted-foreground/75">
                            My machines
                          </div>
                          {localHosts.length === 0 &&
                            !showConnectThisMachine &&
                            myMachinesEmptyText && (
                              <div className="px-2 py-1.5 text-sm text-muted-foreground">
                                {myMachinesEmptyText}
                              </div>
                            )}
                          {localHosts.map(renderHostMenuItem)}
                          {/* Desktop shell, no active host and machine not listed:
                    show the disconnected local-machine state inline. */}
                          {showConnectThisMachine && (
                            <DropdownMenuItem
                              onSelect={() => {
                                pendingConnectRef.current = true;
                              }}
                              disabled={connectingThisMachine}
                              data-testid="new-chat-landing-run-on-this-machine"
                              className="mobile-touch-target group gap-1 text-sm"
                            >
                              <span className="flex size-4 shrink-0 items-center justify-center">
                                <span
                                  aria-hidden
                                  className="size-2 rounded-full border-[1.5px] border-muted-foreground"
                                />
                              </span>
                              <span className="min-w-0 flex-1 truncate text-sm">
                                {localMachineLabel(navigator.userAgent)}
                              </span>
                              <span
                                className="inline-flex h-6 shrink-0 items-center rounded-md px-2 text-xs font-medium text-muted-foreground group-hover:text-foreground"
                                data-testid="new-chat-landing-use-this-machine"
                              >
                                {connectingThisMachine ? <ConnectingText /> : "Use this machine"}
                              </span>
                            </DropdownMenuItem>
                          )}
                          {otherOfflineHosts.length > 0 && (
                            <>
                              <DropdownMenuSeparator />
                              <DropdownMenuItem
                                aria-expanded={offlineHostLimit > 0}
                                onSelect={(event) => {
                                  event.preventDefault();
                                  setOfflineHostLimit((limit) => (limit > 0 ? 0 : 5));
                                }}
                                className="mobile-touch-target text-muted-foreground"
                              >
                                {offlineHostLimit > 0 ? (
                                  <ChevronDownIcon className="size-4" />
                                ) : (
                                  <ChevronRightIcon className="size-4" />
                                )}
                                Offline hosts ({otherOfflineHosts.length})
                              </DropdownMenuItem>
                              {offlineHostLimit > 0 && (
                                <>
                                  <div
                                    role="group"
                                    aria-label="Offline hosts"
                                    className="max-h-48 overflow-y-auto"
                                  >
                                    {otherOfflineHosts
                                      .slice(0, offlineHostLimit)
                                      .map(renderHostMenuItem)}
                                  </div>
                                  {offlineHostLimit < otherOfflineHosts.length && (
                                    <DropdownMenuItem
                                      onSelect={(event) => {
                                        event.preventDefault();
                                        setOfflineHostLimit((limit) => limit + 5);
                                      }}
                                      className="mobile-touch-target text-muted-foreground"
                                    >
                                      Show more ({otherOfflineHosts.length - offlineHostLimit}{" "}
                                      remaining)
                                    </DropdownMenuItem>
                                  )}
                                </>
                              )}
                            </>
                          )}
                          {hidesOfflineHosts && (
                            <>
                              <DropdownMenuSeparator />
                              <div
                                className="px-2 py-1 text-xs leading-[18px] text-muted-foreground/75"
                                data-testid="new-chat-landing-offline-hosts-hint"
                              >
                                Offline hosts: open the main window to use them
                              </div>
                            </>
                          )}
                          {siblingMayUseOtherHosts && (
                            <>
                              <DropdownMenuSeparator />
                              {/* Persistent escape hatch: open the connect-a-host
                    instructions. Present even with zero hosts so a fresh user
                    is never stuck. */}
                              <DropdownMenuItem
                                onSelect={() => setConnectOpen(true)}
                                data-testid="new-chat-landing-connect-host"
                                className="mobile-touch-target composer-host-connect text-muted-foreground"
                              >
                                <PlusIcon className="size-4" />
                                Connect new host
                              </DropdownMenuItem>
                            </>
                          )}
                        </DropdownMenuContent>
                      </DropdownMenu>
                    </MobileHeaderControlPortal>

                    <SessionControlPortal sessionId={null} slot="permission">
                      {noExecutionTargetSelected ? (
                        <ComposerPermissionPicker
                          label="Permission mode"
                          value="No host selected"
                          harness={permissionHarness}
                          disabled
                          iconOnly
                          options={directModeOptions}
                          onSelect={selectDirectMode}
                          testIdPrefix="new-chat-landing"
                        />
                      ) : pickerLoading && !interactiveWhileLoading && cachedPermission === null ? (
                        <NewChatPickerLoading
                          label="Loading permissions"
                          testId="new-chat-landing-permission-loading"
                        />
                      ) : visiblePermissionRow ? (
                        <ComposerPermissionPicker
                          label={visiblePermissionRow.label}
                          value={visiblePermissionRow.value}
                          harness={smartRoutingHarnessSelected ? null : permissionHarness}
                          selectedValue={selectedDirectMode}
                          loading={pickerLoading}
                          interactiveWhileLoading={interactiveWhileLoading}
                          disabled={homeProjectSaved}
                          options={permissionOptions}
                          onSelect={selectPermissionOption}
                          testIdPrefix="new-chat-landing"
                        />
                      ) : null}
                    </SessionControlPortal>
                    {codexPlanModeSelectable && codexPlanMode && (
                      <span
                        data-testid="new-chat-landing-plan-mode"
                        className="inline-flex shrink-0 items-center gap-1 px-1 text-sm font-medium text-foreground"
                      >
                        <FileTextIcon className="ui-icon" />
                        <span>Plan mode</span>
                      </span>
                    )}

                    {/* The session's project membership (from a `?project=` landing)
                is shown in the hero heading instead of a tray chip; filing on
                create still uses `selectedProject`. */}
                  </>
                ),
                trailing: (
                  <>
                    {/* Create session, in the full screen space's menu: starts this session
                    as the Start button does, while the space stays full screen. */}
                    <SessionControlPortal sessionId={null} slot="create" inPlace={false}>
                      <div className="flex flex-col gap-2">
                        {createError && (
                          <p role="alert" className="text-xs text-destructive">
                            {createError}
                          </p>
                        )}
                        {spaceCreateDraftShown && (
                          <div
                            data-testid="space-create-session-draft"
                            data-space-draft-review
                            className="max-w-[min(36rem,calc(100vw-2rem))] rounded-md border bg-muted/50 p-2 text-sm"
                          >
                            <p className="mb-1 text-xs text-muted-foreground">
                              Create session sends this to your agent.
                            </p>
                            <p className="max-h-48 overflow-y-auto break-words whitespace-pre-wrap">
                              {message}
                            </p>
                          </div>
                        )}
                        {submitDisabledReason !== null && !creating && (
                          <p className="text-xs text-muted-foreground">{submitDisabledReason}</p>
                        )}
                        {submitDisabledReason === null &&
                          spaceCreateHarnessBlocker !== null &&
                          !creating && (
                            <p
                              className="text-xs text-muted-foreground"
                              data-testid="space-create-session-harness"
                            >
                              {spaceCreateHarnessBlocker} Pick another harness to start here.
                            </p>
                          )}
                        <Button
                          type="button"
                          size="sm"
                          className="w-full"
                          disabled={
                            creating ||
                            submitDisabledReason !== null ||
                            spaceCreateHarnessBlocker !== null
                          }
                          loading={creating}
                          data-testid="space-create-session"
                          onClick={() => void handleCreate()}
                        >
                          <PlusIcon className="size-4" aria-hidden />
                          Create session
                        </Button>
                      </div>
                    </SessionControlPortal>
                    {/* The harness New session will start, on the full screen space's Open
                    session button. */}
                    {selectedAgent && (
                      <SessionControlPortal sessionId={null} slot="icon" inPlace={false}>
                        {smartRoutingHarnessSelected ? (
                          <WandSparklesIcon aria-hidden="true" />
                        ) : (
                          <ComposerAgentIcon agent={selectedAgent} />
                        )}
                      </SessionControlPortal>
                    )}
                    <MobileHeaderControlPortal sessionId={null} popoverSlot="harness">
                      <div className="flex min-w-0 items-center rounded-lg">
                        {/* One trigger combines the harness glyph with model / effort;
                    the selected entry's submenu owns run configuration. */}
                        <AgentHarnessPicker
                          appearance={isMobileViewport ? "header" : "composer"}
                          disabled={homeProjectSaved}
                          openNonce={modelPickerOpenNonce}
                          shortcutKeys={MODEL_PICKER_KEYS}
                          cyclePreview={
                            preview === "models"
                              ? modelSection
                              : preview === "efforts"
                                ? (effortSection ?? fusionSections?.[1])
                                : undefined
                          }
                          onDismissCyclePreview={dismissPreview}
                          agentEntries={agentEntries}
                          harnessEntries={harnessEntries}
                          blockedReasons={sandboxSelected ? sandboxBlockedReasons : undefined}
                          onPrefetchEntries={prefetchSandboxPreviews}
                          effectiveAgentId={effectiveAgentId}
                          agentLabel={agentLabel}
                          hasAgents={agentList.length > 0}
                          curatedEntries={
                            curation.restrictToAgentNames.size > 0 ? agentList : undefined
                          }
                          entriesFailed={agentsError}
                          loading={pickerLoading}
                          interactiveWhileLoading={pickerInteractiveWhileLoading}
                          disabledLabel={noExecutionTargetSelected ? "No host selected" : undefined}
                          cacheKey={pickerCacheKey}
                          host={harnessWarningHost}
                          onSelectAgent={handleSelectAgent}
                          pendingAgent={pendingAgentAllowedOnTarget ? pendingAgent : null}
                          pendingAgentId={PENDING_AGENT_ID}
                          onSelectPending={handleSelectPending}
                          onCreateCustomAgent={() => setCreateAgentOpen(true)}
                          sandboxSelected={sandboxSelected}
                          triggerTooltip={
                            smartRoutingHarnessSelected ? AUTO_HARNESS_DESCRIPTION : undefined
                          }
                          triggerTooltipRows={
                            !smartRoutingHarnessSelected && harnessTriggerDetails.length > 0
                              ? harnessTriggerTooltipRows
                              : undefined
                          }
                          triggerDetails={harnessTriggerDetails}
                          modelCatalogAvailability={modelCatalogAvailability}
                          triggerIcon={
                            selectedAgent ? (
                              <span
                                className={cn(
                                  "flex shrink-0 items-center justify-center",
                                  isMobileViewport ? "size-5" : "size-4",
                                )}
                                data-testid="new-chat-landing-agent-icon"
                              >
                                {smartRoutingHarnessSelected ? (
                                  <WandSparklesIcon
                                    className={isMobileViewport ? "size-5" : "size-4"}
                                    aria-hidden="true"
                                  />
                                ) : (
                                  <ComposerAgentIcon
                                    agent={selectedAgent}
                                    className={isMobileViewport ? "size-5" : undefined}
                                  />
                                )}
                              </span>
                            ) : null
                          }
                          selectedConfigContent={selectedConfigContent}
                          isEntryConfigurable={isEntryConfigurable}
                          entrySummaries={pickerEntrySummaries}
                          autoHarnessAvailable={smartRoutingHarnessAvailable}
                          autoHarnessActive={smartRoutingHarnessSelected}
                          onSelectAutoHarness={handleSelectSmartRoutingHarness}
                          contentClassName={COMPOSER_HARNESS_MENU_SIZE}
                          triggerClassName="text-ui leading-5"
                        />
                      </div>
                    </MobileHeaderControlPortal>
                    <ComposerMicButton
                      className="size-8 md:size-7"
                      enableHotkey
                      disabled={creating}
                      onVoiceStart={handleVoiceStart}
                      onVoiceDiscard={handleVoiceDiscard}
                      inputRef={textareaRef}
                      onTranscript={dictation.appendFinal}
                      onInterim={dictation.replaceInterim}
                    />
                    {/* Plain ↵ adds a line in the panel, so its send chord stays in view. */}
                    {floating && (
                      <span className="px-1" data-testid="new-chat-landing-send-shortcut">
                        <CompactShortcutKeys keys={composerSendShortcutKeys(submitWithModEnter)} />
                      </span>
                    )}
                    <TooltipProvider>
                      <Tooltip
                        open={submitTooltipState !== "closed"}
                        onOpenChange={(open) =>
                          setSubmitTooltipState((current) =>
                            current === "pinned" ? current : open ? "open" : "closed",
                          )
                        }
                      >
                        <TooltipTrigger asChild>
                          <span
                            ref={submitTooltipTriggerRef}
                            role={submitDisabledReason !== null ? "group" : undefined}
                            tabIndex={submitDisabledReason !== null ? 0 : -1}
                            aria-label={submitDisabledReason !== null ? sendLabel : undefined}
                            aria-disabled={submitDisabledReason !== null ? true : undefined}
                            onPointerDown={(event) => {
                              if (submitDisabledReason === null) return;
                              event.preventDefault();
                              handleBlockedSubmit();
                            }}
                            onKeyDown={(event) => {
                              if (
                                submitDisabledReason !== null &&
                                (event.key === "Enter" || event.key === " ")
                              ) {
                                event.preventDefault();
                                handleBlockedSubmit();
                              }
                            }}
                            onBlur={() => setSubmitTooltipState("closed")}
                            className={cn(
                              "inline-flex shrink-0 rounded-lg outline-none focus-visible:ring-2 focus-visible:ring-ring",
                              !canSubmit && "cursor-not-allowed",
                            )}
                          >
                            {homeProjectDraft !== null ? (
                              <HomeProjectSendButton
                                disabled={!canSubmit}
                                phase={homeProject.phase}
                                data-testid="new-chat-landing-submit"
                              />
                            ) : (
                              <ComposerSendButton
                                disabled={!canSubmit}
                                label={creating ? "Starting session" : "Start session"}
                                busy={creating}
                                aria-keyshortcuts={floating ? sendKeyShortcuts : undefined}
                                data-testid="new-chat-landing-submit"
                              />
                            )}
                          </span>
                        </TooltipTrigger>
                        {submitDisabledReason != null ? (
                          <TooltipContent
                            className="border border-border bg-popover text-popover-foreground shadow-menu ring-1 ring-foreground/10"
                            data-testid="new-chat-landing-submit-error-tooltip"
                            onPointerDownOutside={(event) => {
                              if (submitTooltipTriggerRef.current?.contains(event.target as Node)) {
                                event.preventDefault();
                              } else {
                                setSubmitTooltipState("closed");
                              }
                            }}
                            onEscapeKeyDown={() => setSubmitTooltipState("closed")}
                          >
                            {submitDisabledReason}
                          </TooltipContent>
                        ) : !creating && !preventsKeyboardSubmit ? (
                          <KeyboardShortcutTooltipContent
                            label={sendLabel}
                            keys={composerSendShortcutKeys(submitWithModEnter)}
                          />
                        ) : null}
                      </Tooltip>
                    </TooltipProvider>
                  </>
                ),
                testId: "new-chat-landing-actions",
                leadingTestId: "new-chat-landing-left-controls",
                trailingTestId: "new-chat-landing-right-controls",
              }}
            />
          </form>
          <WorkspacePickerDialog
            open={workspacePickerOpen}
            onOpenChange={setWorkspacePickerOpen}
            hostId={selectedHostId}
            initialPath={workspacePickerInitialPath}
            description={
              homeProjectDraft !== null
                ? "Choose a folder for the project."
                : "Choose a folder for the new session."
            }
            onConfirm={(path) => {
              workspaceFromConfigRef.current = false;
              setWorkspace(path);
              addRecent(path);
              homeProject.setFolder("current");
            }}
            occupancyForPath={
              !shouldCreateWorktree
                ? (absolutePath) =>
                    occupancyByDir.get(normalizeWorkspacePath(absolutePath) ?? "") ?? 0
                : undefined
            }
          />
        </fieldset>
        <div className="new-session-home-followup">
          <div
            className="mt-1 flex w-full flex-col gap-1 max-md:empty:hidden"
            data-testid="new-chat-landing-notices"
          >
            {homeProjectDraft !== null && (
              <HomeProjectNote
                name={homeProjectDraft.name}
                // The host picker's label, unless it shows no host or a connection in progress.
                hostLabel={
                  hostLabel === (sandboxSelected ? selectedSandboxLabel : selectedHostDisplayName)
                    ? hostLabel
                    : null
                }
                modeReset={homeProject.modeReset}
                modeLabel={
                  directModeOptions.find((option) => option.value === selectedDirectMode)?.label ??
                  "the default mode"
                }
                error={homeProject.error}
                leadIssue={projectProfileIssue ?? projectLeadIssue}
                defaultProfile={projectSandboxProfiles.required}
                retryDisabled={creating}
                onRetry={() => void handleCreate()}
              />
            )}
            {supportsAgySkipPermissions &&
              !autoRoutingSelected &&
              agySkipMode === AGY_NATIVE_SKIP_VALUE && (
                <div
                  role="alert"
                  data-testid="new-chat-landing-agy-skip-banner"
                  className="flex items-start gap-1.5 rounded-md border border-destructive bg-destructive/10 px-2 py-1.5 text-xs font-medium leading-relaxed text-destructive"
                >
                  <TriangleAlertIcon className="mt-0.5 size-3.5 shrink-0" />
                  <span>
                    Danger: this session runs Antigravity with all tool permission prompts disabled.
                    It can edit any file and run any command without asking.
                  </span>
                </div>
              )}
            {/* Warn (don't block) when the selected agent's harness isn't
              configured on the selected host — the host re-checks at
              launch, so submitting surfaces a specific error if it
              really can't run. Normal-flow directly under the composer
              (like the createError line below) so it reads as part of it. */}
            {selectedAgentUnconfigured && (
              <HarnessSetupNotice
                agentName={selectedAgent?.display_name}
                hostName={harnessWarningHost?.name}
                harness={selectedAgent?.harness ?? null}
                reason={harnessUnavailableReasonOnHost(selectedAgent?.harness, harnessWarningHost)}
                featureEnabled={harnessInstallEnabled}
                onSetup={() =>
                  setSetupTarget({
                    agentName: selectedAgent?.display_name,
                    nativeAgent: nativeCodingAgentForAvailableAgent(selectedAgent),
                    harness: selectedAgent?.harness ?? null,
                    host: harnessWarningHost,
                  })
                }
              />
            )}

            {/* Same slot, same styling as the readiness notice above: the host
              switch took Smart Routing away, so say so instead of quietly
              leaving a different agent selected. Suppressed while the
              readiness notice is up — one slot, and "set up this harness" is
              the more actionable of the two. */}
            {smartRoutingDropped && !selectedAgentUnconfigured && (
              <p
                className="flex items-center gap-2 pl-2 text-xs text-amber-600 dark:text-amber-500"
                data-testid="new-chat-landing-smart-routing-dropped"
              >
                <TriangleAlertIcon className="size-3.5 shrink-0" />
                <span>
                  {smartRoutingDroppedMessage(smartRoutingDropped, {
                    hostName: harnessWarningHost?.name,
                    fallbackAgentName: selectedAgent?.display_name,
                  })}
                </span>
              </p>
            )}

            {automaticHarnessFallback?.candidate && automaticHarnessFallback.rejectedPreference && (
              <p
                className="flex items-center gap-2 pl-2 text-xs text-amber-600 dark:text-amber-500"
                data-testid="new-chat-landing-harness-fallback"
              >
                <TriangleAlertIcon className="size-3.5 shrink-0" />
                <span>
                  {automaticHarnessFallback.rejectedPreference.readiness.explanation?.label ??
                    "Preferred harness unavailable"}
                  . Using {automaticHarnessFallback.candidate.value.display_name} instead. You can
                  choose another harness from the picker.
                </span>
              </p>
            )}

            {sandboxProfileHarnessError && (
              <p
                className="text-sm text-destructive"
                role="alert"
                data-testid="sandbox-profile-harness-error"
              >
                {sandboxProfileHarnessError}
              </p>
            )}
            {sandboxCatalogError && (
              <p
                className="flex flex-wrap items-center gap-x-1.5 text-sm text-destructive"
                role="alert"
              >
                <span>{sandboxCatalogError}</span>
                {sandboxCatalogError.includes("Connect Databricks") && (
                  <button
                    type="button"
                    className="underline underline-offset-2 hover:no-underline"
                    onClick={() => openAppPage("/settings/integrations")}
                    data-testid="sandbox-catalog-error-integrations-link"
                  >
                    Go to Integrations
                  </button>
                )}
              </p>
            )}
            {launchProfileError && launchProfileError !== projectProfileIssue && (
              <p className="text-sm text-muted-foreground" role="status">
                {launchProfileError}
              </p>
            )}
            {pickerSelectionError && (
              <p className="mt-3 text-sm text-destructive" role="alert">
                {pickerSelectionError}
              </p>
            )}
            {createError && (
              <p className="text-sm text-destructive" data-testid="new-chat-landing-error">
                {createError}
              </p>
            )}

            {connectError && (
              <p
                className="flex flex-wrap items-center gap-x-1.5 text-sm text-destructive select-text"
                data-testid="new-chat-landing-connect-error"
              >
                <span>{renderTextWithInlineCode(connectError)}</span>
                <button
                  type="button"
                  className="underline underline-offset-2 hover:no-underline disabled:opacity-60"
                  onClick={() => void connectThisMachine()}
                  disabled={connectingThisMachine}
                  data-testid="new-chat-landing-connect-error-retry"
                >
                  Try again
                </button>
              </p>
            )}
          </div>
          {arcaError && (
            <p
              className="new-session-home-connection-notice flex w-full flex-wrap items-center gap-x-1.5 text-sm text-destructive"
              data-testid="new-chat-landing-arca-error"
            >
              <span>{arcaError}</span>
              <button
                type="button"
                className="underline underline-offset-2 hover:no-underline disabled:opacity-60"
                onClick={() => void connectArca()}
                disabled={connectingArca}
                data-testid="new-chat-landing-arca-error-retry"
              >
                Try again
              </button>
            </p>
          )}
          {hasNoSessions && !floating && !importPromptDismissed ? (
            <div className="mt-5 flex items-center justify-center gap-2">
              <Button
                variant="outline"
                className="mobile-touch-target mobile-app:h-auto"
                onClick={() => navigate("/settings/import")}
                data-testid="landing-import-sessions"
              >
                Import your recent sessions
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                className="mobile-touch-target text-muted-foreground"
                aria-label="Dismiss import suggestion"
                onClick={() => {
                  setImportPromptDismissed(true);
                  try {
                    localStorage.setItem(LANDING_IMPORT_DISMISSED_STORAGE_KEY, "true");
                  } catch {
                    // Dismissal still works when browser storage is unavailable.
                  }
                }}
              >
                <XIcon className="size-4" aria-hidden="true" />
              </Button>
            </div>
          ) : null}
          {showNewSessionHome && factoryIdeas}
        </div>
        {centerNewSessionHome && poweredByFooter}
      </div>

      {!centerNewSessionHome && poweredByFooter}

      {/* Connect-host instructions, reachable from the host dropdown even when
          no hosts are online — the zero-host escape hatch. */}
      <ConnectHostDialog
        open={connectOpen}
        onOpenChange={setConnectOpen}
        serverUrl={serverUrl}
        onSshConnected={(hostId) => {
          setConnectOpen(false);
          selectHost(hostId);
        }}
      />

      {fixTarget ? (
        <HarnessFixDialog
          open
          onOpenChange={(open) => !open && setSetupTarget(null)}
          mode={fixTarget.mode}
          host={fixTarget.host}
          harness={fixTarget.harness}
          harnessLabel={fixTarget.label}
          onFixed={(result) => applyHarnessFixResult(queryClient, fixTarget.host.host_id, result)}
        />
      ) : (
        <HarnessSetupDialog
          open={setupTarget !== null}
          onOpenChange={(open) => {
            if (!open) setSetupTarget(null);
          }}
          agentName={setupTarget?.agentName}
          harness={setupTarget?.harness ?? null}
          host={setupTarget?.host}
        />
      )}

      {/* Create custom agent dialog — opened from the agent picker dropdown. */}
      <CreateAgentDialog
        open={createAgentOpen}
        onOpenChange={setCreateAgentOpen}
        onCreate={(input) => {
          setPendingAgent(input);
          handleSelectPending();
        }}
        onImport={
          info !== "loading" && info.agent_install === true
            ? async (bundle) => {
                const installed = await installAgentBundle(bundle);
                try {
                  const { agents: mine } = await queryClient.fetchQuery({
                    queryKey: USER_AGENTS_QUERY_KEY,
                    queryFn: fetchUserAgents,
                    staleTime: 0,
                  });
                  // The composer resolves its pick against the merged picker list, so
                  // wait for it; while it still waits on sessions, your agents decide.
                  await queryClient.invalidateQueries({ queryKey: ["available-agents"] });
                  const lists = queryClient
                    .getQueriesData<AvailableAgent[]>({ queryKey: ["available-agents"] })
                    .flatMap(([, data]) => (data ? [data] : []));
                  const agent = (lists.length > 0 ? lists.flat() : mine).find(
                    (a) => a.id === installed.id,
                  );
                  if (!agent) throw new Error("it is not in the agent list");
                  handleSelectAgent(agent);
                } catch (err) {
                  const reason = err instanceof Error ? err.message : String(err);
                  throw new Error(
                    `Installed ${installed.name}, but couldn't select it: ${reason}`,
                    {
                      cause: err,
                    },
                  );
                }
              }
            : undefined
        }
      />
    </div>
  );
}
