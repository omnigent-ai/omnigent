// Otto's Activity: everything it did and said behind the scenes, newest first, and
// whether it told the person about each message it got.
//
// Reads go through `listOttoActivity`, which calls the person-only Activity route.

import { authenticatedFetch } from "@/lib/identity";
import { apiErrorFromResponse } from "@/lib/sessionsApi";
import { isInAppPath } from "./ottoApi";

export type ActivityKind = "message_in" | "message_out" | "notice" | "action" | "reminder";

/** Which kinds each Activity filter shows. */
export type ActivityFilter = "all" | "messages" | "notices" | "actions";

export const ACTIVITY_FILTER_KINDS: Record<ActivityFilter, readonly ActivityKind[] | null> = {
  all: null,
  messages: ["message_in", "message_out"],
  notices: ["notice"],
  actions: ["action", "reminder"],
};

/** Whether Otto told the person about something it received, and why or why not. */
export interface ActivityTold {
  status: "told" | "not_told" | "pending";
  reason: string | null;
}

export interface ActivityEntry {
  seq: number;
  id: string;
  atMs: number;
  kind: ActivityKind;
  threadId: string | null;
  /** The session Otto talked with, such as "web-app Lead". */
  counterpart: string | null;
  /** In-app path to the counterpart's session, when there is one. */
  counterpartHref: string | null;
  /** Plain text, never Markdown: it can hold other agents' words. */
  text: string;
  /** The server shortened `text`; the full message is in the counterpart's session. */
  truncated: boolean;
  told: ActivityTold | null;
  /** In-app path to the ticket or session the entry refers to. */
  href: string | null;
}

export interface ActivityPage {
  entries: ActivityEntry[];
  /** Pass as `before` for the next, older page; null on the last page. */
  nextBefore: number | null;
}

/** One row of `GET /v1/assistant/activity`; `told` is on received rows only. */
export interface ActivityEntryWire {
  seq: number;
  id: string;
  /** Unix epoch seconds. */
  at: number;
  kind: ActivityKind;
  thread_id?: string | null;
  counterpart?: { label: string; href?: string | null } | null;
  /** Capped by the server, with `truncated` set when cut. */
  text: string;
  truncated?: boolean;
  told?: { status: ActivityTold["status"]; reason?: string | null } | null;
  href?: string | null;
}

/** `GET /v1/assistant/activity?before=<seq>&limit=<n>&kind=<kind,…>`, newest first. Person-only. */
export interface ActivityPageWire {
  entries: ActivityEntryWire[];
  next_before: number | null;
}

const ACTIVITY_KINDS: readonly ActivityKind[] = [
  "message_in",
  "message_out",
  "notice",
  "action",
  "reminder",
];
const TOLD_STATUSES: readonly ActivityTold["status"][] = ["told", "not_told", "pending"];

function inAppPath(value: string | null | undefined): string | null {
  return value && isInAppPath(value) ? value : null;
}

/** Entries of a kind this client doesn't know are dropped rather than shown half-rendered. */
export function activityPageFromWire(wire: ActivityPageWire): ActivityPage {
  return {
    entries: wire.entries
      .filter((row) => ACTIVITY_KINDS.includes(row.kind))
      .map((row) => ({
        seq: row.seq,
        id: row.id,
        atMs: row.at * 1000,
        kind: row.kind,
        threadId: row.thread_id ?? null,
        counterpart: row.counterpart?.label ?? null,
        counterpartHref: inAppPath(row.counterpart?.href),
        text: row.text,
        truncated: row.truncated === true,
        told:
          row.told && TOLD_STATUSES.includes(row.told.status)
            ? { status: row.told.status, reason: row.told.reason ?? null }
            : null,
        href: inAppPath(row.href),
      })),
    nextBefore: wire.next_before,
  };
}

/** A thread with one counterpart, or a single entry that belongs to no thread. */
export interface ActivityGroup {
  key: string;
  counterpart: string | null;
  counterpartHref: string | null;
  /** Oldest first, so a thread reads top to bottom. */
  entries: ActivityEntry[];
  lastAtMs: number;
}

/** Groups newest-first entries into threads, ordered by each thread's latest entry. */
export function groupActivity(entries: ActivityEntry[]): ActivityGroup[] {
  const groups = new Map<string, ActivityGroup>();
  for (const entry of entries) {
    const key = entry.threadId ? `thread:${entry.threadId}` : `entry:${entry.id}`;
    let group = groups.get(key);
    if (!group) {
      group = {
        key,
        counterpart: entry.counterpart,
        counterpartHref: entry.counterpartHref,
        entries: [],
        lastAtMs: entry.atMs,
      };
      groups.set(key, group);
    }
    group.entries.push(entry);
    group.lastAtMs = Math.max(group.lastAtMs, entry.atMs);
    group.counterpart ??= entry.counterpart;
    group.counterpartHref ??= entry.counterpartHref;
  }
  return [...groups.values()]
    .map((group) => ({ ...group, entries: [...group.entries].sort((a, b) => a.seq - b.seq) }))
    .sort((a, b) => b.lastAtMs - a.lastAtMs);
}

/** One page of the person's Activity, newest first, older than `before` when given. */
export async function listOttoActivity({
  before = null,
  filter = "all",
  limit = 50,
}: {
  before?: number | null;
  filter?: ActivityFilter;
  limit?: number;
} = {}): Promise<ActivityPage> {
  const search = new URLSearchParams({ limit: String(limit) });
  if (before !== null) search.set("before", String(before));
  const kinds = ACTIVITY_FILTER_KINDS[filter];
  if (kinds !== null) search.set("kind", kinds.join(","));
  const res = await authenticatedFetch(`/v1/assistant/activity?${search.toString()}`);
  if (!res.ok) throw await apiErrorFromResponse(res);
  return activityPageFromWire((await res.json()) as ActivityPageWire);
}
