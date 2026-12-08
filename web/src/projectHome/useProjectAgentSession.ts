import { useCallback, useEffect } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  factoryKeys,
  getFactorySettings,
  LEAD_IDENTITY_ID,
  listIdentities,
} from "@/lib/factoryApi";
import { getProject } from "@/lib/projectsApi";
import { projectQueryKey } from "@/lib/projectQueryKey";
import { ApiError, getSessionSlim } from "@/lib/sessionsApi";
import { useFactoryFeature } from "./useFactoryProject";
import { useTicketProject } from "./useProjectTickets";

/** Cache key of the full project record (the sidebar's project list is only a summary). */
export const projectRecordKey = projectQueryKey;

/** The full project record, including its main session and routing settings. */
export function useProjectRecord(projectId: string | null) {
  return useQuery({
    queryKey: projectRecordKey(projectId),
    queryFn: () => getProject(projectId!),
    enabled: projectId !== null,
    refetchInterval: 15_000,
  });
}

/** The saved binding, not the most recent project session. Navigation only reads it. */
export function useProjectAgentSession(projectId: string | null) {
  const project = useProjectRecord(projectId);
  const storedSessionId =
    project.data?.main_session_id !== undefined
      ? project.data.main_session_id
      : (project.data?.orchestrator_session_id ?? null);
  const state = project.data?.main_session_state ?? (storedSessionId ? "active" : "unavailable");
  return {
    ...project,
    storedSessionId,
    state,
    sessionId: state === "active" ? storedSessionId : null,
  };
}

/**
 * Factory's Lead, which Factory starts as its `orchestrator` identity: the project's
 * main-session pointer never names it. `on` is false when Factory doesn't run the project.
 */
function useFactoryLead(projectId: string | null, enabled: boolean) {
  const featureOn = useFactoryFeature() && enabled && projectId !== null;
  // Same query as useFactoryProject's, so the page shares one settings read.
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId ?? ""),
    queryFn: () => getFactorySettings(projectId!),
    enabled: featureOn,
    retry: false,
    retryOnMount: false,
    staleTime: 30_000,
  });
  const on = featureOn && settings.data?.enabled === true;
  const identities = useQuery({
    queryKey: factoryKeys.identities(projectId ?? ""),
    queryFn: () => listIdentities(projectId!),
    enabled: on,
  });
  const lead = identities.data?.data.find((identity) => identity.id === LEAD_IDENTITY_ID);
  return {
    on,
    pending: featureOn && (settings.isPending || (on && identities.isPending)),
    error: on ? identities.error : null,
    sessionId: lead?.active_session_id ?? null,
    refetch: identities.refetch,
  };
}

export function useProjectOrchestratorSession(projectName: string) {
  const { projectId, projects } = useTicketProject(projectName);
  const project = useProjectAgentSession(projectId);
  const mainReplaceable = ["absent", "missing", "archived"].includes(project.state);
  // Factory refuses a project-board Lead, so its own Lead stands in for a missing one.
  const factoryLead = useFactoryLead(projectId, mainReplaceable && !project.isError);
  const leadSessionId = factoryLead.on ? factoryLead.sessionId : project.sessionId;
  const session = useQuery({
    queryKey: ["session", leadSessionId],
    queryFn: () => getSessionSlim(leadSessionId!),
    enabled: leadSessionId !== null,
    retry: false,
    staleTime: 15_000,
  });
  const { refetch } = project;
  const { on: factoryOn, refetch: refetchFactoryLead } = factoryLead;
  // A refetch runs even while its query is disabled, so only Factory's projects read roles.
  const refresh = useCallback(
    () =>
      Promise.all([refetch(), factoryOn ? refetchFactoryLead() : null]).then(([record]) => record),
    [refetch, refetchFactoryLead, factoryOn],
  );
  const needsStateRefresh =
    session.data?.archived || (session.error instanceof ApiError && session.error.status === 404);
  useEffect(() => {
    if (needsStateRefresh) void refresh();
  }, [needsStateRefresh, session.dataUpdatedAt, session.errorUpdatedAt, refresh]);
  const factoryLeadEnded =
    factoryLead.on &&
    (session.data?.archived || (session.error instanceof ApiError && session.error.status === 404));
  const canReplace = mainReplaceable && !factoryLead.on;
  const wrongProject = session.data && session.data.projectId !== projectId;
  const unavailable =
    project.state === "unavailable" ||
    (!canReplace && !factoryLeadEnded && (wrongProject || session.data?.archived));
  return {
    projectId,
    sessionId:
      !unavailable && !factoryLeadEnded && !session.isError && session.data ? leadSessionId : null,
    expectedMainSessionId: project.storedSessionId,
    canReplace: projectId !== null && canReplace && !project.isError && !factoryLead.pending,
    /** Factory runs this project's Lead, which has no live session to open. */
    canStartFactoryLead: factoryLead.on && (leadSessionId === null || Boolean(factoryLeadEnded)),
    /** The open session is Factory's Lead rather than the project's main session. */
    factoryLead: factoryLead.on,
    isLoading:
      projects.isLoading ||
      (projectId === null && projects.isFetching) ||
      (projectId !== null && project.isPending) ||
      factoryLead.pending ||
      (leadSessionId !== null && session.isPending),
    error:
      projects.error ??
      project.error ??
      factoryLead.error ??
      (unavailable
        ? new Error("The Lead is unavailable.")
        : canReplace || factoryLeadEnded
          ? null
          : session.error),
    refresh,
  };
}
