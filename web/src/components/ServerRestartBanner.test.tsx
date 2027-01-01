// Guards restart detection and recovery through the real fetch layer and query cache.
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { notifyServerAnswer } from "@/lib/serverRestart";
import type * as IdentityApi from "@/lib/identity";
import type * as CapabilitiesApi from "@/lib/capabilities";
import type * as AccountsApi from "@/lib/accountsApi";
import type * as SessionsApi from "@/lib/sessionsApi";
import type * as QueryRetryApi from "@/lib/queryRetry";
import type * as BannerApi from "./ServerRestartBanner";
import type * as HostApi from "@/lib/host";

let authenticatedFetch: typeof IdentityApi.authenticatedFetch;
let fetchSignedInUserId: typeof IdentityApi.fetchSignedInUserId;
let isSignInExpired: typeof IdentityApi.isSignInExpired;
let resolveIdentity: typeof IdentityApi.resolveIdentity;
let resolveServerInfo: typeof CapabilitiesApi.resolveServerInfo;
let getMe: typeof AccountsApi.getMe;
let apiErrorFromResponse: typeof SessionsApi.apiErrorFromResponse;
let queryRetryDelay: typeof QueryRetryApi.queryRetryDelay;
let ServerRestartBanner: typeof BannerApi.ServerRestartBanner;
let setOmnigentHostConfig: typeof HostApi.setOmnigentHostConfig;

beforeEach(async () => {
  vi.resetModules();
  await act(async () => {
    ({ authenticatedFetch, fetchSignedInUserId, isSignInExpired, resolveIdentity } =
      await import("@/lib/identity"));
    ({ resolveServerInfo } = await import("@/lib/capabilities"));
    ({ getMe } = await import("@/lib/accountsApi"));
    ({ apiErrorFromResponse } = await import("@/lib/sessionsApi"));
    ({ queryRetryDelay } = await import("@/lib/queryRetry"));
    ({ ServerRestartBanner } = await import("./ServerRestartBanner"));
    ({ setOmnigentHostConfig } = await import("@/lib/host"));
  });
});

async function readText(path: string) {
  const response = await authenticatedFetch(path);
  if (!response.ok) throw await apiErrorFromResponse(response);
  return response.text();
}

function CurrentData({ path = "/v1/example" }: { path?: string }) {
  const { data } = useQuery({
    queryKey: ["restart-journey", path],
    queryFn: () => readText(path),
  });
  return <p>{data}</p>;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

it.each(["ios", "android", "browser"])("clears the native header only on iOS (%s)", (kind) => {
  vi.stubGlobal("omnigentNative", kind === "browser" ? undefined : { kind });
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ServerRestartBanner />
    </QueryClientProvider>,
  );
  act(() => {
    for (let failure = 0; failure < 3; failure++) notifyServerAnswer(true);
  });
  const notice = screen.getByRole("status");
  expect(notice).toHaveClass("fixed", "pointer-events-none", "z-50");
  if (kind === "ios") {
    expect(notice).toHaveClass(/^top-.*--omnigent-inset-top/, /^top-.*--omnigent-header-height/);
    expect(notice).not.toHaveClass("top-3");
  } else {
    expect(notice).toHaveClass("top-3");
  }
});

