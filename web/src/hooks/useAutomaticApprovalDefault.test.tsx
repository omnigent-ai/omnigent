import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO } from "@/lib/capabilities";
import { setOmnigentHostConfig } from "@/lib/host";
import { authenticatedFetch } from "@/lib/identity";
import {
  useAutomaticApprovalDefault,
  useSetAutomaticApprovalDefault,
} from "./useAutomaticApprovalDefault";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));
vi.mock("./useViewerId", () => ({ useViewerId: () => "alice" }));

let client: QueryClient;

function wrapperFor(available: boolean) {
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <CapabilitiesProvider
        info={{ ...FALLBACK_SERVER_INFO, automatic_approval_default: available }}
      >
        {children}
      </CapabilitiesProvider>
    </QueryClientProvider>
  );
}

function response(enabled: boolean): Response {
  return new Response(JSON.stringify({ enabled }), { status: 200 });
}

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { gcTime: Infinity, retry: false } } });
  setOmnigentHostConfig({ serverIdentity: "server-a" });
  vi.mocked(authenticatedFetch).mockReset();
});

afterEach(() => {
  cleanup();
  client.clear();
  setOmnigentHostConfig({});
});

it("reads the setting and keeps a saved change", async () => {
  vi.mocked(authenticatedFetch)
    .mockResolvedValueOnce(response(false))
    .mockResolvedValueOnce(response(true));
  const { result } = renderHook(
    () => ({ read: useAutomaticApprovalDefault(), write: useSetAutomaticApprovalDefault() }),
    { wrapper: wrapperFor(true) },
  );
  await waitFor(() => expect(result.current.read.query.isSuccess).toBe(true));
  expect(result.current.read.enabled).toBe(false);

  await act(() => result.current.write.mutateAsync(true));

  await waitFor(() => expect(result.current.read.enabled).toBe(true));
  expect(vi.mocked(authenticatedFetch).mock.calls[1]).toEqual([
    "/v1/settings/automatic-approval",
    expect.objectContaining({ method: "PUT", body: JSON.stringify({ enabled: true }) }),
  ]);
});

it("stays off without asking a server that lacks the setting", () => {
  const { result } = renderHook(() => useAutomaticApprovalDefault(), {
    wrapper: wrapperFor(false),
  });

  expect(result.current).toMatchObject({ available: false, enabled: false });
  expect(authenticatedFetch).not.toHaveBeenCalled();
});
