import { type QueryClient, useQuery } from "@tanstack/react-query";

import { getSessionSlim } from "@/lib/sessionsApi";
import type { Session } from "@/lib/types";

/** Set by the server on a Lead it rolled over, naming the Lead that replaced it. */
export const SUCCESSOR_LABEL_KEY = "omnigent.project.successor_session";
/** The composer's placeholder on a rolled-over Lead, whose turns no longer reach anyone. */
export const ROLLED_OVER_REASON = "This Lead was rolled over. Continue in the current Lead.";
// Rollovers are rare; a longer chain resolves the rest of the way on the next hop's page.
const MAX_SUCCESSOR_HOPS = 10;

type Labelled = { labels?: Record<string, string | null> | null } | null | undefined;

/** The session that replaced *session* in a Lead rollover, or `null`. */
export function successorOf(session: Labelled): string | null {
  const successor = session?.labels?.[SUCCESSOR_LABEL_KEY];
  return typeof successor === "string" && successor !== "" ? successor : null;
}

/**
 * Follow successor labels from *start* to the Lead that hasn't been rolled over.
 * A Lead that can't be read ends the walk: it's still the newest one named.
 */
export async function resolveCurrentLead(
  start: string,
  readSession: (sessionId: string) => Promise<Labelled> = getSessionSlim,
): Promise<string> {
  const seen = new Set([start]);
  let current = start;
  for (let hop = 0; hop < MAX_SUCCESSOR_HOPS; hop++) {
    let next: string | null;
    try {
      // oxlint-disable-next-line no-await-in-loop -- Each hop names the next.
      next = successorOf(await readSession(current));
    } catch {
      return current;
    }
    if (next === null || seen.has(next)) return current;
    seen.add(next);
    current = next;
  }
  return current;
}

/** The current Lead for a rolled-over Lead session, or `null` when it wasn't rolled over. */
export function useCurrentLead(session: Labelled): string | null {
  const successor = successorOf(session);
  const { data } = useQuery({
    queryKey: ["current-lead", successor],
    queryFn: () => resolveCurrentLead(successor as string),
    enabled: successor !== null,
    staleTime: 60_000,
  });
  return successor === null ? null : (data ?? successor);
}

/**
 * Copy a streamed row's successor label into that session's snapshot. Nothing
 * else refreshes an open session's labels, so a page open during a rollover
 * would otherwise keep showing the old Lead as current.
 */
export function applyStreamedSuccessor(
  queryClient: QueryClient,
  row: { id: string } & NonNullable<Labelled>,
): void {
  const successor = successorOf(row);
  if (successor === null) return;
  queryClient.setQueryData<Session>(["session", row.id], (old) =>
    old && successorOf(old) !== successor
      ? { ...old, labels: { ...old.labels, [SUCCESSOR_LABEL_KEY]: successor } }
      : old,
  );
}
