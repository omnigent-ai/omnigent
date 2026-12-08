import { QueryClient } from "@tanstack/react-query";
import { describe, expect, it, onTestFinished, vi } from "vitest";
import { factoryKeys } from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";
import { factoryRoleAccessRefused, watchFactoryRoleAccess } from "./factoryRoleAccess";

describe.each(["settings", "identities"] as const)("Factory %s role access", (resource) => {
  it("shares refusal across variants and retains it through eviction without crossing projects or clients", async () => {
    const client = new QueryClient();
    const otherClient = new QueryClient();
    onTestFinished(() => {
      client.clear();
      otherClient.clear();
    });
    watchFactoryRoleAccess(client);
    watchFactoryRoleAccess(otherClient);
    const queryKey = factoryKeys[resource]("project-one");
    const variantKey = [...queryKey, "rules"];
    client.setQueryData(queryKey, { name: "Reviewer" });
    await expect(
      client.fetchQuery({
        queryKey: variantKey,
        queryFn: () => Promise.reject(new ApiError("Refused", 403, null)),
        retry: false,
      }),
    ).rejects.toMatchObject({ status: 403 });
    expect(factoryRoleAccessRefused(client, queryKey)).toBe(true);
    expect(factoryRoleAccessRefused(client, factoryKeys[resource]("project-two"))).toBe(false);
    expect(factoryRoleAccessRefused(otherClient, queryKey)).toBe(false);
    await otherClient.fetchQuery({ queryKey, queryFn: async () => ({}) });
    await client.fetchQuery({
      queryKey: factoryKeys[resource]("project-two"),
      queryFn: async () => ({}),
    });
    expect(factoryRoleAccessRefused(client, queryKey)).toBe(true);
    client.removeQueries({ queryKey });
    client.setQueryData(queryKey, { name: "Reviewer" });
    expect(factoryRoleAccessRefused(client, queryKey)).toBe(true);
    await client.fetchQuery({ queryKey, queryFn: async () => ({ name: "Reviewer" }) });
    expect(factoryRoleAccessRefused(client, queryKey)).toBe(false);
    await expect(
      client.fetchQuery({
        queryKey,
        queryFn: () => Promise.reject(new ApiError("Refused", 403, null)),
        retry: false,
      }),
    ).rejects.toMatchObject({ status: 403 });
    expect(factoryRoleAccessRefused(client, variantKey)).toBe(true);
    await client.fetchQuery({ queryKey: variantKey, queryFn: async () => ({ pages: [] }) });
    expect(factoryRoleAccessRefused(client, queryKey)).toBe(false);
    expect(client.getQueryData(queryKey)).toEqual({ name: "Reviewer" });
  });

  it.each([401, 403, 404])("retains a retried %s until that resource succeeds", async (status) => {
    const client = new QueryClient();
    onTestFinished(() => client.clear());
    watchFactoryRoleAccess(client);
    watchFactoryRoleAccess(client);
    const projectId = "0123456789abcdef0123456789abcdef";
    const queryKey = factoryKeys[resource](projectId);
    const otherKey = factoryKeys[resource === "settings" ? "identities" : "settings"](projectId);
    const snapshot = { name: "Reviewer" };
    client.setQueryData(queryKey, snapshot);
    const read = vi
      .fn<() => Promise<typeof snapshot>>()
      .mockRejectedValueOnce(new ApiError("Refused", status, null))
      .mockRejectedValueOnce(new ApiError("Unavailable", 500, null));
    let refusedDuringRetry = false;
    const unsubscribe = client.getQueryCache().subscribe((event) => {
      if (event.type === "updated" && event.action.type === "failed") {
        refusedDuringRetry = factoryRoleAccessRefused(client, queryKey);
      }
    });
    onTestFinished(unsubscribe);
    await expect(
      client.fetchQuery({ queryKey, queryFn: read, retry: 1, retryDelay: 0 }),
    ).rejects.toMatchObject({ status: 500 });
    expect(read).toHaveBeenCalledTimes(2);
    expect(refusedDuringRetry).toBe(true);
    expect(factoryRoleAccessRefused(client, queryKey)).toBe(true);
    client.setQueryData(queryKey, snapshot);
    expect(factoryRoleAccessRefused(client, queryKey)).toBe(true);
    await expect(
      client.fetchQuery({
        queryKey,
        queryFn: () => Promise.reject(new ApiError("Unavailable", 500, null)),
        retry: false,
      }),
    ).rejects.toMatchObject({ status: 500 });
    await client.fetchQuery({ queryKey: otherKey, queryFn: async () => snapshot });
    expect(factoryRoleAccessRefused(client, queryKey)).toBe(true);
    await client.fetchQuery({ queryKey, queryFn: async () => snapshot });
    expect(factoryRoleAccessRefused(client, queryKey)).toBe(false);
  });
});
