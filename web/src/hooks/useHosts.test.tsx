import { focusManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { startTransition, Suspense, useState, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  cancelHarnessLogin,
  fetchHarnessLogin,
  fetchHostsNow,
  HostModelCatalogUnavailable,
  hostModelCheckRecheckMs,
  installHarnessOnHost,
  logoutHarnessOnHost,
  refreshHarnessAccountsOnHost,
  startHarnessLogin,
  useDetectedCredentials,
  useHostFileMentions,
  useHostModelOptions,
  useHosts,
  useRefreshHarnessAccounts,
  useRetryHostModelCheck,
  useInstallHarness,
  useInstallingHarnesses,
  useStoreCredential,
  withoutSandboxHosts,
} from "./useHosts";
import * as host from "@/lib/host";
import * as capabilities from "@/lib/capabilities";
import { applyHarnessFixResult } from "@/lib/harnessFix";
import { sessionUpdatesSocket } from "@/lib/sessionUpdatesSocket";
import { ApiError } from "@/lib/sessionsApi";
import { noteRateLimited, resetRateLimitWindowForTests } from "@/lib/throttleWindow";

const fetchMock = vi.fn();

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((settle) => {
    resolve = settle;
  });
  return { promise, resolve };
}

function mockResponse(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? "OK" : "Error",
    json: async () => body,
    clone: () => mockResponse(body, status),
  } as unknown as Response;
}

const wrapper = function QueryWrapper({ children }: { children: ReactNode }) {
  const [client] = useState(
    () =>
      new QueryClient({
        defaultOptions: { queries: { retry: false } },
      }),
  );
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
};

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("harness account routes", () => {
  it("uses the encoded account refresh route and ignores old servers", async () => {
    fetchMock
      .mockResolvedValueOnce(mockResponse({ harness_accounts: { codex: { kind: "chatgpt" } } }))
      .mockResolvedValueOnce(mockResponse({}, 404))
      .mockResolvedValueOnce(mockResponse({}, 405));

    await expect(refreshHarnessAccountsOnHost("host/1")).resolves.toEqual({
      harness_accounts: { codex: { kind: "chatgpt" } },
    });
    await expect(refreshHarnessAccountsOnHost("old-host")).resolves.toBeNull();
    await expect(refreshHarnessAccountsOnHost("older-host")).resolves.toBeNull();

    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/v1/hosts/host%2F1/harnesses/accounts/refresh",
      "/v1/hosts/old-host/harnesses/accounts/refresh",
      "/v1/hosts/older-host/harnesses/accounts/refresh",
    ]);
  });

  it("uses encoded login, poll, cancel, and logout routes", async () => {
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({
          login_id: "login/1",
          verification_url: "https://auth.example.test/device",
          user_code: "ABCD-EFGH",
          expires_at: 1_798_761_600,
        }),
      )
      .mockResolvedValueOnce(mockResponse({ status: "pending", error: null, expired: false }))
      .mockResolvedValueOnce(mockResponse({}, 204))
      .mockResolvedValueOnce(mockResponse({ configured_harnesses: null, harness_accounts: null }));

    await expect(startHarnessLogin("host/1", "codex-native")).resolves.toEqual({
      kind: "started",
      login_id: "login/1",
      verification_url: "https://auth.example.test/device",
      user_code: "ABCD-EFGH",
      expires_at: 1_798_761_600,
    });
    await expect(fetchHarnessLogin("host/1", "codex-native", "login/1")).resolves.toEqual({
      status: "pending",
      error: null,
      expired: false,
    });
    await cancelHarnessLogin("host/1", "codex-native", "login/1");
    await expect(logoutHarnessOnHost("host/1", "codex-native")).resolves.toEqual({
      configured_harnesses: null,
      harness_accounts: null,
    });

    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/v1/hosts/host%2F1/harnesses/codex/login",
      "/v1/hosts/host%2F1/harnesses/codex/login/login%2F1",
      "/v1/hosts/host%2F1/harnesses/codex/login/login%2F1",
      "/v1/hosts/host%2F1/harnesses/codex/logout",
    ]);
    expect(fetchMock.mock.calls.map(([, init]) => init.method ?? "GET")).toEqual([
      "POST",
      "GET",
      "DELETE",
      "POST",
    ]);
  });

  it("preserves login_unsupported as an ApiError", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({ error: { code: "login_unsupported", message: "Update the host." } }, 409),
    );

    await expect(startHarnessLogin("host_1", "codex-native")).rejects.toMatchObject({
      status: 409,
      code: "login_unsupported",
      message: "Update the host.",
    });
  });

  it("rejects a javascript verification URL", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        login_id: "login-1",
        verification_url: "javascript:alert(1)",
        user_code: "ABCD-EFGH",
        expires_at: 1_798_761_600,
      }),
    );

    await expect(startHarnessLogin("host_1", "codex-native")).rejects.toThrow(
      "invalid sign-in link",
    );
  });

  it("uses the shared API error parser for non-string FastAPI detail", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ detail: [{ msg: "invalid" }] }, 422));

    // The shared parser reads a validation error's first message.
    await expect(startHarnessLogin("host_1", "codex-native")).rejects.toMatchObject({
      status: 422,
      message: "invalid",
    });
  });

  it.each([
    { code: "login_busy", login_id: "busy/1" },
    { error: { code: "login_busy", login_id: "busy/1" } },
  ])("returns an active login id from a busy response", async (body) => {
    fetchMock.mockResolvedValueOnce(mockResponse(body, 409));

    await expect(startHarnessLogin("host_1", "native-codex")).resolves.toEqual({
      kind: "busy",
      login_id: "busy/1",
    });
  });
});

describe("useRefreshHarnessAccounts", () => {
  it("fetches once per selected host and never while setup is disabled", async () => {
    fetchMock
      .mockResolvedValueOnce(mockResponse({ harness_accounts: {} }))
      .mockResolvedValueOnce(mockResponse({ harness_accounts: {} }));
    const { rerender } = renderHook(
      ({ hostId, enabled }) => useRefreshHarnessAccounts(hostId, enabled),
      {
        initialProps: { hostId: "host-1" as string | null, enabled: false },
        wrapper,
      },
    );

    await Promise.resolve();
    expect(fetchMock).not.toHaveBeenCalled();
    rerender({ hostId: "host-1", enabled: true });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    rerender({ hostId: "host-1", enabled: true });
    await Promise.resolve();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    rerender({ hostId: "host-2", enabled: true });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  });

  it("treats a 404 from an older server as a successful no-op", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({}, 404));
    const { result } = renderHook(() => useRefreshHarnessAccounts("old-host", true), {
      wrapper,
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toBeNull();
  });
});

