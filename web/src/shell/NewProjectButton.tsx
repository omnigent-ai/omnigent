import { type CSSProperties, memo, useEffect, useId, useMemo, useRef, useState } from "react";
import {
  ChevronRightIcon,
  FolderIcon,
  FolderOpenIcon,
  FolderPlusIcon,
  GitBranchIcon,
  PlusIcon,
  SmilePlusIcon,
} from "lucide-react";
import { CardRadioGroup, type CardRadioOption } from "@/components/theme/CardRadioGroup";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { EmojiPicker } from "@/components/ProjectIconPicker";
import { useProjects } from "@/hooks/useConversations";
import { useAvailableAgents } from "@/hooks/useAvailableAgents";
import { nativeCodingAgentForAvailableAgent } from "@/lib/nativeCodingAgents";
import { useFactoryRoleModes } from "@/lib/agentLabels";
import { shouldGuardDialogDismiss } from "@/lib/dialogDismissGuard";
import {
  type FactoryProjectPlacement,
  FactoryProjectSettingsError,
  FactoryRuntimeConfigError,
  FactorySetupError,
  useCreateFactoryProject,
} from "@/hooks/useCreateFactoryProject";
import {
  checkHostDirectory,
  useCloneHostRepository,
  useCreateHostDirectory,
} from "@/hooks/useHostFilesystem";
import type { Host } from "@/hooks/useHosts";
import { isFeatureEnabled, sandboxOptionLabel, sandboxProviderOptions } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  SANDBOX_HOST_CHOICE,
  sandboxHostChoice,
  sandboxHostChoiceProvider,
} from "@/lib/hostPreferences";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import {
  factoryRuntimeConfigErrorMessage,
  type FactoryRuntimeConfigIssue,
} from "@/lib/factoryRuntimeConfig";
import { FactoryOptInControl } from "@/projectHome/FactoryOptInField";
import type { Project } from "@/lib/projectsApi";
import { createProjectFolder, PROJECT_FOLDER_PARENT, projectFolderSlug } from "@/lib/projectFolder";
import {
  readLastProjectWorkspace,
  writeLastProjectWorkspace,
} from "@/lib/projectWorkspacePreferences";
import type { LastSandboxRepo } from "@/lib/repoPreferences";
import {
  deriveRepoName,
  isSandboxRepoInCatalog,
  sandboxRepoProblem,
} from "@/lib/sandboxRepositories";
import { SandboxRepositoryPicker } from "./SandboxRepositoryPicker";
import { ProjectAgentFields } from "./ProjectAgentFields";
import { guardModelPickerEscape } from "./ProjectModelPicker";
import { useProjectAgentModelChoices } from "@/hooks/useAgentModelChoices";
import { identityPermissionModes } from "@/projectHome/FactoryIdentitySettings";
import { friendlyDirectoryError, friendlyProjectError } from "./projectCreationErrors";
import { homeProjectLeadIssue } from "./newSessionHome/homeProjectLead";
import { joinPath } from "./WorkspacePicker";
import { WorkspacePickerDialog } from "./WorkspacePickerDialog";
import type { PaletteCommand } from "@/store/paletteCommands";

import { useQuickPickPaletteCommands } from "./screenCommands/useQuickPickPaletteCommands";

interface WorkspaceSelection {
  hostId: string;
  path: string;
}

/** "Run on" value while no target is chosen; Radix Select items can't hold an empty value. */
const NO_RUN_ON_TARGET = "__none__";

type ProjectSource = "folder" | "repository";

const PROJECT_SOURCE_OPTIONS: readonly CardRadioOption<ProjectSource>[] = [
  {
    value: "folder",
    testId: "new-project-source-folder",
    body: (
      <>
        <FolderIcon aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
        <span className="text-ui font-normal md:font-medium">Folder</span>
      </>
    ),
  },
  {
    value: "repository",
    testId: "new-project-source-repository",
    body: (
      <>
        <GitBranchIcon aria-hidden="true" className="size-4 shrink-0 text-muted-foreground" />
        <span className="text-ui font-normal md:font-medium">Repository</span>
      </>
    ),
  },
];

function isSinglePathComponent(name: string): boolean {
  return (
    name !== "." &&
    name !== ".." &&
    !name.includes("/") &&
    !name.includes("\\") &&
    !name.includes("\0")
  );
}

function friendlyCloneError(error: unknown): string {
  const message = error instanceof Error ? error.message.toLowerCase() : "";
  if (message.includes("update this host")) {
    return "This host is too old to clone repositories. Update omnigent on it and try again.";
  }
  if (message.includes("already exists")) {
    return "That destination already exists. It may be a checkout from an earlier attempt: create a folder project from it, or choose a different folder name.";
  }
  if (message.includes("lost contact")) {
    return "The host stopped responding during the clone. The clone may have finished, so check the destination before retrying.";
  }
  if (message.includes("did not finish")) {
    return "The host didn’t finish the clone in time. It may still finish, so check the destination before retrying.";
  }
  if (message.includes("took too long")) {
    return "The clone took too long and was stopped. Delete the partial folder, then try again.";
  }
  if (message.includes("doesn't exist or isn't writable")) {
    return "The parent folder doesn’t exist or can’t be written to. Choose another location.";
  }
  if (message.includes("could not clone")) {
    return "Git couldn’t clone the repository. Check the URL, the branch, and the host’s Git access.";
  }
  if (
    message.includes("host not found") ||
    message.includes("host is offline") ||
    message.includes("disconnected")
  ) {
    return "The host is offline. Reconnect it and try again.";
  }
  return "The repository couldn’t be cloned. Check the details and try again.";
}

const NO_COMMANDS: PaletteCommand[] = [];

export interface CreatedProject {
  id: string;
  factory: boolean;
  leadSessionId?: string;
}

