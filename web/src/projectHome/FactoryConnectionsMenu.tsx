import { lazy, Suspense, useCallback, useEffect, useId, useRef, useState } from "react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { PlugIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverAnchor, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Spinner } from "@/components/ui/spinner";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { FactorySlackLinksSettings, useConnectionSelection } from "./FactorySlackLinksSettings";
import { useFactoryFeature } from "./useFactoryProject";
import {
  decodeTriggerPrompt,
  factoryIntakePreset,
  SESSION_LINK_ID_PLACEHOLDER,
  triggerPromptSource,
  triggerScope,
  triggerScopeEntries,
  triggerServiceName,
} from "@/components/scheduled/triggerTemplates";
import { useAutomationsEnabled } from "@/hooks/useConversations";
import { useScheduledTasks } from "@/hooks/useScheduledTasks";
import { automationPagePath } from "@/lib/automationFromSession";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { PROJECT_CONNECTIONS_PARAM, PROJECT_CONNECTION_PARAM } from "./projectHomeNavigation";
import { Link, useRebasePath, useSearchParams, useReplaceSearchParams } from "@/lib/routing";
import { getShareableSessionLink } from "@/lib/shareLink";
import {
  factoryKeys,
  WATCHER_STATE_LABELS,
  watcherActionLabel,
  getProjectConnections,
  getConnectionRule,
  listConnectionRules,
  type ConnectionRule,
  type ConnectionRuleProvider,
  type ProjectConnections,
} from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";

const CreateScheduledTaskDialog = lazy(() =>
  import("@/components/scheduled/CreateScheduledTaskDialog").then((module) => ({
    default: module.CreateScheduledTaskDialog,
  })),
);
const SOURCES = ["jira", "linear", "github", "pagerduty"] as const;
type Source = (typeof SOURCES)[number];