describe("useHosts", () => {
  it("reads file mentions only from the selected host and fails closed", async () => {
    const advertised = { "acp:demo": true };
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({ host_id: "host/1", status: "online", workspace_file_mentions: advertised }),
      )
      .mockResolvedValueOnce(mockResponse({ host_id: "older", status: "online" }))
      .mockResolvedValueOnce(mockResponse({}, 503));
    const client = new QueryClient();
    const { result, rerender } = renderHook(({ id }) => useHostFileMentions(id), {
      initialProps: { id: null as string | null },
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    expect(fetchMock).not.toHaveBeenCalled();
    rerender({ id: "host/1" });
    await waitFor(() => expect(result.current).toEqual(advertised));
    const checkUnavailable = async (id: string, status: "success" | "error") => {
      rerender({ id });
      await waitFor(() =>
        expect(
          client.getQueryState(["host-file-mentions", id, host.getOmnigentServerIdentity()])
            ?.status,
        ).toBe(status),
      );
      expect(result.current).toBeNull();
    };
    await checkUnavailable("older", "success");
    await checkUnavailable("offline", "error");
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/v1/hosts/host%2F1",
      "/v1/hosts/older",
      "/v1/hosts/offline",
    ]);
  });

  it("expires a missed file-mention opt-out and rechecks unknown metadata on focus", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const advertised = { "acp:demo": true };
      const detail = { host_id: "host-1", status: "online" };
      const enabled = mockResponse({ ...detail, workspace_file_mentions: advertised });
      const refresh = deferred<Response>();
      fetchMock
        .mockResolvedValueOnce(enabled)
        .mockReturnValueOnce(refresh.promise)
        .mockResolvedValueOnce(enabled)
        .mockResolvedValueOnce(mockResponse({}, 503));
      const client = new QueryClient();
      const { result } = renderHook(() => useHostFileMentions(detail.host_id), {
        wrapper: ({ children }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      });
      await waitFor(() => expect(result.current).toEqual(advertised));
      await act(async () => vi.advanceTimersByTimeAsync(60_001));
      expect(fetchMock).toHaveBeenCalledTimes(2);
      expect(result.current).toEqual(advertised);
      await act(async () => refresh.resolve(mockResponse(detail)));
      await waitFor(() => expect(result.current).toBeNull());
      await act(async () => vi.advanceTimersByTimeAsync(60_001));
      expect(fetchMock).toHaveBeenCalledTimes(2);
      focusManager.setFocused(false);
      focusManager.setFocused(true);
      await waitFor(() => expect(result.current).toEqual(advertised));
      await act(async () => vi.advanceTimersByTimeAsync(60_001));
      await waitFor(() => expect(result.current).toBeNull());
      act(() =>
        applyHarnessFixResult(client, detail.host_id, { configuredHarnesses: { demo: true } }),
      );
      await act(async () => vi.advanceTimersByTimeAsync(120_000));
      expect(fetchMock).toHaveBeenCalledTimes(4);
      expect(result.current).toBeNull();
    } finally {
      focusManager.setFocused(undefined);
      vi.useRealTimers();
    }
  });

  it("does not fetch while disabled", async () => {
    renderHook(() => useHosts({ enabled: false }), { wrapper });
    await Promise.resolve();

    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("fetches hosts from /v1/hosts", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        hosts: [
          {
            host_id: "host_1",
            name: "Laptop",
            owner: "alice",
            status: "online",
            sandbox_provider: null,
          },
        ],
      }),
    );

    const { result } = renderHook(() => useHosts(), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(fetchMock.mock.calls[0][0]).toBe("/v1/hosts");
    expect(result.current.data).toEqual([
      {
        host_id: "host_1",
        name: "Laptop",
        owner: "alice",
        status: "online",
        sandbox_provider: null,
      },
    ]);
  });

  it.each([undefined, "host_sandbox", "host_other"])(
    "only exposes the selected sandbox alongside regular hosts (source=%s)",
    async (sourceHostId) => {
      // Every host picker (NewChatDialog, ForkSessionDialog,
      // ResumeWithDirectoryDialog) consumes this hook, so filtering here
      // is what keeps sandbox-backed hosts out of all of them. A host
      // with a non-null sandbox_provider is server-managed (created from
      // a managed sandbox); one without the field at all comes from an
      // older server and must be kept.
      fetchMock.mockResolvedValueOnce(
        mockResponse({
          hosts: [
            {
              host_id: "host_sandbox",
              name: "sandbox-abc123",
              owner: "alice",
              status: "online",
              sandbox_provider: "modal",
            },
            {
              host_id: "host_other",
              name: "other",
              owner: "alice",
              status: "online",
              sandbox_provider: "modal",
            },
            {
              host_id: "host_laptop",
              name: "Laptop",
              owner: "alice",
              status: "online",
              sandbox_provider: null,
            },
            {
              host_id: "host_legacy",
              name: "Old server host",
              owner: "alice",
              status: "offline",
            },
          ],
        }),
      );

      const { result } = renderHook(() => useHosts({ sourceHostId }), { wrapper });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));

      expect(result.current.data?.map((h) => h.host_id)).toEqual([
        ...(sourceHostId ? [sourceHostId] : []),
        "host_laptop",
        "host_legacy",
      ]);
    },
  );

  it("retains sandbox hosts when includeSandbox is set", async () => {
    // The chat-header HostBadge needs sandbox-backed hosts so it can
    // label them ("Databricks Sandbox"); the default filtered call must
    // stay sandbox-free for the pickers.
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        hosts: [
          {
            host_id: "host_sandbox",
            name: "managed-abc123",
            owner: "alice",
            status: "online",
            sandbox_provider: "lakebox",
          },
          {
            host_id: "host_laptop",
            name: "Laptop",
            owner: "alice",
            status: "online",
            sandbox_provider: null,
          },
        ],
      }),
    );

    const { result } = renderHook(() => useHosts({ includeSandbox: true }), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(result.current.data?.map((h) => h.host_id)).toEqual(["host_sandbox", "host_laptop"]);
  });

  it("gives filtered and unfiltered consumers their own view of the shared list", async () => {
    // The filtered (picker) and unfiltered (badge) consumers share one cached
    // host list; each observer filters its own view. If the filter leaked into
    // the shared entry, both consumers would see the same list. Mounting both
    // in ONE QueryClient and asserting they diverge guards that regression.
    // mockResolvedValue (persistent) feeds any fetch.
    fetchMock.mockResolvedValue(
      mockResponse({
        hosts: [
          {
            host_id: "host_sandbox",
            name: "managed-abc123",
            owner: "alice",
            status: "online",
            sandbox_provider: "lakebox",
          },
          {
            host_id: "host_laptop",
            name: "Laptop",
            owner: "alice",
            status: "online",
            sandbox_provider: null,
          },
        ],
      }),
    );

    const { result } = renderHook(
      () => ({
        filtered: useHosts(),
        all: useHosts({ includeSandbox: true }),
      }),
      { wrapper },
    );
    await waitFor(() => {
      expect(result.current.filtered.isSuccess).toBe(true);
      expect(result.current.all.isSuccess).toBe(true);
    });

    expect(result.current.filtered.data?.map((h) => h.host_id)).toEqual(["host_laptop"]);
    expect(result.current.all.data?.map((h) => h.host_id)).toEqual(["host_sandbox", "host_laptop"]);
  });

  it("polls /v1/hosts once for filtered and unfiltered consumers", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchMock.mockImplementation(async () =>
      mockResponse({
        hosts: [
          {
            host_id: "host_sandbox",
            name: "managed-abc123",
            owner: "alice",
            status: "online",
            sandbox_provider: "modal",
          },
        ],
      }),
    );
    try {
      const { result } = renderHook(
        () => ({
          filtered: useHosts(),
          sourced: useHosts({ sourceHostId: "host_sandbox" }),
          all: useHosts({ includeSandbox: true }),
        }),
        { wrapper },
      );
      await waitFor(() => expect(result.current.all.isSuccess).toBe(true));
      expect(result.current.filtered.data).toEqual([]);
      expect(result.current.sourced.data?.map((h) => h.host_id)).toEqual(["host_sandbox"]);
      expect(fetchMock).toHaveBeenCalledTimes(1);

      // One 60 s poll tick refetches the shared list once.
      await act(async () => vi.advanceTimersByTimeAsync(60_000));
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
      await act(async () => vi.advanceTimersByTimeAsync(1_000));
      expect(fetchMock).toHaveBeenCalledTimes(2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("polls /v1/hosts at a host-supplied interval", async () => {
    // A positive host value replaces the 60 s default poll.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    host.setOmnigentHostConfig({ pollIntervals: { hosts: 10 } });
    fetchMock.mockImplementation(async () => mockResponse({ hosts: [] }));
    try {
      const { result } = renderHook(() => useHosts(), { wrapper });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(fetchMock).toHaveBeenCalledTimes(1);

      await act(async () => vi.advanceTimersByTimeAsync(10_000));
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    } finally {
      host.setOmnigentHostConfig({});
      vi.useRealTimers();
    }
  });

  it("uses a safety refresh with healthy push and resumes polling after disconnect", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const connected = vi.spyOn(sessionUpdatesSocket, "isConnected").mockReturnValue(true);
    vi.spyOn(capabilities, "reducedUiPollingEnabled").mockReturnValue(true);
    fetchMock.mockImplementation(async () => mockResponse({ hosts: [] }));
    try {
      const { result, rerender } = renderHook(() => useHosts(), { wrapper });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));

      await act(async () => vi.advanceTimersByTimeAsync(60_000));
      expect(fetchMock).toHaveBeenCalledTimes(1);
      await act(async () => vi.advanceTimersByTimeAsync(240_000));
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));

      connected.mockReturnValue(false);
      rerender();
      await act(async () => vi.advanceTimersByTimeAsync(60_000));
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
    } finally {
      vi.useRealTimers();
    }
  });

  it.each(["flag disabled", "setup flow", "host override", "failed read"])(
    "keeps the normal polling cadence for %s despite a connected stream",
    async (scenario) => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      vi.spyOn(sessionUpdatesSocket, "isConnected").mockReturnValue(true);
      vi.spyOn(capabilities, "reducedUiPollingEnabled").mockReturnValue(
        scenario !== "flag disabled",
      );
      if (scenario === "host override")
        host.setOmnigentHostConfig({ pollIntervals: { hosts: 10 } });
      fetchMock.mockImplementation(async () =>
        mockResponse({ hosts: [] }, scenario === "failed read" ? 503 : 200),
      );
      try {
        const { result } = renderHook(
          () => useHosts({ refetchOnFocus: scenario === "setup flow" }),
          { wrapper },
        );
        await waitFor(() => expect(result.current.isFetching).toBe(false));
        expect(fetchMock).toHaveBeenCalledTimes(1);

        await act(async () =>
          vi.advanceTimersByTimeAsync(scenario === "host override" ? 10_000 : 60_000),
        );
        await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
      } finally {
        host.setOmnigentHostConfig({});
        vi.useRealTimers();
      }
    },
  );

  it("shows a freshly fetched host in the pickers without another poll, sandbox hosts excluded", async () => {
    // The connect-a-machine poll and the harness fix dialog fetch the list on demand
    // and select a host from it; the picker must list that host right away.
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const clientWrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const laptop = { host_id: "host_laptop", name: "Laptop", owner: "alice", status: "online" };
    const vm = { host_id: "host_vm", name: "Remote VM", owner: "alice", status: "online" };
    const sandbox = { ...vm, host_id: "host_sandbox", sandbox_provider: "modal" };
    fetchMock.mockResolvedValueOnce(mockResponse({ hosts: [laptop] }));
    const { result } = renderHook(() => useHosts({ refetchOnFocus: true }), {
      wrapper: clientWrapper,
    });
    await waitFor(() =>
      expect(result.current.data?.map((h) => h.host_id)).toEqual(["host_laptop"]),
    );

    fetchMock.mockResolvedValueOnce(mockResponse({ hosts: [laptop, vm, sandbox] }));
    let fetched: string[] = [];
    await act(async () => {
      fetched = (await fetchHostsNow(client)).map((h) => h.host_id);
    });
    // The refresh returns and caches the full list; only the picker's view drops sandboxes.
    expect(fetched).toEqual(["host_laptop", "host_vm", "host_sandbox"]);
    expect(
      client
        .getQueryData<{ host_id: string }[]>(["hosts", { includeSandbox: true }])
        ?.map((h) => h.host_id),
    ).toEqual(["host_laptop", "host_vm", "host_sandbox"]);
    expect(
      withoutSandboxHosts(client.getQueryData(["hosts", { includeSandbox: true }]) ?? []).map(
        (h) => h.host_id,
      ),
    ).toEqual(["host_laptop", "host_vm"]);
    await waitFor(() =>
      expect(result.current.data?.map((h) => h.host_id)).toEqual(["host_laptop", "host_vm"]),
    );
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("refetches on window focus so a missed readiness push recovers on tab return", async () => {
    // The common `omni setup` flow is: open the setup dialog, alt-tab to a
    // terminal to run the command, then tab back. If the hosts_changed WS push
    // is missed (reconnect gap, or the interval poll paused while the tab was
    // hidden), the badge would sit on a stale "needs setup" until a manual
    // reload. With `refetchOnFocus: true` (the setup flow's opt-in) useHosts
    // overrides the app-wide `refetchOnWindowFocus: false` so returning to the
    // tab refetches and the badge clears. The wrapper mirrors that global
    // default to prove the per-query override is what refires.
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
    });
    function focusWrapper({ children }: { children: ReactNode }) {
      return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    }
    const hostsBody = {
      hosts: [
        {
          host_id: "host_1",
          name: "Laptop",
          owner: "alice",
          status: "online",
          sandbox_provider: null,
        },
      ],
    };
    fetchMock.mockResolvedValue(mockResponse(hostsBody));

    const { result } = renderHook(() => useHosts({ refetchOnFocus: true }), {
      wrapper: focusWrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Drive React Query's focusManager directly — the same signal the browser
    // visibilitychange/focus listener feeds it on a real tab return (jsdom's
    // visibilityState is fixed, so we can't rely on dispatching the DOM event).
    // staleTime 0 means it refires rather than serving cache.
    focusManager.setFocused(false);
    focusManager.setFocused(true);
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    focusManager.setFocused(undefined);
  });

  it("does NOT refetch on focus by default so non-setup consumers aren't taxed", async () => {
    // The aggressive refocus refetch is opt-in (refetchOnFocus). The ~8 other
    // useHosts consumers (Sidebar, HostBadge, …) keep the 30 s stale window, so
    // a tab refocus must not refire their /v1/hosts query.
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
    });
    function focusWrapper({ children }: { children: ReactNode }) {
      return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    }
    fetchMock.mockResolvedValue(mockResponse({ hosts: [] }));

    const { result } = renderHook(() => useHosts(), { wrapper: focusWrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(fetchMock).toHaveBeenCalledTimes(1);

    focusManager.setFocused(false);
    focusManager.setFocused(true);
    // Give any (unwanted) refetch a chance to fire, then assert it didn't.
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    focusManager.setFocused(undefined);
  });

  it("surfaces an error when the request fails", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ detail: "nope" }, 503));

    const { result } = renderHook(() => useHosts(), { wrapper });
    await waitFor(() => expect(result.current.isError).toBe(true));

    expect(result.current.error).toBeInstanceOf(Error);
    expect((result.current.error as Error).message).toContain("503");
  });
});

