import { afterEach, describe, expect, it, vi } from "vitest";

import type * as IdentityModule from "@/lib/identity";
import { SLICE_KEY_HEADER } from "@/lib/routingKey";
import { ApiError } from "@/lib/sessionsApi";

import {
  createSpace,
  createSpaceFromTemplate,
  createSpaceRevision,
  getSpaceRevision,
  getSpaceTemplate,
  listSpaceTemplateShares,
  SpaceApiError,
  getSpace,
  getSpaceContent,
  getSpaceShelf,
  getSessionSpaceChoices,
  getSessionSpaces,
  listSpaceComments,
  listSpaces,
  listSharedSpaces,
  callSpaceRpc,
  spaceRoutingKey,
  type SpaceRpcRequest,
} from "./spaceApi";

const fetchMock = vi.fn<(input: RequestInfo | URL, init?: RequestInit) => Promise<Response>>();
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof IdentityModule>()),
  authenticatedFetch: (input: RequestInfo | URL, init?: RequestInit) => fetchMock(input, init),
}));

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const WIRE_SPACE = {
  id: "app-1",
  name: "Team board",
  owner_id: "owner@example.com",
  viewer_id: "viewer@example.com",
  viewer_principal_id: "42",
  published_revision: null,
  version: "v1",
  permissions: { read: true, write_data: true, publish: true, manage: false },
};

afterEach(() => {
  fetchMock.mockReset();
});

