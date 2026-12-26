import { lazy, Suspense, useId, useRef, useState } from "react";
import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { PlugIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverAnchor, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Spinner } from "@/components/ui/spinner";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { FactorySlackLinksSettings } from "./FactorySlackLinksSettings";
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
import { Link, useRebasePath } from "@/lib/routing";
import { getShareableSessionLink } from "@/lib/shareLink";
import {
  CONNECTION_RULE_PROVIDERS,
  factoryKeys,
  getProjectConnections,
  listConnectionRules,
  watcherStateLabel,
  watcherActionLabel,
  type ConnectionRule,
  type ConnectionRuleProvider,
  type ProjectConnections,
} from "@/lib/factoryApi";
import { APP_QUERY_DEFAULTS } from "@/lib/queryRetry";
import { ApiError } from "@/lib/sessionsApi";
import { humanizeKey } from "@/lib/toolValue";

const CreateScheduledTaskDialog = lazy(() =>
  import("@/components/scheduled/CreateScheduledTaskDialog").then((module) => ({
    default: module.CreateScheduledTaskDialog,
  })),
);

interface ConnectionsProps {
  projectId: string;
  projectName: string;
  initialStage?: { id: string; name: string };
  owner: boolean;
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
  const [slackOpen, setSlackOpen] = useState(false);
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
          {open &&
            (props.owner ? (
              <OwnerConnections
                {...props}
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
            <FactorySlackLinksSettings projectId={props.projectId} canManage={props.owner} />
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
  connections,
  pending,
  error,
  retry,
  slackAvailable,
  onOpenSlackSettings,
}: {
  projectId: string;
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
      {CONNECTION_RULE_PROVIDERS.map((provider) => {
        const configured = connections.sources.find((source) => source.provider === provider);
        const state = configured?.states.map(watcherStateLabel).join(", ");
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
            <RuleConnections projectId={projectId} provider={provider} />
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
  projectId,
  initialStage,
  onSetup,
  onOpenSlackSettings,
  slackAvailable,
  sourcesAvailable,
}: ConnectionsProps & {
  onSetup: (source: ConnectionRuleProvider) => void;
  onOpenSlackSettings: () => void;
  sourcesAvailable: boolean;
}) {
  return (
    <>
      {sourcesAvailable && (
        <SourceConnections projectId={projectId} initialStage={initialStage} onSetup={onSetup} />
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
  projectId,
  initialStage,
  onSetup,
}: {
  projectId: string;
  initialStage?: { id: string; name: string };
  onSetup: (source: ConnectionRuleProvider) => void;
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
      {CONNECTION_RULE_PROVIDERS.map((provider) => {
        const rows = (tasks.data ?? []).filter(
          (task) =>
            task.viewerRole !== "viewer" &&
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
            <RuleConnections projectId={projectId} provider={provider} />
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
}: {
  projectId: string;
  provider: ConnectionRuleProvider;
}) {
  const [expanded, setExpanded] = useState(false);
  return (
    <div className="space-y-2">
      <Button
        size="sm"
        variant="outline"
        aria-expanded={expanded}
        onClick={() => setExpanded((value) => !value)}
      >
        {expanded ? "Hide connections" : "View connections"}
      </Button>
      {expanded && <RuleReadView projectId={projectId} provider={provider} />}
    </div>
  );
}

function RuleReadView({
  projectId,
  provider,
}: {
  projectId: string;
  provider: ConnectionRuleProvider;
}) {
  const rules = useInfiniteQuery({
    ...APP_QUERY_DEFAULTS,
    queryKey: factoryKeys.connectionRules(projectId, provider),
    queryFn: ({ pageParam, signal }) => listConnectionRules(projectId, provider, pageParam, signal),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    refetchInterval: false,
    refetchOnReconnect: false,
  });
  return (
    <div className="space-y-2" aria-label={`${triggerServiceName(provider)} connection rules`}>
      {rules.isPending && <p role="status">Loading connections…</p>}
      <ul className="space-y-2">
        {rules.data?.pages
          .flatMap((page) => page.data)
          .map((rule) => (
            <li key={rule.id} className="rounded-md px-2 py-1.5">
              <RuleDetails rule={rule} />
            </li>
          ))}
      </ul>
      {rules.isSuccess && rules.data.pages.every((page) => page.data.length === 0) && (
        <p>No connections configured.</p>
      )}
      {rules.isError && (
        <div role="alert" className="space-y-2 text-sm">
          <p>Couldn’t load connection details. Please retry.</p>
          {rules.error instanceof ApiError && rules.error.status === 404 && (
            <p>This server may need an update to show connection details.</p>
          )}
          <Button
            size="sm"
            variant="outline"
            disabled={rules.isFetching}
            onClick={() =>
              void (rules.isFetchNextPageError ? rules.fetchNextPage() : rules.refetch())
            }
          >
            Retry
          </Button>
        </div>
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
  const state = watcherStateLabel(rule.desired_state);
  const health = watcherStateLabel(rule.health.state);
  // Source rules have no repair route yet; the server’s other actions apply as sent.
  const action =
    rule.health.action === "repair_watcher" ? undefined : watcherActionLabel(rule.health.action);
  const destination =
    rule.destination.kind === "lead"
      ? "Project Lead"
      : rule.destination.kind === "factory_ticket"
        ? "Factory ticket"
        : "Unavailable";
  return (
    <div className="space-y-1 text-sm">
      <p className="font-medium">{rule.source_label}</p>
      <p className="text-muted-foreground">
        {rule.health.state !== "healthy" && state !== health ? `${state} · ${health}` : state}
      </p>
      {action && <p className="text-xs text-muted-foreground">{action}</p>}
      <details>
        <summary className="cursor-pointer text-muted-foreground">Connection details</summary>
        <div className="space-y-1 pt-1">
          <p>Events: {rule.events.map(humanizeKey).join(", ") || "Unavailable"}</p>
          <p>Destination: {destination}</p>
        </div>
      </details>
    </div>
  );
}
