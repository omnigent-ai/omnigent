import { queryOptions, useQuery } from "@tanstack/react-query";
import { useProjects, useProjectNameResolution } from "@/hooks/useConversations";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  canEditBoard,
  factoryKeys,
  getFactorySettings,
  listSharedFactoryProjects,
  type FactorySettings,
  type FactoryStage,
} from "@/lib/factoryApi";
import { useSearchParams } from "@/lib/routing";
import { PROJECT_ID_PARAM } from "./projectHomeNavigation";
import { isLastingRefusal } from "@/lib/queryRetry";
import { ApiError } from "@/lib/sessionsApi";
import { dropDraftsOnRefusal, factoryDraftSender } from "./factoryTicketDrafts";

/** Probe shared projects only when the server can serve an enabled Factory owner. */
export function useFactoryFeature(): boolean {
  const info = useServerInfo();
  if (info === "loading") return false;
  return info.factory_available === true;
}

/** The prefix of every shared-project lookup by name. */
export const FACTORY_SHARED_PROJECT_KEY = ["factory-shared-project"] as const;

export class AmbiguousFactoryProjectError extends Error {
  constructor() {
    super(
      "More than one shared project has this name. Ask an owner to rename one, then try again.",
    );
  }
}

/** The shared project a name-only lookup resolved to: its last result, unless the name is ambiguous. */
export function resolvedSharedProjectId(lookup: {
  data?: string | null;
  error: unknown;
}): string | null {
  return lookup.error instanceof AmbiguousFactoryProjectError ? null : (lookup.data ?? null);
}

/** Finds the one shared project with this name, walking every page; a second match is ambiguous. */
export async function findSharedProject(
  projectName: string,
  after: string | null = null,
  cursors = new Set<string>(),
  matchedId: string | null = null,
): Promise<string | null> {
  const page = await listSharedFactoryProjects(after);
  let projectId = matchedId;
  for (const project of page.data) {
    if (project.name !== projectName) continue;
    if (projectId !== null && projectId !== project.id) throw new AmbiguousFactoryProjectError();
    projectId = project.id;
  }
  if (page.next_cursor === null) return projectId;
  if (cursors.has(page.next_cursor)) throw new Error("Shared project paging did not advance");
  cursors.add(page.next_cursor);
  return findSharedProject(projectName, page.next_cursor, cursors, projectId);
}

/**
 * The shared-project lookup by name. Every observer of it uses these options, so a refetch
 * that one of them drives never retries and always runs the real lookup.
 */
export function sharedProjectLookupOptions(projectName: string) {
  return queryOptions({
    queryKey: [...FACTORY_SHARED_PROJECT_KEY, projectName],
    queryFn: () => findSharedProject(projectName),
    retry: false,
    staleTime: 30_000,
  });
}

/**
 * A project's Factory settings, as every view of them reads them, so a refusal (403 or 404)
 * drops the unsent ticket text of whoever made the read, even after a switch of person.
 */
export async function readFactorySettings(projectId: string) {
  const reader = factoryDraftSender();
  try {
    return await getFactorySettings(projectId);
  } catch (error) {
    dropDraftsOnRefusal(error, reader, projectId);
    throw error;
  }
}

/** Whether the caller has the creator's controls: the owner always, else the server's answer. */
export function creatorControlsFor(
  settings: FactorySettings | null | undefined,
  owner: boolean,
): boolean {
  return owner || settings?.creator_controls === true;
}

