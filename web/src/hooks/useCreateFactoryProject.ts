// Creates a project, turns Factory on and starts its Lead, saving the caller's
// launch settings as the project's session defaults.

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { useCreateProject } from "@/hooks/useConversations";
import { useStableCallback } from "@/hooks/useStableCallback";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { factoryKeys, setFactoryEnabled } from "@/lib/factoryApi";
import {
  factoryRuntimeConfigIssue,
  type FactoryRuntimeConfigIssue,
} from "@/lib/factoryRuntimeConfig";
import {
  APPROVAL_SKIPPING_PERMISSION_MODES,
  canonicalNativeHarness,
} from "@/lib/nativeHarnessModes";
import type { NewFactoryTemplate, Project, ProjectConfig } from "@/lib/projectsApi";
import { identityPermissionModes } from "@/projectHome/FactoryIdentitySettings";
import { useStartFactoryLead } from "@/projectHome/useFactoryLead";

/** How the project's sessions, its Lead included, start by default. */
export interface FactoryProjectLaunchSettings {
  agentId?: string;
  /** The agent's concrete harness, such as "claude-native"; saved only with a permission mode. */
  harness?: string | null;
  model?: string;
  effort?: string;
  /** One of `identityPermissionModes(harness, roleModes)`. */
  permissionMode?: string;
}

/** Where the project runs and how it looks; launch settings go in {@link FactoryProjectLaunchSettings}. */
export type FactoryProjectPlacement = Omit<
  ProjectConfig,
  "agent_id" | "harness" | "model" | "effort" | "permission_mode"
>;

export interface CreateFactoryProjectInput {
  name: string;
  template?: NewFactoryTemplate;
  config?: FactoryProjectPlacement;
  launch?: FactoryProjectLaunchSettings;
  /** Server declarations used to validate harness-specific role modes. */
  roleModes?: Readonly<Record<string, string>>;
  /** Turn Factory on; false, or Factory unavailable, creates a plain project. Default true. */
  factory?: boolean;
}

export interface CreatedFactoryProject {
  project: Project;
  /** Whether Factory runs the project. */
  factory: boolean;
  /** Unset when the Lead couldn't start, such as with no host; Factory stays on. */
  leadSessionId?: string;
}

export type FactoryProjectStep = "creating-project" | "starting-lead";

export interface FactoryProjectSteps {
  /** Checked after each request; once false, the helper stops and resolves `null`. */
  isCurrent?: () => boolean;
  /** The project is saved; *factory* says whether Factory setup follows. */
  onCreated?: (project: Project, factory: boolean) => void;
  onProgress?: (step: FactoryProjectStep) => void;
}

/** Launch settings refused before any request. */
export class FactoryProjectSettingsError extends Error {}

/** A placement a Factory project can't run with, refused before any request. */
export class FactoryRuntimeConfigError extends Error {
  readonly issue: FactoryRuntimeConfigIssue;

  constructor(issue: FactoryRuntimeConfigIssue) {
    super(issue.message);
    this.issue = issue;
  }
}

/** The project was created, but Factory couldn't be turned on; retry with `enableFactory`. */
export class FactorySetupError extends Error {
  readonly project: Project;

  constructor(project: Project, cause: unknown) {
    super("The project was created, but Factory setup could not be confirmed.", { cause });
    this.project = project;
  }
}

/**
 * *config* with *launch* saved as the project's session defaults. A permission mode
 * is saved with its harness, since roles inherit the project's mode only with it.
 *
 * @throws FactoryProjectSettingsError for a mode that skips approval, or one the
 *   harness doesn't offer Factory roles.
 */
export function factoryProjectConfig(
  config: FactoryProjectPlacement,
  launch: FactoryProjectLaunchSettings = {},
  roleModes: Readonly<Record<string, string>> = {},
): ProjectConfig {
  const saved: ProjectConfig = { ...config };
  const agentId = launch.agentId?.trim();
  if (agentId) saved.agent_id = agentId;
  const model = launch.model?.trim();
  if (model) saved.model = model;
  const effort = launch.effort?.trim();
  if (effort) saved.effort = effort;
  const mode = launch.permissionMode;
  if (!mode) return saved;
  if (APPROVAL_SKIPPING_PERMISSION_MODES.has(mode)) {
    throw new FactoryProjectSettingsError(
      "Factory projects keep approvals on. Choose a permission mode that asks before risky actions.",
    );
  }
  // Smart Routing's sentinel offers no modes, so it's never saved as the harness.
  const harness = launch.harness ? canonicalNativeHarness(launch.harness) : null;
  if (
    !harness ||
    !identityPermissionModes(harness, roleModes).some(({ value }) => value === mode)
  ) {
    throw new FactoryProjectSettingsError(
      "Factory roles can’t use this permission mode with this agent. Choose another mode.",
    );
  }
  saved.harness = harness;
  saved.permission_mode = mode;
  return saved;
}

const always = () => true;

/**
 * Creates a project and, unless Factory is off, turns Factory on and starts its Lead.
 * A create resolves `null`, and starts no further step, once a later create replaces
 * it or the hook unmounts.
 */
