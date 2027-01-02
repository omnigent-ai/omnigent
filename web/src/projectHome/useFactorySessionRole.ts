import {
  type Query,
  type QueryClient,
  replaceEqualDeep,
  queryOptions,
  useQueries,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import {
  useCallback,
  useContext,
  useEffect,
  useId,
  useMemo,
  useRef,
  useSyncExternalStore,
} from "react";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { SidebarDataContext } from "@/hooks/useSidebarData";
import { sessionUpdatesSocket } from "@/lib/sessionUpdatesSocket";
import { type Conversation, useProjects } from "@/hooks/useConversations";
import { rowSessionState } from "@/hooks/useSessionState";
import { joinTitle } from "@/lib/documentTitle";
import { getProject, projectByIdKey } from "@/lib/projectsApi";
import { findCachedListRow } from "@/lib/sessionListCache";
import type { Session } from "@/lib/types";
import { projectHomePath } from "./projectHomeNavigation";
import {
  factoryKeys,
  LEAD_IDENTITY_ID,
  type ProjectIdentity,
  type IdentityPage,
} from "@/lib/factoryApi";
import { factoryIdentitiesOptions } from "@/lib/factoryIdentityQueries";
import { useFactoryRolePins } from "@/lib/factoryRolePinPreferences";
import { factoryRoleAccessRefused, subscribeFactoryRoleAccess } from "@/lib/factoryRoleAccess";
import { isFactoryRoleSession } from "@/lib/sessionCapabilities";
import { isOwnedByViewer } from "@/shell/sidebarNav";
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

type RoleActionSession = Pick<Conversation, "id" | "project_id" | "labels">;

/**
 * Whether to hide global Pin and Archive for *session* because it is a Factory role's
 * current session. Once its project's *roster* names another active session for the
 * role, this older one keeps both actions for cleanup.
 */
export function isFactoryRoleCurrentSession(
  session: RoleActionSession | null | undefined,
  roster: IdentityPage | undefined,
  factoryOn: boolean,
): boolean {
  const identityId = session?.labels?.["omnigent.project_identity_id"]?.trim();
  if (!factoryOn || !session || !identityId) return false;
  const activeSessionId = roster?.data.find(
    (role) => role.id === apiRoleId(identityId),
  )?.active_session_id;
  return !activeSessionId || activeSessionId === session.id;
}

/** `isFactoryRoleCurrentSession` from the cached roster only; it never fetches. */
export function isCachedFactoryRoleCurrentSession(
  queryClient: QueryClient,
  session: RoleActionSession,
  factoryOn: boolean,
): boolean {
  const roster = queryClient.getQueryData<IdentityPage>(
    factoryKeys.identities(session.project_id ?? ""),
  );
  return isFactoryRoleCurrentSession(session, roster, factoryOn);
}

/** `isFactoryRoleCurrentSession` for one session, kept current as its cached roster changes. */
export function useFactoryRoleSessionActionsHidden(
  session: RoleActionSession | null | undefined,
): boolean {
  const factoryOn = useFactoryFeature();
  const roleSession = factoryOn && isFactoryRoleSession(session);
  const selectHidden = useCallback(
    (roster: IdentityPage) => isFactoryRoleCurrentSession(session, roster, factoryOn),
    [session, factoryOn],
  );
  const { data: hiddenByRoster } = useQuery({
    ...roleIdentities(roleSession ? (session?.project_id ?? "") : ""),
    enabled: false,
    select: selectHidden,
  });
  return hiddenByRoster ?? isFactoryRoleCurrentSession(session, undefined, factoryOn);
}

/** Whether *session* is its Factory project's Lead, by its role label, while Factory is on. */
export function useIsFactoryLeadSession(
  session: Parameters<typeof isFactoryRoleSession>[0],
): boolean {
  const featureOn = useFactoryFeature();
  const identityId = session?.labels?.["omnigent.project_identity_id"]?.trim();
  return featureOn && !!identityId && apiRoleId(identityId) === LEAD_IDENTITY_ID;
}

/** Use the existing project catalog; rendering session actions starts no request. */
export function useFactorySessionProjectSharePath(
  session:
    | { id?: string; project_id?: string | null; parent_session_id?: string | null }
    | null
    | undefined,
): string | null {
  const queryClient = useQueryClient();
  const { data: projects } = useProjects({ enabled: false });
  let governing = session;
  const visited = new Set<string>();
  while (governing?.parent_session_id) {
    const parentId = governing.parent_session_id;
    if (visited.has(parentId)) return null;
    visited.add(parentId);
    const loaded = queryClient.getQueryData<Session>(["session", parentId]);
    governing = loaded
      ? { id: loaded.id, project_id: loaded.projectId, parent_session_id: loaded.parentSessionId }
      : (findCachedListRow(queryClient, parentId) ??
        queryClient.getQueryData<Conversation>(["conversation-backfill", parentId]));
    if (!governing) return null;
  }
  const projectId = governing?.project_id;
  if (!projectId) return null;
  const project = projects?.find((candidate) => candidate.id === projectId);
  if (project?.sessions_follow_project_acl !== true) return null;
  return `${projectHomePath(project.name, projectId)}&share=open`;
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
    ...factoryIdentitiesOptions(projectId),
    staleTime: 30_000,
    retry: false,
  });
}

