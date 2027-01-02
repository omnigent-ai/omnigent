// What a host's `GetPullRequestListStats` answer says, recorded into the catalog: a cold fill's
// rows, a revalidation's groups, and the stamp naming when and by which host they were read.

import type { PullRequestMetadataClient } from "./client";
import type {
  CatalogField,
  CatalogReader,
  GroupValidators,
  PullRequestMetadata,
  ReviewDecisionRead,
} from "./types";
import { validEntityTag, validField, validLogin, validReviewDecision, validTeam } from "./validate";

/** When and where an answer was read, from its `pull_request_metadata` stamp. */
export interface AnswerStamp {
  readAt: number;
  hostId: string;
  bootId: string;
}

/** What one row of an answer did to the catalog. */
export type RowOutcome = "recorded" | "missing" | "unresolved" | "deferred" | "failed";

/** What a revalidation sent for one pull request: the ETag to confirm its 304 with. */
export interface SentValidators {
  pull?: GroupValidators;
  /** It asked the host to read CI: an answer with none still owes it. */
  readCi?: boolean;
}

type Json = Record<string, unknown>;

function record(value: unknown): Json | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Json)
    : null;
}

function text(value: unknown): string | undefined {
  return typeof value === "string" ? value : undefined;
}

function count(value: unknown): number | undefined {
  return Number.isSafeInteger(value) && (value as number) >= 0 ? (value as number) : undefined;
}

function readAtOf(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? value : undefined;
}

/** The answer's stamp, or null for an answer no metadata host would send. */
export function answerStamp(answer: unknown): AnswerStamp | null {
  const stamp = record(record(answer)?.pull_request_metadata);
  const readAt = readAtOf(stamp?.read_at);
  const hostId = text(stamp?.host_id);
  const bootId = text(stamp?.boot_id);
  if (readAt === undefined || !hostId || !bootId || stamp?.per_row !== true) return null;
  return { readAt, hostId, bootId };
}

/** The rows of an answer in the mode asked for, or null when it isn't that mode's answer. */
export function answerRows(answer: unknown, mode: "cold_fill" | "revalidate"): Json[] | null {
  const body = record(answer);
  if (!body || body.mode !== mode || !Array.isArray(body.data)) return null;
  return body.data.flatMap((row): Json[] => {
    const item = record(row);
    return item ? [item] : [];
  });
}

/** The catalog fields a host row names, each only when it's one the catalog may keep. */
export function metadataFields(row: Json): {
  data: Partial<PullRequestMetadata>;
  fields: CatalogField[];
} {
  const data: Partial<PullRequestMetadata> = {};
  const fields: CatalogField[] = [];
  const keep = <K extends keyof PullRequestMetadata>(
    name: K,
    value: PullRequestMetadata[K] | undefined,
  ) => {
    if (value !== undefined && validField(name, value)) data[name] = value;
  };
  if ("title" in row) {
    keep("title", text(row.title));
    fields.push("title");
  }
  if ("state" in row) {
    const state = text(row.state)?.toUpperCase();
    keep("state", state as PullRequestMetadata["state"]);
    keep("isDraft", typeof row.is_draft === "boolean" ? row.is_draft : undefined);
    fields.push("state");
  }
  if ("author" in row) {
    keep("author", text(row.author));
    fields.push("author");
  }
  if ("requested_reviewers" in row || "requested_teams" in row) {
    const users = (Array.isArray(row.requested_reviewers) ? row.requested_reviewers : [])
      .filter(validLogin)
      .map((login) => ({ login, kind: "user" as const }));
    // Each name is checked on its own, so one bad team can't blank the whole list.
    const teams = (Array.isArray(row.requested_teams) ? row.requested_teams : [])
      .filter(validTeam)
      .map((login) => ({ login, kind: "team" as const }));
    keep("requestedReviewers", [...users, ...teams]);
    fields.push("reviewers");
  }
  if (Array.isArray(row.reviews)) {
    keep(
      "reviews",
      row.reviews.flatMap((review) => record(review) ?? []) as PullRequestMetadata["reviews"],
    );
    fields.push("reviews");
  }
  if (Array.isArray(row.labels)) {
    const labels = row.labels.flatMap((label) => {
      const item = record(label);
      const color = text(item?.color)?.toLowerCase() ?? null;
      return item && typeof item.name === "string" ? [{ name: item.name, color }] : [];
    });
    keep("labels", labels);
    fields.push("labels");
  }
  if ("ci" in row && "ci_head_sha" in row) {
    const headSha = text(row.ci_head_sha);
    const rollup =
      row.ci === null ? null : (text(row.ci) as "passing" | "failing" | "pending" | undefined);
    const source =
      row.ci_source === "rest" || row.ci_source === "graphql" ? row.ci_source : undefined;
    if (headSha && rollup !== undefined)
      keep("ci", { rollup, headSha, ...(source ? { source } : {}) });
    fields.push("ci");
  }
  if ("additions" in row || "deletions" in row || "changed_files" in row) {
    keep("additions", count(row.additions));
    keep("deletions", count(row.deletions));
    keep("changedFiles", count(row.changed_files));
    fields.push("size");
  }
  if ("updated_at" in row) {
    const updatedAt = text(row.updated_at);
    const time = updatedAt ? Date.parse(updatedAt) : Number.NaN;
    keep("updatedAt", Number.isFinite(time) ? time : undefined);
    fields.push("updatedAt");
  }
  if ("head_sha" in row || "base_sha" in row || "base_ref" in row) {
    keep("headSha", text(row.head_sha));
    keep("baseSha", text(row.base_sha));
    keep("baseRef", text(row.base_ref));
    fields.push("refs");
  }
  return { data, fields };
}

