import { useQuery } from "@tanstack/react-query";
import { factoryKeys, listIdentities } from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";
import { apiRoleId } from "./factoryTicketLabels";
import { readFactorySettings, useFactoryFeature } from "./useFactoryProject";

function accessRefused(error: unknown): boolean {
  return error instanceof ApiError && [401, 403, 404].includes(error.status);
}

export function useFactorySessionRole({
  sessionId,
  projectId,
  labels,
}: {
  sessionId: string | null | undefined;
  projectId: string | null | undefined;
  labels?: Record<string, string> | null;
}) {
  const featureOn = useFactoryFeature();
  const identityId = labels?.["omnigent.project_identity_id"];
  const enabled = featureOn && !!projectId && !!sessionId && !!identityId;
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId ?? ""),
    queryFn: () => readFactorySettings(projectId!),
    enabled,
    staleTime: 30_000,
    retry: false,
  });
  const projectEnabled =
    enabled && !accessRefused(settings.error) && settings.data?.enabled === true;
  const identities = useQuery({
    queryKey: factoryKeys.identities(projectId ?? ""),
    queryFn: ({ signal }) => listIdentities(projectId!, { signal }),
    enabled: projectEnabled,
    staleTime: 30_000,
    retry: false,
  });
  if (!projectEnabled || !identityId || accessRefused(identities.error)) return null;
  return identities.data?.data.find((identity) => identity.id === apiRoleId(identityId)) ?? null;
}
