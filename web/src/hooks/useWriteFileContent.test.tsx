import { factoryKeys } from "@/lib/factoryApi";
// Guards session writes and permission-scoped project replacement at the HTTP boundary.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";
import {
  ProjectFileScopeContext,
  projectFileScopeId,
  type ProjectFileScope,
} from "@/projectHome/projectFileViewerScope";
import { useWriteFileContent } from "./useWriteFileContent";

const fetchMock = vi.fn();

function okResponse(): Response {
  return { ok: true, status: 200, statusText: "OK" } as unknown as Response;
}

function errorResponse(status: number): Response {
  return { ok: false, status, statusText: "Error" } as unknown as Response;
}

function wrapper(qc: QueryClient, scope: ProjectFileScope | null = null) {
  return function Wrap({ children }: { children: ReactNode }) {
    return (
      <QueryClientProvider client={qc}>
        <ProjectFileScopeContext.Provider value={scope}>
          {children}
        </ProjectFileScopeContext.Provider>
      </QueryClientProvider>
    );
  };
}

function editableProjectScope(): ProjectFileScope {
  const file: ProjectFileScope["file"] = {
    id: "file",
    filename: "notes.md",
    content_type: "text/markdown",
    bytes: 5,
    kind: "upload",
    title: "Notes",
    description: "",
    ticket_id: null,
    session_id: null,
    user_id: "owner@example.com",
    folder: "",
    created_at: 0,
    url: "/v1/projects/project/files/file/content",
  };
  return {
    projectId: "project",
    file,
    level: 2,
    owner: "owner@example.com",
    onReadDenied: () => {},
    onReadRefusal: () => {},
  };
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.resetAllMocks();
});

