import { useQuery } from "@tanstack/react-query";
import { useProjects } from "@/hooks/useConversations";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { factoryKeys, getFactorySettings, listSharedFactoryProjects } from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";

/** No Factory request is enabled before the server advertises the feature. */
export function useFactoryFeature(): boolean {
  return isFeatureEnabled(useServerInfo(), "factory");
}

async function findSharedProject(
  projectName: string,
  after: string | null = null,
): Promise<string | null> {
  const page = await listSharedFactoryProjects(after);
  const project = page.data.find((candidate) => candidate.name === projectName);
  if (project) return project.id;
  return page.next_cursor === null ? null : findSharedProject(projectName, page.next_cursor);
}

/** Resolve the name-based project route, then let the server decide its Factory opt-in. */
export function useFactoryProject(projectName: string): {
  projectId: string | null;
  pending: boolean;
  error: Error | null;
  retry: () => void;
} {
  const featureOn = useFactoryFeature();
  const projects = useProjects({ enabled: featureOn });
  const ownId = featureOn
    ? (projects.data?.find((project) => project.name === projectName)?.id ?? null)
    : null;
  const lookShared = featureOn && projects.isSuccess && ownId === null;
  const shared = useQuery({
    queryKey: ["factory-shared-project", projectName],
    queryFn: () => findSharedProject(projectName),
    enabled: lookShared,
    staleTime: 30_000,
  });
  const candidateId = ownId ?? (lookShared ? shared.data : null) ?? null;
  const settings = useQuery({
    queryKey: factoryKeys.settings(candidateId ?? ""),
    queryFn: () => getFactorySettings(candidateId!),
    enabled: featureOn && candidateId !== null,
    retry: false,
    staleTime: 30_000,
  });
  const unavailable = settings.error instanceof ApiError && settings.error.status === 404;
  return {
    projectId: featureOn && settings.isSuccess ? candidateId : null,
    pending:
      featureOn &&
      (projects.isPending ||
        (lookShared && shared.isPending) ||
        (candidateId !== null && settings.isPending)),
    error: featureOn
      ? (projects.error ??
        (lookShared ? shared.error : null) ??
        (unavailable ? null : settings.error))
      : null,
    retry: () => {
      if (projects.isError) void projects.refetch();
      else if (lookShared && shared.isError) void shared.refetch();
      else void settings.refetch();
    },
  };
}
