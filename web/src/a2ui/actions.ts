import { authenticatedFetch } from "@/lib/identity";
import { randomUUID } from "@/lib/randomUUID";

/** How long one POST attempt may take before it is treated as a network failure. */
export const ACTION_TIMEOUT_MS = 30_000;

class ActionTimeout extends Error {}

/** The contract's MAX_ACTION_BYTES: compact UTF-8 JSON of an action's `context`. */
export const MAX_ACTION_CONTEXT_BYTES = 12 * 1024;

export interface ActionRequest {
  revision: number;
  componentId: string;
  name: string;
  context: Record<string, unknown>;
}

export type ActionConflictCode = "STALE_REVISION" | "CONSUMED" | "CLOSED";

export type ActionResult =
  | { kind: "accepted" }
  | { kind: "conflict"; code: ActionConflictCode }
  | { kind: "forbidden" }
  /** The server refused the action (413, 422 or another error); the user can retry. */
  | { kind: "rejected"; message: string }
  | { kind: "network"; message: string };

const CONFLICT_CODES = new Set<string>(["STALE_REVISION", "CONSUMED", "CLOSED"]);

export function contextByteLength(context: Record<string, unknown>): number {
  return new TextEncoder().encode(JSON.stringify(context)).length;
}

/**
 * POSTs one user action on a surface instance. A network failure is retried once
 * with the same `action_id`, which the server answers with the original receipt.
 */
export async function submitAction(
  sessionId: string,
  instanceId: string,
  request: ActionRequest,
): Promise<ActionResult> {
  if (contextByteLength(request.context) > MAX_ACTION_CONTEXT_BYTES) {
    return { kind: "rejected", message: "the submitted values are larger than 12 KB." };
  }
  const url = `/v1/sessions/${encodeURIComponent(sessionId)}/a2ui/surfaces/${encodeURIComponent(instanceId)}/actions`;
  const body = JSON.stringify({
    action_id: randomUUID().replace(/-/g, ""),
    revision: request.revision,
    component_id: request.componentId,
    name: request.name,
    context: request.context,
  });
  // One attempt covers the response body too: a body that stalls after its headers times out.
  const attempt = async (): Promise<ActionResult> => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    const timeout = new Promise<never>((_resolve, reject) => {
      timer = setTimeout(() => {
        reject(new ActionTimeout());
        controller.abort();
      }, ACTION_TIMEOUT_MS);
    });
    const exchange = authenticatedFetch(url, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body,
      signal: controller.signal,
      // A 429 comes back as a rejected action the user can send again.
      retryRateLimited: false,
    }).then(readActionResponse);
    // When the timeout wins, the aborted exchange still rejects later; nothing waits on it.
    exchange.catch(() => {});
    try {
      return await Promise.race([exchange, timeout]);
    } finally {
      clearTimeout(timer);
    }
  };
  try {
    return await attempt();
  } catch {
    try {
      return await attempt();
    } catch (error) {
      if (error instanceof ActionTimeout) {
        return { kind: "network", message: "the server didn't answer within 30 seconds." };
      }
      return { kind: "network", message: error instanceof Error ? error.message : String(error) };
    }
  }
}

async function readActionResponse(response: Response): Promise<ActionResult> {
  const text = await response.text();
  let body: Record<string, unknown> | null = null;
  try {
    body = JSON.parse(text) as Record<string, unknown> | null;
  } catch {
    // A body that isn't JSON leaves only the status to go on.
  }
  if (response.ok) return { kind: "accepted" };
  const error = (body?.error ?? null) as Record<string, unknown> | null;
  const code = typeof error?.code === "string" ? error.code : "";
  // A policy refusing this action leaves the form usable; any other 403 is the viewer's access.
  if (response.status === 403 && code !== "POLICY_DENIED") return { kind: "forbidden" };
  if (response.status === 409 && CONFLICT_CODES.has(code)) {
    return { kind: "conflict", code: code as ActionConflictCode };
  }
  const message = typeof error?.message === "string" && error.message ? error.message : "";
  return { kind: "rejected", message: message || `the server answered ${response.status}.` };
}