/**
 * "New project" control in the Projects group header. Opens a dialog that
 * creates an EMPTY first-class project (`POST /v1/projects`) — the capability
 * the legacy label model can't express. On success the new folder is expanded
 * (via `onCreated`) so the user can immediately file sessions into it.
 *
 * When the server supports project repositories, the dialog also takes a
 * "Run on" target: a connected host (a folder, or a repository cloned onto it
 * before the project is saved) or a sandbox provider (the repository is saved
 * and cloned when a session starts).
 *
 * Memoized: the Projects header re-renders on every row update (a background
 * turn edge), which never changes this button.
 */
export const NewProjectButton = memo(function NewProjectButton({
  onCreated,
  hostId,
  hosts,
  hostsLoading,
  inPalette = false,
}: {
  /** Called with the project's name, and its id and whether Factory runs it. */
  onCreated: (name: string, created: CreatedProject) => void;
  hostId: string | null;
  hosts: Host[];
  hostsLoading: boolean;
  /** Offer New project… in the QuickPick ⌘K palette; one mounted button does. */
  inPalette?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [name, setName] = useState("");
  const [icon, setIcon] = useState<string | undefined>(undefined);
  const [emojiOpen, setEmojiOpen] = useState(false);
  // Where the project runs: a host id, or a sandbox choice (see sandboxHostChoice).
  const [runOn, setRunOn] = useState<string | null>(null);
  // A host the user picked, as opposed to the default: only a pick is saved for a name-only project.
  const runOnPicked = useRef(false);
  const [sourceMode, setSourceMode] = useState<ProjectSource>("folder");
  const [workspace, setWorkspace] = useState<WorkspaceSelection | null>(null);
  const rememberedWorkspaces = useRef(new Map<string, Promise<string | null>>());
  const workspaceEdit = useRef(0);
  // The remembered folder set automatically, so turning Factory off can take it back.
  const preselectedWorkspace = useRef<WorkspaceSelection | null>(null);
  const [workingDirectoryOpen, setWorkingDirectoryOpen] = useState(false);
  const [createdWorkspace, setCreatedWorkspace] = useState<
    | (WorkspaceSelection & {
        projectName: string;
        defaultFolder: boolean;
      })
    | null
  >(null);
  const [workspacePickerOpen, setWorkspacePickerOpen] = useState(false);
  // null until the user ticks or clears the box; a Factory project then starts with it ticked.
  const [createWorkspaceFolderChoice, setCreateWorkspaceFolder] = useState<boolean | null>(null);
  const [repositories, setRepositories] = useState<LastSandboxRepo[]>([]);
  const [pendingRepoUrl, setPendingRepoUrl] = useState("");
  const [pendingRepoBranch, setPendingRepoBranch] = useState("");
  const [cloneParent, setCloneParent] = useState("~");
  // Set once the user types a destination; until then it follows the repository name.
  const [destinationOverride, setDestinationOverride] = useState<string | null>(null);
  const [parentPickerOpen, setParentPickerOpen] = useState(false);
  // A checkout that succeeded; reused when only the name changes after a failed save.
  const [checkout, setCheckout] = useState<{ key: string; path: string } | null>(null);
  const [repositorySubmitting, setRepositorySubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [runtimeIssue, setRuntimeIssue] = useState<FactoryRuntimeConfigIssue | null>(null);
  const [factoryEnabledChoice, setFactoryEnabledChoice] = useState<boolean | null>(null);
  const [factoryProject, setFactoryProject] = useState<Project | null>(null);
  const [agentId, setAgentId] = useState<string | null>(null);
  const [model, setModel] = useState(NO_RUN_ON_TARGET);
  const [effort, setEffort] = useState(NO_RUN_ON_TARGET);
  const [permissionMode, setPermissionMode] = useState(NO_RUN_ON_TARGET);
  const agentPickerOpen = useRef(false);
  const agentPickerClosedAt = useRef(0);
  const submissionGeneration = useRef(0);
  // Safari confirms an IME candidate with an Enter that isn't flagged as
  // composing, so track composition like the chat composer does.
  const isComposingRef = useRef(false);
  const serverInfo = useServerInfo();
  const factoryAvailable = isFeatureEnabled(serverInfo, "factory");
  const factoryEnabled = factoryEnabledChoice ?? factoryAvailable;
  const choosingFactoryAgent = open && factoryAvailable && factoryEnabled;
  const availableAgents = useAvailableAgents({
    enabled: choosingFactoryAgent,
    pinnedAgentIds: agentId ? [agentId] : [],
  });
  const roleModes = useFactoryRoleModes(choosingFactoryAgent && agentId !== null);
  const selectedAgent = availableAgents.data?.find((agent) => agent.id === agentId);
  const nativeAgent = nativeCodingAgentForAvailableAgent(selectedAgent);
  const harness = nativeAgent?.harness ?? selectedAgent?.harness ?? null;
  const supportsProjectModes =
    factoryAvailable &&
    factoryEnabled &&
    serverInfo !== "loading" &&
    serverInfo.factory_project_permission_modes === true;
  const permissionModes = supportsProjectModes ? identityPermissionModes(harness, roleModes) : [];
  const savedPermissionMode = permissionModes.find(({ value }) => value === permissionMode)?.value;
  const roleModesLoading = choosingFactoryAgent && agentId !== null && roleModes === undefined;
  const projectLeadIssue =
    choosingFactoryAgent && agentId
      ? homeProjectLeadIssue({
          harness,
          agentName: selectedAgent?.display_name ?? "this agent",
          permissionMode: savedPermissionMode,
          modesSaved: supportsProjectModes,
          roleModes,
        })
      : null;
  const repositoryCreation =
    serverInfo !== "loading" && isFeatureEnabled(serverInfo, "project_repository_creation");
  const sandboxProviders =
    repositoryCreation && serverInfo.managed_sandboxes_enabled === true
      ? sandboxProviderOptions(serverInfo)
      : [];
  // Start on the first online host; once hosts have loaded without one, on the first sandbox.
  const firstSandboxChoice =
    sandboxProviders.length > 0 ? sandboxHostChoice(sandboxProviders[0]) : null;
  const defaultRunOn = hostId ?? (hostsLoading ? null : firstSandboxChoice);
  const { data: projects = [] } = useProjects();
  const createFactoryProject = useCreateFactoryProject();
  const createDirectory = useCreateHostDirectory();
  const cloneRepository = useCloneHostRepository();
  const isPending =
    createFactoryProject.createPending ||
    createDirectory.isPending ||
    cloneRepository.isPending ||
    createFactoryProject.factoryPending;
  const configurationDisabled =
    repositorySubmitting ||
    factoryProject !== null ||
    (factoryAvailable && factoryEnabled && createFactoryProject.createPending);

  const onlineHosts = hosts.filter((host) => host.status === "online" && !host.sandbox_provider);
  const sandboxProvider = runOn === null ? undefined : sandboxHostChoiceProvider(runOn);
  const runsOnSandbox = sandboxProvider !== undefined;
  const hostTarget = runOn !== null && !runsOnSandbox ? runOn : null;
  const hostName = hosts.find((host) => host.host_id === hostTarget)?.name ?? "the host";
  const effectiveProvider =
    sandboxProvider ?? (serverInfo !== "loading" ? serverInfo.sandbox_provider : null);
  const modelChoices = useProjectAgentModelChoices(
    choosingFactoryAgent ? (selectedAgent ?? null) : null,
    hostTarget ?? onlineHosts[0]?.host_id ?? null,
    runsOnSandbox ? effectiveProvider : undefined,
    false,
  );
  const modelBlocked =
    choosingFactoryAgent &&
    modelChoices.harnessTakesModel &&
    (modelChoices.unsupported ||
      (model !== NO_RUN_ON_TARGET &&
        (modelChoices.pending || modelChoices.resolveModelId(model) === undefined)));
  const shownEffort = modelChoices.shownEffort(
    effort === NO_RUN_ON_TARGET ? null : effort,
    model === NO_RUN_ON_TARGET ? null : model,
  );
  // Folder UI applies to host targets (and the legacy folder-only dialog).
  const folderMode = !runsOnSandbox && (!repositoryCreation || sourceMode === "folder");
  const workingDirectoryRequired =
    factoryAvailable && factoryEnabled && folderMode && hostTarget !== null;
  const repositoryMode = repositoryCreation && (runsOnSandbox || sourceMode === "repository");
  const repositoryCatalog =
    serverInfo !== "loading" && effectiveProvider
      ? (serverInfo.sandbox_provider_capabilities?.[effectiveProvider]?.repo_catalog ?? [])
      : [];
  const catalogMode =
    factoryAvailable && factoryEnabled && runsOnSandbox && repositoryCatalog.length > 0;
  const selectedRepository = repositories[0];
  const draftRepositoryUrl = (selectedRepository?.url ?? pendingRepoUrl).trim();
  const catalogRepository = repositoryCatalog.find((repo) =>
    isSandboxRepoInCatalog(draftRepositoryUrl, [repo]),
  );
  const unsupportedRepository = catalogMode && draftRepositoryUrl !== "" && !catalogRepository;
  const repoUrl = repositoryMode
    ? (catalogMode
        ? (catalogRepository?.url ?? "")
        : (selectedRepository?.url ?? pendingRepoUrl)
      ).trim()
    : "";
  const repoBranch =
    repositoryMode && !catalogMode
      ? (selectedRepository ? selectedRepository.branch : pendingRepoBranch).trim()
      : "";
  const repoName = repoUrl === "" ? null : deriveRepoName(repoUrl);
  const destinationDefault = repoName ? joinPath(cloneParent, repoName) : "";
  const destinationShown = destinationOverride ?? destinationDefault;
  const folderCreationDisabled = isPending || (!hostsLoading && hostTarget === null);
  // A folder the user already picked wins over the Factory default.
  const createWorkspaceFolder =
    createWorkspaceFolderChoice ?? (workingDirectoryRequired && workspace === null);
  // A Factory project's folder goes under one parent, with -2, -3, … added when the name is taken.
  const nameFolderPath = workingDirectoryRequired
    ? `${PROJECT_FOLDER_PARENT}/${projectFolderSlug(name)}`
    : joinPath("~", name.trim() || "Project name");
  // Editing a sandbox's repository keeps the sandbox, as picking it would.
  const keepSandboxRunOn = () => {
    if (runsOnSandbox) runOnPicked.current = true;
  };

  useEffect(() => {
    if (open && workingDirectoryRequired) setWorkingDirectoryOpen(true);
  }, [open, workingDirectoryRequired]);

  useEffect(() => {
    if (!open || runOnPicked.current || runOn === defaultRunOn) return;
    // A sandbox chosen by default gives way to a host that comes online, unless a save is running.
    const defaultSandbox = runOn !== null && sandboxHostChoiceProvider(runOn) !== undefined;
    if (runOn === null || (defaultSandbox && !isPending && !configurationDisabled)) {
      setRunOn(defaultRunOn);
    }
  }, [runOn, defaultRunOn, open, isPending, configurationDisabled]);

  useEffect(() => {
    // Only replaces the Factory project-named default; plain projects stay folder-free.
    if (!open || !workingDirectoryRequired || hostTarget === null) return;
    let checked = rememberedWorkspaces.current.get(hostTarget);
    if (!checked) {
      const path = readLastProjectWorkspace(hostTarget);
      checked = path
        ? checkHostDirectory(hostTarget, path).then((error) => (error === null ? path : null))
        : Promise.resolve(null);
      rememberedWorkspaces.current.set(hostTarget, checked);
    }
    let current = true;
    const edit = workspaceEdit.current;
    void checked.then((path) => {
      if (!current || path === null || edit !== workspaceEdit.current) return;
      // Built outside the updater: StrictMode may run an updater twice.
      const preselected = { hostId: hostTarget, path };
      preselectedWorkspace.current = preselected;
      setWorkspace((selected) => selected ?? preselected);
      setWorkingDirectoryOpen(true);
    });
    return () => {
      current = false;
    };
  }, [open, workingDirectoryRequired, hostTarget]);

  useEffect(() => {
    // A plain project saves no folder unless the user picks one.
    if (workingDirectoryRequired || preselectedWorkspace.current === null) return;
    const preselected = preselectedWorkspace.current;
    preselectedWorkspace.current = null;
    setWorkspace((selected) => (selected === preselected ? null : selected));
    setWorkingDirectoryOpen(false);
  }, [workingDirectoryRequired]);

  useEffect(
    () => () => {
      submissionGeneration.current += 1;
    },
    [],
  );
  const finishCreation = (project: Project, factory = false, leadSessionId?: string) => {
    submissionGeneration.current += 1;
    setOpen(false);
    setName("");
    setIcon(undefined);
    setRunOn(null);
    runOnPicked.current = false;
    setSourceMode("folder");
    setWorkspace(null);
    setWorkingDirectoryOpen(false);
    setCreatedWorkspace(null);
    setWorkspacePickerOpen(false);
    setCreateWorkspaceFolder(null);
    setRepositories([]);
    setPendingRepoUrl("");
    setPendingRepoBranch("");
    setDestinationOverride(null);
    setParentPickerOpen(false);
    setCheckout(null);
    setRepositorySubmitting(false);
    setSubmitError(null);
    setRuntimeIssue(null);
    onCreated(project.name, { id: project.id, factory, leadSessionId });
    setFactoryProject(null);
    setFactoryEnabledChoice(null);
  };

  // The project exists, so the dialog stays open to retry its Factory setup.
  const showFactorySetupError = (error: FactorySetupError) => {
    const runtimeGuidance = factoryRuntimeConfigErrorMessage(error.cause);
    const detail = runtimeGuidance ? ` ${runtimeGuidance}` : "";
    setSubmitError(
      `${error.message}${detail} Retry, or close this dialog and edit the created project's settings.`,
    );
    setRepositorySubmitting(false);
  };

  const retryFactorySetup = async (project: Project) => {
    const submission = submissionGeneration.current;
    setSubmitError(null);
    try {
      const created = await createFactoryProject.enableFactory(project, {
        isCurrent: () => submission === submissionGeneration.current,
      });
      if (created) finishCreation(created.project, created.factory, created.leadSessionId);
    } catch (error) {
      if (error instanceof FactorySetupError) showFactorySetupError(error);
    }
  };

  const submit = async () => {
    if (createFactoryProject.factoryInFlight() || isPending || repositorySubmitting) return;
    if (factoryProject) {
      if (factoryAvailable) await retryFactorySetup(factoryProject);
      return;
    }
    if (roleModesLoading || modelBlocked) return;
    if (projectLeadIssue) {
      setSubmitError(projectLeadIssue);
      return;
    }
    const trimmed = name.trim();
    if (trimmed === "") return;
    workspaceEdit.current += 1;
    const submission = ++submissionGeneration.current;
    setSubmitError(null);

    // Existing project names must be unique before repository setup starts.
    if (projects.some((project) => project.name === trimmed)) {
      setSubmitError("A project with this name already exists. Use a different name.");
      return;
    }
    const url = repoUrl;
    const branch = repoBranch;
    const destination = (destinationOverride ?? destinationDefault).trim();
    const locking = repositoryMode && url !== "";
    if (repositoryMode) {
      if (unsupportedRepository) {
        setSubmitError(
          `${sandboxOptionLabel(effectiveProvider)} can't open this repository. Pick one above, or choose your own laptop or devbox.`,
        );
        return;
      }
      if (!catalogMode && selectedRepository && pendingRepoUrl.trim() !== "") {
        setSubmitError(
          sandboxRepoProblem(pendingRepoUrl, "")?.message ??
            "Add or clear the repository URL before creating the project.",
        );
        return;
      }
      // Also catches a branch typed without a URL.
      const problem = sandboxRepoProblem(url, branch);
      if (problem) {
        setSubmitError(problem.message);
        return;
      }
    }
    if (locking) {
      if (runOn === null) {
        setSubmitError("Choose where to run the repository.");
        return;
      }
      if (hostTarget !== null) {
        if (destination === "") {
          setSubmitError("Choose where to clone the repository.");
          return;
        }
        if (!onlineHosts.some((host) => host.host_id === hostTarget)) {
          setSubmitError("The host is offline. Reconnect it and try again.");
          return;
        }
      }
    }

    let selectedWorkspace = folderMode ? workspace : null;
    // Captured now: a folder filled in from memory isn't a new pick to remember.
    const workspacePicked =
      selectedWorkspace !== null && selectedWorkspace !== preselectedWorkspace.current;
    if (folderMode && createWorkspaceFolder) {
      if (!workingDirectoryRequired && !isSinglePathComponent(trimmed)) {
        setSubmitError("Use a project name without slashes or dot segments to create a folder.");
        return;
      }
      if (hostTarget === null) {
        setSubmitError("Connect a host before creating a working directory.");
        return;
      }
      if (
        createdWorkspace?.hostId === hostTarget &&
        createdWorkspace.projectName === trimmed &&
        createdWorkspace.defaultFolder === workingDirectoryRequired
      ) {
        selectedWorkspace = createdWorkspace;
      } else {
        try {
          // A retry after a taken name must not reach a host the user has since left.
          const create = (folder: string) =>
            submission === submissionGeneration.current
              ? createDirectory.mutateAsync({ hostId: hostTarget, path: folder })
              : Promise.reject(new Error("The project submission was replaced."));
          const path = workingDirectoryRequired
            ? await createProjectFolder(trimmed, create)
            : await create(joinPath("~", trimmed));
          if (submission !== submissionGeneration.current) return;
          selectedWorkspace = { hostId: hostTarget, path };
          setCreatedWorkspace({
            ...selectedWorkspace,
            projectName: trimmed,
            defaultFolder: workingDirectoryRequired,
          });
        } catch (error) {
          if (submission !== submissionGeneration.current) return;
          setSubmitError(friendlyDirectoryError(error));
          return;
        }
      }
    }

    if (submission !== submissionGeneration.current) return;
    if (locking) setRepositorySubmitting(true);
    let checkoutPath: string | null = null;
    if (locking && hostTarget !== null) {
      const key = [hostTarget, url, branch, destination].join("\n");
      if (checkout?.key === key) {
        checkoutPath = checkout.path;
      } else {
        try {
          checkoutPath = await cloneRepository.mutateAsync({
            hostId: hostTarget,
            url,
            branch: branch || undefined,
            path: destination,
          });
        } catch (error) {
          if (submission !== submissionGeneration.current) return;
          setRepositorySubmitting(false);
          setSubmitError(friendlyCloneError(error));
          return;
        }
        if (submission !== submissionGeneration.current) return;
        setCheckout({ key, path: checkoutPath });
      }
    }

    const config: FactoryProjectPlacement = {};
    if (icon) config.icon = icon;
    if (runsOnSandbox) {
      config.host_id = SANDBOX_HOST_CHOICE;
      if (sandboxProvider) config.sandbox_provider = sandboxProvider;
    } else if (hostTarget !== null) {
      if (checkoutPath !== null) {
        config.host_id = hostTarget;
        config.workspace = checkoutPath;
      } else if (selectedWorkspace) {
        config.host_id = selectedWorkspace.hostId;
        config.workspace = selectedWorkspace.path;
      } else if (runOnPicked.current || repositoryMode || (factoryAvailable && factoryEnabled)) {
        config.host_id = hostTarget;
      }
    }
    if (locking) config.repository = branch ? { url, branch } : { url };
    setRuntimeIssue(null);
    const isCurrent = () => submission === submissionGeneration.current;
    try {
      const created = await createFactoryProject.create(
        {
          name: trimmed,
          config,
          factory: factoryEnabled,
          roleModes,
          ...(factoryAvailable && factoryEnabled && agentId
            ? {
                launch: {
                  agentId,
                  harness,
                  model:
                    modelChoices.harnessTakesModel && model !== NO_RUN_ON_TARGET
                      ? modelChoices.resolveModelId(model)
                      : undefined,
                  effort:
                    shownEffort.options !== null ? (shownEffort.value ?? undefined) : undefined,
                  permissionMode: savedPermissionMode,
                },
              }
            : {}),
        },
        {
          isCurrent,
          onCreated: (project, factory) => {
            // Remember a Factory project's picked folder, not one made for its name.
            if (
              factory &&
              workingDirectoryRequired &&
              !createWorkspaceFolder &&
              workspacePicked &&
              selectedWorkspace &&
              config.workspace
            ) {
              writeLastProjectWorkspace(selectedWorkspace.hostId, selectedWorkspace.path);
            }
            if (factory) setFactoryProject(project);
          },
        },
      );
      if (created) finishCreation(created.project, created.factory, created.leadSessionId);
    } catch (error) {
      if (!isCurrent()) return;
      if (error instanceof FactorySetupError) {
        showFactorySetupError(error);
        return;
      }
      setRepositorySubmitting(false);
      if (error instanceof FactoryRuntimeConfigError) {
        setRuntimeIssue(error.issue);
      } else if (error instanceof FactoryProjectSettingsError) {
        setSubmitError(error.message);
      } else if (checkoutPath !== null) {
        setSubmitError(
          `${friendlyProjectError(error)} The repository is already checked out at ${checkoutPath}.`,
        );
      }
    }
  };

  // Start fresh unless the open dialog still needs to finish its Factory setup.
  const openDialog = () => {
    if (
      open &&
      (factoryProject !== null ||
        createFactoryProject.factoryInFlight() ||
        (factoryAvailable && factoryEnabled && isPending))
    )
      return;
    submissionGeneration.current += 1;
    rememberedWorkspaces.current.clear();
    preselectedWorkspace.current = null;
    workspaceEdit.current += 1;
    setName("");
    setFactoryEnabledChoice(null);
    setFactoryProject(null);
    setAgentId(null);
    setModel(NO_RUN_ON_TARGET);
    setEffort(NO_RUN_ON_TARGET);
    setPermissionMode(NO_RUN_ON_TARGET);
    agentPickerOpen.current = false;
    agentPickerClosedAt.current = 0;
    setIcon(undefined);
    setRunOn(defaultRunOn);
    runOnPicked.current = false;
    setSourceMode("folder");
    setWorkspace(null);
    setWorkingDirectoryOpen(false);
    setCreatedWorkspace(null);
    setWorkspacePickerOpen(false);
    setCreateWorkspaceFolder(null);
    setRepositories([]);
    setPendingRepoUrl("");
    setPendingRepoBranch("");
    setCloneParent("~");
    setDestinationOverride(null);
    setParentPickerOpen(false);
    setCheckout(null);
    setRepositorySubmitting(false);
    setSubmitError(null);
    setRuntimeIssue(null);
    setOpen(true);
  };
  const openDialogRef = useRef(openDialog);
  openDialogRef.current = openDialog;
  const paletteCommands = useMemo<PaletteCommand[]>(
    () =>
      inPalette
        ? [
            {
              id: "project.new",
              label: "New project…",
              icon: FolderPlusIcon,
              keywords: ["project", "folder", "create", "add"],
              // The dialog takes focus once the palette has closed.
              movesFocus: true,
              run: () => openDialogRef.current(),
            },
          ]
        : NO_COMMANDS,
    [inPalette],
  );
  // Each button's own key: one that doesn't offer the command (Canvas) never withdraws another's.
  const paletteSource = `new-project:${useId()}`;
  useQuickPickPaletteCommands(paletteSource, "Project", paletteCommands);

  const dialog = (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        // A clone or save in flight keeps the dialog open until it settles.
        if (
          !next &&
          (repositorySubmitting ||
            createFactoryProject.factoryInFlight() ||
            (factoryAvailable && factoryEnabled && isPending))
        )
          return;
        if (!next) {
          submissionGeneration.current += 1;
        }
        setOpen(next);
        if (!next) {
          setEmojiOpen(false);
          setWorkspacePickerOpen(false);
          setParentPickerOpen(false);
        }
      }}
    >
      {/* The Factory form can outgrow a phone screen. Cap it inside both system bars,
          since Android's WebView reports no safe-area env(), and scroll the rest. */}
      <DialogContent
        className="max-h-[calc(100dvh_-_2_*_max(var(--omnigent-safe-top),var(--omnigent-safe-bottom))_-_2rem)] overflow-y-auto sm:max-w-lg"
        onEscapeKeyDown={guardModelPickerEscape}
        onInteractOutside={(event) => {
          if (
            factoryAvailable &&
            factoryEnabled &&
            shouldGuardDialogDismiss(event.target, {
              selectOpen: agentPickerOpen.current,
              msSinceSelectClose: Date.now() - agentPickerClosedAt.current,
            })
          )
            event.preventDefault();
        }}
        onClick={(e) => e.stopPropagation()}
        // emoji-mart preventDefaults the pointer event, so Radix's own
        // outside-dismissal never fires for clicks elsewhere in the modal.
        // Catch them in the capture phase and close the picker ourselves,
        // unless the pointer is inside the picker or on its trigger tile.
        onPointerDownCapture={(e) => {
          if (!emojiOpen) return;
          const target = e.target as Element;
          if (
            target.closest('[data-slot="popover-content"]') ||
            target.closest('[data-testid="new-project-icon"]')
          )
            return;
          setEmojiOpen(false);
        }}
      >
        <DialogHeader>
          <DialogTitle>New project</DialogTitle>
          <DialogDescription>
            Create a project, then file sessions into it from a session's menu.
          </DialogDescription>
        </DialogHeader>
        <fieldset disabled={configurationDisabled} className="contents">
          {/* One combined control: emoji tile (left) + name (right) share a
            single border, so it reads as a single input. */}
          <div className="flex items-stretch overflow-hidden rounded-lg border border-input">
            <Popover open={emojiOpen} onOpenChange={setEmojiOpen}>
              <PopoverTrigger asChild>
                <button
                  type="button"
                  aria-label="Choose project icon"
                  data-testid="new-project-icon"
                  className="flex w-[38px] shrink-0 cursor-pointer items-center justify-center self-stretch bg-primary/10 outline-none transition-colors"
                >
                  {icon ? (
                    <span className="text-xl leading-none">{icon}</span>
                  ) : (
                    <SmilePlusIcon className="size-4 text-primary" />
                  )}
                </button>
              </PopoverTrigger>
              <PopoverContent
                align="start"
                // Publish the collision-aware available viewport height (Radix
                // exposes it as a CSS var), capped at the picker's natural size,
                // so the .emoji-picker-popover rule in index.css shrinks
                // emoji-mart to fit — it then scrolls its grid internally
                // instead of clipping on short screens.
                collisionPadding={8}
                style={
                  {
                    "--emoji-picker-height":
                      "min(420px, var(--radix-popover-content-available-height))",
                  } as CSSProperties
                }
                className="emoji-picker-popover flex max-h-[var(--radix-popover-content-available-height)] w-auto flex-col overflow-hidden p-0"
                // The Dialog's scroll lock (react-remove-scroll) preventDefaults
                // wheel events over the picker — it can't see emoji-mart's scroll
                // region inside shadow DOM. Stop the wheel from reaching the
                // document-level lock so the grid scrolls.
                onWheel={(e) => e.stopPropagation()}
                onInteractOutside={() => setEmojiOpen(false)}
              >
                <EmojiPicker
                  onSelect={(native) => {
                    setIcon(native);
                    setEmojiOpen(false);
                  }}
                />
              </PopoverContent>
            </Popover>
            <input
              autoFocus
              className="w-full bg-transparent px-3 py-2 text-ui outline-none"
              placeholder="Project name…"
              value={name}
              onChange={(e) => setName(e.target.value)}
              onCompositionStart={() => {
                isComposingRef.current = true;
              }}
              onCompositionEnd={() => {
                isComposingRef.current = false;
              }}
              onKeyDown={(e) => {
                if (isImeCompositionKeyEvent(e, isComposingRef.current)) return;
                if (e.key === "Enter") {
                  e.preventDefault();
                  void submit();
                }
              }}
            />
          </div>
          {repositoryCreation && (
            <div className="flex flex-col gap-1.5">
              <label htmlFor="new-project-run-on" className="font-medium text-ui">
                Run on
              </label>
              <Select
                value={runOn ?? NO_RUN_ON_TARGET}
                // Radix opens on pointerdown without checking the fieldset's disabled state.
                disabled={configurationDisabled}
                onValueChange={(next) => {
                  runOnPicked.current = true;
                  if (next !== runOn) {
                    // A submission still creating a folder for the old target must not save it.
                    submissionGeneration.current += 1;
                    setWorkspace(null);
                    setCreatedWorkspace(null);
                    setCreateWorkspaceFolder(null);
                    setCloneParent("~");
                    setDestinationOverride(null);
                  }
                  setRunOn(next);
                  setSubmitError(null);
                  setRuntimeIssue(null);
                }}
              >
                <SelectTrigger id="new-project-run-on" className="w-full data-[size=default]:h-10">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {runOn === null && (
                    <SelectItem value={NO_RUN_ON_TARGET} disabled>
                      {hostsLoading ? "Loading hosts…" : "No host available"}
                    </SelectItem>
                  )}
                  {runOn !== null &&
                    !onlineHosts.some((host) => host.host_id === runOn) &&
                    !sandboxProviders.some((provider) => sandboxHostChoice(provider) === runOn) && (
                      <SelectItem value={runOn}>
                        {hostsLoading ? "Loading hosts…" : hostName}
                      </SelectItem>
                    )}
                  {onlineHosts.map((host) => (
                    <SelectItem key={host.host_id} value={host.host_id}>
                      {host.name}
                    </SelectItem>
                  ))}
                  {sandboxProviders.map((provider) => (
                    <SelectItem
                      key={sandboxHostChoice(provider)}
                      value={sandboxHostChoice(provider)}
                    >
                      {sandboxOptionLabel(provider)}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          )}
          {repositoryCreation && !runsOnSandbox && hostTarget !== null && (
            <div>
              <span id="new-project-source-label" className="sr-only">
                Project source
              </span>
              <CardRadioGroup<ProjectSource>
                compact
                labelledBy="new-project-source-label"
                value={sourceMode}
                onSelect={(next) => {
                  // Re-picking the current source must not abandon a submission in flight.
                  if (next === sourceMode) return;
                  submissionGeneration.current += 1;
                  setSourceMode(next);
                  setSubmitError(null);
                }}
                className="flex gap-2"
                items={PROJECT_SOURCE_OPTIONS}
              />
            </div>
          )}
          {repositoryMode && (
            <div className="flex flex-col gap-2" data-testid="new-project-repository">
              {catalogMode ? (
                <Select
                  value={repoUrl || draftRepositoryUrl || NO_RUN_ON_TARGET}
                  disabled={configurationDisabled}
                  onValueChange={(value) => {
                    keepSandboxRunOn();
                    setRepositories(value === NO_RUN_ON_TARGET ? [] : [{ url: value, branch: "" }]);
                    setPendingRepoUrl("");
                    setPendingRepoBranch("");
                    setSubmitError(null);
                  }}
                >
                  <SelectTrigger
                    aria-label="Repository"
                    className="w-full data-[size=default]:h-10"
                  >
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    <SelectItem value={NO_RUN_ON_TARGET}>Provider default</SelectItem>
                    {unsupportedRepository && (
                      <SelectItem value={draftRepositoryUrl} disabled>
                        {draftRepositoryUrl}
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
                    keepSandboxRunOn();
                    // The picker adds a URL with a blank branch; keep the branch typed for it.
                    const typedBranch = pendingRepoBranch.trim();
                    if (repositories.length === 0) {
                      setRepositories(
                        next.map((repo) =>
                          repo.branch === "" && typedBranch !== ""
                            ? { ...repo, branch: typedBranch }
                            : repo,
                        ),
                      );
                      setPendingRepoBranch("");
                    } else {
                      setRepositories(next);
                    }
                    setSubmitError(null);
                  }}
                  maxRepos={1}
                  pendingUrl={pendingRepoUrl}
                  onPendingUrlChange={(url) => {
                    keepSandboxRunOn();
                    setPendingRepoUrl(url);
                    setSubmitError(null);
                  }}
                  testIdPrefix="new-project-repo"
                />
              )}
              {!catalogMode && repositories.length === 0 && (
                <input
                  aria-label="Branch"
                  placeholder="Default branch"
                  value={pendingRepoBranch}
                  onChange={(event) => {
                    keepSandboxRunOn();
                    setPendingRepoBranch(event.target.value);
                    setSubmitError(null);
                  }}
                  className="h-10 rounded-lg border border-input bg-transparent px-3 text-ui outline-none"
                />
              )}
              {hostTarget !== null ? (
                <>
                  <label htmlFor="new-project-clone-into" className="font-medium text-ui">
                    Clone into
                  </label>
                  <div className="flex items-center gap-2">
                    <input
                      id="new-project-clone-into"
                      className="h-10 min-w-0 flex-1 rounded-lg border border-input bg-transparent px-3 text-ui outline-none"
                      placeholder="~/repository"
                      value={destinationShown}
                      onChange={(event) => {
                        setDestinationOverride(event.target.value);
                        setSubmitError(null);
                      }}
                    />
                    <Button
                      type="button"
                      variant="outline"
                      disabled={isPending}
                      onClick={() => setParentPickerOpen(true)}
                    >
                      Browse
                    </Button>
                  </div>
                  <p className="text-xs text-muted-foreground">
                    Cloned onto {hostName} before the project is saved.
                  </p>
                  <WorkspacePickerDialog
                    open={parentPickerOpen}
                    onOpenChange={setParentPickerOpen}
                    hostId={hostTarget}
                    initialPath={cloneParent}
                    title="Choose parent folder"
                    description="Choose the folder the repository will be cloned into."
                    onConfirm={(path) => {
                      setCloneParent(path);
                      setDestinationOverride(null);
                    }}
                  />
                </>
              ) : (
                <p className="text-xs text-muted-foreground">
                  Saved with this project. The repository will be prepared when you start a session.
                </p>
              )}
            </div>
          )}
          {folderMode && (
            <Collapsible open={workingDirectoryOpen} onOpenChange={setWorkingDirectoryOpen}>
              <CollapsibleTrigger className="group flex w-full cursor-pointer items-center gap-1 rounded-sm text-left outline-none focus-visible:ring-3 focus-visible:ring-ring/50">
                <span className="font-medium text-ui">
                  Working directory{" "}
                  <span className="font-normal text-muted-foreground">
                    ({workingDirectoryRequired ? "required" : "optional"})
                  </span>
                </span>
                <ChevronRightIcon className="size-4 shrink-0 text-muted-foreground transition-transform duration-200 ease-out group-data-[state=open]:rotate-90" />
              </CollapsibleTrigger>
              <CollapsibleContent className="new-project-working-directory-content mt-2 flex flex-col gap-1.5">
                <label
                  htmlFor="new-project-create-workspace"
                  className={`flex h-10 items-center gap-2 rounded-lg border border-input bg-transparent px-3 text-ui ${
                    folderCreationDisabled ? "cursor-not-allowed opacity-50" : "cursor-pointer"
                  }`}
                >
                  <Checkbox
                    id="new-project-create-workspace"
                    checked={createWorkspaceFolder}
                    onCheckedChange={(checked) => {
                      workspaceEdit.current += 1;
                      setCreateWorkspaceFolder(checked === true);
                      setSubmitError(null);
                      setRuntimeIssue(null);
                    }}
                    disabled={folderCreationDisabled}
                  />
                  <span>Create a folder using the project name</span>
                </label>
                <button
                  id="new-project-workspace"
                  type="button"
                  data-testid="new-project-workspace"
                  aria-label={`Working directory: ${
                    createWorkspaceFolder ? nameFolderPath : workspace?.path || "Not selected"
                  }`}
                  onClick={() => setWorkspacePickerOpen(true)}
                  disabled={createWorkspaceFolder || hostTarget === null || isPending}
                  className="flex h-10 w-full items-center justify-between gap-3 rounded-lg border border-input bg-transparent px-3 text-ui outline-none transition-colors hover:bg-muted/50 disabled:cursor-not-allowed disabled:opacity-50"
                >
                  <span className="flex min-w-0 items-center gap-2">
                    <FolderOpenIcon className="size-4 shrink-0 text-muted-foreground" />
                    <span className="truncate">
                      {createWorkspaceFolder
                        ? nameFolderPath
                        : workspace?.path || (hostsLoading ? "Loading hosts…" : "Choose a folder…")}
                    </span>
                  </span>
                  <span className="shrink-0 text-muted-foreground text-sm">Browse</span>
                </button>
                <WorkspacePickerDialog
                  open={workspacePickerOpen}
                  onOpenChange={setWorkspacePickerOpen}
                  hostId={hostTarget}
                  initialPath={workspace?.path}
                  onConfirm={(path) => {
                    if (hostTarget !== null) {
                      workspaceEdit.current += 1;
                      preselectedWorkspace.current = null;
                      setWorkspace({ hostId: hostTarget, path });
                      setRuntimeIssue(null);
                    }
                  }}
                  description="Choose a default working directory for sessions in this project."
                />
              </CollapsibleContent>
            </Collapsible>
          )}
          {factoryAvailable && (
            <FactoryOptInControl
              creatorControls
              checked={factoryEnabled}
              disabled={isPending || configurationDisabled}
              onCheckedChange={(enabled) => {
                setFactoryEnabledChoice(enabled);
                setRuntimeIssue(null);
              }}
              saveImmediately={false}
            />
          )}
          {factoryAvailable && factoryEnabled && (
            <ProjectAgentFields
              testIdPrefix="new-project"
              modelTargetLabel={runsOnSandbox ? sandboxOptionLabel(effectiveProvider) : hostName}
              modelCatalogEmptyHint="No model catalog available — connect a host to choose from its models"
              agentId={agentId}
              setAgentId={setAgentId}
              model={model}
              setModel={setModel}
              effort={effort}
              setEffort={setEffort}
              permissionMode={permissionMode}
              setPermissionMode={setPermissionMode}
              agents={availableAgents.data ?? []}
              choices={modelChoices}
              permissionHarness={harness}
              supportsProjectModes={supportsProjectModes}
              roleModes={roleModes}
              loading={availableAgents.isPending || availableAgents.isPlaceholderData}
              entriesFailed={availableAgents.isError}
              host={hosts.find((host) => host.host_id === hostTarget)}
              sandboxSelected={runsOnSandbox}
              disabled={isPending || configurationDisabled}
              onDropdownOpenChange={(next) => {
                agentPickerOpen.current = next;
                if (!next) agentPickerClosedAt.current = Date.now();
              }}
            />
          )}
          {roleModesLoading && (
            <p role="status" className="text-ui text-muted-foreground">
              Loading agent permissions…
            </p>
          )}
          {runtimeIssue && (
            <p className="text-ui text-destructive" role="alert">
              {runtimeIssue.message}
            </p>
          )}
          {(submitError || createFactoryProject.createError !== null) && (
            <p className="text-ui text-destructive" role="alert">
              {submitError ?? friendlyProjectError(createFactoryProject.createError)}
            </p>
          )}
        </fieldset>
        <DialogFooter className="border-t-0 bg-transparent">
          <Button
            type="button"
            variant="ghost"
            onClick={() => setOpen(false)}
            disabled={isPending || repositorySubmitting}
          >
            {factoryProject ? "Close" : "Cancel"}
          </Button>
          <Button
            type="button"
            data-testid="new-project-confirm"
            loading={isPending}
            disabled={
              (factoryProject === null && name.trim() === "") ||
              isPending ||
              repositorySubmitting ||
              (factoryProject === null && (roleModesLoading || modelBlocked)) ||
              (factoryProject !== null && !factoryAvailable)
            }
            onClick={() => void submit()}
          >
            {factoryProject ? "Retry Factory setup" : "Create"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );

  return (
    <>
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label="New project"
            data-testid="new-project"
            className="text-muted-foreground mobile-touch-target"
            onClick={(e) => {
              e.stopPropagation();
              openDialog();
            }}
          >
            <PlusIcon className="size-3.5" />
          </Button>
        </TooltipTrigger>
        <TooltipContent side="bottom">New project</TooltipContent>
      </Tooltip>
      {dialog}
    </>
  );
});
