// The events an event-triggered automation runs on, in place of a schedule.

import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/scheduled/Label";
import {
  keptOmnigentEventFilters,
  keptOmnigentEvents,
  OMNIGENT_EVENT_LABELS,
  OMNIGENT_SESSION_EVENTS,
  OMNIGENT_TICKET_EVENTS,
  type OmnigentEventTriggerConfig,
  type OmnigentEventType,
} from "@/lib/omnigentEventTriggers";

function EventGroup({
  title,
  events,
  config,
  disabled,
  onChange,
}: {
  title: string;
  events: readonly OmnigentEventType[];
  config: OmnigentEventTriggerConfig;
  disabled: boolean;
  onChange: (config: OmnigentEventTriggerConfig) => void;
}) {
  return (
    <fieldset className="flex min-w-0 flex-col gap-2">
      <legend className="mb-2 text-ui text-muted-foreground">{title}</legend>
      {events.map((event) => {
        const id = `task-event-${event.replace(".", "-")}`;
        return (
          <div key={event} className="flex items-center gap-2">
            <Checkbox
              id={id}
              checked={config.events.includes(event)}
              disabled={disabled}
              onCheckedChange={(checked) =>
                onChange({
                  ...config,
                  events:
                    checked === true
                      ? [...config.events, event]
                      : config.events.filter((other) => other !== event),
                })
              }
              data-testid={id}
              componentId="tasks.scheduled.event_trigger_event"
            />
            <label htmlFor={id} className="cursor-pointer text-sm">
              {OMNIGENT_EVENT_LABELS[event]}
            </label>
          </div>
        );
      })}
    </fieldset>
  );
}

export function OmnigentEventTriggerFields({
  config,
  continuesSession,
  disabled: disabledByForm = false,
  unavailable = false,
  onChange,
}: {
  config: OmnigentEventTriggerConfig;
  /** Whether runs continue one session, which takes events arriving while it's busy together. */
  continuesSession: boolean;
  disabled?: boolean;
  /** The server has event triggers off, so the events can't be changed. */
  unavailable?: boolean;
  onChange: (config: OmnigentEventTriggerConfig) => void;
}) {
  const disabled = disabledByForm || unavailable;
  const kept = keptOmnigentEventFilters(config);
  const keptEvents = keptOmnigentEvents(config);
  return (
    <div className="flex flex-col gap-4" data-testid="task-event-trigger-fields">
      <p className="text-ui text-muted-foreground">
        Runs when any of these happen in a session or ticket you can read.
        {continuesSession
          ? " Events that arrive together, or while the session it continues is busy, go out in one message."
          : " Each run starts a new session."}
      </p>
      {unavailable && (
        <p className="text-ui text-warning" role="status" data-testid="task-event-unavailable">
          Event triggers are off on this server, so these events can&apos;t be changed. Other
          settings still save, except session continuity and where it runs.
        </p>
      )}
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
        <EventGroup
          title="Sessions"
          events={OMNIGENT_SESSION_EVENTS}
          config={config}
          disabled={disabled}
          onChange={onChange}
        />
        <EventGroup
          title="Factory tickets"
          events={OMNIGENT_TICKET_EVENTS}
          config={config}
          disabled={disabled}
          onChange={onChange}
        />
      </div>
      <div className="flex flex-col gap-1.5">
        <Label htmlFor="task-event-title-contains">Title contains</Label>
        <Input
          id="task-event-title-contains"
          value={config.title_contains ?? ""}
          placeholder="Optional. Only sessions or tickets whose title has this text"
          maxLength={256}
          disabled={disabled}
          onChange={(event) => onChange({ ...config, title_contains: event.target.value })}
          data-testid="task-event-title-contains"
          componentId="tasks.scheduled.event_trigger_title"
        />
      </div>
      <div className="flex items-center gap-2">
        <Checkbox
          id="task-event-include-own"
          checked={config.include_own_sessions === true}
          disabled={disabled}
          onCheckedChange={(checked) =>
            onChange({ ...config, include_own_sessions: checked === true })
          }
          data-testid="task-event-include-own"
          componentId="tasks.scheduled.event_trigger_include_own"
        />
        <label htmlFor="task-event-include-own" className="cursor-pointer text-sm">
          Also run on this automation&apos;s own sessions
        </label>
      </div>
      {keptEvents.length > 0 && (
        <p className="text-ui text-muted-foreground" data-testid="task-event-kept-events">
          Also runs on {keptEvents.join(", ")}, which this page doesn&apos;t list. Saving keeps
          them.
        </p>
      )}
      {kept.length > 0 && (
        <p className="text-ui text-muted-foreground" data-testid="task-event-kept-filters">
          Also filtered by {kept.join(", ")}, set outside this form. Saving keeps them.
        </p>
      )}
    </div>
  );
}
