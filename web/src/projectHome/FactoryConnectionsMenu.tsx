import { lazy, Suspense, useId, useRef, useState } from "react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { PlugIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverAnchor, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Spinner } from "@/components/ui/spinner";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { FactorySlackLinksSettings } from "./FactorySlackLinksSettings";
import {
  ConnectionRow,
  ConnectionListState,
  connectionStateLabel,
  connectionCount,
  ConnectionList,
  CONNECTIONS_READ_ONLY,
} from "./ConnectionRow";
import { ReplySettingsSection } from "./ReplySettingsFields";
import {
  useWatcherWrites,
  WatcherActionErrors,
  WatcherActions,
  WatcherDetails,
} from "./WatcherActions";
import { useFactoryFeature } from "./useFactoryProject";
import {
  factoryIntakePreset,
  SESSION_LINK_ID_PLACEHOLDER,
  triggerServiceName,
} from "@/components/scheduled/triggerTemplates";
import { useAutomationsEnabled } from "@/hooks/useConversations";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { Link, useRebasePath, useSearchParams, useReplaceSearchParams } from "@/lib/routing";
import { getShareableSessionLink } from "@/lib/shareLink";
import { CONNECTION_ID_PARAM, CONNECTIONS_PAGE_PARAM } from "./projectHomeNavigation";
import {
  CONNECTION_RULE_PROVIDERS,
  factoryKeys,
  getProjectConnections,
  listConnectionRules,
  saveConnectionRuleReplySettings,
  type ConnectionRuleProvider,
  type ProjectConnections,
} from "@/lib/factoryApi";
import { APP_QUERY_DEFAULTS, isRetryableRequestError } from "@/lib/queryRetry";
import { ApiError } from "@/lib/sessionsApi";
import { humanizeKey } from "@/lib/toolValue";

const CreateScheduledTaskDialog = lazy(() =>
  import("@/components/scheduled/CreateScheduledTaskDialog").then((module) => ({
    default: module.CreateScheduledTaskDialog,
  })),
);

type ConnectionPage = "slack" | ConnectionRuleProvider;

const CONNECTIONS_UNAVAILABLE = "Connection details aren’t available from this server yet.";

interface ConnectionsProps {
  projectId: string;
  projectName: string;
  initialStage?: { id: string; name: string };
  owner: boolean;
  creatorControls: boolean;
  slackAvailable?: boolean;
  compact?: boolean;
  panel?: {
    open: boolean;
    onOpenChange: (open: boolean) => void;
    onCloseAutoFocus: (event: Event) => void;
  };
}

/** The header button and phone menu share the same availability gates. */
export function useFactoryConnectionsAvailable(owner: boolean, slackAvailable = false) {
  const info = useServerInfo();
  const automations = useAutomationsEnabled();
  const sharedFactoryOn = useFactoryFeature();
  const factoryOn = owner ? isFeatureEnabled(info, "factory") : sharedFactoryOn;
  const sourcesAvailable =
    automations &&
    info !== "loading" &&
    info.scheduled_task_projects === true &&
    info.scheduled_task_session_modes === true &&
    isFeatureEnabled(info, "session_orchestration");
  return {
    factoryOn,
    sourcesAvailable,
    available: factoryOn && (!owner || sourcesAvailable || slackAvailable),
  };
}

