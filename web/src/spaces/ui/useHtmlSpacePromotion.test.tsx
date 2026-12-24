// Guards useHtmlSpacePromotion state transitions, Share auto-promotion, and file-switch race safety.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import type { Space } from "@/spaces/api/spaceApi";
import { resetHtmlSpaceLinksForTesting } from "./promoteHtmlToSpace";
import { useHtmlSpacePromotion, type UseHtmlSpacePromotionOptions } from "./useHtmlSpacePromotion";

const SERVER_INFO: ServerInfo = {
  ...FALLBACK_SERVER_INFO,
  single_user: false,
  space_sharing: true,
  features: {
    ...FALLBACK_SERVER_INFO.features,
    spaces: true,
  },
};

function makeSpace(overrides: Partial<Space> = {}): Space {
  return {
    id: "sp_1",
    name: "Report",
    owner_id: "alice@example.com",
    viewer_id: "alice@example.com",
    published_revision: "rev_1",
    version: "v1",
    permissions: { read: true, write_data: true, publish: true, manage: true },
    ...overrides,
  };
}

function makeWrapper(queryClient: QueryClient) {
  return function Wrapper({ children }: { children: ReactNode }) {
    return (
      <MemoryRouter>
        <QueryClientProvider client={queryClient}>
          <CapabilitiesProvider info={SERVER_INFO}>{children}</CapabilitiesProvider>
        </QueryClientProvider>
      </MemoryRouter>
    );
  };
}