describe("space API", () => {
  describe("the published content", () => {
    const WIRE_CONTENT = {
      revision_id: "rev-1",
      html: "<main></main>",
      sdk_version: 1,
      capabilities: ["data.read"],
    };

    it("keeps the automation the revision suggests", async () => {
      const automation = {
        name: "Refresh the board",
        prompt: "Refresh it.",
        schedule: "FREQ=DAILY;BYHOUR=8;BYMINUTE=0",
      };
      fetchMock.mockResolvedValueOnce(json({ ...WIRE_CONTENT, automation }));

      expect((await getSpaceContent("app-1")).automation).toEqual(automation);
    });

    it("suggests none for a revision without one, or from an older server", async () => {
      fetchMock.mockResolvedValueOnce(json({ ...WIRE_CONTENT, automation: null }));
      expect((await getSpaceContent("app-1")).automation).toBeUndefined();
      fetchMock.mockResolvedValueOnce(json(WIRE_CONTENT));
      expect((await getSpaceContent("app-1")).automation).toBeUndefined();
    });

    it("drops a schedule that isn't text and keeps the rest", async () => {
      fetchMock.mockResolvedValueOnce(
        json({
          ...WIRE_CONTENT,
          automation: { name: "Refresh", prompt: "Refresh it.", schedule: 7 },
        }),
      );

      expect((await getSpaceContent("app-1")).automation).toEqual({
        name: "Refresh",
        prompt: "Refresh it.",
      });
    });
  });

  it("reads a space from the space routes", async () => {
    fetchMock.mockResolvedValueOnce(json(WIRE_SPACE));

    expect(await getSpace("app/1")).toEqual(WIRE_SPACE);
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/spaces/app%2F1");
  });

  it("raises the server's code, request ID and details as an ApiError", async () => {
    fetchMock.mockResolvedValueOnce(
      json(
        {
          error: {
            code: "CONFLICT",
            message: "The space changed.",
            request_id: "req-1",
            details: { reason: "REVISION_CHANGED" },
          },
        },
        409,
      ),
    );

    const error = await getSpace("app-1").catch((caught: unknown) => caught);

    expect(error).toBeInstanceOf(SpaceApiError);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({
      status: 409,
      code: "CONFLICT",
      message: "The space changed.",
      requestId: "req-1",
      details: { reason: "REVISION_CHANGED" },
    });
  });

  it("reports a sign-in page instead of JSON as an expired sign-in", async () => {
    fetchMock.mockResolvedValueOnce(
      new Response("<html></html>", { status: 200, headers: { "Content-Type": "text/html" } }),
    );

    await expect(getSpace("app-1")).rejects.toMatchObject({ status: 401 });
  });

  it("rejects a space the server returned without its permissions", async () => {
    fetchMock.mockResolvedValueOnce(json({ ...WIRE_SPACE, permissions: undefined }));

    await expect(getSpace("app-1")).rejects.toMatchObject({ code: "INTERNAL" });
  });

  it("lists spaces shared with the viewer", async () => {
    fetchMock.mockResolvedValueOnce(
      json({ items: [{ ...WIRE_SPACE, shared_via: "group", owner_email: "owner@example.com" }] }),
    );

    const shared = await listSharedSpaces();

    expect(fetchMock.mock.calls[0][0]).toBe("/v1/spaces/shared?limit=100");
    expect(fetchMock.mock.calls[0][1]?.method).toBeUndefined();
    expect(shared).toEqual([
      { ...WIRE_SPACE, shared_via: "group", owner_email: "owner@example.com" },
    ]);
  });

  it("follows every page of the viewer's spaces and lists them oldest first", async () => {
    fetchMock
      .mockResolvedValueOnce(
        json({ items: [{ ...WIRE_SPACE, id: "b", created_at: 20 }], next_cursor: "b" }),
      )
      .mockResolvedValueOnce(json({ items: [], next_cursor: "c" }))
      .mockResolvedValueOnce(
        json({ items: [{ ...WIRE_SPACE, id: "d", created_at: 10 }], next_cursor: null }),
      );

    const spaces = await listSpaces();

    expect(fetchMock.mock.calls.map((call) => call[0])).toEqual([
      "/v1/spaces?limit=100",
      "/v1/spaces?limit=100&cursor=b",
      "/v1/spaces?limit=100&cursor=c",
    ]);
    expect(spaces.map((space) => space.id)).toEqual(["d", "b"]);
  });

  it("follows every page of the pins and of the spaces shown beside a session", async () => {
    fetchMock
      .mockResolvedValueOnce(
        json({ pinned: [{ id: "a", name: "A" }], has_owned: true, next_cursor: "p1" }),
      )
      .mockResolvedValueOnce(
        json({ pinned: [{ id: "b", name: "B" }], has_owned: true, next_cursor: null }),
      )
      .mockResolvedValueOnce(json({ items: [{ ...WIRE_SPACE, id: "a" }], next_cursor: "p1" }))
      .mockResolvedValueOnce(json({ items: [{ ...WIRE_SPACE, id: "b" }], next_cursor: null }));

    const shelf = await getSpaceShelf();
    const beside = await getSessionSpaces("conv_1");

    expect(fetchMock.mock.calls.map((call) => call[0])).toEqual([
      "/v1/spaces/shelf?limit=50",
      "/v1/spaces/shelf?limit=50&cursor=p1",
      "/v1/spaces/sessions/conv_1?limit=20",
      "/v1/spaces/sessions/conv_1?limit=20&cursor=p1",
    ]);
    expect(shelf).toEqual({
      pinned: [
        { id: "a", name: "A" },
        { id: "b", name: "B" },
      ],
      hasOwned: true,
    });
    expect(beside.map((space) => space.id)).toEqual(["a", "b"]);
  });

  it("reads every page of a session's choices, marking the shown and hidden spaces", async () => {
    fetchMock
      .mockResolvedValueOnce(
        json({ items: [{ ...WIRE_SPACE, id: "a", shown: true }], next_cursor: "p1" }),
      )
      .mockResolvedValueOnce(
        json({ items: [{ ...WIRE_SPACE, id: "b", shown: false }], next_cursor: null }),
      );

    const choices = await getSessionSpaceChoices("conv_1");

    expect(fetchMock.mock.calls.map((call) => call[0])).toEqual([
      "/v1/spaces/sessions/conv_1/choices?limit=20",
      "/v1/spaces/sessions/conv_1/choices?limit=20&cursor=p1",
    ]);
    expect(choices.map(({ id, shown }) => ({ id, shown }))).toEqual([
      { id: "a", shown: true },
      { id: "b", shown: false },
    ]);
  });

  it("falls back to the spaces shown beside a session when the server has no choices", async () => {
    fetchMock
      .mockResolvedValueOnce(json({ error: { code: "NOT_FOUND", message: "no route" } }, 404))
      .mockResolvedValueOnce(json({ items: [{ ...WIRE_SPACE, id: "a" }], next_cursor: null }));

    const choices = await getSessionSpaceChoices("conv_1");

    expect(fetchMock.mock.calls.map((call) => call[0])).toEqual([
      "/v1/spaces/sessions/conv_1/choices?limit=20",
      "/v1/spaces/sessions/conv_1?limit=20",
    ]);
    expect(choices.map(({ id, shown }) => ({ id, shown }))).toEqual([{ id: "a", shown: true }]);
  });

  it("passes any other failure on the choices through", async () => {
    fetchMock.mockResolvedValueOnce(json({ error: { code: "INTERNAL", message: "down" } }, 500));

    await expect(getSessionSpaceChoices("conv_1")).rejects.toMatchObject({ status: 500 });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("reads comments past a short page and sorts them by time", async () => {
    const comment = (id: string, createdAt: number) => ({
      id,
      body: id,
      status: "draft",
      anchor: { text: "x" },
      created_by: "a@example.com",
      created_at: createdAt,
      updated_at: createdAt,
    });
    fetchMock
      .mockResolvedValueOnce(json({ items: [], next_cursor: "k", can_comment: true }))
      .mockResolvedValueOnce(
        json({ items: [comment("z", 1), comment("a", 2)], next_cursor: null, can_comment: true }),
      );

    const listed = await listSpaceComments("app-1");

    expect(fetchMock.mock.calls[1][0]).toBe("/v1/spaces/app-1/comments?limit=100&cursor=k");
    expect(listed.items.map((item) => item.id)).toEqual(["z", "a"]);
    expect(listed.canComment).toBe(true);
  });

  it("follows more than a hundred short pages, and refuses a cursor that loops", async () => {
    const comment = (id: string, createdAt: number) => ({
      id,
      body: id,
      status: "draft",
      anchor: { text: "x" },
      created_by: "a@example.com",
      created_at: createdAt,
      updated_at: createdAt,
    });
    // Large comments: a few fit a page, so 601 of them take 101 pages.
    for (let page = 0; page < 101; page++) {
      fetchMock.mockResolvedValueOnce(
        json({
          items: [comment(`c${page}`, page)],
          next_cursor: page < 100 ? `k${page}` : null,
          can_comment: true,
        }),
      );
    }
    const listed = await listSpaceComments("app-1");
    expect(listed.items).toHaveLength(101);
    expect(listed.items.at(-1)?.id).toBe("c100");
    expect(listed.canComment).toBe(true);

    fetchMock
      .mockResolvedValueOnce(json({ items: [], next_cursor: "loop", can_comment: true }))
      .mockResolvedValueOnce(json({ items: [], next_cursor: "loop", can_comment: true }));
    await expect(listSpaceComments("app-1")).rejects.toThrow();
  });
});

describe("per-viewer collections", () => {
  const revision = {
    html: "<main>Course</main>",
    sdk_version: 1 as const,
    capabilities: ["data.read" as const, "data.write" as const],
    collections: { progress: {} },
    collection_scopes: { progress: "viewer" as const },
  };

  it("keeps a revision whose server named its viewer collections", async () => {
    fetchMock.mockResolvedValueOnce(json({ id: "rev", collection_scopes: { progress: "viewer" } }));
    await expect(createSpaceRevision("board", revision)).resolves.toEqual({ id: "rev" });
  });

  it("refuses a revision an older server stored with every collection shared", async () => {
    fetchMock.mockResolvedValueOnce(json({ id: "rev" }));
    await expect(createSpaceRevision("board", revision)).rejects.toThrow(
      "doesn’t support per-viewer collections",
    );
  });
});

describe("createSpace", () => {
  it("transmits optional attribution fields, omits them when unset, and returns the parsed space", async () => {
    fetchMock
      .mockResolvedValueOnce(json({ ...WIRE_SPACE, id: "sp-tpl", name: "Where was I?" }, 201))
      .mockResolvedValueOnce(json({ ...WIRE_SPACE, id: "sp-draft", name: "Board" }, 201));

    const fromTemplate = await createSpace("Where was I?", undefined, {
      source: "new_dialog_builtin_template",
      builtinTemplate: "where-was-i",
    });
    expect(fromTemplate).toMatchObject({ id: "sp-tpl", name: "Where was I?" });
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/spaces");
    expect(fetchMock.mock.calls[0][1]?.method).toBe("POST");
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({
      name: "Where was I?",
      source: "new_dialog_builtin_template",
      builtin_template: "where-was-i",
    });

    const legacy = await createSpace("Board", "Track incidents");
    expect(legacy).toMatchObject({ id: "sp-draft", name: "Board" });
    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).toEqual({
      name: "Board",
      description: "Track incidents",
    });
  });
});

describe("space templates", () => {
  it("makes a space from a template with the name and sample-data choice it is given", async () => {
    fetchMock.mockResolvedValueOnce(json(WIRE_SPACE, 201));

    await createSpaceFromTemplate("tpl-1", { name: "My board", sampleData: false });

    expect(fetchMock.mock.calls[0][0]).toBe("/v1/spaces/templates/tpl-1/use");
    expect(fetchMock.mock.calls[0][1]?.method).toBe("POST");
    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({
      name: "My board",
      sample_data: false,
    });
  });

  it("leaves the name and sample-data choice out when none is given", async () => {
    fetchMock.mockResolvedValueOnce(json(WIRE_SPACE, 201));

    await createSpaceFromTemplate("tpl-1");

    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toEqual({});
  });

  it("keeps how each template is shared, and drops a share with no template ID", async () => {
    fetchMock.mockResolvedValueOnce(
      json({
        items: [
          { template_id: "mine", name: "Mine", owner_email: "me@example.com", shared_via: "owner" },
          {
            template_id: "theirs",
            name: "Theirs",
            owner_email: "amy@example.com",
            shared_via: "user",
          },
          { name: "No ID", owner_email: "amy@example.com", shared_via: "owner" },
        ],
        next_cursor: null,
      }),
    );

    const shares = await listSpaceTemplateShares();

    expect(shares).toEqual([
      { id: "mine", name: "Mine", owner_email: "me@example.com", shared_via: "owner" },
      { id: "theirs", name: "Theirs", owner_email: "amy@example.com", shared_via: "user" },
    ]);
  });

  it("lists a share from an older server without how it is shared", async () => {
    fetchMock.mockResolvedValueOnce(
      json({
        items: [{ template_id: "t", name: "T", owner_email: "amy@example.com" }],
        next_cursor: null,
      }),
    );

    expect(await listSpaceTemplateShares()).toEqual([
      { id: "t", name: "T", owner_email: "amy@example.com" },
    ]);
  });
});

describe("a template draft", () => {
  it("reads the pending revision the server names, and none from an older server", async () => {
    fetchMock.mockResolvedValueOnce(json({ ...WIRE_SPACE, pending_revision_id: "rev-2" }));
    expect((await getSpace("app-1")).pending_revision_id).toBe("rev-2");

    fetchMock.mockResolvedValueOnce(json({ ...WIRE_SPACE, pending_revision_id: null }));
    expect((await getSpace("app-1")).pending_revision_id).toBeNull();

    fetchMock.mockResolvedValueOnce(json(WIRE_SPACE));
    expect((await getSpace("app-1")).pending_revision_id).toBeUndefined();
  });

  it("reads a template's page and sample records for its preview", async () => {
    fetchMock.mockResolvedValueOnce(
      json({
        template_id: "tpl-1",
        name: "Onboarding course",
        owner_email: "alice@example.com",
        revision: {
          id: "rev-1",
          capabilities: ["data.read"],
          collections: { lessons: {} },
          default_records: { lessons: 1 },
          html: "<p>Lessons</p>",
          sdk_version: 1,
          collection_defaults: {
            lessons: [{ id: "lesson-1", value: { title: "Sample lesson" } }, { value: {} }],
          },
        },
      }),
    );

    const template = await getSpaceTemplate("tpl-1");

    expect(template.html).toBe("<p>Lessons</p>");
    expect(template.sdk_version).toBe(1);
    expect(template.collection_defaults).toEqual({
      lessons: [{ id: "lesson-1", value: { title: "Sample lesson" } }],
    });
  });

  it("reads no page from an older server's template", async () => {
    fetchMock.mockResolvedValueOnce(
      json({
        template_id: "tpl-1",
        name: "Onboarding course",
        owner_email: "alice@example.com",
        revision: { id: "rev-1", capabilities: [], collections: {}, default_records: {} },
      }),
    );

    const template = await getSpaceTemplate("tpl-1");

    expect(template.html).toBeNull();
    expect(template.collection_defaults).toEqual({});
  });

  it("reads a pending revision's page and sample records to preview it", async () => {
    fetchMock.mockResolvedValueOnce(
      json({
        revision_id: "rev-2",
        html: "<p>Draft</p>",
        sdk_version: 1,
        capabilities: ["data.read"],
        collection_defaults: { lessons: [{ id: "lesson-1", value: { title: "Made up" } }] },
      }),
    );

    const revision = await getSpaceRevision("app-1", "rev-2");

    expect(fetchMock.mock.calls[0][0]).toBe("/v1/spaces/app-1/revisions/rev-2");
    expect(revision).toEqual({
      revision_id: "rev-2",
      html: "<p>Draft</p>",
      sdk_version: 1,
      capabilities: ["data.read"],
      collection_defaults: { lessons: [{ id: "lesson-1", value: { title: "Made up" } }] },
    });
  });
});

describe("owner routing", () => {
  const KEY = "0123456789abcdef0123456789abcdef";
  const OWNER = "fedcba9876543210fedcba9876543210";
  const RPC: SpaceRpcRequest = {
    protocol: 1,
    request_id: "r1",
    revision_id: "rev-1",
    method: "data.v1.list",
    params: { collection: "cards" },
  };
  const sentKey = (call: number): string | null =>
    new Headers(fetchMock.mock.calls[call]?.[1]?.headers).get(SLICE_KEY_HEADER);

  it("captures the key a space response names and sends it on later requests for that space", async () => {
    fetchMock.mockResolvedValueOnce(json({ ...WIRE_SPACE, id: "owned-1", routing_key: KEY }));
    await getSpace("owned-1");
    expect(spaceRoutingKey("owned-1")).toBe(KEY);

    fetchMock.mockResolvedValueOnce(json({ result: { items: [], next_cursor: null } }));
    await callSpaceRpc("owned-1", RPC);
    expect(sentKey(1)).toBe(KEY);
  });

  it("sends no key for a space whose responses named none", async () => {
    fetchMock.mockResolvedValueOnce(json({ result: { items: [], next_cursor: null } }));
    await callSpaceRpc("unkeyed-1", RPC);
    expect(sentKey(0)).toBeNull();
    expect(spaceRoutingKey("unkeyed-1")).toBeUndefined();
  });

  it("retries once with the key a wrong_replica refusal names, and keeps it", async () => {
    fetchMock.mockResolvedValueOnce(json({ ...WIRE_SPACE, id: "moved-1", routing_key: KEY }));
    await getSpace("moved-1");
    fetchMock.mockResolvedValueOnce(
      json(
        {
          error: {
            code: "wrong_replica",
            message: "Not this replica.",
            details: { routing_key: OWNER },
          },
        },
        400,
      ),
    );
    fetchMock.mockResolvedValueOnce(json({ result: { items: [], next_cursor: null } }));

    await expect(callSpaceRpc("moved-1", RPC)).resolves.toEqual({ items: [], next_cursor: null });
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(sentKey(2)).toBe(OWNER);
    expect(spaceRoutingKey("moved-1")).toBe(OWNER);
  });

  it("gives up after one wrong_replica retry rather than looping", async () => {
    // Each refusal names a different key, so only the single-retry limit can stop the loop.
    const OTHER = "11111111111111111111111111111111";
    const refusal = (key: string) =>
      json(
        {
          error: {
            code: "wrong_replica",
            message: "Not this replica.",
            details: { routing_key: key },
          },
        },
        400,
      );
    fetchMock.mockImplementationOnce(async () => refusal(OWNER));
    fetchMock.mockImplementationOnce(async () => refusal(OTHER));
    await expect(callSpaceRpc("loop-1", RPC)).rejects.toMatchObject({ code: "wrong_replica" });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(spaceRoutingKey("loop-1")).toBe(OWNER);
  });

  it("does not retry a refusal that names no key", async () => {
    fetchMock.mockResolvedValueOnce(
      json({ error: { code: "wrong_replica", message: "Not this replica." } }, 400),
    );
    await expect(callSpaceRpc("plain-1", RPC)).rejects.toMatchObject({ code: "wrong_replica" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
