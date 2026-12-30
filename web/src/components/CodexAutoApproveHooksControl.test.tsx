import { QueryClient, QueryClientProvider, type QueryClientConfig } from "@tanstack/react-query";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { ApiError } from "@/lib/apiError";
import type * as HostApi from "@/lib/host";
import { authenticatedFetch } from "@/lib/identity";
import { APP_QUERY_DEFAULTS, isRetryableRequestError } from "@/lib/queryRetry";
import { CodexAutoApproveHooksControl } from "./CodexAutoApproveHooksControl";

const scope = vi.hoisted(() => ({
  viewer: "local" as string | null,
  server: "server-a" as string | null,
  generation: 1,
}));

// Identity and transport belong to the host, not the preference control.
vi.mock("@/hooks/useViewerId", () => ({ useViewerId: () => scope.viewer }));
vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));
vi.mock("@/lib/host", async (importOriginal) => ({
  ...(await importOriginal<typeof HostApi>()),
  getOmnigentServerIdentity: () => scope.server,
  getOmnigentHostGeneration: () => scope.generation,
}));

const PATH = "/v1/settings/codex-auto-approve-hooks";
const LABEL = "Automatically approve Codex hook reviews";
const RETRY = "Retry loading Codex hook review setting";
const clients: QueryClient[] = [];
const preferenceKey = () => [
  "codex-auto-approve-hooks",
  scope.server ?? `mount:${scope.generation}`,
  scope.viewer,
];

beforeEach(() => {
  vi.resetAllMocks();
  scope.viewer = "local";
  scope.server = "server-a";
  scope.generation = 1;
});

afterEach(() => {
  cleanup();
  for (const client of clients) client.clear();
  clients.length = 0;
});

type QueryOptionDefaults = NonNullable<NonNullable<QueryClientConfig["defaultOptions"]>["queries"]>;

function mount(queries: QueryOptionDefaults = { retry: false }) {
  const client = new QueryClient({ defaultOptions: { queries } });
  clients.push(client);
  const content = () => (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <CodexAutoApproveHooksControl />
      </MemoryRouter>
    </QueryClientProvider>
  );
  const view = render(content());
  return { client, rerender: () => view.rerender(content()) };
}

it("loads the default-off preference for the single-user local viewer", async () => {
  vi.mocked(authenticatedFetch).mockResolvedValue(Response.json({ enabled: false }));
  const { client } = mount();
  await waitFor(() => expect(screen.getByRole("switch", { name: LABEL })).toBeEnabled());
  expect(screen.getByRole("switch", { name: LABEL })).not.toBeChecked();
  expect(authenticatedFetch).toHaveBeenCalledWith(PATH, { signal: expect.any(AbortSignal) });
  expect(client.getQueryData(preferenceKey())).toEqual({ enabled: false });
  expect(screen.getByText(/Does not change tool approval or sandbox settings/)).toBeVisible();
});

it("waits for viewer identity before loading", async () => {
  scope.viewer = null;
  vi.mocked(authenticatedFetch).mockResolvedValue(Response.json({ enabled: false }));
  const { rerender } = mount();
  expect(screen.queryByRole("switch")).toBeNull();
  expect(authenticatedFetch).not.toHaveBeenCalled();
  scope.viewer = "local";
  rerender();
  await waitFor(() => expect(screen.getByRole("switch", { name: LABEL })).toBeEnabled());
});

it("saves true and false and uses the saved response without an extra GET", async () => {
  vi.mocked(authenticatedFetch).mockImplementation(async (_input, init) =>
    Response.json(init?.method === "PUT" ? JSON.parse(String(init.body)) : { enabled: false }),
  );
  const { client } = mount();
  await waitFor(() => expect(screen.getByRole("switch", { name: LABEL })).toBeEnabled());
  fireEvent.click(screen.getByRole("switch", { name: LABEL }));
  await waitFor(() => expect(screen.getByRole("switch", { name: LABEL })).toBeChecked());
  await waitFor(() => expect(screen.getByRole("switch", { name: LABEL })).toBeEnabled());
  fireEvent.click(screen.getByRole("switch", { name: LABEL }));
  await waitFor(() => expect(screen.getByRole("switch", { name: LABEL })).not.toBeChecked());
  await waitFor(() => expect(screen.getByRole("switch", { name: LABEL })).toBeEnabled());
  for (const enabled of [true, false]) {
    expect(authenticatedFetch).toHaveBeenCalledWith(PATH, {
      method: "PUT",
      retryRateLimited: false,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled }),
    });
  }
  expect(authenticatedFetch).toHaveBeenCalledTimes(3);
  expect(client.getQueryData(preferenceKey())).toEqual({ enabled: false });
});

