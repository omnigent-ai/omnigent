// Guards promoting HTML files to Spaces, updating linked Spaces, cleanup on failure, and write-back guards.

import { QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Space } from "@/spaces/api/spaceApi";
import { readHtmlSpaceId } from "./htmlSpaceMetadata";
import {
  clearRememberedHtmlSpaceLink,
  getRememberedHtmlSpaceLink,
  promoteHtmlToSpace,
  resetHtmlSpaceLinksForTesting,
} from "./promoteHtmlToSpace";

interface RecordedRequest {
  method: string;
  path: string;
  body: Record<string, unknown> | null;
}

function makeSpace(overrides: Partial<Space> = {}): Space {
  return {
    id: "sp_123",
    name: "Quarterly Report",
    owner_id: "alice@example.com",
    viewer_id: "alice@example.com",
    published_revision: null,
    version: "v1",
    permissions: { read: true, write_data: true, publish: true, manage: true },
    ...overrides,
  };
}

function mockSpaceServer(
  handler: (req: RecordedRequest) => [number, unknown] | Promise<[number, unknown]>,
): RecordedRequest[] {
  const recorded: RecordedRequest[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = new URL(String(input), "http://localhost");
      const method = init?.method ?? "GET";
      const body =
        typeof init?.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : null;
      const req = { method, path: `${url.pathname}${url.search}`, body };
      recorded.push(req);
      const [status, reply] = await handler(req);
      return new Response(JSON.stringify(reply), {
        status,
        headers: { "Content-Type": "application/json" },
      });
    }),
  );
  return recorded;
}