describe("useInstallHarness + useInstallingHarnesses (concurrent installs)", () => {
  // Reproduces the "switch harness mid-install" bug: the setup dialog is one
  // persistent instance sharing a single install mutation observer. That
  // observer only remembers the LATEST mutate() call's per-call callbacks, so
  // when a user installs Codex, switches to Pi, and installs Pi before Codex
  // finishes, Codex's per-call onSettled/onSuccess are overwritten — leaving
  // Codex stuck on "Installing…" with an unpatched badge. The in-flight set and
  // the cache patch must therefore NOT ride on per-call callbacks.
  const HOST = "host_1";
  const installResult = (
    harness: string,
    readiness: Record<string, boolean | string>,
    gateway: Record<string, boolean>,
  ) =>
    mockResponse({
      object: "harness_install",
      harness,
      configured_harnesses: readiness,
      gateway_inference: gateway,
      version: null,
    });

  it("throws ApiError for a failed install request", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({ error: { code: "install_failed", message: "npm failed" } }, 502),
    );

    const error = await installHarnessOnHost(HOST, "codex-native").catch((reason) => reason);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ code: "install_failed", status: 502 });
  });

  it("keeps the first install's in-flight state and cache patch when a second starts", async () => {
    // Both hooks share ONE QueryClient — exactly the dialog's single instance.
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    function sharedWrapper({ children }: { children: ReactNode }) {
      return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    }
    // Seed the hosts cache so the readiness patch has something to write into.
    client.setQueryData(
      ["hosts", { includeSandbox: false }],
      [{ host_id: HOST, name: "Laptop", owner: "alice", status: "online" }],
    );

    const { result } = renderHook(
      () => ({
        install: useInstallHarness(HOST),
        installing: useInstallingHarnesses(HOST),
      }),
      { wrapper: sharedWrapper },
    );

    // Fire Codex's install and hold it in flight.
    const codex = deferred<Response>();
    fetchMock.mockReturnValueOnce(codex.promise);
    result.current.install.mutate("codex-native");
    await waitFor(() => expect(result.current.installing.has("codex-native")).toBe(true));

    // Now fire Pi's install (same observer) BEFORE Codex resolves.
    const pi = deferred<Response>();
    fetchMock.mockReturnValueOnce(pi.promise);
    result.current.install.mutate("pi-native");
    await waitFor(() => expect(result.current.installing.has("pi-native")).toBe(true));
    // The bug: starting Pi must NOT drop Codex from the in-flight set.
    expect(result.current.installing.has("codex-native")).toBe(true);

    // Resolve Codex: its config-level onSuccess must still patch the badge, and
    // it must leave the in-flight set even though Pi's mutate() fired last.
    // The server returns the FULL refreshed readiness map on every install (see
    // the /install route), so Codex's response already reflects Pi still
    // installing (binary-missing).
    codex.resolve(
      installResult(
        "codex-native",
        {
          "codex-native": "needs-auth",
          "pi-native": "binary-missing",
        },
        { "codex-native": false },
      ),
    );
    await waitFor(() => expect(result.current.installing.has("codex-native")).toBe(false));
    expect(result.current.installing.has("pi-native")).toBe(true); // Pi still going
    const hosts = client.getQueryData<
      {
        configured_harnesses?: Record<string, unknown>;
        gateway_inference?: Record<string, boolean> | null;
      }[]
    >(["hosts", { includeSandbox: false }]);
    expect(hosts?.[0].configured_harnesses?.["codex-native"]).toBe("needs-auth");
    expect(hosts?.[0].gateway_inference).toEqual({ "codex-native": false });

    // Resolve Pi: it clears too and its response (again the full map) reflects
    // both harnesses' final readiness.
    pi.resolve(
      installResult(
        "pi-native",
        { "codex-native": "needs-auth", "pi-native": true },
        { "codex-native": false, "pi-native": true },
      ),
    );
    await waitFor(() => expect(result.current.installing.has("pi-native")).toBe(false));
    const hosts2 = client.getQueryData<
      {
        configured_harnesses?: Record<string, unknown>;
        gateway_inference?: Record<string, boolean> | null;
      }[]
    >(["hosts", { includeSandbox: false }]);
    expect(hosts2?.[0].configured_harnesses?.["pi-native"]).toBe(true);
    // Codex's readiness is still present (the server's full map carries it).
    expect(hosts2?.[0].configured_harnesses?.["codex-native"]).toBe("needs-auth");
    expect(hosts2?.[0].gateway_inference).toEqual({
      "codex-native": false,
      "pi-native": true,
    });
  });
});

