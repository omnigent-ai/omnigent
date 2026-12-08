import type { QueryClient } from "@tanstack/react-query";
import { ApiError } from "@/lib/sessionsApi";

function accessRefused(error: unknown): boolean {
  return error instanceof ApiError && [401, 403, 404].includes(error.status);
}

const refusedResources = new WeakMap<QueryClient, Set<string>>();

function roleAccessResource(key: readonly unknown[]): string | null {
  const [scope, projectId, resource] = key;
  return scope === "factory" &&
    typeof projectId === "string" &&
    (resource === "settings" || resource === "identities")
    ? JSON.stringify([scope, projectId, resource])
    : null;
}

export function watchFactoryRoleAccess(client: QueryClient): void {
  if (refusedResources.has(client)) return;
  const refused = new Set<string>();
  refusedResources.set(client, refused);
  const cache = client.getQueryCache();
  for (const query of cache.getAll()) {
    const resource = roleAccessResource(query.queryKey);
    if (
      resource &&
      (accessRefused(query.state.error) || accessRefused(query.state.fetchFailureReason))
    )
      refused.add(resource);
  }
  cache.subscribe((event) => {
    if (event.type !== "updated") return;
    const resource = roleAccessResource(event.query.queryKey);
    if (!resource) return;
    if (cache.get(event.query.queryHash) !== event.query) return;
    if (
      (event.action.type === "error" || event.action.type === "failed") &&
      accessRefused(event.action.error)
    ) {
      refused.add(resource);
    } else if (event.action.type === "success" && !event.action.manual) {
      refused.delete(resource);
    }
  });
}

export function factoryRoleAccessRefused(client: QueryClient, key: readonly unknown[]): boolean {
  const resource = roleAccessResource(key);
  return !!resource && (refusedResources.get(client)?.has(resource) ?? false);
}
