// Work the page would lose if it went away, such as unsaved edits. While any is
// registered, reloading or closing the page asks first; nothing registered leaves it alone.

/** What is unsaved: a kind from a fixed set, and its name where it is safe to show. */
export interface PendingWorkItem {
  kind: "file" | "agent";
  /** A file's own name (never a path) or an agent's name; absent when there isn't one. */
  name?: string;
}

const registered = new Map<symbol, PendingWorkItem>();
let guardInstalled = false;

function blockUnload(event: BeforeUnloadEvent): void {
  event.preventDefault();
}

/** Each distinct registered item, by kind and name, oldest first. */
export function pendingWorkItems(): PendingWorkItem[] {
  const items = new Map<string, PendingWorkItem>();
  for (const item of registered.values()) {
    const key = JSON.stringify([item.kind, item.name ?? null]);
    if (!items.has(key)) items.set(key, item);
  }
  return [...items.values()];
}

function syncGuard(): void {
  const guard = registered.size > 0;
  if (guard && !guardInstalled) window.addEventListener("beforeunload", blockUnload);
  if (!guard && guardInstalled) window.removeEventListener("beforeunload", blockUnload);
  guardInstalled = guard;
}

/** Register unsaved work until the returned release is called. Releasing twice is safe. */
export function registerPendingWork(item: PendingWorkItem): () => void {
  const token = Symbol(item.kind);
  registered.set(token, item.name ? { kind: item.kind, name: item.name } : { kind: item.kind });
  syncGuard();
  return () => {
    if (!registered.delete(token)) return;
    syncGuard();
  };
}

/** Forget all registered work and the guard, for isolated tests. */
export function resetPendingWork(): void {
  registered.clear();
  syncGuard();
}

const SEPARATORS = /[\\/]/;
const TRAILING_SEPARATORS = /[\\/]+$/;
const LEADING_DRIVE = /^[A-Za-z]:/;
// `\\server`, `\\server\share` or `//server/share`, with or without a trailing separator.
const NETWORK_SHARE_ROOT = /^[\\/]{2}[^\\/]+(?:[\\/]+[^\\/]+)?[\\/]*$/;

/**
 * The last segment of a file path, on either separator, or undefined when there is none
 * to show (a root, a drive, a network share, `.` or `..`). It never returns a path.
 */
export function pendingFileName(path: string): string | undefined {
  if (NETWORK_SHARE_ROOT.test(path)) return undefined;
  const segments = path
    .replace(LEADING_DRIVE, "")
    .replace(TRAILING_SEPARATORS, "")
    .split(SEPARATORS);
  const name = segments.at(-1) ?? "";
  if (name === "" || name === "." || name === "..") return undefined;
  return name;
}
