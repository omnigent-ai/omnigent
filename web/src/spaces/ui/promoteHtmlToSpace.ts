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

export interface PromoteHtmlOptions {
  html: string;
  path: string;
  /** Target Space when updating; omit to create a new Space. */
  targetSpace?: Space;
  /** Collection names touched in local preview when the HTML carries no manifest. */
  observedCollections?: readonly string[];
  /** Best-effort write-back of HTML carrying the Space ID meta tag; omitted for read-only files. */
  writeBack?: (updatedHtml: string) => Promise<void>;
  /** Checked before writing back so a concurrent edit on disk is never overwritten. */
  isSourceUnchanged?: () => boolean;
  /** Fallback key for read-only files where write-back is unavailable or fails. */
  locatorKey?: string;
  queryClient: QueryClient;
}

export interface PromoteHtmlResult {
  space: Space;
  revisionId: string;
  created: boolean;
  wroteMeta: boolean;
  writeBackSkippedReason?: "read_only" | "stale" | "failed";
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

/** Remembers a promoted Space ID for a read-only file within this browser session. */
export function rememberHtmlSpaceLink(locatorKey: string, spaceId: string): void {
  if (!locatorKey || !SPACE_ID_PATTERN.test(spaceId)) return;
  try {
    sessionStorage.setItem(`${FALLBACK_LINK_STORAGE_PREFIX}${locatorKey}`, spaceId);
  } catch {
    // Storage unavailable (private mode / quota).
  }
}

export function getRememberedHtmlSpaceLink(locatorKey: string): string | null {
  if (!locatorKey) return null;
  try {
    const value = sessionStorage.getItem(`${FALLBACK_LINK_STORAGE_PREFIX}${locatorKey}`);
    return value && SPACE_ID_PATTERN.test(value) ? value : null;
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
  options: Pick<PromoteHtmlOptions, "writeBack" | "isSourceUnchanged" | "locatorKey">,
): Promise<{ wroteMeta: boolean; writeBackSkippedReason?: "read_only" | "stale" | "failed" }> {
  if (readHtmlSpaceId(originalHtml) === spaceId) {
    return { wroteMeta: true };
  }
  if (!options.writeBack) {
    if (options.locatorKey) rememberHtmlSpaceLink(options.locatorKey, spaceId);
    return { wroteMeta: false, writeBackSkippedReason: "read_only" };
  }
  if (options.isSourceUnchanged && !options.isSourceUnchanged()) {
    if (options.locatorKey) rememberHtmlSpaceLink(options.locatorKey, spaceId);
    return { wroteMeta: false, writeBackSkippedReason: "stale" };
  }
  try {
    await options.writeBack(htmlWithMeta);
    if (options.locatorKey) clearRememberedHtmlSpaceLink(options.locatorKey);
    return { wroteMeta: true };
  } catch {
    if (options.locatorKey) rememberHtmlSpaceLink(options.locatorKey, spaceId);
    return { wroteMeta: false, writeBackSkippedReason: "failed" };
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
        ? { base_revision_id: targetSpace.published_revision, html: htmlWithMeta }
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
