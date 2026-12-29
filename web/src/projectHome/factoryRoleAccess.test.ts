import { QueryClient } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import {
  factoryKeys,
  getFactoryOptInSettings,
  getFactorySettings,
  listIdentities,
} from "@/lib/factoryApi";
import { factoryRoleAccessRefused, subscribeFactoryRoleAccess } from "@/lib/factoryRoleAccess";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import { authenticatedFetch, getCurrentUserId } from "@/lib/identity";
import { currentWorkspaceAuthGeneration } from "@/lib/workspaceDraftOwner";

vi.mock(import("@/lib/identity"), async (importOriginal) => ({
  ...(await importOriginal()),
  authenticatedFetch: vi.fn(),
  getCurrentUserId: vi.fn(),
}));
vi.mock(import("@/lib/host"), async (importOriginal) => ({
  ...(await importOriginal()),
  getOmnigentServerIdentity: vi.fn(),
  getOmnigentHostGeneration: vi.fn(),
}));
vi.mock(import("@/lib/workspaceDraftOwner"), async (importOriginal) => ({
  ...(await importOriginal()),
  currentWorkspaceAuthGeneration: vi.fn(),
}));

let generation = 0;
beforeEach(() => {
  vi.mocked(authenticatedFetch).mockReset();
  vi.mocked(getCurrentUserId).mockReturnValue(`viewer-${generation}@example.com`);
  vi.mocked(getOmnigentServerIdentity).mockReturnValue("server-one");
  vi.mocked(getOmnigentHostGeneration).mockReturnValue(1);
  vi.mocked(currentWorkspaceAuthGeneration).mockReturnValue(++generation);
});

const alternateIdentityKeys = {
  root: (projectId: string) => ["factory", projectId, "alternate-identities"] as const,
  names: (projectId: string) => [...alternateIdentityKeys.root(projectId), "names"] as const,
};

const snapshots = {
  settings: { enabled: true },
  identities: { data: [{ id: "role", name: "Reviewer" }], next_cursor: null },
};
const readers = { settings: getFactorySettings, identities: listIdentities };

