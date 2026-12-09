// The session-start choices shown with the new-session composer's controls: the working
// directory or repositories in a bar above the message box, and the host, permission and agent
// pickers in its footer. `SessionStartFields` shows the same choices as labelled form fields.
import { useState } from "react";
import { FolderOpenIcon, GitBranchIcon, MonitorCloudIcon, TriangleAlertIcon } from "lucide-react";

import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { ComposerConfigSections } from "@/components/composer/ComposerConfigSections";
import {
  ComposerHostTrigger,
  ComposerMenuTooltip,
  ComposerPermissionPicker,
  ComposerWorkspaceBar,
  ComposerWorkspaceTrigger,
  HostStatusDot,
} from "@/components/composer/ComposerControls";
import { EFFORT_SELECT_NONE, MODEL_SELECT_DEFAULT } from "@/components/HarnessConfigControls";
import { SandboxProfilePicker } from "@/components/SandboxProfilePicker";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { MenuItem } from "@/components/ui/menu-item";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import type { AvailableAgent } from "@/hooks/useAvailableAgents";
import { sandboxOptionLabel } from "@/lib/capabilities";
import { defaultModelLabel, nativeModelLabel } from "@/lib/composerModelLabel";
import { getCliServerUrl } from "@/lib/host";
import { sandboxHostChoice } from "@/lib/hostPreferences";
import {
  nativeAgentHasModelSettings,
  nativeCodingAgentForAvailableAgent,
} from "@/lib/nativeCodingAgents";
import {
  AGY_NATIVE_SKIP_MODES,
  AGY_NATIVE_SKIP_VALUE,
  CODEX_NATIVE_BYPASS_APPROVAL_VALUE,
  CURSOR_NATIVE_EXEC_MODES,
} from "@/lib/nativeHarnessModes";
import { CLAUDE_NATIVE_PERMISSION_MODES } from "@/lib/claudePermissionMode";
import { deriveRepoName } from "@/lib/sandboxRepositories";
import type { Host } from "@/hooks/useHosts";
import { useForkRunConfig } from "@/shell/ForkSessionDialog";
import { AgentHarnessPicker, ConnectHostInstructions } from "@/shell/NewChatDialog";
import { RecentWorkspaceList } from "@/shell/RecentWorkspaceList";
import { SandboxRepositoryPicker } from "@/shell/SandboxRepositoryPicker";
import { basename, isNavigablePath } from "@/shell/WorkspacePicker";
import { WorkspacePickerDialog } from "@/shell/WorkspacePickerDialog";
import type { SessionStart } from "./SessionStartFields";

const isCloudHost = (host: Host) =>
  !!host.sandbox_provider || host.name.toLowerCase().includes("cloud");

function repositoriesLabel(repos: SessionStart["sandboxRepos"]): string {
  const [only] = repos;
  if (only === undefined) return "Repository";
  if (repos.length > 1) return `${repos.length} repositories`;
  const name = deriveRepoName(only.url) ?? "repository";
  return only.branch.trim() ? `${name}#${only.branch.trim()}` : name;
}

