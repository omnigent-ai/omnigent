// The host's reads of a bound Factory project's tickets, for a space's `tickets.v1.*` calls. The
// viewer's own login makes the reads, and the results are the bounded overview shape only. Identical
// reads of one project share a result for a few seconds, so a polling page costs one read per window.

import { stageOutcome } from "@/lib/factoryStages";
import {
  getFactorySettings,
  getTicketSummary,
  listProjectTickets,
  type Ticket,
  type TicketLabel,
} from "@/lib/factoryApi";
import { ASSIGNEE_LABEL, apiRoleId } from "@/projectHome/factoryTicketLabels";
import { getProject } from "@/lib/projectsApi";
import { ApiError } from "@/lib/sessionsApi";
import { SpaceApiError } from "../api/spaceApi";
import type { SpaceTicketRequest } from "./spaceBridge";
import type {
  SpaceTicket,
  SpaceTicketAssignee,
  SpaceTicketStage,
  SpaceTicketSummary,
} from "../sdk/spaceProtocol";

/** How long a finished read answers identical calls for, counted from when it finished. */
export const TICKET_READ_WINDOW_MS = 5_000;

/** The project a space's ticket reads are for, and the signed-in viewer whose ownership they report. */
export interface SpaceTicketScope {
  projectId: string;
  /** The viewer's Factory user id, or null while unknown. Never sent to the frame. */
  viewerId: string | null;
}

export interface SpaceTicketReader {
  read: (
    scope: SpaceTicketScope,
    request: SpaceTicketRequest,
    signal: AbortSignal,
  ) => Promise<unknown>;
}

/** Owner keys of one project, assigned in first-seen order. */
type OwnerKeys = Map<string, string>;

/**
 * A reader for one mount. A read that is still running is shared with identical calls; a read that
 * failed is not kept, so the next call tries again. Owner keys are kept per project for this
 * reader's life, so a key names the same owner across pages and reads until the space reloads.
 */
export function createSpaceTicketReader(now: () => number = Date.now): SpaceTicketReader {
  // `finishedAt` is null while the read runs, so a slow read is shared however long it takes.
  const reads = new Map<string, { finishedAt: number | null; result: Promise<unknown> }>();
  const ownerKeysByProject = new Map<string, OwnerKeys>();
  return {
    read({ projectId, viewerId }, request, signal) {
      const current = now();
      for (const [key, read] of reads) {
        if (read.finishedAt !== null && current - read.finishedAt >= TICKET_READ_WINDOW_MS) {
          reads.delete(key);
        }
      }
      const key = JSON.stringify([projectId, viewerId, request]);
      let read = reads.get(key);
      if (read === undefined) {
        let ownerKeys = ownerKeysByProject.get(projectId);
        if (ownerKeys === undefined) {
          ownerKeys = new Map();
          ownerKeysByProject.set(projectId, ownerKeys);
        }
        const started: { finishedAt: number | null; result: Promise<unknown> } = {
          finishedAt: null,
          result: loadTickets({ projectId, viewerId }, request, ownerKeys),
        };
        read = started;
        reads.set(key, started);
        // A failed read is dropped; the callers still receive its rejection below.
        started.result.then(
          () => {
            started.finishedAt = now();
          },
          () => {
            if (reads.get(key) === started) reads.delete(key);
          },
        );
      }
      return untilAborted(read.result, signal);
    },
  };
}

async function loadTickets(
  scope: SpaceTicketScope,
  request: SpaceTicketRequest,
  ownerKeys: OwnerKeys,
): Promise<unknown> {
  try {
    if (request.kind === "summary") return await loadSummary(scope.projectId);
    const page = await listProjectTickets(scope.projectId, {
      stageId: request.stageId,
      after: request.cursor ?? null,
      limit: request.limit,
    });
    return {
      items: page.data.map((ticket) => toSpaceTicket(ticket, scope.viewerId, ownerKeys)),
      nextCursor: page.next_cursor ?? null,
    };
  } catch (error) {
    throw toSpaceApiError(error);
  }
}

