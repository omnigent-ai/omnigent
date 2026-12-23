// Project settings dialog: edits the stored defaults (`config`) the new-session
// composer prefills (host, workspace, agent, worktree and base branch, and a model
// and effort for native harnesses), shown with the project's last start applied.

import { replaceEqualDeep, useQueryClient } from "@tanstack/react-query";
import { ChevronDownIcon } from "lucide-react";
import { type FormEvent, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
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
import { identityPermissionModes } from "@/projectHome/FactoryIdentitySettings";
import { FactoryOptInField } from "@/projectHome/FactoryOptInField";
import { Switch } from "@/components/ui/switch";
import { useProjectConfig, useUpdateProjectConfig } from "@/hooks/useConversations";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import { useAgentModelChoices } from "@/hooks/useAgentModelChoices";
import { useStableCallback } from "@/hooks/useStableCallback";
import { useHosts } from "@/hooks/useHosts";
import { selectableSessionAgents } from "@/lib/agentGrouping";
import { isFeatureEnabled, sandboxOptionLabel } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { readAlwaysUseWorktree } from "@/lib/worktreeDefaultPreferences";
import { SANDBOX_HOST_CHOICE } from "@/lib/hostPreferences";
import { getCliServerUrl } from "@/lib/host";
import { useFactoryRoleModes } from "@/lib/agentLabels";
import { normalizeEffortLabel } from "@/lib/composerModelLabel";
import {
  factoryRuntimeConfigChanged,
  factoryRuntimeConfigIssue,
  type FactoryRuntimeConfigIssue,
} from "@/lib/factoryRuntimeConfig";
import { factoryKeys } from "@/lib/factoryApi";
import { isNativeCodingAgent } from "@/lib/nativeCodingAgents";
import type { ProjectConfig } from "@/lib/projectsApi";
import type { LastSandboxRepo } from "@/lib/repoPreferences";
import {
  isSandboxRepoInCatalog,
  repoIdentity,
  sandboxRepoProblem,
} from "@/lib/sandboxRepositories";
import {
  clearProjectLaunchDefaults,
  onProjectLaunchDefaultsCleared,
  projectConfigWithLaunch,
  readProjectLaunchDefaults,
} from "@/lib/projectLaunchPreferences";
import { shouldGuardDialogDismiss } from "@/lib/dialogDismissGuard";
import { AgentHarnessPicker, ConnectHostDialog } from "./NewChatDialog";
import { SandboxRepositoryPicker } from "./SandboxRepositoryPicker";
import { WorkspacePickerDialog } from "./WorkspacePickerDialog";

const NONE = "__none__";
const CONNECT_HOST = "__connect_host__";

/** A labeled row: label + optional hint on the left, the control on the right. */
function Field({
  label,
  hint,
  htmlFor,
  children,
}: {
  label: string;
  hint?: string;
  htmlFor?: string;
  children: React.ReactNode;
}) {
  return (
    <div className="flex flex-col gap-1.5 sm:flex-row sm:items-start sm:justify-between sm:gap-4">
      <label htmlFor={htmlFor} className="flex flex-col pt-1.5">
        <span className="font-medium text-ui">{label}</span>
        {hint && <span className="text-muted-foreground text-sm">{hint}</span>}
      </label>
      <div className="sm:w-64">{children}</div>
    </div>
  );
}

/** Trim a text input to `undefined` when blank, so an empty field stores no
 *  default (an unset key) rather than an empty string. */
function trimOrUndef(value: string): string | undefined {
  const trimmed = value.trim();
  return trimmed === "" ? undefined : trimmed;
}

function repositorySelection(repository: ProjectConfig["repository"]): LastSandboxRepo | undefined {
  return typeof repository?.url === "string" && repository.url
    ? {
        url: repository.url,
        branch: typeof repository.branch === "string" ? repository.branch : "",
      }
    : undefined;
}

export function ProjectSettingsDialog({
  open,
  onOpenChange,
  projectId,
  projectName,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  projectId: string;
  projectName: string;
}) {
  const {
    data: stored,
    isLoading,
    isFetching,
    isError,
  } = useProjectConfig(open ? projectId : null);
  // A failed read must not turn a config replacement into an accidental reset.
  const loadFailed = isError;
  // The project's last start fills the fields, as it does the composer, until
  // the stored settings are edited after it; saving makes it the stored settings.
  const [launchClears, setLaunchClears] = useState(0);
  useEffect(() => onProjectLaunchDefaultsCleared(() => setLaunchClears((count) => count + 1)), []);
  const launch = useMemo(() => {
    void launchClears;
    return open && projectId !== null && stored !== undefined
      ? readProjectLaunchDefaults(projectId, stored)
      : null;
  }, [open, projectId, stored, launchClears]);
  const queryClient = useQueryClient();
  const updateConfig = useUpdateProjectConfig();
  const hosts = useHosts();
  // Pin the stored default agent into discovery so an already-configured
  // session-scoped agent (archived / paginated out of the scan) still
  // resolves here — matching what the composer's prefill will see.
  const { data: agents, isPlaceholderData: agentsArePlaceholder } = useAvailableAgents({
    pinnedAgentIds: [stored?.agent_id, launch?.agentId].filter((id): id is string => id != null),
  });
  const info = useServerInfo();
  const roleModes = useFactoryRoleModes();
  // Sandbox is only a real default when the server can provision managed
  // sandbox hosts — mirror the composer's gate so we don't offer a target that
  // can only fail on create.
  const managedSandboxesEnabled = info !== "loading" && info.managed_sandboxes_enabled;
  const sandboxProvider = info !== "loading" ? info.sandbox_provider : null;

  // Draft fields. Seeded from the stored config each time the dialog opens (or
  // the fetched config arrives); local until saved.
  const [hostId, setHostId] = useState<string>(NONE);
  const [workspace, setWorkspace] = useState("");
  const [workspaceHostId, setWorkspaceHostId] = useState<string | null>(null);
  // Worktree default for the project. The toggle seeds from the project's
  // stored value when set, else from the user-global "always use a worktree"
  // default (Settings › Git). On save it stays "inherit" (stores nothing) while
  // it matches the global default, and stores an explicit true/false only to
  // override it — so a project can force a worktree on or opt out of a global on.
  const [useWorktree, setUseWorktree] = useState(false);
  // Base branch a new worktree forks from; blank stores no default (falls
  // through to the user-global default in Settings › Git). Only meaningful
  // alongside the worktree default, but kept independent so it survives toggling.
  const [baseBranch, setBaseBranch] = useState("");
  const [agentId, setAgentId] = useState<string | null>(null);
  const [permissionMode, setPermissionMode] = useState(NONE);
  // Default model for new sessions, only meaningful when the default agent is
  // a native harness with a model choice; NONE stores no default (unset key).
  const [model, setModel] = useState<string>(NONE);
  // Default reasoning effort, offered alongside the model for harnesses with an
  // effort ladder; NONE stores no default (unset key).
  const [effort, setEffort] = useState<string>(NONE);
  const [workspaceOpen, setWorkspaceOpen] = useState(false);
  const [connectOpen, setConnectOpen] = useState(false);
  const [factoryStatus, setFactoryStatus] = useState<{
    projectId: string;
    enabled: boolean;
  } | null>(null);
  const [runtimeIssue, setRuntimeIssue] = useState<FactoryRuntimeConfigIssue | null>(null);
  const [factoryPending, setFactoryPending] = useState(false);
  // The save's detached config refetch can settle after the Factory request.
  const inputsDisabled = isFetching || updateConfig.isPending || factoryPending;
  const [placementChanged, setPlacementChanged] = useState(false);
  // A Factory project's repository: the picked one, else a URL typed but not added.
  const [repositories, setRepositories] = useState<LastSandboxRepo[]>([]);
  const [pendingRepoUrl, setPendingRepoUrl] = useState("");
  const [repositoryChanged, setRepositoryChanged] = useState(false);
  const [repositoryProblem, setRepositoryProblem] = useState<string | null>(null);
  const reportFactoryEnabled = useCallback(
    (enabled: boolean) => {
      if (projectId !== null) setFactoryStatus({ projectId, enabled });
    },
    [projectId],
  );
  const storedFactoryEnabled =
    (stored as (ProjectConfig & { factory?: { enabled?: unknown } }) | undefined)?.factory
      ?.enabled === true;
  const factoryEnabled =
    isFeatureEnabled(info, "factory") &&
    (factoryStatus?.projectId === projectId ? factoryStatus.enabled : storedFactoryEnabled);
  const selectHost = (nextHostId: string, clearWorkspace = factoryEnabled) => {
    if (nextHostId !== hostId && clearWorkspace) {
      setWorkspace("");
      setWorkspaceHostId(null);
    }
    setHostId(nextHostId);
    setPlacementChanged(true);
    setRuntimeIssue(null);
  };

  // The agent picker and the host Select portal their dropdowns OUTSIDE
  // DialogContent, so their dismiss (pick an option / click the body while
  // open) can bubble up as an outside-interaction and close the whole modal.
  // Track open dropdowns + a grace window and swallow only those dismisses —
  // real backdrop clicks and Escape still close. (Mirrors the scheduled-task
  // dialog, whose guard helper we reuse.) Making the picker's dropdown modal is
  // what lets it scroll inside the Dialog's scroll-lock; this guard is the
  // trade-off that keeps that modal dropdown from closing the settings dialog.
  const dropdownOpenCountRef = useRef(0);
  const dropdownClosedAtRef = useRef(0);
  const onDropdownOpenChange = (isOpen: boolean) => {
    if (isOpen) {
      dropdownOpenCountRef.current += 1;
    } else {
      dropdownOpenCountRef.current = Math.max(0, dropdownOpenCountRef.current - 1);
      dropdownClosedAtRef.current = Date.now();
    }
  };
  const guardDialogDismiss = (event: {
    target: EventTarget | null;
    preventDefault: () => void;
  }) => {
    if (workspaceOpen || connectOpen) {
      event.preventDefault();
      return;
    }
    if (
      shouldGuardDialogDismiss(event.target, {
        selectOpen: dropdownOpenCountRef.current > 0,
        msSinceSelectClose: Date.now() - dropdownClosedAtRef.current,
      })
    ) {
      event.preventDefault();
    }
  };

  useEffect(() => {
    if (!open) return;
    // Don't seed a blank draft from a failed load — Save is blocked anyway, and
    // clobbering the fields would risk sending `{}` if the guard ever regressed.
    if (loadFailed) return;
    const c: ProjectConfig = projectConfigWithLaunch(stored ?? {}, launch);
    setHostId(c.host_type === "managed" ? SANDBOX_HOST_CHOICE : (c.host_id ?? NONE));
    setWorkspace(c.workspace ?? "");
    setWorkspaceHostId(c.workspace ? (c.host_id ?? null) : null);
    setUseWorktree(c.use_worktree ?? readAlwaysUseWorktree());
    setBaseBranch(c.base_branch ?? "");
    setAgentId(c.agent_id ?? null);
    setPermissionMode(c.permission_mode ?? NONE);
    setModel(c.model ?? NONE);
    // The server stores config untyped, so ignore a malformed effort.
    setEffort(typeof c.effort === "string" && c.effort ? c.effort : NONE);
    // Likewise ignore a malformed repository.
    const repository = repositorySelection(c.repository);
    setRepositories(repository ? [repository] : []);
    setPendingRepoUrl("");
    setRepositoryChanged(false);
    setRepositoryProblem(null);
    setWorkspaceOpen(false);
    setConnectOpen(false);
    setRuntimeIssue(null);
    setPlacementChanged(false);
  }, [open, stored, loadFailed, launch]);

  const closeForLead = useStableCallback(() => {
    // Keep edits made while Factory was saving or starting the Lead.
    // The launch override may have been cleared before the next render.
    const seeded = projectConfigWithLaunch(
      stored ?? {},
      readProjectLaunchDefaults(projectId, stored ?? {}),
    );
    if (
      !open ||
      placementChanged ||
      modeEdited ||
      (repositoryVisible && repositoryChanged) ||
      useWorktree !== (seeded.use_worktree ?? readAlwaysUseWorktree()) ||
      baseBranch !== (seeded.base_branch ?? "") ||
      agentId !== (seeded.agent_id ?? null) ||
      model !== (seeded.model ?? NONE) ||
      effort !== (seeded.effort || NONE)
    )
      return false;
    onOpenChange(false);
    return true;
  });

  const saveSettings = async (enablingFactory = false) => {
    // Guard against submitting a blank draft seeded from a failed load, which
    // the server would read as "clear the stored defaults".
    if (loadFailed || isLoading) return;
    // A last-start agent that no longer exists saves as the stored agent, even
    // before the fallback effect below has re-rendered the field.
    const savedAgentId = launchAgentGone ? (stored?.agent_id ?? null) : agentId;
    // Preserve keys owned by other dialogs and replace only this form's fields,
    // starting from what the fields were filled in with when saving that agent,
    // so an agent still resolving keeps its own model and effort (agentUnresolved).
    const seeded = projectConfigWithLaunch(stored ?? {}, launch);
    const config: ProjectConfig = {
      ...(savedAgentId === (seeded.agent_id ?? null) ? seeded : (stored ?? {})),
    };
    if (!placementChanged) {
      if (seeded.host_type !== undefined) config.host_type = seeded.host_type;
      else delete config.host_type;
      if (seeded.host_id !== undefined) config.host_id = seeded.host_id;
      else delete config.host_id;
      if (seeded.workspace !== undefined) config.workspace = seeded.workspace;
      else delete config.workspace;
    } else {
      if (hostId !== NONE) config.host_id = hostId;
      else delete config.host_id;
      if (hostId !== SANDBOX_HOST_CHOICE) delete config.host_type;
      // A workspace is host-relative and only meaningful with a concrete host —
      // don't persist a stale path from a since-cleared host, and drop it for the
      // sandbox (a sandbox create provisions its own workspace and ignores this).
      const ws =
        hostId !== NONE && hostId !== SANDBOX_HOST_CHOICE ? trimOrUndef(workspace) : undefined;
      if (ws) config.workspace = ws;
      else delete config.workspace;
    }
    if (savedAgentId) config.agent_id = savedAgentId;
    else delete config.agent_id;
    // Enabling Factory preserves untouched explicit preferences; plain Save
    // stores only overrides of the user-global default.
    if (enablingFactory && useWorktree === seeded.use_worktree) config.use_worktree = useWorktree;
    else if (useWorktree !== readAlwaysUseWorktree()) config.use_worktree = useWorktree;
    else delete config.use_worktree;
    // A base branch only forks a worktree, so it's only meaningful when the
    // worktree default is on — drop it otherwise so it can't linger as a stale,
    // invisible default after the toggle is turned off.
    const base = useWorktree ? trimOrUndef(baseBranch) : undefined;
    if (base) config.base_branch = base;
    else delete config.base_branch;
    // A model default is only meaningful for an agent whose harness takes a
    // model override — drop it otherwise so a stale alias can't linger after
    // the default agent changes to one without a model choice. While the
    // stored default agent hasn't resolved from discovery yet, its capability
    // is unknowable — keep the stored model (already in the spread) so an
    // unrelated save during that window can't silently delete a valid default.
    const agentUnresolved = agentId != null && selectedAgent === null;
    if (supportsModelDefault && model !== NONE) config.model = model;
    else if (!agentUnresolved) delete config.model;
    if (supportsEffortDefault && effortValue !== NONE) config.effort = effortValue;
    else if (!agentUnresolved) delete config.effort;
    if (repositoryVisible && repositoryEdited) {
      if (freeFormRepositoryVisible && repositories.length > 0 && pendingRepoUrl.trim() !== "") {
        setRepositoryProblem(
          sandboxRepoProblem(pendingRepoUrl, "")?.message ??
            "Add or clear the repository URL before saving.",
        );
        return;
      }
      const url = repositoryDraft.url.trim();
      const branch = catalogMode ? "" : repositoryDraft.branch.trim();
      if (catalogMode && unsupportedRepository && repositoryUrlEdited) {
        setRepositoryProblem(unsupportedRepositoryMessage);
        return;
      }
      const problem = sandboxRepoProblem(url, branch);
      setRepositoryProblem(problem?.message ?? null);
      if (problem) return;
      if (url) config.repository = branch ? { url, branch } : { url };
      else delete config.repository;
    }

    if (modeEdited) {
      if (permissionMode === NONE) delete config.permission_mode;
      else config.permission_mode = permissionMode;
    }

    const runtimeChanged = factoryRuntimeConfigChanged(stored ?? {}, config);
    const workspaceChangedHosts =
      (factoryEnabled || enablingFactory) &&
      runtimeChanged &&
      config.workspace !== undefined &&
      workspaceHostId !== config.host_id;
    const runtimeConfig = workspaceChangedHosts ? { ...config, workspace: undefined } : config;
    const issue =
      enablingFactory || (factoryEnabled && runtimeChanged)
        ? factoryRuntimeConfigIssue(runtimeConfig)
        : null;
    if (workspaceChangedHosts) {
      setWorkspace("");
      setWorkspaceHostId(null);
    }
    setRuntimeIssue(issue);
    if (issue) return;

    const unchanged = enablingFactory && stored && replaceEqualDeep(stored, config) === stored;
    const project = unchanged
      ? { id: projectId, config: stored }
      : await updateConfig.mutateAsync({ id: projectId, name: projectName, config });
    if (modeEdited)
      void queryClient.invalidateQueries({ queryKey: factoryKeys.identities(project.id) });
    // Saved settings replace the last start, even when they match its original settings.
    if (projectId !== null) clearProjectLaunchDefaults(projectId);
    if (!enablingFactory) onOpenChange(false);
    return project.config ?? config;
  };
  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    // The mutation displays save errors in the dialog.
    void saveSettings().catch(() => undefined);
  };

  // Offer only online hosts (an offline host can only fail on create), plus the
  // sandbox when the server supports it. If the project's stored host is no
  // longer online, keep it as a labeled fallback item so opening + saving the
  // dialog doesn't silently drop the saved default.
  const onlineHosts = (hosts.data ?? []).filter((h) => h.status === "online");
  const storedHostMissing =
    hostId !== NONE &&
    hostId !== SANDBOX_HOST_CHOICE &&
    !onlineHosts.some((h) => h.host_id === hostId);
  // The filesystem browser needs a concrete, online host to list against — so
  // it's only offered when a real host is the default (not sandbox / no-default
  // / an offline stored host). Otherwise the field is a plain path input.
  const browsableHostId =
    hostId !== NONE && hostId !== SANDBOX_HOST_CHOICE && !storedHostMissing ? hostId : null;

  // Agent picker groups, mirroring the composer's split (native harness CLIs vs
  // SDK / bundle agents). The picker takes both lists and a selection.
  // Same resolver as the composer's picker (selectableSessionAgents): the two
  // surfaces must offer the SAME set, or a project could pin a default the
  // composer refuses to show — and then silently substitutes another for.
  const agentList = useMemo(() => selectableSessionAgents(agents ?? []), [agents]);
  const harnessEntries = useMemo(() => agentList.filter(isNativeCodingAgent), [agentList]);
  const agentEntries = useMemo(() => agentList.filter((a) => !isNativeCodingAgent(a)), [agentList]);
  const selectedAgent = agentList.find((a) => a.id === agentId) ?? null;
  const supportsProjectModes =
    factoryEnabled && info !== "loading" && info.factory_project_permission_modes === true;
  const permissionModes = supportsProjectModes
    ? identityPermissionModes(stored?.harness, roleModes)
    : [];
  const modeUnavailable =
    permissionMode !== NONE && !permissionModes.some(({ value }) => value === permissionMode);
  const modeEdited = supportsProjectModes && permissionMode !== (stored?.permission_mode ?? NONE);
  const agentLabel = selectedAgent ? selectedAgent.display_name : "No default";
  // Like the composer, fall back to the stored agent when the last start's agent
  // no longer exists, while the field still holds it.
  const launchAgentGone =
    launch?.agentId != null &&
    agentId === launch.agentId &&
    agents !== undefined &&
    !agentsArePlaceholder &&
    selectedAgent === null;
  useEffect(() => {
    if (!launchAgentGone) return;
    setAgentId(stored?.agent_id ?? null);
    setModel(stored?.model ?? NONE);
    setEffort(typeof stored?.effort === "string" && stored.effort ? stored.effort : NONE);
  }, [launchAgentGone, stored]);
  // Live host-resolved model options. The project's default host when set,
  // else the first online host (the composer's auto-pick) — without the
  // fallback a Codex project (no static catalog) could never populate the
  // picker unless a host default was also stored.
  const modelCatalogHostId = browsableHostId ?? onlineHosts[0]?.host_id ?? null;
  const choices = useAgentModelChoices(selectedAgent, modelCatalogHostId);
  const { modelOptions } = choices;
  const pinned = (value: string) => (value === NONE ? null : value);
  // Keep a stored model the current options don't list as a labeled fallback
  // item, so opening + saving the dialog doesn't silently drop the default.
  const storedModelMissing = model !== NONE && !modelOptions.some((m) => m.id === model);
  // With no catalog resolved and nothing stored, the select could only offer
  // "No default" — an action it can't perform. Degrade honestly (documented
  // catalog gap for host-resolved harnesses): disable it and say why, rather
  // than hide the field the harness legitimately supports.
  const modelPickerEmpty = modelOptions.length === 0 && model === NONE;
  // Offer the control only for a model-taking harness; when it can only render
  // "No default" it stays visible but disabled with an explanatory hint.
  const supportsModelDefault = choices.harnessTakesModel;
  // A stored level a known ladder lacks would never apply, so show and save no default.
  const shown = choices.shownEffort(pinned(effort), pinned(model));
  const effortOptions = shown.options;
  const supportsEffortDefault = effortOptions !== null;
  const effortValue = shown.value ?? NONE;
  const effortDropped = shown.dropped;
  const storedEffortMissing = shown.missing;
  const effortPickerEmpty = (effortOptions ?? []).length === 0 && effortValue === NONE;
  const selectModel = (next: string) => {
    setModel(next);
    // Keep only the shown level, and only if the new model's ladder can run it.
    if (choices.effortClearsOnModel(pinned(effortValue), pinned(next))) setEffort(NONE);
  };
  // The host the agent picker's readiness badges check against (its config
  // hints show whether a harness is set up there). Null when no concrete host.
  const warningHost = onlineHosts.find((h) => h.host_id === browsableHostId) ?? null;
  const offered = info !== "loading" ? info.sandbox_providers : undefined;
  const savedProvider = stored?.sandbox_provider;
  const effectiveProvider =
    savedProvider != null && (!offered?.length || offered.includes(savedProvider))
      ? savedProvider
      : sandboxProvider;
  const repositoryCatalog =
    info !== "loading" && effectiveProvider
      ? (info.sandbox_provider_capabilities?.[effectiveProvider]?.repo_catalog ?? [])
      : [];
  const catalogMode = hostId === SANDBOX_HOST_CHOICE && repositoryCatalog.length > 0;
  const repositoryVisible = factoryEnabled && hostId === SANDBOX_HOST_CHOICE;
  const freeFormRepositoryVisible = repositoryVisible && !catalogMode;
  const repositoryDraft = repositories[0] ?? {
    url: freeFormRepositoryVisible ? pendingRepoUrl : "",
    branch: "",
  };
  const savedRepository = repositorySelection(stored?.repository);
  const catalogRepository = repositoryCatalog.find((repo) =>
    isSandboxRepoInCatalog(repositoryDraft.url, [repo]),
  );
  const unsupportedRepository = catalogMode && repositoryDraft.url !== "" && !catalogRepository;
  const repositoryUrlEdited = repositoryDraft.url !== (savedRepository?.url ?? "");
  const repositoryEdited = freeFormRepositoryVisible
    ? repositoryChanged
    : repositoryUrlEdited || repositoryDraft.branch !== (savedRepository?.branch ?? "");
  const savedRepositoryBranch =
    catalogMode && !repositoryEdited ? savedRepository?.branch : undefined;
  const repositoryDescription =
    [
      unsupportedRepository && !repositoryProblem && "project-settings-repo-note",
      savedRepositoryBranch && "project-settings-repo-branch-note",
    ]
      .filter(Boolean)
      .join(" ") || undefined;
  const unsupportedRepositoryMessage = `${sandboxOptionLabel(effectiveProvider)} can't open this repository. Pick one above, or choose your own laptop or devbox under Host.`;

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        onClick={(e) => e.stopPropagation()}
        className="max-h-[85dvh] overflow-y-auto sm:max-w-lg"
        // Keep a nested dropdown's dismiss (pick an option, or click the modal
        // body while it's open) from closing the whole Dialog. See
        // `guardDialogDismiss`; real backdrop clicks and Escape still close.
        onPointerDownOutside={guardDialogDismiss}
        onInteractOutside={guardDialogDismiss}
      >
        <DialogHeader>
          <DialogTitle>Project settings</DialogTitle>
          <DialogDescription>
            Defaults for new sessions in <span className="font-medium">{projectName}</span>. Each is
            a starting point you can change per session.
          </DialogDescription>
          {launch !== null && (
            <p className="text-muted-foreground text-sm" data-testid="project-settings-last-start">
              Filled in from the last session you started in {projectName}.
            </p>
          )}
        </DialogHeader>
        <form onSubmit={onSubmit} className="flex flex-col gap-4">
          <Field label="Host" hint="Where new sessions run by default">
            <Select
              value={factoryEnabled && hostId === NONE ? "" : hostId}
              onValueChange={(nextHostId) => {
                if (nextHostId === CONNECT_HOST) {
                  setConnectOpen(true);
                  return;
                }
                selectHost(nextHostId);
              }}
              onOpenChange={onDropdownOpenChange}
              disabled={inputsDisabled}
            >
              <SelectTrigger
                className="w-full"
                data-testid="project-settings-host"
                aria-invalid={runtimeIssue?.field === "host"}
                aria-describedby={
                  runtimeIssue?.field === "host" ? "project-settings-host-error" : undefined
                }
              >
                <SelectValue placeholder="Choose a host" />
              </SelectTrigger>
              <SelectContent>
                {!factoryEnabled && (
                  <SelectItem value={NONE}>None, choose for each session</SelectItem>
                )}
                {managedSandboxesEnabled && (
                  <SelectItem value={SANDBOX_HOST_CHOICE}>
                    {sandboxOptionLabel(sandboxProvider)}
                  </SelectItem>
                )}
                {onlineHosts.map((h) => (
                  <SelectItem key={h.host_id} value={h.host_id}>
                    {h.name}
                  </SelectItem>
                ))}
                {storedHostMissing && (
                  <SelectItem value={hostId}>
                    {stored?.host_id === hostId ? `${hostId} (unavailable)` : hostId}
                  </SelectItem>
                )}
                <SelectSeparator />
                <SelectItem value={CONNECT_HOST} className="text-muted-foreground">
                  Connect new host
                </SelectItem>
              </SelectContent>
            </Select>
            {runtimeIssue?.field === "host" && (
              <p
                id="project-settings-host-error"
                className="mt-1.5 text-destructive text-sm"
                role="alert"
              >
                {runtimeIssue.message}
              </p>
            )}
          </Field>

          {(!factoryEnabled || hostId !== SANDBOX_HOST_CHOICE) && (
            <Field
              label="Working directory"
              hint={
                hostId === NONE
                  ? "Pick a host first"
                  : browsableHostId
                    ? "Browse the host or type a path"
                    : "Absolute path on the host"
              }
              htmlFor="project-settings-workspace"
            >
              {hostId === NONE ? (
                // Mirror the new-session composer: the working directory can only
                // be chosen once a host is selected (the file browser lists
                // against a concrete host, and a path is host-relative anyway).
                <p
                  className="rounded-md border border-dashed px-3 py-2 text-muted-foreground text-ui"
                  data-testid="project-settings-workspace"
                >
                  Pick a host first
                </p>
              ) : browsableHostId ? (
                // Browsing uses the shared full-screen picker; navigation is
                // provisional until the user confirms a folder.
                <div
                  className="relative flex flex-col gap-1.5"
                  data-testid="project-settings-workspace"
                >
                  <button
                    type="button"
                    onClick={() => setWorkspaceOpen(true)}
                    aria-expanded={workspaceOpen}
                    disabled={inputsDisabled}
                    className="flex h-8 w-full items-center justify-between gap-2 rounded-md border border-input bg-transparent px-3 text-ui outline-none disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    <span className={workspace ? "truncate" : "truncate text-muted-foreground"}>
                      {workspace || "Browse…"}
                    </span>
                    <ChevronDownIcon
                      className={`size-4 shrink-0 opacity-50 transition-transform ${
                        workspaceOpen ? "rotate-180" : ""
                      }`}
                    />
                  </button>
                  <WorkspacePickerDialog
                    open={workspaceOpen}
                    onOpenChange={setWorkspaceOpen}
                    hostId={browsableHostId}
                    initialPath={workspace}
                    onConfirm={(path) => {
                      setWorkspace(path);
                      setWorkspaceHostId(hostId);
                      setPlacementChanged(true);
                      setRuntimeIssue(null);
                    }}
                  />
                </div>
              ) : (
                // A host is picked but not browsable (sandbox / offline stored
                // host) — fall back to typing an absolute path.
                <input
                  id="project-settings-workspace"
                  data-testid="project-settings-workspace"
                  className="w-full rounded-md border bg-transparent px-3 py-2 text-ui outline-none disabled:cursor-not-allowed disabled:opacity-50"
                  placeholder="/path/to/repo"
                  value={workspace}
                  onChange={(e) => {
                    setWorkspace(e.target.value);
                    setWorkspaceHostId(hostId);
                    setPlacementChanged(true);
                    setRuntimeIssue(null);
                  }}
                  disabled={inputsDisabled}
                />
              )}
              {runtimeIssue?.field === "workspace" && (
                <p className="mt-1.5 text-destructive text-sm" role="alert">
                  {runtimeIssue.message}
                </p>
              )}
            </Field>
          )}

          {repositoryVisible && (
            <Field label="Repository" hint="Cloned into new sandbox sessions">
              <fieldset disabled={inputsDisabled} className="contents">
                {catalogMode ? (
                  <Select
                    value={catalogRepository?.url ?? (repositoryDraft.url || NONE)}
                    disabled={inputsDisabled}
                    onValueChange={(value) => {
                      setRepositories(
                        value === NONE
                          ? []
                          : [
                              savedRepository &&
                              repoIdentity(value) === repoIdentity(savedRepository.url)
                                ? savedRepository
                                : { url: value, branch: "" },
                            ],
                      );
                      setRepositoryChanged(true);
                      setRepositoryProblem(null);
                    }}
                    onOpenChange={onDropdownOpenChange}
                  >
                    <SelectTrigger
                      aria-label="Repository"
                      aria-describedby={repositoryDescription}
                      className="w-full"
                    >
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value={NONE}>Provider default</SelectItem>
                      {unsupportedRepository && (
                        <SelectItem value={repositoryDraft.url} disabled>
                          {repositoryDraft.url}
                        </SelectItem>
                      )}
                      {repositoryCatalog.map((repo) => (
                        <SelectItem key={repo.url} value={repo.url}>
                          {repo.name}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                ) : (
                  <SandboxRepositoryPicker
                    selections={repositories}
                    onChange={(next) => {
                      setRepositories(next);
                      if (
                        next.some((repo) => repoIdentity(repo.url) === repoIdentity(pendingRepoUrl))
                      )
                        setPendingRepoUrl("");
                      setRepositoryChanged(true);
                      setRepositoryProblem(null);
                    }}
                    maxRepos={1}
                    pendingUrl={pendingRepoUrl}
                    onPendingUrlChange={(url) => {
                      setPendingRepoUrl(url);
                      setRepositoryChanged(true);
                      setRepositoryProblem(null);
                    }}
                    testIdPrefix="project-settings-repo"
                  />
                )}
              </fieldset>
              {repositoryProblem && (
                <p className="mt-1.5 text-destructive text-sm" role="alert">
                  {repositoryProblem}
                </p>
              )}
              {unsupportedRepository && !repositoryProblem && (
                <p
                  className="mt-1.5 text-sm text-muted-foreground"
                  id="project-settings-repo-note"
                  data-testid="project-settings-repo-note"
                >
                  {unsupportedRepositoryMessage}
                </p>
              )}
              {savedRepositoryBranch && (
                <div className="mt-1.5 text-sm text-muted-foreground">
                  <p id="project-settings-repo-branch-note">
                    {sandboxOptionLabel(effectiveProvider)} can't start roles on a saved branch yet,
                    so roles won't start while {savedRepositoryBranch} is saved.
                  </p>
                  <Button
                    type="button"
                    variant="link"
                    size="xs"
                    className="h-auto p-0"
                    disabled={inputsDisabled}
                    onClick={() => {
                      setRepositories([{ url: repositoryDraft.url, branch: "" }]);
                      setRepositoryChanged(true);
                      setRepositoryProblem(null);
                    }}
                  >
                    Clear branch
                  </Button>
                </div>
              )}
            </Field>
          )}

          <Field
            label="Random worktree"
            hint="Start each new session in a fresh randomly-named git worktree (vs. directly in the workspace). Overrides the global default in Settings › Git."
          >
            <div className="flex sm:justify-end">
              <Switch
                data-testid="project-settings-worktree"
                checked={useWorktree}
                onCheckedChange={setUseWorktree}
                disabled={inputsDisabled}
              />
            </div>
          </Field>

          {useWorktree && (
            <Field
              label="Base branch"
              hint="Branch new worktrees fork from; blank uses the current branch"
              htmlFor="project-settings-base-branch"
            >
              <input
                id="project-settings-base-branch"
                data-testid="project-settings-base-branch"
                className="w-full rounded-md border bg-transparent px-3 py-2 text-ui outline-none disabled:cursor-not-allowed disabled:opacity-50"
                placeholder="e.g. main"
                value={baseBranch}
                onChange={(e) => setBaseBranch(e.target.value)}
                disabled={inputsDisabled}
              />
            </Field>
          )}

          <Field label="Agent" hint="Default agent / harness for new sessions">
            <div className="flex flex-col items-end gap-1" data-testid="project-settings-agent">
              <AgentHarnessPicker
                disabled={inputsDisabled}
                agentEntries={agentEntries}
                harnessEntries={harnessEntries}
                effectiveAgentId={agentId}
                agentLabel={agentLabel}
                hasAgents={agentList.length > 0}
                host={warningHost}
                onSelectAgent={(a) => {
                  // A model default belongs to the picked harness's vocab —
                  // don't carry an alias onto a different agent.
                  if (a.id !== agentId) {
                    setModel(NONE);
                    setEffort(NONE);
                  }
                  setAgentId(a.id);
                }}
                pendingAgent={null}
                pendingAgentId="__unused_pending_agent__"
                onSelectPending={() => {}}
                // No interactive create flow here, so hide the "Create custom
                // agent" action and leave the handler inert.
                onCreateCustomAgent={() => {}}
                allowCreateCustomAgent={false}
                sandboxSelected={hostId === SANDBOX_HOST_CHOICE}
                // Modal so the menu establishes its own scroll context and can
                // scroll inside the Dialog's scroll-lock (a non-modal dropdown
                // portals outside that lock and can't scroll). The dismiss
                // guard on DialogContent keeps this modal dropdown's own close
                // from bubbling up and closing the settings dialog.
                dropdownModal
                onOpenChange={onDropdownOpenChange}
                // Bound the menu height so it scrolls inside the modal instead
                // of running off the bottom; fixed width matches the composer.
                contentClassName="max-h-80 w-80"
                contentAlign="end"
                // Fill the field column and match the sibling <Select> triggers
                // (full width, bordered, h-8) so the control right-aligns with
                // the host / effort dropdowns instead of floating mid-row.
                triggerClassName="h-8 w-full justify-between rounded-md border border-input bg-transparent px-3 text-foreground hover:bg-transparent hover:text-foreground"
                triggerLabelClassName="max-w-none flex-1 text-ui"
                triggerIcon={
                  selectedAgent ? (
                    <span
                      className="flex size-4 shrink-0 items-center justify-center"
                      data-testid="project-settings-agent-icon"
                    >
                      <ComposerAgentIcon agent={selectedAgent} />
                    </span>
                  ) : undefined
                }
              />
              {agentId && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="h-auto p-0 text-muted-foreground text-sm hover:bg-transparent"
                  disabled={inputsDisabled}
                  onClick={() => {
                    setAgentId(null);
                    setModel(NONE);
                    setEffort(NONE);
                  }}
                >
                  Clear
                </Button>
              )}
            </div>
          </Field>

          {permissionModes.length > 0 && (
            <Field
              label="Default permission mode"
              htmlFor="project-settings-permission-mode"
              hint="Applies to roles without their own agent, harness or permission mode."
            >
              <Select
                value={modeUnavailable ? "" : permissionMode}
                onValueChange={setPermissionMode}
                onOpenChange={onDropdownOpenChange}
                disabled={inputsDisabled}
              >
                <SelectTrigger
                  className="w-full"
                  id="project-settings-permission-mode"
                  data-testid="project-settings-permission-mode"
                >
                  <SelectValue placeholder="Unavailable" />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value={NONE}>Agent / harness default</SelectItem>
                  {permissionModes.map(({ value, label }) => (
                    <SelectItem key={value} value={value}>
                      {label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </Field>
          )}

          {supportsProjectModes &&
            roleModes !== undefined &&
            permissionModes.length === 0 &&
            permissionMode !== NONE && (
              <Button
                type="button"
                variant="outline"
                disabled={inputsDisabled}
                onClick={() => setPermissionMode(NONE)}
              >
                Clear saved permission mode
              </Button>
            )}

          {supportsModelDefault && (
            <Field
              label="Model"
              hint={
                modelPickerEmpty
                  ? "No model catalog available — pick a Host default (or connect a host) to choose from its models"
                  : "Default model for new sessions with this agent"
              }
            >
              <Select
                value={model}
                onValueChange={selectModel}
                onOpenChange={onDropdownOpenChange}
                disabled={inputsDisabled || modelPickerEmpty}
              >
                <SelectTrigger className="w-full" data-testid="project-settings-model">
                  <SelectValue placeholder="No default" />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value={NONE}>No default</SelectItem>
                  {modelOptions.map((m) => (
                    <SelectItem key={m.id} value={m.id}>
                      {m.label}
                    </SelectItem>
                  ))}
                  {storedModelMissing && <SelectItem value={model}>{model}</SelectItem>}
                </SelectContent>
              </Select>
            </Field>
          )}

          {supportsEffortDefault && (
            <Field
              label="Effort"
              hint={
                effortDropped
                  ? `The saved effort (${normalizeEffortLabel(effort)}) isn't available for this model; saving clears it.`
                  : effortPickerEmpty
                    ? "Pick a model or connect a host to see effort levels."
                    : "Default reasoning effort for new sessions with this agent"
              }
            >
              <Select
                value={effortValue}
                onValueChange={setEffort}
                onOpenChange={onDropdownOpenChange}
                disabled={inputsDisabled || effortPickerEmpty}
              >
                <SelectTrigger className="w-full" data-testid="project-settings-effort">
                  <SelectValue placeholder="No default" />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value={NONE}>No default</SelectItem>
                  {(effortOptions ?? []).map((e) => (
                    <SelectItem key={e.value} value={e.value}>
                      {e.label}
                    </SelectItem>
                  ))}
                  {storedEffortMissing && (
                    <SelectItem value={effortValue}>{normalizeEffortLabel(effortValue)}</SelectItem>
                  )}
                </SelectContent>
              </Select>
            </Field>
          )}

          {projectId !== null && (
            <FactoryOptInField
              projectId={projectId}
              onOpenLead={closeForLead}
              onEnabledChange={reportFactoryEnabled}
              onPendingChange={setFactoryPending}
              prepareEnable={() => saveSettings(true)}
              disabled={updateConfig.isPending || (!factoryEnabled && (isLoading || loadFailed))}
            />
          )}

          {loadFailed && (
            <p
              className="text-destructive text-ui"
              role="alert"
              data-testid="project-settings-load-error"
            >
              Couldn't load this project's settings. Close and reopen to try again — saving is
              disabled so your existing defaults aren't overwritten.
            </p>
          )}
          {updateConfig.isError && (
            <p className="text-destructive text-ui" role="alert">
              {(updateConfig.error as Error).message}
            </p>
          )}

          <DialogFooter className="border-t-0 bg-transparent">
            <Button
              type="button"
              variant="ghost"
              onClick={() => onOpenChange(false)}
              disabled={updateConfig.isPending}
            >
              Cancel
            </Button>
            <Button
              type="submit"
              data-testid="project-settings-save"
              loading={updateConfig.isPending}
              disabled={inputsDisabled || loadFailed}
            >
              Save
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
      <ConnectHostDialog
        open={connectOpen}
        onOpenChange={setConnectOpen}
        serverUrl={getCliServerUrl()}
        onSshConnected={(connectedHostId) => {
          setConnectOpen(false);
          selectHost(connectedHostId, true);
        }}
      />
    </Dialog>
  );
}
