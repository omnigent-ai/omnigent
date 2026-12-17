import { type Query, queryOptions, useQueries, useQuery } from "@tanstack/react-query";
import { useCallback, useMemo, useSyncExternalStore } from "react";
import type { Conversation } from "@/hooks/useConversations";
import { factoryKeys, listIdentities, type ProjectIdentity } from "@/lib/factoryApi";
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

function roleSettings(projectId: string) {
  return queryOptions({
    queryKey: factoryKeys.settings(projectId),
    queryFn: () => readFactorySettings(projectId),
    staleTime: 30_000,
    retry: false,
  });
}

function roleIdentities(projectId: string) {
  return queryOptions({
    queryKey: factoryKeys.identities(projectId),
    queryFn: ({ signal }) => listIdentities(projectId, { signal }),
    staleTime: 30_000,
    retry: false,
  });
}

export function teamMembers(roles: ProjectIdentity[]) {
  return [
    ...roles.filter((role) => role.is_lead),
    ...roles.filter((role) => !role.is_lead && !role.retired),
  ];
}

/** A refusal on any surface overrides older cached membership. */
export function useRefusedTeams(projectIds: string[]) {
  const subscribe = useCallback(
    (changed: () => void) => {
      const stops = projectIds.map((id) => subscribeFactoryRoleAccess(id, changed));
      return () => stops.forEach((stop) => stop());
    },
    [projectIds],
  );
  const snapshot = useMemo(() => {
    let previous = new Set<string>();
    return () => {
      const refused = projectIds.filter(
        (id) =>
          factoryRoleAccessRefused(id, "settings") || factoryRoleAccessRefused(id, "identities"),
      );
      if (refused.length !== previous.size || refused.some((id) => !previous.has(id))) {
        previous = new Set(refused);
      }
      return previous;
    };
  }, [projectIds]);
  return useSyncExternalStore(subscribe, snapshot);
}

/** Keep the avatar's existing reads active after its row leaves the list. Cold
 * projects still load only when a labelled row actually renders. */
export function useSidebarTeamSessions(rows: Conversation[]) {
  const enabled = useFactoryFeature();
  const projects = useMemo(() => {
    const ids = new Set<string>();
    if (enabled) {
      for (const row of rows) {
        if (row.project_id && isFactoryRoleSession(row)) ids.add(row.project_id);
      }
    }
    return [...ids];
  }, [enabled, rows]);
  const refused = useRefusedTeams(projects);
  const settings = useQueries({
    queries: projects.map((id) => ({
      ...roleSettings(id),
      refetchOnMount: false,
      enabled: (query: Pick<Query, "state">) => query.state.data !== undefined,
    })),
    combine: (results) => results.map((result) => result.data?.enabled === true),
  });
  const rosters = useQueries({
    queries: projects.map((id, index) => ({
      ...roleIdentities(id),
      refetchOnMount: false,
      enabled: (query: Pick<Query, "state">) => settings[index] && query.state.data !== undefined,
    })),
    combine: (results) => results.map((result) => result.data?.data),
  });
  return useMemo(() => {
    const sessions = new Map<string, string>();
    projects.forEach((id, index) => {
      if (!settings[index] || refused.has(id)) return;
      for (const role of teamMembers(rosters[index] ?? [])) {
        if (role.active_session_id) sessions.set(role.active_session_id, id);
      }
    });
    if (!sessions.size) return rows;
    const hidden = new Set<string>();
    const children = new Map<string, string[]>();
    for (const row of rows) {
      if (row.project_id && sessions.get(row.id) === row.project_id) hidden.add(row.id);
      for (const parent of [row.parent_session_id, row.family?.representative_id]) {
        if (!parent || parent === row.id) continue;
        const siblings = children.get(parent) ?? [];
        siblings.push(row.id);
        children.set(parent, siblings);
      }
    }
    // Set iteration visits newly added descendants too, regardless of page order.
    for (const parent of hidden) {
      for (const child of children.get(parent) ?? []) hidden.add(child);
    }
    return rows.filter((row) => !hidden.has(row.id));
  }, [rows, projects, refused, rosters, settings]);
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
    ...roleSettings(projectId ?? ""),
    enabled: enabled && !cacheOnly,
    notifyOnChangeProps: ["data", "error", "fetchStatus", "failureCount"],
  });
  const projectEnabled = enabled && !settingsRefused && settings.data?.enabled === true;
  const identities = useQuery({
    ...roleIdentities(projectId ?? ""),
    enabled: projectEnabled && !cacheOnly,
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
