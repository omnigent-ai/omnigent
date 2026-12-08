// Project settings dialog: edits the stored defaults (`config`) the new-session
// composer prefills (host, workspace, agent, worktree and base branch, and a model
// and effort for native harnesses), shown with the project's last start applied.

import { ChevronDownIcon } from "lucide-react";
import { type FormEvent, useEffect, useMemo, useRef, useState } from "react";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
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
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { nativeEffortOptions } from "@/components/HarnessConfigControls";
import { useProjectConfig, useUpdateProjectConfig } from "@/hooks/useConversations";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import { useHostModelOptions, useHosts } from "@/hooks/useHosts";
import { selectableSessionAgents } from "@/lib/agentGrouping";
import { sandboxOptionLabel } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { readAlwaysUseWorktree } from "@/lib/worktreeDefaultPreferences";
import { SANDBOX_HOST_CHOICE } from "@/lib/hostPreferences";
import { CLAUDE_NATIVE_MODELS } from "@/lib/claudeNativeModels";
import { findNativeModelOption } from "@/lib/codexNativeModels";
import { normalizeEffortLabel } from "@/lib/composerModelLabel";
import {
  isNativeCodingAgent,
  nativeAgentHasCapability,
  nativeCodingAgentForAvailableAgent,
} from "@/lib/nativeCodingAgents";
import type { ProjectConfig } from "@/lib/projectsApi";
import {
  clearProjectLaunchDefaults,
  projectConfigWithLaunch,
  readProjectLaunchDefaults,
} from "@/lib/projectLaunchPreferences";
import { shouldGuardDialogDismiss } from "@/lib/dialogDismissGuard";
import {
  COMPACT_TOKENS_CLAUDE_NOTE,
  compactTokenSizes,
  compactTokensLabel,
} from "@/projectHome/IdentityCompactTokensField";
import { AgentHarnessPicker } from "./NewChatDialog";
import {
  ProjectProductApproversSection,
  ProjectReviewersSection,
  ProjectSharingSection,
} from "./ProjectSharing";
import { ProjectTransferSection } from "./ProjectTransfer";
import { WorkspacePickerDialog } from "./WorkspacePickerDialog";

/** Select sentinel for "no default" — Radix Select can't hold an empty value. */
const NONE = "__none__";

// The wake digest's hold, as the server reads it: whole minutes, clamped to 1–60.
const DIGEST_MINUTES_MIN = 1;
const DIGEST_MINUTES_MAX = 60;
const DEFAULT_DIGEST_MINUTES = 12;

/** The minutes field as the stored hold: rounded and kept in range; blank is the default. */
function digestMinutesValue(raw: string): number {
  const minutes = Math.round(Number(raw));
  if (!Number.isFinite(minutes) || minutes <= 0) return DEFAULT_DIGEST_MINUTES;
  return Math.min(DIGEST_MINUTES_MAX, Math.max(DIGEST_MINUTES_MIN, minutes));
}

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