it("disables the switch while loading, refetching and saving", async () => {
  let finish!: (response: Response) => void;
  vi.mocked(authenticatedFetch).mockImplementation(
    () =>
      new Promise<Response>((resolve) => {
        finish = resolve;
      }),
  );
  const { client } = mount();
  expect(screen.getByRole("switch", { name: LABEL })).toBeDisabled();
  await act(async () => finish(Response.json({ enabled: true })));
  await waitFor(() => expect(screen.getByRole("switch", { name: LABEL })).toBeEnabled());

  let refetch!: Promise<void>;
  act(() => {
    refetch = client.refetchQueries({ queryKey: preferenceKey(), exact: true });
  });
  await waitFor(() => expect(screen.getByRole("switch", { name: LABEL })).toBeDisabled());
  expect(screen.getByRole("switch", { name: LABEL })).toBeChecked();
  await act(async () => {
    finish(Response.json({ enabled: true }));
    await refetch;
  });
  await waitFor(() => expect(screen.getByRole("switch", { name: LABEL })).toBeEnabled());
  fireEvent.click(screen.getByRole("switch", { name: LABEL }));
  await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(3));
  expect(screen.getByRole("switch", { name: LABEL })).toBeDisabled();
  expect(screen.getByRole("switch", { name: LABEL })).toBeChecked();
  await act(async () => finish(Response.json({ enabled: false })));
  await waitFor(() => expect(screen.getByRole("switch", { name: LABEL })).toBeEnabled());
  expect(screen.getByRole("switch", { name: LABEL })).not.toBeChecked();
});

it("hides the setting when an older server returns 404", async () => {
  vi.mocked(authenticatedFetch).mockResolvedValue(new Response(null, { status: 404 }));
  const { client } = mount();
  await waitFor(() => expect(client.getQueryState(preferenceKey())?.status).toBe("success"));
  expect(client.getQueryData(preferenceKey())).toBeNull();
  expect(screen.queryByText(LABEL)).toBeNull();
  expect(screen.queryByRole("switch")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});

it.each([401, 403])("does not retry GET %s with application query defaults", async (status) => {
  vi.mocked(authenticatedFetch).mockResolvedValue(new Response(null, { status }));
  const { client } = mount(APP_QUERY_DEFAULTS);
  await waitFor(() => expect(client.getQueryState(preferenceKey())?.status).toBe("error"));
  const error = client.getQueryState(preferenceKey())?.error;
  expect(error).toBeInstanceOf(ApiError);
  expect(error).toMatchObject({ status });
  expect(isRetryableRequestError(error)).toBe(false);
  expect(authenticatedFetch).toHaveBeenCalledTimes(1);
});

it.each([
  {
    label: "application defaults",
    queries: { ...APP_QUERY_DEFAULTS, retryDelay: 0 },
    attempts: 4,
  },
  { label: "explicit retry opt-out", queries: { retry: false }, attempts: 1 },
])("limits GET 500 with $label to $attempts attempts", async ({ queries, attempts }) => {
  vi.mocked(authenticatedFetch).mockImplementation(async () => new Response(null, { status: 500 }));
  const { client } = mount(queries);
  await waitFor(() => expect(client.getQueryState(preferenceKey())?.status).toBe("error"));
  expect(client.getQueryState(preferenceKey())?.error).toMatchObject({ status: 500 });
  expect(authenticatedFetch).toHaveBeenCalledTimes(attempts);
});

it("hides the setting without a follow-up GET or alert when PUT returns 404", async () => {
  vi.mocked(authenticatedFetch)
    .mockResolvedValueOnce(Response.json({ enabled: false }))
    .mockResolvedValueOnce(new Response(null, { status: 404 }));
  const { client } = mount();
  await waitFor(() => expect(screen.getByRole("switch", { name: LABEL })).toBeEnabled());
  fireEvent.click(screen.getByRole("switch", { name: LABEL }));
  await waitFor(() => expect(client.getQueryData(preferenceKey())).toBeNull());
  await waitFor(() => expect(client.isMutating()).toBe(0));
  expect(client.getQueryState(preferenceKey())?.status).toBe("success");
  expect(client.isFetching()).toBe(0);
  expect(screen.queryByText(LABEL)).toBeNull();
  expect(screen.queryByRole("switch")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(authenticatedFetch).toHaveBeenCalledTimes(2);
  expect(authenticatedFetch).toHaveBeenNthCalledWith(2, PATH, {
    method: "PUT",
    retryRateLimited: false,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ enabled: true }),
  });
});

it("shows a load error and recovers with Retry", async () => {
  vi.mocked(authenticatedFetch)
    .mockResolvedValueOnce(new Response(null, { status: 500 }))
    .mockResolvedValueOnce(Response.json({ enabled: false }));
  mount();
  expect(await screen.findByRole("alert")).toHaveTextContent(
    "Could not load Codex hook review setting.",
  );
  expect(screen.queryByRole("switch")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: RETRY }));
  await waitFor(() => expect(screen.getByRole("switch", { name: LABEL })).toBeEnabled());
  expect(screen.getByRole("switch", { name: LABEL })).not.toBeChecked();
  expect(screen.queryByRole("alert")).toBeNull();
});

