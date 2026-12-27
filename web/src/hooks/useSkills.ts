import { skipToken, useQuery } from "@tanstack/react-query";
import { authenticatedFetch } from "@/lib/identity";
import { ApiError } from "@/lib/sessionsApi";
import type { Session, SkillsCatalog, SkillSummary, SkillsStatus } from "@/lib/types";

export type SkillsTarget =
  | {
      sessionId: string;
      hostId?: never;
      harness?: never;
      path?: never;
      agentId?: never;
      /** Cache dependencies for the scope derived by the server. */
      scope?: Pick<Session, "hostId" | "harness" | "workspace" | "agentId" | "subAgentName">;
    }
  | {
      sessionId?: never;
      hostId: string;
      harness: string;
      path: string;
      agentId?: string;
      scope?: never;
    };

/** Both composers receive catalogs directly from host-backed requests. */
export async function fetchSkills(
  target: SkillsTarget,
  signal: AbortSignal,
): Promise<SkillsCatalog> {
  const params =
    target.sessionId !== undefined
      ? new URLSearchParams({ session_id: target.sessionId })
      : new URLSearchParams({ host_id: target.hostId, harness: target.harness, path: target.path });
  if (target.agentId !== undefined) params.set("agent_id", target.agentId);
  const response = await authenticatedFetch(`/v1/skills?${params}`, { signal });
  if (!response.ok) {
    throw new ApiError(`${response.status} ${response.statusText}`, response.status, null);
  }
  const body = (await response.json()) as { skills?: SkillSummary[]; warnings?: unknown };
  if (!Array.isArray(body.skills)) throw new Error("Invalid host skills response");
  // Older servers omit warnings; their catalogs were always presented as complete.
  // Deduplicated so each warning is a unique row (and React key) in the menu.
  const warnings = Array.isArray(body.warnings)
    ? Array.from(
        new Set(body.warnings.filter((warning): warning is string => typeof warning === "string")),
      )
    : [];
  return { skills: body.skills, warnings };
}

// Stable empties: callers memoize on these, so a fresh array per render would defeat them.
const NO_SKILLS: SkillSummary[] = [];
const NO_WARNINGS: string[] = [];
const SESSION_SKILLS_REFRESH_MS = 5 * 60_000;
const SKILLS_RETRY_MS = 60_000;

/** Shared cache key, so other host-scoped readers reuse the composer's catalogs. */
export function skillsQueryKey(target: SkillsTarget | null) {
  return ["skills", target?.sessionId, target] as const;
}

interface SkillsOptions {
  /** Null until the composer has a complete discovery target. */
  target: SkillsTarget | null;
  enabled?: boolean;
  starting?: boolean;
}

/** Discover composer skills, with optional session authorization and agent scope. */
export function useSkills({ target, enabled = true, starting = false }: SkillsOptions) {
  const available = enabled && target !== null;
  const query = useQuery({
    queryKey: skillsQueryKey(target),
    queryFn: available ? ({ signal }) => fetchSkills(target, signal) : skipToken,
    enabled: available,
    staleTime: 30_000,
    refetchInterval: (skillsQuery) => {
      if (!available) return false;
      if (skillsQuery.state.status === "error") return SKILLS_RETRY_MS;
      if (target.sessionId === undefined) return false;
      // Incomplete discoveries keep retrying promptly; complete catalogs change infrequently.
      return skillsQuery.state.data?.warnings.length ? SKILLS_RETRY_MS : SESSION_SKILLS_REFRESH_MS;
    },
    retry: false,
  });
  const skillsStatus: SkillsStatus = !available
    ? starting
      ? "loading"
      : "unavailable"
    : query.isPending || (query.isFetching && !query.data)
      ? "loading"
      : query.isError
        ? "error"
        : "ready";
  return {
    skills: available ? (query.data?.skills ?? NO_SKILLS) : NO_SKILLS,
    skillsWarnings: available ? (query.data?.warnings ?? NO_WARNINGS) : NO_WARNINGS,
    skillsStatus,
    refetch: query.refetch,
  };
}
