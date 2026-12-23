import {
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  useSyncExternalStore,
  type ReactNode,
} from "react";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { managedSandboxHostId } from "@/lib/managedSandboxHost";
import { useNavigate } from "@/lib/routing";
import { useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangleIcon,
  ChevronDownIcon,
  ChevronUpIcon,
  MonitorCloudIcon,
  GitBranchIcon,
  InfoIcon,
  MonitorIcon,
  TriangleAlertIcon,
} from "lucide-react";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectSeparator,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Button } from "@/components/ui/button";
import {
  SandboxProfilePicker,
  useSandboxProfileCatalog,
  type SandboxProfileSelection,
} from "@/components/SandboxProfilePicker";
import { SANDBOX_PROFILES_QUERY_KEY } from "@/lib/sandboxProfilesApi";
import { DisabledActionTooltip } from "@/components/DisabledActionTooltip";
import { useSessionActionRestrictions } from "@/hooks/useSessionActionRestrictions";
import { SESSION_ACTIONS_LOADING } from "@/lib/sessionCapabilities";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { fetchSessionRepositoryBranches, forkSession, launchRunner } from "@/lib/sessionsApi";
import { conversationRowFromSession, insertCreatedRowIntoCaches } from "@/lib/sessionListCache";
import { rememberForkSource } from "@/lib/forkSources";
import { useAvailableAgents, prefetchAvailableAgentDetails } from "@/hooks/useAvailableAgents";
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import { partitionAgentsByKind } from "@/lib/agentGrouping";
import { useSessionAgent } from "@/hooks/useAgents";
import { useSession } from "@/hooks/useSession";
import { useChildSessions } from "@/hooks/useChildSessions";
import type { NativeModelOption, Session } from "@/lib/types";
import { useHosts, useHostModelOptions, type Host } from "@/hooks/useHosts";
import { cursorBaseModelId } from "@/lib/cursorModelIds";
import {
  newSandboxModelOptions,
  noReachableModelsMessage,
  useNewSandboxModelCatalog,
} from "@/hooks/useNewSandboxModelCatalog";
import { markSandboxLaunch } from "@/hooks/useSandboxLaunchSelectionCheck";
import { getCurrentUserId } from "@/lib/identity";
import {
  nativeAgentHasCapability,
  nativeCodingAgentForAvailableAgent,
  nativeCodingAgentForSession,
} from "@/lib/nativeCodingAgents";
import {
  CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE,
  CLAUDE_NATIVE_PERMISSION_MODES,
  claudePermissionModeFromSession,
} from "@/lib/claudePermissionMode";
import {
  AGY_NATIVE_DEFAULT_SKIP_MODE,
  AGY_NATIVE_SKIP_MODES,
  AGY_NATIVE_SKIP_VALUE,
  CODEX_NATIVE_APPROVAL_MODES,
  CODEX_NATIVE_BYPASS_APPROVAL_OPTION,
  CODEX_NATIVE_BYPASS_APPROVAL_VALUE,
  CODEX_NATIVE_DEFAULT_APPROVAL_MODE,
  CURSOR_NATIVE_DEFAULT_EXEC_MODE,
  CURSOR_NATIVE_EXEC_MODES,
  type NativeHarnessMode,
} from "@/lib/nativeHarnessModes";
import {
  DescribedSelect,
  EFFORT_SELECT_NONE,
  MODEL_SELECT_DEFAULT,
  RoutingModelSelect,
  defaultModelLabel,
  nativeEffortOptions,
  nativeModelLabel,
} from "@/components/HarnessConfigControls";
import { useDirectorySessions } from "@/hooks/useDirectorySessions";
import { useRunnerHealthRegistration } from "@/hooks/RunnerHealthProvider";
import { useRecentWorkspaces } from "@/hooks/useRecentWorkspaces";
import { agentRootName, forkTargetCarriesHistory, harnessFamily } from "@/lib/forkHarness";
import { checkHostDirectory, hostDirectoryMissing } from "@/hooks/useHostFilesystem";
import { getCliServerUrl } from "@/lib/host";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { sandboxOptionLabel, sandboxProviderOptions } from "@/lib/capabilities";
import { sandboxHostChoice, sandboxHostChoiceProvider } from "@/lib/hostPreferences";
import type { LastSandboxRepo } from "@/lib/repoPreferences";
import {
  MAX_SANDBOX_REPOS,
  SANDBOX_WORKSPACE_LENGTH_MESSAGE,
  composeSandboxWorkspaces,
  isValidSandboxBranch,
  isValidSandboxRepoUrl,
  isValidSandboxWorkspaceLength,
  splitSandboxWorkspace,
} from "@/lib/sandboxRepositories";
import { SandboxRepositoryPicker } from "./SandboxRepositoryPicker";
import { resolveWorkspacePath, useResolvedHostHome } from "./WorkspacePicker";
import { WorkspacePickerDialog } from "./WorkspacePickerDialog";
import { WorkspacePathField } from "./WorkspacePathField";
import {
  attachClone,
  beginClone,
  cloneKey,
  detachClone,
  finishClone,
  pendingClone,
  subscribeClones,
  type CloneListener,
  type CloneRequest,
} from "./cloneRequests";
import {
  ConnectHostInstructions,
  SANDBOX_REPO_LABEL_KEY,
  normalizeWorkspacePath,
  sessionsSharingDirectory,
} from "./NewChatDialog";

// Select sentinel for "keep the source's agent" (Radix Select needs a
// non-empty value). When chosen, the fork omits agent_id and the server
// clones the source's agent.
const SAME_AS_SOURCE = "__same__";

// This dialog's pickers use the compact `text-sm` font (matching the Agent
// field), on both the trigger value and the open dropdown's options. Items set
// their own `text-ui`, so the option font is shrunk via a descendant selector
// on the dropdown content rather than plain inheritance.
const FORK_SELECT_ITEM_SM = "[&_[data-slot=select-item]]:text-sm";

/** Form fields that can block submit, mapped to the control a blocked click focuses. */
type ForkField = "host" | "agent" | "directory" | "sandboxRepo" | "sandboxProfile";
const FORK_FIELD_IDS: Record<ForkField, string> = {
  host: "fork-session-host",
  agent: "fork-session-agent",
  directory: "fork-session-directory",
  sandboxRepo: "fork-session-sandbox-repo-input",
  sandboxProfile: "fork-session-sandbox-profile",
};

function ForkFieldError({ message }: { message: string | null }) {
  if (message === null) return null;
  return (
    <p role="alert" className="text-sm text-destructive" data-testid="fork-session-field-error">
      {message}
    </p>
  );
}

function sandboxRepositoryHint(count: number): string {
  if (count === 0) return "No repositories selected. The fork starts in an empty workspace.";
  if (count === 1) {
    return "The agent starts in this repository. Remove it to start with an empty workspace.";
  }
  return "Repositories are cloned side by side. The agent starts in the directory containing them.";
}

/**
 * Compact host label for the Select item — mirrors NewChatDialog's
 * HostOption (which is private to that module).
 */
export function HostLabel({ host }: { host: Host }) {
  const isOnline = host.status === "online";
  return (
    <span className="flex items-center gap-2">
      {host.sandbox_provider || host.name.toLowerCase().includes("cloud") ? (
        <MonitorCloudIcon className="size-4 text-muted-foreground" />
      ) : (
        <MonitorIcon className="size-4 text-muted-foreground" />
      )}
      <span className={host.sandbox_provider ? "text-sm" : "font-mono text-sm"}>
        {host.sandbox_provider ? "Same sandbox" : host.name}
      </span>
      <span
        className={`inline-flex items-center gap-1 text-[10px] font-semibold uppercase tracking-wider ${
          isOnline ? "text-green-600" : "text-muted-foreground"
        }`}
      >
        <span
          className={`inline-block size-1.5 rounded-full ${isOnline ? "bg-green-500" : "bg-muted-foreground"}`}
        />
        {host.status}
      </span>
    </span>
  );
}

/**
 * Split a server-created worktree path into the repo it came from and
 * the worktree's directory name, or null when the path doesn't look
 * like one. The host creates worktrees as
 * ``<parent>/<repo>-worktrees/<branch-dir>`` siblings of the repo
 * (``branch-dir`` is the sanitized branch name), so
 * ``/Users/a/proj-worktrees/fix`` → repo ``/Users/a/proj``,
 * branchDir ``fix``.
 */
function splitWorktreePath(workspace: string): { repo: string; branchDir: string } | null {
  const slash = workspace.lastIndexOf("/");
  if (slash <= 0 || slash === workspace.length - 1) return null;
  const parent = workspace.slice(0, slash);
  if (!parent.endsWith("-worktrees")) return null;
  const repo = parent.slice(0, -"-worktrees".length);
  if (!repo.includes("/") || repo.endsWith("/")) return null;
  return { repo, branchDir: workspace.slice(slash + 1) };
}

/**
 * Prefill for the fork's title input. Mirrors the server's
 * `"Fork of <title>"` derivation when the source has a title; when it
 * doesn't, returns "" so submitting omits the title and the server
 * derives it (rather than inventing a client-side placeholder).
 */
function defaultForkTitle(sourceTitle: string | null | undefined): string {
  const trimmed = sourceTitle?.trim();
  return trimmed ? `Fork of ${trimmed}` : "";
}

/**
 * A run-config field row that matches the dialog's "Agent" field: a stacked
 * `text-sm` muted label above a full-width control. Deliberately NOT the
 * `ConfigRow` used inside the "Configure …" modal (bigger `text-ui` label +
 * side-by-side sub-description) — those rows would read visually inconsistent
 * next to the Agent select in this same form.
 */
function ForkConfigRow({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="flex flex-col gap-1.5">
      <span className="text-sm font-medium text-muted-foreground">{label}</span>
      {children}
    </div>
  );
}

/**
 * Ready-to-send run-config overrides from the fork dialog's pickers. An
 * undefined field is omitted from the fork request; the section reports the
 * whole value on every change so the form can read it back at submit.
 */
export interface ForkRunConfigValue {
  modelOverride?: string;
  reasoningEffort?: string;
  terminalLaunchArgs?: string[];
  /**
   * DANGEROUS codex full-bypass opt-in. Only emitted (as `true`) when the
   * user explicitly picks "Bypass approvals & sandbox" for a codex target;
   * the fork request carries it as `codex_bypass_sandbox` and the server
   * stamps the bypass label. Absent otherwise — the source's own bypass is
   * always dropped, so a fork is never silently armed.
   */
  codexBypassSandbox?: boolean;
}

export interface ForkRunConfigProps {
  targetHarness: string | null;
  targetAgent: Pick<AvailableAgent, "name" | "harness">;
  sourceSession: Session | null;
  sameFamilyAsSource: boolean;
  sameAgentAsSource: boolean;
  selectedHostId: string | null;
  modelCatalog?: {
    options: NativeModelOption[];
    loading: boolean;
    emptyReason?: string | null;
    /** The fork keeps the source's saved model whatever this list offers. */
    keepsSourceModel?: boolean;
  };
  modelCatalogKey?: string;
  /**
   * Names whose settings these are, for a form that keeps this mounted while its agent
   * changes; when it changes, every pick starts over on the new agent's own.
   */
  settingsKey?: string;
  remembered?: ForkRunConfigValue;
  onChange: (value: ForkRunConfigValue) => void;
  /** Reports whether the model to send still waits on the destination's catalog. */
  onModelPendingChange?: (pending: boolean) => void;
}

/**
 * The choices behind {@link ForkRunConfig}, whose parameters it takes, for a form that shows
 * them with its own controls: what each control offers, its value and how to change it.
 */
