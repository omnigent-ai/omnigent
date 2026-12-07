// Guards restart detection and recovery through the real fetch layer and query cache.
import { act, cleanup, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { afterEach, expect, it, vi } from "vitest";
import { authenticatedFetch } from "@/lib/identity";
import { apiErrorFromResponse } from "@/lib/sessionsApi";
import { ServerRestartBanner } from "./ServerRestartBanner";

function CurrentData() {
  const { data } = useQuery({
    queryKey: ["restart-journey"],
    queryFn: async () => (await authenticatedFetch("/v1/example")).text(),
  });
  return <p>{data}</p>;
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

// A real cache journey catches missed refreshes and double-counted failures across layers.
it("shows sustained restart failures and refreshes cached data after recovery", async () => {
  vi.useFakeTimers();
  vi.spyOn(Math, "random").mockReturnValue(0.5);
  let response: "before" | "unrelated" | "gateway" | "network" | "after" = "before";
  vi.stubGlobal("fetch", async () => {
    if (response === "network") throw new TypeError("Failed to fetch");
    if (response === "unrelated") {
      return new Response('{"error":{"code":"runner_unavailable","message":"Runner offline"}}', {
        status: 503,
        headers: { "content-type": "application/json" },
      });
    }
    if (response === "gateway") return new Response("Bad gateway", { status: 502 });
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

  response = "gateway";
  await act(async () => {
    await Promise.all(
      Array.from({ length: 2 }, async () => {
        const error = await apiErrorFromResponse(await authenticatedFetch("/v1/example"));
        expect(error.message).toMatch(/restarting/);
      }),
    );
  });
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  // A real answer breaks the failure streak, even when it is an application error.
  response = "unrelated";
  await authenticatedFetch("/v1/example");
  response = "network";
  await act(async () => {
    await Promise.all(
      Array.from({ length: 2 }, () =>
        expect(authenticatedFetch("/v1/example")).rejects.toThrow(TypeError),
      ),
    );
  });
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  response = "gateway";
  await act(async () => {
    await authenticatedFetch("/v1/example");
  });
  expect(screen.getByRole("status")).toHaveTextContent("Omnigent is restarting");

  await act(() => vi.advanceTimersByTimeAsync(2_000));
  expect(screen.getByRole("status")).toBeVisible();
  response = "after";
  await act(() => vi.advanceTimersByTimeAsync(4_010));
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(screen.getByText("After restart")).toBeVisible();
  client.clear();
});