/** Resolve the name-based project route, then let the server decide its Factory opt-in. */
export function useFactoryProject(projectName: string): {
  projectId: string | null;
  canEdit: boolean;
  /** Beta availability from the existing Factory settings read. */
  betaAvailable?: boolean;
  /** Whether the server reports `home_space_id` on owner Factory settings. */
  homeSpaceSupported?: boolean;
  /** Initial stage from the same gated settings read as projectId. */
  initialStage?: FactoryStage;
  /** The caller's level on the project, as its Factory settings report it, once read. */
  permissionLevel: number | null;
  /** Review stage from the existing settings observer, withheld when access is refused. */
  reviewStage?: string | null;
  /** Mandate from the same settings observer, withheld when access is refused. */
  mandate?: string;
  canCreateSession: boolean;
  owner: boolean;
  creatorControls: boolean;
  pending: boolean;
  error: Error | null;
  retry: () => void;
} {
  const [searchParams] = useSearchParams();
  const requestedId = searchParams.get(PROJECT_ID_PARAM);
  const featureOn = useFactoryFeature();
  const serverInfo = useServerInfo();
  const ownerFeatureOn = isFeatureEnabled(serverInfo, "factory");
  const projects = useProjects({ enabled: featureOn });
  const namedProject = useProjectNameResolution(projectName, projects.data);
  const ownProject = featureOn
    ? requestedId
      ? projects.data?.find((project) => project.id === requestedId)
      : namedProject
    : undefined;
  const ownId = ownerFeatureOn ? (ownProject?.id ?? null) : null;
  const lookShared =
    featureOn && !requestedId && projects.data !== undefined && ownProject === undefined;
  const shared = useQuery({ ...sharedProjectLookupOptions(projectName), enabled: lookShared });
  const sharedAmbiguous = shared.error instanceof AmbiguousFactoryProjectError;
  const sharedLookupFailed =
    lookShared &&
    shared.isError &&
    (shared.data === undefined || shared.data === null || sharedAmbiguous);
  const candidateId =
    featureOn && ownProject?.factory_enabled !== false
      ? (requestedId ?? ownId ?? (lookShared ? resolvedSharedProjectId(shared) : null))
      : null;
  const settings = useQuery({
    queryKey: factoryKeys.settings(candidateId ?? ""),
    queryFn: () => readFactorySettings(candidateId!),
    enabled: candidateId !== null && !projects.isPending,
    retry: false,
    staleTime: 30_000,
  });
  const unavailable = settings.error instanceof ApiError && settings.error.status === 404;
  const unownedRequestedProject =
    requestedId !== null && projects.data !== undefined && ownProject === undefined;
  const denied = isLastingRefusal(settings.error);
  return {
    owner: ownProject !== undefined,
    creatorControls: creatorControlsFor(settings.data, ownProject !== undefined),
    betaAvailable: featureOn && !denied && settings.data?.beta_available === true,
    homeSpaceSupported:
      featureOn && !denied && settings.data !== undefined && "home_space_id" in settings.data,
    initialStage: featureOn && !denied ? settings.data?.stages.stages[0] : undefined,
    projectId: featureOn && settings.data !== undefined && !denied ? candidateId : null,
    // Session filing resolves personal project names, independently of ticket permissions.
    canCreateSession:
      serverInfo !== "loading" &&
      ((!featureOn && !requestedId) ||
        ownProject !== undefined ||
        (lookShared &&
          projects.isSuccess &&
          shared.isSuccess &&
          !shared.isFetching &&
          shared.data === null)),
    canEdit:
      featureOn &&
      !denied &&
      settings.data !== undefined &&
      canEditBoard(settings.data.permission_level),
    permissionLevel:
      featureOn && !denied && settings.data !== undefined ? settings.data.permission_level : null,
    reviewStage: featureOn && !denied ? settings.data?.review_stage : undefined,
    mandate: featureOn && !denied ? settings.data?.mandate : undefined,
    pending:
      serverInfo === "loading" ||
      (featureOn &&
        (projects.isPending ||
          (lookShared && shared.isPending) ||
          (candidateId !== null && settings.isPending))),
    error:
      requestedId && !featureOn && serverInfo !== "loading"
        ? new Error("This shared project is unavailable.")
        : featureOn
          ? ((projects.data === undefined ? projects.error : null) ??
            (sharedLookupFailed ? shared.error : null) ??
            ((!unavailable || unownedRequestedProject) && (settings.data === undefined || denied)
              ? settings.error
              : null))
          : null,
    retry: () => {
      if (projects.data === undefined && projects.isError) void projects.refetch();
      else if (sharedLookupFailed) void shared.refetch();
      else void settings.refetch();
    },
  };
}