export function useForkRunConfig({
  targetHarness,
  targetAgent,
  sourceSession,
  sameFamilyAsSource,
  sameAgentAsSource,
  selectedHostId,
  modelCatalog,
  modelCatalogKey,
  settingsKey,
  remembered,
  onChange,
  onModelPendingChange,
}: ForkRunConfigProps) {
  const reportAll = remembered !== undefined;
  const hasPermission = nativeAgentHasCapability(targetAgent, "permissionMode");
  const hasApproval = nativeAgentHasCapability(targetAgent, "approvalMode");
  const hasCursor = nativeAgentHasCapability(targetAgent, "cursorMode");
  const hasAgySkip = nativeAgentHasCapability(targetAgent, "skipPermissions");
  const hasModelPicker = nativeAgentHasCapability(targetAgent, "modelPicker");
  // Codex resolves its own catalog, so it gets a model row even though it lacks
  // the modelPicker capability (mirrors the new-session dialog).
  const isCodex = targetHarness === "codex-native";
  const showModel = hasModelPicker || isCodex;

  // Live model catalog for the target harness on the picked host. Only the
  // native harnesses that expose a picker resolve a catalog; others pass a
  // harmless unused harness key with the query disabled.
  const catalogHarness = showModel && targetHarness ? targetHarness : "claude-native";
  const hostCatalog = useHostModelOptions(
    selectedHostId,
    catalogHarness,
    showModel && selectedHostId !== null && modelCatalog === undefined,
  );
  const catalogOptions = modelCatalog?.options ?? hostCatalog.data;
  const modelsLoading = modelCatalog?.loading ?? hostCatalog.isLoading;
  // Loaded, or failed once: retries keep the query pending but can't be waited on.
  const catalogSettled =
    !modelsLoading ||
    (modelCatalog === undefined && (hostCatalog.failureCount > 0 || hostCatalog.isError));
  const modelOptions = useMemo(
    () =>
      (catalogOptions ?? []).map((option) => ({
        ...option,
        displayName: option.displayName ?? option.id,
      })),
    [catalogOptions],
  );
  const modelSelectOptions = useMemo(
    () => modelOptions.map((m) => ({ id: m.id, label: nativeModelLabel(m) })),
    [modelOptions],
  );

  // Seed each picker: same-harness → the source's current value; switched →
  // the target harness's default. Recomputed when the target or seeding basis
  // changes so switching agents re-seeds correctly.
  const seededModel = useMemo(() => {
    // Seed the source's model only once the catalog confirms it: a model id
    // absent from the loaded options has no Select item to land on and would
    // blank the trigger. Until the catalog resolves, Default holds.
    const picked = remembered
      ? remembered.modelOverride
      : sameFamilyAsSource
        ? sourceSession?.modelOverride
        : null;
    if (!picked) return MODEL_SELECT_DEFAULT;
    if (modelOptions.some((m) => m.id === picked)) return picked;
    // Cursor lists base ids: show the source variant's base while the untouched row sends
    // nothing, so the fork still copies the exact variant.
    const base =
      !remembered && targetHarness === "cursor-native" ? cursorBaseModelId(picked) : null;
    return base && modelOptions.some((m) => m.id === base) ? base : MODEL_SELECT_DEFAULT;
  }, [remembered, sameFamilyAsSource, sourceSession, modelOptions, targetHarness]);
  const [model, setModel] = useState(seededModel);
  const effortOptions = useMemo(
    () =>
      nativeEffortOptions(
        targetHarness,
        modelOptions,
        model === MODEL_SELECT_DEFAULT ? null : model,
      ) ?? [],
    [targetHarness, modelOptions, model],
  );
  const showEffort = effortOptions.length > 0;
  const seededEffort = useMemo(() => {
    // Seed only an effort the picker can display; a source value outside the
    // selected model's vocabulary falls back to Default.
    const effort = remembered
      ? remembered.reasoningEffort
      : sameFamilyAsSource
        ? sourceSession?.reasoningEffort
        : null;
    return effort && effortOptions.some((e) => e.value === effort) ? effort : EFFORT_SELECT_NONE;
  }, [remembered, sameFamilyAsSource, sourceSession, effortOptions]);
  const seededPermission = useMemo(() => {
    if (remembered) {
      // Only a mode the picker still offers.
      const mode = claudePermissionModeFromSession(remembered);
      return mode && CLAUDE_NATIVE_PERMISSION_MODES.some((m) => m.value === mode)
        ? mode
        : CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE;
    }
    // Permission mode rides terminal_launch_args, which the backend copies
    // ONLY on a same-AGENT fork (copy_terminal_launch_args = not switching).
    // Seed on the same rule (not harness equality) so the displayed mode can't
    // diverge from what a same-harness/different-agent fork actually launches.
    if (sameAgentAsSource) {
      return (
        claudePermissionModeFromSession(sourceSession) ?? CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE
      );
    }
    return CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE;
  }, [remembered, sameAgentAsSource, sourceSession]);
  const seededModeValue = useMemo(() => {
    // Same as permission: launch args carry over only on a same-agent fork, so
    // seed the mode from the source only then; otherwise the harness's default.
    const source = remembered
      ? (remembered.terminalLaunchArgs ?? [])
      : sameAgentAsSource
        ? (sourceSession?.terminalLaunchArgs ?? [])
        : [];
    const table: NativeHarnessMode[] = hasApproval
      ? CODEX_NATIVE_APPROVAL_MODES
      : hasCursor
        ? CURSOR_NATIVE_EXEC_MODES
        : hasAgySkip
          ? AGY_NATIVE_SKIP_MODES
          : [];
    const dflt = hasApproval
      ? CODEX_NATIVE_DEFAULT_APPROVAL_MODE
      : hasCursor
        ? CURSOR_NATIVE_DEFAULT_EXEC_MODE
        : AGY_NATIVE_DEFAULT_SKIP_MODE;
    // Codex bypass rides a LABEL, not launch args, so match it first: a
    // same-agent fork of a bypass-armed codex source seeds the bypass option.
    // (The source label is still dropped server-side; re-selecting here is the
    // explicit opt-in that re-arms it — never automatic.)
    const bypassed = remembered
      ? remembered.codexBypassSandbox === true
      : sameAgentAsSource &&
        sourceSession?.labels?.["omnigent.codex_native.bypass_sandbox"] === "1";
    if (isCodex && bypassed) {
      return CODEX_NATIVE_BYPASS_APPROVAL_VALUE;
    }
    // Match the source's launch args against the mode table (longest args first
    // so "--mode plan" isn't shadowed by an empty-args default).
    const match = [...table]
      .sort((a, b) => b.args.length - a.args.length)
      .find((m) => m.args.length > 0 && m.args.every((arg) => source.includes(arg)));
    return match?.value ?? dflt;
  }, [remembered, isCodex, sameAgentAsSource, sourceSession, hasApproval, hasCursor, hasAgySkip]);

  const [effort, setEffort] = useState(seededEffort);
  const selectedEffort = effortOptions.some((option) => option.value === effort)
    ? effort
    : EFFORT_SELECT_NONE;
  const [permission, setPermission] = useState(seededPermission);
  const [mode, setMode] = useState(seededModeValue);

  // Which controls the user has chosen (a model pick also settles effort).
  // An UNTOUCHED control omits its field, so the fork request never carries it
  // and the server's inherit / reset-by-family path decides — which is exactly
  // the seeded meaning (same-harness → inherit the source; switch → the
  // target's default). This is what makes the section safe against the async
  // model catalog: a submit before `useHostModelOptions` resolves (or a source
  // model absent from the host's catalog) leaves the Model row on its "Default"
  // placeholder, but because it's untouched we send NOTHING rather than
  // `model_override: "default"` — so a fast clone can't silently reset the
  // source's model. Only a deliberate pick emits an explicit value (including
  // an explicit "Default", which then means clear-to-agent-default).
  const [touched, setTouched] = useState({
    model: false,
    effort: false,
    permission: false,
    mode: false,
  });
  // A pick dropped because the destination changed, until the user picks again.
  const [discardedPick, setDiscardedPick] = useState<string | null>(null);
  const changeModel = (v: string) => {
    const nextEfforts = nativeEffortOptions(
      targetHarness,
      modelOptions,
      v === MODEL_SELECT_DEFAULT ? null : v,
    );
    // Settle effort too, so a clone cannot inherit an effort the new model rejects.
    setTouched((t) => ({ ...t, model: true, effort: true }));
    setDiscardedPick(null);
    setModel(v);
    setEffort(
      nextEfforts?.some((option) => option.value === selectedEffort)
        ? selectedEffort
        : EFFORT_SELECT_NONE,
    );
  };
  const changeEffort = (v: string) => {
    setTouched((t) => ({ ...t, effort: true }));
    setEffort(v);
  };
  const changePermission = (v: string) => {
    setTouched((t) => ({ ...t, permission: true }));
    setPermission(v);
  };
  const changeMode = (v: string) => {
    setTouched((t) => ({ ...t, mode: true }));
    setMode(v);
  };

  // Another agent's settings: its picks start over here, while rendering, so nothing reports
  // the last agent's picks as this one's. The effort follows the model once it has settled.
  const [settingsOf, setSettingsOf] = useState(settingsKey);
  if (settingsOf !== settingsKey) {
    setSettingsOf(settingsKey);
    setTouched({ model: false, effort: false, permission: false, mode: false });
    setDiscardedPick(null);
    setModel(seededModel);
    setPermission(seededPermission);
    setMode(seededModeValue);
  }

  // A model picked from another destination's list, and the effort that goes
  // with it, starts over rather than naming a model this list may lack.
  const catalogKeyRef = useRef(modelCatalogKey);
  const pickRef = useRef({ touched: false, model: MODEL_SELECT_DEFAULT });
  useEffect(() => {
    pickRef.current = { touched: touched.model, model };
  }, [touched.model, model]);
  useEffect(() => {
    if (catalogKeyRef.current === modelCatalogKey) return;
    catalogKeyRef.current = modelCatalogKey;
    const pick = pickRef.current;
    setDiscardedPick(pick.touched && pick.model !== MODEL_SELECT_DEFAULT ? pick.model : null);
    setTouched((t) => ({ ...t, model: false, effort: false }));
  }, [modelCatalogKey]);
  // Shown as Default, but a same-agent fork would otherwise copy the source's model: the
  // pick from the last host, or the source's own model, isn't offered at the destination.
  // A host's or provider's list bounds the launched model; a saved-inference source keeps its own.
  const hostCatalogShown = modelCatalog === undefined;
  // Only Cursor's host catalog is checked here; other harnesses keep the server's carry.
  const cursorTarget = targetHarness === "cursor-native";
  // Cursor lists base ids, so a variant the source launched is offered when its base is.
  const catalogOffers = (id: string) =>
    modelOptions.some((m) => m.id === id || m.id === cursorBaseModelId(id));
  const catalogLacks = (id: string | null | undefined) =>
    catalogSettled && !!id && !catalogOffers(id);
  const carriesSourceModelAcross =
    cursorTarget &&
    !modelCatalog?.keepsSourceModel &&
    !remembered &&
    sameFamilyAsSource &&
    // A given catalog is a new sandbox's; otherwise the destination is the picked host.
    (!hostCatalogShown || (sourceSession?.hostId ?? null) !== selectedHostId) &&
    !!sourceSession?.modelOverride;
  const sourceModelOffHost = carriesSourceModelAcross && catalogLacks(sourceSession?.modelOverride);
  const reseededToDefault =
    model === MODEL_SELECT_DEFAULT &&
    ((cursorTarget && hostCatalogShown && catalogLacks(discardedPick)) || sourceModelOffHost);
  // Until the catalog settles, a submit can't tell Default from the model it would copy.
  const modelPending =
    showModel &&
    !touched.model &&
    !catalogSettled &&
    ((cursorTarget && hostCatalogShown && !!discardedPick) || carriesSourceModelAcross);
  useEffect(() => {
    onModelPendingChange?.(modelPending);
  }, [modelPending, onModelPendingChange]);
  useEffect(() => () => onModelPendingChange?.(false), [onModelPendingChange]);

  // Re-seed whenever the seeding basis changes (agent switch, source load), but
  // never clobber a control the user already touched — a catalog refetch that
  // recomputes `seededModel` must not overwrite a manual pick.
  useEffect(() => {
    if (!touched.model) setModel(seededModel);
  }, [seededModel, touched.model]);
  useEffect(() => {
    if (!touched.effort) setEffort(seededEffort);
  }, [seededEffort, touched.effort]);
  useEffect(() => {
    if (!touched.permission) setPermission(seededPermission);
  }, [seededPermission, touched.permission]);
  useEffect(() => {
    if (!touched.mode) setMode(seededModeValue);
  }, [seededModeValue, touched.mode]);
  // A pick the current host's catalog does not offer must not ride the fork
  // (e.g. after switching hosts). Once that catalog has resolved, fall back to
  // the explicit Default rather than letting the source model be inherited.
  useEffect(() => {
    if (!cursorTarget || !touched.model || modelsLoading || model === MODEL_SELECT_DEFAULT) return;
    if (!modelOptions.some((m) => m.id === model)) setModel(MODEL_SELECT_DEFAULT);
  }, [cursorTarget, touched.model, modelsLoading, model, modelOptions]);

  // Report the ready-to-send value on every change. Each field is included
  // ONLY when its control was touched (see `touched` above); an untouched
  // section therefore emits `{}` and the server inherits/resets as it would
  // for a fork that sent no run-config at all.
  useEffect(() => {
    const value: ForkRunConfigValue = {};
    if (showModel && (touched.model || reportAll)) {
      value.modelOverride = model === MODEL_SELECT_DEFAULT ? "default" : model;
    } else if (showModel && reseededToDefault) {
      value.modelOverride = "default";
    }
    if (touched.effort || (showEffort && reportAll)) {
      value.reasoningEffort = selectedEffort === EFFORT_SELECT_NONE ? "default" : selectedEffort;
    }
    if (hasPermission) {
      if (touched.permission || reportAll) {
        value.terminalLaunchArgs =
          permission === CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE
            ? []
            : ["--permission-mode", permission];
      }
    } else if (hasApproval && (touched.mode || reportAll)) {
      if (isCodex && mode === CODEX_NATIVE_BYPASS_APPROVAL_VALUE) {
        // Bypass is a LABEL, not launch args: clear any preset flags and set
        // the dedicated opt-in the server turns into the bypass label.
        value.terminalLaunchArgs = [];
        value.codexBypassSandbox = true;
      } else {
        value.terminalLaunchArgs =
          CODEX_NATIVE_APPROVAL_MODES.find((m) => m.value === mode)?.args ?? [];
      }
    } else if (hasCursor && (touched.mode || reportAll)) {
      value.terminalLaunchArgs = CURSOR_NATIVE_EXEC_MODES.find((m) => m.value === mode)?.args ?? [];
    } else if (hasAgySkip && (touched.mode || reportAll)) {
      value.terminalLaunchArgs = AGY_NATIVE_SKIP_MODES.find((m) => m.value === mode)?.args ?? [];
    }
    onChange(value);
  }, [
    showModel,
    showEffort,
    hasPermission,
    hasApproval,
    hasCursor,
    hasAgySkip,
    isCodex,
    model,
    reseededToDefault,
    selectedEffort,
    permission,
    mode,
    touched,
    reportAll,
    onChange,
  ]);

  return {
    /** Whether the target has any of these settings. */
    shown: showModel || hasPermission || hasApproval || hasCursor || hasAgySkip,
    showModel,
    showEffort,
    hasPermission,
    hasApproval,
    hasCursor,
    hasAgySkip,
    isCodex,
    model,
    changeModel,
    modelOptions,
    modelSelectOptions,
    modelsLoading,
    effortOptions,
    selectedEffort,
    changeEffort,
    permission,
    changePermission,
    mode,
    changeMode,
    // Codex offers the dangerous full bypass as a fourth option, as the new-session page
    // does; other approval harnesses list only the three presets.
    approvalOptions: isCodex
      ? [...CODEX_NATIVE_APPROVAL_MODES, CODEX_NATIVE_BYPASS_APPROVAL_OPTION]
      : CODEX_NATIVE_APPROVAL_MODES,
  };
}

