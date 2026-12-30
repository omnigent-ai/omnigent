// A stateful fake suggestion server at the `authenticatedFetch` boundary, mirroring the real batch semantics for the Inbox tests.
import { vi } from "vitest";

import type { Suggestion } from "@/lib/proactiveInbox";

export type FakeSuggestionRecord = Suggestion & { resolutionAction?: number };

export interface FakeSuggestionRequest {
  method: string;
  url: string;
  body?: Record<string, unknown>;
}

type FakeSuggestionResponse = Response;
type AuthedFetch = (input: RequestInfo | URL, init?: RequestInit) => Promise<Response>;

export function fakeSuggestionServer(
  records: Suggestion[],
  authedFetch: AuthedFetch,
  options: { pageSize?: number; markReadLimit?: number } = {},
) {
  const state = new Map<string, FakeSuggestionRecord>(
    records.map((record) => [record.id, { ...record }]),
  );
  const patches: { id: string; body: Record<string, unknown> }[] = [];
  const requests: FakeSuggestionRequest[] = [];
  const answers: { sessionId: string; id: string; body: Record<string, unknown> }[] = [];
  /** What the next answer meets: its session's host away, or a refusal. */
  const nextAnswer: { delivery: string; refusal: string | null } = {
    delivery: "sent",
    refusal: null,
  };
  const failures = { list: 0, patch: 0, markReadFailAfter: null as number | null };
  /** Simulate an older replica rejecting the `dismiss` field with a 422. */
  const dismissRejected = { value: false };
  let holdingList = false;
  let listHoldsLeft = 0;
  let holdingPatch = false;
  let patchHoldsLeft = 0;
  let holdingMarkRead = false;
  const heldLists: (() => void)[] = [];
  const heldPatches: (() => void)[] = [];
  const heldMarkReads: (() => void)[] = [];
  const pageSize = options.pageSize ?? 50;
  const markReadLimit = options.markReadLimit ?? 100;
  const unreadTotal = () =>
    [...state.values()].filter((record) => record.status === "unread").length;

  // Every record in keyset position, newest first, whatever its status: a
  // cursor names an immutable (createdAt, id) position, so a batch that
  // closes the cursor item does not reset the pagination.
  const ordered = () =>
    [...state.values()].sort(
      (a, b) => b.createdAt - a.createdAt || (a.id < b.id ? 1 : a.id > b.id ? -1 : 0),
    );
  const cursorKey = (record: FakeSuggestionRecord) => `${record.createdAt}:${record.id}`;
  // A cursor names an immutable (createdAt, id) position and is compared as
  // a key, whether or not the named row still exists: the walk covers rows
  // strictly older than `after` (the first key below it) and rows strictly
  // newer than `newer_than` (everything above the first key at or below it).
  const cursorBounds = (cursor: string, all: FakeSuggestionRecord[]) => {
    const separator = cursor.indexOf(":");
    const createdAt = Number(cursor.slice(0, separator));
    const id = cursor.slice(separator + 1);
    // A cursor at or past the oldest row leaves nothing below it.
    const firstIndex = (matches: (record: FakeSuggestionRecord) => boolean) => {
      const index = all.findIndex(matches);
      return index === -1 ? all.length : index;
    };
    return {
      begin: firstIndex(
        (record) =>
          record.createdAt < createdAt || (record.createdAt === createdAt && record.id < id),
      ),
      endExclusive: firstIndex(
        (record) =>
          record.createdAt < createdAt || (record.createdAt === createdAt && record.id <= id),
      ),
    };
  };

  const wireItem = (record: FakeSuggestionRecord) => ({
    id: record.id,
    kind: record.kind,
    title: record.title,
    body_md: record.bodyMd,
    links: record.links,
    actions: record.actions,
    media: record.media,
    source_session_id: record.sourceSessionId,
    agent_id: record.agentId,
    status: record.status,
    resolution: record.resolution,
    created_at: record.createdAt,
  });

  const respond = (body: unknown, status = 200): FakeSuggestionResponse =>
    ({ ok: status === 200, status, json: async () => body }) as FakeSuggestionResponse;

  const listPage = (url: URL): FakeSuggestionResponse => {
    const wanted = url.searchParams.getAll("status");
    const statuses = wanted.length > 0 ? wanted : ["unread", "read"];
    const after = url.searchParams.get("after");
    const all = ordered();
    const start = after === null ? 0 : cursorBounds(after, all).begin;
    const remaining = all.slice(start).filter((record) => statuses.includes(record.status));
    const data = remaining.slice(0, pageSize);
    const nextCursor = remaining.length > pageSize ? cursorKey(data[data.length - 1]) : null;
    return respond({
      data: data.map(wireItem),
      next_cursor: nextCursor,
      unread_count: Math.min(unreadTotal(), 100),
      unread_count_capped: unreadTotal() >= 100,
    });
  };

  const patchItem = (id: string, body: Record<string, unknown>): FakeSuggestionResponse => {
    const record = state.get(id);
    if (!record) throw new Error(`no such suggestion ${id}`);
    if (typeof body.status === "string") {
      // A late read mark can't reopen a closed item.
      if (["unread", "read"].includes(record.status)) {
        record.status = body.status as Suggestion["status"];
      }
    } else {
      const resolution = String(body.resolution);
      record.status =
        resolution === "none"
          ? "read"
          : resolution === "action_taken" || resolution === "already_done"
            ? "done"
            : "dismissed";
      record.resolution = resolution as Suggestion["resolution"];
      if (resolution === "action_taken") {
        record.resolutionAction = Number(body.resolution_action);
      }
    }
    patches.push({ id, body });
    return respond({
      ...wireItem(record),
      unread_count: Math.min(unreadTotal(), 100),
      unread_count_capped: unreadTotal() >= 100,
    });
  };

  const answerItem = (url: URL, body: Record<string, unknown>): FakeSuggestionResponse => {
    const [sessionId, , id] = url.pathname.split("/").slice(-4);
    answers.push({ sessionId, id, body });
    const { delivery, refusal } = nextAnswer;
    if (refusal !== null) {
      nextAnswer.refusal = null;
      return respond({ error: { code: "conflict", message: refusal } }, 409);
    }
    const record = state.get(id)!;
    record.status = body.dismissed === true ? "dismissed" : "done";
    record.resolution = body.dismissed === true ? "not_now" : "answered";
    return respond({
      ...wireItem(record),
      delivery,
      unread_count: Math.min(unreadTotal(), 100),
      unread_count_capped: unreadTotal() >= 100,
    });
  };

  const markReadBatch = (body: Record<string, unknown>): FakeSuggestionResponse => {
    const dismiss = body.dismiss === true;
    const all = ordered();
    const after = typeof body.after === "string" ? body.after : null;
    const newerThan = typeof body.newer_than === "string" ? body.newer_than : null;
    // Dismiss scans the bounded history range; mark-read scans unread rows.
    // Both bounds are positions in the immutable newest-first ordering: the
    // walk covers rows strictly older than the `after` cursor and strictly
    // newer than the `newer_than` bound, then limits. The dismiss walk
    // advances over closed rows too, so a sparse page costs more batches.
    const begin = after === null ? 0 : cursorBounds(after, all).begin;
    const endExclusive =
      newerThan === null ? all.length : cursorBounds(newerThan, all).endExclusive;
    const candidates = dismiss
      ? all.slice(begin, endExclusive)
      : all.slice(begin, endExclusive).filter((record) => record.status === "unread");
    const rows = candidates.slice(0, markReadLimit + 1);
    const read = rows.slice(0, markReadLimit);
    const agentId = typeof body.agent_id === "string" ? body.agent_id : null;
    const ids: string[] = [];
    for (const record of read) {
      // The write re-checks each item's status: an item resolved meanwhile
      // keeps its resolution, and only changed ids are reported.
      if (!["unread", "read"].includes(record.status)) continue;
      if (agentId !== null && record.agentId !== agentId) continue;
      if (dismiss) {
        record.status = "dismissed";
        record.resolution = "not_now";
      } else if (record.status === "unread") {
        record.status = "read";
      } else {
        continue;
      }
      ids.push(record.id);
    }
    const nextCursor = rows.length > markReadLimit ? cursorKey(read[read.length - 1]) : null;
    // Production sets first_cursor only on a dismiss walk that starts at
    // the newest.
    const firstCursor = dismiss && after === null && rows.length > 0 ? cursorKey(rows[0]) : null;
    return respond({
      marked_ids: ids,
      next_cursor: nextCursor,
      first_cursor: firstCursor,
      unread_count: Math.min(unreadTotal(), 100),
      unread_count_capped: unreadTotal() >= 100,
    });
  };

  vi.mocked(authedFetch).mockImplementation(async (input, init) => {
    const url = new URL(String(input), "http://localhost");
    const method = (init?.method ?? "GET").toUpperCase();
    const body =
      init?.body === undefined ? {} : (JSON.parse(String(init.body)) as Record<string, unknown>);
    if (method === "GET") {
      requests.push({ method, url: `${url.pathname}${url.search}` });
      if (failures.list > 0) {
        failures.list -= 1;
        throw new Error("listing failed");
      }
      if (holdingList) {
        listHoldsLeft -= 1;
        if (listHoldsLeft <= 0) holdingList = false;
        return new Promise((resolve, reject) => {
          heldLists.push(() => {
            // The fault is evaluated on release, so a test can hold a
            // request first and arm the failure while it waits.
            if (failures.list > 0) {
              failures.list -= 1;
              reject(new Error("listing failed"));
              return;
            }
            resolve(listPage(url));
          });
        });
      }
      return listPage(url);
    }
    if (url.pathname.endsWith("/answer")) return answerItem(url, body);
    if (url.pathname.endsWith("/inbox/items/mark-read")) {
      requests.push({ method, url: url.pathname, body });
      if (dismissRejected.value && body.dismiss === true) {
        // FastAPI's extra-field validation body for `extra="forbid"`.
        return respond(
          {
            detail: [
              {
                type: "extra_forbidden",
                loc: ["body", "dismiss"],
                msg: "Extra inputs are not permitted",
              },
            ],
          },
          422,
        );
      }
      if (failures.markReadFailAfter !== null) {
        // Let the first N batches succeed, then fail one, so a run must
        // reconcile the batches that already applied.
        if (failures.markReadFailAfter === 0) {
          failures.markReadFailAfter = null;
          throw new Error("mark-read failed");
        }
        failures.markReadFailAfter -= 1;
      }
      if (holdingMarkRead) {
        return new Promise((resolve) => {
          heldMarkReads.push(() => {
            resolve(markReadBatch(body));
          });
        });
      }
      return markReadBatch(body);
    }
    const id = url.pathname.split("/").pop() ?? "";
    requests.push({ method, url: url.pathname, body });
    if (failures.patch > 0) {
      failures.patch -= 1;
      throw new Error("patch failed");
    }
    if (holdingPatch) {
      patchHoldsLeft -= 1;
      if (patchHoldsLeft <= 0) holdingPatch = false;
      return new Promise((resolve, reject) => {
        heldPatches.push(() => {
          if (failures.patch > 0) {
            failures.patch -= 1;
            reject(new Error("patch failed"));
            return;
          }
          resolve(patchItem(id, body));
        });
      });
    }
    return patchItem(id, body);
  });

  return {
    answers,
    nextAnswer,
    state,
    patches,
    requests,
    failures,
    get heldListCount() {
      return heldLists.length;
    },
    get heldPatchCount() {
      return heldPatches.length;
    },
    /** Hold exactly the next list call; later ones answer right away. */
    holdNextList() {
      holdingList = true;
      listHoldsLeft = 1;
    },
    /** Let the first `count` mark-read batches succeed, then fail one. */
    failMarkReadAfter(count: number) {
      failures.markReadFailAfter = count;
    },
    /** Make every dismiss batch answer 422 like an older replica, until
        this page session stops sending them. */
    rejectDismissBatch() {
      dismissRejected.value = true;
    },
    /** Answer every held list call from the state at release time. */
    releaseHeldLists() {
      while (heldLists.length > 0) heldLists.shift()!();
    },
    /** Hold exactly the next PATCH call; later ones commit right away. */
    holdNextPatch() {
      holdingPatch = true;
      patchHoldsLeft = 1;
    },
    /** Commit every held PATCH. */
    releaseHeldPatches() {
      while (heldPatches.length > 0) heldPatches.shift()!();
    },
    /** Hold every mark-read call until `releaseHeldMarkReads`. */
    holdMarkReads() {
      holdingMarkRead = true;
    },
    releaseHeldMarkReads() {
      holdingMarkRead = false;
      while (heldMarkReads.length > 0) heldMarkReads.shift()!();
    },
  };
}
