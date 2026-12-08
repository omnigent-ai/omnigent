import { useCallback, useEffect, useId, useMemo, useState, type ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { ChevronDownIcon, MonitorCloudIcon, WorkflowIcon } from "lucide-react";

import {
  SandboxProfilePicker,
  useSandboxProfileCatalog,
  type SandboxProfileSelection,
} from "@/components/SandboxProfilePicker";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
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
import { Textarea } from "@/components/ui/textarea";
import { useAvailableAgents, type AvailableAgent } from "@/hooks/useAvailableAgents";
import {
  type ProjectSummary,
  useProjects,
  useResolveOrCreateProjectId,
} from "@/hooks/useConversations";
import { useHosts } from "@/hooks/useHosts";
import { readRecentWorkspaces, useRecentWorkspaces } from "@/hooks/useRecentWorkspaces";
import { markSandboxLaunch } from "@/hooks/useSandboxLaunchSelectionCheck";
import { previewIsUnsupported, useSandboxModelOptions } from "@/hooks/useSandboxModelOptions";
import type { SavedWorkflow } from "@/hooks/useSavedWorkflows";
import type { WorkflowDetail } from "@/hooks/useWorkflow";
import { partitionPickerEntries, selectableSessionAgents } from "@/lib/agentGrouping";
import { readLastAgentId } from "@/lib/agentPreferences";
import { pickerCuration, sandboxOptionLabel, sandboxProviderOptions } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { nativeModelLabel } from "@/lib/composerModelLabel";
import { getCliServerUrl } from "@/lib/host";
import {
  SANDBOX_HOST_CHOICE,
  readLastHostChoice,
  readLastSandboxProvider,
  sandboxHostChoice,
  sandboxHostChoiceProvider,
} from "@/lib/hostPreferences";
import { getCurrentUserId } from "@/lib/identity";
import {
  nativeCodingAgentForAvailableAgent,
  nativeWrapperLabelsForAgent,
} from "@/lib/nativeCodingAgents";
import { CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY } from "@/lib/nativeHarnessModes";
import { randomUUID } from "@/lib/randomUUID";
import { readLastSandboxRepos, type LastSandboxRepo } from "@/lib/repoPreferences";
import { useNavigate } from "@/lib/routing";
import { readLastSandboxProfile } from "@/lib/sandboxProfilePreferences";
import { SANDBOX_PROFILES_QUERY_KEY } from "@/lib/sandboxProfilesApi";
import {
  MAX_SANDBOX_REPOS,
  composeSandboxWorkspaces,
  isValidSandboxBranch,
  isValidSandboxWorkspaceLength,
} from "@/lib/sandboxRepositories";
import { createSession } from "@/lib/sessionsApi";
import type { Session } from "@/lib/types";
import {
  REVIEW_PLAN_FIRST,
  createWorkflowPrompt,
  editWorkflowPlanPrompt,
  runSavedWorkflowPrompt,
} from "@/lib/workflow";
import { ForkRunConfig, HostLabel, type ForkRunConfigValue } from "@/shell/ForkSessionDialog";
import { ConnectHostInstructions } from "@/shell/NewChatDialog";
import { ProjectPicker, ProjectRowIcon } from "@/shell/ProjectPicker";
import { SandboxRepositoryPicker } from "@/shell/SandboxRepositoryPicker";
import { resolveWorkspacePath, useResolvedHostHome } from "@/shell/WorkspacePicker";
import { WorkspacePathField } from "@/shell/WorkspacePathField";
import { WorkspacePickerDialog } from "@/shell/WorkspacePickerDialog";
import { setPendingInitialPrompt } from "@/store/chatStore";

/** What the session is for: running a workflow, planning one, or editing its plan. */
export type WorkflowSessionRequest =
  | { kind: "run"; workflow: SavedWorkflow }
  | { kind: "plan"; workflow: WorkflowDetail }
  | { kind: "create"; name: string; description: string };

export interface WorkflowSessionDialogProps {
  /** Keep it set while the dialog closes so the content doesn't blank. */
  request: WorkflowSessionRequest | null;
  open: boolean;
  onOpenChange: (open: boolean) => void;
}

/**
 * Start a session for a workflow, to run a saved one ("Run workflow") or have
 * the agent draft a new one ("New workflow"): pick where it runs (a connected
 * host and directory, or a new sandbox and its repositories) and its agent,
 * add instructions for the run or check the draft's first message, and start
 * it. Laid out like the Clone session dialog, whose host label and model,
 * effort and permission fields it reuses.
 */
export function WorkflowSessionDialog({ request, open, onOpenChange }: WorkflowSessionDialogProps) {
  const name = request?.kind === "create" ? request.name : request?.workflow.name;
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        data-testid="workflow-session-dialog"
        className="flex max-h-[85vh] flex-col gap-4 sm:max-w-lg"
      >
        <DialogHeader className="shrink-0">
          <DialogTitle className="flex items-center gap-2">
            <WorkflowIcon className="size-4" />
            <span>{request?.kind === "create" ? "New workflow" : "Run workflow"}</span>
          </DialogTitle>
          <DialogDescription>
            {request?.kind === "create"
              ? `Starts a session where the agent drafts “${name}” with you.`
              : `Starts a session that runs “${name}”.`}
          </DialogDescription>
        </DialogHeader>
        {request && (
          <WorkflowSessionForm
            key={request.kind === "create" ? `create:${request.name}` : request.workflow.id}
            request={request}
            onClose={() => onOpenChange(false)}
          />
        )}
      </DialogContent>
    </Dialog>
  );
}

