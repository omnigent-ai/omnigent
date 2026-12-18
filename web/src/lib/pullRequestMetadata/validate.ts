// Checks on a catalog entry read back from IndexedDB, whose contents any script on the origin
// could have written: every field is held to the caps the host applies, or the record is dropped.

import { parseCodeHostPullRequestUrl } from "@/lib/codeHosts";
import { pullRequestKey } from "@/lib/pullRequestReference";

import {
  CATALOG_FIELDS,
  type CatalogEntry,
  type CatalogReader,
  type FieldStamp,
  type GroupValidators,
  type PullRequestMetadata,
  type ValidatorGroup,
} from "./types";

export const MAX_TITLE_CHARACTERS = 512;
export const MAX_REVIEWERS = 20;
export const MAX_LABELS = 10;
export const MAX_LABEL_CHARACTERS = 100;
export const MAX_CHECK_RUN_PAGES = 5;
export const MAX_ETAG_CHARACTERS = 512;
export const MAX_REQUIRED_CHECKS = 50;
export const MAX_CHECK_NAME_CHARACTERS = 255;

// A GitHub login, a managed user's with `_` and its enterprise's code, or an app's `[bot]`.
const LOGIN = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?(?:_[A-Za-z0-9]+)?(?:\[bot\])?$/;
const TEAM =
  /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?(?:_[A-Za-z0-9]+)?\/[A-Za-z0-9][A-Za-z0-9._-]{0,99}$/;
const COLOR = /^[0-9a-f]{6}$/i;
const SHA = /^[0-9a-f]{40}(?:[0-9a-f]{24})?$/;
// RFC 9110's entity-tag: an optional weak prefix, then visible ASCII but '"' between quotes.
const ENTITY_TAG = /^(?:W\/)?"[\x21\x23-\x7e]*"$/;
const REPOSITORY = /^[A-Za-z0-9_.-]{1,100}\/[A-Za-z0-9_.-]{1,100}$/;
const STATES = new Set(["OPEN", "CLOSED", "MERGED"]);
const REVIEW_STATES = new Set(["APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED"]);
const ROLLUPS = new Set(["passing", "failing", "pending"]);

type Check = (value: unknown) => boolean;

const isString: Check = (value) => typeof value === "string";
const isCount: Check = (value) => Number.isSafeInteger(value) && (value as number) >= 0;
const isTime: Check = (value) => typeof value === "number" && Number.isFinite(value) && value >= 0;

