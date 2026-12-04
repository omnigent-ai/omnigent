// Forks made in this tab, mapped to the session each came from, until the
// sidebar first lists them.
const pendingForkSources = new Map<string, string>();

/** Remember that `forkId` was forked from `sourceId` in this tab. */
export function rememberForkSource(forkId: string, sourceId: string): void {
  pendingForkSources.set(forkId, sourceId);
}

export function hasPendingForkSources(): boolean {
  return pendingForkSources.size > 0;
}

/** Remove and return the remembered sources of the forks `isListed` accepts. */
export function takeListedForkSources(isListed: (forkId: string) => boolean): Map<string, string> {
  const listed = new Map<string, string>();
  for (const [forkId, sourceId] of pendingForkSources) {
    if (!isListed(forkId)) continue;
    listed.set(forkId, sourceId);
    pendingForkSources.delete(forkId);
  }
  return listed;
}