function Field({
  label,
  htmlFor,
  children,
}: {
  label: string;
  htmlFor?: string;
  children: ReactNode;
}) {
  return (
    <div className="flex flex-col gap-1.5">
      <label htmlFor={htmlFor} className="text-sm font-medium text-muted-foreground">
        {label}
      </label>
      {children}
    </div>
  );
}

// An explicit "Default" pick means the agent's own default, which a new session gets by omission.
function pinnedValue(value: string | undefined): string | undefined {
  return value && value !== "default" ? value : undefined;
}

// What the dialog last started a session with, per scope (see choicesScope), so
// the next one in the same scope starts there. Nothing here is shared with the
// new-session page or another scope.
const CHOICES_KEY = "omnigent:workflow-session-choices";

interface SessionChoices {
  projectId: string | null;
  /** A host ID, or a sandbox row's `sandboxHostChoice` value. */
  target: string | null;
  /** The directory last used on each host, by host ID. */
  workspaces: Record<string, string>;
  /** The repositories a sandbox last cloned; null when never chosen. */
  repos: LastSandboxRepo[] | null;
  agentId: string | null;
  /** Each agent's last model, effort and permission settings, by agent ID. */
  settings: Record<string, ForkRunConfigValue>;
}

/** Each saved workflow's runs remember their own choices; New workflow has one set. */
function choicesScope(request: WorkflowSessionRequest): string {
  return request.kind === "run" ? `run:${request.workflow.id}` : "create";
}

const asString = (value: unknown): string | undefined =>
  typeof value === "string" ? value : undefined;
const isRecord = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === "object" && !Array.isArray(value);

/** One agent's stored settings, keeping only well-formed fields. */
function storedSettings(value: unknown): ForkRunConfigValue {
  if (!isRecord(value)) return {};
  const args = value.terminalLaunchArgs;
  return {
    modelOverride: asString(value.modelOverride),
    reasoningEffort: asString(value.reasoningEffort),
    terminalLaunchArgs:
      Array.isArray(args) && args.every((arg) => typeof arg === "string") ? args : undefined,
    codexBypassSandbox: value.codexBypassSandbox === true ? true : undefined,
  };
}

/** One scope's stored choices, keeping only well-formed fields. */
function storedChoices(value: unknown): SessionChoices {
  const record = isRecord(value) ? value : {};
  const workspaces = isRecord(record.workspaces) ? record.workspaces : {};
  const repos = Array.isArray(record.repos)
    ? record.repos.filter(
        (repo): repo is LastSandboxRepo =>
          isRecord(repo) && typeof repo.url === "string" && typeof repo.branch === "string",
      )
    : null;
  return {
    projectId: asString(record.projectId) ?? null,
    target: asString(record.target) ?? null,
    workspaces: Object.fromEntries(
      Object.entries(workspaces).filter(
        (entry): entry is [string, string] => typeof entry[1] === "string",
      ),
    ),
    repos,
    agentId: asString(record.agentId) ?? null,
    settings: isRecord(record.settings)
      ? Object.fromEntries(
          Object.entries(record.settings).map(([id, stored]) => [id, storedSettings(stored)]),
        )
      : {},
  };
}