it.each(["retry", "refetch"])(
  "keeps an uncertain save unknown until a fresh GET succeeds via %s",
  async (recovery) => {
    let finishReconcile!: (response: Response) => void;
    vi.mocked(authenticatedFetch)
      .mockResolvedValueOnce(Response.json({ enabled: false }))
      .mockRejectedValueOnce(new Error("Connection lost"))
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            finishReconcile = resolve;
          }),
      );
    const { client } = mount();
    await waitFor(() => expect(screen.getByRole("switch", { name: LABEL })).toBeEnabled());
    fireEvent.click(screen.getByRole("switch", { name: LABEL }));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(3));
    expect(screen.queryByRole("switch")).toBeNull();
    expect(client.getQueryData(preferenceKey())).toBeUndefined();
    await act(async () => finishReconcile(new Response(null, { status: 500 })));
    expect(await screen.findByRole("button", { name: RETRY })).toBeEnabled();
    expect(screen.queryByRole("switch")).toBeNull();
    expect(
      screen.getByText(/Could not confirm the Codex hook review setting change/),
    ).toBeVisible();

    vi.mocked(authenticatedFetch).mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finishReconcile = resolve;
        }),
    );
    if (recovery === "retry") fireEvent.click(screen.getByRole("button", { name: RETRY }));
    else
      act(() => {
        void client.refetchQueries({ queryKey: preferenceKey(), exact: true });
      });
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(4));
    expect(screen.queryByRole("switch")).toBeNull();
    await act(async () => finishReconcile(Response.json({ enabled: true })));
    await waitFor(() => expect(screen.getByRole("switch", { name: LABEL })).toBeEnabled());
    expect(screen.getByRole("switch", { name: LABEL })).toBeChecked();
    expect(client.getQueryData(preferenceKey())).toEqual({ enabled: true });
    expect(screen.queryByRole("button", { name: RETRY })).toBeNull();
  },
);

it.each(["viewer", "server", "mount"] as const)(
  "isolates cached preferences and an in-flight save across %s changes",
  async (changed) => {
    if (changed === "mount") scope.server = null;
    let finishSave!: (response: Response) => void;
    vi.mocked(authenticatedFetch)
      .mockResolvedValueOnce(Response.json({ enabled: false }))
      .mockImplementationOnce(
        () =>
          new Promise<Response>((resolve) => {
            finishSave = resolve;
          }),
      )
      .mockResolvedValueOnce(Response.json({ enabled: true }));
    const { client, rerender } = mount();
    const originalKey = preferenceKey();
    await waitFor(() => expect(screen.getByRole("switch", { name: LABEL })).toBeEnabled());
    fireEvent.click(screen.getByRole("switch", { name: LABEL }));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(2));
    if (changed === "viewer") scope.viewer = "other-viewer";
    else if (changed === "server") scope.server = "server-b";
    else scope.generation++;
    rerender();
    expect(screen.getByRole("switch", { name: LABEL })).toBeDisabled();
    await waitFor(() => expect(screen.getByRole("switch", { name: LABEL })).toBeEnabled());
    expect(screen.getByRole("switch", { name: LABEL })).toBeChecked();
    await act(async () => finishSave(Response.json({ enabled: false })));
    await waitFor(() => expect(client.isMutating()).toBe(0));
    expect(screen.getByRole("switch", { name: LABEL })).toBeChecked();
    expect(client.getQueryData(preferenceKey())).toEqual({ enabled: true });
    expect(client.getQueryData(originalKey)).toEqual({ enabled: false });
  },
);

it("does not let an older GET overwrite a saved preference", async () => {
  let finishRead!: (response: Response) => void;
  let finishSave!: (response: Response) => void;
  let readSignal: AbortSignal | undefined;
  vi.mocked(authenticatedFetch)
    .mockResolvedValueOnce(Response.json({ enabled: false }))
    .mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finishSave = resolve;
        }),
    )
    .mockImplementationOnce((_input, init) => {
      readSignal = init?.signal as AbortSignal;
      return new Promise<Response>((resolve) => {
        finishRead = resolve;
      });
    });
  const { client } = mount();
  await waitFor(() => expect(screen.getByRole("switch", { name: LABEL })).toBeEnabled());
  fireEvent.click(screen.getByRole("switch", { name: LABEL }));
  await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(2));
  act(() => {
    void client.refetchQueries({ queryKey: preferenceKey(), exact: true });
  });
  await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(3));
  await act(async () => finishSave(Response.json({ enabled: true })));
  await waitFor(() => expect(client.isMutating()).toBe(0));
  expect(readSignal?.aborted).toBe(true);
  await act(async () => finishRead(Response.json({ enabled: false })));
  expect(screen.getByRole("switch", { name: LABEL })).toBeChecked();
  expect(client.getQueryData(preferenceKey())).toEqual({ enabled: true });
});