interface ConnectionsProps {
  projectId: string;
  projectName: string;
  initialStage?: { id: string; name: string };
  owner: boolean;
  slackAvailable?: boolean;
  compact?: boolean;
  requestedConnection?: { provider: string; id: string } | null;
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
  const openedLink = useRef<string | null>(null);
  const [localOpen, setLocalOpen] = useState(false);
  const open = props.panel?.open ?? localOpen;
  const setOpen = props.panel?.onOpenChange ?? setLocalOpen;
  const [slackOpen, setSlackOpen] = useState(false);
  const [searchParams] = useSearchParams();
  const replaceSearchParams = useReplaceSearchParams();
  const [requestedConnection, setRequestedConnection] = useState<{
    provider: string;
    id: string;
  } | null>(null);
  const [connectionUnavailable, setConnectionUnavailable] = useState(false);
  const onConnectionUnavailable = useCallback(() => {
    setConnectionUnavailable(true);
    setSlackOpen(false);
    setOpen(true);
  }, [setOpen]);
  useEffect(() => {
    const provider = searchParams.get(PROJECT_CONNECTIONS_PARAM);
    const id = searchParams.get(PROJECT_CONNECTION_PARAM);
    if (!provider || !id) {
      openedLink.current = null;
      return;
    }
    if (!available) return;
    // Open once per deep link; retained params and parent rerenders must not reopen a dismissed panel.
    const link = `${provider}:${id}`;
    if (openedLink.current === link) return;
    openedLink.current = link;
    setRequestedConnection({ provider, id });
    setConnectionUnavailable(false);
    setOpen(true);
    if (provider === "slack") {
      if (props.slackAvailable) setSlackOpen(true);
      else setConnectionUnavailable(true);
    }
    if (provider !== "slack") return;
    const next = new URLSearchParams(searchParams);
    next.delete(PROJECT_CONNECTIONS_PARAM);
    next.delete(PROJECT_CONNECTION_PARAM);
    replaceSearchParams(next);
  }, [available, searchParams, replaceSearchParams, setOpen, props.slackAvailable]);
  const [source, setSource] = useState<Source | null>(null);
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
    enabled: factoryOn && open && !props.owner,
    retry: false,
    staleTime: 30_000,
  });
  if (slackOpen && (!factoryOn || !props.slackAvailable)) setSlackOpen(false);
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
              {!props.owner && connections.data && connections.data.configured_count > 0 && (
                <span aria-hidden className="rounded bg-muted px-1.5 text-xs">
                  {connections.data.configured_count}
                  {connections.data.configured_count_more ? "+" : ""}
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
          {connectionUnavailable && (
            <p role="status" className="pt-2 text-sm">
              This connection no longer exists or isn't available in this view.
            </p>
          )}
          {open &&
            (props.owner ? (
              <OwnerConnections
                {...props}
                requestedConnection={requestedConnection}
                sourcesAvailable={sourcesAvailable}
                onSetup={(provider) => {
                  setOpen(false);
                  setSource(provider);
                }}
                onOpenSlackSettings={() => {
                  setOpen(false);
                  setSlackOpen(true);
                }}
              />
            ) : (
              <ReaderConnections
                projectId={props.projectId}
                requestedConnection={requestedConnection}
                connections={connections.data}
                pending={connections.isPending}
                error={connections.isError}
                retry={() => void connections.refetch()}
                slackAvailable={props.slackAvailable === true}
                onOpenSlackSettings={() => {
                  setOpen(false);
                  setSlackOpen(true);
                }}
              />
            ))}
        </PopoverContent>
      </Popover>
      {props.slackAvailable && slackOpen && (
        <Dialog open onOpenChange={setSlackOpen}>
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
              <DialogTitle>Connections · Slack channels</DialogTitle>
            </DialogHeader>
            <FactorySlackLinksSettings
              projectId={props.projectId}
              canManage={props.owner}
              selectedConnectionId={
                requestedConnection?.provider === "slack" ? requestedConnection.id : undefined
              }
              onConnectionUnavailable={onConnectionUnavailable}
            />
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

function ReaderConnections({
  projectId,
  requestedConnection,
  connections,
  pending,
  error,
  retry,
  slackAvailable,
  onOpenSlackSettings,
}: {
  projectId: string;
  requestedConnection?: ConnectionsProps["requestedConnection"];
  connections: ProjectConnections | null | undefined;
  pending: boolean;
  error: boolean;
  retry: () => void;
  slackAvailable: boolean;
  onOpenSlackSettings: () => void;
}) {
  if (pending) {
    return (
      <p role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
        <Spinner className="size-4" /> Loading connections…
      </p>
    );
  }
  if (error || connections === undefined) {
    return (
      <div className="space-y-2 text-sm">
        <p role="alert">Couldn’t load project connections.</p>
        <Button size="sm" variant="outline" onClick={retry}>
          Retry
        </Button>
      </div>
    );
  }
  if (connections === null) {
    return <p role="status">Connection details aren’t available from this server yet.</p>;
  }
  return (
    <div className="space-y-1 pt-2 text-sm">
      {SOURCES.map((provider) => {
        const configured = connections.sources.find((source) => source.provider === provider);
        const state = configured?.states
          .map((value) => WATCHER_STATE_LABELS.get(value) ?? "Unavailable")
          .join(", ");
        const stateSuffix = state ? ` · ${state}` : "";
        let summary = connections.source_scan_complete ? "Not configured" : "Unknown";
        if (configured) {
          const more = connections.source_scan_complete ? "" : "+";
          summary = `${configured.automation_count}${more} configured${stateSuffix}`;
        }
        return (
          <section
            key={provider}
            aria-label={triggerServiceName(provider)}
            className="space-y-2 border-t py-2"
          >
            <div>
              <p className="font-medium">{triggerServiceName(provider)}</p>
              <p className="text-muted-foreground">{summary}</p>
            </div>
            <RuleConnections
              projectId={projectId}
              provider={provider}
              selectedId={
                requestedConnection?.provider === provider ? requestedConnection.id : undefined
              }
            />
          </section>
        );
      })}
      <div className="flex items-center justify-between gap-3 border-t pt-2">
        <div>
          <p className="font-medium">Slack channels</p>
          <p className="text-muted-foreground">
            {connections.slack_count}
            {connections.slack_count_more ? "+" : ""} linked
          </p>
        </div>
        <Button
          variant="outline"
          size="sm"
          disabled={!slackAvailable}
          onClick={onOpenSlackSettings}
        >
          View
        </Button>
      </div>
      {!connections.source_scan_complete && (
        <p className="text-xs text-muted-foreground">More source connections may exist.</p>
      )}
      <p className="border-t pt-2 text-xs text-muted-foreground">
        Connection settings are read-only for your project role.
      </p>
    </div>
  );
}

function OwnerConnections({
  requestedConnection,
  projectId,
  initialStage,
  onSetup,
  onOpenSlackSettings,
  slackAvailable,
  sourcesAvailable,
}: ConnectionsProps & {
  onSetup: (source: Source) => void;
  onOpenSlackSettings: () => void;
  sourcesAvailable: boolean;
}) {
  return (
    <>
      {sourcesAvailable && (
        <SourceConnections
          projectId={projectId}
          initialStage={initialStage}
          onSetup={onSetup}
          requestedConnection={requestedConnection}
        />
      )}
      <section aria-label="Slack" className="space-y-2 border-t pt-3 text-sm">
        <h3 className="font-medium">Slack</h3>
        <Button
          variant="outline"
          size="sm"
          disabled={!slackAvailable}
          onClick={onOpenSlackSettings}
        >
          Manage channel links
        </Button>
      </section>
    </>
  );
}

function SourceConnections({
  requestedConnection,
  projectId,
  initialStage,
  onSetup,
}: {
  projectId: string;
  initialStage?: { id: string; name: string };
  onSetup: (source: Source) => void;
  requestedConnection?: ConnectionsProps["requestedConnection"];
}) {
  const info = useServerInfo();
  const tasks = useScheduledTasks();
  const setupReasonId = useId();
  const connections = info === "loading" ? [] : (info.enabled_connections ?? []);
  return (
    <>
      <p className="text-sm text-muted-foreground">Your automations · Runs use your accounts.</p>
      {!initialStage && (
        <p id={setupReasonId} className="text-sm text-muted-foreground">
          Add a project stage before setting up intake.
        </p>
      )}
      {tasks.isError && (
        <div role="alert" className="text-sm">
          <p>
            {tasks.data === undefined
              ? "Could not load your automations."
              : "Could not refresh. Saved rows may be out of date."}
          </p>
          <Button
            size="sm"
            variant="outline"
            disabled={tasks.isFetching}
            onClick={() => void tasks.refetch()}
          >
            Retry
          </Button>
        </div>
      )}
      {tasks.isPending && <p role="status">Loading your automations…</p>}
      {SOURCES.map((provider) => {
        const rows = (tasks.data ?? []).filter(
          (task) =>
            task.viewerRole !== "viewer" &&
            task.managedBy == null &&
            task.projectId === projectId &&
            task.sessionMode === "continue" &&
            triggerPromptSource(task.prompt) === provider,
        );
        const accountPath =
          provider === "github"
            ? connections.includes("github")
              ? "/settings/integrations"
              : null
            : connections.includes("mcp")
              ? "/settings/mcp"
              : null;
        return (
          <section
            key={provider}
            aria-label={triggerServiceName(provider)}
            className="space-y-2 border-t pt-3 text-sm"
          >
            <h3 className="font-medium">{triggerServiceName(provider)}</h3>
            <RuleConnections
              projectId={projectId}
              provider={provider}
              selectedId={
                requestedConnection?.provider === provider ? requestedConnection.id : undefined
              }
            />
            {rows.map((task) => {
              const config = decodeTriggerPrompt(task.prompt);
              const scope =
                config &&
                triggerScopeEntries(provider, config)
                  .map((entry) => `${triggerScope(provider, config.event).prefix}${entry}`)
                  .join(", ");
              const state: string = task.state;
              const lastRun =
                task.lastRunStatus ?? (task.lastRunAt == null ? "Never run" : "Unavailable");
              return (
                <div key={task.id} className="space-y-1 rounded-md border p-2">
                  <p className="font-medium">{task.name}</p>
                  <p className="break-words text-muted-foreground">
                    Scope: {scope || "Unavailable"}
                  </p>
                  <p>State: {state ? state[0].toUpperCase() + state.slice(1) : "Unavailable"}</p>
                  <p>
                    Last run:{" "}
                    {lastRun ? lastRun[0].toUpperCase() + lastRun.slice(1) : "Unavailable"}
                  </p>
                  <Link className="underline" to={automationPagePath(info, task)}>
                    View settings and runs
                  </Link>
                </div>
              );
            })}
            {tasks.isSuccess && rows.length === 0 && (
              <p className="text-muted-foreground">No automations configured.</p>
            )}
            <div className="flex flex-wrap items-center gap-3">
              <Button
                variant="outline"
                size="sm"
                disabled={!initialStage}
                aria-describedby={initialStage ? undefined : setupReasonId}
                onClick={() => onSetup(provider)}
              >
                Set up automation
              </Button>
              {accountPath && (
                <Link to={accountPath} className="underline">
                  Account settings
                </Link>
              )}
            </div>
          </section>
        );
      })}
      <div className="space-y-1 border-t pt-3 text-sm text-muted-foreground">
        <p>Verified account access: Not available yet</p>
        <p>Confirmed ticket intake: Not available yet</p>
      </div>
    </>
  );
}

function RuleConnections({
  projectId,
  provider,
  selectedId,
}: {
  projectId: string;
  provider: ConnectionRuleProvider;
  selectedId?: string;
}) {
  const [expanded, setExpanded] = useState(false);
  useEffect(() => {
    if (selectedId) setExpanded(true);
  }, [selectedId]);
  return (
    <div className="space-y-2">
      <Button size="sm" variant="outline" onClick={() => setExpanded((value) => !value)}>
        {expanded ? "Hide connections" : "View connections"}
      </Button>
      {expanded && (
        <RuleReadView projectId={projectId} provider={provider} selectedId={selectedId} />
      )}
    </div>
  );
}

const RULE_READ_OPTIONS = {
  retry: false,
  refetchInterval: false,
  refetchOnWindowFocus: false,
  refetchOnReconnect: false,
  refetchOnMount: false,
  retryOnMount: false,
} as const;

function RuleReadView({
  projectId,
  provider,
  selectedId,
}: {
  projectId: string;
  provider: ConnectionRuleProvider;
  selectedId?: string;
}) {
  const [searchParams] = useSearchParams();
  const replaceSearchParams = useReplaceSearchParams();
  const item = useQuery({
    ...RULE_READ_OPTIONS,
    queryKey: ["factory", projectId, "connection-rule", provider, selectedId],
    queryFn: async ({ signal }) => {
      const rule = await getConnectionRule(projectId, selectedId!, signal);
      if (rule.provider !== provider) throw new Error("Unexpected connection provider");
      return rule;
    },
    enabled: selectedId != null,
  });
  const rules = useInfiniteQuery({
    ...RULE_READ_OPTIONS,
    queryKey: ["factory", projectId, "connection-rules", provider],
    queryFn: ({ pageParam, signal }) => listConnectionRules(projectId, provider, pageParam, signal),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor ?? undefined,
  });
  const missing =
    item.error instanceof ApiError && item.error.status === 404 && item.error.code === "not_found";
  useEffect(() => {
    if (!selectedId || (!missing && !(item.isSuccess && rules.isSuccess))) return;
    if (
      searchParams.get(PROJECT_CONNECTION_PARAM) !== selectedId ||
      searchParams.get(PROJECT_CONNECTIONS_PARAM) !== provider
    )
      return;
    const next = new URLSearchParams(searchParams);
    next.delete(PROJECT_CONNECTION_PARAM);
    next.delete(PROJECT_CONNECTIONS_PARAM);
    replaceSearchParams(next);
  }, [
    selectedId,
    provider,
    item.isSuccess,
    rules.isSuccess,
    missing,
    searchParams,
    replaceSearchParams,
  ]);
  const selected = !missing && item.isSuccess ? item.data : undefined;
  const selectedRow = useConnectionSelection<HTMLLIElement>({
    selectedId: selected?.id,
    found: selected != null,
    pending: item.isPending,
    fetching: item.isFetching,
    failed: false,
  });
  const rows = missing
    ? []
    : (rules.data?.pages.flatMap((page) => page.data).filter((rule) => rule.id !== selectedId) ??
      []);
  return (
    <div className="space-y-2" aria-label={`${triggerServiceName(provider)} connection rules`}>
      {selectedId && item.isPending && <p role="status">Loading connection…</p>}
      {missing ? (
        <p role="status">This connection no longer exists.</p>
      ) : (
        item.isError && (
          <RuleReadError
            error={item.error}
            updatedAt={item.errorUpdatedAt}
            pending={item.isFetching}
            retry={() => item.refetch()}
          />
        )
      )}
      <ul className="space-y-2">
        {selected && (
          <li
            ref={selectedRow}
            aria-current="true"
            className="rounded-md bg-accent p-2 ring-2 ring-ring"
          >
            <RuleDetails rule={selected} />
          </li>
        )}
        {rows.map((rule) => (
          <li key={rule.id} className="rounded-md border p-2">
            <RuleDetails rule={rule} />
          </li>
        ))}
      </ul>
      {rules.isPending && <p role="status">Loading connections…</p>}
      {rules.isError && !missing && (
        <RuleReadError
          error={rules.error}
          updatedAt={rules.errorUpdatedAt}
          pending={rules.isFetching}
          retry={() => (rules.isFetchNextPageError ? rules.fetchNextPage() : rules.refetch())}
        />
      )}
      {rules.hasNextPage && !rules.isError && (
        <Button
          size="sm"
          variant="outline"
          disabled={rules.isFetching}
          onClick={() => void rules.fetchNextPage()}
        >
          Show more
        </Button>
      )}
    </div>
  );
}

function RuleDetails({ rule }: { rule: ConnectionRule }) {
  // Connection rules are read-only on this surface.
  const action = rule.can_manage ? watcherActionLabel(rule.health.action) : undefined;
  return (
    <div className="space-y-1 text-sm">
      <p className="font-medium">{rule.source_label}</p>
      <p>State: {WATCHER_STATE_LABELS.get(rule.desired_state) ?? "Unavailable"}</p>
      <p>Health: {WATCHER_STATE_LABELS.get(rule.health.state) ?? "Unavailable"}</p>
      <p>Events: {rule.events.join(", ")}</p>
      <p>Destination: {rule.destination.kind.replaceAll("_", " ")}</p>
      {rule.can_manage && (
        <>
          <p>Connected by: {rule.account_user_id}</p>
          {rule.health.reason && <p>{rule.health.reason}</p>}
          {action && <p>{action}</p>}
        </>
      )}
    </div>
  );
}

function RuleReadError({
  error,
  updatedAt,
  pending,
  retry,
}: {
  error: unknown;
  updatedAt: number;
  pending: boolean;
  retry: () => Promise<unknown>;
}) {
  const unsupported =
    error instanceof ApiError && error.status === 404 && error.code !== "not_found";
  const retryAt =
    error instanceof ApiError && error.status === 429 ? updatedAt + (error.retryAfterMs ?? 0) : 0;
  const [, tick] = useState(0);
  useEffect(() => {
    if (retryAt <= Date.now()) return;
    let timer: ReturnType<typeof setTimeout> | undefined;
    function wake() {
      const remaining = retryAt - Date.now();
      if (remaining > 0) timer = setTimeout(wake, Math.min(2 ** 31 - 1, remaining));
      else tick((value) => value + 1);
    }
    wake();
    return () => clearTimeout(timer);
  }, [retryAt]);
  return (
    <div role="alert" className="space-y-2 text-sm">
      <p>Couldn't load connection details. Please retry.</p>
      {unsupported && <p>This server may need an update to show connection details.</p>}
      <Button
        size="sm"
        variant="outline"
        disabled={pending || retryAt > Date.now()}
        onClick={() => void retry()}
      >
        Retry
      </Button>
    </div>
  );
}
