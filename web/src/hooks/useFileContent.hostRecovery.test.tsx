// A session file that never loaded reads once more when its workspace can serve again,
// through the real liveness provider, `/health` poll and file query.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// No sidebar rows: the session's liveness comes from the `/health` poll alone.
vi.mock("@/hooks/useSidebarData", () => ({ useLoadedConversations: () => ({ data: undefined }) }));

import { RunnerHealthProvider, useRunnerHealthRegistration } from "@/hooks/RunnerHealthProvider";
import { refreshRunnerHealth } from "@/hooks/useRunnerHealth";
import { useWorkspaceServeable } from "@/hooks/useWorkspaceChangedFiles";
import { useFileContent } from "./useFileContent";

const SESSION = "conv_files";
const PATH = "src/a.txt";
const MISSING = "src/missing.txt";
const LATE = "src/late.txt";
const OTHER = "src/b.txt";
const POLLED = [{ id: SESSION }];
const ONLINE = { runner_online: true, host_online: true };
const OFFLINE = { runner_online: false, host_online: false };

/** What `/health` reports for the session; undefined leaves it unknown. */
let liveness: typeof ONLINE | undefined;
const fileRead = vi.fn<() => Promise<Response>>();
const missingRead = vi.fn(() => Promise.resolve(response(404)));
const lateRead = vi.fn(() => Promise.resolve(response(503)));
const otherRead = vi.fn<() => Promise<Response>>();

function response(status: number, body?: unknown): Response {
  return {
    ok: status < 400,
    status,
    statusText: status < 400 ? "OK" : "Service Unavailable",
    headers: new Headers(),
    json: async () => body,
  } as unknown as Response;
}

const unavailable = () => Promise.resolve(response(503));
const content = () =>
  Promise.resolve(
    response(200, {
      object: "session.environment.filesystem.file_content",
      path: PATH,
      content_type: "text/plain",
      encoding: "utf-8",
      content: "hi",
      bytes: 2,
    }),
  );

const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
  const url = String(input);
  if (url.includes("/health?")) {
    return response(200, { sessions: liveness ? { [SESSION]: liveness } : {} });
  }
  if (url.includes(`/filesystem/${MISSING}`)) return missingRead();
  if (url.includes(`/filesystem/${LATE}`)) return lateRead();
  if (url.includes(`/filesystem/${OTHER}`)) return otherRead();
  if (url.includes("/filesystem/")) return fileRead();
  return response(404);
});

let client: QueryClient;

function Providers({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <RunnerHealthProvider>{children}</RunnerHealthProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

function renderFile() {
  return renderHook(
    ({ late }: { late: string | null }) => {
      useRunnerHealthRegistration(POLLED);
      return {
        file: useFileContent(SESSION, PATH),
        missing: useFileContent(SESSION, MISSING),
        late: useFileContent(SESSION, late),
        other: useFileContent(SESSION, OTHER),
        serveable: useWorkspaceServeable(SESSION),
      };
    },
    { wrapper: Providers, initialProps: { late: null as string | null } },
  );
}

type Rendered = ReturnType<typeof renderFile>;

/** Report `next` from `/health` now and wait until the page reads it. */
async function poll(view: Rendered, next: typeof ONLINE) {
  liveness = next;
  act(() => refreshRunnerHealth());
  await waitFor(() => expect(view.result.current.serveable).toBe(next.runner_online));
}

async function settle() {
  await act(
    () =>
      new Promise((resolve) => {
        setTimeout(resolve, 20);
      }),
  );
}

beforeEach(() => {
  liveness = undefined;
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  fileRead.mockReset();
  missingRead.mockClear();
  lateRead.mockClear();
  otherRead.mockReset();
  otherRead.mockImplementation(content);
  fetchMock.mockClear();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("useFileContent once the workspace can serve again", () => {
  it("reads a file that failed while liveness was unknown once more", async () => {
    fileRead.mockImplementationOnce(unavailable).mockImplementation(content);
    const view = renderFile();
    await waitFor(() => expect(view.result.current.file.isError).toBe(true));
    await waitFor(() => expect(view.result.current.missing.isError).toBe(true));

    await poll(view, ONLINE);
    await waitFor(() => expect(view.result.current.file.data?.content).toBe("hi"));
    await settle();
    expect(fileRead).toHaveBeenCalledTimes(2);
    // The host coming back can't fix a missing file, so it isn't read again.
    expect(missingRead).toHaveBeenCalledOnce();
  });

  it("reads once after an offline spell, and keeps the error when that read fails too", async () => {
    fileRead.mockImplementation(unavailable);
    const view = renderFile();
    await waitFor(() => expect(view.result.current.file.isError).toBe(true));
    await poll(view, OFFLINE);

    // Re-enabling the query is the one read; the return doesn't send another.
    await poll(view, ONLINE);
    await waitFor(() => expect(fileRead).toHaveBeenCalledTimes(2));
    await settle();
    expect(fileRead).toHaveBeenCalledTimes(2);
    expect(view.result.current.file.isError).toBe(true);
    expect(view.result.current.file.isFetching).toBe(false);
  });

  it("reads each failed file again once its own read settles, but not a file opened later", async () => {
    let fail!: () => void;
    fileRead
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            fail = () => resolve(response(503));
          }),
      )
      .mockImplementation(content);
    otherRead.mockImplementationOnce(unavailable);
    const view = renderFile();
    await waitFor(() => expect(fileRead).toHaveBeenCalledOnce());
    await waitFor(() => expect(view.result.current.other.isError).toBe(true));

    await poll(view, ONLINE);
    // A file whose read had already failed reads again without waiting for that one.
    await waitFor(() => expect(view.result.current.other.data?.content).toBe("hi"));
    expect(fileRead).toHaveBeenCalledOnce();
    // A file opened while that read is still out fails on its own, after the return.
    view.rerender({ late: LATE });
    await waitFor(() => expect(view.result.current.late.isError).toBe(true));
    await act(async () => fail());
    await waitFor(() => expect(view.result.current.file.data?.content).toBe("hi"));
    await settle();
    expect(fileRead).toHaveBeenCalledTimes(2);
    expect(otherRead).toHaveBeenCalledTimes(2);
    expect(lateRead).toHaveBeenCalledOnce();
  });

  it("doesn't read again for a failure after the workspace came back", async () => {
    fileRead.mockImplementationOnce(() => new Promise(() => {}));
    const view = renderFile();
    await waitFor(() => expect(fileRead).toHaveBeenCalledOnce());
    // Called off, the first read is neither out nor failed when the workspace comes back.
    await act(() => client.cancelQueries({ queryKey: ["file-content", SESSION, PATH] }));
    await poll(view, ONLINE);

    fileRead.mockImplementation(unavailable);
    await act(() => client.refetchQueries({ queryKey: ["file-content", SESSION, PATH] }));
    await settle();
    expect(fileRead).toHaveBeenCalledTimes(2);
    expect(view.result.current.file.isError).toBe(true);
  });
});
