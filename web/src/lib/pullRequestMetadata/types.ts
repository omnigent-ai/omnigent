// The pull request metadata catalog's shapes: who read an entry, what it holds, and when each
// part was read on the host's clock.

/** Whose answers an entry holds: one session's host, as one GitHub login there. */
export interface CatalogReader {
  sessionId: string;
  hostId: string;
  githubHost: string;
  login: string;
}

/** One pull request, as one reader sees it. `pr` is `pullRequestKey(url)`. */
export interface CatalogKey {
  pr: string;
  reader: CatalogReader;
}

export type ReviewState = "APPROVED" | "CHANGES_REQUESTED" | "COMMENTED" | "DISMISSED";

export interface PullRequestMetadata {
  url: string;
  repository: string;
  number: number;
  title?: string;
  state?: "OPEN" | "CLOSED" | "MERGED";
  isDraft?: boolean;
  author?: string;
  /** Requested reviewers: a user's login, or a team as `org/team`. */
  requestedReviewers?: { login: string; kind: "user" | "team" }[];
  /** Each reviewer's latest review. */
  reviews?: { login: string; state: ReviewState }[];
  labels?: { name: string; color: string | null }[];
  /** The head's CI, and which source decided it: REST's rollup or GraphQL's. */
  ci?: {
    rollup: "passing" | "failing" | "pending" | null;
    headSha: string;
    source?: "rest" | "graphql";
  };
  additions?: number;
  deletions?: number;
  changedFiles?: number;
  /** GitHub's `updated_at`, epoch ms. */
  updatedAt?: number;
  headSha?: string;
  baseSha?: string;
  /** The base branch: a revalidation reads CI again when it changes. */
  baseRef?: string;
}

/**
 * The fields surfaces ask for and answers set, each a unit of `PullRequestMetadata` keys:
 * `state` holds the draft flag too, `size` the diff stats and `refs` the head, base and base branch.
 */
export type CatalogField =
  | "title"
  | "state"
  | "author"
  | "reviewers"
  | "reviews"
  | "labels"
  | "ci"
  | "size"
  | "updatedAt"
  | "refs";

export const CATALOG_FIELDS: readonly CatalogField[] = [
  "title",
  "state",
  "author",
  "reviewers",
  "reviews",
  "labels",
  "ci",
  "size",
  "updatedAt",
  "refs",
];

export const FIELD_KEYS: Readonly<Record<CatalogField, readonly (keyof PullRequestMetadata)[]>> = {
  title: ["title"],
  state: ["state", "isDraft"],
  author: ["author"],
  reviewers: ["requestedReviewers"],
  reviews: ["reviews"],
  labels: ["labels"],
  ci: ["ci"],
  size: ["additions", "deletions", "changedFiles"],
  updatedAt: ["updatedAt"],
  refs: ["headSha", "baseSha", "baseRef"],
};

/**
 * What a revalidation probes with an ETag: only `pulls/<n>`. CI and reviews have none: CI is
 * read with GraphQL, reviews only by a cold fill.
 */
export type ValidatorGroup = "pull";

/** The fields one group's `200` brings: its ETag stands for exactly these values. */
export const GROUP_FIELDS: Readonly<Record<ValidatorGroup, readonly CatalogField[]>> = {
  pull: ["title", "state", "author", "reviewers", "labels", "size", "updatedAt", "refs"],
};

/** One group's ETag, and the host `read_at` of the `200` it came with. */
export interface GroupValidators {
  group: "pull";
  etag: string;
  readAt: number;
}

export interface FieldStamp {
  /** The host `read_at` (epoch ms) of the read or write that set the field. */
  readAt: number;
  source: "read" | "write";
}

export type ReviewDecision = "APPROVED" | "CHANGES_REQUESTED" | "REVIEW_REQUIRED";

/**
 * GitHub's review decision, read by a cold fill together with the reviews, and the head it was
 * read for; null where no review rule applies. Kept beside `data`, which older loads hold to a
 * closed set of keys, so an entry with it still loads there.
 */
export interface ReviewDecisionRead {
  decision: ReviewDecision | null;
  headSha: string;
}

export interface CatalogEntry {
  key: CatalogKey;
  data: PullRequestMetadata;
  reviewDecision?: ReviewDecisionRead;
  setAt: Partial<Record<CatalogField, FieldStamp>>;
  validators: Partial<Record<ValidatorGroup, GroupValidators>>;
  /** Host `read_at` of the last answer that confirmed each group, changed or `304`. */
  confirmedAt: Partial<Record<ValidatorGroup, number>>;
  status: "found" | "missing";
  /** Host `read_at` of the answer that said `missing`, which only a newer read undoes. */
  missingAt?: number;
  /** When this tab last used the entry, on the browser's clock; only orders eviction. */
  lastUsedAt: number;
}

/** Per `(sessionId, githubHost, repository)`: the login whose answer is newest there. */
export interface EffectiveReader {
  login: string;
  hostId: string;
  readAt: number;
}

/**
 * The host a session's answers come from now, and when it became that host: the browser time
 * the call whose answer moved it was sent. A host's answer to a call sent before then is late.
 */
export interface SessionHost {
  hostId: string;
  movedAt: number;
}
