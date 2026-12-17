// Random per-client slice key for requests that need no particular replica. Unkeyed requests
// route by workspace id onto one replica; this spreads clients across replicas. Stored in
// localStorage (persistent in the desktop and mobile apps too), so a client stays on one replica.

import projectRoutes from "./projectRoutes.json" with { type: "json" };
import { randomUUID } from "./randomUUID.ts";

/** Request header carrying the slice key; WebSockets and media URLs use `omnigent_slice_key`. */
export const SLICE_KEY_HEADER = "X-Databricks-Omnigent-Slice-Key";
export const SLICE_KEY_PARAM = "omnigent_slice_key";

// The route inventory test checks these templates against PROJECT_SERVED_NOW.
const PROJECT_ROUTES = projectRoutes.map(([method, template]) => ({
  method,
  pattern: new RegExp("^" + template.replace(/\{\w+\}/g, "([^/]+)") + "$"),
}));

/** Return the project ID for requests currently served by the project plane. */
export function projectRoutingKey(url: string, method = "GET"): string | null {
  const path = url.split(/[?#]/, 1)[0];
  const start = path.indexOf("/v1/");
  if (start < 0 || !path.startsWith("/v1/projects/", start)) return null;
  const route = path.slice(start);
  const verb = method.toUpperCase();
  for (const candidate of PROJECT_ROUTES) {
    if (candidate.method !== verb) continue;
    const match = route.match(candidate.pattern);
    if (match) return decodeURIComponent(match[1]);
  }
  return null;
}

const STORAGE_KEY = "omnigent:routing-key";
const KEY_RE = /^[0-9a-f]{32}$/;

let clientKey: string | null = null;

function readStoredKey(): string | null {
  if (typeof window === "undefined") return null;
  try {
    const stored = window.localStorage.getItem(STORAGE_KEY);
    return stored !== null && KEY_RE.test(stored) ? stored : null;
  } catch {
    return null;
  }
}

function writeStoredKey(key: string): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(STORAGE_KEY, key);
  } catch {
    // Without storage the key still holds for this page.
  }
}

/** This client's random slice key, created and stored on first use. */
export function clientRoutingKey(): string {
  if (clientKey !== null) return clientKey;
  clientKey = readStoredKey();
  if (clientKey === null) {
    clientKey = randomUUID().replace(/-/g, "");
    writeStoredKey(clientKey);
  }
  return clientKey;
}
