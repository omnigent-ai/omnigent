import { useQueryClient } from "@tanstack/react-query";
import {
  createProject as apiCreateProject,
  listProjects as apiListProjects,
  projectAfterCreateConflict,
} from "@/lib/projectsApi";
import { ScheduleSelect as Select } from "./ScheduleSelect";
import { useScheduleEscape } from "./useScheduleEscape";
// Dialog for creating or editing a scheduled task. Reuses the existing agent,
// host, and workspace pickers where the backend can persist those fields.

import { useEffect, useMemo, useRef, useState, type ComponentProps, type ReactNode } from "react";
import {
  BoxIcon,
  CalendarOffIcon,
  ChevronRightIcon,
  ClockIcon,
  FolderIcon,
  FolderOpenIcon,
  MonitorIcon,
  PlugIcon,
  RefreshCwIcon,
  ShieldCheckIcon,
  TriangleAlertIcon,
  ZapIcon,
} from "lucide-react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Button } from "@/components/ui/button";
import { DisabledActionTooltip } from "@/components/DisabledActionTooltip";
import {
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Label } from "@/components/scheduled/Label";
import { ScheduleFields } from "@/components/scheduled/ScheduleFields";
import { OmnigentEventTriggerFields } from "@/components/scheduled/OmnigentEventTriggerFields";
import {
  emptyOmnigentEventTrigger,
  normalizeOmnigentEventTrigger,
  sameOmnigentEventTrigger,
  type OmnigentEventTriggerConfig,
} from "@/lib/omnigentEventTriggers";
import {
  acceptsApprovalSkippingModes,
  useScheduledHarnessSettings,
} from "./useScheduledHarnessSettings";
import { ComposerConfigSections } from "@/components/composer/ComposerConfigSections";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { ComposerHarnessTrigger } from "@/components/composer/ComposerControls";
import { PickerSectionHeader } from "@/components/composer/HarnessMenuRow";
import { AutomationOverlapField } from "@/components/scheduled/AutomationOverlapField";
import {
  EMPTY_POLICY_DRAFT,
  SLACK_POLICY_HANDLER,
  changedPolicyDraft,
  defaultAutomationPolicies,
  defaultSlackPolicyName,
  draftPolicies,
  sameSlackChannels,
  unlistedServicesWarning,
  withWatchedSlackChannels,
} from "@/components/scheduled/automationDefaultPolicies";
import {
  AutomationPoliciesClearField,
  AutomationPoliciesField,
} from "@/components/scheduled/AutomationPoliciesField";
import { AutomationRetryField } from "@/components/scheduled/AutomationRetryField";
import {
  TriggerTemplateFields,
  type TriggerMcpService,
} from "@/components/scheduled/TriggerTemplateFields";
import { ModelEffortFields } from "@/components/scheduled/ModelEffortFields";
import {
  WORKFLOW_DETAILS_LABEL,
  WORKFLOW_DETAILS_PLACEHOLDER,
  WorkflowField,
} from "@/components/scheduled/WorkflowField";
import { type SavedWorkflow, useSavedWorkflows } from "@/hooks/useSavedWorkflows";
import { skillInvocationPrefix } from "@/lib/harnessSetup";
import { parseSavedWorkflowRun } from "@/lib/savedWorkflowRun";
import { parseSavedWorkflowMessage, savedWorkflowMessage } from "@/lib/workflow";
import {
  TriggerWorkerHarnessField,
  TriggerWorkerSettingsFields,
} from "./TriggerWorkerSettingsFields";
import {
  combineTriggerPrompt,
  decodeTriggerPrompt,
  emptyTriggerFields,
  factoryIntakeName,
  isTaskSessionTriggerPrompt,
  encodeTriggerPrompt,
  hasTriggerHeader,
  isTriggerPrompt,
  promptMayRunSavedWorkflow,
  readTriggerWorkerPlacement,
  readTriggerMessageMaxChars,
  readTriggerWorkerSettings,
  renderTriggerConfigPrompt,
  renderTriggerPrompt,
  splitTriggerPrompt,
  syncTriggerWorkflowId,
  TRIGGER_SOURCES,
  stripTriggerHeader,
  TRIGGER_TEMPLATES,
  triggerFieldsComplete,
  triggerMessageBudget,
  triggerPromptSource,
  triggerMcpService,
  triggerServiceName,
  slackTriggerChannels,
  triggerWorkerSettingsOf,
  updateTriggerWorkerPlacement,
  updateTriggerWorkerSettings,
  type TriggerConfig,
  type TriggerFields,
  type TriggerTaskSessionMode,
  type TriggerWorkerSettings,
  type TriggerSource,
  type WorkerPlacement,
} from "@/components/scheduled/triggerTemplates";
import { WorkspacePickerDialog } from "@/shell/WorkspacePickerDialog";
import { AgentHarnessPicker } from "@/shell/NewChatDialog";
import { ProjectPicker, ProjectRowIcon } from "@/shell/ProjectPicker";
import { useProjects, useSetConversationMuted } from "@/hooks/useConversations";
import { useAvailableAgents, type AvailableAgent } from "@/hooks/useAvailableAgents";
import { useHosts } from "@/hooks/useHosts";
import { usePolicyRegistry } from "@/hooks/usePolicies";
import { useHostWorktrees } from "@/hooks/useHostWorktrees";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { McpRegistryPicker } from "@/components/McpRegistry";
import { useMcpRegistryCatalog, useRegistrySignIn } from "@/hooks/useMcpRegistry";
import { withBasePath } from "@/lib/basePath";
import { isBootFallbackInfo } from "@/lib/bootCapabilities";
import { isFeatureEnabled, pickerCuration, sandboxOptionLabel } from "@/lib/capabilities";
import { FactoryWatcherProvider, useFactoryWatcher } from "@/hooks/useFactoryWatcher";
import { useCreateScheduledTask, useUpdateScheduledTask } from "@/hooks/useScheduledTasks";
import { partitionPickerEntries, selectableSessionAgents } from "@/lib/agentGrouping";
import { useWorkspaceTrustPreAnsweredHarnesses } from "@/lib/agentLabels";
import {
  nativeAgentHasModelSettings,
  nativeCodingAgentForAvailableAgent,
} from "@/lib/nativeCodingAgents";
import {
  workspaceTrustDisclosureCopy,
  workspaceTrustFolderKey,
  workspaceTrustPreAnswered,
} from "@/lib/workspaceTrustDisclosure";
import { WorkspaceTrustNotice } from "@/components/composer/WorkspaceTrustNotice";
import {
  APPROVAL_SKIPPING_PERMISSION_MODES,
  NEW_AUTOMATION_PERMISSION_MODES,
} from "@/lib/nativeHarnessModes";
import {
  isBackdropOverlay,
  isInsidePopper,
  shouldGuardDialogDismiss,
} from "@/lib/dialogDismissGuard";
import {
  buildRRule,
  DEFAULT_SCHEDULE_MODEL,
  parseRRuleToScheduleModel,
  validateSchedule,
  type ScheduleModel,
} from "@/lib/scheduleBuilder";
import {
  DEFAULT_SCHEDULED_TASK_RETRIES,
  ScheduledTaskApiError,
  RANDOM_WORKTREE_BASE_REF,
  type ScheduledTask,
  type AutomationTemplateId,
  type ScheduledTaskExecutionTarget,
  type ScheduledTaskOverlapMode,
  type ScheduledTaskPolicy,
  type ScheduledTaskSessionMode,
} from "@/lib/scheduledTasksApi";
import {
  isValidSandboxRepoUrl,
  SANDBOX_REPO_LABEL_KEY,
  splitSandboxWorkspace,
} from "@/lib/sandboxRepositories";
import { localTimezone } from "@/lib/timezones";
import { describeSchedule } from "@/lib/scheduleText";
import { Link } from "@/lib/routing";
import { inferHostSshTarget } from "@/lib/editorLinks";
import { useSession, useSessionReadWhenActive } from "@/hooks/useSession";
import { claudePermissionModeFromSession } from "@/lib/claudePermissionMode";
import { codexApprovalModeFromSession, codexApprovalModeLabel } from "@/lib/codexApprovalMode";
import type { AutomationSourceSession } from "@/lib/automationFromSession";
import { DEFAULT_AUTOMATION_PROJECT } from "@/lib/automationSessions";
import type { Session } from "@/lib/types";

const PROVIDER_DEFAULT = "provider-default";
const PERMISSION_SELECT_DEFAULT = "__agent_default__";
const AUTOMATION_COST_LIMIT_HELP =
  "Each run gets a fresh budget, including when continuing an existing session: its recorded spend at the start of the run plus this amount. Reaching that threshold blocks further model requests and tool calls, but an in-progress response can overshoot it. Leave blank for no automation cost limit. Changes apply to future runs.";
const AUTOMATION_NOTIFICATIONS_HELP =
  "Turn off to mute the sessions this automation starts: no notifications or unread badges for you. Approval requests still show. A change applies to new sessions and to the session the automation continues; other existing sessions keep their setting.";
const KEPT_SESSION_MUTE_FAILED =
  "Saved, but couldn't update the notifications of the session this automation keeps. Save again to retry.";
// True when sending `body` would leave `task` as it is.
function changesNothing(body: Record<string, unknown>, task: ScheduledTask): boolean {
  const saved: Record<string, unknown> = { ...task };
  return Object.entries(body).every(
    ([key, value]) => value === undefined || JSON.stringify(value) === JSON.stringify(saved[key]),
  );
}
const AUTOMATION_CONTROL_TRIGGER_CLASS_NAME =
  "h-9! min-h-9! max-w-full justify-start gap-1.5 rounded-lg border border-input bg-transparent py-2 pr-2 pl-2.5 text-ui leading-5 font-normal md:min-h-9! [&_svg]:p-0! [&>svg:last-child]:ml-auto [&>svg:last-child]:text-muted-foreground [&>svg:last-child]:opacity-100 [&_[data-testid$='-agent-model-value']]:font-normal";
const AUTOMATION_ADVANCED_CONTROL_TRIGGER_CLASS_NAME = `${AUTOMATION_CONTROL_TRIGGER_CLASS_NAME} border-transparent`;

// Offered in this order when the server accepts them.
const OVERLAP_MODES: readonly ScheduledTaskOverlapMode[] = ["allow", "skip", "queue"];

// `omnigent_events` runs on events the server sees (trigger_config), not on a schedule.
type AutomationTriggerType = "schedule" | "omnigent_events" | TriggerSource;
const AUTOMATION_TRIGGER_TYPES: readonly AutomationTriggerType[] = [
  "schedule",
  "omnigent_events",
  ...TRIGGER_SOURCES,
];
const OMNIGENT_EVENTS_NAME = "Omnigent events";

/** Whether the type renders a trigger template's form. */
function isTemplateTriggerType(type: AutomationTriggerType): type is TriggerSource {
  return type !== "schedule" && type !== "omnigent_events";
}

/** A Trigger type option: the integration's brand mark, or a clock for a schedule. */
function TriggerTypeOption({ type }: { type: AutomationTriggerType }) {
  if (type === "schedule") {
    return (
      <>
        <ClockIcon className="text-muted-foreground" />
        Schedule
      </>
    );
  }
  if (type === "omnigent_events") {
    return (
      <>
        <ZapIcon className="text-muted-foreground" />
        {OMNIGENT_EVENTS_NAME}
      </>
    );
  }
  const { icon: Icon, iconClassName } = TRIGGER_TEMPLATES[type];
  return (
    <>
      <Icon className={iconClassName} />
      {triggerServiceName(type)}
    </>
  );
}

/** Restore a saved trigger prompt, applying worker settings changed while switched away. */
function restoreSourcePrompt(
  userPrompt: string,
  systemPrompt: string | null,
  workerSettings: TriggerWorkerSettings | null,
): { userPrompt: string; systemPrompt: string | null } {
  const restored = { userPrompt, systemPrompt };
  if (workerSettings === null || systemPrompt === null) return restored;
  const combined = combineTriggerPrompt(userPrompt, systemPrompt);
  const saved = readTriggerWorkerSettings(combined);
  if (
    saved === null ||
    (saved.agentId === workerSettings.agentId &&
      saved.model === workerSettings.model &&
      saved.effort === workerSettings.effort &&
      saved.permissionMode === workerSettings.permissionMode)
  ) {
    return restored;
  }
  const updated = updateTriggerWorkerSettings(combined, workerSettings);
  return updated === null ? restored : splitTriggerPrompt(updated);
}

interface AutomationTypeDraft {
  name: string;
  prompt: string;
  systemPrompt: string | null;
  trigger: TriggerSource | null;
  triggerFields: TriggerFields;
  schedule: ScheduleModel;
  timezone: string;
  sessionMode: ScheduledTaskSessionMode;
}

function SettingsGroupHeading({ children }: { children: ReactNode }) {
  return <h3 className="text-sm font-medium text-foreground">{children}</h3>;
}

export function CreateScheduledTaskDialog(
  props: ComponentProps<typeof ScheduledTaskDialogContent>,
) {
  return (
    <FactoryWatcherProvider task={props.editingTask}>
      <ScheduledTaskDialogContent {...props} />
    </FactoryWatcherProvider>
  );
}