describe("useWriteFileContent", () => {
  it.each([null, 2, 1])(
    "writes through the correct transport and permission scope (%s)",
    async (level) => {
      const file = editableProjectScope().file;
      const scope: ProjectFileScope | null =
        level === null
          ? null
          : {
              projectId: "project",
              file,
              level,
              owner: "owner@example.com",
              onReadDenied: () => {},
              onReadRefusal: () => {},
            };
      fetchMock.mockResolvedValue(
        scope ? new Response(JSON.stringify(file), { status: 201 }) : okResponse(),
      );
      const qc = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      const id = scope ? projectFileScopeId("project", "file") : "sess_1";
      const { result } = renderHook(() => useWriteFileContent(id), { wrapper: wrapper(qc, scope) });
      await act(async () => {
        const save = result.current.mutateAsync({ path: "src/notes.md", content: "# Hello" });
        if (level === 1) await expect(save).rejects.toThrow("read-only");
        else await save;
      });
      if (level === 1) {
        expect(fetchMock.mock.calls).toEqual([]);
        return;
      }
      expect(fetchMock.mock.calls).toHaveLength(1);
      const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
      if (scope) {
        expect(url).toBe("/v1/projects/project/files");
        expect(init.method).toBe("POST");
        const body = init.body as FormData;
        expect([...body.keys()]).toEqual(["file", "replace_id"]);
        expect(body.get("replace_id")).toBe("file");
        const replacement = body.get("file") as File;
        expect([replacement.name, replacement.type, await replacement.text()]).toEqual([
          "notes.md",
          "text/markdown",
          "# Hello",
        ]);
      } else {
        expect(url).toBe(
          "/v1/sessions/sess_1/resources/environments/default/filesystem/src/notes.md",
        );
        expect(init.method).toBe("PUT");
        expect(JSON.parse(init.body as string)).toEqual({ content: "# Hello", encoding: "utf-8" });
      }
    },
  );

  it("encodes special characters in path segments", async () => {
    fetchMock.mockResolvedValue(okResponse());
    const qc = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const { result } = renderHook(() => useWriteFileContent("sess_1"), { wrapper: wrapper(qc) });

    await act(async () => {
      await result.current.mutateAsync({ path: "my dir/file name.md", content: "" });
    });

    const [url] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe(
      "/v1/sessions/sess_1/resources/environments/default/filesystem/my%20dir/file%20name.md",
    );
  });

  it("invalidates file-content and workspace-changed-files on success", async () => {
    fetchMock.mockResolvedValue(okResponse());
    const qc = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const invalidateSpy = vi.spyOn(qc, "invalidateQueries");
    const { result } = renderHook(() => useWriteFileContent("sess_2"), { wrapper: wrapper(qc) });

    await act(async () => {
      await result.current.mutateAsync({ path: "README.md", content: "hi" });
    });

    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["file-content", "sess_2", "README.md"],
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["workspace-changed-files", "sess_2"],
    });
  });

  it.each(["session", "project"])(
    "updates file-content cache immediately on success when prior data exists (%s)",
    async (kind) => {
      const scope = kind === "project" ? editableProjectScope() : null;
      const id = scope ? projectFileScopeId(scope.projectId, scope.file.id) : "sess_2";
      const key = scope
        ? [...factoryKeys.file(scope.projectId, scope.file.id), "content", "viewer"]
        : ["file-content", id, "README.md"];
      fetchMock.mockResolvedValue(
        scope ? new Response(JSON.stringify(scope.file), { status: 201 }) : okResponse(),
      );
      const qc = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      // Seed the cache with the pre-save content.
      qc.setQueryData(key, {
        object: "session.environment.filesystem.file_content",
        path: "README.md",
        content_type: "text/markdown",
        encoding: "utf-8",
        content: "old content",
        bytes: 11,
      });
      const { result } = renderHook(() => useWriteFileContent(id), { wrapper: wrapper(qc, scope) });

      await act(async () => {
        await result.current.mutateAsync({ path: "README.md", content: "new content" });
      });

      const cached = qc.getQueryData(key) as { content: string };
      expect(cached.content).toBe("new content");
      if (scope)
        expect(qc.getQueryData(factoryKeys.file(scope.projectId, scope.file.id))).toEqual(
          scope.file,
        );
    },
  );

  it.each(["session", "project"])(
    "preserves the right cache after a server-refused write (%s)",
    async (kind) => {
      // The write cancelled any read in flight, so the file is read again.
      const scope = kind === "project" ? editableProjectScope() : null;
      const id = scope ? projectFileScopeId(scope.projectId, scope.file.id) : "sess_3";
      const key = scope
        ? [...factoryKeys.file(scope.projectId, scope.file.id), "content", "viewer"]
        : ["file-content", id, "a.md"];
      fetchMock.mockResolvedValue(
        scope
          ? new Response(
              JSON.stringify({ error: { code: "forbidden", message: "Save refused" } }),
              { status: 403 },
            )
          : errorResponse(500),
      );
      const qc = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
      qc.setQueryData(key, { content: "keep editor baseline" });
      const invalidateSpy = vi.spyOn(qc, "invalidateQueries");
      const { result } = renderHook(() => useWriteFileContent(id), { wrapper: wrapper(qc, scope) });

      await act(async () => {
        await result.current.mutateAsync({ path: "a.md", content: "x" }).catch(() => {});
      });

      await waitFor(() => expect(result.current.isError).toBe(true));
      expect(qc.getQueryData(key)).toEqual({ content: "keep editor baseline" });
      if (scope) {
        expect(result.current.error?.message).toBe("Save refused");
        expect(qc.getQueryState(key)?.isInvalidated).toBe(false);
      } else
        expect(invalidateSpy).toHaveBeenCalledExactlyOnceWith({
          queryKey: ["file-content", "sess_3", "a.md"],
        });
    },
  );

  it("throws on non-ok response", async () => {
    fetchMock.mockResolvedValue(errorResponse(403));
    const qc = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
    const { result } = renderHook(() => useWriteFileContent("sess_4"), { wrapper: wrapper(qc) });

    let thrown: Error | null = null;
    await act(async () => {
      try {
        await result.current.mutateAsync({ path: "a.md", content: "x" });
      } catch (e) {
        thrown = e as Error;
      }
    });

    expect(thrown).not.toBeNull();
    expect(thrown!.message).toMatch("403");
  });
});