export function ProjectSettingsDialog({
  open,
  onOpenChange,
  projectId,
  projectName,
  defaultsOnly = false,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Only the session defaults: the Rules page shows sharing and approvers itself. */
  defaultsOnly?: boolean;
  /** First-class project id, or `null` for a label-only folder (promoted on
   *  save — a row is created under `projectName` so its config can be stored). */
  projectId: string | null;
  projectName: string;
}) {
  // A label-only folder has no row to read; its config starts empty and the
  // save promotes it. Fetch only runs for a first-class project.
  const { data: stored, isLoading, isError } = useProjectConfig(open ? projectId : null);
  // A failed config GET for a first-class project must NOT be treated as "no
  // config" — saving the resulting blank draft would send `{}` and wipe the
  // project's stored defaults. Block Save (and surface the error) until the
  // fetch succeeds. A label-only folder (no id) has nothing to load, so it's
  // never in this state.
  const loadFailed = projectId !== null && isError;
  // The project's last start fills the fields, as it does the composer, until
  // the stored settings are edited after it; saving makes it the stored settings.
  const launch = useMemo(
    () =>
      open && projectId !== null && stored !== undefined
        ? readProjectLaunchDefaults(projectId, stored)
        : null,
    [open, projectId, stored],
  );
  const updateConfig = useUpdateProjectConfig();
  const hosts = useHosts();
  // Pin the stored default agent into discovery so an already-configured
  // session-scoped agent (archived / paginated out of the scan) still
  // resolves here — matching what the composer's prefill will see.
  const { data: agents, isPlaceholderData: agentsArePlaceholder } = useAvailableAgents({
    pinnedAgentIds: [stored?.agent_id, launch?.agentId].filter((id): id is string => id != null),
  });
  const info = useServerInfo();
  // A server without a memory store (or an older server) leaves every project's memory off.
  const memoryKilled = info !== "loading" && info.project_memory !== true;
  // Sandbox is only a real default when the server can provision managed
  // sandbox hosts — mirror the composer's gate so we don't offer a target that
  // can only fail on create.
  const managedSandboxesEnabled = info !== "loading" && info.managed_sandboxes_enabled;
  const sandboxProvider = info !== "loading" ? info.sandbox_provider : null;

  // Draft fields. Seeded from the stored config each time the dialog opens (or
  // the fetched config arrives); local until saved.
  const [hostId, setHostId] = useState<string>(NONE);
  const [workspace, setWorkspace] = useState("");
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
  // Default model for new sessions, only meaningful when the default agent is
  // a native harness with a model choice; NONE stores no default (unset key).
  const [model, setModel] = useState<string>(NONE);
  // Default reasoning effort, offered alongside the model for harnesses with an
  // effort ladder; NONE stores no default (unset key).
  const [effort, setEffort] = useState<string>(NONE);
  // The project's compaction size for its roles, as tokens; "" stores no default.
  const [compactTokens, setCompactTokens] = useState("");
  // Batching of routine ticket updates for roles: on/off, its hold in minutes, and the Lead.
  const [digestOn, setDigestOn] = useState(false);
  const [digestMinutes, setDigestMinutes] = useState(String(DEFAULT_DIGEST_MINUTES));
  const [digestLead, setDigestLead] = useState(false);
  const [workspaceOpen, setWorkspaceOpen] = useState(false);
  // Agent memory for the project's roles, on unless switched off, and the daily review
  // built on it, off unless turned on. A deployment's -memory turns memory off everywhere.
  const [memoryOn, setMemoryOn] = useState(true);
  const [memoryReviewOn, setMemoryReviewOn] = useState(false);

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
    if (workspaceOpen) {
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
    setHostId(c.host_id ?? NONE);
    setWorkspace(c.workspace ?? "");
    setUseWorktree(c.use_worktree ?? readAlwaysUseWorktree());
    setBaseBranch(c.base_branch ?? "");
    setAgentId(c.agent_id ?? null);
    setModel(c.model ?? NONE);
    // The server stores config untyped, so ignore a malformed effort.
    setEffort(typeof c.effort === "string" && c.effort ? c.effort : NONE);
    setCompactTokens(
      typeof c.role_compact_tokens === "number" && c.role_compact_tokens > 0
        ? String(c.role_compact_tokens)
        : "",
    );
    const digest = c.role_wake_digest;
    const storedMinutes = typeof digest?.minutes === "number" ? digest.minutes : 0;
    setDigestOn(storedMinutes > 0);
    setDigestMinutes(String(storedMinutes > 0 ? storedMinutes : DEFAULT_DIGEST_MINUTES));
    setDigestLead(digest?.lead === true);
    setMemoryOn(c.memory?.enabled !== false);
    setMemoryReviewOn(c.memory_review?.enabled === true);
    setWorkspaceOpen(false);
  }, [open, stored, loadFailed, launch]);

  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    // Guard against submitting a blank draft seeded from a failed load, which
    // the server would read as "clear the stored defaults".
    if (loadFailed) return;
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
    if (hostId !== NONE) config.host_id = hostId;
    else delete config.host_id;
    // A workspace is host-relative and only meaningful with a concrete host —
    // don't persist a stale path from a since-cleared host, and drop it for the
    // sandbox (a sandbox create provisions its own workspace and ignores this).
    const ws =
      hostId !== NONE && hostId !== SANDBOX_HOST_CHOICE ? trimOrUndef(workspace) : undefined;
    if (ws) config.workspace = ws;
    else delete config.workspace;
    if (savedAgentId) config.agent_id = savedAgentId;
    else delete config.agent_id;
    // Store the worktree choice only when it overrides the user-global default;
    // while it matches, leave the key unset so the project keeps inheriting
    // (and an all-default dialog still clears to {}).
    if (useWorktree !== readAlwaysUseWorktree()) config.use_worktree = useWorktree;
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
    if (compactTokens) config.role_compact_tokens = Number(compactTokens);
    else delete config.role_compact_tokens;
    if (digestOn) {
      config.role_wake_digest = { minutes: digestMinutesValue(digestMinutes), lead: digestLead };
    } else delete config.role_wake_digest;
    if (!defaultsOnly) {
      // On is the default, so only off is stored; the memories are kept either way.
      if (memoryOn) delete config.memory;
      else config.memory = { enabled: false };
      // The review keeps its schedule while switched off.
      const review = { ...(stored?.memory_review ?? {}), enabled: memoryOn && memoryReviewOn };
      if (review.enabled || Object.keys(review).length > 1) config.memory_review = review;
      else delete config.memory_review;
    }

    updateConfig.mutate(
      { id: projectId, name: projectName, config },
      {
        onSuccess: () => {
          // The saved settings replace the last start, even when they match the
          // settings it was recorded against.
          if (projectId !== null) clearProjectLaunchDefaults(projectId);
          onOpenChange(false);
        },
      },
    );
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
  // Model default is offered for harnesses whose create call carries a model
  // override — the declared modelPicker capability, plus Codex, whose picker
  // is host-resolved rather than capability-flagged (mirrors the composer's
  // model_override gate in NewChatDialog).
  const selectedNativeSpec = nativeCodingAgentForAvailableAgent(selectedAgent);
  const harnessTakesModel =
    nativeAgentHasCapability(selectedAgent, "modelPicker") ||
    selectedNativeSpec?.harness === "codex-native";
  // Live host-resolved model options. The project's default host when set,
  // else the first online host (the composer's auto-pick) — without the
  // fallback a Codex project (no static catalog) could never populate the
  // picker unless a host default was also stored.
  const modelCatalogHostId = browsableHostId ?? onlineHosts[0]?.host_id ?? null;
  const { data: hostModelOptions } = useHostModelOptions(
    modelCatalogHostId,
    selectedNativeSpec?.harness ?? "",
    harnessTakesModel && modelCatalogHostId !== null,
  );
  const modelOptions = useMemo(() => {
    const live = (hostModelOptions ?? []).map((o) => ({
      id: o.id,
      label: o.displayName ?? o.id,
    }));
    if (live.length > 0) return live;
    return selectedNativeSpec?.harness === "claude-native"
      ? CLAUDE_NATIVE_MODELS.map((m) => ({ id: m.id, label: m.label }))
      : [];
  }, [hostModelOptions, selectedNativeSpec]);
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
  const supportsModelDefault = harnessTakesModel;
  // Mirror the composer's effort ladder (Codex varies per model).
  const effortLadder = (pinnedModel: string) =>
    nativeEffortOptions(
      selectedNativeSpec?.harness,
      hostModelOptions ?? [],
      pinnedModel === NONE ? null : pinnedModel,
    );
  // Codex ladders are known only once the catalog resolves the model; until then
  // keep the stored level.
  const effortLadderKnown = (pinnedModel: string) => {
    if (selectedNativeSpec?.harness !== "codex-native") return true;
    const options = hostModelOptions ?? [];
    const target = pinnedModel === NONE ? options.find((m) => m.isDefault)?.id : pinnedModel;
    return findNativeModelOption(options, target) !== null;
  };
  const effortOptions = supportsModelDefault ? effortLadder(model) : null;
  const supportsEffortDefault = effortOptions !== null;
  const effortInLadder = (options: typeof effortOptions, level: string) =>
    (options ?? []).some((e) => e.value === level);
  // A stored level a known ladder lacks would never apply, so show and save no default.
  const effortValue =
    effort !== NONE && effortLadderKnown(model) && !effortInLadder(effortOptions, effort)
      ? NONE
      : effort;
  const effortDropped = effort !== NONE && effortValue === NONE;
  const storedEffortMissing = effortValue !== NONE && !effortInLadder(effortOptions, effortValue);
  const effortPickerEmpty = (effortOptions ?? []).length === 0 && effortValue === NONE;
  const selectModel = (next: string) => {
    setModel(next);
    // Keep only the shown level, and only if the new model's ladder can run it.
    const dropEffort =
      effortValue === NONE ||
      (effortLadderKnown(next) && !effortInLadder(effortLadder(next), effortValue));
    if (dropEffort) setEffort(NONE);
  };
  // The host the agent picker's readiness badges check against (its config
  // hints show whether a harness is set up there). Null when no concrete host.
  const warningHost = onlineHosts.find((h) => h.host_id === browsableHostId) ?? null;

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
          <DialogTitle>{defaultsOnly ? "Session defaults" : "Project settings"}</DialogTitle>
          <DialogDescription>
            Defaults for new sessions in <span className="font-medium">{projectName}</span>. Each is
            a starting point you can change per session; leave a field blank for no default.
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
              value={hostId}
              onValueChange={setHostId}
              onOpenChange={onDropdownOpenChange}
              disabled={isLoading}
            >
              <SelectTrigger className="w-full" data-testid="project-settings-host">
                <SelectValue placeholder="No default" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={NONE}>No default</SelectItem>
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
              </SelectContent>
            </Select>
          </Field>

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
                  disabled={isLoading}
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
                  onConfirm={setWorkspace}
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
                onChange={(e) => setWorkspace(e.target.value)}
                disabled={isLoading}
              />
            )}
          </Field>

          <Field
            label="Random worktree"
            hint="Start each new session in a fresh randomly-named git worktree (vs. directly in the workspace). Overrides the global default in Settings › Git."
          >
            <div className="flex sm:justify-end">
              <Switch
                data-testid="project-settings-worktree"
                checked={useWorktree}
                onCheckedChange={setUseWorktree}
                disabled={isLoading}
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
                disabled={isLoading}
              />
            </Field>
          )}

          <Field label="Agent" hint="Default agent / harness for new sessions">
            <div className="flex flex-col items-end gap-1" data-testid="project-settings-agent">
              <AgentHarnessPicker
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
                triggerLabelClassName="max-w-none text-ui"
              />
              {agentId && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  className="h-auto p-0 text-muted-foreground text-sm hover:bg-transparent"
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
                disabled={isLoading || modelPickerEmpty}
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
                disabled={isLoading || effortPickerEmpty}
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

          <Field
            label="Compact role sessions at"
            hint={`Role sessions compact their context once they grow past this size, from their next session, unless a role sets its own in Team. The Lead is never affected. ${COMPACT_TOKENS_CLAUDE_NOTE}`}
          >
            <Select
              value={compactTokens || NONE}
              onValueChange={(next) => setCompactTokens(next === NONE ? "" : next)}
              onOpenChange={onDropdownOpenChange}
              disabled={isLoading}
            >
              <SelectTrigger className="w-full" data-testid="project-settings-compact-tokens">
                <SelectValue placeholder="No default" />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={NONE}>No default</SelectItem>
                {compactTokenSizes(compactTokens).map((tokens) => (
                  <SelectItem key={tokens} value={String(tokens)}>
                    {compactTokensLabel(tokens)} tokens
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          </Field>

          <Field
            label="Batch routine wake-ups"
            hint="An agent's routine ticket updates for a role wait, then arrive together once the oldest has waited this long. A person's comment or @mention, an answer to an open ask, a sign-off and a direct message still wake the role at once."
          >
            <div className="flex flex-col gap-2 sm:items-end">
              <div className="flex items-center gap-2">
                <input
                  type="number"
                  min={DIGEST_MINUTES_MIN}
                  max={DIGEST_MINUTES_MAX}
                  step={1}
                  aria-label="Minutes a routine update waits"
                  data-testid="project-settings-wake-digest-minutes"
                  className="w-20 rounded-md border bg-transparent px-3 py-2 text-ui outline-none disabled:cursor-not-allowed disabled:opacity-50"
                  value={digestMinutes}
                  onChange={(e) => setDigestMinutes(e.target.value)}
                  disabled={isLoading || !digestOn}
                />
                <span className="text-sm text-muted-foreground">minutes</span>
                <Switch
                  data-testid="project-settings-wake-digest"
                  aria-label="Batch routine wake-ups"
                  checked={digestOn}
                  onCheckedChange={setDigestOn}
                  disabled={isLoading}
                />
              </div>
              <div className="flex items-center gap-2">
                <Checkbox
                  id="project-settings-wake-digest-lead"
                  data-testid="project-settings-wake-digest-lead"
                  checked={digestLead}
                  onCheckedChange={(checked) => setDigestLead(checked === true)}
                  disabled={isLoading || !digestOn}
                />
                <label htmlFor="project-settings-wake-digest-lead" className="text-sm">
                  Include the Lead
                </label>
              </div>
            </div>
          </Field>

          {!defaultsOnly && (
            <>
              <Field
                label="Agent memory"
                hint={
                  memoryKilled
                    ? "Memory is turned off for this whole server."
                    : "Lets this project's roles keep memories and working notes across sessions, and branch for one thread of work."
                }
              >
                <div className="flex sm:justify-end">
                  <Switch
                    data-testid="project-settings-memory"
                    aria-label="Agent memory"
                    checked={memoryOn && !memoryKilled}
                    onCheckedChange={setMemoryOn}
                    disabled={isLoading || memoryKilled}
                  />
                </div>
              </Field>
              <Field
                label="Daily memory review"
                hint="Once a day, after new work, each role is asked to save what's worth keeping. It asks you when a new fact contradicts a memory."
              >
                <div className="flex sm:justify-end">
                  <Switch
                    data-testid="project-settings-memory-review"
                    aria-label="Daily memory review"
                    checked={memoryOn && memoryReviewOn && !memoryKilled}
                    onCheckedChange={setMemoryReviewOn}
                    disabled={isLoading || memoryKilled || !memoryOn}
                  />
                </div>
              </Field>
            </>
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
              disabled={isLoading || loadFailed}
            >
              Save
            </Button>
          </DialogFooter>
        </form>
        {projectId !== null && !defaultsOnly && <ProjectSharingSection projectId={projectId} />}
        {projectId !== null && !defaultsOnly && <ProjectTransferSection projectId={projectId} />}
        {projectId !== null && !defaultsOnly && (
          <ProjectProductApproversSection projectId={projectId} />
        )}
        {projectId !== null && !defaultsOnly && <ProjectReviewersSection projectId={projectId} />}
      </DialogContent>
    </Dialog>
  );
}
