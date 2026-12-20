// Guards useHtmlSpacePromotion state transitions, Share auto-promotion, and file-switch race safety.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import type { Space } from "@/spaces/api/spaceApi";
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
        if (method === "GET" && url.pathname === "/v1/spaces/sp_1/content") {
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

    // Edit local HTML: Share updates first, then opens.
    rerender({
      enabled: true,
      html: publishedHtml.replace("v1", "v2"),
      path: "report.html",
      locatorKey: "session:s1:report.html",
    });
    await waitFor(() => expect(result.current.hasUnpublishedChanges).toBe(true));

    await act(async () => {
      await result.current.share();
    });
    expect(postPaths).toEqual(["/v1/spaces/sp_1/revisions", "/v1/spaces/sp_1/publish"]);
    expect(result.current.shareOpen).toBe(true);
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
});
