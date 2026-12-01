import { useProjects, type ProjectSummary } from "@/hooks/useConversations";
import { usePathnameIfRouted } from "@/lib/routing";
import { projectRefFromHomePath } from "@/projectHome/projectHomeNavigation";

/** The project a `/projects/:ref` route opened. */
export interface RoutedProject {
  id: string | null;
  name: string;
}

export type ProjectRefMatch =
  | { kind: "found"; project: ProjectSummary; byName: boolean }
  | { kind: "ambiguous"; matches: ProjectSummary[] }
  | { kind: "missing" };

/** A project's ID in the server's bare 32-hex form, whatever dashes or case it was written with. */
function bareId(ref: string): string {
  return ref.replaceAll("-", "").toLowerCase();
}

/**
 * Resolve a `/projects/` path segment: a project's ID first, else its name.
 * Two projects may share a name, so a name can match several, or none.
 */
export function resolveProjectRef(
  projects: readonly ProjectSummary[],
  ref: string,
): ProjectRefMatch {
  const id = bareId(ref);
  const byId = projects.find((project) => project.id !== null && project.id === id);
  if (byId) return { kind: "found", project: byId, byName: false };
  const named = projects.filter((project) => project.name === ref);
  if (named.length === 1) return { kind: "found", project: named[0], byName: true };
  return named.length > 1 ? { kind: "ambiguous", matches: named } : { kind: "missing" };
}

/** The path segment that names *project*: its ID, or a label-only project's name. */
export function projectRef(project: Pick<ProjectSummary, "id" | "name">): string {
  return project.id ?? project.name;
}

/** The project the current `/projects/:ref` route names, once the project list has it. */
export function useRoutedProject(): RoutedProject | null {
  const pathname = usePathnameIfRouted();
  const projects = useProjects();
  const ref = pathname === null ? null : projectRefFromHomePath(pathname);
  if (ref === null || !projects.data) return null;
  const match = resolveProjectRef(projects.data, ref);
  return match.kind === "found" ? { id: match.project.id, name: match.project.name } : null;
}

/** The ID of the project called *projectName*: the open project's, else the first of that name. */
export function useProjectIdForName(projectName: string): string | null {
  const routed = useRoutedProject();
  const projects = useProjects();
  if (routed && routed.name === projectName && routed.id) return routed.id;
  return projects.data?.find((project) => project.name === projectName)?.id ?? null;
}

/**
 * The path segment for links to the project called *projectName*: the open project's ID, else
 * the only project of that name. A name several projects share stays a name, so its page asks.
 */
export function useProjectRef(projectName: string): string {
  const routed = useRoutedProject();
  const projects = useProjects();
  if (routed && routed.name === projectName) return routed.id ?? projectName;
  const named = projects.data?.filter((project) => project.name === projectName) ?? [];
  return named.length === 1 && named[0].id ? named[0].id : projectName;
}
