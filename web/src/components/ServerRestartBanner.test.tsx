// Guards restart detection and recovery through the real fetch layer and query cache.
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import {
  authenticatedFetch,
  fetchSignedInUserId,
  isSignInExpired,
  resolveIdentity,
} from "@/lib/identity";
import { apiErrorFromResponse } from "@/lib/sessionsApi";
import { queryRetryDelay } from "@/lib/queryRetry";
import { ServerRestartBanner } from "./ServerRestartBanner";
import { MemoryRouter } from "react-router-dom";
import { OmnigentApp } from "@/embed";
import { getEmbedRoot, setOmnigentHostConfig } from "@/lib/host";

async function readText(path: string) {
  const response = await authenticatedFetch(path);
  if (!response.ok) throw await apiErrorFromResponse(response);
  return response.text();
}

function CurrentData() {
  const { data } = useQuery({
    queryKey: ["restart-journey"],
    queryFn: () => readText("/v1/example"),
  });
  return <p>{data}</p>;
}

afterEach(() => {
  cleanup();
  setOmnigentHostConfig({});
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

// A real cache journey catches missed refreshes, double-counted failures and rewritten errors.
it("shows sustained restart failures and refreshes cached data after recovery", async () => {
  vi.useFakeTimers();
  vi.spyOn(Math, "random").mockReturnValue(0.5);
  let response:
    "before" | "unrelated" | "mixed-case-json" | "gateway" | "network" | "identity" | "after" =
    "before";
  const networkError = new TypeError("Failed to fetch");
  vi.stubGlobal("fetch", async () => {
    if (response === "network") throw networkError;
    if (response === "identity") return Response.json({ user_id: "viewer@example.com" });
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

// Native embeds need both scoped styles and the app surface's stacking context.
it("keeps the native embed restart notice inside the themed app scope", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("omnigentDesktop", { kind: "electron" });
  const error = new TypeError("Failed to fetch");
  const fetcher = async (input: RequestInfo | URL) => {
    if (String(input).includes("/v1/restart-probe")) throw error;
    return new Promise<Response>(() => {});
  };
  render(
    <MemoryRouter>
      <OmnigentApp fetcher={fetcher} isDarkMode />
    </MemoryRouter>,
  );
  await act(async () => {
    await Promise.all(
      Array.from({ length: 3 }, () =>
        expect(authenticatedFetch("/v1/restart-probe")).rejects.toBe(error),
      ),
    );
  });
  const notice = screen.getByText("Omnigent is restarting. Your session will resume shortly.");
  expect(notice.closest(".omnigent-app")).not.toBeNull();
  expect(getEmbedRoot()).toContainElement(notice);
});
