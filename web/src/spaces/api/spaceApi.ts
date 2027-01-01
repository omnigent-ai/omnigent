// REST client for the space routes (`/v1/spaces`). Requests go through `authenticatedFetch`,
// so the viewer's own authentication and host routing apply as for the rest of the app.

import { authenticatedFetch } from "@/lib/identity";
import { SLICE_KEY_HEADER } from "@/lib/routingKey";
import { ApiError, apiErrorFromResponse, SIGN_IN_EXPIRED_CODE } from "@/lib/sessionsApi";

import type {
  SpaceCapability,
  SpaceSessionListRequest,
  SpaceViewerSession,
} from "../sdk/spaceProtocol";

const SPACES_PATH = "/v1/spaces";

/** The longest name the server takes. */
export const MAX_SPACE_NAME_LENGTH = 120;

export interface SpacePermissions {
  read: boolean;
  write_data: boolean;
  publish: boolean;
  manage: boolean;
  /** Make one's own space from it under New space; older servers omit it. */
  use_template?: boolean;
}

export interface Space {
  id: string;
  name: string;
  owner_id: string;
  /** The caller, as an email or UPN, for display. Distinct from `owner_id`. */
  viewer_id: string;
  /** The caller's numeric principal ID, as an opaque string. Older servers omit it. */
  viewer_principal_id?: string;
  published_revision: string | null;
  version: string | null;
  permissions: SpacePermissions;
  /** Epoch seconds; older servers omit it. */
  created_at?: number;
  /** How it is shared: as a space, or as a template. Older servers omit it. */
  share_mode?: SpaceShareMode;
  /** The ID its template link carries (`/space/template/<id>`). Older servers omit it. */
  template_id?: string;
  /**
   * Set while the space is the viewer's unbuilt draft: never published, and no space session of
   * theirs took it. `description` is the build it was made for ("" for a blank space). Older
   * servers omit it, and then no space is a draft.
   */
  draft?: SpaceDraft | null;
  /**
   * The newest revision of a template that nothing has published yet, shown to a viewer who may
   * publish it. Null otherwise; older servers omit it.
   */
  pending_revision_id?: string | null;
  /**
   * The template this space was made from, recorded by the server when it was made. Null for a
   * space that was not; older servers omit it, and a space made before the publisher was recorded
   * has null for those fields.
   */
  origin?: SpaceOrigin | null;
}

export interface SpaceOrigin {
  template_id: string;
  template_name: string | null;
  /** Who published the template, by the server's own record. */
  publisher_name: string | null;
}

export interface SpaceDraft {
  description: string;
}

export type SpaceShareMode = "space" | "template";

export interface SpaceContent {
  revision_id: string;
  html: string;
  sdk_version: number;
  capabilities: string[];
  /**
   * Who space code sees as the viewer: an ID that is stable within this space and the same
   * one its records name as their authors, and a name only when the server has a real one
   * (never a login or email). Older servers omit it.
   */
  viewer?: { id: string; display_name: string | null };
  /** Collections where each viewer keeps their own records; older servers omit it. */
  collection_scopes?: Record<string, "viewer">;
  /** The automation the space suggests, which its menu's Create automation starts from. */
  automation?: SpaceAutomation;
}

/** An automation a revision suggests: its prompt doesn't name the space; Omnigent adds that. */
export interface SpaceAutomation {
  name: string;
  prompt: string;
  /** An RRULE such as `FREQ=WEEKLY;BYDAY=MO;BYHOUR=8;BYMINUTE=0`. */
  schedule?: string;
}

/** A rule across records that the server checks on every write (see `spaces_constraints.py`). */
export type SpaceConstraint = {
  name: string;
  collection: string;
  message?: string;
} & (
  | {
      kind: "max_records";
      max: number;
      where?: Record<string, string | number | boolean>;
    }
  | { kind: "unique"; fields: string[] }
  | {
      kind: "reference";
      field: string;
      target: string;
      on_delete?: "restrict" | "cascade" | "unset";
    }
);

export interface CreateSpaceRevisionRequest {
  html: string;
  sdk_version: 1;
  capabilities: SpaceCapability[];
  collections: Record<string, Record<string, unknown>>;
  /** Collections where each viewer keeps their own records; the others are shared. */
  collection_scopes?: Record<string, "shared" | "viewer">;
  /** Markdown for agents: what the collections mean, conventions and common tasks. */
  guide?: string;
  constraints?: SpaceConstraint[];
  /** Requests a viewer can make from the space, carried out by their space session. */
  actions?: {
    name: string;
    description: string;
    params?: Record<string, unknown>;
  }[];
  automation?: SpaceAutomation;
}

export interface SpaceRpcRequest {
  protocol: 1;
  request_id: string;
  revision_id: string;
  method: string;
  params: Record<string, unknown>;
}

/**
 * A failed space request. Extends the app's `ApiError` with the server's request ID and error
 * details, which the frame bridge reads (for example a `REVISION_CHANGED` reason).
 */
export class SpaceApiError extends ApiError {
  readonly requestId?: string;
  readonly details?: unknown;