function readAllChoices(): Record<string, unknown> {
  try {
    const stored: unknown = JSON.parse(window.localStorage.getItem(CHOICES_KEY) ?? "null");
    return isRecord(stored) ? stored : {};
  } catch {
    // Unreadable storage only costs the dialog its defaults.
    return {};
  }
}

/** *scope*'s last choices; empty when nothing (or nothing readable) is stored. */
function readSessionChoices(scope: string): SessionChoices {
  return storedChoices(readAllChoices()[scope]);
}

function writeSessionChoices(scope: string, choices: SessionChoices): void {
  try {
    window.localStorage.setItem(
      CHOICES_KEY,
      JSON.stringify({ ...readAllChoices(), [scope]: choices }),
    );
  } catch {
    // A full or blocked storage only costs the next dialog its defaults.
  }
}

export function WorkflowSessionForm({
  request,
  onClose,
  onStarted,
}: {
  request: WorkflowSessionRequest;
  onClose: () => void;
  /** Embed the real session instead of navigating to its full chat page. */
  onStarted?: (session: Session, initialPrompt: string | null) => Promise<void>;
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const info = useServerInfo();
  const projectFieldId = useId();
  const hostFieldId = useId();
  const directoryFieldId = useId();
  const agentFieldId = useId();
  const instructionsId = useId();
  const reviewId = useId();
  // Analytics ids, per flow.
  const flow = request.kind === "run" ? "run" : "new";

  const { data: hosts } = useHosts();
  const onlineHosts = useMemo(() => (hosts ?? []).filter((h) => h.status === "online"), [hosts]);
  const offlineHosts = useMemo(() => (hosts ?? []).filter((h) => h.status !== "online"), [hosts]);
  // One row per sandbox provider the server can launch, as on the new-session page.
  const sandboxRows = useMemo(
    () =>
      info !== "loading" && info.managed_sandboxes_enabled ? sandboxProviderOptions(info) : [],
    [info],
  );
  // A host id, or a sandbox row's sandboxHostChoice value.
  const [target, setTarget] = useState<string | null>(null);
  const sandboxRow = target === null ? undefined : sandboxHostChoiceProvider(target);
  const sandboxSelected = sandboxRow !== undefined;
  const hostId = target !== null && !sandboxSelected ? target : null;
  // The provider the sandbox launches on: its row's, else the server's first.
  const sandboxProvider = sandboxSelected
    ? (sandboxRow ?? (info !== "loading" ? info.sandbox_provider : null))
    : null;

  // This scope's last choices, read once as the dialog opens.
  const scope = choicesScope(request);
  const [choices] = useState(() => readSessionChoices(scope));
  const {
    data: projects = [],
    isSuccess: projectsLoaded,
    isError: projectsFailed,
  } = useProjects({ enabled: request.kind === "run" });
  const resolveProjectId = useResolveOrCreateProjectId();
  // Undefined restores the last run's project; null explicitly chooses none.
  const [pickedProject, setPickedProject] = useState<ProjectSummary | null>();
  const project =
    pickedProject === undefined
      ? (projects.find((p) => choices.projectId !== null && p.id === choices.projectId) ?? null)
      : pickedProject?.id
        ? (projects.find((p) => p.id === pickedProject.id) ?? pickedProject)
        : pickedProject;
  const projectUnresolved =
    request.kind === "run" &&
    pickedProject === undefined &&
    choices.projectId !== null &&
    project === null &&
    !projectsLoaded;
  const [workspace, setWorkspace] = useState("");
  const [browsing, setBrowsing] = useState(false);
  const { recent } = useRecentWorkspaces(hostId);
  const home = useResolvedHostHome(hostId);
  const workspacePath = resolveWorkspacePath(workspace, home);
  const typedWorkspace = workspace.trim();
  // A "~" path waits for the host's home directory instead of showing an error.
  const workspaceInvalid =
    typedWorkspace !== "" && workspacePath === null && !typedWorkspace.startsWith("~");
  const hostOnline = onlineHosts.some((h) => h.host_id === hostId);

  // A host starts in the directory this scope last used there, else its most recent one.
  const startingWorkspace = useCallback(
    (id: string) => choices.workspaces[id] ?? readRecentWorkspaces(id)[0] ?? "",
    [choices],
  );
  // Home can resolve after the user has already picked or typed a directory.
  useEffect(() => {
    if (hostId === null || home === null) return;
    setWorkspace((current) => current || home);
  }, [hostId, home]);

  const selectTarget = (value: string) => {
    setTarget(value);
    setBrowsing(false);
    if (sandboxHostChoiceProvider(value) === undefined) setWorkspace(startingWorkspace(value));
  };
  // Start where this scope last ran a session, if it's still offered; else where
  // the new-session page last ran, a sandbox or an online host; else on a sandbox,
  // as that page does, or the first online host.
  useEffect(() => {
    if (target !== null || hosts === undefined || info === "loading") return;
    const remembered = choices.target;
    const rememberedOffered =
      remembered !== null &&
      (sandboxRows.some((row) => sandboxHostChoice(row) === remembered) ||
        onlineHosts.some((h) => h.host_id === remembered));
    const lastChoice = readLastHostChoice();
    const lastProvider = readLastSandboxProvider();
    const sandbox =
      sandboxRows.length > 0
        ? sandboxHostChoice(
            sandboxRows.includes(lastProvider) ? lastProvider : (sandboxRows[0] ?? null),
          )
        : null;
    const next =
      (rememberedOffered ? remembered : null) ??
      (lastChoice === SANDBOX_HOST_CHOICE ? sandbox : null) ??
      onlineHosts.find((h) => h.host_id === lastChoice)?.host_id ??
      sandbox ??
      onlineHosts[0]?.host_id ??
      null;
    if (next === null) return;
    setTarget(next);
    if (sandboxHostChoiceProvider(next) === undefined) setWorkspace(startingWorkspace(next));
  }, [target, hosts, info, onlineHosts, sandboxRows, choices, startingWorkspace]);

  // Repositories the sandbox clones: this scope's last ones, else the new-session page's.
  const [sandboxRepos, setSandboxRepos] = useState<LastSandboxRepo[]>(
    () => choices.repos ?? readLastSandboxRepos(),
  );
  const [pendingRepoUrl, setPendingRepoUrl] = useState("");
  const capabilities =
    info !== "loading" && sandboxProvider !== null
      ? info.sandbox_provider_capabilities?.[sandboxProvider]
      : undefined;
  const maxRepos = capabilities?.multi_repo === true ? MAX_SANDBOX_REPOS : 1;
  // The picker explains each of these beside the repository.
  const reposInvalid =
    sandboxRepos.length > maxRepos ||
    sandboxRepos.some(
      (repo) =>
        !isValidSandboxBranch(repo.branch) || !isValidSandboxWorkspaceLength(repo.url, repo.branch),
    );
  const repoUrlPending = pendingRepoUrl.trim() !== "";
  const [sandboxProfile, setSandboxProfile] = useState<SandboxProfileSelection | null>(null);
  const rememberedProfileId = useMemo(
    () => readLastSandboxProfile(sandboxProvider),
    [sandboxProvider],
  );
  const { launchError: profileError, selection: profileSelection } = useSandboxProfileCatalog(
    sandboxProvider,
    sandboxProfile,
    rememberedProfileId,
  );

  const [lastAgentId] = useState(readLastAgentId);
  // Remembered agents missing from the loaded lists are looked up by id, so a readable
  // one doesn't wait for the session list and a different agent doesn't run in its place.
  const { data: agents, pinnedAgentStatus } = useAvailableAgents({
    pinnedAgentIds: [choices.agentId, lastAgentId].filter(
      (id): id is string => id != null && id !== "",
    ),
  });
  const curation = pickerCuration(info);
  const agentList = useMemo(
    () => selectableSessionAgents(agents ?? [], curation.restrictToAgentNames),
    [agents, curation.restrictToAgentNames],
  );
  const { harnesses, agents: composedAgents } = useMemo(
    () => partitionPickerEntries(agentList),
    [agentList],
  );
  const [pickedAgentId, setPickedAgentId] = useState<string | null>(null);
  // The user's pick, else this scope's last agent, else the new-session page's, else the default.
  // A remembered agent still being looked up holds the choice rather than letting a lower one
  // win, and this scope's own agent, once unresolvable, needs an explicit replacement.
  let remembered: { agent?: AvailableAgent; pending: boolean; unavailable: boolean } = {
    pending: false,
    unavailable: false,
  };
  for (const [index, id] of [choices.agentId, lastAgentId].entries()) {
    if (id == null || id === "") continue;
    const found = agentList.find((a) => a.id === id);
    if (found) {
      remembered = { agent: found, pending: false, unavailable: false };
      break;
    }
    const status = pinnedAgentStatus?.[id];
    if (status === "pending") {
      remembered = { pending: true, unavailable: false };
      break;
    }
    if (status === "absent" && index === 0) {
      remembered = { pending: false, unavailable: true };
      break;
    }
  }
  const agent =
    agentList.find((a) => a.id === pickedAgentId) ??
    remembered.agent ??
    (remembered.pending || remembered.unavailable
      ? undefined
      : (agentList.find((a) => a.name === curation.defaultAgentName) ?? agentList[0]));
  const agentUnavailable = agent === undefined && remembered.unavailable;
  const [runConfig, setRunConfig] = useState<ForkRunConfigValue>({});
  // The agent's model, effort and permission settings from this scope's last session.
  const rememberedSettings = useMemo(
    () => (agent ? (choices.settings[agent.id] ?? {}) : {}),
    [agent, choices],
  );

  // A sandbox's models come from its provider; a host lists its own.
  const harness = agent
    ? (nativeCodingAgentForAvailableAgent(agent)?.harness ?? agent.harness ?? null)
    : null;
  const sandboxModelsOffered =
    sandboxSelected &&
    (capabilities?.inference_models === true || capabilities?.default_models === true);
  const sandboxModels = useSandboxModelOptions(
    sandboxProvider,
    harness,
    agent?.id ?? null,
    getCurrentUserId(),
    sandboxModelsOffered,
  );
  const agentUnsupported =
    sandboxModelsOffered && previewIsUnsupported(sandboxModels)
      ? (sandboxModels.data?.error ?? `${agent?.display_name} can’t run in this sandbox.`)
      : null;

  // A run's optional additional instructions, which follow its run request; or
  // the whole first message of the session that drafts a workflow.
  const [instructions, setInstructions] = useState(() =>
    request.kind === "run"
      ? ""
      : request.kind === "plan"
        ? editWorkflowPlanPrompt(request.workflow)
        : createWorkflowPrompt(request.name, request.description),
  );
  // A saved workflow runs without a plan review unless asked.
  const [reviewPlanFirst, setReviewPlanFirst] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Retrying a failed workflow link reuses the session that was already launched.
  const [launched, setLaunched] = useState<{ session: Session; prompt: string | null } | null>(
    null,
  );
  const targetReady = sandboxSelected
    ? profileError === null && !reposInvalid && !repoUrlPending && agentUnsupported === null
    : hostOnline && workspacePath !== null;
  const canRun =
    !submitting &&
    (launched !== null ||
      (targetReady &&
        !projectUnresolved &&
        agent !== undefined &&
        (request.kind === "run" || instructions.trim() !== "")));

  async function run() {
    if (!canRun) return;
    setSubmitting(true);
    setError(null);
    const text =
      request.kind === "run"
        ? [
            runSavedWorkflowPrompt(request.workflow, instructions),
            ...(reviewPlanFirst ? [REVIEW_PLAN_FIRST] : []),
          ].join("\n\n")
        : instructions.trim();
    // A sandbox create can carry the first message, which the server sends once the sandbox is up.
    const serverSendsText =
      sandboxSelected && info !== "loading" && info.durable_initial_input === true;
    const modelOverride = pinnedValue(runConfig.modelOverride);
    const reasoningEffort = pinnedValue(runConfig.reasoningEffort);
    try {
      if (launched && onStarted) {
        await onStarted(launched.session, launched.prompt);
        return;
      }
      if (agent === undefined) return;
      const projectId =
        request.kind === "run" && project
          ? (project.id ?? (await resolveProjectId(project.name)))
          : undefined;
      const session = await createSession(agent.id, [], {
        projectId,
        workflowId: request.kind === "run" ? request.workflow.id : undefined,
        // The drafting session is named for the workflow it creates.
        title:
          request.kind === "create"
            ? `Create workflow: ${request.name}`
            : request.kind === "plan"
              ? `Plan workflow: ${request.workflow.name}`
              : undefined,
        ...(sandboxSelected
          ? {
              sandbox: {
                provider: sandboxProvider,
                profileId: profileSelection?.id,
                profileRevision: profileSelection?.revision,
                workspaces: composeSandboxWorkspaces(sandboxRepos),
                // Some servers have the client name the new sandbox's host.
                hostId:
                  info !== "loading" && info.request_managed_sandbox_host_id
                    ? randomUUID().replace(/-/g, "")
                    : undefined,
              },
              initialInput: serverSendsText
                ? {
                    type: "message",
                    data: { role: "user", content: [{ type: "input_text", text }] },
                  }
                : undefined,
            }
          : { hostId: hostId ?? undefined, workspace: workspacePath ?? undefined }),
        labels: {
          ...nativeWrapperLabelsForAgent(agent),
          ...(runConfig.codexBypassSandbox ? { [CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY]: "1" } : {}),
        },
        terminalLaunchArgs: runConfig.terminalLaunchArgs?.length
          ? runConfig.terminalLaunchArgs
          : undefined,
        modelOverride,
        reasoningEffort,
      });
      // Otherwise the session page sends it as the first message once the session is ready.
      if (!onStarted && !serverSendsText)
        setPendingInitialPrompt(session.id, { text, skill: null, files: [] });
      writeSessionChoices(scope, {
        projectId: projectId ?? null,
        target,
        workspaces:
          hostId !== null && workspacePath !== null
            ? { ...choices.workspaces, [hostId]: workspacePath }
            : choices.workspaces,
        repos: sandboxSelected ? sandboxRepos : choices.repos,
        agentId: agent.id,
        settings: { ...choices.settings, [agent.id]: runConfig },
      });
      if (sandboxSelected) {
        // The session page drops a picked model or effort the new sandbox doesn't offer.
        const launchedModel = sandboxModels.data?.models.find((m) => m.id === modelOverride);
        markSandboxLaunch(session.id, {
          model: modelOverride ?? null,
          effort: reasoningEffort ?? null,
          modelLabel: launchedModel ? nativeModelLabel(launchedModel) : null,
        });
      }
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
      if (onStarted) {
        const prompt = serverSendsText ? null : text;
        setLaunched({ session, prompt });
        await onStarted(session, prompt);
      } else {
        onClose();
        navigate(`/c/${session.id}`);
      }
    } catch (e) {
      // A profile can change under the dialog; reload them so the next try sees it.
      if (sandboxSelected)
        void queryClient.invalidateQueries({ queryKey: SANDBOX_PROFILES_QUERY_KEY });
      setError(e instanceof Error ? e.message : "Couldn’t start the session. Try again.");
      setSubmitting(false);
    }
  }

  return (
    <>
      {/* The room keeps the scroll area from clipping the fields' focus rings. */}
      <div className="-mx-1 min-h-0 min-w-0 flex-1 overflow-y-auto px-1 pb-1">
        <fieldset
          disabled={submitting || launched !== null}
          className="flex min-w-0 flex-col gap-4"
        >
          {request.kind === "run" && (
            <Field label="Project (optional)" htmlFor={projectFieldId}>
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button
                    id={projectFieldId}
                    type="button"
                    variant="outline"
                    className="w-full justify-start gap-2 text-sm"
                    disabled={submitting}
                    data-testid="workflow-session-project"
                    componentId="workflows.run.project"
                  >
                    <ProjectRowIcon icon={project?.icon} />
                    <span className="flex-1 truncate text-left">
                      {projectUnresolved
                        ? projectsFailed
                          ? "Project unavailable"
                          : "Loading…"
                        : (project?.name ?? "No project")}
                    </span>
                    <ChevronDownIcon className="size-4 text-muted-foreground" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="start" className="min-w-56">
                  {projectUnresolved && (
                    <DropdownMenuItem onSelect={() => setPickedProject(null)}>
                      No project
                    </DropdownMenuItem>
                  )}
                  <ProjectPicker
                    currentProject={project?.name ?? null}
                    onSelect={(name) =>
                      setPickedProject(
                        name ? (projects.find((p) => p.name === name) ?? { id: null, name }) : null,
                      )
                    }
                  />
                </DropdownMenuContent>
              </DropdownMenu>
            </Field>
          )}

          <Field label="Host" htmlFor={hostFieldId}>
            {hosts === undefined ? (
              <p className="text-sm text-muted-foreground">Loading hosts…</p>
            ) : onlineHosts.length === 0 && sandboxRows.length === 0 ? (
              <ConnectHostInstructions
                serverUrl={getCliServerUrl()}
                label={
                  hosts.length === 0
                    ? "No hosts connected yet. Connect one from your terminal:"
                    : "No hosts online. Reconnect one from your terminal:"
                }
                onSshConnected={selectTarget}
              />
            ) : (
              <Select
                value={target ?? ""}
                onValueChange={selectTarget}
                componentId={`workflows.${flow}.host`}
              >
                <SelectTrigger
                  id={hostFieldId}
                  className="w-full text-sm"
                  data-testid="workflow-session-host"
                >
                  <SelectValue
                    placeholder={
                      sandboxRows.length > 0 ? "Select a host or sandbox" : "Select a host"
                    }
                  />
                </SelectTrigger>
                <SelectContent>
                  {sandboxRows.map((provider) => (
                    <SelectItem key={provider ?? "default"} value={sandboxHostChoice(provider)}>
                      <span className="flex items-center gap-2">
                        <MonitorCloudIcon className="size-4 text-muted-foreground" />
                        <span className="text-sm">{sandboxOptionLabel(provider)}</span>
                      </span>
                    </SelectItem>
                  ))}
                  {sandboxRows.length > 0 && hosts.length > 0 && <SelectSeparator />}
                  {[...onlineHosts, ...offlineHosts].map((host) => (
                    <SelectItem
                      key={host.host_id}
                      value={host.host_id}
                      disabled={host.status !== "online"}
                    >
                      <HostLabel host={host} />
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            )}
            {sandboxProvider !== null && (
              <SandboxProfilePicker
                provider={sandboxProvider}
                value={sandboxProfile}
                onChange={setSandboxProfile}
                rememberedProfileId={rememberedProfileId}
              />
            )}
            {sandboxSelected && profileError !== null && (
              <p role="status" className="text-sm text-muted-foreground">
                {profileError}
              </p>
            )}
          </Field>

          {hostId !== null && hostOnline && (
            <Field label="Working directory" htmlFor={directoryFieldId}>
              <WorkspacePathField
                hostId={hostId}
                value={workspace}
                onChange={setWorkspace}
                onBrowse={() => setBrowsing((value) => !value)}
                onCommit={(path) => {
                  setWorkspace(path);
                  setBrowsing(true);
                }}
                recent={recent}
                dropdownDisabled={browsing}
                inputId={directoryFieldId}
                placeholder="Type a path or browse…"
                invalid={workspaceInvalid}
              />
              {workspaceInvalid && (
                <p className="text-sm text-destructive">
                  Enter an absolute path, like /home/you/project or ~/project.
                </p>
              )}
              <WorkspacePickerDialog
                open={browsing}
                onOpenChange={setBrowsing}
                hostId={hostId}
                initialPath={workspacePath ?? ""}
                onConfirm={setWorkspace}
              />
            </Field>
          )}

          {sandboxSelected && (
            <Field label={maxRepos > 1 ? "Repositories" : "Repository"}>
              <SandboxRepositoryPicker
                selections={sandboxRepos}
                onChange={(repos) => setSandboxRepos(repos)}
                maxRepos={maxRepos}
                testIdPrefix="workflow-session-sandbox-repo"
                pendingUrl={pendingRepoUrl}
                onPendingUrlChange={setPendingRepoUrl}
              />
              {sandboxRepos.length === 0 && (
                <p className="text-sm text-muted-foreground">
                  With no repository, the session starts in an empty workspace.
                </p>
              )}
              {repoUrlPending && (
                <p className="text-sm text-muted-foreground">
                  Add or clear the repository URL to run.
                </p>
              )}
            </Field>
          )}

          <Field label="Agent" htmlFor={agentFieldId}>
            <Select
              value={agent?.id ?? ""}
              onValueChange={setPickedAgentId}
              componentId={`workflows.${flow}.agent`}
            >
              <SelectTrigger
                id={agentFieldId}
                className="w-full text-sm"
                data-testid="workflow-session-agent"
              >
                <SelectValue
                  placeholder={agents === undefined ? "Loading agents…" : "Select an agent"}
                />
              </SelectTrigger>
              <SelectContent position="popper" align="start">
                {harnesses.map((entry) => (
                  <SelectItem key={entry.id} value={entry.id} className="text-sm">
                    {entry.display_name}
                  </SelectItem>
                ))}
                {harnesses.length > 0 && composedAgents.length > 0 && <SelectSeparator />}
                {composedAgents.map((entry) => (
                  <SelectItem key={entry.id} value={entry.id} className="text-sm">
                    {entry.display_name}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
            {agentUnavailable && (
              <p
                className="text-sm text-destructive"
                data-testid="workflow-session-agent-unavailable"
              >
                The agent this workflow last used is no longer available. Choose another agent.
              </p>
            )}
            {agentUnsupported !== null && (
              <p className="text-sm text-destructive">{agentUnsupported}</p>
            )}
          </Field>

          {/* Model, effort and permission settings for a native agent; remounts per agent. */}
          {agent !== undefined && (
            <ForkRunConfig
              key={agent.id}
              targetHarness={nativeCodingAgentForAvailableAgent(agent)?.harness ?? null}
              targetAgent={agent}
              sourceSession={null}
              sameFamilyAsSource={false}
              sameAgentAsSource={false}
              selectedHostId={hostOnline ? hostId : null}
              remembered={rememberedSettings}
              modelCatalog={
                sandboxSelected
                  ? { options: sandboxModels.data?.models ?? [], loading: sandboxModels.isLoading }
                  : undefined
              }
              onChange={setRunConfig}
            />
          )}

          {request.kind !== "plan" && (
            <Field
              label={request.kind === "run" ? "Additional instructions" : "Instructions"}
              htmlFor={instructionsId}
            >
              <Textarea
                id={instructionsId}
                value={instructions}
                placeholder={
                  request.kind === "run"
                    ? "Optional. Instructions to customize the workflow."
                    : undefined
                }
                onChange={(event) => setInstructions(event.currentTarget.value)}
                onKeyDown={(event) => {
                  if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) void run();
                }}
                rows={4}
                className="min-h-24 resize-y text-sm focus-visible:ring-0"
                data-testid="workflow-session-instructions"
                componentId={`workflows.${flow}.instructions`}
              />
            </Field>
          )}

          {request.kind === "run" && (
            <div className="space-y-1">
              <div className="flex items-center gap-2">
                <Checkbox
                  id={reviewId}
                  checked={reviewPlanFirst}
                  onCheckedChange={(checked) => setReviewPlanFirst(checked === true)}
                  data-testid="workflow-session-review-plan"
                  componentId="workflows.run.review_plan_first"
                />
                <label htmlFor={reviewId} className="cursor-pointer text-ui">
                  Review the plan before work starts
                </label>
              </div>
              <p className="pl-6 text-sm text-muted-foreground">
                The agent shows you its plan and waits for your approval.
              </p>
            </div>
          )}
        </fieldset>
      </div>

      {error !== null && (
        <p role="alert" className="text-sm text-destructive" data-testid="workflow-session-error">
          {error}
        </p>
      )}

      <DialogFooter className="shrink-0">
        <Button
          variant="ghost"
          onClick={onClose}
          disabled={submitting}
          componentId={`workflows.${flow}.cancel`}
        >
          Cancel
        </Button>
        <Button
          onClick={() => void run()}
          disabled={!canRun}
          loading={submitting}
          data-testid="workflow-session-submit"
          componentId={`workflows.${flow}.submit`}
        >
          {launched !== null
            ? "Retry"
            : request.kind === "run"
              ? "Run"
              : request.kind === "plan"
                ? "Start planning"
                : "Create"}
        </Button>
      </DialogFooter>
    </>
  );
}
