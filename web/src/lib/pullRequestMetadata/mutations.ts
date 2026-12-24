// A change a surface made, recorded into the catalog from its host's stamped answer: only the
// fields the answer reports, as the login that made it, ordered by when the call was sent.

import type { PullRequestMetadataCatalog } from "./react";
import type { PullRequestMetadata } from "./types";
import { validLogin } from "./validate";

/** Hears a marked change's answer: what it parsed to, the raw answer, and when it was sent. */
export type MarkedChange<Parsed> = (parsed: Parsed, answer: unknown, sentAt: number) => void;

/** What a marked change's answer came to in the catalog. */
export type MutationOutcome = "recorded" | "unresolved" | "unstamped";

function record(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

/**
 * Record `fields` for `url` from a marked change's `answer`, sent at `sentAt` on this browser's
 * clock. An answer naming no login, or merged as a chosen account, records nothing; one with no
 * stamp at all comes from a host that rolled back, and turns the catalog off for its session.
 */
export function recordMutation(
  catalog: PullRequestMetadataCatalog,
  sessionId: string,
  url: string,
  fields: Partial<PullRequestMetadata>,
  answer: unknown,
  sentAt: number,
): MutationOutcome {
  const stamp = record(record(answer)?.pull_request_metadata);
  const readAt = stamp?.read_at;
  const hostId = stamp?.host_id;
  if (
    typeof readAt !== "number" ||
    !Number.isFinite(readAt) ||
    readAt <= 0 ||
    typeof hostId !== "string" ||
    !hostId
  ) {
    catalog.scheduler.hostRolledBack(sessionId);
    return "unstamped";
  }
  const login = stamp?.login;
  if (!validLogin(login) || stamp?.account === "chosen") return "unresolved";
  let githubHost: string;
  try {
    githubHost = new URL(url).hostname.toLowerCase();
  } catch {
    return "unresolved";
  }
  catalog.client.recordMutationAnswer(
    { sessionId, hostId, githubHost, login },
    url,
    fields,
    readAt,
    sentAt,
  );
  return "recorded";
}