describe("useHtmlSpacePromotion", () => {
  let queryClient: QueryClient;

  beforeEach(() => {
    queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    sessionStorage.clear();
    resetHtmlSpaceLinksForTesting();
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("promotes unlinked HTML when Share is triggered and opens the Share modal", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://localhost");
        const method = init?.method ?? "GET";
        if (method === "POST" && url.pathname === "/v1/spaces") {
          return new Response(
            JSON.stringify(makeSpace({ id: "sp_new", published_revision: null })),
            { status: 201, headers: { "Content-Type": "application/json" } },
          );
        }
        if (method === "POST" && url.pathname === "/v1/spaces/sp_new/revisions") {
          return new Response(JSON.stringify({ id: "rev_1" }), {
            status: 201,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (method === "POST" && url.pathname === "/v1/spaces/sp_new/publish") {
          return new Response(
            JSON.stringify(makeSpace({ id: "sp_new", published_revision: "rev_1", version: "v2" })),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        return new Response(JSON.stringify({}), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );

    const writeBack = vi.fn(async () => undefined);
    const { result } = renderHook(
      () =>
        useHtmlSpacePromotion({
          enabled: true,
          html: "<html><head><title>Report</title></head><body>Hi</body></html>",
          path: "report.html",
          locatorKey: "session:s1:report.html",
          writeBack,
        }),
      { wrapper: makeWrapper(queryClient) },
    );

    await act(async () => {
      await result.current.share();
    });

    expect(writeBack).toHaveBeenCalledTimes(1);
    expect(result.current.shareOpen).toBe(true);
    expect(result.current.shareTarget?.id).toBe("sp_new");
  });

  it("updates a dirty linked Space before opening Share, and skips update when up to date", async () => {
    const publishedHtml =
      '<html><head><meta name="omnigent-space-id" content="sp_1" /></head><body>v1</body></html>';
    const postPaths: string[] = [];
    let finishPublish: (() => void) | null = null;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://localhost");
        const method = init?.method ?? "GET";
        if (method === "POST") postPaths.push(url.pathname);
        if (method === "GET" && url.pathname === "/v1/spaces/sp_1") {
          return new Response(JSON.stringify(makeSpace()), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (method === "GET" && url.pathname === "/v1/spaces/sp_1/revisions/rev_1") {
          return new Response(
            JSON.stringify({
              revision_id: "rev_1",
              html: publishedHtml,
              sdk_version: 1,
              capabilities: [],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (method === "POST" && url.pathname === "/v1/spaces/sp_1/revisions") {
          return new Response(JSON.stringify({ id: "rev_2" }), {
            status: 201,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (method === "POST" && url.pathname === "/v1/spaces/sp_1/publish") {
          await new Promise<void>((resolve) => {
            finishPublish = resolve;
          });
          return new Response(
            JSON.stringify(makeSpace({ published_revision: "rev_2", version: "v2" })),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        return new Response(JSON.stringify({}), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );

    const { result, rerender } = renderHook(
      (props: UseHtmlSpacePromotionOptions) => useHtmlSpacePromotion(props),
      {
        initialProps: {
          enabled: true,
          html: publishedHtml,
          path: "report.html",
          locatorKey: "session:s1:report.html",
        },
        wrapper: makeWrapper(queryClient),
      },
    );

    await waitFor(() => expect(result.current.linkedSpace?.id).toBe("sp_1"));
    await waitFor(() => expect(result.current.hasUnpublishedChanges).toBe(false));

    // Up to date: Share opens without uploading a new revision.
    await act(async () => {
      await result.current.share();
    });
    expect(result.current.shareOpen).toBe(true);
    expect(postPaths).toEqual([]);

    // Close Share and edit local HTML: Share must wait for publish before opening with the new revision.
    act(() => result.current.setShareOpen(false));
    expect(result.current.shareOpen).toBe(false);
    rerender({
      enabled: true,
      html: publishedHtml.replace("v1", "v2"),
      path: "report.html",
      locatorKey: "session:s1:report.html",
    });
    await waitFor(() => expect(result.current.hasUnpublishedChanges).toBe(true));

    const pendingShare = result.current.share();
    await waitFor(() => expect(finishPublish).toBeTypeOf("function"));
    expect(result.current.shareOpen).toBe(false);

    await act(async () => {
      finishPublish?.();
      await pendingShare;
    });
    expect(postPaths).toEqual(["/v1/spaces/sp_1/revisions", "/v1/spaces/sp_1/publish"]);
    expect(result.current.shareOpen).toBe(true);
    expect(result.current.shareTarget?.published_revision).toBe("rev_2");

    // When published revision cannot be read to verify freshness, Share reports an error instead
    // of silently sharing a potentially stale revision.
    act(() => result.current.setShareOpen(false));
    queryClient.removeQueries({ queryKey: ["spaces", "revision-compare"] });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = new URL(String(input), "http://localhost");
        if (url.pathname === "/v1/spaces/sp_1/revisions/rev_2") {
          return new Response(JSON.stringify({ error: { message: "Unavailable" } }), {
            status: 503,
            headers: { "Content-Type": "application/json" },
          });
        }
        return new Response(JSON.stringify(makeSpace({ published_revision: "rev_2" })), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );
    await act(async () => {
      await result.current.share();
    });
    expect(result.current.shareOpen).toBe(false);
  });

  it("aborts linked Share cleanly if the user switches to another file during the content fetch", async () => {
    const fileAHtml =
      '<html><head><meta name="omnigent-space-id" content="sp_a" /></head><body>edited A</body></html>';
    const publishedA =
      '<html><head><meta name="omnigent-space-id" content="sp_a" /></head><body>old A</body></html>';
    let releaseContent: (() => void) | null = null;
    const postPaths: string[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://localhost");
        const method = init?.method ?? "GET";
        if (method === "POST") postPaths.push(url.pathname);
        if (method === "GET" && url.pathname === "/v1/spaces/sp_a") {
          return new Response(JSON.stringify(makeSpace({ id: "sp_a" })), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (method === "GET" && url.pathname === "/v1/spaces/sp_a/revisions/rev_1") {
          await new Promise<void>((resolve) => {
            releaseContent = resolve;
          });
          return new Response(
            JSON.stringify({
              revision_id: "rev_1",
              html: publishedA,
              sdk_version: 1,
              capabilities: [],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        return new Response(JSON.stringify({}), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );

    const writeBack = vi.fn(async () => undefined);
    const { result, rerender } = renderHook(
      (props: UseHtmlSpacePromotionOptions) => useHtmlSpacePromotion(props),
      {
        initialProps: {
          enabled: true,
          html: fileAHtml,
          path: "a.html",
          locatorKey: "session:s1:a.html",
          writeBack,
        },
        wrapper: makeWrapper(queryClient),
      },
    );

    await waitFor(() => expect(result.current.linkedSpace?.id).toBe("sp_a"));

    // Start linked Share while /content is still cold/in-flight, then switch to a non-HTML file B.
    const pendingShare = result.current.share();
    await waitFor(() => expect(releaseContent).toBeTypeOf("function"));
    rerender({
      enabled: false,
      html: "SECRET_TOKEN = 'do-not-publish'",
      path: "secrets.py",
      locatorKey: "session:s1:secrets.py",
      writeBack,
    });

    await act(async () => {
      releaseContent?.();
      await pendingShare;
    });

    expect(postPaths).toEqual([]);
    expect(writeBack).not.toHaveBeenCalled();
    expect(result.current.shareOpen).toBe(false);
  });

  it("overrides an inline Space ID when Publish as new Space runs on a read-only file", async () => {
    const readOnlyHtml =
      '<html><head><meta name="omnigent-space-id" content="sp_old" /></head><body>v1</body></html>';
    const postPaths: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://localhost");
        const method = init?.method ?? "GET";
        if (method === "POST") postPaths.push(url.pathname);
        if (method === "GET" && url.pathname === "/v1/spaces/sp_old") {
          return new Response(JSON.stringify(makeSpace({ id: "sp_old", name: "Original" })), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (method === "GET" && url.pathname === "/v1/spaces/sp_old/revisions/rev_1") {
          return new Response(
            JSON.stringify({
              revision_id: "rev_1",
              html: readOnlyHtml,
              sdk_version: 1,
              capabilities: [],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (method === "POST" && url.pathname === "/v1/spaces") {
          return new Response(
            JSON.stringify(makeSpace({ id: "sp_fork", name: "Forked", published_revision: null })),
            { status: 201, headers: { "Content-Type": "application/json" } },
          );
        }
        if (method === "POST" && url.pathname === "/v1/spaces/sp_fork/revisions") {
          return new Response(JSON.stringify({ id: "rev_f1" }), {
            status: 201,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (method === "POST" && url.pathname === "/v1/spaces/sp_fork/publish") {
          return new Response(
            JSON.stringify(
              makeSpace({
                id: "sp_fork",
                name: "Forked",
                published_revision: "rev_f1",
                version: "v2",
              }),
            ),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (method === "GET" && url.pathname === "/v1/spaces/sp_fork") {
          return new Response(
            JSON.stringify(
              makeSpace({
                id: "sp_fork",
                name: "Forked",
                published_revision: "rev_f1",
                version: "v2",
              }),
            ),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (method === "GET" && url.pathname === "/v1/spaces/sp_fork/revisions/rev_f1") {
          return new Response(
            JSON.stringify({
              revision_id: "rev_f1",
              html: readOnlyHtml.replace("sp_old", "sp_fork"),
              sdk_version: 1,
              capabilities: [],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        return new Response(JSON.stringify({}), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );

    const { result } = renderHook(
      () =>
        useHtmlSpacePromotion({
          enabled: true,
          html: readOnlyHtml,
          path: "copy.html",
          locatorKey: "project:p1:f1",
          // No writeBack: simulates a read-only file.
        }),
      { wrapper: makeWrapper(queryClient) },
    );

    await waitFor(() => expect(result.current.linkedSpace?.id).toBe("sp_old"));

    await act(async () => {
      await result.current.publishNew();
    });

    await waitFor(() => expect(result.current.linkedSpace?.id).toBe("sp_fork"));

    // Subsequent update targets the new Space, not the original inline sp_old.
    postPaths.length = 0;
    await act(async () => {
      await result.current.updateLinked();
    });
    expect(postPaths).toEqual(["/v1/spaces/sp_fork/revisions", "/v1/spaces/sp_fork/publish"]);
  });

  it("does not open Share over another file if the user switches files while promoting", async () => {
    let finishCreate!: () => void;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://localhost");
        const method = init?.method ?? "GET";
        if (method === "POST" && url.pathname === "/v1/spaces") {
          await new Promise<void>((resolve) => {
            finishCreate = resolve;
          });
          return new Response(
            JSON.stringify(makeSpace({ id: "sp_slow", published_revision: null })),
            { status: 201, headers: { "Content-Type": "application/json" } },
          );
        }
        if (method === "POST" && url.pathname === "/v1/spaces/sp_slow/revisions") {
          return new Response(JSON.stringify({ id: "rev_1" }), {
            status: 201,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (method === "POST" && url.pathname === "/v1/spaces/sp_slow/publish") {
          return new Response(
            JSON.stringify(
              makeSpace({ id: "sp_slow", published_revision: "rev_1", version: "v2" }),
            ),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        return new Response(JSON.stringify({}), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );

    const writeBack = vi.fn(async () => undefined);
    const { result, rerender } = renderHook(
      (props: UseHtmlSpacePromotionOptions) => useHtmlSpacePromotion(props),
      {
        initialProps: {
          enabled: true,
          html: "<html><body>First</body></html>",
          path: "first.html",
          locatorKey: "session:s1:first.html",
          writeBack,
        },
        wrapper: makeWrapper(queryClient),
      },
    );

    const pendingShare = result.current.share();
    await waitFor(() => expect(finishCreate).toBeTypeOf("function"));

    // Switch to another HTML file before creation finishes.
    rerender({
      enabled: true,
      html: "<html><body>Second</body></html>",
      path: "second.html",
      locatorKey: "session:s1:second.html",
      writeBack,
    });

    await act(async () => {
      finishCreate();
      await pendingShare;
    });

    expect(result.current.shareOpen).toBe(false);
    expect(writeBack).not.toHaveBeenCalled();
  });

  it("does not override a newer inline Space ID if the same file changes while publishing a new Space", async () => {
    const htmlWithA =
      '<html><head><meta name="omnigent-space-id" content="sp_a" /></head><body>A</body></html>';
    const htmlWithB =
      '<html><head><meta name="omnigent-space-id" content="sp_b" /></head><body>B</body></html>';
    let finishCreate!: () => void;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://localhost");
        const method = init?.method ?? "GET";
        if (method === "GET" && url.pathname === "/v1/spaces/sp_a") {
          return new Response(JSON.stringify(makeSpace({ id: "sp_a", name: "Space A" })), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (method === "GET" && url.pathname === "/v1/spaces/sp_b") {
          return new Response(JSON.stringify(makeSpace({ id: "sp_b", name: "Space B" })), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (method === "POST" && url.pathname === "/v1/spaces") {
          await new Promise<void>((resolve) => {
            finishCreate = resolve;
          });
          return new Response(
            JSON.stringify(makeSpace({ id: "sp_c", name: "Space C", published_revision: null })),
            { status: 201, headers: { "Content-Type": "application/json" } },
          );
        }
        if (method === "POST" && url.pathname === "/v1/spaces/sp_c/revisions") {
          return new Response(JSON.stringify({ id: "rev_c1" }), {
            status: 201,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (method === "POST" && url.pathname === "/v1/spaces/sp_c/publish") {
          return new Response(
            JSON.stringify(
              makeSpace({
                id: "sp_c",
                name: "Space C",
                published_revision: "rev_c1",
                version: "v2",
              }),
            ),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        return new Response(
          JSON.stringify({
            revision_id: "rev_1",
            html: htmlWithB,
            sdk_version: 1,
            capabilities: [],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }),
    );

    const { result, rerender } = renderHook(
      (props: UseHtmlSpacePromotionOptions) => useHtmlSpacePromotion(props),
      {
        initialProps: {
          enabled: true,
          html: htmlWithA,
          path: "same.html",
          locatorKey: "session:s1:same.html",
        },
        wrapper: makeWrapper(queryClient),
      },
    );

    await waitFor(() => expect(result.current.linkedSpace?.id).toBe("sp_a"));

    // Start Publish as new Space (creating sp_c) while file links to sp_a.
    const pendingPublish = result.current.publishNew({ openShare: true });
    await waitFor(() => expect(finishCreate).toBeTypeOf("function"));

    // Same file is updated on disk to link to sp_b before sp_c finishes.
    rerender({
      enabled: true,
      html: htmlWithB,
      path: "same.html",
      locatorKey: "session:s1:same.html",
    });

    await act(async () => {
      finishCreate();
      await pendingPublish;
    });

    await waitFor(() => expect(result.current.linkedSpace?.id).toBe("sp_b"));
    expect(result.current.shareOpen).toBe(false);
  });

  it("refuses to fork a duplicate Space on Share while a linked Space lookup is pending or transiently failing", async () => {
    const htmlWithLink =
      '<html><head><meta name="omnigent-space-id" content="sp_linked" /></head><body>Hi</body></html>';
    const postPaths: string[] = [];
    let failLookup!: () => void;

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://localhost");
        const method = init?.method ?? "GET";
        if (method === "POST") postPaths.push(url.pathname);
        if (method === "GET" && url.pathname === "/v1/spaces/sp_linked") {
          await new Promise<void>((resolve) => {
            failLookup = resolve;
          });
          return new Response(JSON.stringify({ error: { message: "Temporary error" } }), {
            status: 503,
            headers: { "Content-Type": "application/json" },
          });
        }
        return new Response(JSON.stringify({}), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );

    const { result } = renderHook(
      () =>
        useHtmlSpacePromotion({
          enabled: true,
          html: htmlWithLink,
          path: "linked.html",
          locatorKey: "session:s1:linked.html",
        }),
      { wrapper: makeWrapper(queryClient) },
    );

    await waitFor(() => expect(failLookup).toBeTypeOf("function"));
    expect(result.current.linkStatus).toBe("loading");
    expect(result.current.linkUnresolved).toBe(true);

    // Calling Share while lookup is pending must not create a duplicate Space.
    await act(async () => {
      await result.current.share();
    });
    expect(postPaths).toEqual([]);

    // Resolve lookup with 503 transient error; retryDelay: 0 settles useSpace's retries quickly.
    const fastClient = new QueryClient({ defaultOptions: { queries: { retryDelay: 0 } } });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://localhost");
        const method = init?.method ?? "GET";
        if (method === "POST") postPaths.push(url.pathname);
        return new Response(JSON.stringify({ error: { message: "Temporary error" } }), {
          status: 503,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );
    const { result: errResult } = renderHook(
      () =>
        useHtmlSpacePromotion({
          enabled: true,
          html: htmlWithLink,
          path: "linked.html",
          locatorKey: "session:s1:linked.html",
        }),
      { wrapper: makeWrapper(fastClient) },
    );

    await waitFor(() => expect(errResult.current.linkStatus).toBe("error"));
    expect(errResult.current.linkUnresolved).toBe(true);
    await act(async () => {
      await errResult.current.share();
    });
    expect(postPaths).toEqual([]);
    failLookup();
  });

  it("refreshes the linked Space after a version-conflict failure so a deliberate retry succeeds", async () => {
    const localHtml =
      '<html><head><meta name="omnigent-space-id" content="sp_1" /></head><body>local edit</body></html>';
    const initialPublishedHtml =
      '<html><head><meta name="omnigent-space-id" content="sp_1" /></head><body>v1</body></html>';
    let serverVersion = "v1";
    let serverRevision = "rev_1";
    const revisionPayloads: Record<string, unknown>[] = [];
    const publishPayloads: Record<string, unknown>[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://localhost");
        const method = init?.method ?? "GET";
        const body =
          typeof init?.body === "string"
            ? (JSON.parse(init.body) as Record<string, unknown>)
            : null;
        if (method === "GET" && url.pathname === "/v1/spaces/sp_1") {
          return new Response(
            JSON.stringify(
              makeSpace({
                id: "sp_1",
                published_revision: serverRevision,
                version: serverVersion,
              }),
            ),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (method === "GET" && url.pathname.startsWith("/v1/spaces/sp_1/revisions/")) {
          return new Response(
            JSON.stringify({
              revision_id: serverRevision,
              html: initialPublishedHtml,
              sdk_version: 1,
              capabilities: [],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (method === "POST" && url.pathname === "/v1/spaces/sp_1/revisions") {
          if (body) revisionPayloads.push(body);
          return new Response(JSON.stringify({ id: `rev_try_${revisionPayloads.length}` }), {
            status: 201,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (method === "POST" && url.pathname === "/v1/spaces/sp_1/publish") {
          if (body) publishPayloads.push(body);
          if (body?.if_version !== serverVersion) {
            return new Response(
              JSON.stringify({ error: { code: "CONFLICT", message: "Version conflict" } }),
              { status: 409, headers: { "Content-Type": "application/json" } },
            );
          }
          serverVersion = "v3";
          serverRevision = String(body.revision_id);
          return new Response(
            JSON.stringify(
              makeSpace({
                id: "sp_1",
                published_revision: serverRevision,
                version: serverVersion,
              }),
            ),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        return new Response(JSON.stringify({}), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );

    const { result } = renderHook(
      () =>
        useHtmlSpacePromotion({
          enabled: true,
          html: localHtml,
          path: "report.html",
          locatorKey: "session:s1:report.html",
        }),
      { wrapper: makeWrapper(queryClient) },
    );

    await waitFor(() => expect(result.current.linkedSpace?.version).toBe("v1"));

    // Another editor publishes rev_other / v2 concurrently before our update runs.
    serverVersion = "v2";
    serverRevision = "rev_other";

    // First attempt conflicts against stale v1 and triggers a cache refresh (no silent auto-retry).
    let firstResult: Space | null = makeSpace();
    await act(async () => {
      firstResult = await result.current.updateLinked();
    });
    expect(firstResult).toBeNull();
    expect(publishPayloads).toHaveLength(1);
    expect(publishPayloads[0].if_version).toBe("v1");

    // Linked Space refreshes to the concurrent publication's revision and version.
    await waitFor(() => expect(result.current.linkedSpace?.version).toBe("v2"));
    expect(result.current.linkedSpace?.published_revision).toBe("rev_other");

    // Deliberate retry now builds against rev_other / v2 and succeeds.
    let secondResult!: Space | null;
    await act(async () => {
      secondResult = await result.current.updateLinked();
    });
    expect(secondResult?.version).toBe("v3");
    expect(revisionPayloads[1].base_revision_id).toBe("rev_other");
    expect(publishPayloads[1].if_version).toBe("v2");
  });

  it("retains a newly forked Space link when Publish as new Space completes while viewing another file (A -> B -> A)", async () => {
    const fileAHtml =
      '<html><head><meta name="omnigent-space-id" content="sp_a" /></head><body>A</body></html>';
    let finishFork!: () => void;
    const postPaths: string[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = new URL(String(input), "http://localhost");
        const method = init?.method ?? "GET";
        if (method === "POST") postPaths.push(url.pathname);
        if (method === "GET" && url.pathname === "/v1/spaces/sp_a") {
          return new Response(JSON.stringify(makeSpace({ id: "sp_a", name: "Original A" })), {
            status: 200,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (method === "POST" && url.pathname === "/v1/spaces/sp_a/revisions") {
          return new Response(JSON.stringify({ id: "rev_a2" }), {
            status: 201,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (method === "POST" && url.pathname === "/v1/spaces/sp_a/publish") {
          return new Response(
            JSON.stringify(
              makeSpace({
                id: "sp_a",
                name: "Original A",
                published_revision: "rev_a2",
                version: "v2",
              }),
            ),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (method === "POST" && url.pathname === "/v1/spaces") {
          await new Promise<void>((resolve) => {
            finishFork = resolve;
          });
          return new Response(
            JSON.stringify(
              makeSpace({ id: "sp_fork", name: "Forked A", published_revision: null }),
            ),
            { status: 201, headers: { "Content-Type": "application/json" } },
          );
        }
        if (method === "POST" && url.pathname === "/v1/spaces/sp_fork/revisions") {
          return new Response(JSON.stringify({ id: "rev_f1" }), {
            status: 201,
            headers: { "Content-Type": "application/json" },
          });
        }
        if (method === "POST" && url.pathname === "/v1/spaces/sp_fork/publish") {
          return new Response(
            JSON.stringify(
              makeSpace({
                id: "sp_fork",
                name: "Forked A",
                published_revision: "rev_f1",
                version: "v2",
              }),
            ),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        if (method === "GET" && url.pathname === "/v1/spaces/sp_fork") {
          return new Response(
            JSON.stringify(
              makeSpace({
                id: "sp_fork",
                name: "Forked A",
                published_revision: "rev_f1",
                version: "v2",
              }),
            ),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        return new Response(
          JSON.stringify({
            revision_id: "rev_1",
            html: fileAHtml,
            sdk_version: 1,
            capabilities: [],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }),
    );

    const { result, rerender } = renderHook(
      (props: UseHtmlSpacePromotionOptions) => useHtmlSpacePromotion(props),
      {
        initialProps: {
          enabled: true,
          html: fileAHtml,
          path: "a.html",
          locatorKey: "session:s1:a.html",
        },
        wrapper: makeWrapper(queryClient),
      },
    );

    await waitFor(() => expect(result.current.linkedSpace?.id).toBe("sp_a"));

    // Step 1: Update A first so inline-meta path runs.
    await act(async () => {
      await result.current.updateLinked();
    });

    // Step 2: Start Publish as new Space on A, then switch to file B before it finishes.
    const pendingFork = result.current.publishNew();
    await waitFor(() => expect(finishFork).toBeTypeOf("function"));
    rerender({
      enabled: true,
      html: "<html><body>B</body></html>",
      path: "b.html",
      locatorKey: "session:s1:b.html",
    });

    // Step 3: Fork completes offscreen while B is active.
    await act(async () => {
      finishFork();
      await pendingFork;
    });

    // Step 4: Return to A — must select sp_fork, not fall back to sp_a.
    rerender({
      enabled: true,
      html: fileAHtml,
      path: "a.html",
      locatorKey: "session:s1:a.html",
    });
    await waitFor(() => expect(result.current.linkedSpace?.id).toBe("sp_fork"));

    postPaths.length = 0;
    await act(async () => {
      await result.current.updateLinked();
    });
    expect(postPaths).toEqual(["/v1/spaces/sp_fork/revisions", "/v1/spaces/sp_fork/publish"]);
  });

  it.each([
    ["empty sessionStorage", null],
    ["previously populated sessionStorage", "sp_older"],
  ] as const)(
    "keeps the newly published Space as the update target when sessionStorage writes fail (%s)",
    async (_label, priorStoredId) => {
      const locatorKey = "session:s1:quota.html";
      if (priorStoredId) {
        sessionStorage.setItem(
          `omnigent:html-space-link:${locatorKey}`,
          JSON.stringify({ spaceId: priorStoredId, replacedMetaId: null }),
        );
      }
      vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
        throw new Error("QuotaExceededError");
      });

      const postPaths: string[] = [];
      vi.stubGlobal(
        "fetch",
        vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
          const url = new URL(String(input), "http://localhost");
          const method = init?.method ?? "GET";
          if (method === "POST") postPaths.push(url.pathname);
          if (method === "GET" && url.pathname === "/v1/spaces/sp_older") {
            return new Response(JSON.stringify(makeSpace({ id: "sp_older", name: "Older" })), {
              status: 200,
              headers: { "Content-Type": "application/json" },
            });
          }
          if (method === "POST" && url.pathname === "/v1/spaces") {
            return new Response(
              JSON.stringify(
                makeSpace({ id: "sp_mem", name: "New Space", published_revision: null }),
              ),
              { status: 201, headers: { "Content-Type": "application/json" } },
            );
          }
          if (method === "POST" && url.pathname === "/v1/spaces/sp_mem/revisions") {
            return new Response(JSON.stringify({ id: "rev_m1" }), {
              status: 201,
              headers: { "Content-Type": "application/json" },
            });
          }
          if (method === "POST" && url.pathname === "/v1/spaces/sp_mem/publish") {
            return new Response(
              JSON.stringify(
                makeSpace({
                  id: "sp_mem",
                  name: "New Space",
                  published_revision: "rev_m1",
                  version: "v2",
                }),
              ),
              { status: 200, headers: { "Content-Type": "application/json" } },
            );
          }
          if (method === "GET" && url.pathname === "/v1/spaces/sp_mem") {
            return new Response(
              JSON.stringify(
                makeSpace({
                  id: "sp_mem",
                  name: "New Space",
                  published_revision: "rev_m1",
                  version: "v2",
                }),
              ),
              { status: 200, headers: { "Content-Type": "application/json" } },
            );
          }
          return new Response(
            JSON.stringify({
              revision_id: "rev_1",
              html: "<html><body>hi</body></html>",
              sdk_version: 1,
              capabilities: [],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }),
      );

      const { result } = renderHook(
        () =>
          useHtmlSpacePromotion({
            enabled: true,
            html: "<html><body>hi</body></html>",
            path: "quota.html",
            locatorKey,
          }),
        { wrapper: makeWrapper(queryClient) },
      );

      if (priorStoredId) {
        await waitFor(() => expect(result.current.linkedSpace?.id).toBe("sp_older"));
      }

      await act(async () => {
        await result.current.publishNew();
      });

      await waitFor(() => expect(result.current.linkedSpace?.id).toBe("sp_mem"));

      postPaths.length = 0;
      await act(async () => {
        await result.current.updateLinked();
      });
      expect(postPaths).toEqual(["/v1/spaces/sp_mem/revisions", "/v1/spaces/sp_mem/publish"]);
    },
  );
});