// A real cache journey catches missed refreshes, double-counted failures and rewritten errors.
it("shows sustained restart failures and refreshes cached data after recovery", async () => {
  vi.useFakeTimers();
  vi.spyOn(Math, "random").mockReturnValue(0.5);
  let response:
    | "before"
    | "unrelated"
    | "mixed-case-json"
    | "gateway"
    | "network"
    | "identity"
    | "account"
    | "capabilities"
    | "after" = "before";
  const networkError = new TypeError("Failed to fetch");
  vi.stubGlobal("fetch", async () => {
    if (response === "network") throw networkError;
    if (response === "identity") return Response.json({ user_id: "viewer@example.com" });
    if (response === "capabilities") return Response.json({ factory_available: false });
    if (response === "account") return Response.json({ id: "viewer", is_admin: false });
    if (response === "unrelated" || response === "mixed-case-json") {
      return new Response('{"error":{"code":"runner_unavailable","message":"Runner offline"}}', {
        status: 503,
        headers: {
          "content-type":
            response === "mixed-case-json" ? "Application/JSON; Charset=UTF-8" : "application/json",
        },
      });
    }
    if (response === "gateway")
      return new Response("Bad gateway", { status: 502, statusText: "Bad Gateway" });
    return new Response(response === "before" ? "Before restart" : "After restart");
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ServerRestartBanner />
      <CurrentData />
    </QueryClientProvider>,
  );
  await act(() => vi.advanceTimersByTimeAsync(10));
  expect(screen.getByText("Before restart")).toBeVisible();

  response = "unrelated";
  const unrelated = await apiErrorFromResponse(await authenticatedFetch("/v1/example"));
  expect(unrelated.message).toBe("Runner offline");
  expect(screen.queryByRole("status")).not.toBeInTheDocument();

  // Account requests use their own transport but still answer for this server.
  response = "network";
  await act(async () => {
    await Promise.all(
      Array.from({ length: 2 }, () =>
        expect(authenticatedFetch("/v1/sessions")).rejects.toBe(networkError),
      ),
    );
  });
  response = "account";
  await expect(getMe()).resolves.toMatchObject({ id: "viewer" });
  response = "network";
  await act(async () => {
    await expect(authenticatedFetch("/v1/extensions/catalog")).rejects.toBe(networkError);
  });
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  response = "unrelated";
  await authenticatedFetch("/v1/example");

  // Cold-start capability discovery must interrupt failures from otherwise unrelated reads.
  response = "network";
  await act(async () => {
    await Promise.all(
      Array.from({ length: 2 }, () =>
        expect(authenticatedFetch("/v1/sessions")).rejects.toBe(networkError),
      ),
    );
  });
  response = "capabilities";
  await expect(resolveServerInfo()).resolves.toMatchObject({ factory_available: false });
  response = "network";
  await act(async () => {
    await expect(authenticatedFetch("/v1/extensions/catalog")).rejects.toBe(networkError);
  });
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  response = "unrelated";
  await authenticatedFetch("/v1/example");

  // Identity reads outside authenticatedFetch must also break a nonconsecutive outage streak.
  const checkIdentityReset = async (readIdentity: () => Promise<string | null | undefined>) => {
    response = "network";
    await act(async () => {
      await Promise.all(
        Array.from({ length: 2 }, () =>
          expect(authenticatedFetch("/v1/sessions/example/stream")).rejects.toBe(networkError),
        ),
      );
    });
    response = "identity";
    await expect(readIdentity()).resolves.toBe("viewer@example.com");
    response = "network";
    await act(async () => {
      await expect(authenticatedFetch("/v1/sessions/example/stream")).rejects.toBe(networkError);
    });
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
    response = "unrelated";
    await authenticatedFetch("/v1/example");
  };
  await checkIdentityReset(resolveIdentity);
  await checkIdentityReset(fetchSignedInUserId);

  // A successful sign-in probe between stream retries must break the failure streak.
  response = "network";
  await act(async () => {
    await Promise.all(
      Array.from({ length: 2 }, () =>
        expect(authenticatedFetch("/v1/sessions/example/stream")).rejects.toBe(networkError),
      ),
    );
  });
  response = "before";
  await expect(isSignInExpired()).resolves.toBe(false);
  response = "network";
  await act(async () => {
    await expect(authenticatedFetch("/v1/sessions/example/stream")).rejects.toBe(networkError);
  });
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  response = "unrelated";
  await authenticatedFetch("/v1/example");

  response = "gateway";
  await act(async () => {
    await Promise.all(
      Array.from({ length: 2 }, async () => {
        const error = await apiErrorFromResponse(await authenticatedFetch("/v1/example"));
        expect(error.message).toBe("502 Bad Gateway");
      }),
    );
  });
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  // A real answer breaks the failure streak, even when it is an application error.
  response = "mixed-case-json";
  await act(async () => {
    await Promise.all(
      Array.from({ length: 3 }, async () => {
        const error = await apiErrorFromResponse(await authenticatedFetch("/v1/example"));
        expect(error.message).toBe("Runner offline");
        expect(error.code).toBe("runner_unavailable");
        expect(error.status).toBe(503);
      }),
    );
  });
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  response = "network";
  await act(async () => {
    await Promise.all(
      Array.from({ length: 2 }, () =>
        expect(authenticatedFetch("/v1/example")).rejects.toBe(networkError),
      ),
    );
  });
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  // An aborted sign-in check must not erase the failures before the next attempt.
  const abortedProbe = new AbortController();
  abortedProbe.abort();
  await expect(isSignInExpired(abortedProbe.signal)).resolves.toBe(false);
  response = "before";
  await expect(isSignInExpired(abortedProbe.signal)).resolves.toBe(false);
  response = "gateway";
  await act(async () => {
    const error = await apiErrorFromResponse(await authenticatedFetch("/v1/example"));
    expect(error.message).toBe("502 Bad Gateway");
  });
  expect(screen.getByRole("status")).toHaveTextContent("Omnigent is restarting");
  response = "network";
  await act(async () => {
    await expect(authenticatedFetch("/v1/example")).rejects.toBe(networkError);
  });
  expect(screen.getByRole("status")).toHaveTextContent("Omnigent is restarting");

  await act(async () => {
    await client.refetchQueries();
  });
  await act(() => vi.advanceTimersByTimeAsync(2_000));
  expect(screen.getByRole("status")).toBeVisible();
  response = "after";
  await act(() => vi.advanceTimersByTimeAsync(4_010));
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(screen.getByText("After restart")).toBeVisible();
  client.clear();
});

it("keeps probing when recovery refetches immediately hit another outage", async () => {
  vi.useFakeTimers();
  vi.spyOn(Math, "random").mockReturnValue(0.5);
  let probes = 0;
  let available = false;
  vi.stubGlobal("fetch", async (path: string) => {
    if (path === "/health") {
      probes++;
      return Response.json({ status: "ok" });
    }
    return available ? new Response(path) : new Response("Bad gateway", { status: 502 });
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ServerRestartBanner />
      <CurrentData path="/v1/example/1" />
      <CurrentData path="/v1/example/2" />
      <CurrentData path="/v1/example/3" />
    </QueryClientProvider>,
  );
  await act(() => vi.advanceTimersByTimeAsync(10));
  expect(screen.getByRole("status")).toBeVisible();

  // The healthy probe and all three failed refetches settle in one React batch.
  await act(() => vi.advanceTimersByTimeAsync(2_000));
  expect(probes).toBe(1);
  expect(screen.getByRole("status")).toBeVisible();

  available = true;
  await act(async () => {
    await authenticatedFetch("/v1/sessions/example/stream");
  });
  expect(screen.getByRole("status")).toBeVisible();
  await act(() => vi.advanceTimersByTimeAsync(60_000));
  expect(probes).toBe(2);
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(screen.getByText("/v1/example/1")).toBeVisible();
  client.clear();
});

function SidebarReads() {
  const project = useQuery({
    queryKey: ["loaded-project"],
    queryFn: () => readText("/v1/sessions?project=Stable"),
    staleTime: Infinity,
  });
  const shared = useQuery({
    queryKey: ["shared-list"],
    queryFn: () => readText("/v1/sessions?visibility=shared"),
    retry: 3,
    retryDelay: queryRetryDelay,
  });
  return (
    <aside aria-label="Sessions">
      <p>{project.data}</p>
      <p>{shared.data}</p>
      {shared.isError ? (
        <button type="button" onClick={() => void shared.refetch()}>
          Retry
        </button>
      ) : shared.isPending ? (
        <span role="status">Loading…</span>
      ) : null}
    </aside>
  );
}

// Recovery must not spend another project request after a different read retries itself.
it("keeps loaded project data when a held shared read fails and retries", async () => {
  vi.useFakeTimers();
  vi.spyOn(Math, "random").mockReturnValue(0.5);
  let projectReads = 0;
  let sharedReads = 0;
  let holdShared = true;
  let failShared = true;
  let releaseShared: (response: Response) => void = () => {
    throw new Error("The shared read has not started");
  };
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) => {
    const url = String(input);
    if (url.includes("project=Stable")) {
      return new Response(`Project request ${++projectReads}`);
    }
    if (url === "/health") return new Response("Healthy");
    sharedReads += 1;
    if (holdShared) {
      holdShared = false;
      return new Promise<Response>((resolve) => {
        releaseShared = resolve;
      });
    }
    return failShared
      ? new Response("Shared unavailable", { status: 503 })
      : new Response("Shared data");
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ServerRestartBanner />
      <SidebarReads />
    </QueryClientProvider>,
  );
  await act(() => vi.advanceTimersByTimeAsync(10));
  expect(screen.getByText("Project request 1")).toBeVisible();
  await act(async () => releaseShared(new Response("Shared unavailable", { status: 503 })));
  expect(screen.queryByText(/Omnigent is restarting/)).not.toBeInTheDocument();

  await act(() => vi.advanceTimersByTimeAsync(7_010));
  expect(screen.getByRole("button", { name: "Retry" })).toBeVisible();
  expect(screen.getByRole("status")).toHaveTextContent("Omnigent is restarting");
  failShared = false;
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await vi.advanceTimersByTimeAsync(10);
  });
  expect(screen.getByText("Shared data")).toBeVisible();
  expect(within(screen.getByRole("complementary")).queryByRole("status")).not.toBeInTheDocument();
  const sharedReadsBeforeRecovery = sharedReads;
  await act(() => vi.advanceTimersByTimeAsync(2_010));
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(projectReads).toBe(1);
  expect(sharedReads).toBe(sharedReadsBeforeRecovery);
  expect(screen.getByText("Project request 1")).toBeVisible();
  client.clear();
});

