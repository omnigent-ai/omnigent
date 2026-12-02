import { useQuery } from "@tanstack/react-query";
import { useProjectConfig, useProjects } from "@/hooks/useConversations";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { listProjects } from "@/lib/projectsApi";

/** Whether the server has Factory on for the caller; until it does, no Factory request is made. */
export function useFactoryFeature(): boolean {
  return isFeatureEnabled(useServerInfo(), "factory");
}

/**
 * The id of the Factory project a project home shows, or null while Factory is off for
 * the caller or the project. The opt-in is read as the server reports it: the owner's
 * `config.factory.enabled`, and for a project shared with the caller, its listing,
 * which the server gives only for a project that has Factory on.
 *
 * `shared` says whether the project is someone else's Factory project shared with
 * the caller, so its owner's actions don't apply. It's `null` until that's known,
 * and `false` while Factory is off for the caller.
 */
export function useFactoryProject(projectName: string): {
  projectId: string | null;
  pending: boolean;
  shared: boolean | null;
} {
  const featureOn = useFactoryFeature();
  const projects = useProjects({ enabled: featureOn });
  const ownId = featureOn
    ? (projects.data?.find((project) => project.name === projectName)?.id ?? null)
    : null;
  // Same query as the project header's, so the owner's opt-in costs no extra request.
  const ownConfig = useProjectConfig(ownId);
  const lookShared = featureOn && projects.isSuccess && ownId === null;
  const shared = useQuery({
    queryKey: ["factory-shared-projects"],
    queryFn: listProjects,
    enabled: lookShared,
    staleTime: 30_000,
  });
  if (!featureOn) return { projectId: null, pending: false, shared: false };
  if (ownId !== null) {
    return {
      projectId: ownConfig.data?.factory?.enabled === true ? ownId : null,
      pending: ownConfig.isPending,
      shared: false,
    };
  }
  const sharedProject = shared.data?.find(
    (project) => project.shared === true && project.name === projectName,
  );
  return {
    projectId: sharedProject?.id ?? null,
    pending: projects.isPending || (lookShared && shared.isPending),
    // Unknown until both listings load, so a failed one keeps the owner's actions hidden.
    shared: projects.isSuccess && shared.isSuccess ? sharedProject !== undefined : null,
  };
}