describe.each(["settings", "identities"] as const)("Factory %s role access", (resource) => {
  const otherResource = resource === "settings" ? "identities" : "settings";
  const alternateKey = resource === "settings" ? factoryKeys.optIn : alternateIdentityKeys.names;
  const read = resource === "settings" ? getFactoryOptInSettings : listIdentities;

  it("shares actual reader outcomes across namespaces and clients without changing canonical data", async () => {
    const client = new QueryClient();
    const otherClient = new QueryClient();
    onTestFinished(() => {
      client.clear();
      otherClient.clear();
    });
    const projectId = "project-one";
    const changed = vi.fn();
    const otherProjectChanged = vi.fn();
    onTestFinished(subscribeFactoryRoleAccess(projectId, changed));
    onTestFinished(subscribeFactoryRoleAccess("project-two", otherProjectChanged));
    const canonicalKey = factoryKeys[resource](projectId);
    client.setQueryData(canonicalKey, snapshots[resource]);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json({}, { status: 403 }));
    await expect(
      client.fetchQuery({
        queryKey: alternateKey(projectId),
        queryFn: async () => read(projectId),
        retry: false,
      }),
    ).rejects.toMatchObject({ status: 403 });
    expect(factoryRoleAccessRefused(projectId, resource)).toBe(true);
    expect(factoryRoleAccessRefused("project-two", resource)).toBe(false);
    expect(changed).toHaveBeenCalledTimes(1);
    expect(otherProjectChanged).not.toHaveBeenCalled();
    client.removeQueries({ queryKey: canonicalKey });
    client.setQueryData(canonicalKey, snapshots[resource]);
    expect(factoryRoleAccessRefused(projectId, resource)).toBe(true);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json(snapshots[resource]));
    await otherClient.fetchQuery({
      queryKey: alternateKey(projectId),
      queryFn: async () => read(projectId),
    });
    expect(factoryRoleAccessRefused(projectId, resource)).toBe(false);
    expect(changed).toHaveBeenCalledTimes(2);
    expect(otherProjectChanged).not.toHaveBeenCalled();
    expect(client.getQueryData(canonicalKey)).toEqual(snapshots[resource]);
  });

  it.each([401, 403, 404])(
    "retains an actual retried %s until an authorized same-resource read",
    async (status) => {
      const client = new QueryClient();
      onTestFinished(() => client.clear());
      const projectId = "retry-project";
      const queryKey = factoryKeys[resource](projectId);
      client.setQueryData(queryKey, snapshots[resource]);
      vi.mocked(authenticatedFetch)
        .mockResolvedValueOnce(Response.json({}, { status }))
        .mockResolvedValueOnce(Response.json({}, { status: 500 }));
      let refusedDuringRetry = false;
      onTestFinished(
        client.getQueryCache().subscribe((event) => {
          if (event.type === "updated" && event.action.type === "failed") {
            refusedDuringRetry = factoryRoleAccessRefused(projectId, resource);
          }
        }),
      );
      await expect(
        client.fetchQuery({
          queryKey,
          queryFn: async () => readers[resource](projectId),
          retry: 1,
          retryDelay: 0,
        }),
      ).rejects.toMatchObject({ status: 500 });
      expect(refusedDuringRetry).toBe(true);
      expect(factoryRoleAccessRefused(projectId, resource)).toBe(true);
      client.setQueryData(queryKey, snapshots[resource]);
      vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json(snapshots[otherResource]));
      await readers[otherResource](projectId);
      vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json(snapshots[resource]));
      await readers[resource]("project-two");
      expect(factoryRoleAccessRefused(projectId, resource)).toBe(true);
      vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json({}, { status: 500 }));
      await expect(read(projectId)).rejects.toMatchObject({ status: 500 });
      expect(factoryRoleAccessRefused(projectId, resource)).toBe(true);
      vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json(snapshots[resource]));
      await read(projectId);
      expect(factoryRoleAccessRefused(projectId, resource)).toBe(false);
    },
  );

  it("does not let an older in-flight success erase a newer refusal", async () => {
    const projectId = "overlapping-reads";
    let resolveResponse!: (response: Response) => void;
    vi.mocked(authenticatedFetch).mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolveResponse = resolve;
      }),
    );
    const earlierRead = readers[resource](projectId);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json({}, { status: 403 }));
    await expect(readers[resource](projectId)).rejects.toMatchObject({ status: 403 });
    resolveResponse(Response.json(snapshots[resource]));
    await earlierRead;
    expect(factoryRoleAccessRefused(projectId, resource)).toBe(true);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json(snapshots[resource]));
    await read(projectId);
    expect(factoryRoleAccessRefused(projectId, resource)).toBe(false);
  });
});