// Host fetchers and body cancellation can ignore abort; neither may stop recovery forever.
it("times out an embedded health probe that ignores abort", async () => {
  vi.useFakeTimers();
  vi.spyOn(Math, "random").mockReturnValue(0.5);
  const error = new TypeError("Failed to fetch");
  const probeSignals: AbortSignal[] = [];
  let finishFirstProbe!: (response: Response) => void;
  let finishBodyCancel!: () => void;
  let finishCurrentProbe!: (response: Response) => void;
  let finishStaleBodyCancel!: () => void;
  let dataAvailable = true;
  let dataReads = 0;
  setOmnigentHostConfig({
    fetcher: async (path, init) => {
      if (path === "/health") {
        probeSignals.push(init!.signal!);
        if (probeSignals.length === 1) {
          return new Promise<Response>((resolve) => {
            finishFirstProbe = resolve;
          });
        }
        if (probeSignals.length === 2) {
          return new Response(
            new ReadableStream({
              cancel: () =>
                new Promise<void>((resolve) => {
                  finishBodyCancel = resolve;
                }),
            }),
          );
        }
        return new Promise<Response>((resolve) => {
          finishCurrentProbe = resolve;
        });
      }
      if (path === "/v1/example") {
        dataReads += 1;
        if (dataAvailable) return new Response("Current data");
      }
      throw error;
    },
  });
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ServerRestartBanner />
      <CurrentData />
    </QueryClientProvider>,
  );
  await act(() => vi.advanceTimersByTimeAsync(10));
  expect(screen.getByText("Current data")).toBeVisible();
  await act(async () => {
    await Promise.all(
      Array.from({ length: 3 }, () =>
        expect(authenticatedFetch("/v1/restart-probe")).rejects.toBe(error),
      ),
    );
    dataAvailable = false;
    await client.refetchQueries();
  });
  expect(screen.getByRole("status")).toHaveTextContent("Omnigent is restarting");
  const readsBeforeRecovery = dataReads;
  dataAvailable = true;

  await act(() => vi.advanceTimersByTimeAsync(2_000));
  expect(probeSignals).toHaveLength(1);
  await act(() => vi.advanceTimersByTimeAsync(4_999));
  expect(probeSignals[0].aborted).toBe(false);
  expect(probeSignals).toHaveLength(1);
  await act(() => vi.advanceTimersByTimeAsync(1));
  expect(probeSignals[0].aborted).toBe(true);
  await act(() => vi.advanceTimersByTimeAsync(4_000));
  expect(probeSignals).toHaveLength(2);

  await act(async () => finishFirstProbe(new Response("Late healthy response")));
  expect(screen.getByRole("status")).toBeVisible();
  expect(dataReads).toBe(readsBeforeRecovery);
  // The second probe has headers, but its body cancellation stalls past the same deadline.
  await act(() => vi.advanceTimersByTimeAsync(5_000));
  expect(probeSignals[1].aborted).toBe(true);
  await act(() => vi.advanceTimersByTimeAsync(8_000));
  expect(probeSignals).toHaveLength(3);
  await act(async () => finishBodyCancel());
  expect(screen.getByRole("status")).toBeVisible();
  expect(dataReads).toBe(readsBeforeRecovery);

  // A successful probe cannot clear failures that arrive while its body is cancelling.
  await act(async () =>
    finishCurrentProbe(
      new Response(
        new ReadableStream({
          cancel: () =>
            new Promise<void>((resolve) => {
              finishStaleBodyCancel = resolve;
            }),
        }),
      ),
    ),
  );
  await act(async () => {
    await Promise.all(
      Array.from({ length: 3 }, () =>
        expect(authenticatedFetch("/v1/images/example")).rejects.toBe(error),
      ),
    );
  });
  await act(async () => finishStaleBodyCancel());
  expect(screen.getByRole("status")).toBeVisible();
  expect(dataReads).toBe(readsBeforeRecovery);
  await act(() => vi.advanceTimersByTimeAsync(16_000));
  expect(probeSignals).toHaveLength(4);
  await act(async () => finishCurrentProbe(new Response("Healthy")));
  await act(() => vi.advanceTimersByTimeAsync(10));
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(dataReads).toBe(readsBeforeRecovery + 1);
  expect(screen.getByText("Current data")).toBeVisible();
  client.clear();
});
