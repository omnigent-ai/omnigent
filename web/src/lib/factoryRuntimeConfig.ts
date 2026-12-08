import { SANDBOX_HOST_CHOICE } from "./hostPreferences";
import type { ProjectConfig } from "./projectsApi";

export interface FactoryRuntimeConfigIssue {
  field: "host" | "workspace";
  message: string;
}

/** Whether an edit changes the fields that choose the project's runtime target. */
export function factoryRuntimeConfigChanged(before: ProjectConfig, after: ProjectConfig): boolean {
  return (
    before.host_type !== after.host_type ||
    before.host_id !== after.host_id ||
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
    return { field: "host", message: "Choose a host for this Factory project." };
  }
  const workspace = config.workspace?.trim() ?? "";
  if (!workspace) {
    return {
      field: "workspace",
      message: "Choose a working directory on the selected host.",
    };
  }
  if (!workspace.startsWith("/") && !/^[A-Za-z]:[\\/]/.test(workspace)) {
    return {
      field: "workspace",
      message: "Choose an absolute working directory, such as /home/you/project.",
    };
  }
  return null;
}