describe("Factory alternate reader role access", () => {
  it("keeps refusal when roster normalization rejects before authorized recovery", async () => {
    const projectId = "malformed-roster";
    const changed = vi.fn();
    onTestFinished(subscribeFactoryRoleAccess(projectId, changed));
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json({}, { status: 403 }));
    await expect(listIdentities(projectId)).rejects.toMatchObject({ status: 403 });
    expect(changed).toHaveBeenCalledTimes(1);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json({ data: null }));
    await expect(listIdentities(projectId)).rejects.toBeInstanceOf(TypeError);
    expect(factoryRoleAccessRefused(projectId, "identities")).toBe(true);
    expect(changed).toHaveBeenCalledTimes(1);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json(snapshots.identities));
    await expect(listIdentities(projectId)).resolves.toEqual(snapshots.identities);
    expect(factoryRoleAccessRefused(projectId, "identities")).toBe(false);
    expect(changed).toHaveBeenCalledTimes(2);
  });

  it("records opt-in 404 before its wrapper returns null and clears only after authorized recovery", async () => {
    const client = new QueryClient();
    onTestFinished(() => client.clear());
    const projectId = "opt-in-project";
    const key = factoryKeys.settings(projectId);
    client.setQueryData(key, snapshots.settings);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json({}, { status: 404 }));
    await expect(
      client.fetchQuery({
        queryKey: factoryKeys.optIn(projectId),
        queryFn: () => getFactoryOptInSettings(projectId),
      }),
    ).resolves.toBeNull();
    expect(factoryRoleAccessRefused(projectId, "settings")).toBe(true);
    expect(client.getQueryData(key)).toEqual(snapshots.settings);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json({}, { status: 500 }));
    await expect(getFactoryOptInSettings(projectId)).rejects.toMatchObject({ status: 500 });
    expect(factoryRoleAccessRefused(projectId, "settings")).toBe(true);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json(snapshots.settings));
    await getFactoryOptInSettings(projectId);
    expect(factoryRoleAccessRefused(projectId, "settings")).toBe(false);
  });

  it("records alternate-reader refusal before caller cancellation and ignores an aborted success", async () => {
    const client = new QueryClient();
    onTestFinished(() => client.clear());
    const projectId = "alternate-reader-project";
    const key = factoryKeys.identities(projectId);
    client.setQueryData(key, snapshots.identities);
    const changed = vi.fn();
    onTestFinished(subscribeFactoryRoleAccess(projectId, changed));
    const refusalBeforeCancellation = vi.fn();
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json({}, { status: 403 }));
    await expect(
      client.fetchQuery({
        queryKey: alternateIdentityKeys.names(projectId),
        queryFn: async ({ signal }) => {
          try {
            return await listIdentities(projectId, { signal });
          } catch (error) {
            refusalBeforeCancellation(factoryRoleAccessRefused(projectId, "identities"));
            void client.cancelQueries({ queryKey: alternateIdentityKeys.root(projectId) });
            throw error;
          }
        },
        retry: false,
      }),
    ).rejects.toBeDefined();
    expect(refusalBeforeCancellation).toHaveBeenCalledExactlyOnceWith(true);
    expect(factoryRoleAccessRefused(projectId, "identities")).toBe(true);
    expect(changed).toHaveBeenCalledTimes(1);
    let resolveResponse!: (response: Response) => void;
    vi.mocked(authenticatedFetch).mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolveResponse = resolve;
      }),
    );
    let pendingRead: Promise<unknown> | undefined;
    const result = client.fetchQuery({
      queryKey: alternateIdentityKeys.names(projectId),
      queryFn: ({ signal }) => {
        pendingRead = listIdentities(projectId, { signal });
        return pendingRead;
      },
      retry: false,
    });
    const cancelled = expect(result).rejects.toBeDefined();
    await client.cancelQueries({ queryKey: alternateIdentityKeys.root(projectId) });
    resolveResponse(Response.json(snapshots.identities));
    await cancelled;
    await pendingRead;
    expect(factoryRoleAccessRefused(projectId, "identities")).toBe(true);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json(snapshots.identities));
    await listIdentities(projectId);
    expect(factoryRoleAccessRefused(projectId, "identities")).toBe(false);
    expect(client.getQueryData(key)).toEqual(snapshots.identities);
  });

  it("isolates viewer/server scopes and ignores a previous viewer's late response", async () => {
    const projectId = "scope-project";
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json({}, { status: 403 }));
    await expect(getFactorySettings(projectId)).rejects.toMatchObject({ status: 403 });
    let resolveResponse!: (response: Response) => void;
    vi.mocked(authenticatedFetch).mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolveResponse = resolve;
      }),
    );
    const previousRead = getFactorySettings(projectId);
    const previousViewer = getCurrentUserId();
    vi.mocked(getCurrentUserId).mockReturnValue("other@example.com");
    vi.mocked(currentWorkspaceAuthGeneration).mockReturnValue(++generation);
    expect(factoryRoleAccessRefused(projectId, "settings")).toBe(false);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json({}, { status: 403 }));
    await expect(getFactorySettings(projectId)).rejects.toMatchObject({ status: 403 });
    expect(factoryRoleAccessRefused(projectId, "settings")).toBe(true);
    vi.mocked(getOmnigentServerIdentity).mockReturnValue("server-two");
    expect(factoryRoleAccessRefused(projectId, "settings")).toBe(false);
    vi.mocked(getOmnigentServerIdentity).mockReturnValue("server-one");
    expect(factoryRoleAccessRefused(projectId, "settings")).toBe(true);
    window.__OMNIGENT_API_BASE_PATH__ = "/another-api";
    expect(factoryRoleAccessRefused(projectId, "settings")).toBe(false);
    delete window.__OMNIGENT_API_BASE_PATH__;
    expect(factoryRoleAccessRefused(projectId, "settings")).toBe(true);
    vi.mocked(getCurrentUserId).mockReturnValue(previousViewer);
    vi.mocked(currentWorkspaceAuthGeneration).mockReturnValue(++generation);
    expect(factoryRoleAccessRefused(projectId, "settings")).toBe(true);
    resolveResponse(Response.json(snapshots.settings));
    await previousRead;
    expect(factoryRoleAccessRefused(projectId, "settings")).toBe(true);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json(snapshots.settings));
    await getFactoryOptInSettings(projectId);
    expect(factoryRoleAccessRefused(projectId, "settings")).toBe(false);
  });

  it("retains a received refusal when cancellation aborts its error body", async () => {
    const projectId = "aborted-refusal";
    const controller = new AbortController();
    const response = Response.json({}, { status: 403 });
    let rejectBody!: (reason: unknown) => void;
    vi.spyOn(response, "json").mockReturnValue(
      new Promise((_resolve, reject) => {
        rejectBody = reject;
      }),
    );
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(response);
    const result = listIdentities(projectId, { signal: controller.signal });
    await vi.waitFor(() => expect(response.json).toHaveBeenCalled());
    controller.abort();
    rejectBody(new DOMException("Aborted", "AbortError"));
    await expect(result).rejects.toMatchObject({ status: 403 });
    expect(factoryRoleAccessRefused(projectId, "identities")).toBe(true);
    vi.mocked(authenticatedFetch).mockRejectedValueOnce(new DOMException("Aborted", "AbortError"));
    await expect(listIdentities(projectId)).rejects.toMatchObject({ name: "AbortError" });
    expect(factoryRoleAccessRefused(projectId, "identities")).toBe(true);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json(snapshots.identities));
    await listIdentities(projectId);
    expect(factoryRoleAccessRefused(projectId, "identities")).toBe(false);
  });

  it("attributes a late refusal to its original viewer without refusing the new viewer", async () => {
    const projectId = "late-refusal";
    const previousViewer = getCurrentUserId();
    let resolveResponse!: (response: Response) => void;
    vi.mocked(authenticatedFetch).mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolveResponse = resolve;
      }),
    );
    const result = getFactoryOptInSettings(projectId);
    vi.mocked(getCurrentUserId).mockReturnValue("other@example.com");
    vi.mocked(currentWorkspaceAuthGeneration).mockReturnValue(++generation);
    resolveResponse(Response.json({}, { status: 403 }));
    await expect(result).rejects.toMatchObject({ status: 403 });
    expect(factoryRoleAccessRefused(projectId, "settings")).toBe(false);
    vi.mocked(getCurrentUserId).mockReturnValue(previousViewer);
    vi.mocked(currentWorkspaceAuthGeneration).mockReturnValue(++generation);
    expect(factoryRoleAccessRefused(projectId, "settings")).toBe(true);
  });

  it("keeps refusals across unidentified host remounts without accepting an old host's success", async () => {
    const projectId = "unidentified-server";
    vi.mocked(getOmnigentServerIdentity).mockReturnValue(null);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json({}, { status: 403 }));
    await expect(getFactorySettings(projectId)).rejects.toMatchObject({ status: 403 });
    vi.mocked(getOmnigentHostGeneration).mockReturnValue(2);
    expect(factoryRoleAccessRefused(projectId, "settings")).toBe(true);
    let resolveResponse!: (response: Response) => void;
    vi.mocked(authenticatedFetch).mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        resolveResponse = resolve;
      }),
    );
    const earlierRead = getFactorySettings(projectId);
    vi.mocked(getOmnigentHostGeneration).mockReturnValue(3);
    resolveResponse(Response.json(snapshots.settings));
    await earlierRead;
    expect(factoryRoleAccessRefused(projectId, "settings")).toBe(true);
    vi.mocked(authenticatedFetch).mockResolvedValueOnce(Response.json(snapshots.settings));
    await getFactoryOptInSettings(projectId);
    expect(factoryRoleAccessRefused(projectId, "settings")).toBe(false);
  });
});
