// Promotes an HTML file to a Space or publishes a new revision to an existing Space, then
// best-effort writes `<meta name="omnigent-space-id">` back into a writable source file.

import type { QueryClient } from "@tanstack/react-query";

import {
  type CreateDerivedSpaceRevisionRequest,
  type CreateSpaceRevisionRequest,
  type Space,
  createSpace,
  createSpaceRevision,
  discardUnbuiltSpace,
  getSpaceRevision,
  publishSpaceRevision,
} from "@/spaces/api/spaceApi";
import type { SpaceCapability } from "@/spaces/sdk/spaceProtocol";
import {
  COLLECTION_NAME_PATTERN,
  type HtmlSpaceManifest,
  MAX_SPACE_HTML_BYTES,
  SPACE_ID_PATTERN,
  deriveHtmlSpaceName,
  readHtmlSpaceId,
  readHtmlSpaceManifest,
  writeHtmlSpaceId,
} from "./htmlSpaceMetadata";
import { invalidateSpaces, updateCachedSpace } from "./spaceQueries";

const FALLBACK_LINK_STORAGE_PREFIX = "omnigent:html-space-link:";
const PERMISSIVE_COLLECTION_SCHEMA: Record<string, unknown> = {
  type: "object",
  additionalProperties: true,
};

export interface RememberedHtmlSpaceLink {
  spaceId: string;
  /** Inline `<meta name="omnigent-space-id">` present when this override was recorded. */
  replacedMetaId: string | null;
}

export interface PromoteHtmlOptions {
  html: string;
  path: string;
  /** Target Space when updating; omit to create a new Space. */
  targetSpace?: Space;
  /** Collection names touched in local preview when the HTML carries no manifest. */
  observedCollections?: readonly string[];
  /** Best-effort write-back of HTML carrying the Space ID meta tag; omitted for read-only files. */
  writeBack?: (updatedHtml: string) => Promise<void>;
  /**
   * Re-reads the live source and checks current write eligibility right before writing back,
   * so concurrent edits on disk or a file switch are never overwritten.
   */
  verifySourceUnchanged?: () => Promise<boolean>;
  /** Fallback key for read-only files where write-back is unavailable or fails. */
  locatorKey?: string;
  queryClient: QueryClient;
}

export interface PromoteHtmlResult {
  space: Space;
  revisionId: string;
  created: boolean;
  wroteMeta: boolean;
  writeBackSkippedReason?: "read_only" | "stale" | "failed" | "unreadable_meta";
}

function byteLength(text: string): number {
  return new TextEncoder().encode(text).length;
}

function assertHtmlSize(html: string): void {
  if (!html.trim()) {
    throw new Error("The HTML file is empty.");
  }
  if (byteLength(html) > MAX_SPACE_HTML_BYTES) {
    throw new Error("This HTML file exceeds the 1 MiB Space size limit.");
  }
}

function buildFullRevision(
  html: string,
  manifest: HtmlSpaceManifest | null,
  observedCollections?: readonly string[],
): CreateSpaceRevisionRequest {
  if (manifest) {
    return {
      html,
      sdk_version: 1,
      capabilities: manifest.capabilities,
      collections: manifest.collections,
      ...(manifest.collection_scopes ? { collection_scopes: manifest.collection_scopes } : {}),
      ...(manifest.collection_defaults
        ? { collection_defaults: manifest.collection_defaults }
        : {}),
      ...(manifest.guide !== undefined ? { guide: manifest.guide } : {}),
      ...(manifest.constraints ? { constraints: manifest.constraints } : {}),
      ...(manifest.actions ? { actions: manifest.actions } : {}),
      ...(manifest.automation ? { automation: manifest.automation } : {}),
    };
  }
  const collections: Record<string, Record<string, unknown>> = {};
  for (const name of observedCollections ?? []) {
    if (COLLECTION_NAME_PATTERN.test(name)) {
      collections[name] = PERMISSIVE_COLLECTION_SCHEMA;
    }
  }
  const capabilities: SpaceCapability[] =
    Object.keys(collections).length > 0 ? ["data.read", "data.write"] : [];
  return {
    html,
    sdk_version: 1,
    capabilities,
    collections,
  };
}

