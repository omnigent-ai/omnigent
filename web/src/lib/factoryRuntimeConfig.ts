import { SANDBOX_HOST_CHOICE } from "./hostPreferences";
import type { ProjectConfig } from "./projectsApi";

export interface FactoryRuntimeConfigIssue {
  code: "host" | "workspace_missing" | "workspace_relative";
  field: "host" | "workspace";
  message: string;
}

const FACTORY_RUNTIME_API_GUIDANCE = new Map([
  [
    "Factory projects need a host and a working directory on it",
    "Choose a host and an absolute working directory for this Factory project.",
  ],
  [
    "Choose a working directory on the selected host",
    "Choose a working directory on the selected host.",
  ],
  ["workspace required when host_id is set", "Choose a working directory on the selected host."],
  [
    "workspace must be an absolute path starting with /",
    "Choose an absolute working directory on the selected host.",
  ],
]);

/** Safe guidance for the server's known Factory runtime validation errors. */
export function factoryRuntimeConfigErrorMessage(error: unknown): string | null {
  if (!(error instanceof Error)) return null;
  return FACTORY_RUNTIME_API_GUIDANCE.get(error.message) ?? null;
}

/** Whether an edit changes the fields that choose the project's runtime target. */
export function factoryRuntimeConfigChanged(before: ProjectConfig, after: ProjectConfig): boolean {
  return (
    before.host_type !== after.host_type ||
    before.host_id !== after.host_id ||
    before.sandbox_provider !== after.sandbox_provider ||
    before.workspace !== after.workspace
  );
}

function usesManagedRuntime(config: ProjectConfig): boolean {
  return config.host_type === "managed" || config.host_id === SANDBOX_HOST_CHOICE;
}

/** The first runtime field a connected-host Factory project still needs. */
export function factoryRuntimeConfigIssue(config: ProjectConfig): FactoryRuntimeConfigIssue | null {
  if (usesManagedRuntime(config)) return null;
  if (!config.host_id?.trim()) {
    return {
      code: "host",
      field: "host",
      message: "Choose a host for this Factory project.",
    };
  }
  const workspace = config.workspace?.trim() ?? "";
  if (!workspace) {
    return {
      code: "workspace_missing",
      field: "workspace",
      message: "Choose a working directory on the selected host.",
    };
  }
  if (!workspace.startsWith("/") && !/^[A-Za-z]:[\\/]/.test(workspace)) {
    return {
      code: "workspace_relative",
      field: "workspace",
      message: "Choose an absolute working directory, such as /home/you/project.",
    };
  }
  return null;
}
