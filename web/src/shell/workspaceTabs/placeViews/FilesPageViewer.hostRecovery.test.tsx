// The tabs viewer waits on a stopped or unreachable host, then shows the file once it is back,
// through the real file query, liveness provider, `/health` poll and sandbox resume.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import type { ComponentProps, ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import type { CodeMirrorFileEditor } from "@/shell/codeMirror/CodeMirrorFileEditor";

// No sidebar rows: the session's liveness comes from the `/health` poll alone.
vi.mock("@/hooks/useSidebarData", () => ({ useLoadedConversations: () => ({ data: undefined }) }));
vi.mock("@/hooks/useComments", () => ({ useComments: () => ({ data: undefined }) }));
vi.mock("@/hooks/useComparisonFileDiff", () => ({
  useComparisonFileDiff: () => ({ base: "head" }),
}));
vi.mock("@/shell/codeMirror/CodeMirrorFileEditor", () => ({
  CodeMirrorFileEditor: (props: ComponentProps<typeof CodeMirrorFileEditor>) => (
    <div data-testid="editor">{props.content}</div>
  ),
}));
vi.mock("@/shell/FileViewer", () => ({ FileViewer: () => null }));
vi.mock("sonner", () => ({ toast: { error: vi.fn() } }));

import { RunnerHealthProvider } from "@/hooks/RunnerHealthProvider";
import { refreshRunnerHealth } from "@/hooks/useRunnerHealth";
import type { SandboxStatus, Session } from "@/lib/types";
import { useChatStore } from "@/store/chatStore";
import { resetSandboxResumes } from "@/store/sandboxResume";
import { FilesPageViewer } from "./FilesPageViewer";

const SESSION = "conv_asleep";
const ONLINE = { runner_online: true, host_online: true };
const OFFLINE = { runner_online: false, host_online: false };

/** What `/health` reports for the session; undefined leaves it unknown. */
let liveness: typeof ONLINE | undefined;
const reads = new Map<string, ReturnType<typeof vi.fn<() => Promise<Response>>>>();

function response(status: number, statusText: string, body?: unknown): Response {
  return {
    ok: status < 400,
    status,
    statusText,
    headers: new Headers(),
    json: async () => body,
  } as unknown as Response;
}

const unavailable = () => Promise.resolve(response(503, "Service Unavailable"));
const notFound = () => Promise.resolve(response(404, "Not Found"));
const text = (path: string, content: string) => () =>
  Promise.resolve(
    response(200, "OK", {
      object: "session.environment.filesystem.file_content",
      path,
      content_type: "text/plain",
      encoding: "utf-8",
      content,
      bytes: content.length,
    }),
  );

/** The reads of `path`, answered as each test sets. */
function readsOf(path: string) {
  if (!reads.has(path)) reads.set(path, vi.fn<() => Promise<Response>>());
  return reads.get(path)!;
}

/** A read of `path` that answers only when the returned function is called. */
function holdRead(path: string, answer: () => Promise<Response>) {
  let release!: () => void;
  readsOf(path).mockImplementationOnce(
    () =>
      new Promise((resolve) => {
        release = () => void answer().then(resolve);
      }),
  );
  return () => act(async () => release());
}

const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
  const url = String(input);
  if (url.includes("/health?")) {
    return response(200, "OK", { sessions: liveness ? { [SESSION]: liveness } : {} });
  }
  const file = url.match(/\/filesystem\/([^?]+)/)?.[1];
  if (file && reads.has(file)) return readsOf(file)();
  return notFound();
});

let client: QueryClient;

function session(sandbox: { resumable: boolean; launch: SandboxStatus | null }): Session {
  return {
    id: SESSION,
    hostId: "host_1",
    hostResumable: sandbox.resumable,
    sandboxStatus: sandbox.launch,
    permissionLevel: null,
    createdAt: 0,
  } as unknown as Session;
}

function Providers({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/c/${SESSION}`]}>
        <RunnerHealthProvider>
          <TooltipProvider>{children}</TooltipProvider>
        </RunnerHealthProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

const viewer = (path: string) => (
  <FilesPageViewer conversationId={SESSION} path={path} active onClose={() => {}} />
);

/** Report `next` from `/health` now. */
async function poll(next: typeof ONLINE) {
  liveness = next;
  const polls = fetchMock.mock.calls.length;
  act(() => refreshRunnerHealth());
  await waitFor(() => expect(fetchMock.mock.calls.length).toBeGreaterThan(polls));
}

beforeEach(() => {
  liveness = undefined;
  reads.clear();
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  // The open session's snapshot, as the chat bind caches it.
  client.setQueryData(
    ["session", SESSION],
    session({ resumable: true, launch: { stage: "provisioning" } }),
  );
  fetchMock.mockClear();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  resetSandboxResumes();
  useChatStore.setState({ conversationId: null, sandboxStatus: null });
});

describe("FilesPageViewer while the session's host is down", () => {
  it("waits on the host, then shows the file once it is back, or a missing file's error", async () => {
    readsOf("a.ts").mockImplementationOnce(unavailable);
    const view = render(viewer("a.ts"), { wrapper: Providers });
    await screen.findByRole("alert");

    // A resuming sandbox shows its progress over the read that failed while it was down.
    await poll(OFFLINE);
    expect(await screen.findByText("Resuming sandbox…")).toBeInTheDocument();
    expect(screen.queryByText(/Couldn’t open a\.ts/)).toBeNull();

    // A host that can't be woken from here: the offline hint, over that stale 503.
    act(() =>
      client.setQueryData(["session", SESSION], session({ resumable: false, launch: null })),
    );
    expect(await screen.findByText("Agent is asleep")).toBeInTheDocument();
    expect(screen.queryByText(/Couldn’t open a\.ts/)).toBeNull();
    // ...and before any read, rather than a spinner that never ends.
    const readsOfB = readsOf("b.ts");
    view.rerender(viewer("b.ts"));
    expect(screen.getByText("Agent is asleep")).toBeInTheDocument();
    expect(screen.queryByLabelText("Loading b.ts")).toBeNull();
    // A read would be fetching as soon as the query is enabled.
    expect(client.isFetching({ queryKey: ["file-content", SESSION, "b.ts"] })).toBe(0);
    expect(readsOfB).not.toHaveBeenCalled();

    // Back online, the failed read's retry spins, then the file shows.
    view.rerender(viewer("a.ts"));
    const answer = holdRead("a.ts", text("a.ts", "hello"));
    await poll(ONLINE);
    expect(await screen.findByLabelText("Loading a.ts")).toBeInTheDocument();
    expect(screen.queryByText(/Couldn’t open a\.ts/)).toBeNull();
    // The spinner shows before the read reaches the network; answer it once it has.
    await waitFor(() => expect(readsOf("a.ts")).toHaveBeenCalledTimes(2));
    await answer();
    expect(await screen.findByTestId("editor")).toHaveTextContent("hello");
    expect(readsOf("a.ts")).toHaveBeenCalledTimes(2);

    // A missing file shows its error once its read settles.
    readsOf("c.ts").mockImplementationOnce(notFound);
    view.rerender(viewer("c.ts"));
    expect(await screen.findByRole("alert")).toHaveTextContent("Couldn’t open c.ts: 404 Not Found");
    expect(screen.queryByLabelText("Loading c.ts")).toBeNull();
  });
});