/**
 * The review decision a cold fill's row read with its reviews, for the head the row names.
 * An older host's row names none.
 */
export function rowReviewDecision(fields: Json): ReviewDecisionRead | undefined {
  if (!Array.isArray(fields.reviews) || !("review_decision" in fields)) return undefined;
  const read = { decision: fields.review_decision, headSha: fields.head_sha };
  return validReviewDecision(read) ? read : undefined;
}

/** The reader a row was read as, or null where it names no login. */
export function rowReader(
  row: Json,
  sessionId: string,
  githubHost: string,
  hostId: string,
): CatalogReader | null {
  const login = text(row.login);
  return login && validLogin(login) ? { sessionId, hostId, githubHost, login } : null;
}

function statusOutcome(row: Json): RowOutcome | null {
  if (row.login_unresolved !== undefined) return "unresolved";
  if (row.status === "deferred") return "deferred";
  if (row.status !== "found" && row.status !== "missing") return "failed";
  return null;
}

/** Record one cold-fill row; a failed, deferred or unnamed row records nothing. */
export function recordColdFillRow(
  client: PullRequestMetadataClient,
  sessionId: string,
  githubHost: string,
  stamp: AnswerStamp,
  row: Json,
  refresh: boolean,
  /** When this tab sent the call, on the browser's clock. */
  sentAt?: number,
): RowOutcome {
  const early = statusOutcome(row);
  if (early) return early;
  const reader = rowReader(row, sessionId, githubHost, stamp.hostId);
  const url = text(row.url);
  const readAt = readAtOf(row.read_at) ?? stamp.readAt;
  if (!reader || !url) return "unresolved";
  if (row.status === "missing") {
    client.recordMissing(reader, url, readAt, sentAt);
    return "missing";
  }
  const fields = record(row.fields);
  if (!fields) return "failed";
  // A cold fill's CI is GraphQL's rollup, as a revalidation's is.
  const { data, fields: covered } = metadataFields({ ...fields, ci_source: "graphql" });
  const reviewDecision = rowReviewDecision(fields);
  client.recordRead(reader, url, {
    data,
    fields: covered,
    readAt,
    refresh,
    sentAt,
    ...(reviewDecision ? { reviewDecision } : {}),
  });
  return "recorded";
}

/**
 * Record one revalidation row: the pull's `304` confirms what its ETag was sent for, its `200`
 * records its fields with the new ETag, and CI GraphQL read for the head is recorded. CI the
 * host held back or couldn't read records nothing, and is still owed.
 */
export function recordRevalidateRow(
  client: PullRequestMetadataClient,
  sessionId: string,
  githubHost: string,
  stamp: AnswerStamp,
  row: Json,
  sent: SentValidators,
  refresh: boolean,
  /** When this tab sent the call, on the browser's clock. */
  sentAt?: number,
): {
  outcome: RowOutcome;
  ciOwed: boolean;
  /** The answer carried a CI read, done or held back: asked, or done by the host on its own. */
  ciAnswered: boolean;
} {
  const early = statusOutcome(row);
  if (early) return { outcome: early, ciOwed: false, ciAnswered: false };
  const reader = rowReader(row, sessionId, githubHost, stamp.hostId);
  const url = text(row.url);
  if (!reader || !url) return { outcome: "unresolved", ciOwed: false, ciAnswered: false };
  const pull = record(row.pull);
  if (row.status === "missing") {
    client.recordMissing(reader, url, readAtOf(pull?.read_at) ?? stamp.readAt, sentAt);
    return { outcome: "missing", ciOwed: false, ciAnswered: false };
  }
  const pullReadAt = readAtOf(pull?.read_at);
  if (pull?.unchanged === true && sent.pull && pullReadAt !== undefined)
    client.recordNotModified(reader, url, sent.pull, pullReadAt, sentAt);
  const pullFields = record(pull?.fields);
  if (pullFields && pullReadAt !== undefined) {
    const { data, fields } = metadataFields(pullFields);
    const etag = text(pull?.etag);
    client.recordRead(reader, url, {
      data,
      fields,
      readAt: pullReadAt,
      refresh,
      sentAt,
      validators: etag && validEntityTag(etag) ? [{ group: "pull", etag, readAt: pullReadAt }] : [],
    });
  }
  const ci = record(row.ci);
  const ciReadAt = readAtOf(ci?.read_at);
  if (!ci) return { outcome: "recorded", ciOwed: sent.readCi === true, ciAnswered: false };
  if (ciReadAt === undefined || !("state" in ci) || ci.deferred === true || ci.failed === true)
    return { outcome: "recorded", ciOwed: true, ciAnswered: true };
  const { data } = metadataFields({ ci: ci.state, ci_head_sha: ci.head_sha, ci_source: "graphql" });
  client.recordRead(reader, url, { data, fields: ["ci"], readAt: ciReadAt, refresh, sentAt });
  return { outcome: "recorded", ciOwed: data.ci === undefined, ciAnswered: true };
}