/**
 * Model / effort / permission-mode pickers for a fork, mirroring the
 * new-session dialog's harness-config rows. Only rendered for a NATIVE target
 * harness (Claude Code / Codex / Pi / Cursor / Antigravity) — SDK and non-coding
 * targets have no per-session run knobs the fork can express.
 *
 * Seeding mirrors the two backend carry rules so the displayed value always
 * matches what the fork will do: model/effort seed from the source when the
 * target is in the same PROVIDER FAMILY (`sameFamilyAsSource`), and the
 * permission/approval/mode pickers seed from the source only on a same-AGENT
 * fork (`sameAgentAsSource`); otherwise each seeds the target's default. See
 * the parent for how those two flags are derived from the backend's
 * `copy_model_settings` / `copy_terminal_launch_args` gates. The Run workflow
 * dialog passes no source, so every picker starts on its default there.
 *
 * Emission is opt-in per control: a field is sent when the user changes that
 * control; choosing a model also settles its effort. An untouched control omits
 * its field, so the fork request carries nothing for it and the server's own
 * inherit / reset-by-family path decides — which is exactly the seeded meaning.
 * This is what keeps the section honest against the async model catalog: a
 * submit before the catalog resolves can't emit a spurious `model_override`.
 *
 * @param targetHarness - Effective target harness key (e.g. "claude-native"),
 *   or null for a non-native target (the section renders nothing).
 * @param targetAgent - The `{ name, harness }` the fork will bind, for
 *   capability detection.
 * @param sourceSession - Source session, read to seed the pickers.
 * @param sameFamilyAsSource - Whether the fork keeps the source's harness
 *   family; seeds model + effort (which the backend carries within a family).
 * @param sameAgentAsSource - Whether the fork keeps the source's exact agent;
 *   seeds the launch-arg pickers (permission / approval / mode), which the
 *   backend carries only on a same-agent fork.
 * @param selectedHostId - Host whose model catalog feeds the model picker; null
 *   leaves it on Default until a host is chosen.
 * @param modelCatalog - Models to offer instead of the host's, e.g. a new
 *   sandbox's, and why none are listed; omitted to list the selected host's.
 * @param modelCatalogKey - Where the model list comes from; when it changes,
 *   the model and effort picks start over.
 * @param remembered - Settings to start on in place of the source's, e.g. the
 *   last ones used for a new session. With it, every shown control reports its
 *   value, changed or not: a new session has no source to inherit from.
 * @param onChange - Reports the ready-to-send value on every change.
 */