function record(value: unknown): Record<string, unknown> | null {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

/** An ETag that may go back to GitHub in an `If-None-Match` header. */
export function validEntityTag(value: unknown): value is string {
  return typeof value === "string" && value.length <= MAX_ETAG_CHARACTERS && ENTITY_TAG.test(value);
}

/** A required check's name, as the host takes it back: 1 to 255 characters, none a control one. */
export function validCheckName(value: unknown): value is string {
  return (
    typeof value === "string" &&
    value.length > 0 &&
    value.length <= MAX_CHECK_NAME_CHARACTERS &&
    ![...value].some((character) => {
      const code = character.charCodeAt(0);
      return code < 0x20 || code === 0x7f;
    })
  );
}

/** A team reviewer, as `org/team`. */
export function validTeam(value: unknown): value is string {
  return typeof value === "string" && TEAM.test(value);
}

export function validLogin(value: unknown): value is string {
  return typeof value === "string" && LOGIN.test(value);
}

function list(value: unknown, max: number, item: Check): boolean {
  return Array.isArray(value) && value.length <= max && value.every(item);
}

const FIELD_CHECKS: Partial<Record<keyof PullRequestMetadata, Check>> = {
  title: (value) => isString(value) && (value as string).length <= MAX_TITLE_CHARACTERS,
  state: (value) => STATES.has(value as string),
  isDraft: (value) => typeof value === "boolean",
  author: validLogin,
  requestedReviewers: (value) =>
    list(value, 2 * MAX_REVIEWERS, (item) => {
      const reviewer = record(item);
      if (!reviewer) return false;
      if (reviewer.kind === "user") return validLogin(reviewer.login);
      return (
        reviewer.kind === "team" && isString(reviewer.login) && TEAM.test(reviewer.login as string)
      );
    }),
  reviews: (value) =>
    list(value, MAX_REVIEWERS, (item) => {
      const review = record(item);
      return !!review && validLogin(review.login) && REVIEW_STATES.has(review.state as string);
    }),
  labels: (value) =>
    list(value, MAX_LABELS, (item) => {
      const label = record(item);
      return (
        !!label &&
        isString(label.name) &&
        (label.name as string).length > 0 &&
        (label.name as string).length <= MAX_LABEL_CHARACTERS &&
        (label.color === null || (isString(label.color) && COLOR.test(label.color as string)))
      );
    }),
  ci: (value) => {
    const ci = record(value);
    return (
      !!ci &&
      (ci.rollup === null || ROLLUPS.has(ci.rollup as string)) &&
      SHA.test(String(ci.headSha)) &&
      (ci.source === undefined || ci.source === "rest" || ci.source === "graphql")
    );
  },
  additions: isCount,
  deletions: isCount,
  changedFiles: isCount,
  updatedAt: isTime,
  baseRef: (value) =>
    isString(value) && (value as string).length > 0 && (value as string).length <= 255,
  requiredChecks: (value) => {
    const checks = record(value);
    return (
      !!checks &&
      typeof checks.known === "boolean" &&
      list(checks.names, MAX_REQUIRED_CHECKS, validCheckName)
    );
  },
  headSha: (value) => isString(value) && SHA.test(value as string),
  baseSha: (value) => isString(value) && SHA.test(value as string),
};

/** Whether `value` may be kept as the catalog's `name` field, by the caps a load applies. */
export function validField(name: keyof PullRequestMetadata, value: unknown): boolean {
  const check = FIELD_CHECKS[name];
  return check !== undefined && check(value);
}

function validData(value: unknown): value is PullRequestMetadata {
  const data = record(value);
  if (!data) return false;
  if (
    !isString(data.url) ||
    !isString(data.repository) ||
    !REPOSITORY.test(data.repository as string)
  )
    return false;
  if (
    !Number.isSafeInteger(data.number) ||
    (data.number as number) < 1 ||
    (data.number as number) > 2 ** 31 - 1
  )
    return false;
  for (const [name, item] of Object.entries(data)) {
    if (name === "url" || name === "repository" || name === "number") continue;
    const check = FIELD_CHECKS[name as keyof PullRequestMetadata];
    if (!check || !check(item)) return false;
  }
  return true;
}

function validReader(value: unknown): value is CatalogReader {
  const reader = record(value);
  return (
    !!reader &&
    isString(reader.sessionId) &&
    isString(reader.hostId) &&
    isString(reader.githubHost) &&
    validLogin(reader.login)
  );
}

function validStamp(value: unknown): value is FieldStamp {
  const stamp = record(value);
  return !!stamp && isTime(stamp.readAt) && (stamp.source === "read" || stamp.source === "write");
}

function validValidators(group: ValidatorGroup, value: unknown): value is GroupValidators {
  const validators = record(value);
  if (!validators || validators.group !== group || !isTime(validators.readAt)) return false;
  if (group !== "checks") return validEntityTag(validators.etag);
  return (
    isString(validators.headSha) &&
    SHA.test(validators.headSha as string) &&
    list(validators.runs, MAX_CHECK_RUN_PAGES, validEntityTag) &&
    (validators.status === undefined || validEntityTag(validators.status))
  );
}

/** Whether `data` names the pull request `pr` keys, on the reader's GitHub host. */
function samePullRequest(data: PullRequestMetadata, pr: string, githubHost: string): boolean {
  const parsed = parseCodeHostPullRequestUrl(data.url, [githubHost]);
  return (
    parsed !== null &&
    parsed.host === githubHost.toLowerCase() &&
    pullRequestKey(parsed.url) === pr &&
    parsed.repository.toLowerCase() === data.repository.toLowerCase() &&
    parsed.number === data.number
  );
}

/** The entry `value` holds, or null when any part of it isn't one the catalog could write. */
export function parseStoredEntry(value: unknown): CatalogEntry | null {
  const entry = record(value);
  if (!entry) return null;
  const key = record(entry.key);
  if (!key || !isString(key.pr) || !validReader(key.reader)) return null;
  if (!validData(entry.data)) return null;
  if (!samePullRequest(entry.data, key.pr as string, (key.reader as CatalogReader).githubHost))
    return null;
  const setAt = record(entry.setAt);
  if (
    !setAt ||
    !Object.entries(setAt).every(
      ([field, stamp]) =>
        (CATALOG_FIELDS as readonly string[]).includes(field) && validStamp(stamp),
    )
  )
    return null;
  const validators = record(entry.validators);
  if (
    !validators ||
    !Object.entries(validators).every(
      ([group, item]) =>
        (group === "pull" || group === "reviews" || group === "checks") &&
        validValidators(group, item),
    )
  )
    return null;
  const confirmedAt = record(entry.confirmedAt);
  if (
    !confirmedAt ||
    !Object.entries(confirmedAt).every(
      ([group, time]) =>
        (group === "pull" || group === "reviews" || group === "checks") && isTime(time),
    )
  )
    return null;
  if (entry.status !== "found" && entry.status !== "missing") return null;
  if (entry.missingAt !== undefined && !isTime(entry.missingAt)) return null;
  if (!isTime(entry.lastUsedAt)) return null;
  return {
    key: { pr: key.pr as string, reader: key.reader as CatalogReader },
    data: entry.data,
    setAt: setAt as CatalogEntry["setAt"],
    validators: validators as CatalogEntry["validators"],
    confirmedAt: confirmedAt as CatalogEntry["confirmedAt"],
    status: entry.status,
    ...(entry.missingAt === undefined ? {} : { missingAt: entry.missingAt as number }),
    lastUsedAt: entry.lastUsedAt as number,
  };
}