/** The working directory on a host, or the repositories a sandbox clones, above the message box. */
export function SessionStartWorkspaceBar({
  start,
  testIdPrefix,
}: {
  start: SessionStart;
  /** Names the controls for tests, such as `space-build`. */
  testIdPrefix: string;
}) {
  const [menuOpen, setMenuOpen] = useState(false);
  const [browseFrom, setBrowseFrom] = useState<string | undefined>(undefined);
  const {
    sandboxSelected,
    sandboxProvider,
    sandboxProfile,
    setSandboxProfile,
    rememberedProfileId,
    hostId,
    hostOnline,
    workspace,
    setWorkspace,
    workspacePath,
    browsing,
    setBrowsing,
    recent,
    maxRepos,
    sandboxRepos,
    setSandboxRepos,
    pendingRepoUrl,
    setPendingRepoUrl,
  } = start;
  const browse = (path: string | null) => {
    setMenuOpen(false);
    setBrowseFrom(path !== null && isNavigablePath(path) ? path : undefined);
    setBrowsing(true);
  };
  if (sandboxSelected) {
    const label = repositoriesLabel(sandboxRepos);
    return (
      <ComposerWorkspaceBar data-testid={`${testIdPrefix}-workspace-bar`}>
        <Popover open={menuOpen} onOpenChange={setMenuOpen}>
          <PopoverTrigger asChild>
            <ComposerWorkspaceTrigger
              kind="directory"
              icon={<GitBranchIcon className="size-3.5 shrink-0" />}
              label={label}
              aria-label={`Sandbox repositories: ${sandboxRepos.length > 0 ? label : "None selected"}`}
              tooltip="Repositories cloned into the sandbox"
              menuOpen={menuOpen}
              data-testid={`${testIdPrefix}-repositories`}
            />
          </PopoverTrigger>
          <PopoverContent align="start" className="w-96 max-w-[calc(100vw-2rem)] p-3">
            <div className="flex flex-col gap-2">
              <span className="text-sm font-medium text-foreground">Repositories (optional)</span>
              <SandboxRepositoryPicker
                selections={sandboxRepos}
                onChange={(repos) => setSandboxRepos(repos)}
                maxRepos={maxRepos}
                testIdPrefix={`${testIdPrefix}-sandbox-repo`}
                pendingUrl={pendingRepoUrl}
                onPendingUrlChange={setPendingRepoUrl}
              />
              <p className="text-sm text-muted-foreground">
                Cloned into the sandbox at startup. Leave empty for a blank workspace.
              </p>
            </div>
          </PopoverContent>
        </Popover>
        <SandboxProfilePicker
          provider={sandboxProvider}
          value={sandboxProfile}
          onChange={setSandboxProfile}
          rememberedProfileId={rememberedProfileId}
        />
      </ComposerWorkspaceBar>
    );
  }
  const noHost = hostId === null || !hostOnline;
  const directory = workspacePath ?? workspace.trim();
  return (
    <ComposerWorkspaceBar data-testid={`${testIdPrefix}-workspace-bar`}>
      <Popover open={menuOpen} onOpenChange={setMenuOpen}>
        <PopoverTrigger asChild>
          <ComposerWorkspaceTrigger
            kind="directory"
            label={noHost ? "No host selected" : directory ? basename(directory) : "Choose folder"}
            iconOnly={noHost}
            aria-label={
              noHost
                ? "Working directory: No host selected"
                : `Working directory: ${directory || "Not selected"}`
            }
            tooltip={
              noHost
                ? "No host selected"
                : directory
                  ? `Working directory: ${directory}`
                  : "Working directory not selected"
            }
            menuOpen={menuOpen}
            disabled={noHost}
            className={noHost ? "disabled:opacity-100" : undefined}
            data-testid={`${testIdPrefix}-workspace`}
          />
        </PopoverTrigger>
        <PopoverContent
          align="start"
          sideOffset={4}
          className="w-[31rem] max-w-[calc(100vw-2rem)] gap-1 p-1.5"
        >
          {recent.length > 0 && (
            <>
              <div className="px-2 py-0.5 text-xs font-medium text-muted-foreground">Recents</div>
              <RecentWorkspaceList
                hostId={hostId}
                paths={recent}
                selectedPath={directory}
                onSelect={(path) => {
                  setWorkspace(path);
                  setMenuOpen(false);
                }}
                onBrowse={browse}
              />
              <div className="my-1 h-px bg-border" />
            </>
          )}
          <MenuItem asChild density="compact">
            <button
              type="button"
              className="w-full text-left"
              onClick={() => browse(workspacePath)}
              data-testid={`${testIdPrefix}-workspace-open-folder`}
            >
              <FolderOpenIcon className="size-4 shrink-0 text-muted-foreground" />
              Open folder
            </button>
          </MenuItem>
        </PopoverContent>
      </Popover>
      {hostId !== null && (
        <WorkspacePickerDialog
          open={browsing}
          onOpenChange={setBrowsing}
          hostId={hostId}
          initialPath={browseFrom ?? ""}
          onConfirm={setWorkspace}
        />
      )}
    </ComposerWorkspaceBar>
  );
}