  constructor({
    status,
    code,
    message,
    requestId,
    details,
    retryAfterMs = null,
  }: {
    status: number;
    code: string | null;
    message: string;
    requestId?: string;
    details?: unknown;
    retryAfterMs?: number | null;
  }) {
    super(message, status, code, retryAfterMs);
    this.name = "SpaceApiError";
    this.requestId = requestId;
    this.details = details;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

async function readJson(response: Response): Promise<unknown> {
  const text = await response.text();
  if (text === "") {
    return undefined;
  }
  try {
    return JSON.parse(text);
  } catch {
    return undefined;
  }
}

/** The space error a failed response carries: `{error: {code, message, request_id, details}}`. */
async function spaceApiErrorFromResponse(response: Response): Promise<SpaceApiError> {
  const base = await apiErrorFromResponse(response.clone());
  const body = await readJson(response);
  const error = isRecord(body) && isRecord(body.error) ? body.error : isRecord(body) ? body : {};
  const flatCode = typeof error.code === "string" && error.code !== "" ? error.code : null;
  return new SpaceApiError({
    status: base.status,
    code: base.code ?? flatCode,
    message: base.message,
    requestId: typeof error.request_id === "string" ? error.request_id : undefined,
    details: error.details,
    retryAfterMs: base.retryAfterMs,
  });
}

// The owner replica's routing key for each space, as the server named it (see `noteRoutingKey`).
// Kept for the page's life: a space's owner moves rarely, and a stale key is refused, then replaced.
const spaceRoutingKeys = new Map<string, string>();
const ROUTING_KEY_PATTERN = /^[0-9a-f]{32}$/;

/** The owner routing key the server named for a space, or undefined until a response has named one. */
export function spaceRoutingKey(appId: string): string | undefined {
  return spaceRoutingKeys.get(appId);
}

export function noteRoutingKey(appId: string, value: unknown): void {
  if (typeof value === "string" && ROUTING_KEY_PATTERN.test(value)) {
    spaceRoutingKeys.set(appId, value);
  }
}

/** The space a `/v1/spaces/<id>...` path names, or null for a path that names none. */
function spaceIdOfPath(path: string): string | null {
  const match = /^\/v1\/spaces\/([^/?]+)/.exec(path);
  if (match === null) return null;
  try {
    return decodeURIComponent(match[1]);
  } catch {
    return null;
  }
}

/** The owner's key a `wrong_replica` refusal names, or null for any other refusal. */
function ownerKeyFromRefusal(error: SpaceApiError): string | null {
  const details = error.details;
  if (error.code !== "wrong_replica" || !isRecord(details)) return null;
  const key = details.routing_key;
  return typeof key === "string" && ROUTING_KEY_PATTERN.test(key) ? key : null;
}

async function spaceRequest(
  path: string,
  init: RequestInit & { signal?: AbortSignal } = {},
  attempt = 0,
): Promise<unknown> {
  const appId = spaceIdOfPath(path);
  const headers = new Headers(init.headers);
  if (init.body !== undefined) {
    headers.set("Content-Type", "application/json");
  }
  // Every request for a space goes to its owner replica once the server has named it. An explicit
  // header wins, and with no key named yet the request routes as it always did.
  const key = appId === null ? undefined : spaceRoutingKeys.get(appId);
  if (key !== undefined && !headers.has(SLICE_KEY_HEADER)) {
    headers.set(SLICE_KEY_HEADER, key);
  }
  const response = await authenticatedFetch(path, { ...init, headers });
  if (!response.ok) {
    const error = await spaceApiErrorFromResponse(response);
    // A replica that does not own the key refuses before it runs anything, so the one retry
    // to the key it names is safe even for a write.
    const owner = ownerKeyFromRefusal(error);
    if (appId !== null && owner !== null && owner !== key && attempt === 0) {
      spaceRoutingKeys.set(appId, owner);
      return spaceRequest(path, init, attempt + 1);
    }
    throw error;
  }
  if (response.status === 204) {
    return undefined;
  }
  // An auth layer's login page answers with a 200 HTML page: an expired sign-in.
  const contentType = response.headers.get("content-type") ?? "";
  if (contentType.toLowerCase().includes("text/html")) {
    throw new SpaceApiError({
      status: 401,
      code: SIGN_IN_EXPIRED_CODE,
      message: "Your sign-in expired. Reload the page to sign in again.",
    });
  }
  return readJson(response);
}

function malformed(what: string): SpaceApiError {
  return new SpaceApiError({
    status: 502,
    code: "INTERNAL",
    message: `The server returned a malformed ${what}.`,
  });
}

function isStringOrNull(value: unknown): value is string | null {
  return value === null || typeof value === "string";
}

function parseSpace(value: unknown): Space {
  if (!isRecord(value) || !isRecord(value.permissions)) {
    throw malformed("app");
  }
  const { id, name, owner_id, viewer_id, viewer_principal_id, published_revision, version } = value;
  if (typeof id === "string") noteRoutingKey(id, value.routing_key);
  const createdAt = typeof value.created_at === "number" ? { created_at: value.created_at } : {};
  const permissions = value.permissions;
  if (
    typeof id !== "string" ||
    typeof name !== "string" ||
    typeof owner_id !== "string" ||
    typeof viewer_id !== "string" ||
    !isStringOrNull(published_revision) ||
    !isStringOrNull(version)
  ) {
    throw malformed("app");
  }
  return {
    id,
    name,
    owner_id,
    viewer_id,
    viewer_principal_id: typeof viewer_principal_id === "string" ? viewer_principal_id : undefined,
    published_revision,
    version,
    permissions: {
      read: permissions.read === true,
      write_data: permissions.write_data === true,
      publish: permissions.publish === true,
      manage: permissions.manage === true,
      // Older servers don't say; leave it out rather than claim false.
      ...(permissions.use_template !== undefined && {
        use_template: permissions.use_template === true,
      }),
    },
    ...createdAt,
    ...(value.share_mode === "space" || value.share_mode === "template"
      ? { share_mode: value.share_mode }
      : {}),
    ...(typeof value.template_id === "string" ? { template_id: value.template_id } : {}),
    ...(value.draft === null
      ? { draft: null }
      : isRecord(value.draft) && typeof value.draft.description === "string"
        ? { draft: { description: value.draft.description } }
        : {}),
    ...(isRecord(value.origin) && typeof value.origin.template_id === "string"
      ? {
          origin: {
            template_id: value.origin.template_id,
            template_name:
              typeof value.origin.template_name === "string" ? value.origin.template_name : null,
            publisher_name:
              typeof value.origin.publisher_name === "string" ? value.origin.publisher_name : null,
          },
        }
      : value.origin === null
        ? { origin: null }
        : {}),
    ...(value.pending_revision_id === null
      ? { pending_revision_id: null }
      : typeof value.pending_revision_id === "string"
        ? { pending_revision_id: value.pending_revision_id }
        : {}),
  };
}

function parseContent(value: unknown): SpaceContent {
  if (
    !isRecord(value) ||
    typeof value.revision_id !== "string" ||
    typeof value.html !== "string" ||
    typeof value.sdk_version !== "number" ||
    !Array.isArray(value.capabilities)
  ) {
    throw malformed("app content");
  }
  const viewer = isRecord(value.viewer) ? value.viewer : null;
  return {
    revision_id: value.revision_id,
    html: value.html,
    sdk_version: value.sdk_version,
    capabilities: value.capabilities.filter(
      (capability): capability is string => typeof capability === "string",
    ),
    ...(viewer && typeof viewer.id === "string" && viewer.id !== ""
      ? {
          viewer: {
            id: viewer.id,
            display_name: typeof viewer.display_name === "string" ? viewer.display_name : null,
          },
        }
      : {}),
    ...(isRecord(value.collection_scopes)
      ? {
          collection_scopes: Object.fromEntries(
            Object.entries(value.collection_scopes)
              .filter(([, scope]) => scope === "viewer")
              .map(([name]) => [name, "viewer" as const]),
          ),
        }
      : {}),
    ...(isRecord(value.automation) &&
    typeof value.automation.name === "string" &&
    typeof value.automation.prompt === "string"
      ? {
          automation: {
            name: value.automation.name,
            prompt: value.automation.prompt,
            ...(typeof value.automation.schedule === "string"
              ? { schedule: value.automation.schedule }
              : {}),
          },
        }
      : {}),
  };
}

function appPath(appId: string, suffix = ""): string {
  return `${SPACES_PATH}/${encodeURIComponent(appId)}${suffix}`;
}

// Lists page with a cursor and a page can be short or empty, so a long list of large records
// takes many pages: they are followed until the last, and only a cursor seen before (a loop)
// is malformed. This bound only stops a server that never ends a list.
const MAX_LIST_PAGES = 100_000;
const LIST_PAGE_SIZE = 100;

/** Every page of a cursor-paged list, with each page's raw body for its other fields. */
async function everyPage(
  path: string,
  query: Record<string, string>,
  signal: AbortSignal | undefined,
  what: string,
  { key = "items", limit = LIST_PAGE_SIZE }: { key?: string; limit?: number } = {},
): Promise<{ items: unknown[]; first: Record<string, unknown> | null }> {
  const items: unknown[] = [];
  let first: Record<string, unknown> | null = null;
  let cursor: string | null = null;
  const seen = new Set<string>();
  for (let page = 0; page < MAX_LIST_PAGES; page++) {
    const params = new URLSearchParams({ ...query, limit: String(limit) });
    if (cursor !== null) params.set("cursor", cursor);
    // Each page needs the previous page's cursor.
    // oxlint-disable-next-line no-await-in-loop
    const body = await spaceRequest(`${path}?${params}`, { signal });
    const pageItems = isRecord(body) ? body[key] : undefined;
    if (!isRecord(body) || !Array.isArray(pageItems)) {
      throw malformed(what);
    }
    first ??= body;
    items.push(...pageItems);
    cursor = typeof body.next_cursor === "string" ? body.next_cursor : null;
    if (cursor === null) return { items, first };
    if (seen.has(cursor)) throw malformed(what);
    seen.add(cursor);
  }
  throw malformed(what);
}

/** The viewer's own spaces, oldest first. */
export async function listSpaces(signal?: AbortSignal): Promise<Space[]> {
  const { items } = await everyPage(SPACES_PATH, {}, signal, "app list");
  return items
    .map(parseSpace)
    .sort((a, b) => (a.created_at ?? 0) - (b.created_at ?? 0) || a.id.localeCompare(b.id));
}

/**
 * Someone else's space that reaches the caller through their own grant or a group's, or,
 * where the server can't list shares, one the caller opened (`"opened"`).
 */
export interface SharedSpace extends Space {
  shared_via: "user" | "group" | "opened";
  owner_email: string | null;
}

function parseSharedSpace(value: unknown): SharedSpace {
  const app = parseSpace(value);
  const via = isRecord(value) ? value.shared_via : undefined;
  if (via !== "user" && via !== "group" && via !== "opened") {
    throw malformed("app");
  }
  const ownerEmail =
    isRecord(value) && typeof value.owner_email === "string" ? value.owner_email : null;
  return { ...app, shared_via: via, owner_email: ownerEmail };
}

/**
 * Spaces other people own that reach the viewer through their own grant or a group's. The server
 * leaves out spaces the viewer reads only as an administrator.
 */
export async function listSharedSpaces(signal?: AbortSignal): Promise<SharedSpace[]> {
  const { items } = await everyPage(`${SPACES_PATH}/shared`, {}, signal, "shared app list");
  return items.map(parseSharedSpace);
}

/** Sample records by collection, as a template or a revision starts with. */
export type SpaceRecordDefaults = Record<string, { id: string; value: unknown }[]>;

/** A template the viewer can make a space from, by the ID its link carries. */
export interface SpaceTemplateShare {
  /** The template's ID, its space's code scope; its link is `/space/template/<id>`. */
  id: string;
  name: string;
  /** The owner's display name. */
  owner_email: string;
  /** `"owner"` for the viewer's own template. Older servers omit it. */
  shared_via?: "owner" | "user" | "group" | "opened";
}

/** A template opened by its link: what it is, read from its published code alone. */
export interface SpaceTemplateSummary extends SpaceTemplateShare {
  capabilities: string[];
  /** The template's page, for its preview; older servers omit it. */
  html: string | null;
  sdk_version: number;
  /** The sample records a space made from it starts with, for its preview. */
  collection_defaults: SpaceRecordDefaults;
  collections: string[];
  /** How many records each collection starts with in a space made from it. */
  default_records: Record<string, number>;
  guide: string | null;
}

function parseTemplateShare(item: unknown): SpaceTemplateShare | null {
  if (!isRecord(item) || typeof item.name !== "string" || typeof item.owner_email !== "string") {
    return null;
  }
  if (typeof item.template_id !== "string") return null;
  const via = item.shared_via;
  return {
    id: item.template_id,
    name: item.name,
    owner_email: item.owner_email,
    ...(via === "owner" || via === "user" || via === "group" || via === "opened"
      ? { shared_via: via }
      : {}),
  };
}

/** The viewer's own templates and those shared with them, for New space. */
export async function listSpaceTemplateShares(signal?: AbortSignal): Promise<SpaceTemplateShare[]> {
  const { items } = await everyPage(`${SPACES_PATH}/templates`, {}, signal, "space templates");
  return items.flatMap((item) => {
    const share = parseTemplateShare(item);
    return share ? [share] : [];
  });
}

/** A template by its link's ID; opening it also lists it under the viewer's templates. */
export async function getSpaceTemplate(
  templateId: string,
  signal?: AbortSignal,
): Promise<SpaceTemplateSummary> {
  const body = await spaceRequest(`${SPACES_PATH}/templates/${encodeURIComponent(templateId)}`, {
    signal,
  });
  const share = parseTemplateShare(body);
  const revision = isRecord(body) && isRecord(body.revision) ? body.revision : null;
  if (!share || !revision) throw malformed("space template");
  const counts = isRecord(revision.default_records) ? revision.default_records : {};
  return {
    ...share,
    capabilities: Array.isArray(revision.capabilities)
      ? revision.capabilities.filter((item): item is string => typeof item === "string")
      : [],
    collections: isRecord(revision.collections) ? Object.keys(revision.collections) : [],
    default_records: Object.fromEntries(
      Object.entries(counts).filter(
        (entry): entry is [string, number] => typeof entry[1] === "number",
      ),
    ),
    guide: typeof revision.guide === "string" ? revision.guide : null,
    html: typeof revision.html === "string" ? revision.html : null,
    sdk_version: typeof revision.sdk_version === "number" ? revision.sdk_version : 1,
    collection_defaults: parseRecordDefaults(revision.collection_defaults),
  };
}

/** Sample records by collection, keeping the entries that are a record with an ID. */
function parseRecordDefaults(value: unknown): SpaceRecordDefaults {
  if (!isRecord(value)) return {};
  return Object.fromEntries(
    Object.entries(value).map(([collection, records]) => [
      collection,
      Array.isArray(records)
        ? records.flatMap((record) =>
            isRecord(record) && typeof record.id === "string"
              ? [{ id: record.id, value: record.value }]
              : [],
          )
        : [],
    ]),
  );
}

/**
 * A revision of a space the viewer may publish, with its page and sample records. Used for a
 * template draft's preview.
 */
export async function getSpaceRevision(
  appId: string,
  revisionId: string,
  signal?: AbortSignal,
): Promise<SpaceContent & { collection_defaults: SpaceRecordDefaults }> {
  const body = await spaceRequest(appPath(appId, `/revisions/${encodeURIComponent(revisionId)}`), {
    signal,
  });
  if (!isRecord(body) || typeof body.revision_id !== "string" || typeof body.html !== "string") {
    throw malformed("revision");
  }
  return {
    revision_id: body.revision_id,
    html: body.html,
    sdk_version: typeof body.sdk_version === "number" ? body.sdk_version : 1,
    capabilities: Array.isArray(body.capabilities)
      ? body.capabilities.filter((item): item is string => typeof item === "string")
      : [],
    collection_defaults: parseRecordDefaults(body.collection_defaults),
  };
}

/**
 * Makes a space the viewer owns from a template: its published code, with the records it
 * defines as defaults unless `sampleData` is false. Resolves the new space. Servers from before
 * `sampleData` ignore it and always start with the sample records.
 */
export async function createSpaceFromTemplate(
  templateId: string,
  options: { name?: string; sampleData?: boolean } = {},
): Promise<Space> {
  const path = `${SPACES_PATH}/templates/${encodeURIComponent(templateId)}/use`;
  const body: Record<string, unknown> = {};
  if (options.name !== undefined) body.name = options.name;
  if (options.sampleData !== undefined) body.sample_data = options.sampleData;
  return parseSpace(
    await spaceRequest(path, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  );
}

export async function getSpace(appId: string, signal?: AbortSignal): Promise<Space> {
  return parseSpace(await spaceRequest(appPath(appId), { signal }));
}

export type SpaceCreateSource =
  "new_dialog_custom" | "new_dialog_builtin_template" | "session_rail";

export interface CreateSpaceOptions {
  source?: SpaceCreateSource;
  builtinTemplate?: string;
}

/**
 * Makes a private space. With a `description`, it is the build the viewer means to start: it
 * stays an unbuilt draft, listed as one, until a session takes it.
 */
export async function createSpace(
  name: string,
  description?: string,
  options?: CreateSpaceOptions,
): Promise<Space> {
  const body: Record<string, unknown> = { name };
  if (description !== undefined) body.description = description;
  if (options?.source !== undefined) body.source = options.source;
  if (options?.builtinTemplate !== undefined) body.builtin_template = options.builtinTemplate;
  return parseSpace(
    await spaceRequest(SPACES_PATH, {
      method: "POST",
      body: JSON.stringify(body),
    }),
  );
}

/**
 * Makes a copy the viewer owns of a published space they can read: its published code and,
 * with `includeData`, its records. The copy keeps no link to the source. Resolves the copy.
 */
export async function copySpace(
  appId: string,
  options: { name?: string; includeData: boolean },
): Promise<Space> {
  return parseSpace(
    await spaceRequest(`${appPath(appId)}/copy`, {
      method: "POST",
      body: JSON.stringify({
        ...(options.name !== undefined ? { name: options.name } : {}),
        include_data: options.includeData,
      }),
    }),
  );
}

/** Deletes the space, with its data and versions, for everyone. Needs manage access. */
export async function deleteSpace(appId: string): Promise<void> {
  await spaceRequest(appPath(appId), { method: "DELETE" });
}

/**
 * Deletes a space only while nothing was built from it (never published, not taken by the
 * viewer's space session), checked on the server together with the delete. Resolves whether
 * it was deleted.
 */
export async function discardUnbuiltSpace(appId: string): Promise<boolean> {
  const body = await spaceRequest(`${appPath(appId)}?if_unbuilt=true`, { method: "DELETE" });
  return isRecord(body) && body.deleted === true;
}

export async function createSpaceRevision(
  appId: string,
  revision: CreateSpaceRevisionRequest,
): Promise<{ id: string }> {
  const body = await spaceRequest(appPath(appId, "/revisions"), {
    method: "POST",
    body: JSON.stringify(revision),
  });
  if (!isRecord(body) || typeof body.id !== "string") {
    throw malformed("revision");
  }
  // A server from before per-viewer collections drops the scopes and keeps every collection
  // shared; it answers without naming them, and such a revision must not be published.
  const wanted = Object.entries(revision.collection_scopes ?? {}).filter(
    ([, scope]) => scope === "viewer",
  );
  if (wanted.length > 0) {
    const kept = isRecord(body.collection_scopes) ? body.collection_scopes : {};
    const keptAll =
      Object.keys(kept).length === wanted.length &&
      wanted.every(([name]) => kept[name] === "viewer");
    if (!keptAll) {
      throw new Error(
        "This server doesn’t support per-viewer collections, so this version keeps every collection shared.",
      );
    }
  }
  return { id: body.id };
}

export async function publishSpaceRevision(
  appId: string,
  revisionId: string,
  ifVersion: string | null,
): Promise<Space> {
  const body = await spaceRequest(appPath(appId, "/publish"), {
    method: "POST",
    body: JSON.stringify({ revision_id: revisionId, if_version: ifVersion }),
  });
  return parseSpace(body);
}

/** One entry of a space's action ledger. */
export interface SpaceActionRecord {
  id: string;
  version: string;
  action: string;
  params: Record<string, unknown>;
  state: "queued" | "running" | "done" | "failed" | "cancelled";
  /** The request joined an earlier, still open request for the same action and params. */
  merged: boolean;
  /**
   * Whether the entry has been handed to a session. A merged request that was not (its New
   * session was never started) needs its message sent again. Older servers omit it (false).
   */
  delivered: boolean;
}

/**
 * How far an action has got, derived on the server from the sessions doing the work:
 * `pending` (not delivered yet), `queued`, `running`, `needs_input`, `done`, `failed`,
 * `cancelled`, `finished_unreported` (its sessions stopped without the agent reporting), or
 * `interrupted` (a session failed, went offline, or never started it). `not_found` for an
 * unknown ID; newer servers may add statuses.
 */
export interface SpaceActionProgress {
  id: string;
  status: string;
  reason: string | null;
  action: string | null;
  params: Record<string, unknown> | null;
  summary: string | null;
  sessionId: string | null;
  sessionIds: string[];
  /** When it was requested (ISO 8601), or null from a server that does not say. */
  requestedAt: string | null;
}

/** Queues an action in the space's ledger; `operationId` makes a retry return the same entry. */
export async function requestSpaceAction(
  appId: string,
  request: {
    action: string;
    params: Record<string, unknown>;
    operationId: string;
  },
): Promise<SpaceActionRecord> {
  const body = await spaceRequest(appPath(appId, "/actions"), {
    method: "POST",
    body: JSON.stringify({
      action: request.action,
      params: request.params,
      operation_id: request.operationId,
    }),
  });
  if (
    !isRecord(body) ||
    typeof body.id !== "string" ||
    typeof body.version !== "string" ||
    !isRecord(body.value)
  ) {
    throw malformed("action");
  }
  const value = body.value;
  return {
    id: body.id,
    version: body.version,
    action: String(value.action),
    params: isRecord(value.params) ? value.params : {},
    state: (value.state as SpaceActionRecord["state"]) ?? "queued",
    merged: body.merged === true,
    delivered: body.delivered === true,
  };
}

function parseActionProgress(value: unknown): SpaceActionProgress {
  if (!isRecord(value) || typeof value.id !== "string" || typeof value.status !== "string") {
    throw malformed("action progress");
  }
  return {
    id: value.id,
    status: value.status,
    reason: typeof value.reason === "string" ? value.reason : null,
    action: typeof value.action === "string" ? value.action : null,
    params: isRecord(value.params) ? value.params : null,
    summary: typeof value.summary === "string" ? value.summary : null,
    sessionId: typeof value.session_id === "string" ? value.session_id : null,
    sessionIds: Array.isArray(value.session_ids)
      ? value.session_ids.filter((item): item is string => typeof item === "string")
      : [],
    requestedAt: typeof value.requested_at === "string" ? value.requested_at : null,
  };
}

/** Progress of the given actions, or of the viewer's tracked actions when `ids` is empty. */
export async function getSpaceActionProgress(
  appId: string,
  ids: string[],
  signal?: AbortSignal,
): Promise<SpaceActionProgress[]> {
  const query = ids.length > 0 ? `?ids=${ids.map(encodeURIComponent).join(",")}` : "";
  const body = await spaceRequest(appPath(appId, `/actions/progress${query}`), { signal });
  if (!isRecord(body) || !Array.isArray(body.items)) {
    throw malformed("action progress");
  }
  return body.items.map(parseActionProgress);
}

/** Records that the viewer's action was posted into their space session, so its progress can be followed. */
export async function recordSpaceActionDelivery(
  appId: string,
  actionId: string,
  sessionId: string,
): Promise<void> {
  await spaceRequest(appPath(appId, `/actions/${encodeURIComponent(actionId)}/delivery`), {
    method: "POST",
    body: JSON.stringify({ session_id: sessionId }),
  });
}

/**
 * Sends one in-frame error report for the space. Only enumerated values go out; the server
 * accepts nothing else and records the report with no content.
 */
export async function reportSpaceFrameError(
  appId: string,
  report: { category: string; detail?: string },
): Promise<void> {
  await spaceRequest(appPath(appId, "/frame-errors"), {
    method: "POST",
    body: JSON.stringify(report),
  });
}

/** Renames the space for everyone; needs edit access to the space. */
export async function renameSpace(appId: string, name: string): Promise<Space> {
  return parseSpace(
    await spaceRequest(appPath(appId, ""), {
      method: "PATCH",
      body: JSON.stringify({ name }),
    }),
  );
}

/**
 * Whether the viewer's space session (with the sessions it started) is working, as the server
 * derives it: `none`, `running`, `needs_input`, `idle`, `interrupted`, `unavailable`, or
 * `unknown` when not every session in its tree could be read.
 */
export async function getSpaceSessionStatus(
  appId: string,
  signal?: AbortSignal,
): Promise<{ sessionId: string | null; status: string }> {
  const body = await spaceRequest(appPath(appId, "/session/status"), {
    signal,
  });
  if (!isRecord(body) || typeof body.status !== "string") {
    throw malformed("space session status");
  }
  return {
    sessionId: typeof body.session_id === "string" ? body.session_id : null,
    status: body.status,
  };
}

/** The viewer's own space session for this space, or null before they have one. */
export async function getSpaceSession(appId: string, signal?: AbortSignal): Promise<string | null> {
  const body = await spaceRequest(appPath(appId, "/session"), { signal });
  if (!isRecord(body)) {
    throw malformed("space session");
  }
  return typeof body.session_id === "string" ? body.session_id : null;
}

/**
 * The router session of the Factory project whose Home tab shows the space (`home`, null when
 * the project doesn't route the space's actions there), and the viewer's registered space session
 * (`registered`). Reads only: the caller registers `home` with {@link setSpaceSession} when it
 * isn't registered yet.
 */
export async function getHomeSpaceSession(
  appId: string,
  projectId: string,
  signal?: AbortSignal,
): Promise<{ home: string | null; registered: string | null }> {
  const query = new URLSearchParams({ project_id: projectId });
  const body = await spaceRequest(`${appPath(appId, "/session")}?${query}`, { signal });
  if (!isRecord(body)) {
    throw malformed("space session");
  }
  return {
    home: typeof body.home_session_id === "string" ? body.home_session_id : null,
    registered: typeof body.session_id === "string" ? body.session_id : null,
  };
}

export async function setSpaceSession(appId: string, sessionId: string): Promise<void> {
  const answered = [...actionsMovingListeners].map((listener) => listener(appId, sessionId));
  try {
    await spaceRequest(appPath(appId, "/session"), {
      method: "PUT",
      body: JSON.stringify({ session_id: sessionId }),
    });
  } finally {
    answered.forEach((done) => done?.());
  }
}

export async function getSpaceContent(appId: string, signal?: AbortSignal): Promise<SpaceContent> {
  return parseContent(await spaceRequest(appPath(appId, "/content"), { signal }));
}

function optionalString(value: unknown): string | null {
  return typeof value === "string" && value !== "" ? value : null;
}

/** The caller's own sessions, newest activity first, in the shape a space sees. */
export async function listViewerSessions(
  { limit, after }: SpaceSessionListRequest,
  signal?: AbortSignal,
): Promise<{ items: SpaceViewerSession[]; nextCursor: string | null }> {
  const query = new URLSearchParams({
    limit: String(limit),
    sort_by: "updated_at",
    visibility: "mine",
  });
  if (after) {
    query.set("after", after);
  }
  const body = await spaceRequest(`/v1/sessions?${query}`, { signal });
  if (!isRecord(body) || !Array.isArray(body.data)) {
    throw malformed("session list");
  }
  const items = body.data.filter(isRecord).flatMap((session) =>
    typeof session.id === "string"
      ? [
          {
            id: session.id,
            title: typeof session.title === "string" ? session.title : "",
            status: typeof session.status === "string" ? session.status : "unknown",
            harness: optionalString(session.harness),
            agentName: optionalString(session.agent_name),
            createdAt: typeof session.created_at === "number" ? session.created_at : null,
            updatedAt: typeof session.updated_at === "number" ? session.updated_at : null,
            unread: session.viewer_unread === true,
            needsInput:
              typeof session.pending_elicitations_count === "number" &&
              session.pending_elicitations_count > 0,
            backgroundWork: session.background_work_running === true,
          },
        ]
      : [],
  );
  const lastId = optionalString(body.last_id);
  return { items, nextCursor: body.has_more === true ? lastId : null };
}

export async function callSpaceRpc(
  appId: string,
  rpc: SpaceRpcRequest,
  signal?: AbortSignal,
): Promise<unknown> {
  const body = await spaceRequest(appPath(appId, "/rpc"), {
    method: "POST",
    body: JSON.stringify(rpc),
    signal,
  });
  // An RPC answer names the owner of the space it was sent to, and no other space.
  if (isRecord(body)) noteRoutingKey(appId, body.routing_key);
  return isRecord(body) ? body.result : undefined;
}

/** A space the viewer pinned, named as it was when they pinned it. */
export interface PinnedSpace {
  id: string;
  name: string;
}

export interface SpaceShelf {
  pinned: PinnedSpace[];
  /** Whether the viewer owns any space; `listSharedSpaces` lists the shared ones. */
  hasOwned: boolean;
}

function parseShelf(value: unknown): SpaceShelf {
  if (!isRecord(value) || !Array.isArray(value.pinned)) {
    throw malformed("space shelf");
  }
  return {
    pinned: value.pinned.flatMap((pin) =>
      isRecord(pin) && typeof pin.id === "string" && typeof pin.name === "string"
        ? [{ id: pin.id, name: pin.name }]
        : [],
    ),
    hasOwned: value.has_owned === true,
  };
}

// The most pins, and spaces shown beside a session, one page holds.
const SHELF_PAGE_SIZE = 50;
const SESSION_SPACES_PAGE_SIZE = 20;

/** The viewer's pinned spaces, for the sidebar, every page of them. */
export async function getSpaceShelf(signal?: AbortSignal): Promise<SpaceShelf> {
  const { items, first } = await everyPage(`${SPACES_PATH}/shelf`, {}, signal, "space shelf", {
    key: "pinned",
    limit: SHELF_PAGE_SIZE,
  });
  return parseShelf({ pinned: items, has_owned: first?.has_owned });
}

/** Pins or unpins a space for the viewer only. */
export async function pinSpace(appId: string, pinned: boolean): Promise<SpaceShelf> {
  const body = await spaceRequest(appPath(appId, "/pin"), {
    method: "PUT",
    body: JSON.stringify({ pinned }),
  });
  // The answer is the shelf's first page; read the rest when there is more.
  if (isRecord(body) && typeof body.next_cursor === "string") return getSpaceShelf();
  return parseShelf(body);
}

function parseSessionSpaces(value: unknown): Space[] {
  if (!isRecord(value) || !Array.isArray(value.items)) {
    throw malformed("session spaces");
  }
  return value.items.map(parseSpace);
}

/** The spaces the viewer shows beside a session, in the order they added them. */
export async function getSessionSpaces(sessionId: string, signal?: AbortSignal): Promise<Space[]> {
  const { items } = await everyPage(
    `${SPACES_PATH}/sessions/${encodeURIComponent(sessionId)}`,
    {},
    signal,
    "session spaces",
    { limit: SESSION_SPACES_PAGE_SIZE },
  );
  return items.map(parseSpace);
}

/** A space the viewer can show beside a session, and whether it is shown there now. */
export interface SessionSpaceChoice extends Space {
  shown: boolean;
}

/**
 * Every space the viewer can show beside a session: the shown ones, then the ones hidden from it.
 * Hidden ones are kept so the viewer can bring them back. A server from before hidden spaces
 * were kept has no such list: then only the spaces shown beside the session are offered.
 */
export async function getSessionSpaceChoices(
  sessionId: string,
  signal?: AbortSignal,
): Promise<SessionSpaceChoice[]> {
  let items: unknown[];
  try {
    ({ items } = await everyPage(
      `${SPACES_PATH}/sessions/${encodeURIComponent(sessionId)}/choices`,
      {},
      signal,
      "session space choices",
      { limit: SESSION_SPACES_PAGE_SIZE },
    ));
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) {
      const shown = await getSessionSpaces(sessionId, signal);
      return shown.map((space) => ({ ...space, shown: true }));
    }
    throw error;
  }
  return items.map((item) => ({
    ...parseSpace(item),
    shown: isRecord(item) && item.shown === true,
  }));
}

type SpaceActionsMovingListener = (appId: string, sessionId: string) => void | (() => void);
const actionsMovingListeners = new Set<SpaceActionsMovingListener>();

/**
 * Tells, before the request goes out, when a space is about to be shown beside a session to
 * take its actions, whoever asks: what a tab remembers of the space's session may no longer
 * hold. A function the listener returns is called once that request has been answered.
 */
export function onSpaceActionsMoving(listener: SpaceActionsMovingListener): () => void {
  actionsMovingListeners.add(listener);
  return () => actionsMovingListeners.delete(listener);
}

/**
 * Shows a space beside a session or stops showing it there. Showing it also sends the space's
 * actions from its own page to that session when the viewer can edit the space.
 */
export async function linkSpaceToSession(
  appId: string,
  sessionId: string,
  linked: boolean,
  { handlesActions = true }: { handlesActions?: boolean } = {},
): Promise<Space[]> {
  const answered =
    linked && handlesActions
      ? [...actionsMovingListeners].map((listener) => listener(appId, sessionId))
      : [];
  // Showing a space beside a session also sends it the space's actions, unless the session
  // is only one the space points to.
  const body = handlesActions ? { linked } : { linked, handles_actions: false };
  let answer: unknown;
  try {
    answer = await spaceRequest(appPath(appId, `/sessions/${encodeURIComponent(sessionId)}`), {
      method: "PUT",
      body: JSON.stringify(body),
    });
  } finally {
    answered.forEach((done) => done?.());
  }
  // The answer is the first page of the session's spaces; read the rest when there is more.
  if (isRecord(answer) && typeof answer.next_cursor === "string") {
    return getSessionSpaces(sessionId);
  }
  return parseSessionSpaces(answer);
}

/** Where a comment points in the space's page: the selected text and, if set, its record. */
export interface SpaceCommentAnchor {
  text: string;
  label?: string | null;
  ref?: string | null;
  occurrence?: number;
}

export interface SpaceComment {
  id: string;
  body: string;
  status: "draft" | "addressed";
  anchor: SpaceCommentAnchor;
  createdBy: string;
  /** Whether the viewer wrote it: their user and registration, which the server decides. */
  yours?: boolean;
  /** Unix seconds. */
  createdAt: number;
  updatedAt: number;
}

function parseComment(value: unknown): SpaceComment {
  if (
    !isRecord(value) ||
    typeof value.id !== "string" ||
    typeof value.body !== "string" ||
    (value.status !== "draft" && value.status !== "addressed") ||
    !isRecord(value.anchor) ||
    typeof value.anchor.text !== "string"
  ) {
    throw malformed("comment");
  }
  const anchor = value.anchor;
  return {
    id: value.id,
    body: value.body,
    status: value.status,
    anchor: {
      text: String(anchor.text),
      label: typeof anchor.label === "string" ? anchor.label : null,
      ref: typeof anchor.ref === "string" ? anchor.ref : null,
      occurrence: typeof anchor.occurrence === "number" ? anchor.occurrence : 1,
    },
    createdBy: typeof value.created_by === "string" ? value.created_by : "",
    yours: typeof value.yours === "boolean" ? value.yours : undefined,
    createdAt: typeof value.created_at === "number" ? value.created_at : 0,
    updatedAt: typeof value.updated_at === "number" ? value.updated_at : 0,
  };
}

export async function listSpaceComments(
  appId: string,
  signal?: AbortSignal,
): Promise<{ items: SpaceComment[]; canComment: boolean }> {
  const { items, first } = await everyPage(appPath(appId, "/comments"), {}, signal, "comment list");
  return {
    items: items
      .map(parseComment)
      .sort((a, b) => a.createdAt - b.createdAt || a.id.localeCompare(b.id)),
    canComment: first?.can_comment === true,
  };
}

export async function createSpaceComment(
  appId: string,
  { body, anchor, operationId }: { body: string; anchor: SpaceCommentAnchor; operationId: string },
): Promise<SpaceComment> {
  return parseComment(
    await spaceRequest(appPath(appId, "/comments"), {
      method: "POST",
      body: JSON.stringify({ body, anchor, operation_id: operationId }),
    }),
  );
}

export async function updateSpaceComment(
  appId: string,
  commentId: string,
  change: { body?: string; status?: "draft" | "addressed"; ifBody?: string },
): Promise<SpaceComment> {
  const { ifBody, ...rest } = change;
  return parseComment(
    await spaceRequest(appPath(appId, `/comments/${encodeURIComponent(commentId)}`), {
      method: "PATCH",
      body: JSON.stringify(ifBody === undefined ? rest : { ...rest, if_body: ifBody }),
    }),
  );
}

export async function deleteSpaceComment(appId: string, commentId: string): Promise<void> {
  await spaceRequest(appPath(appId, `/comments/${encodeURIComponent(commentId)}`), {
    method: "DELETE",
  });
}
