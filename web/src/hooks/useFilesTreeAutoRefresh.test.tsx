// The Files tree's auto-refresh gate, driven through the real `/v1/info` cache.
// That cache lives at module scope, so this scenario has its own file.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { type ReactNode, useEffect, useState } from "react";
import { afterEach, expect, it, vi } from "vitest";

vi.mock(import("@/lib/workspaceApi"), async (original) => ({
  ...(await original()),
  listDirectoryViaWorkspaceApi: vi.fn(async () => null),
}));
vi.mock("@/hooks/RunnerHealthProvider", () => ({
  useSessionRunnerOnline: vi.fn(() => true),
  useSessionHostOnline: vi.fn(() => null),
}));
vi.mock("@/store/chatStore", () => ({
  useChatStore: vi.fn((selector: (state: object) => unknown) =>
    selector({ conversationId: null, sessionStatus: "idle" }),
  ),
}));
vi.mock("@/hooks/useSession", async (importOriginal) => ({
  sessionQueryOptions: (await importOriginal<{ sessionQueryOptions: unknown }>())
    .sessionQueryOptions,
  useSession: vi.fn(() => ({ session: null, isLoading: false, error: null })),
}));

import { followServerInfo } from "@/lib/bootCapabilities";
import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import {
  getCachedServerInfo,
  initialServerInfo,
  resolveServerInfo,
  SERVER_INFO_LIFETIME_MS,
  type ServerInfo,
} from "@/lib/capabilities";
import {
  FILES_TREE_FLAG_CHECK_MS,
  FILES_TREE_POLL_MS,
  useFilesTreeAutoRefresh,
  useWorkspaceAllFiles,
  useWorkspaceDirectories,
} from "./useWorkspaceChangedFiles";

const LISTING = "/v1/sessions/conv_gate/resources/environments/default/filesystem";

function jsonResponse(body: unknown): Response {
  const response = { ok: true, status: 200, statusText: "OK", json: async () => body };
  return { ...response, clone: () => response } as unknown as Response;
}

function FollowedServerInfo({ children }: { children: ReactNode }) {
  const [info, setInfo] = useState<ServerInfo | "loading">("loading");
  useEffect(() => followServerInfo(initialServerInfo, setInfo), []);
  return <CapabilitiesProvider info={info}>{children}</CapabilitiesProvider>;
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("follows the disk only on screen, and stops within minutes of the server turning it off", async () => {
  let flagServed = true;
  const served: Record<string, string[]> = { "": ["a.md"], src: ["src/main.py"] };
  let infoReads = 0;
  const fetchMock = vi.fn(async (url: string) => {
    if (url === "/v1/info") {
      infoReads += 1;
      return jsonResponse({ features: { files_tree_auto_refresh: flagServed } });
    }
    if (!url.startsWith(LISTING)) return jsonResponse({ metadata: { root: "/workspace" } });
    const folder = url.startsWith(`${LISTING}/src?`) ? "src" : "";
    const data = served[folder].map((path) => ({
      id: path,
      name: path.split("/").pop(),
      path,
      type: "file",
      bytes: 5,
      modified_at: 1,
    }));
    return jsonResponse({ object: "list", data, has_more: false });
  });
  const listingReads = () => fetchMock.mock.calls.filter(([url]) => url.startsWith(LISTING)).length;
  vi.stubGlobal("fetch", fetchMock);
  vi.useFakeTimers({ shouldAdvanceTime: true });
  expect(getCachedServerInfo()).toBeNull();
  await resolveServerInfo();
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { result, rerender } = renderHook(
    ({ onScreen }: { onScreen: boolean }) => {
      const autoRefresh = useFilesTreeAutoRefresh(onScreen);
      const root = useWorkspaceAllFiles("conv_gate", { autoRefresh });
      const folders = useWorkspaceDirectories("conv_gate", ["src"], "", 0, false, autoRefresh);
      return {
        autoRefresh,
        root: root.data?.data.map((file) => file.path),
        src: folders.get("src")?.data?.map((file) => file.path),
      };
    },
    {
      initialProps: { onScreen: false },
      wrapper: ({ children }) => (
        <QueryClientProvider client={queryClient}>
          <FollowedServerInfo>{children}</FollowedServerInfo>
        </QueryClientProvider>
      ),
    },
  );
  await waitFor(() => expect(result.current.src).toEqual(["src/main.py"]));
  expect(result.current.root).toEqual(["a.md"]);

  // Off screen, nothing is re-read.
  served[""] = ["a.md", "b.md"];
  served.src = ["src/main.py", "src/util.py"];
  await vi.advanceTimersByTimeAsync(FILES_TREE_POLL_MS * 3);
  expect(listingReads()).toBe(2);
  expect(result.current.root).toEqual(["a.md"]);

  rerender({ onScreen: true });
  await vi.advanceTimersByTimeAsync(FILES_TREE_POLL_MS + 100);
  expect(result.current.root).toEqual(["a.md", "b.md"]);
  expect(result.current.src).toEqual(["src/main.py", "src/util.py"]);

  // The server turns the flag off; the tab stays visible and connected.
  flagServed = false;
  await vi.advanceTimersByTimeAsync(SERVER_INFO_LIFETIME_MS + FILES_TREE_FLAG_CHECK_MS);
  expect(result.current.autoRefresh).toBe(false);
  expect(infoReads).toBe(2);
  served[""] = ["c.md"];
  served.src = [];
  const readsWhenStopped = listingReads();
  await vi.advanceTimersByTimeAsync(FILES_TREE_FLAG_CHECK_MS * 2);

  expect(listingReads()).toBe(readsWhenStopped);
  expect(result.current.root).toEqual(["a.md", "b.md"]);
  expect(result.current.src).toEqual(["src/main.py", "src/util.py"]);
});
