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
import { invalidateSpaces, spaceKey, updateCachedSpace } from "./spaceQueries";

const FALLBACK_LINK_STORAGE_PREFIX = "omnigent:html-space-link:";
// Authoritative for the current page load (`null` records an explicit clear even if storage fails).
const memoryFallbackLinks = new Map<string, RememberedHtmlSpaceLink | null>();
let fallbackLinkRevision = 0;
const fallbackLinkListeners = new Set<() => void>();

function notifyHtmlSpaceLinkChange(): void {
  fallbackLinkRevision += 1;
  for (const listener of fallbackLinkListeners) listener();
}

export function subscribeHtmlSpaceLinks(listener: () => void): () => void {
  fallbackLinkListeners.add(listener);
  return () => {
    fallbackLinkListeners.delete(listener);
  };
}

export function getHtmlSpaceLinkRevision(): number {
  return fallbackLinkRevision;
}

/** Clears the in-memory fallback link cache between unit tests. */
export function resetHtmlSpaceLinksForTesting(): void {
  memoryFallbackLinks.clear();
  notifyHtmlSpaceLinkChange();
}
const PERMISSIVE_COLLECTION_SCHEMA: Record<string, unknown> = {
  type: "object",
  additionalProperties: true,
};

export interface RememberedHtmlSpaceLink {
  spaceId: string;
  /** Inline `<meta name="omnigent-space-id">` present when this override was recorded. */
  replacedMetaId: string | null;
}

export interface ObservedDataCollection {
  name: string;
  /** True only when a mutating Data API call (`create`/`replace`/`delete`) was observed. */
  write: boolean;
}

