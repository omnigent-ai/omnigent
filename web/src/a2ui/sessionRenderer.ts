import { MessageProcessor, type ActionPayload, type ComponentApi } from "@a2ui/web_core";

import type { A2uiSurfaceIndex } from "@/lib/a2uiSurfaceIndex";

import { omnigentCatalog } from "./catalog";
import { expandedComponentCount, MAX_EXPANDED_COMPONENTS } from "./expandedBudget";

type ActionHandler = (payload: ActionPayload) => void;

/** One processor per session, holding each instance's components and unsent edits. */
export interface SessionRenderer {
  processor: MessageProcessor<ComponentApi>;
  /** Highest revision applied to the processor, per instance. */
  applied: Map<string, number>;
  /** Instances that can't render: rejected messages, an unknown component, or over budget. */
  failed: Set<string>;
  /** Each mounted view's action handler, per instance; the newest one acts. */
  handlers: Map<string, ActionHandler[]>;
}

const renderers = new WeakMap<A2uiSurfaceIndex, SessionRenderer>();

export function rendererFor(index: A2uiSurfaceIndex): SessionRenderer {
  let renderer = renderers.get(index);
  if (!renderer) {
    const handlers = new Map<string, ActionHandler[]>();
    renderer = {
      processor: new MessageProcessor([omnigentCatalog], (payload) =>
        handlers.get(payload.surfaceId)?.at(-1)?.(payload),
      ),
      applied: new Map(),
      failed: new Set(),
      handlers,
    };
    renderers.set(index, renderer);
  }
  return renderer;
}

const SURFACE_MESSAGE_KEYS = [
  "createSurface",
  "updateComponents",
  "updateDataModel",
  "deleteSurface",
];

/**
 * Surfaces are keyed by instance in the processor: one surface id can have several
 * instances in a session (a closed form recreated, a forked copy), each with its own state.
 */
export function withInstanceSurfaceId(message: unknown, instanceId: string): unknown {
  if (message === null || typeof message !== "object") return message;
  const record = message as Record<string, unknown>;
  const rewritten: Record<string, unknown> = { ...record };
  for (const key of SURFACE_MESSAGE_KEYS) {
    const body = record[key];
    if (body !== null && typeof body === "object") {
      rewritten[key] = { ...(body as Record<string, unknown>), surfaceId: instanceId };
    }
  }
  return rewritten;
}

/** Components a batch declares, in createSurface or updateComponents. */
function declaredComponents(messages: readonly unknown[]): unknown[] {
  return messages.flatMap((message) => {
    const record = message as Record<string, { components?: unknown } | undefined> | null;
    return ["createSurface", "updateComponents"].flatMap((key) => {
      const components = record?.[key]?.components;
      return Array.isArray(components) ? components : [];
    });
  });
}

/** Function calls nested through each other's args, and per batch: the server's limits. */
const MAX_FUNCTION_CALL_DEPTH = 8;
const MAX_BATCH_FUNCTION_CALLS = 1000;

/**
 * Whether one revision's messages nest function calls past the cap, or hold more than the
 * batch limit, counted as the server counts them: any object with `@call` is a call, and only
 * what sits under its `args` is one level deeper. Iterative, so a hostile depth can't
 * overflow the stack.
 */
function exceedsCallLimits(messages: readonly unknown[]): boolean {
  let calls = 0;
  const pending: [unknown, number][] = [[messages, 0]];
  while (pending.length > 0) {
    const [value, depth] = pending.pop()!;
    if (Array.isArray(value)) {
      for (const item of value) pending.push([item, depth]);
      continue;
    }
    if (value === null || typeof value !== "object") continue;
    let inner = depth;
    if ("@call" in value) {
      calls += 1;
      inner = depth + 1;
      if (inner > MAX_FUNCTION_CALL_DEPTH || calls > MAX_BATCH_FUNCTION_CALLS) return true;
    }
    for (const [key, child] of Object.entries(value)) {
      pending.push([child, key === "args" ? inner : depth]);
    }
  }
  return false;
}

