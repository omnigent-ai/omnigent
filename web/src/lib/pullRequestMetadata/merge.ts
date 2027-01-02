// The merge rule every answer of one reader goes through, from a probe, a cold fill, a full
// read, a mutation, another tab or IndexedDB. One clock orders them: the host's `read_at`.

import {
  CATALOG_FIELDS,
  FIELD_KEYS,
  GROUP_FIELDS,
  type CatalogEntry,
  type CatalogField,
  type CatalogKey,
  type FieldStamp,
  type GroupValidators,
  type PullRequestMetadata,
  type ReviewDecisionRead,
  type ValidatorGroup,
} from "./types";

const GROUPS: readonly ValidatorGroup[] = ["pull"];

/** A read's answer for one entry: the fields it covers, and the ETags its `200`s brought. */
export interface ReadAnswer {
  data: Partial<PullRequestMetadata>;
  readAt: number;
  fields: readonly CatalogField[];
  validators?: readonly GroupValidators[];
  /** The user asked for it: only such an answer may replace `MERGED`. */
  refresh?: boolean;
  /** When this tab sent the call it answers, on the browser's clock; see the session's host. */
  sentAt?: number;
  /** A cold fill's review decision, set or cleared only with the reviews it came with. */
  reviewDecision?: ReviewDecisionRead;
}

export function emptyEntry(key: CatalogKey, identity: Identity, now: number): CatalogEntry {
  return {
    key,
    data: { ...identity },
    setAt: {},
    validators: {},
    confirmedAt: {},
    status: "found",
    lastUsedAt: now,
  };
}

export type Identity = Pick<PullRequestMetadata, "url" | "repository" | "number">;

/** `target` with `field`'s keys taken from `source`; a key `source` lacks is dropped. */
function withField(
  target: PullRequestMetadata,
  source: Partial<PullRequestMetadata>,
  field: CatalogField,
): PullRequestMetadata {
  const next: Record<string, unknown> = { ...target };
  const values = source as Record<string, unknown>;
  for (const name of FIELD_KEYS[field]) next[name] = structuredClone(values[name]);
  return Object.fromEntries(
    Object.entries(next).filter(([, value]) => value !== undefined),
  ) as unknown as PullRequestMetadata;
}

function withoutGroup(
  validators: CatalogEntry["validators"],
  group: ValidatorGroup,
): CatalogEntry["validators"] {
  return Object.fromEntries(
    Object.entries(validators).filter(([name]) => name !== group),
  ) as CatalogEntry["validators"];
}

function newer(stamp: FieldStamp | undefined, readAt: number): boolean {
  return stamp === undefined || readAt > stamp.readAt;
}

/** Undo `missing` for an answer read after GitHub said so. */
function foundAgain(entry: CatalogEntry, readAt: number): void {
  if (entry.status === "missing" && readAt > (entry.missingAt ?? 0)) {
    entry.status = "found";
    delete entry.missingAt;
  }
}

/** Drop the ETags of every group a field in `fields` belongs to, unless it brought them. */
function updateValidators(
  entry: CatalogEntry,
  applied: ReadonlySet<CatalogField>,
  brought: readonly GroupValidators[],
  readAt: number,
): void {
  for (const group of GROUPS) {
    const groupFields = GROUP_FIELDS[group];
    if (!groupFields.some((field) => applied.has(field))) continue;
    const validators = brought.find((candidate) => candidate.group === group);
    // An ETag stands for its own 200's values; a group set from anything else has none.
    if (validators && groupFields.every((field) => applied.has(field))) {
      entry.validators[group] = structuredClone(validators);
      entry.confirmedAt[group] = Math.max(entry.confirmedAt[group] ?? 0, readAt);
    } else {
      entry.validators = withoutGroup(entry.validators, group);
    }
  }
}

function setReviewDecision(entry: CatalogEntry, read: ReviewDecisionRead | undefined): void {
  if (read) entry.reviewDecision = { ...read };
  else delete entry.reviewDecision;
}

/**
 * Merge a read's answer: each field it covers is replaced only when the answer is newer than
 * whatever set it, and `MERGED` only by a refresh. Returns whether anything changed.
 */
export function applyRead(entry: CatalogEntry, answer: ReadAnswer): boolean {
  if (entry.status === "missing" && answer.readAt <= (entry.missingAt ?? 0)) return false;
  const applied = new Set<CatalogField>();
  for (const field of answer.fields) {
    if (!newer(entry.setAt[field], answer.readAt)) continue;
    if (
      field === "state" &&
      entry.data.state === "MERGED" &&
      answer.data.state !== "MERGED" &&
      !answer.refresh
    )
      continue;
    entry.data = withField(entry.data, answer.data, field);
    entry.setAt[field] = { readAt: answer.readAt, source: "read" };
    applied.add(field);
  }
  if (applied.size === 0) return false;
  // Reviews read without a decision, as an older host's, leave none to qualify them.
  if (applied.has("reviews")) setReviewDecision(entry, answer.reviewDecision);
  foundAgain(entry, answer.readAt);
  updateValidators(entry, applied, answer.validators ?? [], answer.readAt);
  return true;
}

function sameValidators(left: GroupValidators, right: GroupValidators): boolean {
  return left.group === right.group && left.etag === right.etag;
}