function ScheduledTaskDialogContent({
  open,
  onOpenChange,
  onCloseAutoFocus,
  initialName,
  initialPrompt,
  initialTrigger = null,
  initialTriggerFields,
  initialProject,
  factoryIntakePreset = false,
  initialTemplateId,
  initialSchedule,
  sessionLink = "",
  editingTask: editingTaskProp = null,
  sourceSession = null,
  lockedWorkflow = null,
  onCreated,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** The opener chooses where keyboard focus returns on close. */
  onCloseAutoFocus?: (event: Event) => void;
  /** Seed values applied when opening from a template card. */
  initialName?: string;
  initialPrompt?: string;
  /** Open on a Jira/Slack/GitHub/Linear trigger template instead of a plain prompt. */
  initialTrigger?: TriggerSource | null;
  /** Opens that trigger's form filled in, under `initialName`, instead of blank. */
  initialTriggerFields?: TriggerFields;
  /** The owning project selected by a project-scoped setup entry point. */
  initialProject?: { id: string; name: string };
  /** A Factory preset pins its supplied name/instructions and starts source comments off. */
  factoryIntakePreset?: boolean;
  initialTemplateId?: AutomationTemplateId;
  /** RRULE a new automation starts from, for example from a space's link. */
  initialSchedule?: string;
  /** Shareable session URL the trigger prompt links back with; see `SESSION_LINK_ID_PLACEHOLDER`. */
  sessionLink?: string;
  editingTask?: ScheduledTask | null;
  /** Create the automation from this session: every run starts from a copy of it. */
  sourceSession?: AutomationSourceSession | null;
  /** Create the automation from this saved workflow: runs follow it, and it can't be changed. */
  lockedWorkflow?: SavedWorkflow | null;
  /** Called once with the new automation after it is created (not after an edit). */
  onCreated?: (task: ScheduledTask) => void;
}) {
  const { data: agents } = useAvailableAgents({ enabled: open });
  const {
    data: hosts,
    isPending: hostsPending,
    isError: hostsFailed,
  } = useHosts({ enabled: open });
  const info = useServerInfo();
  const watcher = useFactoryWatcher();
  const anchoredScheduling = isFeatureEnabled(info, "automations_v2");
  const workflowsEnabled = isFeatureEnabled(info, "workflows");
  const subhourSupported = info !== "loading" && info.scheduled_task_subhour === true;
  const newSandboxSubhourSupported =
    info !== "loading" && info.scheduled_task_subhour_new_sandbox === true;
  const triggerPollMinutes = info !== "loading" ? (info.automation_trigger_poll_minutes ?? 10) : 10;
  const triggerHeadersSupported =
    info !== "loading" && info.scheduled_task_trigger_headers === true;
  // Gates the "new sandbox each run" option: only servers that can actually
  // serve a managed launch advertise it (same flag New Chat's sandbox option
  // gates on). "loading" → treat as disabled until /v1/info resolves.
  const managedSandboxesEnabled = info !== "loading" && info.managed_sandboxes_enabled;
  // Older servers reject a task's project fields, so the picker needs the flag.
  const projectsSupported = info !== "loading" && info.scheduled_task_projects === true;
  // Older servers reject a task's mcp_services, and without a registry there is nothing to pick.
  const mcpRegistryEnabled =
    info !== "loading" &&
    info.scheduled_task_mcp_services === true &&
    !!info.enabled_connections?.includes("mcp");
  const sandboxRepoCatalog =
    info !== "loading" && info.scheduled_task_sandbox_workspaces === true && info.sandbox_provider
      ? (info.sandbox_provider_capabilities?.[info.sandbox_provider]?.repo_catalog ?? [])
      : [];
  const sandboxAutomationNotice =
    info !== "loading" && info.sandbox_provider
      ? (info.sandbox_provider_automation_notices?.[info.sandbox_provider] ?? null)
      : null;

  const {
    data: projects = [],
    isSuccess: projectsLoaded,
    isError: projectsFailed,
  } = useProjects({ enabled: open && projectsSupported });
  const queryClient = useQueryClient();
  const worktreesSupported = info !== "loading" && info.scheduled_task_worktrees === true;
  const notificationsSupported = info !== "loading" && info.scheduled_task_notifications === true;
  const sessionModesSupported = info !== "loading" && info.scheduled_task_session_modes === true;
  const retriesSupported = info !== "loading" && info.scheduled_task_retries === true;
  const policiesSupported = info !== "loading" && info.scheduled_task_policies === true;
  const overlapModes = OVERLAP_MODES.filter(
    (mode) => info !== "loading" && info.scheduled_task_overlap_modes?.includes(mode),
  );
  const triggersSupported =
    sessionModesSupported && isFeatureEnabled(info, "session_orchestration");
  // The feature that gates the server's event triggers.
  const eventTriggersSupported = isFeatureEnabled(info, "session_triggers");
  // Provider-named label for the sandbox host option (e.g. "Modal Sandbox"),
  // falling back to the generic "New Sandbox" — same helper the New Chat picker uses.
  const sandboxLabel = sandboxOptionLabel(info !== "loading" ? info.sandbox_provider : null);
  const createMutation = useCreateScheduledTask();
  const updateMutation = useUpdateScheduledTask();
  const setConversationMuted = useSetConversationMuted();
  // The task as saved while its kept session's mute is still owed. Until the parent
  // refreshes, later Saves compare against it, not the prop.
  const [savedTask, setSavedTask] = useState<ScheduledTask | null>(null);
  const editingTask = savedTask ?? editingTaskProp;
  const isEdit = editingTask !== null;
  // Runs start from a copy of a session: the one being copied on create, or the
  // saved session copy on edit. They use a schedule and start each run in a new
  // session.
  const fromSession = isEdit ? null : sourceSession;
  const startsFromSessionId = fromSession?.id ?? editingTask?.sourceSessionId ?? null;
  const startsFromSession = startsFromSessionId !== null;
  const [sourceSnapshot, setSourceSnapshot] = useState<Session | null>(null);
  // A task saved from a trigger template keeps its one session on edit too; only
  // the reset below stays, for a session that's broken or stale.
  // An event trigger runs on its events, whatever its prompt reads like.
  const editingTemplateTrigger =
    editingTask !== null &&
    !editingTask.triggerConfig &&
    editingTask.sessionMode === "continue" &&
    isTriggerPrompt(editingTask.prompt);
  // A trigger with a valid header reopens in its form. One edited outside the form
  // opens as its full prompt; one saved before headers, as its instructions.
  const editingTriggerConfig = useMemo(
    () => (editingTemplateTrigger ? decodeTriggerPrompt(editingTask?.prompt ?? "") : null),
    [editingTemplateTrigger, editingTask],
  );
  // Temporary prompt edits must not expose controls that can rebind the poller.
  // A header's worker settings come from the form; an older trigger's, from its creation call.
  const savedWorkerSettings: TriggerWorkerSettings | null = editingTriggerConfig
    ? triggerWorkerSettingsOf(editingTriggerConfig.worker)
    : editingTemplateTrigger
      ? readTriggerWorkerSettings(editingTask.prompt)
      : null;
  const editingWorkerSettings = savedWorkerSettings !== null;
  // A switch re-renders the workers, so it needs the saved worker settings to carry over.
  const editingTriggerSource =
    editingTriggerConfig?.source ??
    (editingTask !== null && editingWorkerSettings
      ? triggerPromptSource(editingTask.prompt)
      : null);
  const savedWorkerPlacement =
    editingTriggerConfig?.worker.placement ??
    (editingTask !== null && editingWorkerSettings
      ? readTriggerWorkerPlacement(editingTask.prompt)
      : null);

  const [name, setName] = useState("");
  const [prompt, setPrompt] = useState("");
  // A saved workflow for each run to follow as saved, so the form hides the instructions.
  const [workflowChoice, setWorkflowChoice] = useState<SavedWorkflow | null>(null);
  // The workflow an automation already saved instructions with; they stay editable while it's
  // chosen, and saving them empty ends that.
  const [detailsWorkflowId, setDetailsWorkflowId] = useState<string | null>(null);
  const savedWorkflows = useSavedWorkflows({ enabled: open });
  // The rendered template text around the instructions of an older trigger. Never shown.
  const [systemPrompt, setSystemPrompt] = useState<string | null>(null);
  const promptFieldsRef = useRef<HTMLDivElement>(null);
  const [schedule, setSchedule] = useState<ScheduleModel>(DEFAULT_SCHEDULE_MODEL);
  const [timezone, setTimezone] = useState(localTimezone);
  const [costLimit, setCostLimit] = useState("");

  // Empty overrides use the agent's configured defaults when a run starts.
  const [pickedAgentId, setPickedAgentId] = useState<string | null>(null);
  const [pickedModel, setPickedModel] = useState<string>("");
  const [pickedEffort, setPickedEffort] = useState<string>("");
  const [pickedPermission, setPickedPermission] = useState<string>("");
  // "Default" and untouched are both "", so track the user's choice separately.
  const [permissionPicked, setPermissionPicked] = useState(false);

  const curation = pickerCuration(info);
  const curationPending = info === "loading" || isBootFallbackInfo(info);
  const agentList = useMemo(
    () => selectableSessionAgents(agents ?? [], curation.restrictToAgentNames),
    [agents, curation.restrictToAgentNames],
  );
  const { harnesses: harnessEntries, agents: agentEntries } = useMemo(
    () => partitionPickerEntries(agentList),
    [agentList],
  );
  // Resolve the effective selection: the explicit pick if it's still in the
  // list, else the edited task's own agent (which may be hidden from the picker
  // — never silently retarget it), else the deployment default or first agent.
  const defaultAgentId =
    agentList.find((agent) => agent.name === curation.defaultAgentName)?.id ??
    agentList[0]?.id ??
    null;
  let effectiveAgentId: string | null = defaultAgentId;
  if (agentList.some((agent) => agent.id === pickedAgentId)) effectiveAgentId = pickedAgentId;
  else if (editingTask) effectiveAgentId = editingTask.agentId;
  // The session's own agent, prefilled as the pick, even when the picker hides it.
  else if (fromSession?.agentId && pickedAgentId === fromSession.agentId)
    effectiveAgentId = fromSession.agentId;
  const selectedAgent = agents?.find((agent) => agent.id === effectiveAgentId);
  let agentLabel = "Select agent";
  if (selectedAgent) agentLabel = selectedAgent.display_name;
  else if (fromSession) agentLabel = fromSession.agentName ?? fromSession.agentId ?? agentLabel;
  else if (isEdit && editingTask) agentLabel = editingTask.agentId;
  // Editing a task only rebinds the agent when the user actually picks a
  // different one — the prefill starts equal to the task's own agent.
  const agentChanged =
    isEdit && effectiveAgentId !== null && effectiveAgentId !== editingTask?.agentId;

  // Set once the session's settings are applied, or once the user picks their own.
  const sourcePrefilledRef = useRef(false);

  function handleSelectAgent(agent: AvailableAgent) {
    // Opening the selected row's Edit flyout selects it again; keep its current
    // model and effort instead of treating that as a harness switch.
    if (agent.id === effectiveAgentId) return;
    sourcePrefilledRef.current = true;
    setPickedAgentId(agent.id);
    // Settings belong to their harness. Returning to the edited task's agent
    // restores its saved values; selecting another agent clears them.
    const backToOriginal = isEdit && agent.id === editingTask?.agentId;
    setPickedModel(
      backToOriginal && originalTargetSelected ? (editingTask?.modelOverride ?? "") : "",
    );
    setPickedEffort(
      backToOriginal && originalTargetSelected ? (editingTask?.reasoningEffort ?? "") : "",
    );
    setPickedPermission(backToOriginal ? (editingTask?.permissionMode ?? "") : "");
    setPermissionPicked(false);
    setNewTriggerWorkerSettings(null);
  }

  // ── Nested dropdown dismiss guard ─────────────────────────────────────────
  // The agent picker and host/schedule Selects portal dropdowns OUTSIDE DialogContent.
  // Two dismiss paths leak through to the Dialog and close the whole modal:
  //   (a) picking an option — the closing pointerdown lands in the popper;
  //   (b) clicking empty modal body (or the trigger) while a dropdown is open —
  //       the target is the dialog body, and the portal ALSO emits a
  //       focus-outside as it unmounts.
  // Target-sniffing (isInsidePopper) only covers (a). To cover (b) too, track
  // whether ANY dropdown is open, and keep the guard armed for a short grace
  // window after it closes so the trailing pointerup/focus transition that
  // Radix reports as "interact outside" is absorbed. See `guardDialogDismiss`.
  const selectOpenCountRef = useRef(0);
  const selectClosedAtRef = useRef(0);
  const [workspaceBrowserOpen, setWorkspaceBrowserOpen] = useState(false);
  function handleSelectOpenChange(isOpen: boolean) {
    if (isOpen) {
      selectOpenCountRef.current += 1;
    } else {
      selectOpenCountRef.current = Math.max(0, selectOpenCountRef.current - 1);
      selectClosedAtRef.current = Date.now();
    }
  }
  const [agentMenuOpen, setAgentMenuOpen] = useState(false);
  function changeAgentMenuOpen(next: boolean) {
    setAgentMenuOpen(next);
    handleSelectOpenChange(next);
  }
  useScheduleEscape(open && agentMenuOpen, () => {
    changeAgentMenuOpen(false);
    return true;
  });
  const [projectMenuOpen, setProjectMenuOpen] = useState(false);
  function changeProjectMenuOpen(next: boolean) {
    setProjectMenuOpen(next);
    handleSelectOpenChange(next);
  }
  useScheduleEscape(open && projectMenuOpen, () => {
    changeProjectMenuOpen(false);
    return true;
  });
  const [scheduleMenuOpen, setScheduleMenuOpen] = useState(false);
  function changeScheduleMenuOpen(next: boolean) {
    setScheduleMenuOpen(next);
    handleSelectOpenChange(next);
  }
  const [endingMenuOpen, setEndingMenuOpen] = useState(false);
  function changeEndingMenuOpen(next: boolean) {
    setEndingMenuOpen(next);
    handleSelectOpenChange(next);
  }
  const [advancedOpen, setAdvancedOpen] = useState(false);
  function resetMenus() {
    setAdvancedOpen(false);
    setWorkspaceBrowserOpen(false);
    setProjectMenuOpen(false);
    setAgentMenuOpen(false);
    setScheduleMenuOpen(false);
    setEndingMenuOpen(false);
    setMcpMenuOpen(false);
    selectOpenCountRef.current = 0;
    selectClosedAtRef.current = 0;
  }
  // Set by any typing since the dialog opened, so a stray click can't discard it.
  const typedSinceOpenRef = useRef(false);
  /** preventDefault the Dialog's outside-dismiss once the user has typed, and
   * otherwise ONLY for the narrow nested-Select cases — a click inside portalled
   * dropdown content (path a) or while a dropdown is open (path b),
   * plus a short grace window for the trailing focus-outside a dropdown emits as
   * it unmounts. Before any typing, a genuine click on the backdrop OVERLAY dismisses:
   * its target is the overlay itself (never a popper), so we let it through even
   * inside the grace window.
   * X, Escape and Cancel are unaffected (they don't route through this guard). */
  function guardDialogDismiss(event: { target: EventTarget | null; preventDefault: () => void }) {
    if (workspaceBrowserOpen || typedSinceOpenRef.current) {
      event.preventDefault();
      return;
    }
    if (
      shouldGuardDialogDismiss(event.target, {
        selectOpen: selectOpenCountRef.current > 0,
        msSinceSelectClose: Date.now() - selectClosedAtRef.current,
      })
    ) {
      event.preventDefault();
    }
  }
  /** Menus nested in a popover (time picker, Days, timezone, …) portal outside
   * it, so picking one of their options reads as an outside click on the parent.
   * Keep the parent open only for clicks that land inside such a popper; a click
   * outside every popper closes the nested menu and the parent together. */
  function keepParentPopoverOpenForNestedMenu(event: {
    target: EventTarget | null;
    preventDefault: () => void;
  }) {
    if (isInsidePopper(event.target)) event.preventDefault();
  }
  function keepParentPopoverOpenOnFocus(event: { preventDefault: () => void }) {
    event.preventDefault();
  }
  // Pinned host/workspace. "" = none: a new task waits for a pick (it starts on
  // the first online host), and an older unpinned task keeps resolving its host
  // when it fires.
  const [hostId, setHostId] = useState<string>("");
  const [workspace, setWorkspace] = useState<string>("");
  const [baseBranch, setBaseBranch] = useState<string | null>(null);
  const [notifications, setNotifications] = useState(true);
  const [maxRetries, setMaxRetries] = useState(DEFAULT_SCHEDULED_TASK_RETRIES);
  const [overlapMode, setOverlapMode] = useState<ScheduledTaskOverlapMode>("allow");
  const [policies, setPolicies] = useState<ScheduledTaskPolicy[]>([]);
  // Whether the Policies row changed them. Untouched, a save leaves the task's own
  // alone, and the row follows the task if it is refreshed while the dialog is open.
  const [policiesTouched, setPoliciesTouched] = useState(false);
  const savedPolicies = editingTask?.policies;
  // When on, each fire runs in a FRESH managed sandbox (execution_target =
  // "managed_sandbox") instead of a connected host. Catalog-backed providers
  // offer repository selection instead of browsing a connected host.
  const [sandboxMode, setSandboxMode] = useState(false);
  const sandboxWorkspace = sandboxMode ? workspace : "";
  let savedWorkspace = editingTask?.workspace ?? "";
  if (
    editingTask?.executionTarget === "managed_sandbox" &&
    !isValidSandboxRepoUrl(splitSandboxWorkspace(savedWorkspace).url)
  ) {
    savedWorkspace = "";
  }
  const savedSandboxWorkspace =
    editingTask?.executionTarget === "managed_sandbox" ? savedWorkspace : "";
  // Project by name: null = unchanged; "" = no project.
  const [projectChoice, setProjectChoice] = useState<string | null>(null);
  // Id of the existing project picked, captured at pick time so a later rename
  // can't redirect the save; null for a newly typed name.
  const [pickedProjectId, setPickedProjectId] = useState<string | null>(null);
  // The choice in Session continuity; a workflow can override it (see `sessionMode`).
  const [pickedSessionMode, setSessionMode] = useState<ScheduledTaskSessionMode>("new");
  const [startNewSession, setStartNewSession] = useState(false);
  const [mcpServices, setMcpServices] = useState<string[]>([]);
  const [mcpAuthorizing, setMcpAuthorizing] = useState(false);
  const [mcpMenuOpen, setMcpMenuOpen] = useState(false);
  const executionTarget: ScheduledTaskExecutionTarget = sandboxMode
    ? "managed_sandbox"
    : "connected_host";
  // An active trigger template replaces the Prompt field; the saved prompt is
  // rendered from its fields. An edit shows the saved prompt unless the user
  // switches the trigger to another integration.
  const [trigger, setTrigger] = useState<TriggerSource | null>(null);
  const [triggerType, setTriggerType] = useState<AutomationTriggerType>("schedule");
  const [eventTrigger, setEventTrigger] =
    useState<OmnigentEventTriggerConfig>(emptyOmnigentEventTrigger);
  const savedEventTrigger = editingTask?.triggerConfig ?? null;
  // Runs on events, so the form has no schedule.
  const eventsMode = triggerType === "omnigent_events";
  const typeDrafts = useRef<Partial<Record<AutomationTriggerType, AutomationTypeDraft>>>({});
  const [triggerFields, setTriggerFields] = useState<TriggerFields>(() =>
    emptyTriggerFields("jira"),
  );
  useEffect(() => {
    if (open && !policiesTouched) setPolicies(savedPolicies ?? []);
  }, [open, policiesTouched, savedPolicies]);
  // A new automation starts with the registry's default policies, less the ones its
  // owner removes. A Slack direct-message trigger watches no channel, so the channel
  // policy applies only while the trigger watches channels.
  const policyRegistryQuery = usePolicyRegistry(open && policiesSupported);
  const policyRegistry = policyRegistryQuery.data;
  const watchesSlackDirectMessages =
    trigger === "slack" && slackTriggerChannels({ ...triggerFields, source: trigger }) === null;
  const defaultPolicies = useMemo(() => {
    if (editingTask) return [];
    const slackPolicyName = defaultSlackPolicyName(policyRegistry ?? []);
    return defaultAutomationPolicies(policyRegistry ?? []).filter(
      (policy) => !(watchesSlackDirectMessages && policy.name === slackPolicyName),
    );
  }, [editingTask, policyRegistry, watchesSlackDirectMessages]);
  const [policyDraft, setPolicyDraft] = useState(EMPTY_POLICY_DRAFT);
  const shownPolicies = useMemo(
    () => (editingTask ? policies : draftPolicies(defaultPolicies, policyDraft)),
    [editingTask, policies, defaultPolicies, policyDraft],
  );
  // Like the model and effort overrides, this choice outlives switching trigger types.
  // A workflow can override it (see `triggerTaskSessionMode`).
  const [pickedTriggerTaskSessionMode, setTriggerTaskSessionMode] =
    useState<TriggerTaskSessionMode>("new");
  // Kept while a trigger edit watches another source, so switching back restores the saved trigger.
  const [sourceSwitch, setSourceSwitch] = useState<{
    source: TriggerSource;
    savedPrompt: string;
    savedSystemPrompt: string | null;
    /** The saved trigger's form, when it reopened from a header. */
    savedFields: TriggerFields | null;
    savedStartNewSession: boolean;
  } | null>(null);
  // Each other integration's form, so switching back and forth keeps its edits.
  const editSourceDrafts = useRef<Partial<Record<TriggerSource, TriggerFields>>>({});
  const [switchedWorkerSettings, setSwitchedWorkerSettings] =
    useState<TriggerWorkerSettings | null>(null);
  const [switchedWorkerPlacement, setSwitchedWorkerPlacement] = useState<WorkerPlacement | null>(
    null,
  );
  // A new trigger's workers follow the polling session's settings until changed; null = follow.
  const [newTriggerWorkerSettings, setNewTriggerWorkerSettings] =
    useState<TriggerWorkerSettings | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [scheduleUnsupported, setScheduleUnsupported] = useState(false);
  const defaultTriggerSchedule = useMemo(
    () =>
      anchoredScheduling && (subhourSupported || triggerPollMinutes >= 60)
        ? { ...TRIGGER_SCHEDULE_MODEL, interval: triggerPollMinutes }
        : HOURLY_SCHEDULE_MODEL,
    [anchoredScheduling, subhourSupported, triggerPollMinutes],
  );
  const savedSchedule = useMemo(
    () => (editingTask?.rrule ? parseRRuleToScheduleModel(editingTask.rrule) : null),
    [editingTask],
  );
  // A new automation's default schedule runs at a random minute, so the automations that keep
  // it don't all start together. The minute is chosen once per draft, after /v1/info settles,
  // and replaces only the untouched default. With automation_random_minute off, it stays 9:00.
  const randomDraftMinute = isFeatureEnabled(info, "automation_random_minute");
  const draftScheduleRef = useRef<ScheduleModel>(DEFAULT_SCHEDULE_MODEL);
  const draftMinuteChosenRef = useRef(false);

  // Seed Name/Prompt on the closed→open transition ONLY. Keying off the
  // transition (not `open` being true) means we never clobber the user's edits
  // while the dialog stays open. Each fresh open is AUTHORITATIVE — the fields
  // are set to the initial values, or cleared to "" when none are supplied — so
  // a stale prefill can never leak into a subsequent manual open regardless of
  // how the prior instance was closed, and opening another template reseeds.
  const wasOpen = useRef(false);
  useEffect(() => {
    if (open && !wasOpen.current) {
      typedSinceOpenRef.current = false;
      typeDrafts.current = {};
      draftScheduleRef.current = DEFAULT_SCHEDULE_MODEL;
      draftMinuteChosenRef.current = false;
      setSourceSwitch(null);
      editSourceDrafts.current = {};
      setSwitchedWorkerSettings(null);
      setSwitchedWorkerPlacement(null);
      setNewTriggerWorkerSettings(null);
      setTriggerType(
        editingTask?.triggerConfig
          ? "omnigent_events"
          : sourceSession
            ? "schedule"
            : (initialTrigger ?? "schedule"),
      );
      setEventTrigger(editingTask?.triggerConfig ?? emptyOmnigentEventTrigger());
      resetMenus();
      // A source switch keeps the saved trigger's task-session choice.
      setTriggerTaskSessionMode(
        editingTask && isTaskSessionTriggerPrompt(editingTask.prompt) ? "continue" : "new",
      );
      const savedPrompt = editingTask?.prompt ?? initialPrompt ?? "";
      // An invalid header is ignored; only its rendered prompt remains authoritative.
      const parts = editingTriggerConfig
        ? { userPrompt: editingTriggerConfig.instructions, systemPrompt: null }
        : hasTriggerHeader(savedPrompt)
          ? { userPrompt: stripTriggerHeader(savedPrompt), systemPrompt: null }
          : splitTriggerPrompt(savedPrompt);
      const parsedRun = workflowsEnabled ? parseSavedWorkflowMessage(parts.userPrompt) : null;
      // A task that stores its workflow is read from those fields, not its prompt's wording.
      const savedRun =
        workflowsEnabled && editingTask?.workflowId
          ? {
              id: editingTask.workflowId,
              name: parsedRun?.name ?? "Saved workflow",
              details: editingTask.workflowDetails ?? "",
            }
          : parsedRun;
      setWorkflowChoice(
        workflowsEnabled
          ? (lockedWorkflow ??
              (savedRun && { id: savedRun.id, name: savedRun.name, description: "" }))
          : null,
      );
      setDetailsWorkflowId(savedRun?.details ? savedRun.id : null);
      setPrompt(editingTriggerConfig ? "" : (savedRun?.details ?? parts.userPrompt));
      setSystemPrompt(parts.systemPrompt);
      setTimezone(editingTask?.timezone ?? localTimezone());
      setCostLimit(editingTask?.maxCostUsd == null ? "" : String(editingTask.maxCostUsd));
      setMaxRetries(editingTask ? (editingTask.maxRetries ?? 0) : DEFAULT_SCHEDULED_TASK_RETRIES);
      setOverlapMode(editingTask?.overlapMode ?? "allow");
      setPoliciesTouched(false);
      setPolicyDraft(EMPTY_POLICY_DRAFT);
      if (editingTask) {
        const parsedSchedule = savedSchedule;
        setName(editingTask.name);
        setPickedAgentId(editingTask.agentId);
        // Prefill the model/effort/permission controls from the loaded task; null → "".
        setPickedModel(editingTask.modelOverride ?? "");
        setPickedEffort(editingTask.reasoningEffort ?? "");
        setPickedPermission(editingTask.permissionMode ?? "");
        // The server withholds a trigger's rule when it decides when the trigger polls.
        const ruleless = editingTask.rrule === null;
        setSchedule(parsedSchedule ?? (ruleless ? defaultTriggerSchedule : DEFAULT_SCHEDULE_MODEL));
        setScheduleUnsupported(parsedSchedule === null && !ruleless);
        setHostId(editingTask.hostId ?? "");
        setWorkspace(savedWorkspace);
        setBaseBranch(editingTask.baseBranch ?? null);
        setNotifications(editingTask.notifications ?? true);
        setSandboxMode(editingTask.executionTarget === "managed_sandbox");
        setProjectChoice(null);
        setPickedProjectId(null);
        setSessionMode(editingTask.sessionMode);
        setStartNewSession(false);
        setMcpServices(editingTask.mcpServices);
        if (editingTriggerConfig !== null) {
          const {
            source,
            worker,
            taskSessionMode: _taskSessionMode,
            ...fields
          } = editingTriggerConfig;
          setTrigger(source);
          setTriggerFields({ ...fields, instructions: savedRun?.details ?? fields.instructions });
          setSwitchedWorkerSettings(triggerWorkerSettingsOf(worker));
          setSwitchedWorkerPlacement(worker.placement);
        } else {
          setTrigger(null);
        }
      } else {
        setName(
          (factoryIntakePreset || initialTriggerFields) && initialTrigger
            ? (initialName ?? TRIGGER_TEMPLATES[initialTrigger].name)
            : initialTrigger
              ? TRIGGER_TEMPLATES[initialTrigger].name
              : (sourceSession?.title ?? initialName ?? ""),
        );
        setPickedAgentId(sourceSession?.agentId ?? null);
        setPickedModel("");
        setPickedEffort("");
        setPickedPermission("");
        setPermissionPicked(false);
        // The manager session must persist: it dedupes against its own workers.
        setSessionMode(initialTrigger && !sourceSession ? "continue" : "new");
        setStartNewSession(false);
        setTrigger(sourceSession ? null : initialTrigger);
        setTriggerFields({
          ...(initialTriggerFields ?? emptyTriggerFields(initialTrigger ?? "jira")),
          ...(factoryIntakePreset && initialTrigger && !sourceSession
            ? { instructions: parts.userPrompt, linkBack: false, linkBackTouched: true }
            : {}),
        });
        const prefilled =
          !(initialTrigger && !sourceSession) && initialSchedule
            ? parseRRuleToScheduleModel(initialSchedule)
            : null;
        setSchedule(
          initialTrigger && !sourceSession
            ? defaultTriggerSchedule
            : (prefilled ?? DEFAULT_SCHEDULE_MODEL),
        );
        // A prefilled schedule this form can't show says so instead of becoming the default.
        setScheduleUnsupported(
          !(initialTrigger && !sourceSession) && Boolean(initialSchedule) && prefilled === null,
        );
        // A schedule the draft opens with keeps its minute, even one this form can't show.
        draftMinuteChosenRef.current =
          !(initialTrigger && !sourceSession) && Boolean(initialSchedule);
        setHostId("");
        setWorkspace("");
        setBaseBranch(null);
        setNotifications(true);
        setSandboxMode(false);
        setProjectChoice(initialProject?.name ?? null);
        setPickedProjectId(initialProject?.id ?? null);
        setMcpServices([]);
      }
      setError(null);
    }
    wasOpen.current = open;
  }, [
    open,
    initialName,
    initialPrompt,
    initialTrigger,
    initialTriggerFields,
    initialProject,
    factoryIntakePreset,
    initialSchedule,
    defaultTriggerSchedule,
    editingTask,
    editingTriggerConfig,
    savedSchedule,
    savedWorkspace,
    sourceSession,
    lockedWorkflow,
    workflowsEnabled,
  ]);

  useEffect(() => {
    if (!open || isEdit || curationPending || draftMinuteChosenRef.current) return;
    draftMinuteChosenRef.current = true;
    if (!randomDraftMinute) return;
    const randomized = randomMinuteScheduleModel();
    draftScheduleRef.current = randomized;
    setSchedule((current) => (current === DEFAULT_SCHEDULE_MODEL ? randomized : current));
  }, [open, isEdit, curationPending, randomDraftMinute]);

  // A new task starts on a server sandbox when one is offered, so it doesn't
  // depend on the creator's machine being online at fire time; otherwise it pins
  // the first online host as New Chat does. The target is chosen once, after
  // both /v1/info and the host list settle, so it never flips between the two.
  // With no sandbox and no online host it stays open until a host comes online.
  const targetChosenRef = useRef(false);
  useEffect(() => {
    if (open) targetChosenRef.current = false;
  }, [open]);
  const defaultHostId = hosts?.find((h) => h.status === "online")?.host_id;
  const targetInputsLoaded = !curationPending && !hostsPending;
  // From a session: a sandbox when the offered provider lists repositories (with the
  // session's repository), else the session's own connected host and directory, else
  // the first online host. Providers without a repository list are never the default.
  const catalogSandboxOffered =
    managedSandboxesEnabled &&
    !!info.sandbox_provider &&
    (info.sandbox_provider_capabilities?.[info.sandbox_provider]?.repo_catalog ?? []).length > 0;
  const sourceHostId = hosts?.some((h) => h.host_id === fromSession?.hostId)
    ? (fromSession?.hostId ?? undefined)
    : undefined;
  // The first repository's indexed label, or the joined label, which a long list omits.
  const sourceSandboxRepo = splitSandboxWorkspace(
    fromSession?.labels[`${SANDBOX_REPO_LABEL_KEY}.0`] ??
      (fromSession?.labels[SANDBOX_REPO_LABEL_KEY] ?? "").split(/\s+/)[0] ??
      "",
  ).url;
  const sourceRepoInCatalog = sandboxRepoCatalog.some((repo) => repo.url === sourceSandboxRepo);
  const sourceWorkspace = fromSession?.workspace ?? "";
  useEffect(() => {
    if (!open || isEdit || !targetInputsLoaded || targetChosenRef.current) return;
    if (fromSession) {
      if (catalogSandboxOffered) {
        targetChosenRef.current = true;
        setSandboxMode(true);
        setHostId("");
        setWorkspace(sourceRepoInCatalog ? sourceSandboxRepo : "");
      } else if (sourceHostId !== undefined) {
        targetChosenRef.current = true;
        setHostId(sourceHostId);
        setWorkspace(sourceWorkspace);
      } else if (defaultHostId !== undefined) {
        targetChosenRef.current = true;
        setHostId(defaultHostId);
      }
      return;
    }
    if (managedSandboxesEnabled) {
      targetChosenRef.current = true;
      setSandboxMode(true);
      setHostId("");
      setWorkspace("");
    } else if (defaultHostId !== undefined) {
      targetChosenRef.current = true;
      setHostId(defaultHostId);
    }
  }, [
    open,
    isEdit,
    targetInputsLoaded,
    managedSandboxesEnabled,
    defaultHostId,
    fromSession,
    catalogSandboxOffered,
    sourceHostId,
    sourceWorkspace,
    sourceRepoInCatalog,
    sourceSandboxRepo,
  ]);

  const savedProjectId = editingTask?.projectId ?? null;
  const savedProjectName =
    savedProjectId !== null ? projects.find((p) => p.id === savedProjectId)?.name : "";
  // A picked project is shown by its id, so a rename elsewhere shows the new name.
  const pickedProject =
    pickedProjectId !== null ? projects.find((p) => p.id === pickedProjectId) : undefined;
  const effectiveProjectChoice =
    projectChoice ?? (!isEdit && projectsSupported ? DEFAULT_AUTOMATION_PROJECT : null);
  const projectName = pickedProject?.name ?? effectiveProjectChoice ?? savedProjectName ?? "";
  const projectIcon = (pickedProject ?? projects.find((p) => p.name === projectName))?.icon;
  // The saved project has no name while the list loads, if it fails to load,
  // or once the project is deleted. Only a loaded list proves it is deleted,
  // and a deleted one reads as "No project": runs already file nothing there.
  const savedProjectUnresolved = projectChoice === null && savedProjectName === undefined;
  const savedProjectDeleted = savedProjectUnresolved && projectsLoaded;
  const unresolvedProjectLabel = unresolvedProjectText(
    savedProjectUnresolved,
    savedProjectDeleted,
    projectsFailed,
  );

  const hostOptions = hosts ?? [];
  // The resolved Host for the pinned id, or undefined when none is pinned.
  const selectedHost = hostId === "" ? undefined : hostOptions.find((h) => h.host_id === hostId);
  function handleWorkerSettingsChange(settings: TriggerWorkerSettings) {
    if (!isEdit) {
      setNewTriggerWorkerSettings(settings);
      return;
    }
    if (trigger !== null) {
      setSwitchedWorkerSettings(settings);
      return;
    }
    // Edit the authored prompt, so a later revert of the target restores its placement.
    const updated = updateTriggerWorkerSettings(syncedFreeTextPrompt, settings);
    if (updated === null) return;
    const parts = splitTriggerPrompt(updated);
    // A chosen workflow leaves the hidden draft out of the prompt, so keep the draft as typed.
    if (showsInstructions) setPrompt(withoutWorkflow(parts.userPrompt));
    setSystemPrompt(parts.systemPrompt);
  }

  const creatingTriggerWorkers = !isEdit && trigger !== null;
  let editedWorkerSettings: TriggerWorkerSettings | null = null;
  if (editingWorkerSettings) {
    editedWorkerSettings =
      trigger !== null
        ? switchedWorkerSettings
        : readTriggerWorkerSettings(combineTriggerPrompt(prompt, systemPrompt));
  }
  // Moving the poller between a sandbox and a connected host moves its workers with it.
  const targetWorkerPlacement: WorkerPlacement | null =
    editingTask !== null && executionTarget !== editingTask.executionTarget
      ? sandboxMode
        ? "managed"
        : "same_host"
      : null;
  // The placement as saved or edited; state keeps it, and only the target override changes it.
  let authoredWorkerPlacement: WorkerPlacement | null = null;
  if (editingWorkerSettings) {
    authoredWorkerPlacement =
      trigger !== null
        ? switchedWorkerPlacement
        : readTriggerWorkerPlacement(combineTriggerPrompt(prompt, systemPrompt));
  }
  const workerPlacement =
    authoredWorkerPlacement === null ? null : (targetWorkerPlacement ?? authoredWorkerPlacement);
  const workerSandboxMode = workerPlacement === "managed" || sandboxMode;
  const workerAgent = agents?.find(
    (agent) =>
      agent.id === (editedWorkerSettings?.agentId ?? editingTask?.agentId ?? effectiveAgentId),
  );
  const workerModel = creatingTriggerWorkers
    ? (newTriggerWorkerSettings?.model ?? pickedModel)
    : (editedWorkerSettings?.model ?? "");
  const workerHarnessSettings = useScheduledHarnessSettings(
    workerAgent,
    workerSandboxMode ? undefined : selectedHost,
    workerSandboxMode,
    workerModel,
    open && (editedWorkerSettings !== null || creatingTriggerWorkers),
  );
  const harnessSettings = useScheduledHarnessSettings(
    agents?.find((agent) => agent.id === effectiveAgentId),
    selectedHost,
    sandboxMode,
    pickedModel,
    open,
  );
  const supportsModel = harnessSettings.supportsModel;
  // Only harnesses whose workspace trust Omnigent answers at launch show the notice.
  const workspaceTrustPreAnsweredHarnesses = useWorkspaceTrustPreAnsweredHarnesses(open);
  const workspaceTrustAgentName =
    harnessSettings.harness &&
    workspaceTrustPreAnswered(harnessSettings.harness, workspaceTrustPreAnsweredHarnesses)
      ? (nativeCodingAgentForAvailableAgent(selectedAgent)?.displayName ?? harnessSettings.harness)
      : null;
  const workspaceTrustDisclosure = workspaceTrustAgentName
    ? workspaceTrustDisclosureCopy(workspaceTrustAgentName)
    : null;
  // Same folder identity the new-session form keys its dismissal by. A new
  // unpinned automation's folder is not known yet, so it offers no dismissal.
  const workspaceTrustFolder = sandboxMode
    ? workspaceTrustFolderKey({ repoUrls: [splitSandboxWorkspace(sandboxWorkspace).url] })
    : workspaceTrustFolderKey({ hostId, folderPath: workspace });
  const supportsPermission = harnessSettings.permissions.length > 0;
  const approvalSkippingAccepted = acceptsApprovalSkippingModes(info);
  // A saved mode the server would refuse edits as the harness default, so saving sends null.
  const editablePermissionMode = (mode: string | null | undefined): string =>
    mode && (approvalSkippingAccepted || !APPROVAL_SKIPPING_PERMISSION_MODES.has(mode)) ? mode : "";
  const newAutomationPermission =
    !isEdit && !permissionPicked && harnessSettings.harness
      ? NEW_AUTOMATION_PERMISSION_MODES[harnessSettings.harness]
      : undefined;
  const permissionChoice =
    newAutomationPermission &&
    harnessSettings.permissions.some((option) => option.value === newAutomationPermission)
      ? newAutomationPermission
      : editablePermissionMode(pickedPermission);
  const effectivePermission =
    harnessSettings.harness !== "claude-native" && permissionChoice === "default"
      ? ""
      : permissionChoice;
  const sessionPermissionModesSupported =
    info !== "loading" && info.session_create_permission_modes === true;
  // A new template's workers default to the polling session's mode, except one that
  // skips approval, which the server refuses for a session an agent starts.
  const workerPermissionMode =
    sessionPermissionModesSupported &&
    effectivePermission !== "" &&
    !APPROVAL_SKIPPING_PERMISSION_MODES.has(effectivePermission)
      ? effectivePermission
      : undefined;
  let workerSettings: TriggerWorkerSettings | null = editedWorkerSettings;
  if (creatingTriggerWorkers) {
    workerSettings = newTriggerWorkerSettings ?? {
      agentId: null,
      model: supportsModel ? pickedModel : "",
      effort: supportsModel ? pickedEffort : "",
      permissionMode: workerPermissionMode ?? "",
    };
  }
  const originalTargetSelected =
    editingTask?.executionTarget === "managed_sandbox"
      ? sandboxMode
      : !sandboxMode && hostId === (editingTask?.hostId ?? "");
  // From a session: start from its model, effort and permission mode once its
  // snapshot and the harness options are known; unattended rules still apply.
  useEffect(() => {
    if (open) sourcePrefilledRef.current = false;
  }, [open]);
  const sourceSettings = sourceSnapshot?.id === fromSession?.id ? sourceSnapshot : null;
  const harnessName = harnessSettings.harness;
  const harnessPermissions = harnessSettings.permissions;
  useEffect(() => {
    if (!open || sourceSettings === null || !harnessName || sourcePrefilledRef.current) return;
    // The session's settings belong to its own agent's harness.
    if (effectiveAgentId !== fromSession?.agentId) return;
    sourcePrefilledRef.current = true;
    if (supportsModel) {
      setPickedModel(sourceSettings.modelOverride ?? "");
      setPickedEffort(sourceSettings.reasoningEffort ?? "");
    }
    let mode: string | null = null;
    if (harnessName === "claude-native") mode = claudePermissionModeFromSession(sourceSettings);
    else if (harnessName === "codex-native") mode = codexApprovalModeFromSession(sourceSettings);
    if (
      mode &&
      (approvalSkippingAccepted || !APPROVAL_SKIPPING_PERMISSION_MODES.has(mode)) &&
      harnessPermissions.some((option) => option.value === mode)
    ) {
      setPickedPermission(mode);
      setPermissionPicked(true);
    }
  }, [
    open,
    sourceSettings,
    harnessName,
    harnessPermissions,
    supportsModel,
    effectiveAgentId,
    fromSession?.agentId,
    approvalSkippingAccepted,
  ]);
  function handleTargetChange(value: string) {
    const nextSandbox = value === SANDBOX_HOST;
    const nextHostId = nextSandbox ? "" : value;
    targetChosenRef.current = true;
    if (nextSandbox === sandboxMode && nextHostId === hostId) return;
    const originalTarget =
      editingTask?.executionTarget === "managed_sandbox"
        ? nextSandbox
        : !nextSandbox && nextHostId === editingTask?.hostId;
    const restore = isEdit && effectiveAgentId === editingTask?.agentId && originalTarget;
    const nextTarget = nextSandbox ? "managed_sandbox" : "connected_host";
    let nextWorkspace = workspace;
    if (nextSandbox !== sandboxMode) {
      nextWorkspace = editingTask?.executionTarget === nextTarget ? savedWorkspace : "";
    }
    setPickedModel(restore ? (editingTask?.modelOverride ?? "") : "");
    setPickedEffort(restore ? (editingTask?.reasoningEffort ?? "") : "");
    // Each target supplies its own model catalog.
    setNewTriggerWorkerSettings(null);
    setBaseBranch(
      restore && !nextSandbox && nextWorkspace === savedWorkspace
        ? (editingTask?.baseBranch ?? null)
        : null,
    );
    setSandboxMode(nextSandbox);
    setHostId(nextHostId);
    // Host directories and sandbox repository URLs are different workspace inputs.
    setWorkspace(nextWorkspace);
    setWorkspaceBrowserOpen(false);
  }
  function handleModelChange(model: string) {
    sourcePrefilledRef.current = true;
    setPickedModel(model);
    if (
      pickedEffort &&
      !harnessSettings.effortsForModel(model).some((option) => option.value === pickedEffort)
    ) {
      setPickedEffort("");
    }
  }
  function handleEffortChange(effort: string) {
    sourcePrefilledRef.current = true;
    setPickedEffort(effort);
  }
  function handlePermissionChange(mode: string) {
    sourcePrefilledRef.current = true;
    setPickedPermission(mode === PERMISSION_SELECT_DEFAULT ? "" : mode);
    setPermissionPicked(true);
  }

  const workspaceHostOffline = !sandboxMode && selectedHost?.status === "offline";
  const workspacePickerVisible =
    open && workspaceBrowserOpen && !workspaceHostOffline && !sandboxMode && hostId !== "";
  useScheduleEscape(workspacePickerVisible, () => {
    setWorkspaceBrowserOpen(false);
    return true;
  });
  const { data: worktrees, isFetching: worktreesChecking } = useHostWorktrees(
    open && worktreesSupported && !sandboxMode && !workspaceHostOffline && hostId !== ""
      ? hostId
      : null,
    workspace || null,
  );
  const isGitWorkspace = (worktrees?.length ?? 0) > 0;
  let worktreeStatus = "The selected directory is not a Git repository.";
  if (workspaceHostOffline) {
    worktreeStatus = "Connect your host to verify this directory.";
  } else if (worktreesChecking) {
    worktreeStatus = "Checking whether this directory is a Git repository.";
  } else if (worktrees === undefined) {
    worktreeStatus = "Repository verification is unavailable.";
  }
  useEffect(() => {
    if (workspaceHostOffline) setWorkspaceBrowserOpen(false);
  }, [workspaceHostOffline]);
  // Host whose `configured_harnesses` drives the picker's "needs setup" badges.
  // Before a host is picked (or for an older unpinned task), fall back to the
  // first ONLINE host so unconfigured agents show "needs setup" right away.
  const badgeHost =
    selectedHost ?? hostOptions.find((h) => h.status === "online") ?? hostOptions[0];
  // Trigger messages fit what both the server and the pinned polling host deliver.
  const savedMessageMaxChars =
    editingTemplateTrigger && originalTargetSelected
      ? readTriggerMessageMaxChars(editingTask.prompt)
      : null;
  const loadedMessageBudget = triggerMessageBudget(
    // Until server info loads, a saved trigger keeps its limit; Save waits for it.
    curationPending ? (savedMessageMaxChars ?? undefined) : info.session_message_max_chars,
    sandboxMode ? "managed_sandbox" : selectedHost,
    savedMessageMaxChars,
  );
  const messageBudget = curationPending
    ? { ...loadedMessageBudget, upgradeHint: null }
    : loadedMessageBudget;

  // A workspace is only valid with a host — mirror the server's pairing rule so
  // the user gets inline feedback instead of a 400. In sandbox mode there is no
  // host/workspace pairing at all, so the rule doesn't apply.
  const workspaceWithoutHost = !sandboxMode && workspace.trim() !== "" && hostId === "";
  // Metadata edits can preserve an expired schedule; rescheduling requires a future cutoff.
  const scheduleUnchanged =
    savedSchedule !== null && buildRRule(schedule) === buildRRule(savedSchedule);
  const allowPastEnd = scheduleUnchanged && timezone === editingTask?.timezone;
  const requiresAnchoredScheduling = schedule.preset === "custom" || schedule.end?.type === "count";
  const unsupportedByScheduler = !anchoredScheduling && requiresAnchoredScheduling;
  // The source an edited trigger watches now: its open form, or its prompt's opening line.
  const editedTriggerSource =
    editingTriggerSource === null
      ? null
      : (trigger ?? sourceSwitch?.source ?? editingTriggerSource);
  // The polling session's state tracks the saved source's items, so a switch always resets it.
  const triggerSourceSwitched = sourceSwitch !== null;
  const workflowPrefix = skillInvocationPrefix(harnessSettings.harness);
  // With a workflow, text typed before choosing it stays hidden and out of each run.
  const keepsWorkflowDetails = workflowChoice !== null && workflowChoice.id === detailsWorkflowId;
  const showsInstructions = workflowChoice === null || keepsWorkflowDetails;
  const withWorkflow = (text: string) =>
    workflowChoice
      ? savedWorkflowMessage(
          workflowPrefix,
          workflowChoice,
          keepsWorkflowDetails ? text : "",
          false,
        )
      : text;
  // The saved list's copy, once loaded, has the workflow's current name.
  const workflowShown =
    workflowChoice &&
    (savedWorkflows.workflows.find((workflow) => workflow.id === workflowChoice.id) ??
      workflowChoice);
  const withoutWorkflow = (text: string) =>
    (workflowChoice && parseSavedWorkflowMessage(text)?.details) ?? text;
  const workflowField =
    workflowsEnabled && (savedWorkflows.workflows.length > 0 || workflowChoice) ? (
      <WorkflowField
        workflows={savedWorkflows.workflows}
        pagination={savedWorkflows.pagination}
        value={workflowShown}
        onChange={setWorkflowChoice}
        onOpenChange={handleSelectOpenChange}
        locked={lockedWorkflow !== null}
        runsAsSaved={!showsInstructions}
      />
    ) : null;
  const promptTriggerFields = {
    ...triggerFields,
    instructions: withWorkflow(triggerFields.instructions),
  };
  // Whether each match's session can start as a run of the trigger's saved workflow.
  const workflowIdSupported =
    workflowsEnabled && info !== "loading" && info.session_create_workflow_id === true;
  // The server stores a schedule's workflow and writes its prompt, even with workflows off here.
  const scheduledWorkflowSupported = info !== "loading" && info.scheduled_task_workflow_id === true;
  // The prompt when no trigger form is open: as typed, or an older trigger's instructions
  // inside its saved template text, whose creation call follows the workflow they run.
  const syncedFreeTextPrompt = syncTriggerWorkflowId(
    combineTriggerPrompt(withWorkflow(prompt), systemPrompt),
    workflowIdSupported,
  );
  const freeTextPrompt =
    targetWorkerPlacement === null
      ? syncedFreeTextPrompt
      : updateTriggerWorkerPlacement(syncedFreeTextPrompt, targetWorkerPlacement);
  const triggerComplete =
    trigger !== null &&
    triggerFieldsComplete(promptTriggerFields, trigger, messageBudget.instructionsMaxChars);
  // Each run of a saved workflow gets its own new session, whether the workflow was
  // picked or its message typed. Text is read as the server reads it; for a trigger, that
  // is the prompt it would save with one task session, which its instructions can keep
  // from splitting.
  let runsSavedWorkflow: boolean;
  if (trigger === null) {
    runsSavedWorkflow = promptMayRunSavedWorkflow(freeTextPrompt);
  } else if (triggerComplete) {
    runsSavedWorkflow = promptMayRunSavedWorkflow(
      renderTriggerPrompt(trigger, promptTriggerFields, {
        placement: "same_host",
        sessionLink,
        taskSessionMode: "continue",
      }),
    );
  } else {
    runsSavedWorkflow = parseSavedWorkflowRun(promptTriggerFields.instructions) !== null;
  }
  // A trigger keeps its one polling session; only its matches start new ones.
  const workflowNeedsNewSessions =
    runsSavedWorkflow && trigger === null && !isTriggerPrompt(freeTextPrompt);
  const sessionMode: ScheduledTaskSessionMode = workflowNeedsNewSessions
    ? "new"
    : pickedSessionMode;
  const triggerTaskSessionMode: TriggerTaskSessionMode = runsSavedWorkflow
    ? "new"
    : pickedTriggerTaskSessionMode;
  // A trigger edited as its prompt can't be rendered again, so it keeps its task session.
  const workflowKeepsTaskSession =
    trigger === null && runsSavedWorkflow && isTaskSessionTriggerPrompt(freeTextPrompt);
  // Agent, host, execution-target and repository changes clear the binding.
  // Host directory edits stay locked: a symlink may resolve to the same directory.
  const reusesExistingSession =
    sessionMode === "continue" &&
    editingTask !== null &&
    editingTask.sessionId !== null &&
    !startNewSession &&
    !agentChanged &&
    executionTarget === editingTask.executionTarget &&
    (!sandboxMode || sandboxWorkspace === savedWorkspace) &&
    baseBranch === (editingTask.baseBranch ?? null) &&
    (hostId === "" || hostId === editingTask.hostId);
  let scheduleError: string | null;
  if (scheduleUnsupported) {
    scheduleError = "Choose a frequency to replace this schedule.";
  } else if (unsupportedByScheduler) {
    scheduleError = "Choose a frequency this server supports.";
  } else {
    scheduleError = validateSchedule(schedule, {
      allowPastEnd,
      sessionMode,
      subhourSupported,
      executionTarget,
      newSandboxSubhourSupported,
    });
  }
  const scheduleInvalid = scheduleError !== null;
  const triggerPromptContext = {
    sessionLink,
    pollingIntervalMinutes:
      schedule.preset === "custom" && schedule.customFreq === "minutely" ? schedule.interval : 60,
    taskSessionTitle: name,
    messageMaxChars: messageBudget.messageMaxChars,
    workflowIdSupported,
  };
  // An edit keeps the saved workers; a new trigger's workers run where the manager
  // runs (beside it on a connected host, or each in its own sandbox).
  const renderedTriggerConfig: TriggerConfig | null =
    trigger !== null && triggerComplete
      ? {
          source: trigger,
          ...promptTriggerFields,
          ...(triggerTaskSessionMode === "continue" ? { taskSessionMode: "continue" } : {}),
          worker: {
            placement: workerPlacement ?? (sandboxMode ? "managed" : "same_host"),
            ...(workerSettings ?? {
              agentId: null,
              model: supportsModel ? pickedModel : "",
              effort: supportsModel ? pickedEffort : "",
              permissionMode: workerPermissionMode ?? "",
            }),
          },
        }
      : null;
  // Only a server that strips the header before dispatch gets one.
  let renderedTriggerPrompt = "";
  if (renderedTriggerConfig !== null && triggerHeadersSupported) {
    renderedTriggerPrompt = encodeTriggerPrompt(renderedTriggerConfig, triggerPromptContext);
  } else if (renderedTriggerConfig !== null) {
    renderedTriggerPrompt = renderTriggerConfigPrompt(renderedTriggerConfig, triggerPromptContext);
  }
  const effectivePrompt = trigger !== null ? renderedTriggerPrompt : freeTextPrompt;
  // The default Slack policy reads the channels the trigger watches. A new automation
  // gets them at save; an edit gets them only when it changes which channels are watched.
  const watchedSlackChannels =
    renderedTriggerConfig !== null ? slackTriggerChannels(renderedTriggerConfig) : null;
  const savedSlackChannels =
    editingTriggerConfig != null ? slackTriggerChannels(editingTriggerConfig) : null;
  const slackChannelsChanged =
    watchedSlackChannels !== null &&
    (!editingTask || !sameSlackChannels(watchedSlackChannels, savedSlackChannels));
  const policiesToSave = slackChannelsChanged
    ? withWatchedSlackChannels(
        shownPolicies,
        defaultSlackPolicyName(policyRegistry ?? []),
        watchedSlackChannels,
      )
    : shownPolicies;
  let sendsPolicies = policiesTouched && policies.length === 0;
  if (policiesSupported) {
    sendsPolicies = editingTask
      ? policiesTouched || policiesToSave !== policies
      : policiesToSave.length > 0;
  }
  // The registry says which policies a new automation starts with and which one follows
  // the watched channels, so a save that depends on it waits for it.
  const needsPolicyRegistry =
    policiesSupported &&
    (!editingTask ||
      (slackChannelsChanged && policies.some((policy) => policy.handler === SLACK_POLICY_HANDLER)));
  let policyRegistryBlockedReason: string | null = null;
  if (needsPolicyRegistry && policyRegistry === undefined) {
    policyRegistryBlockedReason = policyRegistryQuery.isError
      ? "Couldn't load the policies. Retry in the Policies row."
      : "Loading policies…";
  }
  // A schedule's saved workflow, sent as itself to a server that stores it: the server
  // writes the prompt, and only workflowId null stops running the workflow.
  const scheduledWorkflowInput = () => {
    if (!scheduledWorkflowSupported) return {};
    const stopsStoredWorkflow = editingTask?.workflowId ? { workflowId: null } : {};
    // A trigger runs its own prompt, so a schedule turned into one stops running the workflow.
    if (trigger !== null || isTriggerPrompt(freeTextPrompt)) return stopsStoredWorkflow;
    // Saved as typed when the Workflow field is off or cleared, or the run sits inside a
    // header or template text: the server stores the workflow it runs, or stops one it
    // no longer does.
    if (
      !workflowsEnabled ||
      workflowChoice === null ||
      systemPrompt !== null ||
      (editingTask !== null && hasTriggerHeader(editingTask.prompt))
    ) {
      return parseSavedWorkflowMessage(effectivePrompt) === null ? stopsStoredWorkflow : {};
    }
    const workflowDetails = keepsWorkflowDetails ? prompt.trim() : "";
    // Unchanged, so other edits save without the server loading the workflow, which may be gone.
    if (
      editingTask?.workflowId === workflowChoice.id &&
      workflowDetails === (editingTask.workflowDetails ?? "")
    ) {
      return { prompt: undefined };
    }
    return { prompt: undefined, workflowId: workflowChoice.id, workflowDetails };
  };
  const triggerMode =
    trigger !== null ||
    (sessionMode === "continue" && (editingTemplateTrigger || isTriggerPrompt(effectivePrompt)));
  const usesTriggerSchedule =
    triggerMode || isTemplateTriggerType(triggerType) || editedTriggerSource !== null;
  // A trigger's schedule is set for it, and an event trigger has none.
  const scheduleHidden = usesTriggerSchedule || eventsMode;
  // A trigger polls again within minutes, which a retry would rarely beat.
  const retriesShown = retriesSupported && !usesTriggerSchedule;
  // A trigger has its own check for a busy polling session.
  const overlapShown = overlapModes.length > 1 && !usesTriggerSchedule;
  const compatibleTriggerSchedule =
    validateSchedule(defaultTriggerSchedule, {
      sessionMode,
      subhourSupported,
      executionTarget,
      newSandboxSubhourSupported,
    }) === null
      ? defaultTriggerSchedule
      : HOURLY_SCHEDULE_MODEL;
  const hiddenTriggerScheduleNeedsReplacement =
    usesTriggerSchedule &&
    !curationPending &&
    scheduleInvalid &&
    editingTask !== null &&
    !triggerSourceSwitched;
  const sendsToTaskSession =
    trigger !== null
      ? triggerTaskSessionMode === "continue"
      : isTaskSessionTriggerPrompt(editingTask?.prompt ?? effectivePrompt);
  const pollingBlockedReason =
    editingWorkerSettings && reusesExistingSession ? null : harnessSettings.blockedReason;
  const recurrenceValid =
    validateSchedule(
      { ...schedule, end: undefined },
      { sessionMode, subhourSupported, executionTarget, newSandboxSubhourSupported },
    ) === null;
  const endingInvalid =
    validateSchedule({ ...DEFAULT_SCHEDULE_MODEL, end: schedule.end }, { allowPastEnd }) !== null ||
    (!anchoredScheduling && schedule.end?.type === "count");
  useEffect(() => {
    if (!open) return;
    if (eventsMode) {
      setScheduleMenuOpen(false);
      setEndingMenuOpen(false);
      return;
    }
    if (usesTriggerSchedule) {
      setScheduleMenuOpen(false);
      if (!curationPending && scheduleInvalid && !hiddenTriggerScheduleNeedsReplacement) {
        setSchedule(compatibleTriggerSchedule);
        setScheduleUnsupported(false);
      }
      return;
    }
    if (!recurrenceValid || scheduleUnsupported || unsupportedByScheduler) {
      setEndingMenuOpen(false);
      setScheduleMenuOpen(true);
    } else if (endingInvalid) {
      setScheduleMenuOpen(false);
      setEndingMenuOpen(true);
    }
  }, [
    open,
    eventsMode,
    usesTriggerSchedule,
    curationPending,
    scheduleInvalid,
    hiddenTriggerScheduleNeedsReplacement,
    compatibleTriggerSchedule,
    recurrenceValid,
    scheduleUnsupported,
    unsupportedByScheduler,
    endingInvalid,
  ]);
  const displayedModel = reusesExistingSession ? (editingTask?.modelOverride ?? "") : pickedModel;
  const displayedEffort = reusesExistingSession
    ? (editingTask?.reasoningEffort ?? "")
    : pickedEffort;
  const displayedPermission = reusesExistingSession
    ? editablePermissionMode(editingTask?.permissionMode)
    : effectivePermission;
  const workerGroupName = sendsToTaskSession ? "Task session" : "Matching sessions";
  const automationModelOptions = [...harnessSettings.models];
  if (
    displayedModel !== "" &&
    !automationModelOptions.some((option) => option.id === displayedModel)
  ) {
    automationModelOptions.push({ id: displayedModel, displayName: displayedModel });
  }
  const automationEffortOptions = [...harnessSettings.efforts];
  if (
    displayedEffort !== "" &&
    !automationEffortOptions.some((option) => option.value === displayedEffort)
  ) {
    automationEffortOptions.push({ value: displayedEffort, label: displayedEffort });
  }
  const displayedModelLabel =
    displayedModel === ""
      ? "Default"
      : (automationModelOptions.find((option) => option.id === displayedModel)?.displayName ??
        displayedModel);
  const displayedEffortLabel =
    displayedEffort === ""
      ? "Default"
      : (automationEffortOptions.find((option) => option.value === displayedEffort)?.label ??
        displayedEffort);
  const automationPickerDetails = supportsModel
    ? [
        { label: "Model", value: displayedModelLabel },
        ...(automationEffortOptions.length > 0 || displayedEffort !== ""
          ? [{ label: "Effort", value: displayedEffortLabel }]
          : []),
      ]
    : [];
  const automationPickerConfig =
    selectedAgent && supportsModel && !reusesExistingSession ? (
      <ComposerConfigSections
        models={{
          testId: "task-agent-models",
          header: "Models",
          leading: harnessSettings.catalogMessage ? (
            <p className="px-2 py-1 text-xs text-muted-foreground">
              {harnessSettings.catalogMessage}
            </p>
          ) : undefined,
          choices: [
            {
              key: "__default__",
              label: "Default",
              checked: displayedModel === "",
              onSelect: () => handleModelChange(""),
              testId: "task-agent-model-default",
            },
            ...automationModelOptions.map((option) => ({
              key: option.id,
              label: option.displayName ?? option.id,
              checked: displayedModel === option.id,
              onSelect: () => handleModelChange(option.id),
              testId: `task-agent-model-${option.id}`,
              modelOption: option,
            })),
          ],
        }}
        efforts={
          automationEffortOptions.length > 0
            ? {
                testId: "task-agent-efforts",
                header: "Effort",
                choices: [
                  {
                    key: "__default__",
                    label: "Default",
                    checked: displayedEffort === "",
                    onSelect: () => handleEffortChange(""),
                    testId: "task-agent-effort-default",
                  },
                  ...automationEffortOptions.map((option) => ({
                    key: option.value,
                    label: option.label,
                    checked: displayedEffort === option.value,
                    onSelect: () => handleEffortChange(option.value),
                    testId: `task-agent-effort-${option.value}`,
                  })),
                ],
              }
            : undefined
        }
      />
    ) : null;
  // A failed refetch keeps the last loaded list, which still shows whether the pin is listed.
  const hostListFailed = hostsFailed && hosts === undefined;
  const runTargetLabel = sandboxMode
    ? sandboxLabel
    : (selectedHost?.name ?? unlistedHostLabel(hostId, hostsPending, hostListFailed, isEdit));
  const scheduleSummary = scheduleInvalid
    ? "Needs attention"
    : describeSchedule(buildRRule(schedule));
  const endingSummary =
    schedule.end?.type === "count"
      ? `After ${schedule.end.count} occurrences`
      : schedule.end?.type === "until"
        ? "On date"
        : "Never";
  const workspaceSummary = sandboxMode
    ? (sandboxRepoCatalog.find((repo) => repo.url === sandboxWorkspace)?.name ??
      (sandboxWorkspace || "Provider default"))
    : workspace || "No workspace";
  const permissionOptions = harnessSettings.permissions.filter(
    (option) => harnessSettings.harness === "claude-native" || option.value !== "default",
  );
  // A continued session runs in its own live mode, not the automation's saved one.
  // Re-read on each open: the mode can change while the session sits idle.
  const { session: continuedSession } = useSessionReadWhenActive(
    reusesExistingSession ? (editingTask?.sessionId ?? null) : null,
    open,
  );
  let continuedSessionPermission: string | null = null;
  if (harnessSettings.harness === "claude-native") {
    continuedSessionPermission = claudePermissionModeFromSession(continuedSession);
  } else if (harnessSettings.harness === "codex-native") {
    continuedSessionPermission = codexApprovalModeFromSession(continuedSession);
  }
  const shownPermission = reusesExistingSession
    ? (continuedSessionPermission ?? "")
    : displayedPermission;
  const permissionSelectValue =
    shownPermission === "" ||
    (harnessSettings.harness !== "claude-native" && shownPermission === "default")
      ? PERMISSION_SELECT_DEFAULT
      : shownPermission;
  let permissionLabel: string;
  if (reusesExistingSession && continuedSessionPermission === null) {
    permissionLabel = "Set by the session";
  } else if (permissionSelectValue === PERMISSION_SELECT_DEFAULT) {
    permissionLabel = "Default permissions";
  } else {
    permissionLabel =
      permissionOptions.find((option) => option.value === permissionSelectValue)?.label ??
      (harnessSettings.harness === "codex-native"
        ? codexApprovalModeLabel(permissionSelectValue)
        : permissionSelectValue);
  }
  // Set across the whole submit, which may first find or create a project.
  const [submitting, setSubmitting] = useState(false);
  // Changes on every open and close. A Save from an earlier opening, such as one still in
  // flight when Cancel was clicked, finishes its requests but leaves this opening's state alone.
  const openingRef = useRef(0);
  useEffect(() => {
    openingRef.current += 1;
    setSavedTask(null);
    setSubmitting(false);
  }, [open]);
  const mutationPending = submitting || createMutation.isPending || updateMutation.isPending;
  // A trigger's saved worker settings hide the session controls, so its services stay as saved.
  const mcpPickerShown = mcpRegistryEnabled && !editingWorkerSettings;
  const mcpCatalog = useMcpRegistryCatalog(open && mcpPickerShown);
  // A saved or remembered service the catalog no longer offers is not saved again.
  const offeredMcpServices = mcpServices.filter((id) =>
    mcpCatalog.services.some((service) => service.id === id),
  );
  const mcpNeedsSignIn = mcpCatalog.services.filter(
    (service) => offeredMcpServices.includes(service.id) && !service.connected,
  ).length;
  // Runs start unattended, so every selected service must already be signed in.
  const mcpBlockedReason =
    !mcpPickerShown || reusesExistingSession || mcpServices.length === 0
      ? null
      : mcpCatalog.loading
        ? "Loading MCP services…"
        : mcpCatalog.error
          ? "Could not load MCP services. Retry, or turn them off."
          : mcpNeedsSignIn > 0
            ? "Sign in to each selected MCP service, or turn it off."
            : null;
  // Picking a service attaches it; the default tool allowlist still decides its tools.
  const unlistedServicesNote =
    mcpPickerShown && !reusesExistingSession
      ? unlistedServicesWarning(
          shownPolicies,
          policyRegistry ?? [],
          mcpCatalog.services.filter((service) => offeredMcpServices.includes(service.id)),
        )
      : null;
  const mcpServicesChanged =
    editingTask === null
      ? offeredMcpServices.length > 0
      : !sameServices(offeredMcpServices, editingTask.mcpServices);
  const toggleMcpService = (id: string, next: boolean) =>
    setMcpServices((current) =>
      next ? [...new Set([...current, id])] : current.filter((service) => service !== id),
    );
  const {
    signIn: signInMcp,
    authorizing: mcpSigningIn,
    error: mcpSignInError,
    clearError: clearMcpSignInError,
    cancel: cancelMcpSignIn,
  } = useRegistrySignIn(mcpCatalog.refresh);
  // The dialog stays mounted between drafts, so a sign-in must not outlive its own.
  useEffect(() => {
    if (!open) cancelMcpSignIn();
  }, [open, cancelMcpSignIn]);
  // A trigger reads its source through that service's MCP, when the server offers one.
  const triggerMcp =
    mcpPickerShown && trigger !== null && !reusesExistingSession
      ? triggerMcpService(trigger, mcpCatalog.services)
      : undefined;
  // The owner adds a trigger's service; picking or switching triggers never changes them.
  const triggerMcpNote: TriggerMcpService | undefined =
    triggerMcp === undefined
      ? undefined
      : {
          title: triggerMcp.title,
          selected: triggerMcp.connected && offeredMcpServices.includes(triggerMcp.id),
          signingIn: mcpSigningIn === triggerMcp.id,
          error: mcpSignInError?.id === triggerMcp.id ? mcpSignInError.message : null,
          // A pasted token has no sign-in popup, so it is connected in settings.
          settingsHref:
            !triggerMcp.connected && triggerMcp.auth === "bearer"
              ? withBasePath("/settings/mcp")
              : undefined,
          onAdd: () => {
            clearMcpSignInError();
            if (triggerMcp.connected) {
              toggleMcpService(triggerMcp.id, true);
              return;
            }
            // A Databricks service first asks for its workspace, which the menu collects.
            if (triggerMcp.auth === "databricks") {
              setAdvancedOpen(true);
              setMcpMenuOpen(true);
              return;
            }
            void signInMcp(triggerMcp).then(
              (signedIn) => signedIn && toggleMcpService(triggerMcp.id, true),
            );
          },
        };
  const maxCostUsd = costLimit.trim() === "" ? null : Number(costLimit);
  const costLimitInvalid = maxCostUsd !== null && (!Number.isFinite(maxCostUsd) || maxCostUsd <= 0);
  const missingInstructions =
    !startsFromSession &&
    (effectivePrompt.trim() === "" || (trigger === null && withWorkflow(prompt).trim() === ""));
  // The schedule's control sits in the top row, under Advanced, or (for a trigger) is
  // hidden behind a replace note below the instructions.
  const scheduleInTopRow = !scheduleHidden && !isEdit && fromSession === null;
  const scheduleInAdvanced = !scheduleHidden && (isEdit || fromSession !== null);
  // With event triggers off, a saved trigger shows and keeps its saved events, and an edit made
  // before the feature turned off isn't sent, so other changes still save.
  const eventTriggerFrozen = !curationPending && !eventTriggersSupported;
  const shownEventTrigger =
    eventTriggerFrozen && savedEventTrigger !== null ? savedEventTrigger : eventTrigger;
  const eventTriggerToSave = normalizeOmnigentEventTrigger(shownEventTrigger);
  const eventTriggerChanged =
    !eventTriggerFrozen &&
    (savedEventTrigger === null ||
      !sameOmnigentEventTrigger(eventTriggerToSave, savedEventTrigger));
  const scheduleReason = hiddenTriggerScheduleNeedsReplacement
    ? "Use a supported schedule."
    : scheduleError;
  // Why Save is off, in dialog order; the disabled button explains the first.
  const submitBlockers = [
    curationPending && "Loading…",
    name.trim() === "" && "Enter a name in the field at the top.",
    scheduleInTopRow && scheduleReason,
    eventsMode &&
      !isEdit &&
      eventTriggerFrozen &&
      "Event triggers are off on this server. Choose another trigger type.",
    eventsMode && eventTriggerToSave.events.length === 0 && "Pick at least one event.",
    eventsMode &&
      sandboxMode &&
      sessionMode === "new" &&
      (workflowNeedsNewSessions
        ? "On a sandbox, an event trigger continues one session, and a workflow runs in a new one. Remove the workflow or run on a host."
        : "On a sandbox, an event trigger continues one session. Set Session continuity under Advanced settings."),
    missingInstructions &&
      (trigger === null
        ? "Add instructions."
        : "Fill in the trigger's required fields and instructions."),
    trigger === null &&
      systemPrompt?.trim() === "" &&
      "The template's system prompt can't be empty.",
    workflowKeepsTaskSession && "Remove the workflow to save.",
    usesTriggerSchedule && scheduleReason,
    !isEdit &&
      !sandboxMode &&
      hostId === "" &&
      (hostsPending ? "Loading hosts…" : "Pick a host to run on."),
    !isEdit &&
      effectiveAgentId === null &&
      (agents === undefined ? "Loading agents…" : "Pick an agent."),
    mcpBlockedReason,
    (mcpAuthorizing || mcpSigningIn !== null) && "Finishing MCP sign-in…",
    policyRegistryBlockedReason,
    scheduleInAdvanced && scheduleReason,
    workspaceWithoutHost && "Pick a host before pinning a workspace.",
    costLimitInvalid && "Enter a cost limit greater than zero, or leave it blank.",
    pollingBlockedReason,
    workerSettings !== null && workerHarnessSettings.blockedReason,
  ];
  const submitBlockedReason =
    submitBlockers.find((reason): reason is string => Boolean(reason)) ?? null;
  const canSubmit = !watcher.restricted && !mutationPending && submitBlockedReason === null;
  // Problems that disable Save but whose explanation or fix lives under Advanced settings.
  const advancedBlocksSubmit =
    !curationPending &&
    ((!scheduleHidden &&
      (endingInvalid ||
        ((isEdit || fromSession !== null) &&
          (!recurrenceValid || scheduleUnsupported || unsupportedByScheduler)))) ||
      workspaceWithoutHost ||
      costLimitInvalid ||
      Boolean(pollingBlockedReason) ||
      (workerSettings !== null && Boolean(workerHarnessSettings.blockedReason)) ||
      (!isEdit && agents !== undefined && effectiveAgentId === null) ||
      (mcpBlockedReason !== null && !mcpCatalog.loading));
  useEffect(() => {
    if (open && advancedBlocksSubmit) setAdvancedOpen(true);
  }, [open, advancedBlocksSubmit]);

  function handleTriggerTypeChange(next: AutomationTriggerType) {
    if (isEdit || next === triggerType) return;
    if (
      next === "omnigent_events"
        ? !eventTriggersSupported
        : next !== "schedule" && !triggersSupported
    ) {
      return;
    }
    typeDrafts.current[triggerType] = {
      name,
      prompt,
      systemPrompt,
      trigger,
      triggerFields,
      schedule,
      timezone,
      sessionMode: pickedSessionMode,
    };
    const defaultName = (source: AutomationTriggerType) =>
      !isTemplateTriggerType(source)
        ? (initialName ?? "")
        : factoryIntakePreset && initialProject
          ? factoryIntakeName(source, initialProject.name)
          : TRIGGER_TEMPLATES[source].name;
    const previousDefaultName = defaultName(triggerType);
    const nextDefaultName = defaultName(next);
    const customName = name.trim() !== "" && name !== previousDefaultName;
    const draft = typeDrafts.current[next];
    const nextPrompt = trigger !== null ? triggerFields.instructions : prompt;
    setTriggerType(next);
    setName(draft?.name ?? (customName ? name : nextDefaultName));
    setPrompt(draft?.prompt ?? nextPrompt);
    setSystemPrompt(draft?.systemPrompt ?? null);
    setTrigger(draft ? draft.trigger : isTemplateTriggerType(next) ? next : null);
    const defaults = emptyTriggerFields(isTemplateTriggerType(next) ? next : "jira");
    const nextFields = {
      ...(draft?.triggerFields ?? { ...defaults, instructions: nextPrompt }),
    };
    if (factoryIntakePreset) {
      const canKeepChoice = !triggerFields.linkBack || defaults.linkBack;
      nextFields.linkBack = canKeepChoice ? triggerFields.linkBack : defaults.linkBack;
      nextFields.linkBackTouched = canKeepChoice ? true : defaults.linkBackTouched;
    }
    setTriggerFields(nextFields);
    setSchedule(
      draft?.schedule ??
        (isTemplateTriggerType(next) ? defaultTriggerSchedule : draftScheduleRef.current),
    );
    setTimezone(draft?.timezone ?? timezone);
    // Events continue one session, which takes the events that arrive while it's busy together.
    setSessionMode(draft?.sessionMode ?? (next === "schedule" ? "new" : "continue"));
    setScheduleUnsupported(false);
    setError(null);
  }

  /** Edit only: watch another integration, or restore the saved trigger for the original one. */
  function handleEditTriggerSourceChange(next: TriggerSource) {
    if (editingTriggerSource === null || editedTriggerSource === null) return;
    if (next === editedTriggerSource) return;
    const saved = sourceSwitch ?? {
      source: editingTriggerSource,
      savedPrompt: prompt,
      savedSystemPrompt: systemPrompt,
      savedFields: trigger !== null ? triggerFields : null,
      savedStartNewSession: startNewSession,
    };
    if (sourceSwitch !== null) editSourceDrafts.current[editedTriggerSource] = triggerFields;
    // A split template prompt's user part is the instructions for each session.
    let instructions = "";
    if (trigger !== null) instructions = triggerFields.instructions;
    else if (systemPrompt !== null) instructions = prompt;
    if (name === TRIGGER_TEMPLATES[editedTriggerSource].name) {
      setName(TRIGGER_TEMPLATES[next].name);
    }
    // The saved trigger comes back as its form, or as its prompt when it has no header;
    // other integrations reopen their draft, and only a new draft takes the instructions.
    if (next === editingTriggerSource && saved.savedFields === null) {
      const restored = restoreSourcePrompt(
        saved.savedPrompt,
        saved.savedSystemPrompt,
        workerSettings,
      );
      setPrompt(restored.userPrompt);
      setSystemPrompt(restored.systemPrompt);
      setTrigger(null);
    } else {
      setTrigger(next);
      const nextFields = {
        ...(next === editingTriggerSource
          ? saved.savedFields!
          : (editSourceDrafts.current[next] ?? { ...emptyTriggerFields(next), instructions })),
      };
      if (trigger !== null && triggerFields.linkBackTouched) {
        const defaults = emptyTriggerFields(next);
        const canKeepChoice = !triggerFields.linkBack || defaults.linkBack;
        nextFields.linkBack = canKeepChoice ? triggerFields.linkBack : defaults.linkBack;
        nextFields.linkBackTouched = canKeepChoice ? true : defaults.linkBackTouched;
      }
      setTriggerFields(nextFields);
    }
    // Fall back to the saved workers if the prompt editor's creation call no longer parses.
    setSwitchedWorkerSettings(workerSettings ?? savedWorkerSettings);
    setSwitchedWorkerPlacement(
      workerSettings !== null ? authoredWorkerPlacement : savedWorkerPlacement,
    );
    if (next === editingTriggerSource) {
      setStartNewSession(saved.savedStartNewSession);
      setSourceSwitch(null);
    } else {
      setStartNewSession(true);
      setSourceSwitch({ ...saved, source: next });
    }
    setError(null);
  }

  function resetForm() {
    setName("");
    setPrompt("");
    setSystemPrompt(null);
    setPickedAgentId(null);
    setPickedModel("");
    setPickedEffort("");
    setPickedPermission("");
    setPermissionPicked(false);
    setSchedule(DEFAULT_SCHEDULE_MODEL);
    setHostId("");
    setWorkspace("");
    setNotifications(true);
    setSavedTask(null);
    resetMenus();
    setSandboxMode(false);
    setProjectChoice(null);
    setPickedProjectId(null);
    setTrigger(null);
    setTriggerFields(emptyTriggerFields("jira"));
    setTriggerTaskSessionMode("new");
    setMcpServices([]);
    setError(null);
    setScheduleUnsupported(false);
  }

  function handleOpenChange(next: boolean) {
    if (!next) resetForm();
    onOpenChange(next);
  }

  async function handleSubmit() {
    if (!canSubmit) return;
    if (!editingTask && effectiveAgentId === null) return;
    setError(null);
    setSubmitting(true);
    const opening = openingRef.current;
    const isCurrentOpening = () => openingRef.current === opening;
    try {
      // Create sends non-default target/repository; edit sends them only when changed.
      const executionTargetChanged = editingTask
        ? editingTask.executionTarget !== executionTarget
        : sandboxMode;
      const selectedWorkspace = workspace.trim();
      const workspaceChanged = editingTask !== null && selectedWorkspace !== savedWorkspace;
      let workspacePatch: { workspace?: string | null } = {};
      if (sandboxMode) {
        const hasNewSelection = editingTask === null && selectedWorkspace !== "";
        if (sandboxRepoCatalog.length > 0 && (workspaceChanged || hasNewSelection)) {
          workspacePatch = { workspace: selectedWorkspace || null };
        }
      } else if (hostId !== "" && selectedWorkspace !== "") {
        workspacePatch = { workspace: selectedWorkspace };
      }
      // A create states its retries to any server that has them, 0 for a trigger, which
      // has no Retries row; an edit sends them only when the row changed them.
      const sendsRetries = editingTask
        ? retriesShown && maxRetries !== (editingTask.maxRetries ?? 0)
        : retriesSupported;
      const input = {
        name: name.trim(),
        prompt: systemPrompt === null ? effectivePrompt.trim() : effectivePrompt,
        // An untouched schedule keeps its stored spelling, so the pending run isn't rescheduled.
        // An event trigger has none: the server keeps its own rule.
        rrule: eventsMode
          ? undefined
          : editingTask?.rrule && scheduleUnchanged
            ? editingTask.rrule
            : buildRRule(schedule),
        ...(eventsMode && eventTriggerChanged ? { triggerConfig: eventTriggerToSave } : {}),
        timezone,
        ...(maxCostUsd !== (editingTask?.maxCostUsd ?? null) ? { maxCostUsd } : {}),
        ...(sendsRetries ? { maxRetries: retriesShown ? maxRetries : 0 } : {}),
        ...(overlapShown && overlapMode !== (editingTask?.overlapMode ?? "allow")
          ? { overlapMode }
          : {}),
        // Only send changed policies; disabled servers accept clears only.
        ...(sendsPolicies ? { policies: policiesToSave } : {}),
        ...(executionTargetChanged ? { executionTarget } : {}),
        ...(worktreesSupported && baseBranch !== (editingTask?.baseBranch ?? null)
          ? { baseBranch }
          : {}),
        ...(notificationsSupported && notifications !== (editingTask?.notifications ?? true)
          ? { notifications }
          : {}),
        ...(!sandboxMode && hostId !== "" ? { hostId } : {}),
        ...workspacePatch,
        ...((editingTask?.sessionMode ?? "new") !== sessionMode ? { sessionMode } : {}),
        ...scheduledWorkflowInput(),
      };
      const projectInput = await projectChangeInput(
        // Saving over a deleted project clears it, matching the "No project" shown.
        effectiveProjectChoice ?? (savedProjectDeleted ? "" : null),
        pickedProjectId,
        savedProjectId,
        async (requestedName) => {
          const existing =
            projects.find((project) => project.name === requestedName) ??
            (await apiListProjects()).find((project) => project.name === requestedName);
          if (existing) return existing.id;
          const created = await apiCreateProject(requestedName).catch((creationError: unknown) =>
            projectAfterCreateConflict(requestedName, creationError),
          );
          setPickedProjectId(created.id);
          void queryClient.invalidateQueries({ queryKey: ["projects"] });
          return created.id;
        },
      );
      if (editingTask) {
        // Continued-session edits omit launch settings, except to clear a stored mode
        // the server refuses; new targets clear stale overrides.
        const overrides = reusesExistingSession
          ? editablePermissionMode(editingTask.permissionMode) !==
            (editingTask.permissionMode ?? "")
            ? { permissionMode: null }
            : {}
          : {
              ...(supportsModel || !originalTargetSelected
                ? {
                    modelOverride: pickedModel || null,
                    reasoningEffort: pickedEffort || null,
                  }
                : {}),
              ...(supportsPermission ? { permissionMode: effectivePermission || null } : {}),
              ...(mcpPickerShown && mcpServicesChanged ? { mcpServices: offeredMcpServices } : {}),
            };
        const updateInput = {
          ...input,
          // Keep the trigger's withheld rule.
          ...(editingTask.rrule === null ? { rrule: undefined } : {}),
          ...overrides,
          ...projectInput,
          ...(sessionMode === "continue" &&
          (startNewSession || triggerSourceSwitched) &&
          editingTask.sessionId !== null
            ? { sessionId: null }
            : {}),
          // Only on a real switch: sending the unchanged agent is a server-side
          // no-op, but omitting it keeps the PATCH honest about what changed.
          ...(agentChanged && effectiveAgentId !== null ? { agentId: effectiveAgentId } : {}),
        };
        // Retrying a mute that failed after a save doesn't save the same task again.
        const updated =
          savedTask !== null && changesNothing(updateInput, savedTask)
            ? savedTask
            : await updateMutation.mutateAsync({ id: editingTask.id, input: updateInput });
        // The session it keeps isn't started again, so the new setting reaches it here, as
        // Mute and Unmute in its menu do. Awaited, and owed until it lands: a failure keeps
        // the dialog open on the saved task, and Save retries it even once the switch
        // counts as unchanged.
        if (updated.sessionId && (input.notifications !== undefined || savedTask !== null)) {
          try {
            await setConversationMuted.mutateAsync({
              id: updated.sessionId,
              muted: updated.notifications === false,
            });
          } catch {
            if (isCurrentOpening()) setSavedTask(updated);
            throw new Error(KEPT_SESSION_MUTE_FAILED);
          }
        }
      } else {
        if (effectiveAgentId === null) return;
        const scheduleTemplateId = initialTrigger ? undefined : initialTemplateId;
        let templateId: AutomationTemplateId | undefined;
        if (isTemplateTriggerType(triggerType)) templateId = triggerType;
        else if (triggerType === "schedule") templateId = scheduleTemplateId;
        const created = await createMutation.mutateAsync({
          ...(templateId ? { templateId } : {}),
          ...input,
          ...projectInput,
          ...(fromSession ? { sourceSessionId: fromSession.id } : {}),
          agentId: effectiveAgentId,
          // Include an override only when the agent supports model/effort AND the
          // user picked a non-default value; an unselected control is omitted so
          // the create uses the agent's configured defaults.
          ...(supportsModel && pickedModel !== "" ? { modelOverride: pickedModel } : {}),
          ...(supportsModel && pickedEffort !== "" ? { reasoningEffort: pickedEffort } : {}),
          ...(supportsPermission && effectivePermission !== ""
            ? { permissionMode: effectivePermission }
            : {}),
          ...(mcpPickerShown && mcpServicesChanged ? { mcpServices: offeredMcpServices } : {}),
        });
        onCreated?.(created);
      }
      if (isCurrentOpening()) handleOpenChange(false);
    } catch (err) {
      if (!isCurrentOpening()) return;
      setError(
        err instanceof ScheduledTaskApiError
          ? err.message
          : err instanceof Error
            ? err.message
            : isEdit
              ? "Couldn't update the automation."
              : "Couldn't create the automation.",
      );
    } finally {
      if (isCurrentOpening()) setSubmitting(false);
    }
  }

  // Editing a trigger hides the top-row agent and permission pickers, so its polling
  // session's settings get their own fields.
  const pollingModelFields = (
    <ModelEffortFields
      model={displayedModel}
      effort={displayedEffort}
      // A continued polling session shows its live mode, like the top-row field.
      permissionMode={shownPermission}
      inheritedPermissionLabel={reusesExistingSession ? "Set by the session" : undefined}
      unlistedPermissionLabel={reusesExistingSession ? permissionLabel : undefined}
      settings={harnessSettings}
      disabled={curationPending || reusesExistingSession}
      idPrefix="task-polling"
      onModelChange={handleModelChange}
      onEffortChange={handleEffortChange}
      onPermissionModeChange={(mode) => {
        sourcePrefilledRef.current = true;
        setPickedPermission(mode);
        setPermissionPicked(true);
      }}
      onSelectOpenChange={handleSelectOpenChange}
    />
  );
  const workerFields = workerSettings !== null && (
    <TriggerWorkerSettingsFields
      value={workerSettings}
      settings={workerHarnessSettings}
      permissionModesSupported={sessionPermissionModesSupported}
      pollingPermissionMode={displayedPermission}
      taskSession={sendsToTaskSession}
      creating={creatingTriggerWorkers}
      followsPolling={creatingTriggerWorkers && newTriggerWorkerSettings === null}
      disabled={curationPending}
      onSelectOpenChange={handleSelectOpenChange}
      onChange={handleWorkerSettingsChange}
    />
  );
  if (open && watcher.restricted) return null;
  return (
    <Dialog open={open} onOpenChange={handleOpenChange}>
      <DialogContent
        onCloseAutoFocus={onCloseAutoFocus}
        className="flex max-h-[90vh] flex-col gap-0 overflow-hidden p-0 sm:max-w-[720px]"
        data-testid="create-scheduled-task-dialog"
        onOpenAutoFocus={(event) => {
          const title = document.getElementById("task-name");
          if (title) {
            event.preventDefault();
            title.focus();
          }
        }}
        // Keep a nested Select's dismiss (pick an option, OR click empty modal
        // body / trigger while it's open) from closing the whole Dialog. See
        // `guardDialogDismiss` — it covers both the popper-target path and the
        // Select-open + focus-outside path, and keeps typed input open on a
        // backdrop click. Escape still closes as normal.
        onPointerDownOutside={guardDialogDismiss}
        onInteractOutside={guardDialogDismiss}
        // Bubbles from every text field, including portalled picker searches.
        onInputCapture={() => {
          typedSinceOpenRef.current = true;
        }}
      >
        {/* The right padding keeps the bordered name field clear of the close button. */}
        <DialogHeader className="shrink-0 pt-5 pr-[4.5rem] pb-0 pl-6">
          <DialogTitle className="sr-only">
            {fromSession
              ? `New automation from “${fromSession.title || "this session"}”`
              : isEdit
                ? "Edit automation"
                : "New automation"}
          </DialogTitle>
          <Input
            id="task-name"
            value={name}
            placeholder="Name your automation"
            aria-label="Automation title"
            aria-required
            data-testid="task-name-input"
            className="h-9 px-3 font-heading text-[1.25em] font-[600] md:text-[1.25em]"
            onChange={(event) => setName(event.target.value)}
          />
          <DialogDescription className="sr-only">
            {triggerMode
              ? "Starts an agent session for each matching item."
              : isEdit
                ? "Update this recurring agent session."
                : "Runs an agent session on a recurring schedule."}
          </DialogDescription>
        </DialogHeader>

        <div
          className="flex min-h-0 flex-1 flex-col gap-5 overflow-y-auto px-6 py-5"
          data-testid="scheduled-task-dialog-body"
        >
          {startsFromSessionId !== null && (
            <StartsFromField
              sessionId={startsFromSessionId}
              title={fromSession ? fromSession.title : null}
              note={
                fromSession
                  ? "Each run starts with a copy of this session's history as of now."
                  : "Each run starts with a copy of this session's history."
              }
              onNavigate={() => handleOpenChange(false)}
              onSession={fromSession ? setSourceSnapshot : undefined}
            />
          )}
          <TooltipProvider skipDelayDuration={0}>
            <ScheduleFields
              timezone={timezone}
              onTimezoneChange={setTimezone}
              model={schedule}
              anchoredScheduling={anchoredScheduling}
              sessionMode={sessionMode}
              executionTarget={executionTarget}
              subhourSupported={subhourSupported}
              newSandboxSubhourSupported={newSandboxSubhourSupported}
              recurrenceUnsupported={scheduleUnsupported}
              allowPastEnd={allowPastEnd}
              onChange={setSchedule}
              onRecurrenceSelect={() => setScheduleUnsupported(false)}
              onSelectOpenChange={handleSelectOpenChange}
              embedded
            >
              {({ recurrenceFields, endingFields }) => (
                <div className="grid min-w-0 grid-cols-1 gap-3 sm:grid-cols-6">
                  {((!isEdit && !fromSession) ||
                    (editingTriggerSource !== null &&
                      editedTriggerSource !== null &&
                      triggersSupported)) && (
                    <div className="contents">
                      <div className="contents">
                        <Select
                          value={editedTriggerSource ?? triggerType}
                          onValueChange={(value) => {
                            if (editedTriggerSource !== null) {
                              handleEditTriggerSourceChange(value as TriggerSource);
                            } else {
                              handleTriggerTypeChange(value as AutomationTriggerType);
                            }
                          }}
                          onOpenChange={handleSelectOpenChange}
                          disabled={curationPending || mutationPending}
                          componentId="tasks.scheduled.trigger_type"
                        >
                          <Tooltip>
                            <TooltipTrigger asChild>
                              <span
                                className={`inline-flex w-full ${
                                  scheduleHidden ? "sm:col-span-6" : "sm:col-span-3"
                                }`}
                              >
                                <SelectTrigger
                                  id="task-trigger-type"
                                  aria-label="Trigger type"
                                  data-testid="task-trigger-type"
                                  className="h-9! w-full"
                                >
                                  <SelectValue />
                                </SelectTrigger>
                              </span>
                            </TooltipTrigger>
                            <TooltipContent>Trigger type</TooltipContent>
                          </Tooltip>
                          <SelectContent position="popper" align="start">
                            <PickerSectionHeader>Trigger type</PickerSectionHeader>
                            {(editedTriggerSource !== null
                              ? TRIGGER_SOURCES
                              : AUTOMATION_TRIGGER_TYPES.filter(
                                  (type) => type !== "omnigent_events" || eventTriggersSupported,
                                )
                            ).map((type) => (
                              <SelectItem
                                key={type}
                                value={type}
                                disabled={
                                  editedTriggerSource === null &&
                                  isTemplateTriggerType(type) &&
                                  !triggersSupported
                                }
                                data-testid={`task-trigger-type-${type}`}
                              >
                                <TriggerTypeOption type={type} />
                              </SelectItem>
                            ))}
                          </SelectContent>
                        </Select>
                        {!scheduleHidden && (
                          <Popover open={scheduleMenuOpen} onOpenChange={changeScheduleMenuOpen}>
                            <Tooltip>
                              <TooltipTrigger asChild>
                                <span className="inline-flex w-full sm:col-span-3">
                                  <PopoverTrigger asChild>
                                    <ComposerHarnessTrigger
                                      label="Schedule"
                                      model={scheduleSummary}
                                      icon={<ClockIcon className="size-4 shrink-0" />}
                                      className={`${AUTOMATION_CONTROL_TRIGGER_CLASS_NAME} w-full`}
                                      data-testid="task-schedule-trigger"
                                    />
                                  </PopoverTrigger>
                                </span>
                              </TooltipTrigger>
                              <TooltipContent>Schedule</TooltipContent>
                            </Tooltip>
                            <PopoverContent
                              align="end"
                              className="menu-surface w-[max(var(--radix-popover-trigger-width),20rem)] max-w-[calc(100vw-2rem)] gap-0 p-0 ring-0"
                              onPointerDownOutside={keepParentPopoverOpenForNestedMenu}
                              onFocusOutside={keepParentPopoverOpenOnFocus}
                              onInteractOutside={keepParentPopoverOpenForNestedMenu}
                            >
                              {recurrenceFields}
                              {scheduleUnsupported && (
                                <p className="px-4 pb-3 text-sm text-destructive" role="alert">
                                  This schedule can&apos;t be edited in this form yet. Choose a
                                  frequency to replace it.
                                </p>
                              )}
                              {unsupportedByScheduler && (
                                <p className="px-4 pb-3 text-sm text-destructive" role="alert">
                                  This server does not support custom schedules or occurrence
                                  limits. Choose a supported frequency to replace this schedule.
                                </p>
                              )}
                            </PopoverContent>
                          </Popover>
                        )}
                      </div>
                      {!isEdit && !curationPending && !triggersSupported && (
                        <p className="text-sm text-muted-foreground sm:col-span-6">
                          Integration triggers aren't available on this server.
                        </p>
                      )}
                      {triggerSourceSwitched &&
                        editingTriggerSource !== null &&
                        editedTriggerSource !== null && (
                          <p
                            className="text-sm text-muted-foreground sm:col-span-6"
                            data-testid="task-trigger-type-note"
                          >
                            Saving replaces the {triggerServiceName(editingTriggerSource)} trigger.
                            The next run starts a new polling session that watches{" "}
                            {triggerServiceName(editedTriggerSource)}.
                            {sendsToTaskSession && " Its first match starts a new task session."}
                          </p>
                        )}
                    </div>
                  )}
                  {eventsMode && (
                    <div className="sm:col-span-6">
                      <OmnigentEventTriggerFields
                        config={shownEventTrigger}
                        continuesSession={sessionMode === "continue"}
                        disabled={curationPending || mutationPending}
                        unavailable={eventTriggerFrozen}
                        onChange={setEventTrigger}
                      />
                    </div>
                  )}
                  <div className="sm:col-span-6">
                    {trigger !== null ? (
                      <TriggerTemplateFields
                        source={trigger}
                        fields={triggerFields}
                        onChange={setTriggerFields}
                        onSelectOpenChange={handleSelectOpenChange}
                        // Managed sandboxes provide their agents' integration tools.
                        toolsProvided={
                          sandboxMode &&
                          info !== "loading" &&
                          inferHostSshTarget({
                            name: "automation",
                            sandbox_provider: info.sandbox_provider,
                          }) !== null
                        }
                        taskSessionMode={triggerTaskSessionMode}
                        workflowField={workflowField}
                        instructionsAreDetails={workflowChoice !== null}
                        hideInstructions={!showsInstructions}
                        defaultInstructions={
                          !isEdit && factoryIntakePreset && !sourceSession && !workflowChoice
                            ? initialPrompt
                            : undefined
                        }
                        mcpService={triggerMcpNote}
                        instructionsMaxChars={messageBudget.instructionsMaxChars}
                        instructionsUpgradeHint={messageBudget.upgradeHint}
                      />
                    ) : (
                      <div ref={promptFieldsRef} className="flex flex-col gap-1.5">
                        {workflowField && (
                          <div className={showsInstructions ? "mb-3.5" : undefined}>
                            {workflowField}
                          </div>
                        )}
                        {showsInstructions && (
                          <>
                            {workflowChoice && (
                              <Label htmlFor="task-prompt">{WORKFLOW_DETAILS_LABEL}</Label>
                            )}
                            <Textarea
                              id="task-prompt"
                              aria-label={
                                workflowChoice
                                  ? undefined
                                  : startsFromSession
                                    ? "Additional instructions"
                                    : "Instructions"
                              }
                              value={prompt}
                              rows={5}
                              placeholder={
                                workflowChoice
                                  ? WORKFLOW_DETAILS_PLACEHOLDER
                                  : startsFromSession
                                    ? "Optional. For example: Use this week's data."
                                    : eventsMode
                                      ? "What should the agent do with the events?"
                                      : "What should the agent do each run?"
                              }
                              data-testid="task-prompt-input"
                              componentId="tasks.scheduled.prompt"
                              className="min-h-40 resize-y rounded-xl text-ui focus-visible:ring-0"
                              onChange={(e) => setPrompt(e.target.value)}
                            />
                            {systemPrompt !== null &&
                              splitTriggerPrompt(effectivePrompt).systemPrompt === null && (
                                <p role="status" className="text-sm text-warning">
                                  {prompt.trim() === ""
                                    ? "Instructions can't be empty."
                                    : "These edits change the template structure. After saving, the full text will appear as one prompt."}
                                </p>
                              )}
                          </>
                        )}
                      </div>
                    )}
                  </div>
                  {workflowKeepsTaskSession && (
                    <p
                      role="alert"
                      className="text-sm text-warning sm:col-span-6"
                      data-testid="task-workflow-task-session-note"
                    >
                      A workflow runs in a new session for each match, but this automation sends
                      every match to one task session. Remove the workflow to save it.
                    </p>
                  )}
                  {hiddenTriggerScheduleNeedsReplacement && (
                    <div
                      className="flex items-center justify-between gap-3 rounded-lg bg-muted/50 px-3 py-2 text-ui"
                      role="alert"
                      data-testid="task-trigger-schedule-replacement"
                    >
                      <p>
                        This automation&apos;s saved schedule isn&apos;t supported by the current
                        run setup.
                      </p>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        className="shrink-0"
                        onClick={() => {
                          setSchedule(compatibleTriggerSchedule);
                          setScheduleUnsupported(false);
                        }}
                      >
                        Use supported schedule
                      </Button>
                    </div>
                  )}
                  <div className="grid min-w-0 grid-cols-1 gap-3 sm:col-span-6 sm:grid-cols-6">
                    <Select
                      value={sandboxMode ? SANDBOX_HOST : hostId}
                      componentId="tasks.scheduled.host"
                      onValueChange={handleTargetChange}
                      onOpenChange={handleSelectOpenChange}
                    >
                      <Tooltip>
                        <TooltipTrigger asChild>
                          <span className="inline-flex w-full sm:col-span-2">
                            <SelectTrigger asChild hideIcon>
                              <ComposerHarnessTrigger
                                label="Run on"
                                model={runTargetLabel}
                                icon={
                                  sandboxMode ? (
                                    <BoxIcon className="size-4 shrink-0" />
                                  ) : (
                                    <MonitorIcon className="size-4 shrink-0" />
                                  )
                                }
                                className={`${AUTOMATION_CONTROL_TRIGGER_CLASS_NAME} w-full`}
                                data-testid="task-host-trigger"
                              />
                            </SelectTrigger>
                          </span>
                        </TooltipTrigger>
                        <TooltipContent>Run on</TooltipContent>
                      </Tooltip>
                      <SelectContent position="popper" align="end">
                        <PickerSectionHeader>Run on</PickerSectionHeader>
                        {(managedSandboxesEnabled || sandboxMode) && (
                          <SelectItem value={SANDBOX_HOST} data-testid="task-host-sandbox-option">
                            {sandboxLabel}
                          </SelectItem>
                        )}
                        {hostOptions.map((host) => (
                          <SelectItem key={host.host_id} value={host.host_id}>
                            {host.name} {host.status === "offline" ? "(offline)" : ""}
                          </SelectItem>
                        ))}
                      </SelectContent>
                    </Select>

                    {!editingWorkerSettings && (
                      <div className="sm:col-span-2" data-testid="task-agent-picker">
                        <AgentHarnessPicker
                          agentEntries={agentEntries}
                          harnessEntries={harnessEntries}
                          effectiveAgentId={effectiveAgentId}
                          agentLabel={agentLabel}
                          hasAgents={selectedAgent !== undefined || agentList.length > 0}
                          loading={curationPending}
                          curatedEntries={
                            curation.restrictToAgentNames.size > 0 ? agentList : undefined
                          }
                          host={sandboxMode ? undefined : badgeHost}
                          onSelectAgent={handleSelectAgent}
                          pendingAgent={null}
                          pendingAgentId="__unused_pending_agent__"
                          onSelectPending={() => {}}
                          onCreateCustomAgent={() => {}}
                          sandboxSelected={sandboxMode}
                          allowCreateCustomAgent={false}
                          open={agentMenuOpen}
                          onOpenChange={changeAgentMenuOpen}
                          dropdownModal={false}
                          contentClassName="w-80"
                          contentAlign="end"
                          triggerDetails={automationPickerDetails}
                          triggerIcon={
                            selectedAgent ? (
                              <span className="flex size-4 shrink-0 items-center justify-center">
                                <ComposerAgentIcon agent={selectedAgent} />
                              </span>
                            ) : null
                          }
                          selectedConfigContent={automationPickerConfig}
                          isEntryConfigurable={(agent) =>
                            !reusesExistingSession &&
                            (nativeAgentHasModelSettings(agent) ||
                              (agent.id === effectiveAgentId && supportsModel))
                          }
                          triggerClassName={`${AUTOMATION_CONTROL_TRIGGER_CLASS_NAME} w-full`}
                          triggerTooltip="Agent, model, and effort"
                        />
                      </div>
                    )}

                    {!editingWorkerSettings && permissionOptions.length > 0 && (
                      <Select
                        disabled={curationPending || reusesExistingSession}
                        value={permissionSelectValue}
                        componentId="tasks.scheduled.permission_mode"
                        valueHasNoPii
                        onValueChange={handlePermissionChange}
                        onOpenChange={handleSelectOpenChange}
                      >
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <span className="inline-flex w-full sm:col-span-2">
                              <SelectTrigger asChild hideIcon>
                                <ComposerHarnessTrigger
                                  label="Permissions"
                                  model={permissionLabel}
                                  icon={<ShieldCheckIcon className="size-4 shrink-0" />}
                                  className={`${AUTOMATION_CONTROL_TRIGGER_CLASS_NAME} w-full`}
                                  data-testid="task-permission-trigger"
                                />
                              </SelectTrigger>
                            </span>
                          </TooltipTrigger>
                          <TooltipContent>Permissions</TooltipContent>
                        </Tooltip>
                        <SelectContent position="popper" align="end">
                          <PickerSectionHeader>Permissions</PickerSectionHeader>
                          <SelectItem value={PERMISSION_SELECT_DEFAULT}>Default</SelectItem>
                          {permissionOptions.map((option) => (
                            <SelectItem key={option.value} value={option.value}>
                              {option.label}
                            </SelectItem>
                          ))}
                        </SelectContent>
                      </Select>
                    )}

                    {/* Outside Advanced settings: a new automation starts with policies to review. */}
                    {(policiesSupported || (savedPolicies?.length ?? 0) > 0) && (
                      <div className="sm:col-span-6" data-testid="task-policies-section">
                        {policiesSupported ? (
                          <AutomationPoliciesField
                            policies={shownPolicies}
                            onPoliciesChange={(next) => {
                              if (editingTask) {
                                setPolicies(next);
                                setPoliciesTouched(true);
                              } else {
                                setPolicyDraft((draft) =>
                                  changedPolicyDraft(defaultPolicies, draft, next),
                                );
                              }
                            }}
                            hint={
                              [
                                !editingTask && defaultPolicies.length > 0
                                  ? "A new automation starts with these. Remove one to lift its limits, or replace it to change them."
                                  : null,
                                unlistedServicesNote,
                              ]
                                .filter(Boolean)
                                .join(" ") || undefined
                            }
                          />
                        ) : (
                          <AutomationPoliciesClearField
                            policies={policies}
                            onClear={() => {
                              setPolicies([]);
                              setPoliciesTouched(true);
                            }}
                          />
                        )}
                      </div>
                    )}

                    {workspaceTrustDisclosure && workspaceTrustAgentName && (
                      <div className="min-w-0 sm:col-span-6">
                        <WorkspaceTrustNotice
                          layout="line"
                          disclosure={workspaceTrustDisclosure}
                          displayName={workspaceTrustAgentName}
                          testId="task-workspace-trust"
                          folderKey={workspaceTrustFolder}
                        />
                      </div>
                    )}

                    <Collapsible
                      open={advancedOpen}
                      onOpenChange={setAdvancedOpen}
                      className="sm:col-span-6"
                    >
                      <CollapsibleTrigger
                        className="group flex w-full cursor-pointer items-center justify-start gap-2 rounded-sm text-left text-ui font-medium outline-none hover:text-foreground focus-visible:ring-3 focus-visible:ring-ring/50"
                        data-testid="task-advanced-settings-trigger"
                      >
                        <span>
                          Advanced settings{" "}
                          <span className="font-normal text-muted-foreground">(optional)</span>
                        </span>
                        <ChevronRightIcon className="size-4 shrink-0 text-muted-foreground transition-transform duration-200 ease-out group-data-[state=open]:rotate-90" />
                      </CollapsibleTrigger>
                      <CollapsibleContent className="pt-3">
                        <div
                          className="divide-y divide-border"
                          data-testid="task-top-level-controls"
                        >
                          {trigger !== null && editingTask === null && (
                            <div
                              className="flex min-h-9 items-center justify-between gap-4 py-px"
                              data-testid="task-trigger-session-mode-field"
                            >
                              <span className="text-ui text-muted-foreground">
                                Session continuity
                              </span>
                              <DropdownMenu>
                                <DropdownMenuTrigger asChild>
                                  <ComposerHarnessTrigger
                                    label="Session continuity"
                                    model={
                                      triggerTaskSessionMode === "new"
                                        ? "New session for each match"
                                        : "One task session for all matches"
                                    }
                                    icon={<RefreshCwIcon className="size-4 shrink-0" />}
                                    className={AUTOMATION_ADVANCED_CONTROL_TRIGGER_CLASS_NAME}
                                    data-testid="task-trigger-session-mode"
                                  />
                                </DropdownMenuTrigger>
                                <DropdownMenuContent align="end" className="min-w-64">
                                  <DropdownMenuRadioGroup
                                    value={triggerTaskSessionMode}
                                    onValueChange={(value) =>
                                      setTriggerTaskSessionMode(value as TriggerTaskSessionMode)
                                    }
                                  >
                                    <DropdownMenuRadioItem value="new">
                                      New session for each match
                                    </DropdownMenuRadioItem>
                                    <DropdownMenuRadioItem
                                      value="continue"
                                      disabled={runsSavedWorkflow}
                                    >
                                      One task session for all matches
                                    </DropdownMenuRadioItem>
                                  </DropdownMenuRadioGroup>
                                </DropdownMenuContent>
                              </DropdownMenu>
                            </div>
                          )}
                          {/* A trigger keeps one session: the mode switch stays hidden, but an edit can restart it. */}
                          {sessionModesSupported &&
                            (trigger === null || isEdit) &&
                            !startsFromSession &&
                            (!editingTemplateTrigger || editingTask?.sessionId) && (
                              <div
                                className="flex min-h-9 items-center justify-between gap-4 py-px"
                                data-testid="task-session-mode-field"
                              >
                                <span className="text-ui text-muted-foreground">
                                  Session continuity
                                </span>
                                <DropdownMenu>
                                  <DropdownMenuTrigger asChild>
                                    <ComposerHarnessTrigger
                                      label="Session continuity"
                                      model={
                                        sessionMode === "new"
                                          ? "New session each run"
                                          : "Continue one session"
                                      }
                                      icon={<RefreshCwIcon className="size-4 shrink-0" />}
                                      className={AUTOMATION_ADVANCED_CONTROL_TRIGGER_CLASS_NAME}
                                      data-testid="task-session-mode-trigger"
                                    />
                                  </DropdownMenuTrigger>
                                  <DropdownMenuContent align="end" className="min-w-64">
                                    {!editingTemplateTrigger && (
                                      <DropdownMenuRadioGroup
                                        value={sessionMode}
                                        onValueChange={(value) =>
                                          setSessionMode(value as ScheduledTaskSessionMode)
                                        }
                                      >
                                        <DropdownMenuRadioItem value="new">
                                          New session each run
                                        </DropdownMenuRadioItem>
                                        <DropdownMenuRadioItem
                                          value="continue"
                                          disabled={workflowNeedsNewSessions}
                                        >
                                          Continue one session
                                        </DropdownMenuRadioItem>
                                      </DropdownMenuRadioGroup>
                                    )}
                                    {isEdit &&
                                      sessionMode === "continue" &&
                                      editingTask?.sessionId && (
                                        <>
                                          {!editingTemplateTrigger && <DropdownMenuSeparator />}
                                          <DropdownMenuCheckboxItem
                                            checked={startNewSession || triggerSourceSwitched}
                                            disabled={triggerSourceSwitched}
                                            onCheckedChange={(checked) =>
                                              setStartNewSession(checked === true)
                                            }
                                            onSelect={(event) => event.preventDefault()}
                                            data-testid="task-start-new-session"
                                          >
                                            Start a new session on the next run
                                          </DropdownMenuCheckboxItem>
                                        </>
                                      )}
                                  </DropdownMenuContent>
                                </DropdownMenu>
                              </div>
                            )}
                          {mcpPickerShown && (
                            <div className="py-px" data-testid="task-mcp-services-field">
                              <div className="flex min-h-9 items-center justify-between gap-4">
                                <span className="text-ui text-muted-foreground">MCP services</span>
                                <Popover
                                  open={mcpMenuOpen}
                                  onOpenChange={(next) => !mcpAuthorizing && setMcpMenuOpen(next)}
                                >
                                  <PopoverTrigger asChild>
                                    <ComposerHarnessTrigger
                                      label="MCP services"
                                      model={
                                        reusesExistingSession
                                          ? "Session's MCPs"
                                          : offeredMcpServices.length === 0
                                            ? "No MCPs"
                                            : `MCPs · ${offeredMcpServices.length}`
                                      }
                                      icon={
                                        <PlugIcon
                                          className={`size-4 shrink-0${
                                            mcpBlockedReason && !mcpCatalog.loading
                                              ? " text-amber-600 dark:text-amber-500"
                                              : ""
                                          }`}
                                        />
                                      }
                                      disabled={reusesExistingSession}
                                      title={
                                        reusesExistingSession
                                          ? "The continued session keeps its MCP services"
                                          : undefined
                                      }
                                      className={AUTOMATION_ADVANCED_CONTROL_TRIGGER_CLASS_NAME}
                                      data-testid="task-mcp-services-trigger"
                                    />
                                  </PopoverTrigger>
                                  <PopoverContent
                                    align="end"
                                    collisionPadding={12}
                                    onPointerDownOutside={keepParentPopoverOpenForNestedMenu}
                                    className="flex max-h-[var(--radix-popover-content-available-height)] w-72 max-w-[calc(100vw-2rem)] flex-col p-0"
                                    data-testid="task-mcp-services-menu"
                                  >
                                    <div className="shrink-0 border-b border-border px-3 py-2.5">
                                      <PickerSectionHeader>MCP services</PickerSectionHeader>
                                      <p className="mt-0.5 text-xs text-muted-foreground">
                                        Every run starts with these. Runs are unattended, so sign in
                                        to each one now.
                                      </p>
                                    </div>
                                    <McpRegistryPicker
                                      attached={mcpServices}
                                      onToggle={toggleMcpService}
                                      busy={mutationPending}
                                      onAuthorizingChange={setMcpAuthorizing}
                                      catalog={mcpCatalog}
                                    />
                                  </PopoverContent>
                                </Popover>
                              </div>
                              {mcpBlockedReason && !mcpCatalog.loading && (
                                <p
                                  role="alert"
                                  data-testid="task-mcp-services-blocked"
                                  className="pb-2 text-sm text-destructive"
                                >
                                  {mcpBlockedReason}
                                </p>
                              )}
                            </div>
                          )}

                          {!scheduleHidden && (isEdit || fromSession !== null) && (
                            <div className="flex min-h-9 items-center justify-between gap-4 py-px">
                              <span className="text-ui text-muted-foreground">Schedule</span>
                              <Popover
                                open={scheduleMenuOpen}
                                onOpenChange={changeScheduleMenuOpen}
                              >
                                <PopoverTrigger asChild>
                                  <ComposerHarnessTrigger
                                    label="Schedule"
                                    model={scheduleSummary}
                                    icon={<ClockIcon className="size-4 shrink-0" />}
                                    className={AUTOMATION_ADVANCED_CONTROL_TRIGGER_CLASS_NAME}
                                    data-testid="task-schedule-trigger"
                                  />
                                </PopoverTrigger>
                                <PopoverContent
                                  align="end"
                                  className="menu-surface w-[max(var(--radix-popover-trigger-width),20rem)] max-w-[calc(100vw-2rem)] gap-0 p-0 ring-0"
                                  onPointerDownOutside={keepParentPopoverOpenForNestedMenu}
                                  onFocusOutside={keepParentPopoverOpenOnFocus}
                                  onInteractOutside={keepParentPopoverOpenForNestedMenu}
                                >
                                  {recurrenceFields}
                                  {scheduleUnsupported && (
                                    <p className="px-4 pb-3 text-sm text-destructive" role="alert">
                                      This schedule can&apos;t be edited in this form yet. Choose a
                                      frequency to replace it.
                                    </p>
                                  )}
                                  {unsupportedByScheduler && (
                                    <p className="px-4 pb-3 text-sm text-destructive" role="alert">
                                      This server does not support custom schedules or occurrence
                                      limits. Choose a supported frequency to replace this schedule.
                                    </p>
                                  )}
                                </PopoverContent>
                              </Popover>
                            </div>
                          )}

                          {!scheduleHidden && (
                            <div className="flex min-h-9 items-center justify-between gap-4 py-px">
                              <span className="text-ui text-muted-foreground">Ends</span>
                              <DropdownMenu
                                modal={false}
                                open={endingMenuOpen}
                                onOpenChange={changeEndingMenuOpen}
                              >
                                <DropdownMenuTrigger asChild>
                                  <ComposerHarnessTrigger
                                    label="Ends"
                                    model={endingSummary}
                                    icon={<CalendarOffIcon className="size-4 shrink-0" />}
                                    className={AUTOMATION_ADVANCED_CONTROL_TRIGGER_CLASS_NAME}
                                    data-testid="task-ending-trigger"
                                  />
                                </DropdownMenuTrigger>
                                <DropdownMenuContent
                                  align="end"
                                  className="w-[max(var(--radix-dropdown-menu-trigger-width),20rem)] max-w-[calc(100vw-2rem)]"
                                  onPointerDownOutside={keepParentPopoverOpenForNestedMenu}
                                  onFocusOutside={keepParentPopoverOpenOnFocus}
                                  onInteractOutside={keepParentPopoverOpenForNestedMenu}
                                >
                                  {endingFields}
                                </DropdownMenuContent>
                              </DropdownMenu>
                            </div>
                          )}

                          {retriesShown && (
                            <AutomationRetryField
                              maxRetries={maxRetries}
                              onMaxRetriesChange={setMaxRetries}
                              triggerClassName={AUTOMATION_ADVANCED_CONTROL_TRIGGER_CLASS_NAME}
                            />
                          )}

                          {overlapShown && (
                            <AutomationOverlapField
                              overlapMode={overlapMode}
                              modes={overlapModes}
                              onChange={setOverlapMode}
                              triggerClassName={AUTOMATION_ADVANCED_CONTROL_TRIGGER_CLASS_NAME}
                            />
                          )}

                          {(!sandboxMode || sandboxRepoCatalog.length > 0) && (
                            <div className="flex min-h-9 items-center justify-between gap-4 py-px">
                              <span className="text-ui text-muted-foreground">
                                {sandboxMode ? "Repository" : "Workspace"}
                              </span>
                              <span className="flex min-w-0 items-center gap-1">
                                {sandboxMode ? (
                                  <Select
                                    value={sandboxWorkspace || PROVIDER_DEFAULT}
                                    onValueChange={(value) =>
                                      setWorkspace(value === PROVIDER_DEFAULT ? "" : value)
                                    }
                                    onOpenChange={handleSelectOpenChange}
                                    componentId="tasks.scheduled.sandbox_repository"
                                  >
                                    <SelectTrigger asChild hideIcon>
                                      <ComposerHarnessTrigger
                                        label="Repository"
                                        model={workspaceSummary}
                                        icon={<FolderOpenIcon className="size-4 shrink-0" />}
                                        className={AUTOMATION_ADVANCED_CONTROL_TRIGGER_CLASS_NAME}
                                        data-testid="task-sandbox-repository"
                                      />
                                    </SelectTrigger>
                                    <SelectContent position="popper" align="end">
                                      <SelectItem value={PROVIDER_DEFAULT}>
                                        Provider default
                                      </SelectItem>
                                      {savedSandboxWorkspace &&
                                        !sandboxRepoCatalog.some(
                                          (repo) => repo.url === savedSandboxWorkspace,
                                        ) && (
                                          <SelectItem value={savedSandboxWorkspace}>
                                            {savedSandboxWorkspace}
                                          </SelectItem>
                                        )}
                                      {sandboxRepoCatalog.map((repo) => (
                                        <SelectItem key={repo.url} value={repo.url}>
                                          {repo.name}
                                        </SelectItem>
                                      ))}
                                    </SelectContent>
                                  </Select>
                                ) : (
                                  <ComposerHarnessTrigger
                                    label="Workspace"
                                    model={workspaceSummary}
                                    icon={<FolderOpenIcon className="size-4 shrink-0" />}
                                    disabled={hostId === "" || workspaceHostOffline}
                                    className={AUTOMATION_ADVANCED_CONTROL_TRIGGER_CLASS_NAME}
                                    data-testid="task-workspace-trigger"
                                    onClick={() => setWorkspaceBrowserOpen(true)}
                                  />
                                )}
                                {workspaceTrustDisclosure && workspaceTrustAgentName && (
                                  <WorkspaceTrustNotice
                                    disclosure={workspaceTrustDisclosure}
                                    displayName={workspaceTrustAgentName}
                                    testId="task-workspace-trust-field"
                                    folderKey={workspaceTrustFolder}
                                  />
                                )}
                              </span>
                            </div>
                          )}

                          {!sandboxMode &&
                            workspace &&
                            worktreesSupported &&
                            (!isGitWorkspace && baseBranch !== null ? (
                              <div className="py-2 text-sm text-muted-foreground">
                                <p>Random worktree is enabled. {worktreeStatus}</p>
                                <Button
                                  type="button"
                                  variant="link"
                                  onClick={() => setBaseBranch(null)}
                                >
                                  Turn off random worktree
                                </Button>
                              </div>
                            ) : (
                              isGitWorkspace && (
                                <div className="space-y-2 py-2">
                                  <div className="flex items-center gap-2">
                                    <Checkbox
                                      id="task-random-worktree"
                                      checked={baseBranch !== null}
                                      onCheckedChange={(checked) =>
                                        setBaseBranch(
                                          checked === true ? RANDOM_WORKTREE_BASE_REF : null,
                                        )
                                      }
                                      componentId="tasks.scheduled.random_worktree"
                                    />
                                    <label
                                      htmlFor="task-random-worktree"
                                      className="cursor-pointer text-sm"
                                    >
                                      Random worktree
                                    </label>
                                  </div>
                                  <p className="text-sm text-muted-foreground">
                                    {sessionMode === "continue"
                                      ? "Creates a randomly named worktree from the repository’s current HEAD when starting a session. Later runs reuse it."
                                      : "Creates a fresh randomly named worktree from the repository’s current HEAD for each run."}
                                  </p>
                                </div>
                              )
                            ))}

                          {projectsSupported && (
                            <div
                              className="flex min-h-9 items-center justify-between gap-4 py-px"
                              data-testid="task-project-field"
                            >
                              <span className="text-ui text-muted-foreground">Project</span>
                              <DropdownMenu
                                open={projectMenuOpen}
                                onOpenChange={changeProjectMenuOpen}
                              >
                                <DropdownMenuTrigger asChild>
                                  <ComposerHarnessTrigger
                                    label="Project"
                                    model={unresolvedProjectLabel ?? (projectName || "No project")}
                                    icon={
                                      projectName !== "" || unresolvedProjectLabel !== null ? (
                                        <ProjectRowIcon icon={projectIcon} />
                                      ) : (
                                        <FolderIcon className="size-4 shrink-0" />
                                      )
                                    }
                                    className={AUTOMATION_ADVANCED_CONTROL_TRIGGER_CLASS_NAME}
                                    data-testid="task-project-trigger"
                                  />
                                </DropdownMenuTrigger>
                                <DropdownMenuContent align="end" className="min-w-56">
                                  {savedProjectUnresolved && !savedProjectDeleted && (
                                    <DropdownMenuItem
                                      className="px-2 py-1"
                                      onSelect={() => {
                                        setProjectChoice("");
                                        setPickedProjectId(null);
                                      }}
                                    >
                                      No project
                                    </DropdownMenuItem>
                                  )}
                                  <ProjectPicker
                                    currentProject={projectName || null}
                                    onCreate={(next) => {
                                      setProjectChoice(next);
                                      setPickedProjectId(null);
                                    }}
                                    onSelect={(next) => {
                                      setProjectChoice(next);
                                      setPickedProjectId(
                                        projects.find((project) => project.name === next)?.id ??
                                          null,
                                      );
                                    }}
                                  />
                                </DropdownMenuContent>
                              </DropdownMenu>
                            </div>
                          )}
                          {notificationsSupported && (
                            <div
                              className="flex min-h-9 items-center justify-between gap-4 py-px"
                              data-testid="task-notifications-field"
                            >
                              <label
                                htmlFor="task-notifications"
                                className="text-ui text-muted-foreground"
                              >
                                Notifications
                              </label>
                              <Tooltip>
                                <TooltipTrigger asChild>
                                  <span className="inline-flex pr-2.5">
                                    <Switch
                                      id="task-notifications"
                                      checked={notifications}
                                      onCheckedChange={setNotifications}
                                      aria-describedby="task-notifications-help"
                                      componentId="tasks.scheduled.notifications"
                                      data-testid="task-notifications"
                                    />
                                  </span>
                                </TooltipTrigger>
                                <TooltipContent className="max-w-xs">
                                  {AUTOMATION_NOTIFICATIONS_HELP}
                                </TooltipContent>
                              </Tooltip>
                              <span id="task-notifications-help" className="sr-only">
                                {AUTOMATION_NOTIFICATIONS_HELP}
                              </span>
                            </div>
                          )}
                          <div className="flex min-h-9 items-center justify-between gap-4 py-px">
                            <label
                              htmlFor="task-cost-limit"
                              className="text-ui text-muted-foreground"
                            >
                              Cost limit per run (USD)
                            </label>
                            <Tooltip>
                              <TooltipTrigger asChild>
                                <Input
                                  id="task-cost-limit"
                                  inputMode="decimal"
                                  placeholder="No limit"
                                  className="h-9! min-h-9! w-32 border-transparent py-2 pr-8 pl-2.5 text-right text-ui leading-5 font-normal shadow-none hover:bg-muted focus-visible:border-transparent focus-visible:bg-muted focus-visible:ring-0"
                                  value={costLimit}
                                  onChange={(event) => setCostLimit(event.target.value)}
                                  aria-invalid={costLimitInvalid}
                                  aria-describedby="task-cost-limit-help"
                                />
                              </TooltipTrigger>
                              <TooltipContent className="max-w-xs">
                                {AUTOMATION_COST_LIMIT_HELP}
                              </TooltipContent>
                            </Tooltip>
                            <span id="task-cost-limit-help" className="sr-only">
                              {AUTOMATION_COST_LIMIT_HELP}
                            </span>
                          </div>
                        </div>

                        <WorkspacePickerDialog
                          open={workspacePickerVisible}
                          onOpenChange={setWorkspaceBrowserOpen}
                          hostId={hostId}
                          initialPath={workspace}
                          onConfirm={(path) => {
                            if (path !== workspace) setBaseBranch(null);
                            setWorkspace(path);
                          }}
                        />

                        <div className="mt-3 space-y-2">
                          {costLimitInvalid && (
                            <p role="alert" className="text-sm text-destructive">
                              Enter a cost limit greater than zero, or leave it blank.
                            </p>
                          )}
                          {!sandboxMode && selectedHost?.status === "offline" && (
                            <p className="text-sm text-muted-foreground">
                              This host is offline. Runs fail until it reconnects.
                            </p>
                          )}
                          {sandboxMode && sandboxAutomationNotice && (
                            <p
                              className="text-sm text-muted-foreground"
                              data-testid="task-sandbox-automation-notice"
                            >
                              {sandboxAutomationNotice}
                            </p>
                          )}
                          {agentChanged && (
                            <p className="text-sm text-muted-foreground">
                              Future runs use {agentLabel}; past runs keep the agent they ran with.
                            </p>
                          )}
                          {workspaceWithoutHost && (
                            <p
                              className="flex items-center gap-1.5 text-sm text-destructive"
                              data-testid="workspace-without-host-error"
                            >
                              <TriangleAlertIcon className="size-3.5 shrink-0" />
                              Pick a host before pinning a workspace.
                            </p>
                          )}
                          {editingWorkerSettings && pollingBlockedReason && (
                            <p role="alert" className="text-sm text-destructive">
                              Polling session cannot start: {pollingBlockedReason}
                            </p>
                          )}
                          {editingWorkerSettings && workerSettings !== null && editingTask ? (
                            <>
                              {(harnessSettings.supportsModel ||
                                harnessSettings.permissions.length > 0) && (
                                <div
                                  className="space-y-3 rounded-xl border border-border p-3"
                                  data-testid="task-polling-settings"
                                >
                                  <SettingsGroupHeading>Polling session</SettingsGroupHeading>
                                  {pollingModelFields}
                                  <p className="text-sm text-muted-foreground">
                                    {reusesExistingSession
                                      ? "The current polling session keeps these. Check Start a new session on the next run to change them."
                                      : "The next run starts a new polling session with these."}
                                  </p>
                                </div>
                              )}
                              <div
                                className="space-y-3 rounded-xl border border-border p-3"
                                data-testid="task-matching-settings"
                              >
                                <SettingsGroupHeading>{workerGroupName}</SettingsGroupHeading>
                                <TriggerWorkerHarnessField
                                  value={workerSettings}
                                  pollingAgentId={editingTask.agentId}
                                  agents={agentList}
                                  selectedAgent={workerAgent}
                                  disabled={curationPending}
                                  onSelectOpenChange={handleSelectOpenChange}
                                  onChange={handleWorkerSettingsChange}
                                />
                                {workerFields}
                              </div>
                            </>
                          ) : editingWorkerSettings ? (
                            <p className="text-sm text-muted-foreground" role="status">
                              Worker controls are unavailable for these customized instructions.
                              Create this automation again from its template to configure matching
                              sessions.
                            </p>
                          ) : (
                            harnessSettings.blockedReason && (
                              <p
                                role="alert"
                                data-testid="task-harness-unsupported"
                                className="text-sm text-destructive"
                              >
                                {harnessSettings.blockedReason}
                              </p>
                            )
                          )}
                          {creatingTriggerWorkers &&
                            workerSettings !== null &&
                            (harnessSettings.supportsModel ||
                              harnessSettings.permissions.length > 0) && (
                              <div
                                className="space-y-3 rounded-xl border border-border p-3"
                                data-testid="task-matching-settings"
                              >
                                <SettingsGroupHeading>{workerGroupName}</SettingsGroupHeading>
                                <p className="text-sm text-muted-foreground">
                                  The agent, model, effort, and permissions above run the polling
                                  session, which checks for new matches. A lighter model keeps
                                  frequent checks cheaper.
                                </p>
                                {workerFields}
                              </div>
                            )}
                          {reusesExistingSession && (
                            <div
                              className="flex items-start gap-2 rounded-md border border-amber-500/30 bg-amber-500/5 px-3 py-2 text-sm text-foreground"
                              data-testid="task-session-settings-note"
                              role="status"
                            >
                              <TriangleAlertIcon className="mt-0.5 size-3.5 shrink-0 text-amber-600 dark:text-amber-400" />
                              <p>
                                This automation continues in an existing session, so its model,
                                effort, and permission mode are controlled by that session. Edit the
                                session directly to change them.
                                {editingTemplateTrigger && (
                                  <>
                                    {" "}
                                    {sendsToTaskSession
                                      ? "Trigger automations reuse a polling session, which sends each match to its task session."
                                      : "Trigger automations reuse a polling session even though each match starts a new worker."}{" "}
                                    {systemPrompt === null
                                      ? "To change the model or harness for future workers, edit the worker creation instructions in the prompt."
                                      : "To change the model or harness for future workers, create this automation again from its template."}{" "}
                                    {sendsToTaskSession &&
                                      "The current task session keeps its settings; archive it so the next match starts one with the new settings."}
                                  </>
                                )}
                              </p>
                            </div>
                          )}
                        </div>
                        {!isEdit &&
                          !curationPending &&
                          agents !== undefined &&
                          effectiveAgentId === null && (
                            <p role="alert" className="text-sm text-destructive">
                              No agents are available for this automation.
                            </p>
                          )}
                      </CollapsibleContent>
                    </Collapsible>
                  </div>
                </div>
              )}
            </ScheduleFields>
          </TooltipProvider>
          {error && (
            <div
              role="alert"
              data-testid="create-error"
              className="flex items-start gap-2 rounded-md border border-destructive/30 bg-destructive/5 px-3 py-2 text-sm text-destructive"
            >
              <TriangleAlertIcon className="mt-0.5 size-3.5 shrink-0" />
              <span>{error}</span>
            </div>
          )}
        </div>

        <DialogFooter className="mx-0 mb-0 shrink-0 rounded-none border-t-0 bg-transparent px-6 py-4 sm:justify-end">
          <Button
            variant="outline"
            onClick={() => handleOpenChange(false)}
            componentId="tasks.scheduled.cancel"
          >
            Cancel
          </Button>
          <DisabledActionTooltip
            reason={submitBlockedReason ?? undefined}
            label={isEdit ? "Save changes" : "Create"}
            className="flex-col sm:flex-row"
            delayDuration={0}
          >
            <Button
              onClick={handleSubmit}
              loading={mutationPending}
              disabled={!canSubmit}
              data-testid="create-scheduled-task-submit"
              componentId="tasks.scheduled.save"
            >
              {isEdit ? "Save changes" : "Create"}
            </Button>
          </DisabledActionTooltip>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/**
 * The session runs start from, linked. Reports the session's snapshot so the
 * dialog can start from its launch settings. Mounted only for a session-based
 * automation, so other dialogs need no session query.
 */
function StartsFromField({
  sessionId,
  title,
  note,
  onNavigate,
  onSession,
}: {
  sessionId: string;
  /** Known title; `null` reads it from the session snapshot. */
  title: string | null;
  note: string;
  onNavigate: () => void;
  onSession?: (session: Session) => void;
}) {
  const { session } = useSession(sessionId);
  useEffect(() => {
    if (session) onSession?.(session);
  }, [session, onSession]);
  const label = title || session?.title || "Untitled session";
  return (
    <div className="flex flex-col gap-1.5" data-testid="task-starts-from">
      <Label>Starts from</Label>
      <Link
        to={`/c/${encodeURIComponent(sessionId)}`}
        onClick={onNavigate}
        className="min-w-0 truncate text-ui text-primary underline underline-offset-2 hover:text-primary/80"
        data-testid="task-starts-from-link"
      >
        {label}
      </Link>
      <p className="text-sm text-muted-foreground">{note}</p>
    </div>
  );
}

/** Label for a saved project the list can't name yet; `null` once named or deleted. */
function unresolvedProjectText(
  unresolved: boolean,
  deleted: boolean,
  failed: boolean,
): string | null {
  if (!unresolved || deleted) return null;
  if (failed) return "Project unavailable";
  return "Loading…";
}

/**
 * The project field to send for a pick, and nothing when it is unchanged. An
 * existing project is sent by the id captured when it was picked; a typed name
 * creates a first-class project before the task is saved.
 */
async function projectChangeInput(
  choice: string | null,
  pickedId: string | null,
  savedProjectId: string | null,
  projectIdForName: (name: string) => Promise<string>,
): Promise<{ projectId?: string | null }> {
  if (choice === null) return {};
  if (choice === "") return savedProjectId !== null ? { projectId: null } : {};
  if (pickedId !== null) return pickedId === savedProjectId ? {} : { projectId: pickedId };
  return { projectId: await projectIdForName(choice) };
}

const TRIGGER_SCHEDULE_MODEL: ScheduleModel = {
  ...DEFAULT_SCHEDULE_MODEL,
  preset: "custom",
  customFreq: "minutely",
  interval: 10,
};

const HOURLY_SCHEDULE_MODEL: ScheduleModel = { ...DEFAULT_SCHEDULE_MODEL, preset: "hourly" };

function randomMinuteScheduleModel(): ScheduleModel {
  return { ...DEFAULT_SCHEDULE_MODEL, minute: Math.floor(Math.random() * 60) };
}

/** How an older task with no pinned host reads; the task detail page uses the same words. */
const UNPINNED_HOST_LABEL = "Most recently active host";

/** Run on for a host id the host list lacks: unpinned, or pinned to a host gone from the list. */
function unlistedHostLabel(
  hostId: string,
  hostsPending: boolean,
  hostsFailed: boolean,
  isEdit: boolean,
): string {
  if (hostId === "") return isEdit ? UNPINNED_HOST_LABEL : "Pick a host";
  if (hostsPending) return "Loading hosts…";
  return hostsFailed ? "Couldn't load hosts" : "Unavailable host";
}

/** Sentinel Select value for the "New Sandbox" option (execution_target=managed_sandbox). */
const SANDBOX_HOST = "__sandbox__";

// The nested-dropdown dismiss guard now lives in a dependency-free module so
// other dialogs (project settings) can reuse it without pulling this file's
// module graph. Re-exported here to keep existing imports and tests stable.
export { isBackdropOverlay, isInsidePopper, shouldGuardDialogDismiss };

/** Whether two MCP service lists name the same services, in any order. */
function sameServices(left: readonly string[], right: readonly string[]): boolean {
  return left.length === right.length && left.every((service) => right.includes(service));
}
