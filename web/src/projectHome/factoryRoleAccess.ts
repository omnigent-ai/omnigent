import type { Query, QueryClient } from "@tanstack/react-query";
import { ApiError } from "@/lib/sessionsApi";

function accessRefused(error: unknown): boolean {
  return error instanceof ApiError && [401, 403, 404].includes(error.status);
}

const followedClients = new WeakSet<QueryClient>();
const refusedQueries = new WeakSet<Query>();

function roleAccessQuery(query: Query): boolean {
  const [scope, projectId, resource] = query.queryKey;
  return (
    query.queryKey.length === 3 &&
    scope === "factory" &&
    typeof projectId === "string" &&
    (resource === "settings" || resource === "identities")
  );
}

export function watchFactoryRoleAccess(client: QueryClient): void {
  if (followedClients.has(client)) return;
  followedClients.add(client);
  const cache = client.getQueryCache();
  for (const query of cache.getAll()) {
    if (
      roleAccessQuery(query) &&
      (accessRefused(query.state.error) || accessRefused(query.state.fetchFailureReason))
    )
      refusedQueries.add(query);
  }
  cache.subscribe((event) => {
    if (event.type !== "updated" || !roleAccessQuery(event.query)) return;
    if (cache.get(event.query.queryHash) !== event.query) return;
    if (
      (event.action.type === "error" || event.action.type === "failed") &&
      accessRefused(event.action.error)
    ) {
      refusedQueries.add(event.query);
    } else if (event.action.type === "success" && !event.action.manual) {
      refusedQueries.delete(event.query);
    }
  });
}

export function factoryRoleAccessRefused(client: QueryClient, key: readonly unknown[]): boolean {
  const query = client.getQueryCache().find({ queryKey: key, exact: true });
  return (
    !!query &&
    (refusedQueries.has(query) ||
      accessRefused(query.state.error) ||
      accessRefused(query.state.fetchFailureReason))
  );
}