function identitySessionAwaiting(session: ProjectIdentity["active_session"]) {
  return (
    session?.state === "waiting for approval" || (session?.pending_elicitations_count ?? 0) > 0
  );
}

/** Roles needing a response or with a failed session stay visible even when unpinned. */
function needsAttention(row: Conversation) {
  const kind = rowSessionState(row)?.kind;
  return kind === "awaiting" || kind === "error";
}

const factorySessionSummary = Symbol("factory session summary");

export function isFactorySessionSummary(session: Conversation) {
  return factorySessionSummary in session;
}

function identitySessionRow(
  session: NonNullable<ProjectIdentity["active_session"]>,
  projectId: string,
  ownerId: string | null,
): Conversation & { [factorySessionSummary]: true } {
  return {
    ...session,
    status:
      session.state === "running" || session.state === "waiting for approval"
        ? "running"
        : // The roster's "failed" also covers a disconnected session; only "error" is a failure.
          session.state === "error"
          ? "failed"
          : "idle",
    pending_elicitations_count:
      session.state === "waiting for approval" && !session.blocked_on
        ? Math.max(1, session.pending_elicitations_count)
        : session.pending_elicitations_count,
    object: "conversation",
    [factorySessionSummary]: true,
    created_at: session.updated_at,
    project_id: projectId,
    owner: ownerId,
    permission_level: 1,
    labels: {},
  };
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

const sidebarObserver = {
  refetchOnMount: false,
  refetchOnWindowFocus: false,
  refetchOnReconnect: false,
  retryOnMount: false,
};

function useSidebarRosterSessionUpdates(
  rosters: { projectId: string; roles: ProjectIdentity[] }[],
) {
  const client = useQueryClient();
  const registerSummarySessions = useContext(SidebarDataContext)?.registerSummarySessions;
  const watchKey = useId();
  const rostersRef = useRef(rosters);
  rostersRef.current = rosters;
  const previousWatchedIds = useRef<string[]>([]);
  const watchedIds = replaceEqualDeep(
    previousWatchedIds.current,
    [
      ...new Set(
        rosters.flatMap(({ roles }) =>
          roles
            .slice(0, 100)
            .flatMap((role) =>
              !role.retired && role.active_session ? [role.active_session.id] : [],
            ),
        ),
      ),
    ].sort(),
  );
  previousWatchedIds.current = watchedIds;
  useEffect(() => {
    if (!watchedIds.length) return;
    registerSummarySessions?.(watchKey, watchedIds);
    return () => registerSummarySessions?.(watchKey, null);
  }, [registerSummarySessions, watchKey, watchedIds]);
  useEffect(() => {
    if (!watchedIds.length) return;
    const watched = new Set(watchedIds);
    return sessionUpdatesSocket.subscribe((frame) => {
      if (frame.type !== "snapshot" && frame.type !== "changed" && frame.type !== "removed") return;
      const items = new Map(
        frame.type === "removed"
          ? []
          : frame.items.filter((item) => watched.has(item.id)).map((item) => [item.id, item]),
      );
      const removed = new Set(frame.type === "removed" ? frame.ids : []);
      if (!items.size && ![...removed].some((id) => watched.has(id))) return;
      for (const { projectId, roles } of rostersRef.current) {
        if (
          !roles.some(
            (role) =>
              role.active_session &&
              (items.has(role.active_session.id) || removed.has(role.active_session.id)),
          )
        )
          continue;
        const queryKey = factoryKeys.identities(projectId);
        const previous = client.getQueryData<IdentityPage>(queryKey);
        if (!previous) continue;
        const updatedAt = client.getQueryState(queryKey)?.dataUpdatedAt;
        const next = replaceEqualDeep(previous, {
          ...previous,
          data: previous.data.map((role) => {
            const summary = role.active_session;
            if (!summary || !watched.has(summary.id)) return role;
            if (removed.has(summary.id)) return { ...role, active_session: null };
            const item = items.get(summary.id);
            if (!item) return role;
            const row = { ...identitySessionRow(summary, projectId, null), ...item };
            const kind = rowSessionState(row)?.kind;
            return {
              ...role,
              active_session: {
                ...summary,
                ...Object.fromEntries(
                  ["host_id", "harness", "sandbox_status", "is_sandbox"]
                    .filter(
                      (key) =>
                        Object.hasOwn(item, key) && (key !== "harness" || item.harness !== "auto"),
                    )
                    .map((key) => [key, Reflect.get(item, key)]),
                ),
                id: row.id,
                title: row.title ?? null,
                state:
                  kind === "awaiting"
                    ? "waiting for approval"
                    : kind === "error"
                      ? "error"
                      : (row.status ?? "idle"),
                pending_elicitations_count: row.pending_elicitations_count ?? 0,
                blocked_on: row.blocked_on ?? null,
                updated_at: row.updated_at,
              },
            };
          }),
        });
        if (next !== previous) client.setQueryData(queryKey, next, { updatedAt });
      }
    });
  }, [client, watchedIds]);
}

function sidebarTeamProjects(rows: Conversation[], folderProjectId: string | null) {
  const loaded = new Map(rows.map((row) => [row.id, row]));
  const labelled = new Set<string>();
  const missingHeads = new Set<string>();
  const roleCreated = new Set<string>();
  for (const row of rows) {
    if (!row.project_id) continue;
    if (isFactoryRoleSession(row)) labelled.add(row.project_id);
    if (row.family?.role_created) roleCreated.add(row.project_id);
    if (
      (row.parent_session_id && !loaded.has(row.parent_session_id)) ||
      (row.family?.representative_id && !loaded.has(row.family.representative_id))
    ) {
      missingHeads.add(row.project_id);
    }
  }
  return {
    projects: [
      ...new Set([
        ...labelled,
        ...missingHeads,
        ...roleCreated,
        ...(folderProjectId ? [folderProjectId] : []),
      ]),
    ],
    labelled,
    missingHeads,
    roleCreated,
    loaded,
  };
}

/** List pinned and attention roles once per session, with the Lead pinned by default.
 * Cached rosters also supply rows outside the loaded session pages. */
export function useSidebarTeamSessions(
  rows: Conversation[],
  viewerId: string | null = null,
  folderProjectId: string | null = null,
) {
  const flattenedRows = useRef(new WeakMap<Conversation, Conversation>());
  const info = useServerInfo();
  const available = useFactoryFeature();
  const enabled = available && isFeatureEnabled(info, "factory");
  const { projects, labelled, missingHeads, roleCreated, loaded } = useMemo(
    () => sidebarTeamProjects(enabled ? rows : [], enabled ? folderProjectId : null),
    [enabled, rows, folderProjectId],
  );
  const refused = useRefusedTeams(projects);
  const settings = useQueries({
    queries: projects.map((id) => ({
      ...roleSettings(id),
      ...sidebarObserver,
      // Read settings for a role-created family; otherwise only keep the avatar's existing read.
      enabled: (query: Pick<Query, "state">) =>
        roleCreated.has(id) || (labelled.has(id) && query.state.data !== undefined),
    })),
    combine: (results) => results.map((result) => result.data?.enabled),
  });
  const rosters = useQueries({
    queries: projects.map((id, index) => ({
      ...roleIdentities(id),
      ...sidebarObserver,
      enabled: (query: Pick<Query, "state">) =>
        !refused.has(id) &&
        settings[index] !== false &&
        (labelled.has(id) || settings[index] === true) &&
        (missingHeads.has(id) || query.state.data !== undefined),
    })),
    combine: (results) => results.map((result) => result.data?.data),
  });
  const { isPinned } = useFactoryRolePins(
    projects.filter(
      (id, index) =>
        settings[index] !== false &&
        !refused.has(id) &&
        (settings[index] === true || labelled.has(id) || rosters[index] !== undefined),
    ),
    viewerId,
    enabled,
  );
  useSidebarRosterSessionUpdates(
    projects.flatMap((projectId, index) =>
      settings[index] !== false && !refused.has(projectId) && rosters[index]
        ? [{ projectId, roles: rosters[index] }]
        : [],
    ),
  );
  return useMemo(() => {
    const hidden = new Set<string>();
    const visible = new Set<string>();
    const summaries = new Map<string, Conversation>();
    projects.forEach((id, index) => {
      if (settings[index] === false || refused.has(id)) return;
      // A worker left heading its role's family, as when a restart didn't seat the new role.
      for (const row of settings[index] === true ? rows : []) {
        const head = row.family?.role_created ? row.family.representative_id : null;
        if (head && row.project_id === id) hidden.add(head);
      }
      for (const role of rosters[index] ?? []) {
        const sessionId = role.active_session_id;
        if (!sessionId) continue;
        const row = loaded.get(sessionId);
        if (row && row.project_id !== id) continue;
        hidden.add(sessionId);
        if (
          !role.retired &&
          (isPinned(id, role) ||
            (row
              ? needsAttention(row)
              : identitySessionAwaiting(role.active_session) ||
                role.active_session?.state === "error"))
        ) {
          visible.add(sessionId);
          if (!row && role.active_session?.id === sessionId) {
            const peer = rows.find(
              (session) => session.project_id === id && isOwnedByViewer(session, viewerId),
            );
            const ownerId = peer?.owner ?? (id === folderProjectId ? viewerId : null);
            if (peer || ownerId !== null)
              summaries.set(sessionId, {
                ...identitySessionRow(role.active_session, id, ownerId),
                permission_level: peer?.permission_level ?? null,
                labels: { "omnigent.project_identity_id": role.id },
              });
          }
        }
      }
    });
    if (!hidden.size) return rows;
    const children = new Map<string, string[]>();
    for (const row of rows) {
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
    return [
      ...rows.flatMap((row) => {
        // Role rows stand alone even when their sessions share a family.
        if (visible.has(row.id)) {
          if (!row.family && !row.parent_session_id) return [row];
          let flattened = flattenedRows.current.get(row);
          if (!flattened) {
            flattened = { ...row, family: undefined, parent_session_id: null };
            flattenedRows.current.set(row, flattened);
          }
          return [flattened];
        }
        return hidden.has(row.id) ? [] : [row];
      }),
      ...summaries.values(),
    ];
  }, [rows, viewerId, projects, loaded, refused, rosters, settings, isPinned, folderProjectId]);
}

/** Shared folders read one roster only while expanded, without fetching sessions. */
export function useSidebarSharedTeamSessions(
  projectId: string | null,
  expanded: boolean,
  ownerId: string | null,
  loadedSessions?: Conversation[],
  viewerId: string | null = null,
) {
  const featureOn = useFactoryFeature();
  const projects = useMemo(() => (projectId ? [projectId] : []), [projectId]);
  const refused = useRefusedTeams(projects);
  const canReadPins = featureOn && !!projectId && !refused.has(projectId);
  const canRead = canReadPins && expanded;
  const { isPinned } = useFactoryRolePins(projects, viewerId, canReadPins);
  const roster = useQuery({
    ...roleIdentities(projectId ?? ""),
    ...sidebarObserver,
    enabled: canRead,
  });
  useSidebarRosterSessionUpdates(
    canRead && !roster.isError && projectId ? [{ projectId, roles: roster.data?.data ?? [] }] : [],
  );
  const sessions = useMemo<Conversation[]>(() => {
    if (!featureOn || !projectId || roster.isError || refused.has(projectId)) return [];
    const loaded = new Map(
      loadedSessions?.filter((row) => !isFactorySessionSummary(row)).map((row) => [row.id, row]),
    );
    const byId = new Map<string, Conversation>();
    for (const role of roster.data?.data ?? []) {
      const sessionId = role.active_session_id;
      if (!sessionId) continue;
      const session =
        loaded.get(sessionId) ??
        (role.active_session?.id === sessionId &&
          identitySessionRow(role.active_session, projectId, ownerId ?? ""));
      if (role.retired || !session || (!isPinned(projectId, role) && !needsAttention(session)))
        continue;
      byId.set(session.id, {
        ...session,
        labels: { ...session.labels, "omnigent.project_identity_id": role.id },
        family: undefined,
        parent_session_id: null,
      });
    }
    return [...byId.values()];
  }, [
    featureOn,
    projectId,
    ownerId,
    loadedSessions,
    roster.data,
    roster.isError,
    refused,
    isPinned,
  ]);
  return {
    sessions,
    isLoading: roster.isLoading,
    isError: canRead && roster.isError,
    isFetching: roster.isFetching,
    refetch: roster.refetch,
  };
}

export function useFactorySessionTeam({
  sessionId,
  projectId,
  labels,
  cacheOnly = false,
  sidebar = false,
}: {
  sessionId: string | null | undefined;
  projectId: string | null | undefined;
  labels?: Record<string, string> | null;
  cacheOnly?: boolean;
  sidebar?: boolean;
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
    ...(sidebar ? sidebarObserver : {}),
    enabled: enabled && !cacheOnly && !(sidebar && settingsRefused),
    notifyOnChangeProps: ["data", "error", "fetchStatus", "failureCount"],
  });
  const projectEnabled = enabled && !settingsRefused && settings.data?.enabled === true;
  const identities = useQuery({
    ...roleIdentities(projectId ?? ""),
    ...(sidebar ? sidebarObserver : {}),
    enabled: projectEnabled && !cacheOnly && !(sidebar && identitiesRefused),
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

/**
 * A top-level role session's tab title: its project's name for the Lead, and
 * "<Role> · <Project>" for other roles. Reads only what the page has already
 * loaded, and is null until the role and project are known.
 */
export function useFactoryRoleTabTitle(
  session: Pick<Session, "id" | "parentSessionId" | "projectId" | "labels"> | null | undefined,
): string | null {
  const topLevelRole = session?.parentSessionId == null && isFactoryRoleSession(session);
  const role = useFactorySessionRole({
    sessionId: topLevelRole ? session?.id : null,
    projectId: session?.projectId,
    labels: session?.labels,
    cacheOnly: true,
  });
  const projectId = role ? session?.projectId : null;
  const { data: projects } = useProjects({ enabled: false });
  const { data: sharedProject } = useQuery({
    queryKey: projectByIdKey(projectId),
    queryFn: () => getProject(projectId!),
    enabled: false,
  });
  const projectName =
    projects?.find((project) => project.id === projectId)?.name ??
    (projectId != null && sharedProject?.id === projectId ? sharedProject.name : null);
  if (!role || !projectName) return null;
  return role.is_lead ? projectName : joinTitle(role.name, projectName);
}
