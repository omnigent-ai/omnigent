import { lazy, Suspense, useId, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { PlugIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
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
import { factoryKeys, getProjectConnections, type ProjectConnections } from "@/lib/factoryApi";

const CreateScheduledTaskDialog = lazy(() =>
  import("@/components/scheduled/CreateScheduledTaskDialog").then((module) => ({
    default: module.CreateScheduledTaskDialog,
  })),
);
const SOURCES = ["jira", "linear", "github", "pagerduty"] as const;
type Source = (typeof SOURCES)[number];

function sourceSummary(connections: ProjectConnections, provider: Source): string {
  const source = connections.sources.find((item) => item.provider === provider);
  if (!source) return connections.source_scan_complete ? "Not configured" : "Unknown";
  const state = source.states.map((value) => value.replaceAll("_", " ")).join(", ");
  return `${source.automation_count}${connections.source_scan_complete ? "" : "+"} configured${state ? ` · ${state}` : ""}`;
}

interface ConnectionsProps {
  projectId: string;
  projectName: string;
  initialStage?: { id: string; name: string };
  owner: boolean;
  canManage?: boolean;
  slackAvailable?: boolean;
  compact?: boolean;
}

/** Queries live inside the open panel, so a closed control never starts polling. */
export function FactoryConnectionsMenu(props: ConnectionsProps) {
  const info = useServerInfo();
  const canManage =
    props.owner ||
    (props.canManage === true && info !== "loading" && info.factory_manager_connections === true);
  const automations = useAutomationsEnabled();
  const rebasePath = useRebasePath();
  const titleId = useId();
  const triggerRef = useRef<HTMLButtonElement>(null);
  const [open, setOpen] = useState(false);
  const [slackOpen, setSlackOpen] = useState(false);
  const [source, setSource] = useState<Source | null>(null);
  const preset =
    source &&
    props.initialStage &&
    factoryIntakePreset(
      source,
      { id: props.projectId, name: props.projectName },
      props.initialStage,
    );
  const sourcesAvailable =
    automations &&
    info !== "loading" &&
    info.scheduled_task_projects === true &&
    info.scheduled_task_session_modes === true &&
    (props.owner || info.scheduled_task_trigger_headers === true) &&
    isFeatureEnabled(info, "session_orchestration");
  const sharedFactoryOn = useFactoryFeature();
  const factoryOn = props.owner ? isFeatureEnabled(info, "factory") : sharedFactoryOn;
  const connections = useQuery({
    queryKey: factoryKeys.connections(props.projectId),
    queryFn: () => getProjectConnections(props.projectId),
    enabled: factoryOn && open && !props.owner,
    retry: false,
    staleTime: 30_000,
  });
  if (slackOpen && (!factoryOn || !props.slackAvailable)) setSlackOpen(false);
  if (!factoryOn || (props.owner && !sourcesAvailable && !props.slackAvailable)) return null;
  return (
    <>
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverTrigger asChild>
          <Button
            ref={triggerRef}
            size={props.compact ? "icon-sm" : "sm"}
            variant="outline"
            aria-label="Connections"
          >
            <PlugIcon className="size-4" />
            {!props.compact && "Connections"}
            {!props.owner && connections.data && connections.data.configured_count > 0 && (
              <span aria-hidden className="rounded bg-muted px-1.5 text-xs">
                {connections.data.configured_count}
                {connections.data.configured_count_more ? "+" : ""}
              </span>
            )}
          </Button>
        </PopoverTrigger>
        <PopoverContent
          align="end"
          aria-labelledby={titleId}
          className="max-h-[75vh] w-[min(26rem,calc(100vw-2rem))] overflow-y-auto p-4"
        >
          <h2 id={titleId} className="font-medium">
            Connections
          </h2>
          {open &&
            (canManage ? (
              <ManageConnections
                {...props}
                connections={connections.data}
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
              triggerRef.current?.focus();
            }}
          >
            <DialogHeader>
              <DialogTitle>Connections · Slack channels</DialogTitle>
            </DialogHeader>
            <FactorySlackLinksSettings
              projectId={props.projectId}
              canManage={canManage}
              owner={props.owner}
            />
          </DialogContent>
        </Dialog>
      )}
      {canManage && sourcesAvailable && source !== null && preset && (
        <Suspense fallback={<Spinner aria-label="Loading automation setup" />}>
          <CreateScheduledTaskDialog
            open
            initialTrigger={source}
            factoryIntakePreset
            privateFactoryIntake={!props.owner}
            initialName={preset.name}
            initialPrompt={preset.instructions}
            initialProject={{ id: props.projectId, name: props.projectName }}
            sessionLink={getShareableSessionLink(SESSION_LINK_ID_PLACEHOLDER, rebasePath)}
            onOpenChange={(next) => {
              if (!next) setSource(null);
            }}
            onCloseAutoFocus={(event) => {
              event.preventDefault();
              triggerRef.current?.focus();
            }}
          />
        </Suspense>
      )}
    </>
  );
}

function ReaderConnections({
  connections,
  pending,
  error,
  retry,
  slackAvailable,
  onOpenSlackSettings,
}: {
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
        return (
          <div key={provider} className="flex items-start justify-between gap-3 border-t py-2">
            <div>
              <p className="font-medium">{triggerServiceName(provider)}</p>
              <p className="text-muted-foreground">{sourceSummary(connections, provider)}</p>
            </div>
          </div>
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

function ManageConnections({
  projectId,
  initialStage,
  onSetup,
  onOpenSlackSettings,
  slackAvailable,
  sourcesAvailable,
  connections,
}: ConnectionsProps & {
  onSetup: (source: Source) => void;
  onOpenSlackSettings: () => void;
  sourcesAvailable: boolean;
  connections: ProjectConnections | null | undefined;
}) {
  return (
    <>
      {sourcesAvailable && (
        <SourceConnections
          projectId={projectId}
          initialStage={initialStage}
          onSetup={onSetup}
          connections={connections}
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
  projectId,
  initialStage,
  onSetup,
  connections,
}: {
  projectId: string;
  initialStage?: { id: string; name: string };
  onSetup: (source: Source) => void;
  connections: ProjectConnections | null | undefined;
}) {
  const info = useServerInfo();
  const tasks = useScheduledTasks();
  const setupReasonId = useId();
  const accountConnections = info === "loading" ? [] : (info.enabled_connections ?? []);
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
            (task.projectId === projectId ||
              decodeTriggerPrompt(task.prompt)?.factoryIntake?.projectId === projectId) &&
            task.sessionMode === "continue" &&
            triggerPromptSource(task.prompt) === provider,
        );
        const accountPath =
          provider === "github"
            ? accountConnections.includes("github")
              ? "/settings/integrations"
              : null
            : accountConnections.includes("mcp")
              ? "/settings/mcp"
              : null;
        return (
          <section
            key={provider}
            aria-label={triggerServiceName(provider)}
            className="space-y-2 border-t pt-3 text-sm"
          >
            <h3 className="font-medium">{triggerServiceName(provider)}</h3>
            {connections && (
              <p className="text-muted-foreground">
                Project: {sourceSummary(connections, provider)}
              </p>
            )}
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