/** Queries live inside the open panel, so a closed control never starts polling. */
export function FactoryConnectionsMenu(props: ConnectionsProps) {
  const { factoryOn, sourcesAvailable, available } = useFactoryConnectionsAvailable(
    props.owner,
    props.slackAvailable,
  );
  const rebasePath = useRebasePath();
  const titleId = useId();
  const triggerRef = useRef<HTMLButtonElement>(null);
  const [localOpen, setLocalOpen] = useState(false);
  const open = props.panel?.open ?? localOpen;
  const setOpen = props.panel?.onOpenChange ?? setLocalOpen;
  const [search] = useSearchParams();
  const replaceSearch = useReplaceSearchParams();
  const [localPage, setLocalPage] = useState<ConnectionPage | null>(null);
  const linkedPage = CONNECTION_PAGES.find(
    (candidate) => candidate === search.get(CONNECTIONS_PAGE_PARAM),
  );
  const page = linkedPage ?? localPage;
  const selectedId = linkedPage ? (search.get(CONNECTION_ID_PARAM) ?? undefined) : undefined;
  const setPage = (next: ConnectionPage | null) => {
    setLocalPage(next);
    if (search.has(CONNECTIONS_PAGE_PARAM) || search.has(CONNECTION_ID_PARAM)) {
      const cleared = new URLSearchParams(search);
      cleared.delete(CONNECTIONS_PAGE_PARAM);
      cleared.delete(CONNECTION_ID_PARAM);
      replaceSearch(cleared);
    }
  };
  const pageAvailable = (candidate: ConnectionPage) =>
    factoryOn && (candidate === "slack" ? props.slackAvailable : !props.owner || sourcesAvailable);
  const pageReadOnly = !props.creatorControls;
  const openPage = (nextPage: ConnectionPage) => {
    setOpen(false);
    setPage(nextPage);
  };
  const [source, setSource] = useState<ConnectionRuleProvider | null>(null);
  const preset =
    source &&
    props.initialStage &&
    factoryIntakePreset(
      source,
      { id: props.projectId, name: props.projectName },
      props.initialStage,
    );
  const connections = useQuery({
    queryKey: factoryKeys.connections(props.projectId),
    queryFn: () => getProjectConnections(props.projectId),
    enabled: factoryOn && open,
    retry: false,
    staleTime: 30_000,
    refetchOnWindowFocus: false,
    refetchInterval: false,
  });
  if (!available) return null;
  return (
    <>
      <Popover open={open} onOpenChange={setOpen}>
        {props.panel ? (
          <PopoverAnchor asChild>
            <span aria-hidden className="absolute right-0 bottom-0" />
          </PopoverAnchor>
        ) : (
          <PopoverTrigger asChild>
            <Button
              ref={triggerRef}
              size={props.compact ? "icon-sm" : "sm"}
              variant="outline"
              aria-label="Connections"
              title={props.compact ? undefined : "Connections"}
              className={props.compact ? undefined : "px-1.5 @3xl/project-header:px-2.5"}
            >
              <PlugIcon className="size-4" />
              {!props.compact && (
                <span className="hidden @3xl/project-header:inline">Connections</span>
              )}
              {connections.data && connections.data.configured_count > 0 && (
                <span aria-hidden className="rounded bg-muted px-1.5 text-xs">
                  {
                    connectionCount(
                      connections.data.configured_count,
                      connections.data.configured_count_more,
                    ).label
                  }
                </span>
              )}
            </Button>
          </PopoverTrigger>
        )}
        <PopoverContent
          onCloseAutoFocus={props.panel?.onCloseAutoFocus}
          align="end"
          aria-labelledby={titleId}
          className="max-h-[75vh] w-[min(26rem,calc(100vw-2rem))] overflow-y-auto p-4"
        >
          <h2 id={titleId} className="font-medium">
            Connections
          </h2>
          {open && (
            <ConnectionsList
              connections={connections.data}
              pending={connections.isPending}
              error={connections.isError}
              retry={() => void connections.refetch()}
              readOnly={pageReadOnly}
              pageAvailable={pageAvailable}
              onOpenPage={openPage}
            />
          )}
        </PopoverContent>
      </Popover>
      {page !== null && pageAvailable(page) && (
        <Dialog
          open
          onOpenChange={(nextOpen) => {
            if (!nextOpen) setPage(null);
          }}
        >
          <DialogContent
            className="max-h-[85vh] overflow-y-auto sm:max-w-xl"
            aria-describedby={undefined}
            onCloseAutoFocus={(event) => {
              event.preventDefault();
              if (props.panel) props.panel.onCloseAutoFocus(event);
              else triggerRef.current?.focus();
            }}
          >
            <DialogHeader>
              <DialogTitle>{`Connections · ${triggerServiceName(page)}`}</DialogTitle>
            </DialogHeader>
            {pageReadOnly && (
              <p className="text-sm text-muted-foreground">{CONNECTIONS_READ_ONLY}</p>
            )}
            {page === "slack" ? (
              <FactorySlackLinksSettings
                projectId={props.projectId}
                owner={props.owner}
                canManage={props.creatorControls}
                selectedId={selectedId}
              />
            ) : (
              <>
                <RuleReadView
                  key={page}
                  projectId={props.projectId}
                  provider={page}
                  selectedId={selectedId}
                />
                {props.owner && sourcesAvailable && (
                  <RuleSetup
                    provider={page}
                    initialStage={props.initialStage}
                    onSetup={() => {
                      setPage(null);
                      setSource(page);
                    }}
                  />
                )}
              </>
            )}
          </DialogContent>
        </Dialog>
      )}
      {props.owner && sourcesAvailable && source !== null && preset && (
        <Suspense fallback={<Spinner aria-label="Loading automation setup" />}>
          <CreateScheduledTaskDialog
            open
            initialTrigger={source}
            factoryIntakePreset
            initialName={preset.name}
            initialPrompt={preset.instructions}
            initialProject={{ id: props.projectId, name: props.projectName }}
            sessionLink={getShareableSessionLink(SESSION_LINK_ID_PLACEHOLDER, rebasePath)}
            onOpenChange={(next) => {
              if (!next) setSource(null);
            }}
            onCloseAutoFocus={(event) => {
              event.preventDefault();
              if (props.panel) props.panel.onCloseAutoFocus(event);
              else triggerRef.current?.focus();
            }}
          />
        </Suspense>
      )}
    </>
  );
}

const CONNECTION_PAGES = (
  [...CONNECTION_RULE_PROVIDERS, "slack"] satisfies ConnectionPage[]
).sort();

