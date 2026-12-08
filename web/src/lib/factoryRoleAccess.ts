import { getApiBasePath } from "./basePath";
import { durableServerScope } from "./durableServerScope";
import { getOmnigentHostGeneration } from "./host";
import { getCurrentUserId } from "./identity";
import { ApiError } from "./sessionsApi";
import { currentWorkspaceAuthGeneration, subscribeWorkspaceUser } from "./workspaceDraftOwner";

type RoleResource = "settings" | "identities";

const refusedResources = new Map<string, number>();
const listeners = new Map<string, Set<() => void>>();
let readSequence = 0;

function accessScope(): string {
  return JSON.stringify([durableServerScope() ?? [null, getApiBasePath()], getCurrentUserId()]);
}

function resourceKey(scope: string, projectId: string, resource: RoleResource): string {
  return JSON.stringify([scope, projectId, resource]);
}

export function factoryRoleAccessRefused(projectId: string, resource: RoleResource): boolean {
  return refusedResources.has(resourceKey(accessScope(), projectId, resource));
}

export function subscribeFactoryRoleAccess(projectId: string, changed: () => void): () => void {
  let projectListeners = listeners.get(projectId);
  if (!projectListeners) {
    projectListeners = new Set();
    listeners.set(projectId, projectListeners);
  }
  projectListeners.add(changed);
  const unsubscribeIdentity = subscribeWorkspaceUser(changed);
  return () => {
    unsubscribeIdentity();
    projectListeners.delete(changed);
    if (projectListeners.size === 0) listeners.delete(projectId);
  };
}

export async function readFactoryRoleResource<T>(
  projectId: string,
  resource: RoleResource,
  read: () => Promise<T>,
  signal?: AbortSignal,
): Promise<T> {
  const scope = accessScope();
  const generation = currentWorkspaceAuthGeneration();
  const hostGeneration = durableServerScope() === null ? getOmnigentHostGeneration() : null;
  const started = ++readSequence;
  const key = resourceKey(scope, projectId, resource);
  function record(refused: boolean) {
    if (
      !refused &&
      (signal?.aborted ||
        scope !== accessScope() ||
        generation !== currentWorkspaceAuthGeneration() ||
        (hostGeneration !== null && hostGeneration !== getOmnigentHostGeneration()) ||
        started < (refusedResources.get(key) ?? 0))
    )
      return;
    const previous = refusedResources.has(key);
    if (refused) refusedResources.set(key, Math.max(started, refusedResources.get(key) ?? 0));
    else refusedResources.delete(key);
    if (previous !== refused && scope === accessScope()) {
      for (const changed of listeners.get(projectId) ?? []) changed();
    }
  }
  try {
    const value = await read();
    record(false);
    return value;
  } catch (error) {
    if (error instanceof ApiError && [401, 403, 404].includes(error.status)) record(true);
    throw error;
  }
}