describe("useHostModelOptions", () => {
  it("loads the selected host's pre-launch catalog", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        models: [
          {
            id: "sonnet",
            model: "system.ai.claude-sonnet-4-6[1m]",
            displayName: "Sonnet 4.6",
          },
        ],
      }),
    );

    const { result } = renderHook(() => useHostModelOptions("host_1", "claude-native"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/hosts/host_1/harnesses/claude-native/model-options",
    );
    // It re-asks after "still checking", so it says it can take that answer.
    expect(new Headers(fetchMock.mock.calls[0][1]?.headers).get("X-Omnigent-Accepts-Pending")).toBe(
      "1",
    );
    expect(result.current.data?.map((model) => model.displayName)).toEqual(["Sonnet 4.6"]);
  });

  it("isolates identical host and harness catalogs across servers in one QueryClient", async () => {
    const server = vi.spyOn(host, "getOmnigentServerIdentity").mockReturnValue("server-a");
    const models = [{ id: "model-a", displayName: "Model A" }];
    fetchMock.mockResolvedValueOnce(mockResponse({ models }));
    const { result, rerender } = renderHook(
      ({ enabled }) => useHostModelOptions("host_1", "codex-native", enabled),
      { initialProps: { enabled: true }, wrapper },
    );
    await waitFor(() => expect(result.current.data).toEqual(models));
    server.mockReturnValue("server-b");
    rerender({ enabled: false });
    expect(result.current.data).toBeUndefined();
    server.mockReturnValue("server-a");
    rerender({ enabled: false });
    expect(result.current.data).toEqual(models);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("does not fetch without a selected host", async () => {
    renderHook(() => useHostModelOptions(null, "claude-native"), { wrapper });
    await Promise.resolve();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("surfaces the host probe error from a non-OK response", async () => {
    fetchMock.mockResolvedValue(
      mockResponse({ detail: "the codex model probe failed — see the host log" }, 502),
    );
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { result } = renderHook(() => useHostModelOptions("host_1", "codex-native"), {
        wrapper,
      });
      await vi.advanceTimersByTimeAsync(30_000);
      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(result.current.error?.message).toBe("the codex model probe failed — see the host log");
    } finally {
      vi.useRealTimers();
    }
  });

  it("polls the host's catalog every 15 s while mounted", async () => {
    // The host re-resolves its provider per request, so an open picker must
    // follow a provider change on the host without being remounted.
    fetchMock.mockResolvedValue(
      mockResponse({ models: [{ id: "opus", model: "claude-opus-5", displayName: "Opus 5" }] }),
    );
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { result } = renderHook(() => useHostModelOptions("host_1", "claude-native"), {
        wrapper,
      });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(fetchMock).toHaveBeenCalledTimes(1);

      await vi.advanceTimersByTimeAsync(15_000);
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    } finally {
      vi.useRealTimers();
    }
  });

  it("prefetches once, polls when selected, and stops when deselected", async () => {
    fetchMock.mockResolvedValue(mockResponse({ models: [{ id: "swe-2" }] }));
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { result, rerender } = renderHook(
        ({ enabled, poll }) => useHostModelOptions("host_1", "devin-native", enabled, { poll }),
        { wrapper, initialProps: { enabled: false, poll: false } },
      );
      await vi.advanceTimersByTimeAsync(30_000);
      expect(fetchMock).not.toHaveBeenCalled();

      rerender({ enabled: true, poll: false });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      await vi.advanceTimersByTimeAsync(30_000);
      focusManager.setFocused(false);
      focusManager.setFocused(true);
      await vi.advanceTimersByTimeAsync(100);
      expect(fetchMock).toHaveBeenCalledTimes(1);

      rerender({ enabled: true, poll: true });
      await vi.advanceTimersByTimeAsync(15_000);
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));

      rerender({ enabled: true, poll: false });
      await vi.advanceTimersByTimeAsync(30_000);
      expect(fetchMock).toHaveBeenCalledTimes(2);
      expect(result.current.data).toEqual([{ id: "swe-2" }]);
    } finally {
      focusManager.setFocused(undefined);
      vi.useRealTimers();
    }
  });

  it("does not retry a failed inactive prefetch", async () => {
    fetchMock.mockResolvedValue(mockResponse({ detail: "CLI unavailable" }, 502));
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { result } = renderHook(
        () => useHostModelOptions("host_1", "devin-native", true, { poll: false }),
        { wrapper },
      );
      await waitFor(() => expect(result.current.isError).toBe(true));
      await vi.advanceTimersByTimeAsync(60_000);
      expect(fetchMock).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([false, true])(
    "immediately recovers a failed prefetch on selection (StrictMode: %s)",
    async (reactStrictMode) => {
      fetchMock
        .mockResolvedValueOnce(mockResponse({ detail: "catalog warming up" }, 502))
        .mockResolvedValue(mockResponse({ models: [{ id: "swe-2" }] }));
      const { result, rerender } = renderHook(
        ({ poll }) => useHostModelOptions("host_1", "devin-native", true, { poll }),
        { wrapper, reactStrictMode, initialProps: { poll: false } },
      );
      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(fetchMock).toHaveBeenCalledTimes(1);

      rerender({ poll: true });
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(fetchMock).toHaveBeenCalledTimes(2);
      expect(result.current.data).toEqual([{ id: "swe-2" }]);
    },
  );

  it.each([false, true])(
    "retries a shared request while another observer is active (initiator started active: %s)",
    async (initiallyActive) => {
      let finishRequest!: (response: Response) => void;
      fetchMock
        .mockReturnValueOnce(
          new Promise<Response>((resolve) => {
            finishRequest = resolve;
          }),
        )
        .mockResolvedValue(mockResponse({ models: [{ id: "swe-2" }] }));
      const client = new QueryClient();
      const sharedWrapper = ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      );
      const initiator = renderHook(
        ({ poll }) => useHostModelOptions("host_1", "devin-native", true, { poll }),
        { wrapper: sharedWrapper, initialProps: { poll: initiallyActive } },
      );
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
      const active = renderHook(() => useHostModelOptions("host_1", "devin-native"), {
        wrapper: sharedWrapper,
      });
      initiator.rerender({ poll: false });
      finishRequest(mockResponse({ detail: "catalog warming up" }, 502));

      await waitFor(() => expect(active.result.current.isSuccess).toBe(true), { timeout: 3_000 });
      expect(fetchMock).toHaveBeenCalledTimes(2);
      expect(initiator.result.current.data).toEqual([{ id: "swe-2" }]);
    },
  );

  it.each(["host", "harness", "client"])(
    "does not borrow retries from an active observer of another %s",
    async (scope) => {
      let finishRequest!: (response: Response) => void;
      fetchMock
        .mockReturnValueOnce(
          new Promise<Response>((resolve) => {
            finishRequest = resolve;
          }),
        )
        .mockResolvedValue(mockResponse({ models: [{ id: "other-model" }] }));
      const client = new QueryClient();
      const sharedWrapper = ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      );
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const inactive = renderHook(
          () => useHostModelOptions("host_1", "devin-native", true, { poll: false }),
          { wrapper: sharedWrapper },
        );
        const active = renderHook(
          () =>
            useHostModelOptions(
              scope === "host" ? "host_2" : "host_1",
              scope === "harness" ? "claude-native" : "devin-native",
            ),
          { wrapper: scope === "client" ? wrapper : sharedWrapper },
        );
        await waitFor(() => expect(active.result.current.isSuccess).toBe(true));
        finishRequest(mockResponse({ detail: "CLI unavailable" }, 502));
        await waitFor(() => expect(inactive.result.current.isError).toBe(true));
        await vi.advanceTimersByTimeAsync(5_000);
        expect(fetchMock).toHaveBeenCalledTimes(2);
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it.each(["unmounts", "switches hosts"])(
    "stops retries when the last active observer %s",
    async (change) => {
      let finishRequest!: (response: Response) => void;
      fetchMock
        .mockReturnValueOnce(
          new Promise<Response>((resolve) => {
            finishRequest = resolve;
          }),
        )
        .mockResolvedValue(mockResponse({ models: [{ id: "other-model" }] }));
      const client = new QueryClient();
      const sharedWrapper = ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      );
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const inactive = renderHook(
          () => useHostModelOptions("host_1", "devin-native", true, { poll: false }),
          { wrapper: sharedWrapper },
        );
        const active = renderHook(({ hostId }) => useHostModelOptions(hostId, "devin-native"), {
          wrapper: sharedWrapper,
          initialProps: { hostId: "host_1" },
        });
        expect(fetchMock).toHaveBeenCalledTimes(1);
        if (change === "unmounts") active.unmount();
        else active.rerender({ hostId: "host_2" });
        finishRequest(mockResponse({ detail: "CLI unavailable" }, 502));
        await waitFor(() => expect(inactive.result.current.isError).toBe(true));
        await vi.advanceTimersByTimeAsync(5_000);
        expect(fetchMock).toHaveBeenCalledTimes(change === "unmounts" ? 1 : 2);
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it("does not restart exhausted retries while the failed harness stays selected", async () => {
    fetchMock.mockResolvedValue(mockResponse({ detail: "catalog unavailable" }, 502));
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { result, rerender } = renderHook(
        ({ poll }) => useHostModelOptions("host_1", "devin-native", true, { poll }),
        { wrapper, initialProps: { poll: false } },
      );
      await waitFor(() => expect(result.current.isError).toBe(true));
      rerender({ poll: true });
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
      await vi.advanceTimersByTimeAsync(23_000);
      expect(result.current.isError).toBe(true);
      expect(result.current.isFetching).toBe(false);
      expect(fetchMock).toHaveBeenCalledTimes(8);

      rerender({ poll: true });
      await vi.advanceTimersByTimeAsync(1_000);
      expect(fetchMock).toHaveBeenCalledTimes(8);
      rerender({ poll: false });
      await vi.advanceTimersByTimeAsync(30_000);
      expect(fetchMock).toHaveBeenCalledTimes(8);

      rerender({ poll: true });
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(9));
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps the committed retry policy when a deselection render suspends", async () => {
    let finishRequest!: (response: Response) => void;
    fetchMock
      .mockReturnValueOnce(
        new Promise<Response>((resolve) => {
          finishRequest = resolve;
        }),
      )
      .mockResolvedValue(mockResponse({ models: [{ id: "swe-2" }] }));
    const QueryWrapper = wrapper;
    const suspended = new Promise<never>(() => {});
    const onRender = vi.fn();
    const { result, rerender } = renderHook(
      ({ poll, suspend }) => {
        const query = useHostModelOptions("host_1", "devin-native", true, { poll });
        onRender(poll);
        if (suspend) throw suspended;
        return query;
      },
      {
        wrapper: ({ children }) => (
          <QueryWrapper>
            <Suspense fallback={null}>{children}</Suspense>
          </QueryWrapper>
        ),
        initialProps: { poll: true, suspend: false },
      },
    );
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    act(() => startTransition(() => rerender({ poll: false, suspend: true })));
    expect(onRender).toHaveBeenCalledWith(false);

    finishRequest(mockResponse({ detail: "catalog warming up" }, 502));
    await waitFor(() => expect(result.current.isSuccess).toBe(true), { timeout: 3_000 });
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it.each(["deselected", "unavailable"])(
    "stops retrying when the harness becomes %s during a request",
    async (state) => {
      let finishRequest!: (response: Response) => void;
      fetchMock.mockReturnValue(
        new Promise<Response>((resolve) => {
          finishRequest = resolve;
        }),
      );
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        const { result, rerender } = renderHook(
          ({ enabled, poll }) => useHostModelOptions("host_1", "devin-native", enabled, { poll }),
          { wrapper, initialProps: { enabled: true, poll: true } },
        );
        await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
        rerender({ enabled: state !== "unavailable", poll: state !== "deselected" });
        finishRequest(mockResponse({ detail: "CLI unavailable" }, 502));
        await waitFor(() => expect(result.current.isError).toBe(true));
        await vi.advanceTimersByTimeAsync(60_000);
        expect(fetchMock).toHaveBeenCalledTimes(1);
      } finally {
        vi.useRealTimers();
      }
    },
  );

  it("ends a retry sequence when deselected during backoff", async () => {
    fetchMock.mockResolvedValue(mockResponse({ detail: "CLI unavailable" }, 502));
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { result, rerender } = renderHook(
        ({ poll }) => useHostModelOptions("host_1", "devin-native", true, { poll }),
        { wrapper, initialProps: { poll: true } },
      );
      await waitFor(() => expect(result.current.failureCount).toBe(1));
      rerender({ poll: false });
      await vi.advanceTimersByTimeAsync(60_000);
      // The already-scheduled retry may finish, but must not schedule more.
      expect(fetchMock).toHaveBeenCalledTimes(2);
      expect(result.current.isError).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("useStoreCredential", () => {
  const credResult = (harness: string, readiness: Record<string, boolean | string>) =>
    mockResponse({ object: "harness_credential", harness, configured_harnesses: readiness });

  it("POSTs the harness in the path and the rest of the input as the body (no secret in the URL)", async () => {
    fetchMock.mockResolvedValueOnce(credResult("codex-native", { "codex-native": true }));
    const { result } = renderHook(() => useStoreCredential("host_1"), { wrapper });

    result.current.mutate({ harness: "codex-native", kind: "key", secret: "sk-secret" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("/v1/hosts/host_1/harnesses/codex-native/credential");
    expect(init.method).toBe("POST");
    // The secret rides in the body, never the URL, and `harness` is stripped
    // from the body (it's already in the path).
    expect(url).not.toContain("sk-secret");
    expect(JSON.parse(init.body)).toEqual({ kind: "key", secret: "sk-secret" });
  });

  it("surfaces the server's JSON `detail` on a failed write", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({ detail: "a gateway base_url must start with http:// or https://" }, 400),
    );
    const { result } = renderHook(() => useStoreCredential("host_1"), { wrapper });

    result.current.mutate({ harness: "codex-native", kind: "gateway", base_url: "ftp://nope" });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error?.message).toBe(
      "a gateway base_url must start with http:// or https://",
    );
  });

  it("falls back to the status line when the error body isn't JSON", async () => {
    fetchMock.mockResolvedValueOnce({
      ok: false,
      status: 502,
      statusText: "Bad Gateway",
      json: async () => {
        throw new Error("not json");
      },
    } as unknown as Response);
    const { result } = renderHook(() => useStoreCredential("host_1"), { wrapper });

    result.current.mutate({ harness: "codex-native", kind: "key", secret: "sk" });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error?.message).toBe("502 Bad Gateway");
  });

  it("patches the hosts cache and invalidates the detect query on success", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    function sharedWrapper({ children }: { children: ReactNode }) {
      return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
    }
    client.setQueryData(
      ["hosts", { includeSandbox: false }],
      [{ host_id: "host_1", name: "Laptop", owner: "alice", status: "online" }],
    );
    const invalidate = vi.spyOn(client, "invalidateQueries");

    const { result } = renderHook(() => useStoreCredential("host_1"), { wrapper: sharedWrapper });
    fetchMock.mockResolvedValueOnce(credResult("codex-native", { "codex-native": true }));
    result.current.mutate({ harness: "codex-native", kind: "key", secret: "sk" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    const hosts = client.getQueryData<{ configured_harnesses?: Record<string, unknown> }[]>([
      "hosts",
      { includeSandbox: false },
    ]);
    expect(hosts?.[0].configured_harnesses?.["codex-native"]).toBe(true);
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["detected-credentials", "host_1"] });
  });
});

describe("useDetectedCredentials", () => {
  it("GETs the detect endpoint and returns the credentials array", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        credentials: [{ family: "openai", source: "$OPENAI_API_KEY", env_var: "OPENAI_API_KEY" }],
      }),
    );
    const { result } = renderHook(() => useDetectedCredentials("host_1", true), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(fetchMock.mock.calls[0][0]).toBe("/v1/hosts/host_1/credentials/detected");
    expect(result.current.data).toEqual([
      { family: "openai", source: "$OPENAI_API_KEY", env_var: "OPENAI_API_KEY" },
    ]);
  });

  it("degrades to an empty list when the body omits `credentials`", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({}));
    const { result } = renderHook(() => useDetectedCredentials("host_1", true), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual([]);
  });

  it("does not fetch when disabled or without a host id", async () => {
    const disabled = renderHook(() => useDetectedCredentials("host_1", false), { wrapper });
    const noHost = renderHook(() => useDetectedCredentials(null, true), { wrapper });
    await Promise.resolve();
    expect(fetchMock).not.toHaveBeenCalled();
    disabled.unmount();
    noHost.unmount();
  });
});

