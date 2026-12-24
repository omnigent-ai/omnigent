// The home composer's project mode: a starter card names a new Factory project, and
// sending creates it, starts its Lead and queues the prompt as the Lead's setup brief.

import { useEffect, useRef, useState } from "react";
import { useCreateHostDirectory } from "@/hooks/useHostFilesystem";
import {
  type CreatedFactoryProject,
  type FactoryProjectLaunchSettings,
  type FactoryProjectPlacement,
  FactoryProjectSettingsError,
  FactoryRuntimeConfigError,
  FactorySetupError,
  useCreateFactoryProject,
} from "@/hooks/useCreateFactoryProject";
import { factoryRuntimeConfigErrorMessage } from "@/lib/factoryRuntimeConfig";
import { SANDBOX_HOST_CHOICE } from "@/lib/hostPreferences";
import { createProjectFolder } from "@/lib/projectFolder";
import type { NewFactoryTemplate, Project } from "@/lib/projectsApi";
import type { LastSandboxRepo } from "@/lib/repoPreferences";
import { queueProjectSetup } from "@/projectHome/FactorySetupProject";
import { friendlyDirectoryError, friendlyProjectError } from "@/shell/projectCreationErrors";

/** A homepage option a project starts from. */
export interface HomeProjectIdea {
  title: string;
  /** Custom's name for the project, which leaves the prompt to the person; a card uses its title. */
  defaultName?: string;
  template?: NewFactoryTemplate;
}

export interface HomeProjectDraft {
  /** The starter card's title, which marks the chosen card. */
  ideaTitle: string;
  template?: NewFactoryTemplate;
  /** Custom: the person writes the prompt. */
  custom: boolean;
  name: string;
  /** A new folder under the projects folder, or the composer's current folder. */
  folder: "new" | "current";
}

export type HomeProjectPhase = "creating" | "starting";

export interface HomeProjectError {
  message: string;
  /** Whether trying again unchanged can succeed. */
  retryable: boolean;
}

/** What the composer launches with, read when Create project is pressed. */
export interface HomeProjectRequest {
  brief: string;
  /** Run in a sandbox, or `null` for the selected host. */
  sandbox: { provider: string | null; repositories: readonly LastSandboxRepo[] } | null;
  hostId: string | null;
  /** The composer's folder on the host, used when the draft keeps it; `null` when none is chosen. */
  workspace: string | null;
  launch: FactoryProjectLaunchSettings;
}

// New project's wording for a taken name, which trying again can't fix.
function duplicateProjectMessage(): string {
  return friendlyProjectError(new Error("already exists"));
}

/** `base`, or `base 2`, `base 3`… when a saved project already has that name. */
function untakenName(base: string, projects: readonly { id: string | null; name: string }[]) {
  const taken = (name: string) =>
    projects.some((project) => project.id !== null && project.name === name);
  if (!taken(base)) return base;
  for (let suffix = 2; ; suffix++) {
    if (!taken(`${base} ${suffix}`)) return `${base} ${suffix}`;
  }
}

const FACTORY_OFF_MESSAGE =
  "The project was created, but Factory was off so no lead session was started.";

const ONE_REPOSITORY_MESSAGE =
  "A project works in one repository. Keep one in the sandbox’s repositories to create it.";

// The notice's own Try again link follows this.
const CREATE_FAILED_MESSAGE = "The project couldn’t be created.";
// Names the folder menu's "Choose another folder…" item; home has no checkbox.
const OTHER_FOLDER_HINT = "Choose another folder.";

