// Event triggers for automations: the `trigger_config` an automation runs on instead of
// a schedule. Keep the event list in sync with `OmnigentEventType` in
// omnigent/server/scheduled/session_triggers.py.

export const OMNIGENT_SESSION_EVENTS = [
  "turn.completed",
  "turn.failed",
  "input.requested",
  "input.resolved",
  "comment.created",
  "session.created",
  "session.renamed",
  "session.archived",
  "session.unarchived",
] as const;

export const OMNIGENT_TICKET_EVENTS = [
  "ticket.created",
  "ticket.updated",
  "ticket.ask",
  "ticket.comment",
] as const;

export type OmnigentEventType =
  (typeof OMNIGENT_SESSION_EVENTS)[number] | (typeof OMNIGENT_TICKET_EVENTS)[number];

export const OMNIGENT_EVENT_LABELS: Record<OmnigentEventType, string> = {
  "turn.completed": "Turn completed",
  "turn.failed": "Turn failed",
  "input.requested": "Approval or question waiting",
  "input.resolved": "Approval or question answered",
  "comment.created": "Comment added",
  "session.created": "Session created",
  "session.renamed": "Session renamed",
  "session.archived": "Session archived",
  "session.unarchived": "Session unarchived",
  "ticket.created": "Ticket created",
  "ticket.updated": "Ticket updated",
  "ticket.ask": "Ticket asks for input",
  "ticket.comment": "Ticket comment added",
};

// Events the server delivers even for a muted session.
export const UNMUTABLE_OMNIGENT_EVENTS: ReadonlySet<OmnigentEventType> = new Set([
  "input.requested",
  "turn.failed",
  "ticket.ask",
]);

/**
 * An `omnigent` trigger as the server stores it. The form edits `events`,
 * `title_contains` and `include_own_sessions`; any other filter, such as one an
 * agent set with `sys_scheduled_task_create`, is kept as it is.
 */
export interface OmnigentEventTriggerConfig {
  provider: "omnigent";
  // May hold events a newer server added, which the form keeps without offering them.
  events: string[];
  title_contains?: string;
  include_own_sessions?: boolean;
  [filter: string]: unknown;
}

// Filters the form shows; the others are listed as kept.
const FORM_KEYS = new Set(["provider", "events", "title_contains", "include_own_sessions"]);

const EVENT_ORDER: readonly string[] = [...OMNIGENT_SESSION_EVENTS, ...OMNIGENT_TICKET_EVENTS];

export function emptyOmnigentEventTrigger(): OmnigentEventTriggerConfig {
  return { provider: "omnigent", events: [] };
}

/** The task's event trigger, or `null` for a task without one or with another provider's. */
export function omnigentEventTriggerFromWire(value: unknown): OmnigentEventTriggerConfig | null {
  if (value === null || typeof value !== "object" || Array.isArray(value)) return null;
  const config = value as Record<string, unknown>;
  if (config.provider !== "omnigent" || !Array.isArray(config.events)) return null;
  return {
    ...config,
    provider: "omnigent",
    events: config.events.filter((event): event is string => typeof event === "string"),
  };
}

/** The filters set outside the form, e.g. `agent_ids`, which saving keeps. */
export function keptOmnigentEventFilters(config: OmnigentEventTriggerConfig): string[] {
  return Object.keys(config)
    .filter((key) => !FORM_KEYS.has(key) && config[key] !== undefined && config[key] !== null)
    .sort();
}

/** Saved events this client doesn't offer, e.g. ones a newer server added; saving keeps them. */
export function keptOmnigentEvents(config: OmnigentEventTriggerConfig): string[] {
  return config.events.filter((event) => !EVENT_ORDER.includes(event));
}

/**
 * The config to save: offered events in list order, then any others, and no blank title
 * filter. A title is kept as typed, since the server matches its spaces too.
 */
export function normalizeOmnigentEventTrigger(
  config: OmnigentEventTriggerConfig,
): OmnigentEventTriggerConfig {
  const { title_contains: title, include_own_sessions: includeOwn, ...rest } = config;
  return {
    ...rest,
    provider: "omnigent",
    events: [
      ...EVENT_ORDER.filter((event) => config.events.includes(event)),
      ...[...new Set(keptOmnigentEvents(config))].sort(),
    ],
    ...(title !== undefined && title.trim() !== "" ? { title_contains: title } : {}),
    ...(includeOwn ? { include_own_sessions: true } : {}),
  };
}

export function sameOmnigentEventTrigger(
  left: OmnigentEventTriggerConfig,
  right: OmnigentEventTriggerConfig,
): boolean {
  // A saved blank title still filters, so only an absent or empty one counts as none.
  const canonical = (config: OmnigentEventTriggerConfig) => {
    const normalized: Record<string, unknown> = {
      ...normalizeOmnigentEventTrigger(config),
      title_contains: config.title_contains || undefined,
    };
    return JSON.stringify(
      Object.keys(normalized)
        .sort()
        .map((key) => [key, normalized[key]]),
    );
  };
  return canonical(left) === canonical(right);
}

/** One line for the automation's list row and page, e.g. "Runs on Turn completed, Turn failed". */
export function describeOmnigentEventTrigger(config: OmnigentEventTriggerConfig): string {
  const labels = normalizeOmnigentEventTrigger(config).events.map(
    (event) => OMNIGENT_EVENT_LABELS[event as OmnigentEventType] ?? event,
  );
  if (labels.length === 0) return "Runs on Omnigent events";
  const shown = labels.slice(0, 2).join(", ");
  return labels.length > 2 ? `Runs on ${shown} +${labels.length - 2} more` : `Runs on ${shown}`;
}