describe("host model check answers", () => {
  const CATALOG_URL = "/v1/hosts/host_1/harnesses/claude-native/model-options";
  const noCatalog = (fields: Record<string, unknown>) =>
    mockResponse({ models: [], routable_models: [], ...fields });
  const checking = (retryAfterS: number) =>
    noCatalog({
      status: "pending",
      reason: "probe_pending",
      retry_after_s: retryAfterS,
      error: "Still checking which Claude models this host can use.",
    });
  const failed = (retryAfterS: number) =>
    noCatalog({
      status: "unavailable",
      reason: "probe_timeout",
      retry_after_s: retryAfterS,
      error: "Claude didn't answer the model check within 60 s on this host — see the host log.",
    });
  const ready = () =>
    mockResponse({ models: [{ id: "sonnet" }], routable_models: [], status: "ready" });

  afterEach(() => {
    resetRateLimitWindowForTests();
    focusManager.setFocused(undefined);
    vi.useRealTimers();
  });

  it.each([
    ["still checking", () => checking(5)],
    ["a failed check", () => failed(5)],
  ])("re-asks after %s while the picker keeps re-rendering", async (_answer, noCatalogYet) => {
    // Real jitter: each render must see the same re-ask delay, or the timer restarts.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchMock.mockResolvedValueOnce(noCatalogYet()).mockResolvedValue(ready());
    const { result, rerender } = renderHook(
      ({ keystroke }: { keystroke: number }) => {
        void keystroke;
        return useHostModelOptions("host_1", "claude-native");
      },
      { wrapper, initialProps: { keystroke: 0 } },
    );
    await waitFor(() => expect(result.current.error).toBeInstanceOf(HostModelCatalogUnavailable));
    // The user types for 10 s; the re-ask is due 4–6 s after the answer.
    for (let keystroke = 1; keystroke <= 10; keystroke += 1) {
      act(() => vi.advanceTimersByTime(1_000));
      rerender({ keystroke });
    }
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("re-asks within ±20% of the host's wait, never later than its 10 min backoff cap", () => {
    const pending = new HostModelCatalogUnavailable("", "pending", "probe_pending", 5_000);
    expect(hostModelCheckRecheckMs(pending, () => 0)).toBeCloseTo(4_000);
    expect(hostModelCheckRecheckMs(pending, () => 1)).toBeCloseTo(6_000);
    const longFailure = new HostModelCatalogUnavailable("", "unavailable", "probe_failed", 900_000);
    expect(hostModelCheckRecheckMs(longFailure, () => 1)).toBe(600_000);
    const unstated = new HostModelCatalogUnavailable("", "unavailable", "probe_failed", null);
    expect(hostModelCheckRecheckMs(unstated, () => 0.5)).toBeCloseTo(60_000);
    const unsupported = new HostModelCatalogUnavailable("", "unsupported", null, null);
    expect(hostModelCheckRecheckMs(unsupported)).toBe(false);
    expect(hostModelCheckRecheckMs(new Error("502 Bad Gateway"))).toBeNull();
  });

  it("shows the host's reason and re-asks on the host's schedule instead of every 15 s", async () => {
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchMock
      .mockResolvedValueOnce(checking(5))
      .mockResolvedValueOnce(failed(60))
      .mockResolvedValue(ready());
    const { result } = renderHook(() => useHostModelOptions("host_1", "claude-native"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.error).toBeInstanceOf(HostModelCatalogUnavailable));
    expect(result.current.error?.message).toBe("Loading models…");
    await act(async () => vi.advanceTimersByTimeAsync(4_000));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await act(async () => vi.advanceTimersByTimeAsync(2_500));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect((result.current.error as HostModelCatalogUnavailable).status).toBe("unavailable"),
    );
    expect(result.current.error?.message).toBe("Couldn't load models.");
    // The host's own words ride along for the picker; "still checking" keeps none.
    expect((result.current.error as HostModelCatalogUnavailable).detail).toBe(
      "Claude didn't answer the model check within 60 s on this host — see the host log.",
    );
    // The failed check waits out the host's backoff, not the 15 s poll.
    await act(async () => vi.advanceTimersByTimeAsync(55_000));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    await act(async () => vi.advanceTimersByTimeAsync(6_000));
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("keeps the host's reason on screen while the next poll is in flight", async () => {
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const slowPoll = deferred<Response>();
    fetchMock.mockResolvedValueOnce(checking(5)).mockReturnValueOnce(slowPoll.promise);
    const { result } = renderHook(() => useHostModelOptions("host_1", "claude-native"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.error).toBeInstanceOf(HostModelCatalogUnavailable));
    await act(async () => vi.advanceTimersByTimeAsync(6_000));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(result.current.isFetching).toBe(true);
    expect(result.current.isLoading).toBe(false);
    expect(result.current.error?.message).toBe("Loading models…");
    await act(async () => slowPoll.resolve(ready()));
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.error).toBeNull();
  });

  it("leaves a gateway timeout to the next poll instead of retrying it at once", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchMock.mockResolvedValue(
      mockResponse({ detail: "host 'host_1' did not resolve model options within 15s" }, 504),
    );
    const { result } = renderHook(() => useHostModelOptions("host_1", "claude-native"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    await act(async () => vi.advanceTimersByTimeAsync(14_000));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await act(async () => vi.advanceTimersByTimeAsync(2_000));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
  });

  it("finishes a still-checking lookup for a picker that doesn't poll, then stops", async () => {
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchMock.mockResolvedValueOnce(checking(5)).mockResolvedValue(ready());
    const { result } = renderHook(
      () => useHostModelOptions("host_1", "claude-native", true, { poll: false }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.error).toBeInstanceOf(HostModelCatalogUnavailable));
    await act(async () => vi.advanceTimersByTimeAsync(6_000));
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(fetchMock).toHaveBeenCalledTimes(2);
    await act(async () => vi.advanceTimersByTimeAsync(10 * 60_000));
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("stops asking once the host says the harness lists no models before launch", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchMock.mockResolvedValue(
      noCatalog({
        status: "unsupported",
        reason: "unsupported_harness",
        error: "codex doesn't list its models before launch, so new sessions use its default.",
      }),
    );
    const { result } = renderHook(() => useHostModelOptions("host_1", "codex"), { wrapper });
    await waitFor(() => expect(result.current.error).toBeInstanceOf(HostModelCatalogUnavailable));
    await act(async () => vi.advanceTimersByTimeAsync(15 * 60_000));
    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    await act(async () => vi.advanceTimersByTimeAsync(1_000));
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("asks once per re-ask while a session picker and the host picker are both open", async () => {
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchMock.mockResolvedValue(failed(60));
    const { result } = renderHook(
      () => ({
        hostPicker: useHostModelOptions("host_1", "claude-native"),
        sessionPicker: useHostModelOptions("host_1", "claude-native", true),
      }),
      { wrapper },
    );
    await waitFor(() =>
      expect(result.current.sessionPicker.error).toBeInstanceOf(HostModelCatalogUnavailable),
    );
    expect(fetchMock).toHaveBeenCalledTimes(1);
    // Re-asks at 60, 120, … 540 s: nine more requests between both surfaces.
    await act(async () => vi.advanceTimersByTimeAsync(599_000));
    expect(fetchMock).toHaveBeenCalledTimes(10);
    for (const surface of [result.current.hostPicker, result.current.sessionPicker]) {
      expect(surface.error?.message).toBe("Couldn't load models.");
    }
  });

  it("defers a re-ask that falls inside the page's rate-limit window", async () => {
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchMock.mockResolvedValueOnce(checking(5)).mockResolvedValue(ready());
    const { result } = renderHook(() => useHostModelOptions("host_1", "claude-native"), {
      wrapper,
    });
    await waitFor(() => expect(result.current.error).toBeInstanceOf(HostModelCatalogUnavailable));
    noteRateLimited(30_000);
    await act(async () => vi.advanceTimersByTimeAsync(25_000));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    // Another 429 extends the window while the re-ask waits; it waits again.
    noteRateLimited(30_000);
    await act(async () => vi.advanceTimersByTimeAsync(15_000));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await act(async () => vi.advanceTimersByTimeAsync(25_000));
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("drops a re-ask that a retry cancels while it waits out the rate-limit window", async () => {
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchMock.mockResolvedValueOnce(failed(5)).mockResolvedValue(checking(5));
    const { result } = renderHook(
      () => ({
        options: useHostModelOptions("host_1", "claude-native"),
        retry: useRetryHostModelCheck("host_1", "claude-native"),
      }),
      { wrapper },
    );
    await waitFor(() =>
      expect(result.current.options.error).toBeInstanceOf(HostModelCatalogUnavailable),
    );
    noteRateLimited(30_000);
    // The ordinary re-ask comes due inside the window and waits there.
    await act(async () => vi.advanceTimersByTimeAsync(10_000));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    act(() => result.current.retry());
    await act(async () => vi.advanceTimersByTimeAsync(21_000));
    // Once the window ends, only the retry's own request goes out.
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    await act(async () => vi.advanceTimersByTimeAsync(1_000));
    expect(fetchMock.mock.calls.map((call) => call[0])).toEqual([
      CATALOG_URL,
      `${CATALOG_URL}?refresh=true`,
    ]);
  });

  it("keeps asking for the check when the server turns the retry away with 429", async () => {
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchMock
      .mockResolvedValueOnce(failed(60))
      .mockResolvedValueOnce(mockResponse({ detail: "Too many requests" }, 429))
      .mockResolvedValue(checking(5));
    const { result } = renderHook(
      () => ({
        options: useHostModelOptions("host_1", "claude-native"),
        retry: useRetryHostModelCheck("host_1", "claude-native"),
      }),
      { wrapper },
    );
    await waitFor(() =>
      expect(result.current.options.error).toBeInstanceOf(HostModelCatalogUnavailable),
    );
    act(() => result.current.retry());
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(fetchMock.mock.calls[1][0]).toBe(`${CATALOG_URL}?refresh=true`);
    // The refused request never reached the host: its retry still forces the check.
    await act(async () => vi.advanceTimersByTimeAsync(5_000));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
    expect(fetchMock.mock.calls[2][0]).toBe(`${CATALOG_URL}?refresh=true`);
    await waitFor(() =>
      expect((result.current.options.error as HostModelCatalogUnavailable).status).toBe("pending"),
    );
  });

  it("retries once while an ordinary poll is still in flight", async () => {
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const slowPoll = deferred<Response>();
    fetchMock
      .mockResolvedValueOnce(failed(60))
      .mockReturnValueOnce(slowPoll.promise)
      .mockResolvedValue(checking(5));
    const { result } = renderHook(
      () => ({
        options: useHostModelOptions("host_1", "claude-native"),
        retry: useRetryHostModelCheck("host_1", "claude-native"),
      }),
      { wrapper },
    );
    await waitFor(() =>
      expect(result.current.options.error).toBeInstanceOf(HostModelCatalogUnavailable),
    );
    await act(async () => vi.advanceTimersByTimeAsync(61_000));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(fetchMock.mock.calls[1][0]).toBe(CATALOG_URL);
    // The reason stays up during that poll, so Try again can be clicked mid-poll.
    expect(result.current.options.error?.message).toBe("Couldn't load models.");
    act(() => {
      result.current.retry();
      result.current.retry();
    });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
    expect(fetchMock.mock.calls[2][0]).toBe(`${CATALOG_URL}?refresh=true`);
    await act(async () => slowPoll.resolve(failed(60)));
    await act(async () => vi.advanceTimersByTimeAsync(1_000));
    const forced = fetchMock.mock.calls.filter(([url]) => String(url).includes("refresh=true"));
    expect(forced).toHaveLength(1);
  });

  it("retries a failed check once, then only observes the check it started", async () => {
    vi.spyOn(Math, "random").mockReturnValue(0.5);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchMock
      .mockResolvedValueOnce(failed(60))
      .mockResolvedValueOnce(checking(5))
      .mockResolvedValueOnce(failed(120))
      .mockResolvedValue(checking(5));
    const { result } = renderHook(
      () => ({
        options: useHostModelOptions("host_1", "claude-native"),
        retry: useRetryHostModelCheck("host_1", "claude-native"),
      }),
      { wrapper },
    );
    await waitFor(() =>
      expect(result.current.options.error).toBeInstanceOf(HostModelCatalogUnavailable),
    );
    act(() => {
      result.current.retry();
      result.current.retry();
    });
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    expect(fetchMock.mock.calls[1][0]).toBe(`${CATALOG_URL}?refresh=true`);
    // The forced check failed between polls: the next poll only asks for its outcome.
    await act(async () => vi.advanceTimersByTimeAsync(6_000));
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(3));
    expect(fetchMock.mock.calls[2][0]).toBe(CATALOG_URL);
    await waitFor(() =>
      expect((result.current.options.error as HostModelCatalogUnavailable).status).toBe(
        "unavailable",
      ),
    );
    // It settles on the failure and waits out the host's longer backoff.
    await act(async () => vi.advanceTimersByTimeAsync(100_000));
    expect(fetchMock).toHaveBeenCalledTimes(3);
    // A second deliberate retry forces a new check.
    act(() => result.current.retry());
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(4));
    expect(fetchMock.mock.calls[3][0]).toBe(`${CATALOG_URL}?refresh=true`);
  });
});
