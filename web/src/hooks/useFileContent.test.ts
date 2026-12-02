// Tests for downloadWorkspaceFile's two transports under a configured base path,
// and for workspaceFileMediaUrl's host-resolved direct media URL.
//
//   - Standalone browser: a direct anchor click, so the URL must carry the
//     subpath prefix (withBasePath) or a stripping proxy misses the app.
//   - Managed / mobile: authenticatedFetch owns the transport and prefixes
//     internally, so it must receive the RAW url; prefixing here would double it.
//
// The seams (`@/lib/host`, `@/lib/identity`, `@/lib/nativeBridge`, the workspace
// path helpers, the chat store) are mocked; `withBasePath` is the real thing,
// reading `window.__OMNIGENT_BASE_PATH__`.

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const isDatabricksWorkspace = vi.fn();
const resolveMediaUrl = vi.fn();
const authenticatedFetch = vi.fn();
const isIOSShell = vi.fn(() => false);
const isAndroidShell = vi.fn(() => false);
const readFileViaWorkspaceApi = vi.fn(async (..._args: unknown[]): Promise<unknown> => null);

vi.mock("@/lib/workspaceApi", () => ({
  readFileViaWorkspaceApi: (...args: unknown[]) => readFileViaWorkspaceApi(...args),
}));
vi.mock("@/lib/host", () => ({
  isDatabricksWorkspace: () => isDatabricksWorkspace(),
  resolveMediaUrl: (p: string) => resolveMediaUrl(p),
  isHostRoutingEnabled: () => true,
}));
vi.mock("@/lib/identity", () => ({ authenticatedFetch: (u: string) => authenticatedFetch(u) }));
vi.mock("@/lib/nativeBridge", () => ({
  isIOSShell: () => isIOSShell(),
  isAndroidShell: () => isAndroidShell(),
}));
vi.mock("@/hooks/useWorkspaceChangedFiles", () => ({
  browseLocationBase: (path: string) => (path.startsWith("/") ? "host" : ""),
  browseLocationSegment: (path: string) =>
    path.replace(/^\//, "").split("/").map(encodeURIComponent).join("/"),
  useWorkspaceServeable: () => ({}),
}));
vi.mock("@/store/chatStore", () => ({ useChatStore: () => undefined }));

import { captureDownloads } from "@/test/downloadTestHelpers";
import { SLICE_KEY_PARAM } from "@/lib/routingKey";
import { clearHostKeyless, markHostKeyless, setSessionHost } from "@/lib/sessionHost";
import {
  downloadApiFile,
  downloadWorkspaceFile,
  fetchFileContent,
  fetchFileContentViaRest,
  fileContentQuery,
  usesDirectFileDownload,
  workspaceFileDownloadUrl,
  workspaceFileMediaUrl,
} from "./useFileContent";

const RAW_URL =
  "/v1/sessions/sess_abc/resources/environments/default/filesystem/src/main.py?download=true";

beforeEach(() => {
  isDatabricksWorkspace.mockReset();
  authenticatedFetch.mockReset();
  isIOSShell.mockReturnValue(false);
  isAndroidShell.mockReturnValue(false);
  // Stub the click so jsdom doesn't attempt a navigation for the download anchor.
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  delete window.__OMNIGENT_BASE_PATH__;
});

describe("downloadWorkspaceFile base-path handling", () => {
  it("prefixes the standalone download anchor with the configured base path", async () => {
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
    isDatabricksWorkspace.mockReturnValue(false);
    const downloads = captureDownloads();
    const content = "/v1/projects/project/files/file/content";

    await downloadWorkspaceFile("sess_abc", "src/main.py");
    await downloadApiFile(content, "notes.txt");
    await downloadWorkspaceFile("temp:project-file:project:file", "demo.webm");

    expect(downloads).toEqual([
      [`/proxy/6767${RAW_URL}`, "main.py"],
      [`/proxy/6767${content}?${SLICE_KEY_PARAM}=project`, "notes.txt"],
      [`/proxy/6767${content}?${SLICE_KEY_PARAM}=project`, "demo.webm"],
    ]);
    expect(authenticatedFetch).not.toHaveBeenCalled();
  });

  it("passes the raw url to authenticatedFetch on the managed branch (no double prefix)", async () => {
    window.__OMNIGENT_BASE_PATH__ = "/proxy/6767";
    isDatabricksWorkspace.mockReturnValue(true);
    authenticatedFetch.mockResolvedValue({ ok: true, blob: async () => new Blob(["x"]) });
    vi.stubGlobal("URL", { createObjectURL: () => "blob:x", revokeObjectURL: () => {} });

    await downloadWorkspaceFile("sess_abc", "src/main.py");

    expect(authenticatedFetch).toHaveBeenCalledWith(RAW_URL);
  });
});

describe("fetchFileContent", () => {
  it("gives the SSH alias to the desktop, and keeps it out of the REST request", async () => {
    authenticatedFetch.mockResolvedValue(new Response("{}", { status: 200 }));

    await fetchFileContent("sess_abc", "src/main.py", undefined, { sshTarget: "my-box" });

    expect(readFileViaWorkspaceApi).toHaveBeenCalledWith(
      "sess_abc",
      "src/main.py",
      undefined,
      "my-box",
    );
    expect(authenticatedFetch).toHaveBeenCalledWith(
      "/v1/sessions/sess_abc/resources/environments/default/filesystem/src/main.py",
    );
  });

  it("skips REST when the workspace API answers", async () => {
    const content = { path: "src/main.py", content: "x" };
    readFileViaWorkspaceApi.mockResolvedValueOnce(content);

    expect(await fetchFileContent("sess_abc", "src/main.py", undefined, {})).toBe(content);
    expect(authenticatedFetch).not.toHaveBeenCalled();
  });
});

describe("fetchFileContentViaRest", () => {
  it("reads through REST only, for a caller that already asked the workspace API", async () => {
    readFileViaWorkspaceApi.mockClear();
    authenticatedFetch.mockResolvedValue(
      new Response(JSON.stringify({ path: "src/main.py", content: "x" }), { status: 200 }),
    );

    expect(await fetchFileContentViaRest("sess_abc", "src/main.py")).toMatchObject({
      content: "x",
    });
    expect(readFileViaWorkspaceApi).not.toHaveBeenCalled();
    expect(authenticatedFetch).toHaveBeenCalledWith(
      "/v1/sessions/sess_abc/resources/environments/default/filesystem/src/main.py",
    );
  });

  it("fails with the response's status", async () => {
    authenticatedFetch.mockResolvedValue(
      new Response("gone", { status: 404, statusText: "Not Found" }),
    );
    await expect(fetchFileContentViaRest("sess_abc", "src/main.py")).rejects.toThrow(
      "404 Not Found",
    );
  });
});

describe("fileContentQuery", () => {
  it("reads one file under the viewer's key, passing the SSH alias on", async () => {
    const content = { path: "src/main.py", content: "x" };
    readFileViaWorkspaceApi.mockResolvedValueOnce(content);
    const query = fileContentQuery("sess_abc", "src/main.py", "my-box");

    expect(query.queryKey).toEqual(["file-content", "sess_abc", "src/main.py"]);
    expect(query.staleTime).toBe(5_000);
    expect(await query.queryFn({ signal: new AbortController().signal })).toBe(content);
    expect(readFileViaWorkspaceApi).toHaveBeenLastCalledWith(
      "sess_abc",
      "src/main.py",
      expect.anything(),
      "my-box",
    );
  });

  it("sends no read once cancelled", async () => {
    readFileViaWorkspaceApi.mockClear();
    const controller = new AbortController();
    controller.abort();
    await expect(fileContentQuery("sess_abc", "src/main.py").queryFn(controller)).rejects.toThrow();
    expect(readFileViaWorkspaceApi).not.toHaveBeenCalled();
  });
});

describe("workspaceFileMediaUrl", () => {
  const MEDIA_URL =
    "/v1/sessions/sess_abc/resources/environments/default/filesystem/demo.mp4?download=true";

  beforeEach(() => {
    resolveMediaUrl.mockReset();
    resolveMediaUrl.mockImplementation((p: string) => `https://ws.example${p}`);
  });

  afterEach(() => {
    setSessionHost("sess_abc", null);
    clearHostKeyless("host_1");
  });

  it("is null when the host has no media resolver, so callers fall back to fetching", () => {
    setSessionHost("sess_abc", "host_1");
    resolveMediaUrl.mockReturnValue(null);

    expect(workspaceFileMediaUrl("sess_abc", "demo.mp4")).toBeNull();
    expect(resolveMediaUrl).toHaveBeenCalled();
  });

  it("routes the headerless media load to the session host's replica", () => {
    setSessionHost("sess_abc", "host_1");

    expect(workspaceFileMediaUrl("sess_abc", "demo.mp4")).toBe(
      `https://ws.example${MEDIA_URL}&omnigent_slice_key=host_1`,
    );
  });

  it("fetches an unknown host's load and leaves a keyless host's unkeyed", () => {
    // The authenticated fetch recovers from a wrong-replica miss; a bare <video src> can't.
    expect(workspaceFileMediaUrl("sess_abc", "demo.mp4")).toBeNull();

    setSessionHost("sess_abc", "host_1");
    markHostKeyless("host_1");
    expect(workspaceFileMediaUrl("sess_abc", "demo.mp4")).toBe(`https://ws.example${MEDIA_URL}`);
  });

  it("routes a project file's media load by its project, or fetches without a resolver", () => {
    const id = "temp:project-file:proj_1:file_1";

    expect(workspaceFileMediaUrl(id, "demo.webm")).toBe(
      "https://ws.example/v1/projects/proj_1/files/file_1/content?omnigent_slice_key=proj_1",
    );
    resolveMediaUrl.mockReturnValue(null);
    expect(workspaceFileMediaUrl(id, "demo.webm")).toBeNull();
  });
});

describe("direct file download helpers", () => {
  it("encodes the session and absolute path with base=host", () => {
    expect(workspaceFileDownloadUrl("session space", "/tmp/my clip.mp4")).toBe(
      "/v1/sessions/session%20space/resources/environments/default/filesystem/tmp/my%20clip.mp4?download=true&base=host",
    );
  });
  it.each(["browser", "managed", "ios", "android"])("selects transport for %s", (surface) => {
    isDatabricksWorkspace.mockReturnValue(surface === "managed");
    isIOSShell.mockReturnValue(surface === "ios");
    isAndroidShell.mockReturnValue(surface === "android");
    expect(usesDirectFileDownload()).toBe(surface === "browser");
  });
});