async function loadSummary(projectId: string): Promise<SpaceTicketSummary> {
  const [settings, summary] = await Promise.all([
    getFactorySettings(projectId),
    getTicketSummary(projectId, {}),
  ]);
  const counts = new Map(summary.stages.map((stage) => [stage.id, stage]));
  const stages = settings.stages.stages.map((stage): SpaceTicketStage => {
    const count = counts.get(stage.id);
    return {
      id: stage.id,
      name: stage.name,
      outcome: stageOutcome(settings.stages.stages, stage),
      count: count?.count ?? null,
      more: count?.more ?? false,
    };
  });
  return { stages };
}

/**
 * The assignee as the board shows it: a role, named by its label. A label with no role id is free
 * text, which may be a person's email, so it is not shared. A retired role still counts as assigned.
 */
function assigneeOf(labels: readonly TicketLabel[]): SpaceTicketAssignee | null {
  const label = labels.find(
    (candidate) =>
      candidate.key === ASSIGNEE_LABEL &&
      candidate.identity_id !== undefined &&
      candidate.identity_id !== "" &&
      candidate.removed !== true &&
      candidate.value.trim() !== "",
  );
  if (!label?.identity_id) return null;
  return { id: apiRoleId(label.identity_id), name: label.value.trim() };
}

/** A key for one owner id, stable for this reader's life; the id itself never leaves the host. */
function ownerKeyFor(ownerKeys: OwnerKeys, ownerId: string): string {
  let key = ownerKeys.get(ownerId);
  if (key === undefined) {
    key = `owner-${ownerKeys.size + 1}`;
    ownerKeys.set(ownerId, key);
  }
  return key;
}

function toSpaceTicket(ticket: Ticket, viewerId: string | null, ownerKeys: OwnerKeys): SpaceTicket {
  const ownerId = ticket.owner_id ?? null;
  return {
    id: ticket.id,
    number: ticket.number ?? null,
    title: ticket.title,
    stageId: ticket.stage_id,
    needsInput: ticket.ask !== null && ticket.ask !== undefined,
    updatedAt: ticket.updated_at,
    assignee: assigneeOf(ticket.labels),
    ownedByViewer: viewerId !== null && viewerId !== "" && ownerId === viewerId,
    ownerKey: ownerId === null || ownerId === "" ? null : ownerKeyFor(ownerKeys, ownerId),
  };
}

/**
 * The name of a project the viewer owns or has a Factory share of. The server answers 404 for a
 * project the viewer cannot see, so the status tells the caller which case it is.
 */
export async function lookupTicketProjectName(
  projectId: string,
  signal?: AbortSignal,
): Promise<string> {
  let project: unknown;
  try {
    project = await getProject(projectId, signal);
  } catch (error) {
    throw toSpaceApiError(error);
  }
  // Only that project's own record names it; anything else is an answer the host can't trust.
  const { id, name } = (project ?? {}) as { id?: unknown; name?: unknown };
  if (id !== projectId || typeof name !== "string" || name === "") {
    throw toSpaceApiError(new ApiError("The server sent an unexpected project.", 502, null));
  }
  return name;
}

/** Passes the server's status and code on through the bridge's usual mapping; network errors pass as-is. */
export function toSpaceApiError(error: unknown): unknown {
  if (error instanceof ApiError && !(error instanceof SpaceApiError)) {
    return new SpaceApiError({ status: error.status, code: error.code, message: error.message });
  }
  return error;
}

function abortError(): DOMException {
  return new DOMException("The call was cancelled.", "AbortError");
}

/** Settles like `promise` unless `signal` aborts first; the shared read itself keeps running. */
function untilAborted<T>(promise: Promise<T>, signal: AbortSignal): Promise<T> {
  if (signal.aborted) return Promise.reject(abortError());
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => reject(abortError());
    signal.addEventListener("abort", onAbort, { once: true });
    promise.then(resolve, reject).finally(() => signal.removeEventListener("abort", onAbort));
  });
}