function ConnectionsList({
  connections,
  pending,
  error,
  retry,
  readOnly,
  pageAvailable,
  onOpenPage,
}: {
  connections: ProjectConnections | null | undefined;
  pending: boolean;
  error: boolean;
  retry: () => void;
  readOnly: boolean;
  pageAvailable: (page: ConnectionPage) => boolean | undefined;
  onOpenPage: (page: ConnectionPage) => void;
}) {
  if (connections === null) return <p role="status">{CONNECTIONS_UNAVAILABLE}</p>;
  return (
    <div className="space-y-1 pt-2 text-sm">
      <ConnectionListState pending={pending} error={error} retry={retry} />
      {CONNECTION_PAGES.filter(pageAvailable).map((provider) => {
        const configured = connections?.sources.find((source) => source.provider === provider);
        const states = configured?.states.map(connectionStateLabel).join(", ");
        const count =
          provider === "slack" ? connections?.slack_count : configured?.automation_count;
        const more =
          provider === "slack" ? connections?.slack_count_more : !connections?.source_scan_complete;
        const summary = !connections
          ? undefined
          : count
            ? `${connectionCount(count, more).summary}${states ? ` · ${states}` : ""}`
            : more
              ? "Unknown"
              : "Not configured";
        return (
          <ConnectionMenuRow
            key={provider}
            provider={provider}
            summary={summary}
            onOpen={() => onOpenPage(provider)}
          />
        );
      })}
      {connections && !connections.source_scan_complete && (
        <p className="text-xs text-muted-foreground">More source connections may exist.</p>
      )}
      {readOnly && (
        <p className="border-t pt-2 text-xs text-muted-foreground">{CONNECTIONS_READ_ONLY}</p>
      )}
    </div>
  );
}

function ConnectionMenuRow({
  provider,
  summary,
  onOpen,
}: {
  provider: ConnectionPage;
  summary?: string;
  onOpen: () => void;
}) {
  return (
    <section aria-label={triggerServiceName(provider)} className="space-y-2 border-t py-2">
      <p className="font-medium">{triggerServiceName(provider)}</p>
      {summary && <p className="text-muted-foreground">{summary}</p>}
      <Button size="sm" variant="outline" onClick={onOpen}>
        Open
      </Button>
    </section>
  );
}

function RuleSetup({
  provider,
  initialStage,
  onSetup,
}: {
  provider: ConnectionRuleProvider;
  initialStage?: { id: string; name: string };
  onSetup: () => void;
}) {
  const info = useServerInfo();
  const connections = info === "loading" ? [] : (info.enabled_connections ?? []);
  const accountPath =
    provider === "github"
      ? connections.includes("github")
        ? "/settings/integrations"
        : null
      : connections.includes("mcp")
        ? "/settings/mcp"
        : null;
  const reasonId = useId();
  return (
    <div className="space-y-2 border-t pt-3 text-sm">
      {!initialStage && <p id={reasonId}>Add a project stage before setting up intake.</p>}
      <Button
        size="sm"
        variant="outline"
        disabled={!initialStage}
        aria-describedby={initialStage ? undefined : reasonId}
        onClick={onSetup}
      >
        Set up automation
      </Button>
      {accountPath && (
        <Link to={accountPath} className="ml-3 underline">
          Account settings
        </Link>
      )}
    </div>
  );
}

function RuleReadView({
  projectId,
  provider,
  selectedId,
}: {
  projectId: string;
  provider: ConnectionRuleProvider;
  selectedId?: string;
}) {
  const rulesKey = factoryKeys.connectionRules(projectId, provider);
  const rules = useInfiniteQuery({
    ...APP_QUERY_DEFAULTS,
    queryKey: rulesKey,
    queryFn: ({ pageParam, signal }) => listConnectionRules(projectId, provider, pageParam, signal),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    retry: (failures, error) => isRetryableRequestError(error) && failures < 3,
    refetchInterval: false,
    refetchOnReconnect: false,
  });
  const { writes } = useWatcherWrites(projectId, "/connections/rules", rulesKey);
  return (
    <div className="space-y-2" aria-label={`${triggerServiceName(provider)} connection rules`}>
      <ConnectionList
        selectedId={selectedId}
        query={rules}
        rows={
          rules.data?.pages
            .flatMap((page) => page.data)
            .map((rule) => (
              <ConnectionRow
                key={rule.id}
                label={rule.source_label}
                state={rule.desired_state}
                health={rule.health.state}
                action={rule.health.action}
                actions={
                  rule.can_manage && (
                    <WatcherActions
                      id={rule.id}
                      label={rule.source_label}
                      desiredState={rule.desired_state}
                      action={rule.health.action}
                      writes={writes}
                    />
                  )
                }
              >
                <p>Events: {rule.events.map(humanizeKey).join(", ") || "Unavailable"}</p>
                {rule.can_manage && <WatcherDetails canManage reason={rule.health.reason} />}
                <ReplySettingsSection
                  row={rule}
                  editable={rule.can_manage}
                  label={rule.source_label}
                  queryKey={rulesKey}
                  save={(settings) => saveConnectionRuleReplySettings(projectId, rule.id, settings)}
                />
              </ConnectionRow>
            )) ?? []
        }
        errorHelp={
          rules.error instanceof ApiError &&
          rules.error.status === 404 && <p>{CONNECTIONS_UNAVAILABLE}</p>
        }
      />
      <WatcherActionErrors writes={writes} />
    </div>
  );
}