// DateTimeInput values are wall-clock times in the user's zone, never offset, and only an
// uppercase T separates date and time, as on the server.
const TIME_OFFSET = /(?:[Zz]|[+-]\d{2}(?::?\d{2})?)$/;
const LOWERCASE_SEPARATOR = /^\d{4}-\d{2}-\d{2}t/;

/** Whether a literal date, time or date-time string isn't a local wall-clock time. */
function breaksWallClockRule(value: unknown): boolean {
  if (typeof value !== "string") return false;
  if (LOWERCASE_SEPARATOR.test(value)) return true;
  const separator = value.indexOf("T");
  if (separator < 0 && !value.includes(":")) return false; // a bare date has no time to offset
  return TIME_OFFSET.test(separator < 0 ? value : value.slice(separator + 1));
}

/**
 * Whether a batch breaks a rule the processor doesn't enforce but the server does: a
 * component the catalog doesn't define (the processor would draw nothing for it), or a
 * DateTimeInput value, min or max that isn't a local wall-clock time.
 */
function breaksHostRules(messages: readonly unknown[]): boolean {
  return declaredComponents(messages).some((component) => {
    const record = (component ?? {}) as Record<string, unknown>;
    if (typeof record.component !== "string") return false;
    if (!omnigentCatalog.components.has(record.component)) return true;
    return (
      record.component === "DateTimeInput" &&
      ["value", "min", "max"].some((key) => breaksWallClockRule(record[key]))
    );
  });
}

/**
 * Adds a mounted view's action handler for the instance; returns its removal. A view
 * that unmounts takes only its own handler away, so another view of the instance acts.
 */
export function addActionHandler(
  renderer: SessionRenderer,
  instanceId: string,
  handler: ActionHandler,
): () => void {
  renderer.handlers.set(instanceId, [...(renderer.handlers.get(instanceId) ?? []), handler]);
  return () => {
    const remaining = (renderer.handlers.get(instanceId) ?? []).filter(
      (entry) => entry !== handler,
    );
    if (remaining.length > 0) renderer.handlers.set(instanceId, remaining);
    else renderer.handlers.delete(instanceId);
  };
}

/** Marks the instance failed when it renders more components than the budget allows. */
function exceedsBudget(renderer: SessionRenderer, instanceId: string): boolean {
  const surface = renderer.processor.getSurface(instanceId);
  if (!surface || expandedComponentCount(surface) <= MAX_EXPANDED_COMPONENTS) return false;
  renderer.failed.add(instanceId);
  return true;
}

/**
 * Checks the budget after each data-model change, such as a user's input, before the
 * renderer expands it. Calls `onExceeded` once the instance fails; returns the unsubscribe.
 */
export function watchExpandedBudget(
  renderer: SessionRenderer,
  instanceId: string,
  onExceeded: () => void,
): () => void {
  const surface = renderer.processor.getSurface(instanceId);
  if (!surface) return () => {};
  const subscription = surface.dataModel.subscribe("/", () => {
    if (!renderer.failed.has(instanceId) && exceedsBudget(renderer, instanceId)) onExceeded();
  });
  return () => subscription.unsubscribe();
}

/**
 * Applies the instance's new contiguous revisions once; earlier ones and local edits stay.
 * Returns true when the instance newly failed to process.
 */
export function syncInstance(
  renderer: SessionRenderer,
  index: A2uiSurfaceIndex,
  instanceId: string,
): boolean {
  if (renderer.failed.has(instanceId)) return false;
  const from = renderer.applied.get(instanceId) ?? 0;
  const { batches, through } = index.pendingBatches(instanceId, from);
  if (through === from) return false;
  const messages = batches.flat();
  // The server limits calls per batch, and each revision is one batch.
  if (breaksHostRules(messages) || batches.some(exceedsCallLimits)) {
    renderer.failed.add(instanceId);
    return true;
  }
  try {
    renderer.processor.processMessages(
      messages.map((message) => withInstanceSurfaceId(message, instanceId)) as never,
    );
    renderer.applied.set(instanceId, through);
    return exceedsBudget(renderer, instanceId);
  } catch {
    renderer.failed.add(instanceId);
    return true;
  }
}