/** The chosen starter card's project: its name and folder, then its creation. */
export function useHomeProject({
  projects,
  factoryOn,
  onCreated,
}: {
  /** The projects listed so far; one without an id isn't saved yet. */
  projects: readonly { id: string | null; name: string }[];
  /** Whether Factory is on for this viewer; a saved project's setup waits while it's off. */
  factoryOn: boolean;
  /** The project is set up and its brief queued; the composer opens it. */
  onCreated: (project: Project) => void;
}) {
  const [draft, setDraft] = useState<HomeProjectDraft | null>(null);
  // Custom's default name until the person renames the project or creates it.
  const [defaultName, setDefaultName] = useState<string | null>(null);
  const [phase, setPhase] = useState<HomeProjectPhase | null>(null);
  const [error, setError] = useState<HomeProjectError | null>(null);
  // The label of the approval-skipping mode the project replaced with the harness default.
  const [modeReset, setModeReset] = useState<string | null>(null);
  // Saved, but its Factory setup failed: trying again retries only the setup.
  const [savedProject, setSavedProject] = useState<Project | null>(null);
  // A retry reuses the folder an earlier attempt made for the same host and name.
  const createdFolder = useRef<{ hostId: string; name: string; path: string } | null>(null);
  const generation = useRef(0);
  const factoryProject = useCreateFactoryProject();
  const createDirectory = useCreateHostDirectory();
  // Leaving the page ends a submission, so a folder made after that creates no project.
  useEffect(
    () => () => {
      generation.current += 1;
    },
    [],
  );

  const reset = () => {
    generation.current += 1;
    setPhase(null);
    setError(null);
    setModeReset(null);
    setSavedProject(null);
  };

  const enter = (idea: HomeProjectIdea) => {
    if (phase !== null) return;
    // Another card keeps the composer's mode, so a mode it replaced stays explained.
    const keptModeReset = draft !== null ? modeReset : null;
    reset();
    setModeReset(keptModeReset);
    setDefaultName(idea.defaultName ?? null);
    setDraft({
      ideaTitle: idea.title,
      template: idea.template,
      custom: idea.defaultName !== undefined,
      name: idea.defaultName ?? idea.title,
      folder: "new",
    });
  };

  const leave = () => {
    reset();
    setDraft(null);
    setDefaultName(null);
  };

  const update = (changes: Partial<Pick<HomeProjectDraft, "name" | "folder">>) => {
    if (phase !== null || savedProject !== null) return;
    setError(null);
    if (changes.name !== undefined) setDefaultName(null);
    setDraft((current) => (current ? { ...current, ...changes } : current));
  };

  // A default name skips one a saved project has, even one listed after Custom was chosen,
  // so Send doesn't open on the taken-name error.
  const shownDraft =
    draft !== null && defaultName !== null
      ? { ...draft, name: untakenName(defaultName, projects) }
      : draft;

  const fail = (failure: unknown) => {
    setPhase(null);
    if (failure instanceof FactorySetupError) {
      setSavedProject(failure.project);
      const guidance = factoryRuntimeConfigErrorMessage(failure.cause);
      setError({
        message: guidance ? `${failure.message} ${guidance}` : failure.message,
        retryable: true,
      });
    } else if (
      failure instanceof FactoryProjectSettingsError ||
      failure instanceof FactoryRuntimeConfigError
    ) {
      setError({ message: failure.message, retryable: false });
    } else {
      const message = friendlyProjectError(failure, CREATE_FAILED_MESSAGE);
      setError({ message, retryable: message !== duplicateProjectMessage() });
    }
  };

  const handOff = ({ project, factory, leadSessionId }: CreatedFactoryProject, brief: string) => {
    createdFolder.current = null;
    // Factory turned off during the create: no Lead has the brief, so keep it for a retry.
    if (!factory) {
      setPhase(null);
      setSavedProject(project);
      return setError({ message: FACTORY_OFF_MESSAGE, retryable: true });
    }
    queueProjectSetup(project.id, { leadSessionId: leadSessionId ?? null, brief });
    // The Lead's page replaces the composer, which says "Starting Lead…" until then.
    setPhase("starting");
    onCreated(project);
  };

  // A saved project can't set up Factory while it's off, so its retry waits.
  const setupWaits = savedProject !== null && !factoryOn;

  const submit = async (request: HomeProjectRequest) => {
    if (shownDraft === null || phase !== null || setupWaits || factoryProject.factoryInFlight())
      return;
    // The project keeps the name it's created with, whatever the list shows later.
    if (defaultName !== null) {
      setDefaultName(null);
      setDraft(shownDraft);
    }
    const run = ++generation.current;
    const isCurrent = () => run === generation.current;
    const onProgress = (step: "creating-project" | "starting-lead") =>
      setPhase(step === "starting-lead" ? "starting" : "creating");
    setError(null);
    setPhase("creating");
    try {
      if (savedProject !== null) {
        const created = await factoryProject.enableFactory(savedProject, { isCurrent, onProgress });
        if (!isCurrent()) return;
        if (created === null) return setPhase(null);
        return handOff(created, request.brief);
      }
      const name = shownDraft.name.trim();
      if (projects.some((project) => project.id !== null && project.name === name)) {
        setPhase(null);
        return setError({ message: duplicateProjectMessage(), retryable: false });
      }
      if ((request.sandbox?.repositories.length ?? 0) > 1) {
        setPhase(null);
        return setError({ message: ONE_REPOSITORY_MESSAGE, retryable: false });
      }
      const config = await placement(request, name, isCurrent);
      if (config === null || !isCurrent()) return;
      const created = await factoryProject.create(
        {
          name,
          config,
          launch: request.launch,
          ...(shownDraft.template ? { template: shownDraft.template } : {}),
        },
        { isCurrent, onProgress },
      );
      if (!isCurrent()) return;
      if (created === null) return setPhase(null);
      handOff(created, request.brief);
    } catch (failure) {
      if (isCurrent()) fail(failure);
    }
  };

  /** Where the project runs; `null` once a folder it needed couldn't be made. */
  const placement = async (
    request: HomeProjectRequest,
    name: string,
    isCurrent: () => boolean,
  ): Promise<FactoryProjectPlacement | null> => {
    if (request.sandbox !== null) {
      const [repository] = request.sandbox.repositories;
      return {
        host_id: SANDBOX_HOST_CHOICE,
        ...(request.sandbox.provider ? { sandbox_provider: request.sandbox.provider } : {}),
        ...(repository
          ? {
              repository: repository.branch
                ? { url: repository.url, branch: repository.branch }
                : { url: repository.url },
            }
          : {}),
      };
    }
    const hostId = request.hostId ?? "";
    if (draft?.folder === "current" && request.workspace !== null) {
      return { host_id: hostId, workspace: request.workspace };
    }
    const kept = createdFolder.current;
    if (kept?.hostId === hostId && kept.name === name)
      return { host_id: hostId, workspace: kept.path };
    try {
      // A retry after a taken folder name must not reach a host the user has since left.
      const path = await createProjectFolder(name, (folder) =>
        isCurrent()
          ? createDirectory.mutateAsync({ hostId, path: folder })
          : Promise.reject(new Error("The project submission was replaced.")),
      );
      if (!isCurrent()) return null;
      createdFolder.current = { hostId, name, path };
      return { host_id: hostId, workspace: path };
    } catch (failure) {
      if (isCurrent()) {
        setPhase(null);
        setError({ message: friendlyDirectoryError(failure, OTHER_FOLDER_HINT), retryable: true });
      }
      return null;
    }
  };

  return {
    draft: shownDraft,
    phase,
    busy: phase !== null,
    error: setupWaits ? { message: FACTORY_OFF_MESSAGE, retryable: false } : error,
    /** The project already exists, so its name and folder can't change. */
    saved: savedProject !== null,
    modeReset,
    setModeReset,
    enter,
    leave,
    rename: (name: string) => update({ name }),
    setFolder: (folder: HomeProjectDraft["folder"]) => update({ folder }),
    submit,
  };
}