export function ForkRunConfig(props: ForkRunConfigProps) {
  const { targetHarness, selectedHostId, modelCatalog } = props;
  const {
    shown,
    showModel,
    showEffort,
    hasPermission,
    hasApproval,
    hasCursor,
    hasAgySkip,
    isCodex,
    model,
    changeModel,
    modelOptions,
    modelSelectOptions,
    modelsLoading,
    effortOptions,
    selectedEffort,
    changeEffort,
    permission,
    changePermission,
    mode,
    changeMode,
    approvalOptions,
  } = useForkRunConfig(props);

  if (targetHarness === null || !shown) return null;

  return (
    <div className="flex flex-col gap-4" data-testid="fork-session-run-config">
      {showModel && (
        <ForkConfigRow label="Model">
          <RoutingModelSelect
            value={model}
            onValueChange={changeModel}
            offerSmartRouting={false}
            testId="fork-session-config-model"
            models={modelSelectOptions}
            defaultLabel={defaultModelLabel(modelOptions)}
            triggerClassName="text-sm"
            contentClassName={FORK_SELECT_ITEM_SM}
            componentId="fork_session.config.model"
          >
            {modelsLoading && (
              <div className="px-2.5 py-1 text-sm text-muted-foreground">Loading models…</div>
            )}
            {!modelsLoading && modelOptions.length === 0 && (
              <div className="px-2.5 py-1 text-sm text-muted-foreground">
                {modelCatalog?.emptyReason ??
                  (selectedHostId === null && modelCatalog === undefined
                    ? "Select a host to list models"
                    : "Models unavailable")}
              </div>
            )}
          </RoutingModelSelect>
        </ForkConfigRow>
      )}

      {showEffort && (
        <ForkConfigRow label="Effort">
          <Select
            value={selectedEffort}
            onValueChange={changeEffort}
            componentId="fork_session.config.effort"
            valueHasNoPii
          >
            <SelectTrigger
              className="w-full cursor-pointer text-sm"
              data-testid="fork-session-config-effort"
              aria-label="Reasoning effort"
            >
              <SelectValue />
            </SelectTrigger>
            <SelectContent position="popper" align="start" className={FORK_SELECT_ITEM_SM}>
              <SelectItem value={EFFORT_SELECT_NONE}>Default</SelectItem>
              {effortOptions.map((e) => (
                <SelectItem key={e.value} value={e.value}>
                  {e.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </ForkConfigRow>
      )}

      {hasPermission && (
        <ForkConfigRow label="Permissions">
          <DescribedSelect
            value={permission}
            onValueChange={changePermission}
            options={CLAUDE_NATIVE_PERMISSION_MODES}
            testId="fork-session-config-permission"
            ariaLabel="Permissions"
            triggerClassName="text-sm"
            contentClassName={FORK_SELECT_ITEM_SM}
            componentId="fork_session.config.permission"
          />
        </ForkConfigRow>
      )}

      {hasApproval && (
        <>
          <ForkConfigRow label="Approval">
            <DescribedSelect
              value={mode}
              onValueChange={changeMode}
              // Selecting the bypass arms it on the fork (a fresh, deliberate opt-in —
              // the source's is always dropped).
              options={approvalOptions}
              testId="fork-session-config-approval"
              ariaLabel="Approval"
              triggerClassName="text-sm"
              contentClassName={FORK_SELECT_ITEM_SM}
              componentId="fork_session.config.approval"
            />
          </ForkConfigRow>
          {isCodex && mode === CODEX_NATIVE_BYPASS_APPROVAL_VALUE && (
            <div
              role="alert"
              data-testid="fork-session-codex-bypass-banner"
              className="flex items-start gap-1.5 rounded-md border border-destructive bg-destructive/10 px-2 py-1.5 text-xs font-medium leading-relaxed text-destructive"
            >
              <TriangleAlertIcon className="mt-0.5 size-3.5 shrink-0" />
              <span>
                Danger: this fork runs Codex with approvals and the command sandbox disabled. It can
                edit any file and run any command without asking.
              </span>
            </div>
          )}
        </>
      )}

      {hasCursor && (
        <ForkConfigRow label="Mode">
          <DescribedSelect
            value={mode}
            onValueChange={changeMode}
            options={CURSOR_NATIVE_EXEC_MODES}
            testId="fork-session-config-cursor-mode"
            ariaLabel="Mode"
            triggerClassName="text-sm"
            contentClassName={FORK_SELECT_ITEM_SM}
            componentId="fork_session.config.cursor_mode"
          />
        </ForkConfigRow>
      )}

      {hasAgySkip && (
        <>
          <ForkConfigRow label="Permissions">
            <DescribedSelect
              value={mode}
              onValueChange={changeMode}
              options={AGY_NATIVE_SKIP_MODES}
              testId="fork-session-config-agy-skip"
              ariaLabel="Permissions"
              triggerClassName="text-sm"
              contentClassName={FORK_SELECT_ITEM_SM}
              componentId="fork_session.config.permission"
            />
          </ForkConfigRow>
          {mode === AGY_NATIVE_SKIP_VALUE && (
            <div
              role="alert"
              data-testid="fork-session-agy-skip-banner"
              className="flex items-start gap-1.5 rounded-md border border-destructive bg-destructive/10 px-2 py-1.5 text-xs font-medium leading-relaxed text-destructive"
            >
              <TriangleAlertIcon className="mt-0.5 size-3.5 shrink-0" />
              <span>
                Danger: this session runs Antigravity with all tool permission prompts disabled. It
                can edit any file and run any command without asking.
              </span>
            </div>
          )}
        </>
      )}
    </div>
  );
}

/**
 * Clone/fork form — the single "fork + start" implementation, embedded
 * by {@link ForkSessionDialog} (the header-menu Clone dialog) and by the
 * ReconnectSessionDialog's Clone tab. Renders the scrollable field stack
 * plus its own footer (Cancel / Clone); the host dialog provides the
 * surrounding `DialogContent` and header.
 *
 * Forks the active (top-level) session via ``POST /v1/sessions/{id}/fork``
 * (the server deep-copies the transcript and clones the agent into a fresh
 * session owned by the caller; comments and permissions are NOT copied and
 * future messages don't mutate the source). For a *coding* source (one with
 * a working directory), the form also picks where the clone runs. Two
 * targets:
 *
 *  • A connected **host** — pick a directory and optional git worktree; the
 *    form binds the fork to a runner via ``launchRunner``
 *    (``POST /v1/hosts/{id}/runners``) after the fork call returns.
 *  • A server-provisioned **sandbox**, offered when ``/v1/info`` reports
 *    ``managed_sandboxes_enabled`` — the fork itself carries
 *    ``host_type: "managed"`` and the server provisions the host in the
 *    background, so no ``launchRunner`` follows. Its workspace is a
 *    repository the server clones into the sandbox, prefilled from the
 *    source's own when the source was a sandbox session.
 *
 * For a non-coding source there is no directory to pick, so it forks with
 * just name + agent.
 *
 * Before creating anything, a host fork pre-flights the picked directory
 * against the host (it must exist and be listable) — the launch below is
 * detached, so a bad path would otherwise produce a clone that silently
 * never starts. A sandbox fork has nothing to pre-flight; the server
 * creates the workspace. After that, the fork call is the only thing the
 * form awaits: on success it closes and
 * navigates into the clone IMMEDIATELY, and (for a coding source) fires the
 * runner launch in the background. Holding the dialog through the launch
 * blocks for as long as a worktree create takes (up to minutes) and hangs
 * forever on a dropped response, so the launch is detached. If it fails the
 * clone stays unbound and the user retries the bind via the session page's
 * directory picker (ChatPage's existing unbound-fork path). A fork-call
 * failure (nothing created) surfaces inline and the inputs stay editable for
 * a straight resubmit.
 *
 * Host/dir prefill from the *source*: its host is the default (when online)
 * and its workspace the default directory. When the source ran in a
 * server-created worktree, the prefill is instead the ORIGINAL repo as the
 * directory plus the source branch in the worktree field; submitted
 * untouched, the clone binds to the source's existing worktree directory
 * (renaming the branch creates a fresh worktree, automatically based off
 * the source branch). The Fork button greys out until a valid
 * online host + directory are chosen (no CLI fallback); clicking it
 * meanwhile reveals and focuses the missing field.
 *
 * All form state lives here, inside the dialog content, so closing the
 * dialog unmounts the form and resets it — no manual reset needed.
 *
 * @param sourceSessionId - Session being forked.
 * @param sourceTitle - Source title, used to prefill the fork's name.
 * @param sourceWorkspace - Source workspace; presence marks a coding source
 *   (shows the host/dir fields) and seeds the directory default.
 * @param sourceHostId - Source host; default host when it is online.
 * @param sourceGitBranch - Source git branch; drives the worktree prefill
 *   and the base ref for a renamed worktree branch.
 * @param upToResponseId - Truncation point for a "fork from here": the
 *   fork copies history only up to and including this response. `null` /
 *   omitted forks the full history.
 * @param visible - Whether the user can see this form. While hidden, a
 *   running clone continues and a toast reports it (see `cloneRequests`).
 * @param onClose - Closes the host dialog (Cancel, and after a
 *   successful fork).
 */
export function ForkSessionForm(props: Parameters<typeof SupportedForkSessionForm>[0]) {
  const { forkDisabledReason } = useSessionActionRestrictions(props.sourceSessionId, {
    hostId: props.sourceHostId,
  });
  if (forkDisabledReason) {
    const loading = forkDisabledReason === SESSION_ACTIONS_LOADING;
    return (
      <>
        <p
          role="status"
          className="text-sm text-muted-foreground"
          data-testid="fork-session-unavailable"
        >
          {forkDisabledReason}
        </p>
        <DialogFooter>
          <Button variant="ghost" onClick={props.onClose}>
            Cancel
          </Button>
          {!loading && (
            <DisabledActionTooltip reason={forkDisabledReason} label="Clone session">
              <Button data-testid="fork-session-submit" disabled>
                {props.workspaceRecovery
                  ? "Continue"
                  : props.sourceWorkspace
                    ? "Clone & start"
                    : "Clone"}
              </Button>
            </DisabledActionTooltip>
          )}
        </DialogFooter>
      </>
    );
  }
  return <SupportedForkSessionForm {...props} />;
}

function SupportedForkSessionForm({
  sourceSessionId,
  sourceTitle,
  sourceWorkspace,
  sourceHostId,
  sourceGitBranch,
  upToResponseId,
  workspaceRecovery = false,
  visible,
  onClose,
}: {
  sourceSessionId: string;
  sourceTitle?: string | null;
  sourceWorkspace?: string | null;
  sourceHostId?: string | null;
  sourceGitBranch?: string | null;
  upToResponseId?: string | null;
  workspaceRecovery?: boolean;
  visible: boolean;
  onClose: () => void;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const formRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    // Replacing a focused capability-loading placeholder must not strand focus on the body.
    if (document.activeElement === document.body) {
      formRef.current
        ?.querySelector<HTMLElement>("button:not(:disabled), input:not(:disabled)")
        ?.focus();
    }
  }, []);
  // Name is optional — left blank, the server derives "Fork of <source
  // title>" (shown as the input's placeholder). So the field starts empty.
  const [title, setTitle] = useState("");
  // Safari confirms an IME candidate with an Enter that isn't flagged as
  // composing, so track composition like the chat composer does.
  const isComposingRef = useRef(false);
  const [agentChoice, setAgentChoice] = useState<string>(SAME_AS_SOURCE);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // `submitting` covers the directory pre-flight; `request` the clone after it.
  const requestKey = cloneKey(sourceSessionId, upToResponseId, workspaceRecovery);
  const request = useSyncExternalStore(subscribeClones, () => pendingClone(requestKey));
  const busy = submitting || request !== undefined;
  // Read through a ref so a clone that settles later closes with the latest host callback.
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const [listener] = useState<CloneListener>(() => ({
    onSuccess: (forkId) => {
      onCloseRef.current();
      navigate(`/c/${forkId}`);
    },
    onError: setError,
  }));
  useLayoutEffect(() => {
    if (!visible || request === undefined) return;
    attachClone(request, listener);
    return () => detachClone(request);
  }, [visible, request, listener]);
  // Hiding the form cancels a pre-flight for good, even if it's shown again.
  const preflight = useRef({ cancelled: false });
  useLayoutEffect(
    () => () => {
      preflight.current.cancelled = true;
    },
    [visible],
  );
  // Ready-to-send model/effort/permission overrides from the run-config
  // section. Empty until that section (rendered only for a native target)
  // reports its seeded value.
  const [runConfig, setRunConfig] = useState<ForkRunConfigValue>({});
  const [runConfigModelPending, setRunConfigModelPending] = useState(false);
  // Working directory + git worktree live behind "Advanced settings",
  // collapsed by default (they prefill sensibly from the source, so the
  // common "clone & start in the same place" path needs no input).
  const [showAdvanced, setShowAdvanced] = useState(false);
  // One-shot guards for the source-host directory and sandbox repository
  // prefills, so clearing either field sticks instead of springing back.
  const dirSeededRef = useRef(false);
  const sandboxRepoSeededRef = useRef(false);
  // Set by a blocked submit: reveals the blocking field's inline error.
  const [showErrors, setShowErrors] = useState(false);
  const [focusField, setFocusField] = useState<ForkField | null>(null);

  // A coding source ran in a working directory; only then does the fork
  // need a host + directory to start. A non-coding source forks with just
  // name + agent (no directory to pick).
  const isCodingSource = workspaceRecovery || Boolean(sourceWorkspace);

  // Host/dir/worktree state — only meaningful for a coding source.
  const [selectedHostId, setSelectedHostId] = useState<string | null>(null);
  const [workspace, setWorkspace] = useState("");
  const [branchName, setBranchName] = useState("");
  const [browsing, setBrowsing] = useState(false);
  // True when the user picked a server-provisioned sandbox instead of a
  // connected host — the fork then carries host_type "managed" and the
  // server provisions its compute, so no launchRunner call follows.
  const [sandboxSelected, setSandboxSelected] = useState(false);
  // Provider the sandbox pick launches on; null for a server that names none.
  const [sandboxProvider, setSandboxProvider] = useState<string | null>(null);
  const [sandboxProfile, setSandboxProfile] = useState<SandboxProfileSelection | null>(null);
  const profileEdited = useRef(false);
  const [sandboxRepos, setSandboxRepos] = useState<LastSandboxRepo[]>([]);
  const [sandboxBranchNotes, setSandboxBranchNotes] = useState<Record<string, string>>({});
  const [sandboxBranchesChecked, setSandboxBranchesChecked] = useState(false);
  const editedSandboxReposRef = useRef(new Set<string>());
  const [pendingRepoUrl, setPendingRepoUrl] = useState("");
  // Whether the "connect another host" CLI hint is expanded (only shown when
  // at least one host is online; otherwise the instructions render directly).
  const [showConnect, setShowConnect] = useState(false);

  // Built-in agents to switch to. The source session's bound agent gives
  // us its harness so we can offer only the targets that preserve
  // conversation history. (The form only mounts while its dialog is open,
  // so no extra enabled-gating on visibility is needed.)
  const { data: agents } = useAvailableAgents({ enabled: true });
  const { data: sourceAgent } = useSessionAgent(sourceSessionId);

  const info = useServerInfo();
  const reusableSourceHostId =
    info !== "loading" && info.sibling_sessions ? sourceHostId : undefined;
  // Hosts for the picker — only for a coding source (a non-coding fork
  // never shows the host field). Reuse the source sandbox only when the server
  // advertises the shared-sandbox lifecycle that makes it safe.
  const { data: hosts } = useHosts({
    enabled: isCodingSource,
    sourceHostId: reusableSourceHostId,
  });
  const allHosts = hosts ?? [];
  const onlineHosts = useMemo(() => (hosts ?? []).filter((h) => h.status === "online"), [hosts]);
  const offlineHosts = useMemo(() => (hosts ?? []).filter((h) => h.status === "offline"), [hosts]);
  const sourceHostOnline = onlineHosts.some((h) => h.host_id === sourceHostId);
  // Pickers omit sandbox hosts, so read the source's provider from the full
  // list (the query the action-restrictions lookup already shares).
  const { data: hostsWithSandboxes, isLoading: sourceHostLoading } = useHosts({
    includeSandbox: true,
    enabled: isCodingSource && Boolean(sourceHostId),
  });
  const sourceSandboxProvider =
    hostsWithSandboxes?.find((h) => h.host_id === sourceHostId)?.sandbox_provider ?? null;
  const serverUrl = getCliServerUrl();

  // Gates the sandbox rows in the host picker: only servers whose sandbox
  // config can actually serve a managed launch advertise it. "loading"
  // fails closed (rows hidden) until the boot probe resolves. Same gate
  // NewChatDialog uses for its own sandbox option.
  const managedSandboxesEnabled =
    !workspaceRecovery && info !== "loading" && info.managed_sandboxes_enabled;
  // One picker row per configured provider; a single-provider server
  // yields exactly one.
  const sandboxProviderRows = useMemo(
    () => (info !== "loading" ? sandboxProviderOptions(info) : []),
    [info],
  );
  // The picker row for a fresh sandbox from the source's own provider, when
  // the server offers it. `null` is the single default-provider row.
  const sourceProviderRow = useMemo((): string | null | undefined => {
    if (sourceSandboxProvider === null || info === "loading") return undefined;
    if (sandboxProviderRows.includes(sourceSandboxProvider)) return sourceSandboxProvider;
    const defaultRowIsSource =
      sandboxProviderRows.length === 1 &&
      sandboxProviderRows[0] === null &&
      info.sandbox_provider === sourceSandboxProvider;
    return defaultRowIsSource ? null : undefined;
  }, [info, sandboxProviderRows, sourceSandboxProvider]);

  const { recent, addRecent } = useRecentWorkspaces(selectedHostId);

  // Whether the picked host is the SAME machine the source ran on. Only then
  // does "reuse the source's working directory" make sense — on a different
  // host that path is on someone else's machine. Drives the dir prefill, the
  // reuse-dir indicator, and whether Advanced starts collapsed. A sandbox
  // pick is neither: its filesystem doesn't exist until the server makes it.
  const onSourceHost =
    isCodingSource &&
    !sandboxSelected &&
    selectedHostId !== null &&
    selectedHostId === sourceHostId;
  const onDifferentHost =
    isCodingSource &&
    !sandboxSelected &&
    selectedHostId !== null &&
    selectedHostId !== sourceHostId;

  const sourceWorkspaceNorm = sourceWorkspace ? normalizeWorkspacePath(sourceWorkspace) : null;
  // Source ran in a server-created git worktree (its workspace IS the
  // worktree dir). Recover the repo the worktree was created from so the
  // form can present the pair as "original repo + worktree" rather than
  // the worktree path as the working directory. Recognized from the path
  // convention alone: a fork bound into an existing worktree carries no
  // gitBranch, so requiring one would miss fork-of-fork sources.
  const sourceWorktree =
    !workspaceRecovery && sourceWorkspaceNorm !== null
      ? splitWorktreePath(sourceWorkspaceNorm)
      : null;
  const sourceRepo = sourceWorktree?.repo ?? null;
  // Branch shown in the worktree field (and used as the new-branch base):
  // the session's recorded branch when present, else the worktree's
  // directory name — the sanitized branch it was created from.
  const sourceBranch = workspaceRecovery
    ? null
    : (sourceGitBranch ?? sourceWorktree?.branchDir ?? null);

  // The source's bound agent, reduced to its ROOT name by peeling every
  // " (fork <id>)" / " (switch <id>)" clone suffix the fork/switch routes
  // append. A fork-of-a-fork or a switched session is named e.g.
  // "databricks_coding_agent (fork ag_a) (fork ag_b)" or
  // "claude-native-ui (switch ag_c)", neither of which matches a built-in by
  // name. agentRootName peels ALL layers — a single-layer / fork-only strip
  // (the previous regex here) would miss nested clones and the "(switch …)"
  // clones older sessions still carry, so the label resolves and
  // the dedup below still hides the source's own agent.
  const sourceAgentName = sourceAgent?.name ?? null;
  const sourceAgentBaseName = sourceAgentName ? agentRootName(sourceAgentName) : null;

  // Friendly label for the source's agent — the "same as source" option shows
  // this so the user sees the actual agent they're keeping. The source's YAML
  // name (e.g. "claude-native-ui") maps to a display name (e.g. "Claude Code")
  // via the built-in catalog; fall back to the raw name while it loads.
  const sourceAgentDisplay =
    (agents ?? []).find(
      (a) =>
        a.id === sourceAgent?.id || a.name === sourceAgentName || a.name === sourceAgentBaseName,
    )?.display_name ??
    sourceAgentBaseName ??
    sourceAgentName ??
    "the original agent";

  // Eagerly prefetch harness/description for session-discovered agents (those
  // with harness=null and a sessionId). Without this, forkTargetCarriesHistory
  // returns false for all of them and custom agents never appear in the picker.
  // prefetchAvailableAgentDetails is a no-op for agents whose harness is already
  // known, so re-running on every agents change is safe.
  useEffect(() => {
    for (const agent of agents ?? []) {
      void prefetchAvailableAgentDetails(agent, queryClient);
    }
  }, [agents, queryClient]);

  // Switch targets, excluding:
  //   1. the source's OWN agent — "Same as source" already represents
  //      keeping it, so listing it again is a confusing duplicate (e.g.
  //      a Claude Code session showing both "Same as source" and
  //      "Claude Code"). Matched by id and by name (including the
  //      fork-suffix-stripped name), since a UI session may bind the
  //      built-in directly, a same-named clone, or a "(fork …)" clone.
  //   2. targets that wouldn't preserve history: SDK targets replay the
  //      Omnigent transcript and native targets rebuild their on-disk
  //      transcript from the copied items (any source) — see
  //      forkTargetCarriesHistory. Unclassifiable harnesses
  //      (harness=null) are hidden.
  const switchableAgents = (agents ?? []).filter(
    (a) =>
      a.id !== sourceAgent?.id &&
      a.name !== sourceAgentName &&
      a.name !== sourceAgentBaseName &&
      forkTargetCarriesHistory(a.harness),
  );
  // Group the switch targets like the new-session picker: built-ins first,
  // then a divider, then custom agents — each sorted into display order.
  const { builtins: builtinSwitchable, customs: customSwitchable } = useMemo(
    () => partitionAgentsByKind(switchableAgents),
    [switchableAgents],
  );

  const switching = agentChoice !== SAME_AS_SOURCE;

  // Source session snapshot — seeds the run-config pickers on a same-harness
  // fork (its current model / effort / permission mode). Cheap: the chat page
  // already holds this in the shared ["session", id] cache.
  const { session: sourceSession } = useSession(sourceSessionId);

  // The agent the fork will bind: the switched-to target, else the source's
  // own agent. Its harness drives the run-config section (shown only for a
  // native target) and whether the pickers seed from the source.
  const targetAgent = useMemo<Pick<AvailableAgent, "name" | "harness"> | null>(() => {
    if (switching) return switchableAgents.find((a) => a.id === agentChoice) ?? null;
    if (sourceAgent) return { name: sourceAgent.name, harness: sourceAgent.harness ?? null };
    return null;
  }, [switching, switchableAgents, agentChoice, sourceAgent]);
  // Effective target harness key, resolved from the target agent (or the
  // source session's wrapper label when keeping the source's agent — a UI
  // session's bound agent may report a null harness).
  const targetHarness = useMemo(() => {
    const fromAgent = nativeCodingAgentForAvailableAgent(targetAgent)?.harness;
    if (fromAgent) return fromAgent;
    if (!switching) return nativeCodingAgentForSession(sourceSession)?.harness ?? null;
    return null;
  }, [targetAgent, switching, sourceSession]);
  // The two backend carry rules the pickers must mirror so the displayed value
  // matches what the fork actually does:
  //
  //  • Model / effort carry over within the same provider FAMILY (backend
  //    `copy_model_settings = !switching || _same_provider_family`). Keyed on
  //    provider family, NOT native-harness identity — otherwise a same-family
  //    switch (e.g. Claude-SDK → Claude Code, whose SDK source has no native
  //    wrapper) would seed "Default" while the backend silently inherits the
  //    source's model/effort. Use each side's EFFECTIVE harness
  //    (`sourceSession.harness`, non-null for SDK sources) → `harnessFamily`.
  //  • Launch args (permission / approval / mode) carry over only on a
  //    same-AGENT fork (`copy_terminal_launch_args = not switching_agent`).
  const sourceFamily = harnessFamily(sourceSession?.harness);
  const targetFamily = harnessFamily(targetHarness);
  const sameFamilyAsSource = !switching || (sourceFamily !== null && sourceFamily === targetFamily);
  const sameAgentAsSource = !switching;

  // Default destination: a clone reproduces its source, so a sandbox source
  // gets a fresh sandbox from its own provider and any other source its own
  // host. Otherwise prefer an online host, since a sandbox costs a fresh
  // provision; with none online, fall back to a sandbox so the picker isn't
  // stranded. Only fills an empty slot, so an explicit pick always wins.
  useEffect(() => {
    if (!isCodingSource || sandboxSelected || selectedHostId !== null) return;
    // The source's provider and the offered providers decide a sandbox
    // source's default; a connected host chosen first would stick.
    if (sourceHostId && sourceHostLoading) return;
    if (sourceSandboxProvider !== null && !workspaceRecovery && info === "loading") return;
    if (managedSandboxesEnabled && sourceProviderRow !== undefined) {
      setSandboxSelected(true);
      setSandboxProvider(sourceProviderRow);
    } else if (sourceHostId && sourceHostOnline) {
      setSelectedHostId(sourceHostId);
    } else if (onlineHosts.length > 0) {
      setSelectedHostId(onlineHosts[0].host_id);
    } else if (managedSandboxesEnabled && sandboxProviderRows.length > 0) {
      setSandboxSelected(true);
      setSandboxProvider(sandboxProviderRows[0]);
    }
  }, [
    isCodingSource,
    sandboxSelected,
    selectedHostId,
    sourceHostId,
    sourceHostOnline,
    sourceHostLoading,
    sourceSandboxProvider,
    workspaceRecovery,
    info,
    sourceProviderRow,
    onlineHosts,
    managedSandboxesEnabled,
    sandboxProviderRows,
  ]);

  // Prefill the directory with the source's workspace — but only when staying
  // on the source host. On a different host that path is a different machine,
  // so leave it blank for the user to pick. A worktree-backed source prefills
  // as its ORIGINAL repo + the source branch in the worktree field (the pair
  // its workspace was created from), not the raw worktree path.
  useEffect(() => {
    if (workspaceRecovery || !onSourceHost || dirSeededRef.current || !sourceWorkspace) return;
    dirSeededRef.current = true;
    if (sourceRepo !== null && sourceBranch !== null) {
      setWorkspace(sourceRepo);
      setBranchName(sourceBranch);
    } else {
      setWorkspace(sourceWorkspace);
    }
  }, [workspaceRecovery, onSourceHost, sourceWorkspace, sourceRepo, sourceBranch]);

  // Repository the SOURCE ran in, when it was itself a sandbox session.
  // Recorded by the server on the managed create and copied onto the fork.
  const sourceSandboxRepo = sourceSession?.labels?.[SANDBOX_REPO_LABEL_KEY] ?? null;
  const originalSandboxWorkspaces = useMemo(
    () => (sourceSandboxRepo ?? "").split(/\s+/).filter(Boolean),
    [sourceSandboxRepo],
  );
  const originalSandboxRepos = useMemo(
    () => originalSandboxWorkspaces.map(splitSandboxWorkspace),
    [originalSandboxWorkspaces],
  );
  const sandboxWorkspacesSupported = info !== "loading" && info.session_fork_workspaces === true;
  // Older servers can only preserve multiple repositories through unchanged inheritance.
  const canDiscoverSandboxBranches =
    originalSandboxRepos.length > 0 &&
    (sandboxWorkspacesSupported || originalSandboxRepos.length === 1);
  const sandboxBranchesPending =
    sandboxSelected && canDiscoverSandboxBranches && !sandboxBranchesChecked;
  // Seed once so removing all inherited repositories stays an explicit choice.
  useEffect(() => {
    if (!sandboxSelected || sandboxRepoSeededRef.current || sourceSandboxRepo === null) return;
    sandboxRepoSeededRef.current = true;
    setSandboxRepos(originalSandboxRepos);
  }, [sandboxSelected, sourceSandboxRepo, originalSandboxRepos]);

  useEffect(() => {
    if (
      !visible ||
      !sandboxSelected ||
      busy ||
      !canDiscoverSandboxBranches ||
      sandboxBranchesChecked
    )
      return;
    const controller = new AbortController();
    const timeout = setTimeout(() => {
      controller.abort();
      setSandboxBranchesChecked(true);
    }, 8_000);
    void fetchSessionRepositoryBranches(sourceSessionId, controller.signal)
      .then(({ repositories }) => {
        if (controller.signal.aborted) return;
        const ambiguousUrls = new Set<string>();
        for (const entries of [originalSandboxRepos, repositories]) {
          const seen = new Set<string>();
          for (const repo of entries) {
            if (seen.has(repo.url)) ambiguousUrls.add(repo.url);
            seen.add(repo.url);
          }
        }
        const currentBranches = new Map(
          repositories
            .filter((repo) => !ambiguousUrls.has(repo.url))
            .map((repo) => [repo.url, repo]),
        );
        setSandboxRepos((current) =>
          current.map((repo) => {
            const live = currentBranches.get(repo.url);
            return !editedSandboxReposRef.current.has(repo.url) &&
              live?.pushed &&
              live.branch &&
              isValidSandboxBranch(live.branch) &&
              isValidSandboxWorkspaceLength(repo.url, live.branch)
              ? { ...repo, branch: live.branch }
              : repo;
          }),
        );
        setSandboxBranchNotes(
          Object.fromEntries(
            originalSandboxRepos.flatMap((repo) => {
              const live = currentBranches.get(repo.url);
              if (
                editedSandboxReposRef.current.has(repo.url) ||
                live?.pushed !== false ||
                !live.branch
              ) {
                return [];
              }
              return [
                [
                  repo.url,
                  `“${live.branch}” isn’t pushed. Using ${repo.branch || "the default branch"}.`,
                ],
              ];
            }),
          ),
        );
      })
      // An offline source or older server leaves the original branches selected.
      .catch(() => {})
      .finally(() => {
        clearTimeout(timeout);
        if (!controller.signal.aborted) setSandboxBranchesChecked(true);
      });
    return () => {
      controller.abort();
      clearTimeout(timeout);
    };
  }, [
    visible,
    sandboxSelected,
    busy,
    canDiscoverSandboxBranches,
    originalSandboxRepos,
    sourceSessionId,
    sandboxBranchesChecked,
  ]);

  // Resolve a typed "~/…" path to its absolute form against the host's home,
  // so it's directly submittable without opening the tree browser (the server
  // never expands ~). Already-absolute values pass through normalized; a
  // tilde path stays unresolved (null) until the home listing arrives.
  const resolvedHome = useResolvedHostHome(selectedHostId);
  const resolvedWorkspace = resolveWorkspacePath(workspace, resolvedHome);
  const workspaceTrimmed = resolvedWorkspace ?? normalizeWorkspacePath(workspace) ?? "";
  const workspaceValid = resolvedWorkspace !== null;
  // The prefilled repo + source-branch pair left untouched: that branch
  // already exists (with a live worktree), so instead of asking the server
  // to create it — which would fail — the clone binds straight to the
  // source's existing worktree directory, exactly like reusing a plain
  // source directory.
  const usingSourceWorktree =
    onSourceHost &&
    sourceRepo !== null &&
    sourceBranch !== null &&
    workspaceTrimmed === sourceRepo &&
    branchName.trim() === sourceBranch;
  // Directory the clone will actually start in — feeds the conflict check,
  // the reuse-dir tooltip, the pre-flight, and the launch itself.
  const effectiveWorkspace = usingSourceWorktree ? (sourceWorkspaceNorm ?? "") : workspaceTrimmed;
  // The picked host must still be ONLINE, not merely selected: hosts refetch
  // periodically, so a previously-picked host can go offline while selected.
  // Gating on online-ness keeps the button greyed (and avoids a launchRunner
  // that would just fail server-side) until a live host is chosen.
  const selectedHostOnline =
    selectedHostId !== null && onlineHosts.some((h) => h.host_id === selectedHostId);
  // The destination provider the fork launches on (server default when none is
  // picked yet) and whether it clones several repos.
  const forkEffectiveProvider =
    sandboxProvider ?? (info !== "loading" ? info.sandbox_provider : null);
  // A new sandbox has no host to list models, so offer its provider's catalog as
  // New Chat does. Forks keep saved inference settings and skip bound profiles.
  const sourceInferenceConfigured = sourceSession?.inferenceConfigured === true;
  const destinationBindsInference =
    info !== "loading" &&
    forkEffectiveProvider !== null &&
    info.sandbox_provider_capabilities?.[forkEffectiveProvider]?.inference_models === true;
  const newSandbox = useNewSandboxModelCatalog(
    forkEffectiveProvider,
    targetHarness,
    switching ? agentChoice : (sourceAgent?.id ?? null),
    getCurrentUserId(),
    sandboxSelected && !sourceInferenceConfigured && !destinationBindsInference,
  );
  // As in New Chat, a provider certain that no model serves the target says why
  // and blocks the fork; a failed listing only explains the empty menu.
  const sandboxUnsupportedReason = newSandbox.unsupported
    ? (newSandbox.preview.data?.error ??
      noReachableModelsMessage(
        switching
          ? switchableAgents.find((agent) => agent.id === agentChoice)?.display_name
          : sourceAgentDisplay,
      ))
    : null;
  const sandboxModelCatalog = useMemo(() => {
    if (!sandboxSelected) return undefined;
    if (sourceInferenceConfigured) {
      return {
        options: [],
        loading: false,
        emptyReason: "The fork keeps the original session's model settings.",
        keepsSourceModel: true,
      };
    }
    return {
      options: newSandboxModelOptions(
        targetHarness,
        newSandbox.catalog,
        newSandbox.pending || newSandbox.unsupported || newSandbox.boundCatalogError !== null,
      ),
      loading: newSandbox.pending,
      emptyReason:
        sandboxUnsupportedReason ?? newSandbox.boundCatalogError ?? newSandbox.defaultCatalogError,
    };
  }, [
    sandboxSelected,
    sourceInferenceConfigured,
    targetHarness,
    newSandbox.catalog,
    newSandbox.pending,
    newSandbox.unsupported,
    newSandbox.boundCatalogError,
    newSandbox.defaultCatalogError,
    sandboxUnsupportedReason,
  ]);
  // Each destination lists its own models.
  const modelCatalogSource = sandboxSelected
    ? `sandbox:${forkEffectiveProvider ?? ""}`
    : (selectedHostId ?? "");
  const {
    launchError: sandboxProfileError,
    selection: selectedSandboxProfile,
    current: currentSandboxProfile,
  } = useSandboxProfileCatalog(sandboxSelected ? forkEffectiveProvider : null, sandboxProfile);
  const sourceProfile = sourceSession?.sandboxProfile;
  useEffect(() => {
    if (
      !sandboxSelected ||
      profileEdited.current ||
      !sourceProfile ||
      sourceProfile.provider !== forkEffectiveProvider
    )
      return;
    if (!sandboxProfile) setSandboxProfile(sourceProfile);
    else if (
      currentSandboxProfile &&
      currentSandboxProfile.id === sourceProfile.id &&
      currentSandboxProfile.revision !== sandboxProfile.revision
    ) {
      setSandboxProfile(currentSandboxProfile);
    }
  }, [
    sandboxSelected,
    sourceProfile,
    forkEffectiveProvider,
    sandboxProfile,
    currentSandboxProfile,
  ]);
  const profileUpdatedFromSource =
    !!sourceProfile &&
    sandboxProfile?.id === sourceProfile.id &&
    sandboxProfile.provider === sourceProfile.provider &&
    sandboxProfile.revision !== sourceProfile.revision;
  const forkProviderMultiRepo =
    info !== "loading" &&
    forkEffectiveProvider !== null &&
    info.sandbox_provider_capabilities?.[forkEffectiveProvider]?.multi_repo === true;
  const maxSandboxRepos = forkProviderMultiRepo ? MAX_SANDBOX_REPOS : 1;
  const sandboxWorkspaces = composeSandboxWorkspaces(sandboxRepos);
  const originalSandboxReposUnchanged =
    sandboxWorkspaces.length === originalSandboxWorkspaces.length &&
    sandboxWorkspaces.every((entry, index) => entry === originalSandboxWorkspaces[index]);
  const unsupportedMultiRepoEdit =
    !sandboxWorkspacesSupported && sandboxWorkspaces.length > 1 && !originalSandboxReposUnchanged;
  const multiRepoUpgradeHint =
    "Upgrade the server to change multiple repositories. You can keep the original repositories or select at most one.";
  const sandboxWorkspaceFields = (() => {
    if (sandboxWorkspacesSupported) return { workspaces: sandboxWorkspaces };
    if (sandboxWorkspaces.length <= 1) return { workspace: sandboxWorkspaces[0] ?? null };
    return {};
  })();
  // The first field stopping submit, with the message shown under it. A coding
  // source needs a live host + valid directory; a sandbox clone needs neither
  // (the server provisions both), only a coherent repository.
  const submitBlocker = ((): { field: ForkField; message: string } | null => {
    if (sandboxSelected) {
      if (sandboxUnsupportedReason !== null) {
        return { field: "agent", message: sandboxUnsupportedReason };
      }
      if (sandboxProfileError !== null) {
        return { field: "sandboxProfile", message: sandboxProfileError };
      }
      if (sandboxRepos.length > maxSandboxRepos) {
        return {
          field: "sandboxRepo",
          message: `This provider clones at most ${maxSandboxRepos} ${maxSandboxRepos === 1 ? "repository" : "repositories"}. Remove extra repositories or choose another provider.`,
        };
      }
      if (pendingRepoUrl.trim() !== "") {
        return {
          field: "sandboxRepo",
          message: isValidSandboxRepoUrl(pendingRepoUrl)
            ? "Finish or clear the repository URL before cloning."
            : "Enter a repository URL like https://github.com/org/repo.",
        };
      }
      if (sandboxRepos.some((repo) => !isValidSandboxRepoUrl(repo.url))) {
        return {
          field: "sandboxRepo",
          message: "Enter a repository URL like https://github.com/org/repo.",
        };
      }
      if (sandboxRepos.some((repo) => !isValidSandboxWorkspaceLength(repo.url, repo.branch))) {
        return { field: "sandboxRepo", message: SANDBOX_WORKSPACE_LENGTH_MESSAGE };
      }
      if (unsupportedMultiRepoEdit) return { field: "sandboxRepo", message: multiRepoUpgradeHint };
      return sandboxRepos.every((repo) => isValidSandboxBranch(repo.branch))
        ? null
        : {
            field: "sandboxRepo",
            message: "Enter a valid branch name or leave it blank for the default branch.",
          };
    }
    if (!isCodingSource) return null;
    if (!selectedHostOnline) {
      return {
        field: "host",
        message:
          selectedHostId === null ? "Pick a host to start the clone on." : "This host is offline.",
      };
    }
    if (!workspaceValid) {
      return {
        field: "directory",
        message:
          workspace.trim() === ""
            ? "Pick a working directory."
            : workspace.trim().startsWith("~") && resolvedHome === null
              ? "Resolving the host's home directory…"
              : "Enter an absolute path, like /home/you/project or ~/project.",
      };
    }
    return null;
  })();
  const submitPending = sandboxBranchesPending || runConfigModelPending;
  const canSubmit = submitBlocker === null && !submitPending;
  const fieldError = (field: ForkField) =>
    showErrors && submitBlocker?.field === field ? submitBlocker.message : null;
  useEffect(() => {
    if (focusField === null) return;
    const section = document.getElementById("fork-session-repositories");
    const invalid =
      focusField === "sandboxRepo" && pendingRepoUrl.trim() === ""
        ? section?.querySelector<HTMLElement>('[aria-invalid="true"]')
        : null;
    const input = invalid ?? document.getElementById(FORK_FIELD_IDS[focusField]);
    (input ?? section)?.focus();
    setFocusField(null);
  }, [focusField, pendingRepoUrl]);

  // Conflict hint: other *connected* sessions already working in the picked
  // directory on this host (same wiring as NewChatDialog).
  const { data: directorySessions } = useDirectorySessions(
    isCodingSource && !sandboxSelected && Boolean(selectedHostId),
  );
  const conflictCandidates = useMemo(
    () =>
      isCodingSource && !sandboxSelected
        ? (directorySessions ?? []).filter(
            (s) => s.host_id === selectedHostId && s.workspace != null,
          )
        : [],
    [isCodingSource, sandboxSelected, directorySessions, selectedHostId],
  );
  const runnerHealth = useRunnerHealthRegistration(conflictCandidates);
  const conflictingSessions = useMemo(
    () =>
      sessionsSharingDirectory(
        conflictCandidates,
        selectedHostId,
        effectiveWorkspace,
        (id) => runnerHealth.get(id) === true,
      ),
    [conflictCandidates, selectedHostId, effectiveWorkspace, runnerHealth],
  );
  // A NEW branch means an isolated worktree, so no conflict; reusing the
  // source's existing worktree shares its directory like a blank branch does.
  const showConflictHint =
    (branchName.trim() === "" || usingSourceWorktree) && conflictingSessions.length > 0;

  // In-flight sub-agents stay with the source — a clone never adopts them — so
  // warn up front. The shared child-sessions query, kept current by child
  // status pushes, is read only if it's already cached: opening the dialog
  // adds no request, and an uncached list reads as unknown.
  const {
    children: sourceChildren,
    isLoading: sourceChildrenLoading,
    isFetching: sourceChildrenFetching,
    hasData: sourceChildrenCached,
    error: sourceChildrenError,
  } = useChildSessions(sourceSessionId, undefined, { fetchWhenEmpty: false });
  // A refetch of a cached list is still a check in progress: stale data must
  // not read as "nothing running".
  const checkingSubagents = sourceChildrenLoading || (sourceChildrenFetching ?? false);
  const runningSubagentCount = sourceChildren.filter((child) => child.busy).length;
  // Nothing cached and nothing fetched: unknown, never "nothing running".
  const subagentsUnknown =
    sourceChildrenCached === false && !checkingSubagents && sourceChildrenError === null;

  // On a DIFFERENT host than the source nothing prefills the directory, so it
  // must be picked: show it at the top level instead of inside Advanced. On
  // the source host it stays under Advanced (the prefill needs no input).
  const directoryAtTop = workspaceRecovery || onDifferentHost;

  // Mismatched-directory warning: the transcript's file references were
  // grounded in the source's directory ON the source's host. A different
  // directory — or a different host, where even an identical path is a
  // different machine — won't resolve them, so the agent must re-orient.
  const hostMismatch =
    sourceHostId != null && selectedHostId !== null && selectedHostId !== sourceHostId;
  const showMismatchWarning =
    isCodingSource &&
    !sandboxSelected &&
    ((hostMismatch && workspaceTrimmed !== "") ||
      (sourceWorkspaceNorm !== null &&
        workspaceTrimmed !== "" &&
        workspaceTrimmed !== sourceWorkspaceNorm &&
        // The source's original repo (which worktree sources prefill) is
        // the same lineage as its worktree — not a mismatch.
        (sourceRepo === null || workspaceTrimmed !== sourceRepo)));

  // Default state: a coding clone on the source host still pointed at the
  // source's directory. Drives the "reuses the original's working directory"
  // indicator, which explains the default without forcing Advanced open. On a
  // different host this is false (the mismatch warning takes over instead).
  const usingSourceDir =
    !workspaceRecovery && onSourceHost && workspaceTrimmed !== "" && !showMismatchWarning;

  function commitWorkspacePath(path: string): void {
    setWorkspace(path);
    setBrowsing(true);
  }

  /** Target the clone at a connected host, dropping any sandbox pick. */
  function selectHost(hostId: string): void {
    setSandboxSelected(false);
    setSelectedHostId(hostId);
    // Workspace and the worktree branch are host-specific: the directory
    // path and the prefilled source branch only make sense on the source
    // machine. Clear both on a host change. (The source-host prefill effect
    // re-seeds them if the user switches back.)
    dirSeededRef.current = false;
    setWorkspace("");
    setBranchName("");
    setBrowsing(false);
  }

  /** Target the clone at a server-provisioned sandbox on `provider`. */
  function selectSandbox(provider: string | null): void {
    if (provider !== sandboxProvider) {
      setSandboxProfile(null);
      profileEdited.current = false;
    }
    setSandboxSelected(true);
    setSandboxProvider(provider);
    // A host directory can't describe a sandbox that doesn't exist yet;
    // the repository fields take over. Also close the tree browser, whose
    // host-backed listing has nothing left to browse.
    setWorkspace("");
    setBranchName("");
    setBrowsing(false);
  }

  async function handleFork(): Promise<void> {
    if (submitPending) return;
    if (submitBlocker !== null) {
      // Point at what's missing rather than ignoring the click.
      setShowErrors(true);
      if (submitBlocker.field === "directory" && !directoryAtTop) {
        setShowAdvanced(true);
      }
      setFocusField(submitBlocker.field);
      return;
    }
    setSubmitting(true);
    setError(null);
    const token = { cancelled: false };
    preflight.current = token;
    let clone: CloneRequest | undefined;
    try {
      // Pre-flight the directory BEFORE creating anything: the runner
      // launch below is detached and its failure is swallowed, so a
      // nonexistent path would otherwise leave a clone that silently
      // never starts. A sandbox clone has no directory to pre-flight —
      // the server creates the workspace inside the sandbox.
      let recreateSourceWorktree = false;
      if (isCodingSource && !sandboxSelected && selectedHostId) {
        const problem = await checkHostDirectory(selectedHostId, effectiveWorkspace);
        if (problem !== null) {
          // Deleted source worktree + untouched name: recreate the worktree
          // at the same path/branch instead of erroring — the host's
          // create-worktree handles an already-existing branch (no -b).
          // Only this exact case falls back; every other problem (offline
          // host, unlistable path, network) still aborts the fork.
          if (
            usingSourceWorktree &&
            (await hostDirectoryMissing(selectedHostId, effectiveWorkspace))
          ) {
            // The recreate launches from the repo path, so pre-flight THAT
            // path too — a missing repo can't recreate anything, and the
            // detached launch below swallows its failure.
            const repoProblem = await checkHostDirectory(selectedHostId, workspaceTrimmed);
            if (repoProblem !== null) {
              if (!token.cancelled) setError(repoProblem);
              return;
            }
            recreateSourceWorktree = true;
          } else {
            if (!token.cancelled) setError(problem);
            return;
          }
        }
      }
      if (token.cancelled) return;
      clone = beginClone(requestKey, listener, (forkId) => navigate(`/c/${forkId}`));
      setSubmitting(false);
      const trimmed = title.trim();
      // Empty title → omit so the server derives "Fork of <source title>".
      // The run-config section (native targets only) reports its ready-to-send
      // value; an empty object (non-native target) sends no run overrides.
      const sandboxHostId = sandboxSelected ? await managedSandboxHostId(info) : undefined;
      const fork = await forkSession(sourceSessionId, {
        title: trimmed === "" ? undefined : trimmed,
        agentId: switching ? agentChoice : undefined,
        upToResponseId: upToResponseId ?? undefined,
        config: runConfig,
        // Sandbox clone: the server provisions the host, so the fork call
        // carries the compute request itself and no launchRunner follows.
        // Older servers accept one explicit workspace or unchanged inherited repositories.
        sandbox: sandboxSelected
          ? {
              provider: forkEffectiveProvider,
              ...(selectedSandboxProfile !== null
                ? {
                    profileId: selectedSandboxProfile.id,
                    profileRevision: selectedSandboxProfile.revision,
                  }
                : {}),
              ...sandboxWorkspaceFields,
              // The new sandbox host's id; keys the fork and its requests
              // until the host binds (see NewChatDialog's managed create).
              ...(sandboxHostId ? { hostId: sandboxHostId } : {}),
            }
          : undefined,
      });
      // As after New Chat, the fork's page resets a pick the live sandbox lacks.
      if (sandboxSelected) {
        const model =
          runConfig.modelOverride && runConfig.modelOverride !== "default"
            ? runConfig.modelOverride
            : null;
        const pickedRow = sandboxModelCatalog?.options.find((row) => row.id === model);
        markSandboxLaunch(fork.id, {
          model,
          effort:
            runConfig.reasoningEffort && runConfig.reasoningEffort !== "default"
              ? runConfig.reasoningEffort
              : null,
          modelLabel: pickedRow ? nativeModelLabel(pickedRow) : null,
        });
      }
      // Coding fork: launch the runner in the BACKGROUND, then navigate
      // into the (already-created, unbound) clone immediately — awaiting the
      // launch would block the modal for a worktree create (up to minutes)
      // and hang on a dropped response. If the launch fails the clone stays
      // unbound; ChatPage's existing unbound-fork path lets the user retry
      // the bind via the directory picker. (A follow-up will surface the
      // failure proactively + show "Connecting…" for the whole launch.)
      if (isCodingSource && !sandboxSelected && selectedHostId) {
        const trimmedBranch = branchName.trim();
        addRecent(workspaceTrimmed);
        // Reusing the source's worktree binds its directory directly (no
        // git options — the branch already exists, creating it would fail).
        // A NEW worktree is based on the source's branch so the clone
        // continues from the original's committed work — but only when the
        // picked directory is the source's own repo (on the source host);
        // elsewhere that ref can't be assumed to exist.
        const baseOnSource =
          onSourceHost &&
          (workspaceTrimmed === sourceRepo || workspaceTrimmed === sourceWorkspaceNorm);
        void launchRunner(
          selectedHostId,
          fork.id,
          // Recreating a deleted source worktree launches from the REPO
          // path (the server derives the worktree directory from the
          // branch), exactly like the renamed-branch path.
          recreateSourceWorktree ? workspaceTrimmed : effectiveWorkspace,
          trimmedBranch !== "" && (!usingSourceWorktree || recreateSourceWorktree)
            ? recreateSourceWorktree
              ? // The branch survives its deleted directory — recreate the
                // worktree by checking the existing branch back out (no base:
                // nothing new is forked).
                { branchName: trimmedBranch, existingBranch: true }
              : {
                  branchName: trimmedBranch,
                  baseBranch: baseOnSource && sourceBranch ? sourceBranch : undefined,
                }
            : undefined,
        ).catch((e) => {
          // Swallow: recovery is the unbound-fork picker on the session
          // page. Logged so a failed launch isn't entirely silent.
          console.warn(`Clone ${fork.id}: background runner launch failed`, e);
        });
      }
      // A Custom-ordered sidebar lists the fork right below its source.
      rememberForkSource(fork.id, sourceSessionId);
      // Show the fork now and keep it listed while the list refetch lags.
      insertCreatedRowIntoCaches(queryClient, conversationRowFromSession(fork));
      // Fire-and-forget: the sidebar refresh must not gate navigation.
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
      // The fork inherits the source's project, and each folder renders its
      // own ["project-sessions", <name>] list. The WS fallback can't converge
      // it either: it skips the active session, and the navigate below makes
      // the fork active.
      void queryClient.invalidateQueries({ queryKey: ["project-sessions"] });
      finishClone(clone, { forkId: fork.id });
    } catch (e) {
      // forkSession failed — nothing created, so inputs stay editable for a resubmit.
      if (sandboxSelected) {
        void queryClient.invalidateQueries({ queryKey: SANDBOX_PROFILES_QUERY_KEY });
      }
      const message = e instanceof Error ? e.message : "Couldn't clone the session. Try again.";
      if (clone) finishClone(clone, { error: message });
      else setError(message);
    } finally {
      setSubmitting(false);
    }
  }

  // Suggested name shown as the input placeholder; blank input → the server
  // applies this same "Fork of <source title>" default.
  const namePlaceholder = defaultForkTitle(sourceTitle) || "Name the cloned session";
  const directoryField = (
    <div className="flex flex-col gap-2">
      <span className="text-sm font-medium text-muted-foreground">Working directory</span>
      {selectedHostId ? (
        <>
          {hostMismatch &&
            !workspaceRecovery &&
            workspaceTrimmed === "" &&
            fieldError("directory") === null && (
              <p className="text-sm text-muted-foreground" data-testid="fork-session-pick-dir-hint">
                The original session ran on a different host, so pick a directory on this one.
              </p>
            )}
          <WorkspacePathField
            hostId={selectedHostId}
            value={workspace}
            onChange={setWorkspace}
            onBrowse={() => setBrowsing((v) => !v)}
            onCommit={commitWorkspacePath}
            recent={recent}
            dropdownDisabled={browsing}
            inputId={FORK_FIELD_IDS.directory}
            placeholder="Type a path or browse…"
            invalid={fieldError("directory") !== null}
          />
          <ForkFieldError message={fieldError("directory")} />
          <WorkspacePickerDialog
            open={browsing}
            onOpenChange={setBrowsing}
            hostId={selectedHostId}
            initialPath={workspaceTrimmed}
            onConfirm={setWorkspace}
          />
          {showMismatchWarning && (
            <p
              className="flex items-start gap-1.5 text-sm text-warning"
              data-testid="fork-session-mismatch-warning"
            >
              <AlertTriangleIcon className="mt-0.5 size-3.5 shrink-0" />
              <span>
                This directory differs from the original session's. Earlier file references in the
                transcript may not apply — the agent will need to re-orient.
              </span>
            </p>
          )}
        </>
      ) : (
        <p className="text-sm text-muted-foreground">Select a host to choose a directory.</p>
      )}
    </div>
  );
  const worktreeField = (
    <div className="flex flex-col gap-1">
      <label
        htmlFor="fork-session-branch"
        className="flex items-center gap-1.5 text-sm font-medium text-muted-foreground"
      >
        <GitBranchIcon className="size-3.5" />
        Git worktree (optional)
      </label>
      <input
        id="fork-session-branch"
        type="text"
        value={branchName}
        onChange={(e) => setBranchName(e.target.value)}
        placeholder="feature/my-branch"
        data-testid="fork-session-branch-input"
        className="rounded-md border border-input bg-background px-3 py-2 font-mono text-sm outline-none transition-colors focus-visible:border-ring"
      />
      <p className="text-sm text-muted-foreground">
        {usingSourceWorktree
          ? "The clone starts in the original session's existing worktree for this " +
            "branch. Name a different branch to work in an isolated copy."
          : workspaceRecovery
            ? "Creates a git worktree for a new branch of the picked repository, so the " +
              "session continues in its own directory. Leave blank to start in the picked " +
              "directory."
            : "Creates a git worktree for a new branch in an isolated directory — " +
              "keeps the clone from fighting the original over the same files. Leave " +
              "blank to start in the picked directory."}
      </p>
    </div>
  );

  return (
    <>
      <div
        ref={formRef}
        className="-mr-4 flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto pr-4 [scrollbar-width:thin] [&::-webkit-scrollbar]:w-2 [&::-webkit-scrollbar-thumb]:rounded-full [&::-webkit-scrollbar-thumb]:bg-border [&::-webkit-scrollbar-track]:bg-transparent"
      >
        {/* Host first: with nothing to run the clone on, the user learns up
              front whether they can proceed. Mirrors NewChatDialog: a picker
              when a target is available (sandbox rows pinned above the
              connected hosts, with a collapsible "connect another" CLI hint),
              or the connect instructions directly when none is. */}
        {isCodingSource && (
          <div className="flex flex-col gap-2">
            <span className="text-sm font-medium text-muted-foreground">Host</span>
            {hosts === undefined ? (
              <p className="text-sm text-muted-foreground" data-testid="fork-session-no-hosts">
                Loading hosts…
              </p>
            ) : onlineHosts.length === 0 && !managedSandboxesEnabled ? (
              // Nothing usable (no hosts, or all offline) and no sandbox to
              // fall back on — show the connect command directly so the user
              // can unblock. The submit button stays greyed until a host is
              // online.
              <ConnectHostInstructions
                serverUrl={serverUrl}
                label={
                  allHosts.length === 0
                    ? "No hosts connected yet. Connect one from your terminal:"
                    : "No hosts online. Reconnect from your terminal to start the clone:"
                }
                onSshConnected={selectHost}
              />
            ) : (
              <>
                <Select
                  value={
                    sandboxSelected ? sandboxHostChoice(sandboxProvider) : (selectedHostId ?? "")
                  }
                  componentId="fork_session.host"
                  onValueChange={(v) => {
                    const provider = sandboxHostChoiceProvider(v);
                    if (provider !== undefined) {
                      selectSandbox(provider);
                      return;
                    }
                    selectHost(v);
                  }}
                >
                  <SelectTrigger
                    id={FORK_FIELD_IDS.host}
                    className="w-full text-sm"
                    data-testid="fork-session-host-select"
                    aria-invalid={fieldError("host") !== null || undefined}
                  >
                    <SelectValue
                      placeholder={
                        managedSandboxesEnabled ? "Select a host or sandbox" : "Select a host"
                      }
                    />
                  </SelectTrigger>
                  <SelectContent>
                    {/* Server-provisioned sandbox — only advertised when
                        /v1/info reports managed_sandboxes_enabled. Pinned
                        first, above the connected-host list. */}
                    {managedSandboxesEnabled &&
                      sandboxProviderRows.map((provider, index) => (
                        <SelectItem
                          key={provider ?? "default"}
                          value={sandboxHostChoice(provider)}
                          // First row keeps the unscoped testid; later rows
                          // get a per-provider one.
                          data-testid={
                            index === 0
                              ? "fork-session-sandbox-option"
                              : `fork-session-sandbox-option-${provider}`
                          }
                        >
                          <span className="flex items-center gap-2">
                            <MonitorCloudIcon className="size-4 text-muted-foreground" />
                            <span className="text-sm">{sandboxOptionLabel(provider)}</span>
                          </span>
                        </SelectItem>
                      ))}
                    {managedSandboxesEnabled && allHosts.length > 0 && <SelectSeparator />}
                    {onlineHosts.map((host) => (
                      <SelectItem
                        key={host.host_id}
                        value={host.host_id}
                        data-testid={`fork-session-host-option-${host.host_id}`}
                      >
                        <HostLabel host={host} />
                      </SelectItem>
                    ))}
                    {offlineHosts.map((host) => (
                      <SelectItem
                        key={host.host_id}
                        value={host.host_id}
                        disabled
                        data-testid={`fork-session-host-option-${host.host_id}`}
                      >
                        <HostLabel host={host} />
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                {/* A sandbox is a usable target, so no dead-end even with no
                    host online: offer connecting one as a collapsed, optional
                    step rather than an alarming "no hosts connected" banner. */}
                <button
                  type="button"
                  onClick={() => setShowConnect((v) => !v)}
                  className="flex cursor-pointer items-center gap-1 self-start text-sm text-muted-foreground transition hover:text-foreground"
                  data-testid="fork-session-connect-host-toggle"
                >
                  {showConnect ? (
                    <ChevronUpIcon className="size-3.5" />
                  ) : (
                    <ChevronDownIcon className="size-3.5" />
                  )}
                  {onlineHosts.length === 0
                    ? "Connect a host from your terminal"
                    : "Connect another host from your terminal"}
                </button>
                {showConnect && (
                  <ConnectHostInstructions
                    serverUrl={serverUrl}
                    onSshConnected={(hostId) => {
                      setShowConnect(false);
                      selectHost(hostId);
                    }}
                  />
                )}
              </>
            )}
            <ForkFieldError message={fieldError("host")} />
          </div>
        )}

        {directoryAtTop && directoryField}
        {/* Recovery never inherits the missing worktree's branch, so a new
              worktree is offered beside the directory it would branch from. */}
        {workspaceRecovery && worktreeField}

        <div className="flex flex-col gap-1.5">
          <label htmlFor="fork-session-agent" className="text-sm font-medium text-muted-foreground">
            Agent
          </label>
          <Select
            value={agentChoice}
            onValueChange={setAgentChoice}
            componentId="fork_session.agent"
          >
            <SelectTrigger
              id="fork-session-agent"
              data-testid="fork-session-agent-select"
              className="w-full text-sm"
            >
              {/* Custom value so the default reads "<agent> (same as original
                    session)" with the parenthetical greyed, mirroring the option. */}
              <SelectValue>
                {switching ? (
                  (switchableAgents.find((a) => a.id === agentChoice)?.display_name ??
                  sourceAgentDisplay)
                ) : (
                  <>
                    {sourceAgentDisplay}{" "}
                    <span className="text-muted-foreground">(same as original session)</span>
                  </>
                )}
              </SelectValue>
            </SelectTrigger>
            <SelectContent position="popper" align="start">
              <SelectItem
                value={SAME_AS_SOURCE}
                data-testid="fork-session-agent-option-same"
                className="text-sm"
              >
                {sourceAgentDisplay}{" "}
                <span className="text-muted-foreground">(same as original session)</span>
              </SelectItem>
              {builtinSwitchable.map((agent) => (
                <SelectItem
                  key={agent.id}
                  value={agent.id}
                  data-testid={`fork-session-agent-option-${agent.id}`}
                  className="text-sm"
                >
                  {agent.display_name}
                </SelectItem>
              ))}
              {/* Divider between the built-in group and the custom group,
                  only when both are present (mirrors NewChatDialog). */}
              {builtinSwitchable.length > 0 && customSwitchable.length > 0 && <SelectSeparator />}
              {customSwitchable.map((agent) => (
                <SelectItem
                  key={agent.id}
                  value={agent.id}
                  data-testid={`fork-session-agent-option-${agent.id}`}
                  className="text-sm"
                >
                  {agent.display_name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          <ForkFieldError message={fieldError("agent")} />
        </div>

        {/* Run config (native targets only): model / effort / permission mode.
              Seeds from the source on a same-harness fork, else from the target
              harness's defaults. Renders nothing for a non-native target.
              key=agentChoice remounts on any agent switch so the pickers'
              touched-state and values reset and re-seed from scratch — otherwise
              a model picked for one harness would leak onto the next and defeat
              the backend's cross-family reset. */}
        {targetAgent !== null && (
          <ForkRunConfig
            key={agentChoice}
            targetHarness={targetHarness}
            targetAgent={targetAgent}
            sourceSession={sourceSession}
            sameFamilyAsSource={sameFamilyAsSource}
            sameAgentAsSource={sameAgentAsSource}
            selectedHostId={isCodingSource ? selectedHostId : (sourceHostId ?? null)}
            modelCatalog={sandboxModelCatalog}
            modelCatalogKey={modelCatalogSource}
            onChange={setRunConfig}
            onModelPendingChange={setRunConfigModelPending}
          />
        )}

        {sandboxSelected && forkEffectiveProvider !== null && (
          <div className="flex flex-col gap-1">
            <SandboxProfilePicker
              id={FORK_FIELD_IDS.sandboxProfile}
              provider={forkEffectiveProvider}
              value={sandboxProfile}
              onChange={(profile) => {
                profileEdited.current = true;
                setSandboxProfile(profile);
              }}
            />
            {profileUpdatedFromSource && (
              <p role="status" className="text-sm text-muted-foreground">
                This profile has been updated since the original session.
              </p>
            )}
            {sandboxProfileError !== null && (
              <p role="status" className="text-sm text-muted-foreground">
                {sandboxProfileError}
              </p>
            )}
          </div>
        )}

        {sandboxSelected && (
          <section
            id="fork-session-repositories"
            aria-labelledby="fork-session-repositories-label"
            tabIndex={-1}
            className="flex flex-col gap-3 rounded-lg border border-border p-3 outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <div className="flex items-center justify-between gap-2">
              <h3 id="fork-session-repositories-label" className="text-sm font-medium">
                {maxSandboxRepos > 1 ? "Repositories" : "Repository"}
              </h3>
              <span className="text-xs text-muted-foreground">
                {sandboxBranchesPending
                  ? "Checking current branches…"
                  : `${sandboxRepos.length} selected`}
              </span>
            </div>
            <p className="text-sm text-muted-foreground" data-testid="fork-session-sandbox-hint">
              Choose what to clone into the new sandbox. Changes here only apply to the fork.
            </p>
            <SandboxRepositoryPicker
              selections={sandboxRepos}
              onChange={(repos, editedBranchUrl) => {
                sandboxRepoSeededRef.current = true;
                if (editedBranchUrl) editedSandboxReposRef.current.add(editedBranchUrl);
                for (const repo of [...sandboxRepos, ...repos]) {
                  if (
                    !sandboxRepos.some((previous) => previous.url === repo.url) ||
                    !repos.some((next) => next.url === repo.url)
                  ) {
                    editedSandboxReposRef.current.add(repo.url);
                  }
                }
                setSandboxBranchNotes((notes) =>
                  Object.fromEntries(
                    Object.entries(notes).filter(
                      ([url]) => !editedSandboxReposRef.current.has(url),
                    ),
                  ),
                );
                setSandboxRepos(repos);
              }}
              branchNotes={sandboxBranchNotes}
              maxRepos={maxSandboxRepos}
              enabled={visible}
              testIdPrefix="fork-session-sandbox-repo"
              pendingUrl={pendingRepoUrl}
              onPendingUrlChange={setPendingRepoUrl}
            />
            <p className="text-xs text-muted-foreground">
              {sandboxRepositoryHint(sandboxRepos.length)}
            </p>
            <ForkFieldError
              message={
                fieldError("sandboxRepo") ??
                (unsupportedMultiRepoEdit ? multiRepoUpgradeHint : null)
              }
            />
          </section>
        )}

        {/* Indicator: by default the clone reuses the source's working
              directory; changing it lives under Advanced settings. */}
        {usingSourceDir && (
          <p className="text-sm text-muted-foreground" data-testid="fork-session-reuse-dir-hint">
            By default the clone reuses the original session's{" "}
            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  className="cursor-pointer underline decoration-dotted underline-offset-2"
                  data-testid="fork-session-reuse-dir-path"
                >
                  working directory
                </button>
              </TooltipTrigger>
              <TooltipContent className="font-mono break-all">{effectiveWorkspace}</TooltipContent>
            </Tooltip>
            . Open Advanced settings to change it.
          </p>
        )}

        {/* Conflict warning at the top level (not inside Advanced) so it's
              visible without expanding — cloning a running session always
              shares its directory with the still-active original. */}
        {showConflictHint && (
          <p
            className="flex items-start gap-1.5 text-sm text-warning"
            data-testid="fork-session-conflict-hint"
          >
            <AlertTriangleIcon className="mt-0.5 size-3.5 shrink-0" />
            <span>
              {conflictingSessions.length === 1
                ? "1 other agent is"
                : `${conflictingSessions.length} other agents are`}{" "}
              working in this directory, so writes may conflict.{" "}
              {workspaceRecovery ? (
                "Name a git branch to work in an isolated copy."
              ) : (
                <>
                  Name a {usingSourceWorktree ? "different git branch" : "git branch"} under
                  Advanced settings to work in an isolated copy.
                </>
              )}
            </span>
          </p>
        )}

        {checkingSubagents && sourceChildrenError === null && (
          <p
            className="text-sm text-muted-foreground"
            data-testid="fork-session-subagent-check-pending"
          >
            Checking whether sub-agents are still running in the original session…
          </p>
        )}

        {sourceChildrenError !== null && (
          <p
            className="flex items-start gap-1.5 text-sm text-muted-foreground"
            data-testid="fork-session-subagent-check-failed"
          >
            <InfoIcon className="mt-0.5 size-3.5 shrink-0" />
            <span>
              Couldn't check whether sub-agents are still running in the original session. Any that
              are stay with it, so their results will arrive there, not in the clone.
            </span>
          </p>
        )}

        {subagentsUnknown && (
          <p
            className="flex items-start gap-1.5 text-sm text-muted-foreground"
            data-testid="fork-session-subagent-unknown"
          >
            <InfoIcon className="mt-0.5 size-3.5 shrink-0" />
            <span>
              Sub-agents still running in the original session stay with it, so their results will
              arrive there, not in the clone.
            </span>
          </p>
        )}

        {runningSubagentCount > 0 && (
          <p
            className="flex items-start gap-1.5 text-sm text-warning"
            data-testid="fork-session-subagent-hint"
          >
            <AlertTriangleIcon className="mt-0.5 size-3.5 shrink-0" />
            <span>
              {runningSubagentCount === 1
                ? "1 sub-agent is still running. It stays with the original session, so its result will arrive there, not in the clone."
                : `${runningSubagentCount} sub-agents are still running. They stay with the original session, so their results will arrive there, not in the clone.`}
            </span>
          </p>
        )}

        {/* Name and (for coding sources) working directory + git worktree
              live behind Advanced, collapsed by default — everything here
              prefills sensibly, so the common path needs no input. Mirrors
              NewChatDialog's advanced toggle. */}
        <div className="flex flex-col gap-4">
          <button
            type="button"
            onClick={() => setShowAdvanced((v) => !v)}
            className="flex cursor-pointer select-text items-center gap-1 self-start text-sm font-medium text-foreground transition hover:text-foreground"
            data-testid="fork-session-advanced-toggle"
            aria-expanded={showAdvanced}
            aria-controls="fork-session-advanced-content"
          >
            {showAdvanced ? (
              <ChevronUpIcon className="size-3.5" />
            ) : (
              <ChevronDownIcon className="size-3.5" />
            )}
            Advanced settings
          </button>

          {showAdvanced && (
            <div
              id="fork-session-advanced-content"
              className="flex flex-col gap-4"
              data-testid="fork-session-advanced-content"
            >
              <div className="flex flex-col gap-1.5">
                <label
                  htmlFor="fork-session-title"
                  className="text-sm font-medium text-muted-foreground"
                >
                  Name (optional)
                </label>
                <input
                  id="fork-session-title"
                  data-testid="fork-session-title-input"
                  type="text"
                  value={title}
                  onChange={(e) => setTitle(e.target.value)}
                  onCompositionStart={() => {
                    isComposingRef.current = true;
                  }}
                  onCompositionEnd={() => {
                    isComposingRef.current = false;
                  }}
                  onKeyDown={(e) => {
                    if (isImeCompositionKeyEvent(e, isComposingRef.current)) return;
                    if (e.key === "Enter" && !busy) handleFork();
                  }}
                  placeholder={namePlaceholder}
                  className="rounded-md border border-input bg-background px-3 py-2 font-mono text-sm outline-none transition-colors focus-visible:border-ring"
                />
              </div>

              {/* Sandbox repository — the sandbox counterpart of the working
                  directory. The sandbox doesn't exist yet, so there is no
                  path to browse: the workspace is specified as a repository
                  the server clones into it. */}
              {isCodingSource && !sandboxSelected && !workspaceRecovery && (
                <>
                  {!directoryAtTop && directoryField}
                  {worktreeField}
                </>
              )}
            </div>
          )}
        </div>
      </div>

      {error !== null && (
        <p data-testid="fork-session-error" className="text-sm text-destructive">
          {error}
        </p>
      )}

      {request && (
        <p className="text-sm text-muted-foreground">
          Large sessions can take a minute. You can close this, and it continues in the background.
        </p>
      )}

      <DialogFooter>
        <Button variant="ghost" onClick={onClose} disabled={submitting}>
          {request ? "Close" : "Cancel"}
        </Button>
        <Button
          data-testid="fork-session-submit"
          onClick={handleFork}
          loading={busy}
          disabled={submitPending}
          // Greyed but clickable: a blocked click points at the missing field.
          aria-disabled={!canSubmit || undefined}
          className="aria-disabled:opacity-50"
        >
          {workspaceRecovery ? "Continue" : isCodingSource ? "Clone & start" : "Clone"}
        </Button>
      </DialogFooter>
    </>
  );
}

/**
 * Clone/fork dialog for a session — the header menu's Clone surface.
 * A thin `Dialog` shell (title + info tooltip) around
 * {@link ForkSessionForm}, which holds all the fork logic and state.
 * The form lives inside `DialogContent`, so closing the dialog unmounts
 * and resets it.
 *
 * @param sourceSessionId - Session being forked.
 * @param sourceTitle - Source title, used to prefill the fork's name.
 * @param sourceWorkspace - Source workspace; presence marks a coding source
 *   (shows the host/dir fields) and seeds the directory default.
 * @param sourceHostId - Source host; default host when it is online.
 * @param sourceGitBranch - Source git branch; drives the worktree prefill
 *   and the base ref for a renamed worktree branch.
 * @param upToResponseId - Truncation point for a "fork from here" opened
 *   from a message's actions: the fork copies history only up to and
 *   including this response. `null` / omitted clones the full history.
 * @param open - Whether the dialog is visible.
 * @param onOpenChange - Visibility setter (Radix-controlled).
 */
export function ForkSessionDialog({
  sourceSessionId,
  sourceTitle,
  sourceWorkspace,
  sourceHostId,
  sourceGitBranch,
  upToResponseId,
  workspaceRecovery = false,
  open,
  onOpenChange,
}: {
  sourceSessionId: string;
  sourceTitle?: string | null;
  sourceWorkspace?: string | null;
  sourceHostId?: string | null;
  sourceGitBranch?: string | null;
  upToResponseId?: string | null;
  workspaceRecovery?: boolean;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}) {
  const truncated = upToResponseId != null;
  // Shown in the title's info tooltip (and a visually-hidden DialogDescription
  // for screen readers). Coding sources also start on a picked host/directory.
  const cloneDescription = `${
    truncated
      ? "Copies this session's history up to the selected response into a new session you own — messages after it aren't carried over"
      : "Copies this session's history into a new session you own"
  }${
    sourceWorkspace ? ", then starts it on the host and directory you pick" : ""
  }. Comments aren't copied, and changes in the clone won't affect the original.`;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        data-testid="fork-session-dialog"
        className="flex max-h-[85vh] flex-col gap-4 sm:max-w-lg"
      >
        <DialogHeader>
          <DialogTitle className="flex items-center gap-1.5">
            {workspaceRecovery
              ? "Continue in another directory"
              : truncated
                ? "Fork from this response"
                : "Clone session"}
            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  aria-label="What does cloning do?"
                  data-testid="fork-session-info"
                  // tabIndex=-1 keeps the dialog's open-autofocus (and tabbing)
                  // off this icon, so the tooltip only opens on hover — not the
                  // moment the modal appears. The same text lives in the
                  // sr-only DialogDescription below, so AT users still get it.
                  tabIndex={-1}
                  className="cursor-pointer text-muted-foreground transition-colors hover:text-foreground"
                >
                  <InfoIcon className="size-4" />
                </button>
              </TooltipTrigger>
              <TooltipContent>{cloneDescription}</TooltipContent>
            </Tooltip>
          </DialogTitle>
          <DialogDescription className={workspaceRecovery ? undefined : "sr-only"}>
            {workspaceRecovery
              ? "Choose an existing directory to continue this conversation in a new session, optionally in a new git worktree. Files from the missing workspace won’t be restored."
              : cloneDescription}
          </DialogDescription>
        </DialogHeader>
        <ForkSessionForm
          sourceSessionId={sourceSessionId}
          sourceTitle={sourceTitle}
          sourceWorkspace={sourceWorkspace}
          sourceHostId={sourceHostId}
          sourceGitBranch={sourceGitBranch}
          upToResponseId={upToResponseId}
          workspaceRecovery={workspaceRecovery}
          visible={open}
          onClose={() => onOpenChange(false)}
        />
      </DialogContent>
    </Dialog>
  );
}
