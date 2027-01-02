import { QueryClient, skipToken, useQuery } from "@tanstack/react-query";
import {
  createContext,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent,
  type ReactNode,
} from "react";
import { useProjects } from "@/hooks/useConversations";
import { sessionQueryOptions } from "@/hooks/useSession";
import {
  factoryKeys,
  getFactorySettings,
  getTicket,
  getTicketByNumber,
  type FactorySettings,
} from "@/lib/factoryApi";
import { factoryTicketPath } from "@/lib/factoryTicketReferences";
import { Link, useLocation, useNavigate } from "@/lib/routing";
import { ApiError } from "@/lib/sessionsApi";
import { ticketAssignee } from "@/projectHome/factoryTicketLabels";
import { readFactorySettings, useFactoryFeature } from "@/projectHome/useFactoryProject";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";

const SUMMARY_QUERY_OPTIONS = {
  staleTime: Infinity,
  gcTime: Infinity,
  retry: false,
  networkMode: "always",
  refetchOnMount: false,
  refetchOnWindowFocus: false,
  refetchOnReconnect: false,
} as const;

// Main and side chats share navigation even though their summary caches are separate.
let latestActivation: symbol | null = null;

const FactoryTicketLinksContext = createContext<{
  projectId: string;
  summaries: QueryClient;
} | null>(null);

export function FactoryTicketLinksProvider({
  sessionId,
  children,
}: {
  sessionId: string | null;
  children: ReactNode;
}) {
  const featureOn = useFactoryFeature();
  // Chat and sidebar already own these reads. Observe their results without adding I/O.
  const session = useQuery({ ...sessionQueryOptions(sessionId), enabled: false });
  const projects = useProjects({ enabled: false });
  const projectId = featureOn ? session.data?.projectId : null;
  const settings = useQuery<FactorySettings>({
    queryKey: factoryKeys.settings(projectId ?? ""),
    queryFn: projectId ? () => readFactorySettings(projectId) : skipToken,
    enabled: false,
  });
  const project = projects.data?.find((entry) => entry.id === projectId);
  const enabled = project?.factory_enabled ?? settings.data?.enabled;
  // Keep summaries across message unmounts and chat switches; their keys include the project.
  const [summaries] = useState(() => new QueryClient());
  useEffect(() => {
    summaries.mount();
    return () => summaries.unmount();
  }, [summaries]);
  const value = useMemo(
    () => (projectId && enabled === true ? { projectId, summaries } : null),
    [projectId, enabled, summaries],
  );
  return (
    <FactoryTicketLinksContext.Provider value={value}>
      {children}
    </FactoryTicketLinksContext.Provider>
  );
}

export function useFactoryTicketLinks() {
  return useContext(FactoryTicketLinksContext);
}

type TicketSummary =
  { kind: "found"; title: string; stage: string; assignee: string } | { kind: "missing" | "error" };

async function loadSummary(
  projectId: string,
  reference: string,
  summaries: QueryClient,
): Promise<TicketSummary> {
  let found;
  try {
    found = await getTicketByNumber(projectId, reference);
  } catch (error) {
    return { kind: error instanceof ApiError && error.status === 404 ? "missing" : "error" };
  }
  try {
    const [ticket, settings] = await Promise.all([
      getTicket(projectId, found.id),
      // Failed settings reads stay uncached so reopening a summary can recover.
      summaries.ensureQueryData({
        ...SUMMARY_QUERY_OPTIONS,
        queryKey: factoryKeys.settings(projectId),
        queryFn: () => getFactorySettings(projectId),
      }),
    ]);
    return {
      kind: "found",
      title: ticket.title,
      stage:
        settings.stages.stages.find((stage) => stage.id === ticket.stage_id)?.name ??
        "Unknown stage",
      assignee: ticketAssignee(ticket.labels)?.value ?? "Unassigned",
    };
  } catch {
    return { kind: "error" };
  }
}

export function FactoryTicketLink({ reference }: { reference: string }) {
  const scope = useFactoryTicketLinks();
  const navigate = useNavigate();
  const location = useLocation();
  const currentLocation = useRef(location);
  currentLocation.current = location;
  const pendingIntent = useRef<symbol | null>(null);
  useEffect(
    () => () => {
      pendingIntent.current = null;
    },
    [scope, reference],
  );
  const [requested, setRequested] = useState(false);
  const queryKey = ["ticket-summary", scope?.projectId, reference];
  const load = scope ? () => loadSummary(scope.projectId, reference, scope.summaries) : undefined;
  const summary = useQuery(
    {
      ...SUMMARY_QUERY_OPTIONS,
      queryKey,
      queryFn: load ?? skipToken,
      enabled: scope !== null && requested,
    },
    scope?.summaries,
  );
  if (!scope || !load) return reference;
  const path = factoryTicketPath(scope.projectId, reference);
  const missing = summary.data?.kind === "missing";
  const lookup = () =>
    scope.summaries.fetchQuery({ ...SUMMARY_QUERY_OPTIONS, queryKey, queryFn: load });
  const activate = (event: MouseEvent<HTMLAnchorElement>) => {
    if (event.button === 2) return;
    const primary =
      event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
    if (pendingIntent.current !== null) {
      event.preventDefault();
      if (primary) latestActivation = pendingIntent.current;
      return;
    }
    const intent = Symbol();
    latestActivation = intent;
    if (missing) {
      event.preventDefault();
      return;
    }
    if (summary.data !== undefined) return;
    event.preventDefault();
    setRequested(true);
    // A new-tab activation can warm the summary without owning a later navigation.
    if (!primary) {
      void lookup();
      return;
    }
    pendingIntent.current = intent;
    const activatedAt = location;
    void lookup()
      .then((result) => {
        if (pendingIntent.current !== intent) return;
        pendingIntent.current = null;
        if (
          result.kind !== "missing" &&
          currentLocation.current === activatedAt &&
          latestActivation === intent
        )
          void navigate(path);
      })
      .catch(() => {
        if (pendingIntent.current === intent) pendingIntent.current = null;
      });
  };
  const text = missing
    ? `No ticket ${reference} in this project`
    : summary.data?.kind === "found"
      ? `${summary.data.title} · ${summary.data.stage} · ${summary.data.assignee}`
      : summary.data?.kind === "error"
        ? "Could not load ticket summary"
        : "Loading ticket summary…";
  return (
    <TooltipProvider delayDuration={0}>
      <Tooltip
        onOpenChange={(open) => {
          if (!open) return;
          if (summary.data?.kind === "error" || summary.data?.kind === "missing")
            void summary.refetch({ cancelRefetch: false });
          setRequested(true);
        }}
      >
        <TooltipTrigger asChild>
          <Link
            to={path}
            className="font-medium underline decoration-border underline-offset-2 hover:decoration-foreground"
            aria-disabled={missing ? true : undefined}
            onClick={activate}
            onAuxClick={activate}
          >
            {reference}
          </Link>
        </TooltipTrigger>
        <TooltipContent>{text}</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}
