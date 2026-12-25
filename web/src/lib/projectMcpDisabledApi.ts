import { authenticatedFetch } from "@/lib/identity";
import { apiErrorFromResponse } from "@/lib/sessionsApi";

/** Harness families whose launches can apply a project's MCP disables. */
export type ProjectMcpHarness = "claude" | "codex";

/** An MCP server a project disables, named as its harness configures it. */
export interface ProjectMcpServerKey {
  harness: ProjectMcpHarness;
  server: string;
  /** Claude plugin bundling the server, e.g. `"figma"`. */
  plugin?: string | null;
}

/** Wire shape of `GET`/`PUT /v1/projects/{id}/mcp-disabled`. */
export interface ProjectMcpDisabled {
  project_id: string;
  /** Families whose launches apply the disables now. */
  active_harnesses: ProjectMcpHarness[];
  disabled: ProjectMcpServerKey[];
}

export const projectMcpDisabledKey = (projectId: string) =>
  ["projects", "mcp-disabled", projectId] as const;

/**
 * Read a project's MCP disables, or `null` while no harness family applies them
 * (the server hides the route then).
 */
export async function getProjectMcpDisabled(
  projectId: string,
  signal?: AbortSignal,
): Promise<ProjectMcpDisabled | null> {
  const response = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(projectId)}/mcp-disabled`,
    { signal },
  );
  if (response.status === 404) return null;
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (await response.json()) as ProjectMcpDisabled;
}

/** Disable one server for the project's sessions, or remove that disable. */
export async function setProjectMcpDisabled(
  projectId: string,
  key: ProjectMcpServerKey,
  disabled: boolean,
): Promise<ProjectMcpDisabled> {
  const response = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(projectId)}/mcp-disabled`,
    {
      method: "PUT",
      retryRateLimited: true,
      // A newer change to the same server supersedes this one's rate-limited retry.
      replaces: `project:${projectId}:mcp-disabled:${key.harness}:${key.plugin ?? ""}:${key.server}`,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        harness: key.harness,
        server: key.server,
        ...(key.plugin ? { plugin: key.plugin } : {}),
        disabled,
      }),
    },
  );
  if (!response.ok) throw await apiErrorFromResponse(response);
  return (await response.json()) as ProjectMcpDisabled;
}
