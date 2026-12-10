import { lazy, Suspense, useId, useRef, useState } from "react";
import { PlugIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Spinner } from "@/components/ui/spinner";
import { Dialog, DialogContent, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { FactorySlackLinksSettings } from "./FactorySlackLinksSettings";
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
}

/** Queries live inside the open panel, so a closed control never starts polling. */
export function FactoryConnectionsMenu(props: ConnectionsProps) {
  const info = useServerInfo();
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
    isFeatureEnabled(info, "session_orchestration");
  const factoryOn = isFeatureEnabled(info, "factory");
  if (slackOpen && (!factoryOn || !props.owner || !props.slackAvailable)) setSlackOpen(false);
  if (!factoryOn || (!sourcesAvailable && !(props.owner && props.slackAvailable))) return null;
  return (
    <>
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverTrigger asChild>
          <Button
            ref={triggerRef}
            size={props.compact ? "icon-sm" : "sm"}
            variant="outline"
            aria-label={props.compact ? "Connections" : undefined}
          >
            <PlugIcon className="size-4" />
            {!props.compact && "Connections"}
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
              <p className="text-sm text-muted-foreground">
                Source automations are private to their owner. Only the project owner can set up
                automations for this project.
              </p>
            ))}
        </PopoverContent>
      </Popover>
      {props.owner && props.slackAvailable && slackOpen && (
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
            <FactorySlackLinksSettings projectId={props.projectId} />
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
              triggerRef.current?.focus();
            }}
          />
        </Suspense>
      )}
    </>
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
  onSetup: (source: Source) => void;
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
  onSetup: (source: Source) => void;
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