export function useCreateFactoryProject() {
  const queryClient = useQueryClient();
  const createProject = useCreateProject();
  const startLead = useStartFactoryLead();
  const serverInfo = useServerInfo();
  const [factoryPending, setFactoryPending] = useState(false);
  // Projects whose Factory setup is running.
  const factorySetups = useRef(new Set<string>());
  const mounted = useRef(true);
  const createGeneration = useRef(0);
  // React Query drops a replaced or unmounted `mutate` call's callbacks; this settles its promise.
  const dropPendingCreate = useRef<(() => void) | null>(null);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      dropPendingCreate.current?.();
    };
  }, []);
  // Read when each step runs, so a flag turned off mid-create stops at the next step.
  const factoryAvailable = useStableCallback(() => isFeatureEnabled(serverInfo, "factory"));
  const runtimeValidation = useStableCallback(
    () => serverInfo !== "loading" && serverInfo.factory_project_runtime_validation === true,
  );
  const projectModesSupported = useStableCallback(
    () => serverInfo !== "loading" && serverInfo.factory_project_permission_modes === true,
  );

  /**
   * Turns Factory on for *project* and starts its Lead; `null` while setup for
   * *project* already runs, or once the caller is no longer current.
   */
  const enableFactory = useStableCallback(
    async (
      project: Project,
      { isCurrent: callerCurrent = always, onProgress }: FactoryProjectSteps = {},
      alreadyEnabled = false,
    ): Promise<CreatedFactoryProject | null> => {
      if (factorySetups.current.has(project.id)) return null;
      const isCurrent = () => mounted.current && callerCurrent();
      factorySetups.current.add(project.id);
      setFactoryPending(true);
      try {
        const confirmed = alreadyEnabled ? null : await setFactoryEnabled(project.id, true);
        if (confirmed && !confirmed.enabled) throw new Error("Factory is still off.");
        if (!isCurrent()) return null;
        let leadSessionId: string | undefined;
        if (factoryAvailable()) {
          onProgress?.("starting-lead");
          leadSessionId = await startLead.mutateAsync(project.id).catch(() => undefined);
        }
        if (!isCurrent()) return null;
        if (confirmed) queryClient.setQueryData(factoryKeys.optIn(project.id), confirmed);
        void queryClient.invalidateQueries({ queryKey: ["projects"] });
        return { project, factory: factoryAvailable(), leadSessionId };
      } catch (error) {
        if (!isCurrent()) return null;
        throw new FactorySetupError(project, error);
      } finally {
        factorySetups.current.delete(project.id);
        setFactoryPending(factorySetups.current.size > 0);
      }
    },
  );

  const create = useStableCallback(
    async (
      input: CreateFactoryProjectInput,
      steps: FactoryProjectSteps = {},
    ): Promise<CreatedFactoryProject | null> => {
      const factory = (input.factory ?? true) && factoryAvailable();
      if (
        input.template &&
        (!factory || !isFeatureEnabled(serverInfo, "factory_config_templates"))
      ) {
        throw new FactoryProjectSettingsError(
          "Template import is unavailable. No project was created.",
        );
      }
      const config = factoryProjectConfig(input.config ?? {}, input.launch, input.roleModes);
      if (config.permission_mode && !(factory && projectModesSupported())) {
        throw new FactoryProjectSettingsError(
          "This server can’t save a permission mode for this project. Choose no mode.",
        );
      }
      const issue = factory ? factoryRuntimeConfigIssue(config) : null;
      if (issue) throw new FactoryRuntimeConfigError(issue);
      dropPendingCreate.current?.();
      const generation = ++createGeneration.current;
      const callerCurrent = steps.isCurrent ?? always;
      const isCurrent = () =>
        mounted.current && generation === createGeneration.current && callerCurrent();
      let drop = () => {};
      const outcome = new Promise<CreatedFactoryProject | null>((resolve, reject) => {
        drop = () => resolve(null);
        steps.onProgress?.("creating-project");
        createProject.mutate(
          {
            name: input.name,
            ...(input.template ? { template: input.template } : {}),
            config: Object.keys(config).length > 0 ? config : undefined,
            ...(factory && runtimeValidation() ? { factoryEnabled: true } : {}),
          },
          {
            onSuccess: (project) => {
              if (!isCurrent()) return resolve(null);
              const setUp = factory && factoryAvailable();
              steps.onCreated?.(project, setUp);
              if (!setUp) return resolve({ project, factory: false });
              // Starts the opt-in request before returning, as the save settles.
              enableFactory(project, { ...steps, isCurrent }, !!input.template).then(
                resolve,
                reject,
              );
            },
            onError: (error) => (isCurrent() ? reject(error) : resolve(null)),
          },
        );
      });
      dropPendingCreate.current = drop;
      try {
        return await outcome;
      } finally {
        if (dropPendingCreate.current === drop) dropPendingCreate.current = null;
      }
    },
  );

  return {
    create,
    /** Retries Factory setup for a project `create` saved; see {@link FactorySetupError}. */
    enableFactory,
    createPending: createProject.isPending,
    createError: createProject.isError ? createProject.error : null,
    /** A Factory opt-in or Lead start is running. */
    factoryPending,
    /** Read synchronously, before a re-render shows `factoryPending`. */
    factoryInFlight: () => factorySetups.current.size > 0,
  };
}
