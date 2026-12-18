import { useQuery } from "@tanstack/react-query";
import { useCallback, useSyncExternalStore } from "react";
import { factoryKeys, listIdentities } from "@/lib/factoryApi";
import { factoryRoleAccessRefused, subscribeFactoryRoleAccess } from "@/lib/factoryRoleAccess";
import { isFactoryRoleSession } from "@/lib/sessionCapabilities";
import { apiRoleId } from "./factoryTicketLabels";
import { readFactorySettings, useFactoryFeature } from "./useFactoryProject";

/** Hide project reassignment on known role rows while Factory is available. */
export function useFactorySessionProjectFixed() {
  const featureOn = useFactoryFeature();
  return useCallback(
    (session: Parameters<typeof isFactoryRoleSession>[0]) =>
      featureOn && isFactoryRoleSession(session),
    [featureOn],
  );
}

export function useFactorySessionTeam({
  sessionId,
  projectId,
  labels,
  cacheOnly = false,
}: {
  sessionId: string | null | undefined;
  projectId: string | null | undefined;
  labels?: Record<string, string> | null;
  cacheOnly?: boolean;
}) {
  const featureOn = useFactoryFeature();
  const identityId = labels?.["omnigent.project_identity_id"];
  const enabled = featureOn && !!projectId && !!sessionId && !!identityId;
  const subscribeAccess = useCallback(
    (changed: () => void) => {
      return enabled ? subscribeFactoryRoleAccess(projectId!, changed) : () => undefined;
    },
    [enabled, projectId],
  );
  const settingsRefused = useSyncExternalStore(
    subscribeAccess,
    () => enabled && factoryRoleAccessRefused(projectId!, "settings"),
    () => false,
  );
  const identitiesRefused = useSyncExternalStore(
    subscribeAccess,
    () => enabled && factoryRoleAccessRefused(projectId!, "identities"),
    () => false,
  );
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId ?? ""),
    queryFn: () => readFactorySettings(projectId!),
    enabled: enabled && !cacheOnly,
    staleTime: 30_000,
    retry: false,
    notifyOnChangeProps: ["data", "error", "fetchStatus", "failureCount"],
  });
  const projectEnabled = enabled && !settingsRefused && settings.data?.enabled === true;
  const identities = useQuery({
    queryKey: factoryKeys.identities(projectId ?? ""),
    queryFn: ({ signal }) => listIdentities(projectId!, { signal }),
    enabled: projectEnabled && !cacheOnly,
    staleTime: 30_000,
    retry: false,
    notifyOnChangeProps: ["data", "error", "fetchStatus", "failureCount"],
  });
  if (!projectEnabled || !identityId || identitiesRefused) return null;
  const role = identities.data?.data.find((identity) => identity.id === apiRoleId(identityId));
  return role && settings.data && identities.data
    ? { role, settings: settings.data, identities: identities.data.data }
    : null;
}

export function useFactorySessionRole(session: Parameters<typeof useFactorySessionTeam>[0]) {
  return useFactorySessionTeam(session)?.role ?? null;
}