const KNOWN_SPACE_CAPABILITIES = new Set<SpaceCapability>([
  "data.read",
  "data.write",
  "sessions.read",
  "tickets.read",
]);

function validObservedCollections(observedCollections?: readonly string[]): string[] {
  const names: string[] = [];
  for (const name of observedCollections ?? []) {
    if (COLLECTION_NAME_PATTERN.test(name) && !names.includes(name)) {
      names.push(name);
    }
  }
  return names;
}

async function buildDerivedUpdateRevision(
  targetSpace: Space,
  baseRevisionId: string,
  htmlWithMeta: string,
  observedCollections?: readonly string[],
): Promise<CreateDerivedSpaceRevisionRequest> {
  const observed = validObservedCollections(observedCollections);
  if (observed.length === 0) {
    return { base_revision_id: baseRevisionId, html: htmlWithMeta };
  }
  // Preserve existing collection schemas while adding newly observed collections and data caps.
  const base = await getSpaceRevision(targetSpace.id, baseRevisionId);
  const mergedCollections: Record<string, Record<string, unknown>> = {
    ...(base.collections ?? {}),
  };
  for (const name of observed) {
    if (!(name in mergedCollections)) {
      mergedCollections[name] = PERMISSIVE_COLLECTION_SCHEMA;
    }
  }
  const mergedCapabilities = new Set<SpaceCapability>();
  for (const cap of base.capabilities) {
    if (KNOWN_SPACE_CAPABILITIES.has(cap as SpaceCapability)) {
      mergedCapabilities.add(cap as SpaceCapability);
    }
  }
  mergedCapabilities.add("data.read");
  mergedCapabilities.add("data.write");
  return {
    base_revision_id: baseRevisionId,
    html: htmlWithMeta,
    capabilities: [...mergedCapabilities],
    collections: mergedCollections,
  };
}

/** Remembers a promoted Space ID for a file when write-back is unavailable or skipped. */
export function rememberHtmlSpaceLink(
  locatorKey: string,
  spaceId: string,
  replacedMetaId: string | null = null,
): void {
  if (!locatorKey || !SPACE_ID_PATTERN.test(spaceId)) return;
  const entry: RememberedHtmlSpaceLink = { spaceId, replacedMetaId };
  try {
    sessionStorage.setItem(`${FALLBACK_LINK_STORAGE_PREFIX}${locatorKey}`, JSON.stringify(entry));
  } catch {
    // Storage unavailable (private mode / quota).
  }
}

/** Reads the remembered Space ID override for `locatorKey` if it still matches `currentMetaId`. */
export function getRememberedHtmlSpaceLink(
  locatorKey: string,
  currentMetaId: string | null = null,
): string | null {
  if (!locatorKey) return null;
  try {
    const raw = sessionStorage.getItem(`${FALLBACK_LINK_STORAGE_PREFIX}${locatorKey}`);
    if (!raw) return null;
    if (SPACE_ID_PATTERN.test(raw)) {
      return currentMetaId === null ? raw : null;
    }
    const parsed: unknown = JSON.parse(raw);
    if (
      typeof parsed !== "object" ||
      parsed === null ||
      typeof (parsed as RememberedHtmlSpaceLink).spaceId !== "string" ||
      !SPACE_ID_PATTERN.test((parsed as RememberedHtmlSpaceLink).spaceId)
    ) {
      return null;
    }
    const entry = parsed as RememberedHtmlSpaceLink;
    const replaced = typeof entry.replacedMetaId === "string" ? entry.replacedMetaId : null;
    return replaced === currentMetaId ? entry.spaceId : null;
  } catch {
    return null;
  }
}

export function clearRememberedHtmlSpaceLink(locatorKey: string): void {
  if (!locatorKey) return;
  try {
    sessionStorage.removeItem(`${FALLBACK_LINK_STORAGE_PREFIX}${locatorKey}`);
  } catch {
    // Storage unavailable.
  }
}