export interface PromoteHtmlOptions {
  html: string;
  path: string;
  /** Target Space when updating; omit to create a new Space. */
  targetSpace?: Space;
  /** Collections touched in local preview (with read vs write intent) when no manifest is present. */
  observedCollections?: readonly ObservedDataCollection[];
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

function normalizeObservedCollections(
  observedCollections?: readonly ObservedDataCollection[],
): Map<string, boolean> {
  const byName = new Map<string, boolean>();
  for (const item of observedCollections ?? []) {
    if (!COLLECTION_NAME_PATTERN.test(item.name)) continue;
    byName.set(item.name, Boolean(byName.get(item.name)) || item.write);
  }
  return byName;
}

function buildFullRevision(
  html: string,
  manifest: HtmlSpaceManifest | null,
  observedCollections?: readonly ObservedDataCollection[],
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
  const observed = normalizeObservedCollections(observedCollections);
  const collections: Record<string, Record<string, unknown>> = Object.create(null);
  for (const name of observed.keys()) {
    collections[name] = PERMISSIVE_COLLECTION_SCHEMA;
  }
  // Initial promotion of a manifest-free page that touched Data API grants both read and write
  // so interactive pages published right after an initial list() can still write records.
  const capabilities: SpaceCapability[] = observed.size > 0 ? ["data.read", "data.write"] : [];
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

async function buildDerivedUpdateRevision(
  targetSpace: Space,
  baseRevisionId: string,
  htmlWithMeta: string,
  observedCollections?: readonly ObservedDataCollection[],
): Promise<CreateDerivedSpaceRevisionRequest> {
  const observed = normalizeObservedCollections(observedCollections);
  if (observed.size === 0) {
    return { base_revision_id: baseRevisionId, html: htmlWithMeta };
  }
  // Preserve existing collection schemas and capabilities; add only genuinely new collections
  // and only the data capabilities that preview activity actually required.
  const base = await getSpaceRevision(targetSpace.id, baseRevisionId);
  const baseCollections = base.collections ?? {};
  const mergedCollections: Record<string, Record<string, unknown>> = Object.create(null);
  for (const [name, schema] of Object.entries(baseCollections)) {
    mergedCollections[name] = schema;
  }
  let hasNewCollection = false;
  let anyWrite = false;
  for (const [name, write] of observed) {
    if (write) anyWrite = true;
    if (!Object.hasOwn(mergedCollections, name)) {
      mergedCollections[name] = PERMISSIVE_COLLECTION_SCHEMA;
      hasNewCollection = true;
    }
  }
  const mergedCapabilities = new Set<SpaceCapability>();
  for (const cap of base.capabilities) {
    if (KNOWN_SPACE_CAPABILITIES.has(cap as SpaceCapability)) {
      mergedCapabilities.add(cap as SpaceCapability);
    }
  }
  const needsRead = !mergedCapabilities.has("data.read");
  const needsWrite = anyWrite && !mergedCapabilities.has("data.write");
  if (!hasNewCollection && !needsRead && !needsWrite) {
    return { base_revision_id: baseRevisionId, html: htmlWithMeta };
  }
  if (needsRead) mergedCapabilities.add("data.read");
  if (needsWrite) mergedCapabilities.add("data.write");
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
  memoryFallbackLinks.set(locatorKey, entry);
  try {
    sessionStorage.setItem(`${FALLBACK_LINK_STORAGE_PREFIX}${locatorKey}`, JSON.stringify(entry));
  } catch {
    // Storage unavailable (private mode / quota); memoryFallbackLinks still serves this tab.
  }
  notifyHtmlSpaceLinkChange();
}

/** Reads the full remembered link entry for `locatorKey`, or null if absent/malformed. */
export function getRememberedHtmlSpaceLinkEntry(
  locatorKey: string,
): RememberedHtmlSpaceLink | null {
  if (!locatorKey) return null;
  if (memoryFallbackLinks.has(locatorKey)) {
    return memoryFallbackLinks.get(locatorKey) ?? null;
  }
  try {
    const raw = sessionStorage.getItem(`${FALLBACK_LINK_STORAGE_PREFIX}${locatorKey}`);
    if (!raw) return null;
    if (SPACE_ID_PATTERN.test(raw)) {
      return { spaceId: raw, replacedMetaId: null };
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
    return {
      spaceId: entry.spaceId,
      replacedMetaId: typeof entry.replacedMetaId === "string" ? entry.replacedMetaId : null,
    };
  } catch {
    return null;
  }
}

/** Reads the remembered Space ID override for `locatorKey` if it still matches `currentMetaId`. */
export function getRememberedHtmlSpaceLink(
  locatorKey: string,
  currentMetaId: string | null = null,
): string | null {
  const entry = getRememberedHtmlSpaceLinkEntry(locatorKey);
  if (!entry) return null;
  return entry.replacedMetaId === currentMetaId ? entry.spaceId : null;
}

export function clearRememberedHtmlSpaceLink(locatorKey: string): void {
  if (!locatorKey) return;
  memoryFallbackLinks.set(locatorKey, null);
  try {
    sessionStorage.removeItem(`${FALLBACK_LINK_STORAGE_PREFIX}${locatorKey}`);
  } catch {
    // Storage unavailable; the in-memory tombstone keeps this page consistent.
  }
  notifyHtmlSpaceLinkChange();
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

// Only embed the Space ID meta tag when the resulting HTML parses it back as real document
// metadata; otherwise keep the original HTML bytes untouched so user markup is never corrupted.
function prepareHtmlForSpace(html: string, spaceId: string): string {
  const withMeta = writeHtmlSpaceId(html, spaceId);
  return readHtmlSpaceId(withMeta) === spaceId ? withMeta : html;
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
    const htmlToPublish = prepareHtmlForSpace(html, targetSpace.id);
    assertHtmlSize(htmlToPublish);
    try {
      const revisionPayload: CreateSpaceRevisionRequest | CreateDerivedSpaceRevisionRequest =
        !manifest && targetSpace.published_revision
          ? await buildDerivedUpdateRevision(
              targetSpace,
              targetSpace.published_revision,
              htmlToPublish,
              observedCollections,
            )
          : buildFullRevision(htmlToPublish, manifest, observedCollections);
      const { id: revisionId } = await createSpaceRevision(targetSpace.id, revisionPayload);
      const published = await publishSpaceRevision(targetSpace.id, revisionId, targetSpace.version);
      updateCachedSpace(queryClient, published);
      invalidateSpaces(queryClient);
      const writeResult = await applyWriteBack(html, htmlToPublish, published.id, options);
      return {
        space: published,
        revisionId,
        created: false,
        ...writeResult,
      };
    } catch (error) {
      // Refresh cached Space metadata/version so a deliberate retry builds against the latest state.
      void queryClient.invalidateQueries({ queryKey: spaceKey(targetSpace.id) });
      throw error;
    }
  }

  const name = deriveHtmlSpaceName(html, path, manifest?.name);
  const created = await createSpace(name);
  try {
    const htmlToPublish = prepareHtmlForSpace(html, created.id);
    assertHtmlSize(htmlToPublish);
    const revisionPayload = buildFullRevision(htmlToPublish, manifest, observedCollections);
    const { id: revisionId } = await createSpaceRevision(created.id, revisionPayload);
    const published = await publishSpaceRevision(created.id, revisionId, created.version);
    updateCachedSpace(queryClient, published);
    invalidateSpaces(queryClient);
    const writeResult = await applyWriteBack(html, htmlToPublish, published.id, options);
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
