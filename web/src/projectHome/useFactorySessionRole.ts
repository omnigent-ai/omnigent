import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useCallback, useSyncExternalStore } from "react";
import { factoryKeys, listIdentities } from "@/lib/factoryApi";
import { factoryRoleAccessRefused, watchFactoryRoleAccess } from "./factoryRoleAccess";
import { apiRoleId } from "./factoryTicketLabels";
import { readFactorySettings, useFactoryFeature } from "./useFactoryProject";

export function useFactorySessionRole({
  sessionId,
  projectId,
  labels,
}: {
  sessionId: string | null | undefined;
  projectId: string | null | undefined;
  labels?: Record<string, string> | null;
}) {
  const client = useQueryClient();
  const featureOn = useFactoryFeature();
  const identityId = labels?.["omnigent.project_identity_id"];
  const enabled = featureOn && !!projectId && !!sessionId && !!identityId;
  const subscribeAccess = useCallback(
    (changed: () => void) => {
      watchFactoryRoleAccess(client);
      return client.getQueryCache().subscribe(changed);
    },
    [client],
  );
  const settingsRefused = useSyncExternalStore(
    subscribeAccess,
    () => enabled && factoryRoleAccessRefused(client, factoryKeys.settings(projectId)),
    () => false,
  );
  const identitiesRefused = useSyncExternalStore(
    subscribeAccess,
    () => enabled && factoryRoleAccessRefused(client, factoryKeys.identities(projectId)),
    () => false,
  );
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId ?? ""),
    queryFn: () => readFactorySettings(projectId!),
    enabled,
    staleTime: 30_000,
    retry: false,
    notifyOnChangeProps: ["data", "error", "fetchStatus", "failureCount"],
  });
  const projectEnabled = enabled && !settingsRefused && settings.data?.enabled === true;
  const identities = useQuery({
    queryKey: factoryKeys.identities(projectId ?? ""),
    queryFn: ({ signal }) => listIdentities(projectId!, { signal }),
    enabled: projectEnabled,
    staleTime: 30_000,
    retry: false,
    notifyOnChangeProps: ["data", "error", "fetchStatus", "failureCount"],
  });
  if (!projectEnabled || !identityId || identitiesRefused) return null;
  return identities.data?.data.find((identity) => identity.id === apiRoleId(identityId)) ?? null;
}
