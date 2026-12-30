import { getOmnigentHostConfig, getOmnigentHostGeneration } from "./host";
import { authenticatedFetch, getCurrentUserId } from "./identity";

/** Capture the embedding and viewer before an upload can outlive either. */
export function sessionImageScope() {
  if (!getOmnigentHostConfig().fetcher) return null;
  return { host: getOmnigentHostGeneration(), viewer: getCurrentUserId() };
}

export function sessionImageKey(path: string, scope = sessionImageScope()): string {
  return JSON.stringify([scope, path]);
}

// A file id addresses immutable bytes. Bound the URLs retained across remounts.
const MAX_CACHED_IMAGES = 32;

/** The bytes ride along so a download still works after eviction revokes the URL. */
export interface CachedImage {
  url: string;
  blob: Blob;
}

const blobUrlCache = new Map<string, CachedImage>();
const inFlight = new Map<string, Promise<CachedImage>>();

export function getCachedImage(key: string): CachedImage | undefined {
  return blobUrlCache.get(key);
}

export function forgetSessionImage(key: string): void {
  const image = blobUrlCache.get(key);
  blobUrlCache.delete(key);
  if (image) URL.revokeObjectURL(image.url);
}

function cacheBlobUrl(key: string, blob: Blob): CachedImage {
  const image = { url: URL.createObjectURL(blob), blob };
  blobUrlCache.set(key, image);
  while (blobUrlCache.size > MAX_CACHED_IMAGES) {
    const oldest = blobUrlCache.keys().next();
    if (oldest.done) break;
    forgetSessionImage(oldest.value);
  }
  return image;
}

export function cacheUploadedImage(key: string, file: File): void {
  if (blobUrlCache.has(key) || inFlight.has(key)) return;
  try {
    cacheBlobUrl(key, file);
  } catch {
    // A preview failure must never turn a successful upload into a failed send.
  }
}

export function loadBlobUrl(key: string, path: string): Promise<CachedImage> {
  const cached = blobUrlCache.get(key);
  if (cached) {
    // Re-insert to mark it most-recently-used.
    blobUrlCache.delete(key);
    blobUrlCache.set(key, cached);
    return Promise.resolve(cached);
  }
  const pending = inFlight.get(key);
  if (pending) return pending;

  // authenticatedFetch routes the read to the replica holding the session's runner tunnel.
  const request = authenticatedFetch(path)
    .then((res) => (res.ok ? res.blob() : Promise.reject(new Error(`HTTP ${res.status}`))))
    .then((blob) => cacheBlobUrl(key, blob))
    .finally(() => {
      inFlight.delete(key);
    });
  inFlight.set(key, request);
  return request;
}
