// Guards the automatic approval setting's cache: per viewer, capability-gated, race-safe.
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
  useAutomaticApprovalDefaultFor,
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

it("keeps a saved change over a read that started before it", async () => {
  let answerRead: (value: Response) => void = () => {};
  vi.mocked(authenticatedFetch)
    .mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        answerRead = resolve;
      }),
    )
    .mockResolvedValueOnce(response(true));
  const { result } = renderHook(
    () => ({ read: useAutomaticApprovalDefault(), write: useSetAutomaticApprovalDefault() }),
    { wrapper: wrapperFor(true) },
  );
  await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledOnce());

  await act(() => result.current.write.mutateAsync(true));
  await act(async () => answerRead(response(false)));

  expect(result.current.read).toMatchObject({ loaded: true, enabled: true });
  expect(vi.mocked(authenticatedFetch).mock.calls[1]).toEqual([
    "/v1/settings/automatic-approval",
    expect.objectContaining({ method: "PUT", body: JSON.stringify({ enabled: true }) }),
  ]);
});

it("rereads the setting after a failed save", async () => {
  vi.mocked(authenticatedFetch)
    .mockResolvedValueOnce(response(false))
    .mockResolvedValueOnce(new Response("{}", { status: 502 }))
    .mockResolvedValueOnce(response(true));
  const { result } = renderHook(
    () => ({ read: useAutomaticApprovalDefault(), write: useSetAutomaticApprovalDefault() }),
    { wrapper: wrapperFor(true) },
  );
  await waitFor(() => expect(result.current.read.loaded).toBe(true));

  await act(() => result.current.write.mutateAsync(true).catch(() => {}));

  await waitFor(() => expect(result.current.read.enabled).toBe(true));
  expect(authenticatedFetch).toHaveBeenCalledTimes(3);
});

it("waits for the viewer before reading", () => {
  const { result } = renderHook(() => useAutomaticApprovalDefaultFor(null), {
    wrapper: wrapperFor(true),
  });

  expect(result.current).toMatchObject({ available: true, loaded: false, enabled: false });
  expect(authenticatedFetch).not.toHaveBeenCalled();
});

it("stays off without asking a server that lacks the setting", () => {
  const { result } = renderHook(() => useAutomaticApprovalDefault(), {
    wrapper: wrapperFor(false),
  });

  expect(result.current).toMatchObject({ available: false, enabled: false });
  expect(authenticatedFetch).not.toHaveBeenCalled();
});
