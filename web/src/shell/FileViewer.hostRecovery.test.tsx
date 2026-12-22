// The classic viewer waits on a stopped or unreachable host, then shows the file once it is back,
// through the real file query, liveness provider, `/health` poll and sandbox resume.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { useFileContent } from "@/hooks/useFileContent";

// No sidebar rows: the session's liveness comes from the `/health` poll alone.
vi.mock("@/hooks/useSidebarData", () => ({ useLoadedConversations: () => ({ data: undefined }) }));
vi.mock("./CodeViewer", () => ({
  CodeViewer: ({ fileQuery }: { fileQuery: ReturnType<typeof useFileContent> }) => (
    <div data-testid="code-viewer">{fileQuery.data?.content}</div>
  ),
}));
vi.mock("./CommentsPanel", () => ({ CommentsPanel: () => null }));
vi.mock("./MonacoDiffViewer", () => ({
  prepareDiffEditor: () => Promise.resolve(),
  MonacoDiffViewer: () => null,
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

import { RunnerHealthProvider } from "@/hooks/RunnerHealthProvider";
import { refreshRunnerHealth } from "@/hooks/useRunnerHealth";
import type { SandboxStatus, Session } from "@/lib/types";
import { useChatStore } from "@/store/chatStore";
import { resetSandboxResumes } from "@/store/sandboxResume";
import { FileViewer } from "./FileViewer";

const SESSION = "conv_asleep";
const PATH = "a.py";
const ONLINE = { runner_online: true, host_online: true };
const OFFLINE = { runner_online: false, host_online: false };

/** What `/health` reports for the session; undefined leaves it unknown. */
let liveness: typeof ONLINE | undefined;
const fileRead = vi.fn<() => Promise<Response>>();

function response(status: number, statusText: string, body?: unknown): Response {
  return {
    ok: status < 400,
    status,
    statusText,
    headers: new Headers(),
    json: async () => body,
  } as unknown as Response;
}

const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
  const url = String(input);
  if (url.includes("/health?")) {
    return response(200, "OK", { sessions: liveness ? { [SESSION]: liveness } : {} });
  }
  if (url.includes(`/filesystem/${PATH}`)) return fileRead();
  return response(404, "Not Found");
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
        <RunnerHealthProvider>{children}</RunnerHealthProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

/** Report `next` from `/health` now. */
async function poll(next: typeof ONLINE) {
  liveness = next;
  const polls = fetchMock.mock.calls.length;
  act(() => refreshRunnerHealth());
  await waitFor(() => expect(fetchMock.mock.calls.length).toBeGreaterThan(polls));
}

beforeEach(() => {
  liveness = undefined;
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  // The open session's snapshot, as the chat bind caches it.
  client.setQueryData(
    ["session", SESSION],
    session({ resumable: true, launch: { stage: "provisioning" } }),
  );
  fileRead.mockReset();
  fetchMock.mockClear();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  resetSandboxResumes();
  useChatStore.setState({ conversationId: null, sandboxStatus: null });
});

describe("FileViewer while the session's host is down", () => {
  it("says why the file waits, without the read that failed, then shows it once back", async () => {
    fileRead.mockResolvedValueOnce(response(503, "Service Unavailable"));
    render(<FileViewer open conversationId={SESSION} path={PATH} onClose={() => {}} />, {
      wrapper: Providers,
    });
    await waitFor(() => expect(fileRead).toHaveBeenCalledOnce());

    // A resuming sandbox shows its progress instead of the read that failed while it was down.
    await poll(OFFLINE);
    expect(await screen.findByText("Resuming sandbox…")).toBeInTheDocument();
    expect(screen.queryByTestId("code-viewer")).toBeNull();

    // A host that can't be woken from here: the offline hint, over that stale 503.
    act(() =>
      client.setQueryData(["session", SESSION], session({ resumable: false, launch: null })),
    );
    expect(await screen.findByText("Agent is asleep")).toBeInTheDocument();
    expect(screen.queryByText("Resuming sandbox…")).toBeNull();
    expect(screen.queryByTestId("code-viewer")).toBeNull();

    // Back online, re-enabling the query reads the file.
    fileRead.mockResolvedValueOnce(
      response(200, "OK", {
        object: "session.environment.filesystem.file_content",
        path: PATH,
        content_type: "text/x-python",
        encoding: "utf-8",
        content: "print('hi')",
        bytes: 11,
      }),
    );
    await poll(ONLINE);
    await waitFor(() => expect(screen.getByTestId("code-viewer")).toHaveTextContent("print('hi')"));
    expect(screen.queryByText("Agent is asleep")).toBeNull();
    expect(fileRead).toHaveBeenCalledTimes(2);
  });
});