async function applyWriteBack(
  originalHtml: string,
  htmlWithMeta: string,
  spaceId: string,
  options: Pick<PromoteHtmlOptions, "writeBack" | "verifySourceUnchanged" | "locatorKey">,
): Promise<{
  wroteMeta: boolean;
  writeBackSkippedReason?: "read_only" | "stale" | "failed" | "unreadable_meta";
}> {
  const originalMetaId = readHtmlSpaceId(originalHtml);
  if (originalMetaId === spaceId) {
    if (options.locatorKey) clearRememberedHtmlSpaceLink(options.locatorKey);
    return { wroteMeta: true };
  }
  const keepFallback = (reason: "read_only" | "stale" | "failed" | "unreadable_meta") => {
    if (options.locatorKey) rememberHtmlSpaceLink(options.locatorKey, spaceId, originalMetaId);
    return { wroteMeta: false, writeBackSkippedReason: reason };
  };
  if (readHtmlSpaceId(htmlWithMeta) !== spaceId) {
    return keepFallback("unreadable_meta");
  }
  if (!options.writeBack) {
    return keepFallback("read_only");
  }
  if (options.verifySourceUnchanged) {
    let unchanged: boolean;
    try {
      unchanged = await options.verifySourceUnchanged();
    } catch {
      unchanged = false;
    }
    if (!unchanged) {
      return keepFallback("stale");
    }
  }
  try {
    await options.writeBack(htmlWithMeta);
    if (options.locatorKey) clearRememberedHtmlSpaceLink(options.locatorKey);
    return { wroteMeta: true };
  } catch {
    return keepFallback("failed");
  }
}

/**
 * Publishes an HTML file as a new Space, or uploads and publishes a new revision on `targetSpace`.
 * Cleans up an unbuilt Space if creating its first revision or publishing fails.
 */
export async function promoteHtmlToSpace(options: PromoteHtmlOptions): Promise<PromoteHtmlResult> {
  const { html, path, targetSpace, observedCollections, queryClient } = options;
  assertHtmlSize(html);
  const { manifest, error: manifestError } = readHtmlSpaceManifest(html);
  if (manifestError) {
    throw new Error(manifestError);
  }

  if (targetSpace) {
    if (!targetSpace.permissions.publish) {
      throw new Error("You don’t have permission to publish updates to this Space.");
    }
    const htmlWithMeta = writeHtmlSpaceId(html, targetSpace.id);
    assertHtmlSize(htmlWithMeta);
    const revisionPayload: CreateSpaceRevisionRequest | CreateDerivedSpaceRevisionRequest =
      !manifest && targetSpace.published_revision
        ? await buildDerivedUpdateRevision(
            targetSpace,
            targetSpace.published_revision,
            htmlWithMeta,
            observedCollections,
          )
        : buildFullRevision(htmlWithMeta, manifest, observedCollections);
    const { id: revisionId } = await createSpaceRevision(targetSpace.id, revisionPayload);
    const published = await publishSpaceRevision(targetSpace.id, revisionId, targetSpace.version);
    updateCachedSpace(queryClient, published);
    invalidateSpaces(queryClient);
    const writeResult = await applyWriteBack(html, htmlWithMeta, published.id, options);
    return {
      space: published,
      revisionId,
      created: false,
      ...writeResult,
    };
  }

  const name = deriveHtmlSpaceName(html, path, manifest?.name);
  const created = await createSpace(name);
  try {
    const htmlWithMeta = writeHtmlSpaceId(html, created.id);
    assertHtmlSize(htmlWithMeta);
    const revisionPayload = buildFullRevision(htmlWithMeta, manifest, observedCollections);
    const { id: revisionId } = await createSpaceRevision(created.id, revisionPayload);
    const published = await publishSpaceRevision(created.id, revisionId, created.version);
    updateCachedSpace(queryClient, published);
    invalidateSpaces(queryClient);
    const writeResult = await applyWriteBack(html, htmlWithMeta, published.id, options);
    return {
      space: published,
      revisionId,
      created: true,
      ...writeResult,
    };
  } catch (error) {
    await discardUnbuiltSpace(created.id).catch(() => undefined);
    throw error;
  }
}