/**
 * A `304` for the ETags `sent`: it confirms the group only while the entry still holds the
 * values those ETags' `200` brought, raising their stamps without changing them.
 */
export function applyNotModified(
  entry: CatalogEntry,
  sent: GroupValidators,
  readAt: number,
): boolean {
  const kept = entry.validators[sent.group];
  if (!kept || !sameValidators(kept, sent)) return false;
  entry.confirmedAt[sent.group] = Math.max(entry.confirmedAt[sent.group] ?? 0, readAt);
  for (const field of GROUP_FIELDS[sent.group]) {
    const stamp = entry.setAt[field];
    if (stamp && stamp.readAt < readAt) entry.setAt[field] = { readAt, source: stamp.source };
  }
  return true;
}

/** The fields whose keys `data` names. */
export function fieldsOf(data: Partial<PullRequestMetadata>): CatalogField[] {
  return CATALOG_FIELDS.filter((field) => FIELD_KEYS[field].some((name) => name in data));
}

/**
 * A mutation's answer: its fields hold until a read with a later `read_at`, and the groups
 * they belong to lose their ETags, so no `304` can confirm the state before the change.
 */
export function applyWrite(
  entry: CatalogEntry,
  data: Partial<PullRequestMetadata>,
  readAt: number,
): boolean {
  const written = fieldsOf(data).filter((field) => newer(entry.setAt[field], readAt));
  if (written.length === 0) return false;
  for (const field of written) {
    entry.data = withField(entry.data, data, field);
    entry.setAt[field] = { readAt, source: "write" };
  }
  if (written.includes("reviews")) delete entry.reviewDecision;
  foundAgain(entry, readAt);
  for (const group of GROUPS) {
    if (GROUP_FIELDS[group].some((field) => written.includes(field))) {
      entry.validators = withoutGroup(entry.validators, group);
    }
  }
  return true;
}

/** GitHub says the pull request is gone for this reader: drop all it held, if newer. */
export function applyMissing(entry: CatalogEntry, readAt: number): boolean {
  const stamps = Object.values(entry.setAt);
  if (stamps.some((stamp) => stamp.readAt >= readAt)) return false;
  if (entry.status === "missing" && (entry.missingAt ?? 0) >= readAt) return false;
  const { url, repository, number } = entry.data;
  entry.data = { url, repository, number };
  delete entry.reviewDecision;
  entry.setAt = {};
  entry.validators = {};
  entry.confirmedAt = {};
  entry.status = "missing";
  entry.missingAt = readAt;
  return true;
}

function sameStamp(left: FieldStamp | undefined, right: FieldStamp | undefined): boolean {
  return left?.readAt === right?.readAt && left?.source === right?.source;
}

/**
 * One entry as two tabs held it: each field from the side that set it later, and a group's
 * ETags only from a side whose values for every field of the group were kept.
 */
export function mergeEntries(stored: CatalogEntry, mine: CatalogEntry): CatalogEntry {
  const merged: CatalogEntry = {
    key: mine.key,
    data: { url: mine.data.url, repository: mine.data.repository, number: mine.data.number },
    setAt: {},
    validators: {},
    confirmedAt: {},
    status: "found",
    lastUsedAt: Math.max(stored.lastUsedAt, mine.lastUsedAt),
  };
  for (const field of CATALOG_FIELDS) {
    const theirs = stored.setAt[field];
    const ours = mine.setAt[field];
    const source =
      ours && (!theirs || ours.readAt >= theirs.readAt) ? mine : theirs ? stored : null;
    if (!source) continue;
    merged.data = withField(merged.data, source.data, field);
    merged.setAt[field] = { ...source.setAt[field]! };
    // The decision goes with the reviews it was read with.
    if (field === "reviews" && source.reviewDecision)
      merged.reviewDecision = { ...source.reviewDecision };
  }
  for (const group of GROUPS) {
    const candidates = [mine, stored].filter((side) => {
      const validators = side.validators[group];
      return (
        validators !== undefined &&
        GROUP_FIELDS[group].every((field) => sameStamp(merged.setAt[field], side.setAt[field]))
      );
    });
    const kept = candidates.sort(
      (left, right) => right.validators[group]!.readAt - left.validators[group]!.readAt,
    )[0];
    if (kept) merged.validators[group] = structuredClone(kept.validators[group]!);
    const confirmed = Math.max(stored.confirmedAt[group] ?? 0, mine.confirmedAt[group] ?? 0);
    if (confirmed > 0) merged.confirmedAt[group] = confirmed;
  }
  const missingAt = Math.max(stored.missingAt ?? 0, mine.missingAt ?? 0);
  const newest = Math.max(0, ...Object.values(merged.setAt).map((stamp) => stamp.readAt));
  if (missingAt > newest) {
    applyMissing(merged, missingAt);
  }
  return merged;
}

/**
 * The host's clock stepped back: keep the values but forget their stamps and ETags, so the
 * next answer of each group replaces them and reads them without validators.
 */
export function clearStamps(entry: CatalogEntry): void {
  for (const field of CATALOG_FIELDS) {
    const stamp = entry.setAt[field];
    if (stamp) entry.setAt[field] = { readAt: 0, source: stamp.source };
  }
  entry.validators = {};
  entry.confirmedAt = {};
  if (entry.missingAt !== undefined) entry.missingAt = 0;
}