function HostPicker({ start, testIdPrefix }: { start: SessionStart; testIdPrefix: string }) {
  const [open, setOpen] = useState(false);
  const {
    hosts,
    onlineHosts,
    offlineHosts,
    sandboxRows,
    target,
    selectTarget,
    sandboxSelected,
    sandboxProvider,
    hostId,
  } = start;
  const host = hosts?.find((entry) => entry.host_id === hostId);
  let label = "Host: None selected";
  if (sandboxSelected) label = `Host: ${sandboxOptionLabel(sandboxProvider)}`;
  else if (host) label = `Host: ${host.name}, ${host.status === "online" ? "Online" : "Offline"}`;
  const listed = [...onlineHosts, ...offlineHosts];
  return (
    <DropdownMenu open={open} onOpenChange={setOpen}>
      <ComposerMenuTooltip menuOpen={open} content={label} className="shrink-0">
        <DropdownMenuTrigger asChild>
          <ComposerHostTrigger
            label={label}
            status={sandboxSelected ? undefined : (host?.status ?? "offline")}
            cloud={sandboxSelected || (host !== undefined && isCloudHost(host))}
            testIdPrefix={testIdPrefix}
            data-testid={`${testIdPrefix}-host`}
          />
        </DropdownMenuTrigger>
      </ComposerMenuTooltip>
      <DropdownMenuContent
        align="start"
        sideOffset={6}
        className="composer-host-menu min-w-[220px] max-w-[min(360px,calc(100vw-24px))]"
        data-testid={`${testIdPrefix}-host-menu`}
      >
        {sandboxRows.map((provider) => (
          <DropdownMenuItem
            key={provider ?? "default"}
            onSelect={() => selectTarget(sandboxHostChoice(provider))}
            data-active={target === sandboxHostChoice(provider) ? "true" : undefined}
            className="mobile-touch-target text-sm data-[active=true]:bg-muted dark:data-[active=true]:bg-muted/50"
          >
            <span className="flex size-4 shrink-0 items-center justify-center">
              <MonitorCloudIcon className="size-3.5 text-muted-foreground" />
            </span>
            {sandboxOptionLabel(provider)}
          </DropdownMenuItem>
        ))}
        {sandboxRows.length > 0 && listed.length > 0 && <DropdownMenuSeparator />}
        {listed.map((entry) => (
          <DropdownMenuItem
            key={entry.host_id}
            onSelect={() => selectTarget(entry.host_id)}
            disabled={entry.status !== "online"}
            data-active={entry.host_id === hostId ? "true" : undefined}
            data-testid={`${testIdPrefix}-host-${entry.host_id}`}
            title={`${entry.name} — ${entry.status}`}
            className="mobile-touch-target text-sm data-[active=true]:bg-muted dark:data-[active=true]:bg-muted/50"
          >
            <span className="flex size-4 shrink-0 items-center justify-center">
              {isCloudHost(entry) ? (
                <MonitorCloudIcon className="size-3.5 text-muted-foreground" />
              ) : (
                <HostStatusDot status={entry.status} />
              )}
            </span>
            <span className="min-w-0 flex-1 truncate">{entry.name}</span>
            <span className="sr-only">{entry.status}</span>
          </DropdownMenuItem>
        ))}
        {sandboxRows.length === 0 && listed.length === 0 && (
          <div className="px-2 py-1.5 text-sm text-muted-foreground">
            {hosts === undefined ? "Loading hosts…" : "No hosts connected yet."}
          </div>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

type RunConfig = ReturnType<typeof useForkRunConfig>;

/** The agent's permission (or approval, or mode) choice, as the composer's permission picker. */
function PermissionPicker({
  agent,
  config,
  testIdPrefix,
}: {
  agent: AvailableAgent;
  config: RunConfig;
  testIdPrefix: string;
}) {
  const harness = nativeCodingAgentForAvailableAgent(agent)?.harness ?? null;
  let row: {
    label: string;
    options: readonly { value: string; label: string }[];
    selected: string;
    onSelect: (value: string) => void;
  } | null = null;
  if (config.hasPermission) {
    row = {
      label: "Permission mode",
      options: CLAUDE_NATIVE_PERMISSION_MODES,
      selected: config.permission,
      onSelect: config.changePermission,
    };
  } else if (config.hasApproval) {
    row = {
      label: "Approval",
      options: config.approvalOptions,
      selected: config.mode,
      onSelect: config.changeMode,
    };
  } else if (config.hasCursor) {
    row = {
      label: "Mode",
      options: CURSOR_NATIVE_EXEC_MODES,
      selected: config.mode,
      onSelect: config.changeMode,
    };
  } else if (config.hasAgySkip) {
    row = {
      label: "Permissions",
      options: AGY_NATIVE_SKIP_MODES,
      selected: config.mode,
      onSelect: config.changeMode,
    };
  }
  if (row === null) return null;
  return (
    <ComposerPermissionPicker
      label={row.label}
      value={row.options.find((option) => option.value === row.selected)?.label ?? row.selected}
      harness={harness}
      selectedValue={row.selected}
      options={row.options}
      onSelect={row.onSelect}
      testIdPrefix={testIdPrefix}
    />
  );
}

/** The model and effort rows of the agent picker's menu for the selected agent. */
function modelConfig(config: RunConfig, testIdPrefix: string) {
  if (!config.showModel) return { details: [], content: null };
  const modelLabel =
    config.model === MODEL_SELECT_DEFAULT
      ? defaultModelLabel(config.modelOptions)
      : (config.modelSelectOptions.find((option) => option.id === config.model)?.label ??
        config.model);
  const effortLabel =
    config.selectedEffort === EFFORT_SELECT_NONE
      ? "Default"
      : (config.effortOptions.find((option) => option.value === config.selectedEffort)?.label ??
        config.selectedEffort);
  const details = [
    { label: "Model", value: modelLabel },
    ...(config.showEffort ? [{ label: "Effort", value: effortLabel }] : []),
  ];
  const content = (
    <ComposerConfigSections
      models={{
        testId: `${testIdPrefix}-models`,
        header: "Models",
        leading: config.modelsLoading ? (
          <p className="px-2 py-1 text-xs text-muted-foreground">Loading models…</p>
        ) : undefined,
        choices: [
          {
            key: MODEL_SELECT_DEFAULT,
            label: defaultModelLabel(config.modelOptions),
            checked: config.model === MODEL_SELECT_DEFAULT,
            onSelect: () => config.changeModel(MODEL_SELECT_DEFAULT),
            testId: `${testIdPrefix}-model-default`,
          },
          ...config.modelOptions.map((option) => ({
            key: option.id,
            label: nativeModelLabel(option),
            checked: config.model === option.id,
            onSelect: () => config.changeModel(option.id),
            testId: `${testIdPrefix}-model-${option.id}`,
            modelOption: option,
          })),
        ],
      }}
      efforts={
        config.showEffort
          ? {
              testId: `${testIdPrefix}-efforts`,
              header: "Effort",
              choices: [
                {
                  key: EFFORT_SELECT_NONE,
                  label: "Default",
                  checked: config.selectedEffort === EFFORT_SELECT_NONE,
                  onSelect: () => config.changeEffort(EFFORT_SELECT_NONE),
                  testId: `${testIdPrefix}-effort-default`,
                },
                ...config.effortOptions.map((option) => ({
                  key: option.value,
                  label: option.label,
                  checked: config.selectedEffort === option.value,
                  onSelect: () => config.changeEffort(option.value),
                  testId: `${testIdPrefix}-effort-${option.value}`,
                })),
              ],
            }
          : undefined
      }
    />
  );
  return { details, content };
}

function AgentPicker({
  start,
  config,
  testIdPrefix,
}: {
  start: SessionStart;
  /** The selected agent's settings; none while no agent is selected. */
  config: RunConfig | null;
  testIdPrefix: string;
}) {
  const { hosts, hostId, sandboxSelected, agents, agent, agentList, curated } = start;
  const { details, content } =
    config === null ? { details: [], content: null } : modelConfig(config, testIdPrefix);
  return (
    <div className="flex min-w-0 items-center rounded-lg" data-testid={`${testIdPrefix}-agent`}>
      <AgentHarnessPicker
        agentEntries={start.composedAgents}
        harnessEntries={start.harnesses}
        effectiveAgentId={agent?.id ?? null}
        agentLabel={agent?.display_name ?? "Select agent"}
        hasAgents={agentList.length > 0}
        loading={agents === undefined}
        curatedEntries={curated ? agentList : undefined}
        host={sandboxSelected ? undefined : hosts?.find((entry) => entry.host_id === hostId)}
        onSelectAgent={(picked) => start.setPickedAgentId(picked.id)}
        pendingAgent={null}
        pendingAgentId="__unused_pending_agent__"
        onSelectPending={() => {}}
        onCreateCustomAgent={() => {}}
        sandboxSelected={sandboxSelected}
        allowCreateCustomAgent={false}
        contentAlign="start"
        triggerDetails={details}
        triggerIcon={
          agent ? (
            <span className="flex size-4 shrink-0 items-center justify-center">
              <ComposerAgentIcon agent={agent} />
            </span>
          ) : null
        }
        selectedConfigContent={content}
        isEntryConfigurable={(entry) =>
          nativeAgentHasModelSettings(entry) || (entry.id === agent?.id && content !== null)
        }
      />
    </div>
  );
}

// The selected agent's settings start over with each agent, so this remounts per agent.
function AgentSettingsPickers({
  start,
  agent,
  testIdPrefix,
}: {
  start: SessionStart;
  agent: AvailableAgent;
  testIdPrefix: string;
}) {
  const { sandboxSelected, sandboxModels, hostId, hostOnline } = start;
  const config = useForkRunConfig({
    targetHarness: nativeCodingAgentForAvailableAgent(agent)?.harness ?? null,
    targetAgent: agent,
    sourceSession: null,
    sameFamilyAsSource: false,
    sameAgentAsSource: false,
    selectedHostId: hostOnline ? hostId : null,
    remembered: start.rememberedSettings,
    modelCatalog: sandboxSelected
      ? { options: sandboxModels.data?.models ?? [], loading: sandboxModels.isLoading }
      : undefined,
    onChange: start.setRunConfig,
  });
  return (
    <>
      <PermissionPicker agent={agent} config={config} testIdPrefix={testIdPrefix} />
      <AgentPicker start={start} config={config} testIdPrefix={testIdPrefix} />
      {config.isCodex && config.mode === CODEX_NATIVE_BYPASS_APPROVAL_VALUE && (
        <DangerNote testId={`${testIdPrefix}-codex-bypass`}>
          Codex runs with approvals and the command sandbox disabled.
        </DangerNote>
      )}
      {config.hasAgySkip && config.mode === AGY_NATIVE_SKIP_VALUE && (
        <DangerNote testId={`${testIdPrefix}-agy-skip`}>
          Antigravity runs with all tool permission prompts disabled.
        </DangerNote>
      )}
    </>
  );
}

function DangerNote({ testId, children }: { testId: string; children: string }) {
  return (
    <span
      role="alert"
      data-testid={testId}
      title={`${children} It can edit any file and run any command without asking.`}
      className="flex min-w-0 items-center gap-1 text-xs font-medium text-destructive"
    >
      <TriangleAlertIcon className="size-3.5 shrink-0" />
      <span className="truncate">{children}</span>
    </span>
  );
}

/** The host, permission and agent pickers of the message box's footer. */
export function SessionStartPickers({
  start,
  testIdPrefix,
}: {
  start: SessionStart;
  /** Names the controls for tests, such as `space-build`. */
  testIdPrefix: string;
}) {
  const { agent } = start;
  return (
    <>
      <HostPicker start={start} testIdPrefix={testIdPrefix} />
      {agent === undefined ? (
        <AgentPicker start={start} config={null} testIdPrefix={testIdPrefix} />
      ) : (
        <AgentSettingsPickers
          key={agent.id}
          start={start}
          agent={agent}
          testIdPrefix={testIdPrefix}
        />
      )}
    </>
  );
}

/** What still keeps the session from starting, under the message box; nothing when it can. */
export function SessionStartNotices({
  start,
  testIdPrefix,
  agentUnavailableText = "The agent used last time is no longer available. Choose another agent.",
}: {
  start: SessionStart;
  testIdPrefix: string;
  agentUnavailableText?: string;
}) {
  const {
    hosts,
    onlineHosts,
    sandboxRows,
    selectTarget,
    sandboxSelected,
    profileError,
    workspaceInvalid,
    repoUrlPending,
    agentUnavailable,
    agentUnsupported,
  } = start;
  const noTargets = hosts !== undefined && onlineHosts.length === 0 && sandboxRows.length === 0;
  return (
    <>
      {noTargets && (
        <ConnectHostInstructions
          serverUrl={getCliServerUrl()}
          label={
            hosts.length === 0
              ? "No hosts connected yet. Connect one from your terminal:"
              : "No hosts online. Reconnect one from your terminal:"
          }
          onSshConnected={selectTarget}
        />
      )}
      {sandboxSelected && profileError !== null && (
        <p role="status" className="text-sm text-muted-foreground">
          {profileError}
        </p>
      )}
      {workspaceInvalid && (
        <p className="text-sm text-destructive">
          Enter an absolute path, like /home/you/project or ~/project.
        </p>
      )}
      {repoUrlPending && (
        <p className="text-sm text-muted-foreground">
          Add or clear the repository URL to continue.
        </p>
      )}
      {agentUnavailable && (
        <p className="text-sm text-destructive" data-testid={`${testIdPrefix}-agent-unavailable`}>
          {agentUnavailableText}
        </p>
      )}
      {agentUnsupported !== null && <p className="text-sm text-destructive">{agentUnsupported}</p>}
    </>
  );
}