describe("promoteHtmlToSpace", () => {
  let queryClient: QueryClient;

  beforeEach(() => {
    queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    sessionStorage.clear();
    resetHtmlSpaceLinksForTesting();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("promotes plain HTML to a new Space and writes the Space ID meta tag back", async () => {
    const requests = mockSpaceServer(({ method, path }) => {
      if (method === "POST" && path === "/v1/spaces") return [201, makeSpace()];
      if (method === "POST" && path === "/v1/spaces/sp_123/revisions")
        return [201, { id: "rev_1" }];
      if (method === "POST" && path === "/v1/spaces/sp_123/publish") {
        return [200, makeSpace({ published_revision: "rev_1", version: "v2" })];
      }
      throw new Error(`Unexpected ${method} ${path}`);
    });
    const written: string[] = [];
    const html =
      "<!doctype html><html><head><title>Quarterly Report</title></head><body>Hi</body></html>";

    const result = await promoteHtmlToSpace({
      html,
      path: "reports/q4.html",
      writeBack: async (updated) => {
        written.push(updated);
      },
      verifySourceUnchanged: async () => true,
      locatorKey: "session:s1:reports/q4.html",
      queryClient,
    });

    expect(result.created).toBe(true);
    expect(result.wroteMeta).toBe(true);
    expect(result.space.published_revision).toBe("rev_1");
    expect(written).toHaveLength(1);
    expect(readHtmlSpaceId(written[0])).toBe("sp_123");
    const revBody = requests.find((r) => r.path === "/v1/spaces/sp_123/revisions")?.body;
    expect(revBody?.capabilities).toEqual([]);
    expect(revBody?.collections).toEqual({});
    expect(readHtmlSpaceId(String(revBody?.html))).toBe("sp_123");
  });

  it("declares observed preview collections when promoting SDK HTML without a manifest", async () => {
    const requests = mockSpaceServer(({ method, path }) => {
      if (method === "POST" && path === "/v1/spaces") return [201, makeSpace({ id: "sp_sdk" })];
      if (method === "POST" && path === "/v1/spaces/sp_sdk/revisions")
        return [201, { id: "rev_1" }];
      if (method === "POST" && path === "/v1/spaces/sp_sdk/publish") {
        return [200, makeSpace({ id: "sp_sdk", published_revision: "rev_1", version: "v2" })];
      }
      throw new Error(`Unexpected ${method} ${path}`);
    });

    // Initial promotion grants both read and write even when preview only ran an initial list().
    const result = await promoteHtmlToSpace({
      html: "<html><body><script>window.omnigent.connect()</script></body></html>",
      path: "tracker.html",
      observedCollections: [
        { name: "tasks", write: false },
        { name: "invalid name!", write: true },
      ],
      queryClient,
    });

    expect(result.created).toBe(true);
    expect(result.space.published_revision).toBe("rev_1");
    const revBody = requests.find((r) => r.path === "/v1/spaces/sp_sdk/revisions")?.body;
    expect(revBody?.capabilities).toEqual(["data.read", "data.write"]);
    expect(revBody?.collections).toEqual({
      tasks: { type: "object", additionalProperties: true },
    });
  });

  it("discards the unbuilt Space if uploading the first revision fails", async () => {
    const requests = mockSpaceServer(({ method, path }) => {
      if (method === "POST" && path === "/v1/spaces") return [201, makeSpace({ id: "sp_fail" })];
      if (method === "POST" && path === "/v1/spaces/sp_fail/revisions") {
        return [400, { error: { code: "invalid_input", message: "Bad revision" } }];
      }
      if (method === "DELETE" && path === "/v1/spaces/sp_fail?if_unbuilt=true") {
        return [200, { deleted: true }];
      }
      throw new Error(`Unexpected ${method} ${path}`);
    });

    await expect(
      promoteHtmlToSpace({
        html: "<html><body>Broken</body></html>",
        path: "broken.html",
        queryClient,
      }),
    ).rejects.toThrow(/Bad revision/);

    expect(
      requests.some(
        (r) => r.method === "DELETE" && r.path === "/v1/spaces/sp_fail?if_unbuilt=true",
      ),
    ).toBe(true);
  });

  it("updates an existing Space with base_revision_id when the HTML has no manifest, merging newly observed collections", async () => {
    const existing = makeSpace({ id: "sp_existing", published_revision: "rev_old", version: "v3" });
    const tasksSchema = {
      type: "object",
      properties: { title: { type: "string" } },
      required: ["title"],
    };
    let baseCapabilities: string[] = ["data.read"];
    const requests = mockSpaceServer(({ method, path }) => {
      if (method === "GET" && path === "/v1/spaces/sp_existing/revisions/rev_old") {
        return [
          200,
          {
            revision_id: "rev_old",
            html: "<html><body>v1</body></html>",
            sdk_version: 1,
            capabilities: baseCapabilities,
            collections: { tasks: tasksSchema },
          },
        ];
      }
      if (method === "POST" && path === "/v1/spaces/sp_existing/revisions") {
        return [201, { id: "rev_new" }];
      }
      if (method === "POST" && path === "/v1/spaces/sp_existing/publish") {
        return [200, { ...existing, published_revision: "rev_new", version: "v4" }];
      }
      throw new Error(`Unexpected ${method} ${path}`);
    });
    const writeBack = vi.fn(async () => undefined);
    const html =
      '<html><head><meta name="omnigent-space-id" content="sp_existing" /></head><body>v2</body></html>';

    // Without observed collections, sends only base_revision_id + html (no extra GET).
    const plainResult = await promoteHtmlToSpace({
      html,
      path: "app.html",
      targetSpace: existing,
      writeBack,
      queryClient,
    });
    expect(plainResult.created).toBe(false);
    expect(plainResult.wroteMeta).toBe(true);
    expect(writeBack).not.toHaveBeenCalled();
    const plainBody = requests.find((r) => r.path === "/v1/spaces/sp_existing/revisions")?.body;
    expect(plainBody?.base_revision_id).toBe("rev_old");
    expect(plainBody?.collections).toBeUndefined();

    // Read-only preview activity on an existing collection must NOT widen a read-only Space to data.write.
    requests.length = 0;
    await promoteHtmlToSpace({
      html,
      path: "app.html",
      targetSpace: existing,
      observedCollections: [{ name: "tasks", write: false }],
      queryClient,
    });
    const readOnlyBody = requests.find((r) => r.path === "/v1/spaces/sp_existing/revisions")?.body;
    expect(readOnlyBody?.base_revision_id).toBe("rev_old");
    expect(readOnlyBody?.capabilities).toBeUndefined();
    expect(readOnlyBody?.collections).toBeUndefined();

    // Newly observed collections (including prototype names like `constructor`) and writes merge cleanly.
    baseCapabilities = ["sessions.read", "data.read"];
    requests.length = 0;
    await promoteHtmlToSpace({
      html,
      path: "app.html",
      targetSpace: existing,
      observedCollections: [
        { name: "tasks", write: false },
        { name: "notes", write: true },
        { name: "constructor", write: false },
      ],
      queryClient,
    });
    const mergedBody = requests.find((r) => r.path === "/v1/spaces/sp_existing/revisions")?.body;
    expect(mergedBody?.base_revision_id).toBe("rev_old");
    expect(mergedBody?.collections).toEqual({
      tasks: tasksSchema,
      notes: { type: "object", additionalProperties: true },
      constructor: { type: "object", additionalProperties: true },
    });
    expect(mergedBody?.capabilities).toEqual(
      expect.arrayContaining(["sessions.read", "data.read", "data.write"]),
    );
  });

  it("skips writing back if the live source check fails, keeping a fallback scoped to the replaced inline ID", async () => {
    mockSpaceServer(({ method, path }) => {
      if (method === "POST" && path === "/v1/spaces") return [201, makeSpace({ id: "sp_stale" })];
      if (method === "POST" && path === "/v1/spaces/sp_stale/revisions")
        return [201, { id: "rev_1" }];
      if (method === "POST" && path === "/v1/spaces/sp_stale/publish") {
        return [200, makeSpace({ id: "sp_stale", published_revision: "rev_1", version: "v2" })];
      }
      throw new Error(`Unexpected ${method} ${path}`);
    });
    const writeBack = vi.fn(async () => undefined);
    const locatorKey = "session:s1:report.html";

    const result = await promoteHtmlToSpace({
      html: '<html><head><meta name="omnigent-space-id" content="sp_old" /></head><body>v1</body></html>',
      path: "report.html",
      writeBack,
      verifySourceUnchanged: async () => false,
      locatorKey,
      queryClient,
    });

    expect(writeBack).not.toHaveBeenCalled();
    expect(result.wroteMeta).toBe(false);
    expect(result.writeBackSkippedReason).toBe("stale");
    expect(getRememberedHtmlSpaceLink(locatorKey, "sp_old")).toBe("sp_stale");
    expect(getRememberedHtmlSpaceLink(locatorKey, "sp_other")).toBeNull();
    clearRememberedHtmlSpaceLink(locatorKey);
    expect(getRememberedHtmlSpaceLink(locatorKey, "sp_old")).toBeNull();
  });

  it("refuses updates when the viewer lacks publish permission", async () => {
    const readOnly = makeSpace({
      id: "sp_ro",
      permissions: { read: true, write_data: false, publish: false, manage: false },
    });
    await expect(
      promoteHtmlToSpace({
        html: "<html><body>Edit</body></html>",
        path: "app.html",
        targetSpace: readOnly,
        queryClient,
      }),
    ).rejects.toThrow(/permission to publish/i);
  });
});
