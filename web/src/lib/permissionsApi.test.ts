// Unit tests for `permissionsApi.ts` — happy-path requests with mocked
// `fetch`, plus error-path coverage that pins the server's structured
// error shape (`{error: {code, message}}`) into the thrown Error.
//
// Mirrors the pattern used by `sessionsApi.test.ts` (one fetchMock per
// test, vi.stubGlobal/unstubAllGlobals around it).

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import type { Session } from "@/lib/types";
import { FALLBACK_SERVER_INFO, SHARING_OFF_REASON } from "./capabilities";
import * as identity from "./identity";
import {
  LEGACY_AUTOMATION_RECREATE_REASON,
  LEGACY_AUTOMATION_SHARE_REASON,
  LEVEL_COMMENT,
  LEVEL_EDIT,
  LEVEL_MANAGE,
  LEVEL_OWNER,
  LEVEL_READ,
  automationShareDisabledReason,
  canBrowseWorkspaceFiles,
  canCommentLevel,
  canReadLevel,
  canShareAutomation,
  derivePermissionLevel,
  grantCovers,
  grantPermission,
  grantSharePermission,
  isEditorLevel,
  isOwnerLevel,
  isPermissionLevelPending,
  listAutomationPermissions,
  listSpacePermissions,
  listPermissions,
  listWorkflowPermissions,
  revokePermission,
  revokeSharePermission,
  sharedAutomationsListed,
  spaceSharingAvailable,
  workflowSharingAvailable,
  workspaceSharingBlocked,
} from "./permissionsApi";

function mockResponse(body: unknown, init?: { ok?: boolean; status?: number }): Response {
  return {
    ok: init?.ok ?? true,
    status: init?.status ?? 200,
    statusText: "OK",
    json: async () => body,
  } as unknown as Response;
}

const fetchMock = vi.fn();

describe("workspaceSharingBlocked", () => {
  it.each([
    "/",
    "/root",
    "/root/",
    "/home/alice",
    "/Users/bob",
    "/var/home/carol",
    "/home/alice/",
    "/home//alice/./",
    "/home/alice/project/..",
    "/tmp/../root",
    "///home/alice",
    "/../../",
  ])("matches the server's blocked workspace predicate for %s", (workspace) => {
    expect(workspaceSharingBlocked(workspace)).toBe(true);
  });

  it.each([
    undefined,
    null,
    "",
    "/home/alice/project",
    "/Users/bob/code",
    "/var/home/carol/repo",
    "/root/project",
    "/home",
    "/var/home",
    "/workspaces/omnigent",
    "/srv/work",
    "/tmp/session",
    "relative/path",
    "~",
    "//home/alice",
  ])("matches the server's shareable workspace predicate for %s", (workspace) => {
    expect(workspaceSharingBlocked(workspace)).toBe(false);
  });
});

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("listPermissions", () => {
  it("GETs /v1/sessions/{id}/permissions and returns the grants", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        permissions: [
          { user_id: "alice", conversation_id: "conv_abc", level: 3 },
          { user_id: "bob", conversation_id: "conv_abc", level: 1 },
        ],
        next_cursor: null,
      }),
    );

    const result = await listPermissions("conv_abc");

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit | undefined];
    expect(url).toBe("/v1/sessions/conv_abc/permissions");
    // GET — no method or undefined method are both valid.
    expect(init?.method ?? "GET").toBe("GET");
    expect(result.permissions).toHaveLength(2);
    expect(result.managedByAutomation).toBeNull();
    expect(result.permissions[0]).toEqual({
      user_id: "alice",
      conversation_id: "conv_abc",
      level: 3,
    });
  });

  it("url-encodes the session id", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ permissions: [], next_cursor: null }));
    await listPermissions("conv with space");
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/sessions/conv%20with%20space/permissions");
  });

  it("throws on non-2xx", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({}, { ok: false, status: 404 }));
    await expect(listPermissions("missing")).rejects.toThrow(/404/);
  });
});

describe("grantPermission", () => {
  it("requests minimum access and returns the stronger stored grant", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({ user_id: "bob", conversation_id: "conv_abc", level: 2 }),
    );

    const result = await grantPermission("conv_abc", "bob", 1, true);

    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect(JSON.parse(init.body as string)).toEqual({
      user_id: "bob",
      level: 1,
      ensure_minimum: true,
    });
    expect(result.level).toBe(2);
  });

  it("asks for at least a level on a space and returns the higher grant kept", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({ user_id: "bob", space_id: "g1", level: 3, display_name: "Bob" }),
    );

    const result = await grantSharePermission({ kind: "space", id: "g1" }, "bob", 1, true);

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toContain("/v1/spaces/g1/permissions");
    expect(init.method).toBe("PUT");
    expect(JSON.parse(init.body as string)).toEqual({
      user_id: "bob",
      level: 1,
      ensure_minimum: true,
    });
    expect(result.level).toBe(3);
  });

  it("follows every page of a space's grants", async () => {
    const grant = (userId: string) => ({
      user_id: userId,
      space_id: "app-1",
      level: 2,
      display_name: userId,
    });
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({ permissions: [grant("a@example.com")], next_cursor: "c1" }),
      )
      .mockResolvedValueOnce(
        mockResponse({ permissions: [grant("b@example.com")], next_cursor: null }),
      );

    const grants = await listSpacePermissions("app-1");

    const urls = fetchMock.mock.calls.map((call) => String(call[0]));
    expect(urls[0]).toMatch(/\/v1\/spaces\/app-1\/permissions$/);
    expect(urls[1]).toMatch(/\/v1\/spaces\/app-1\/permissions\?after=c1$/);
    expect(grants.permissions.map((item) => item.user_id)).toEqual([
      "a@example.com",
      "b@example.com",
    ]);
  });

  it("grants and revokes access to a space", async () => {
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({ user_id: "team", space_id: "app-1", level: 1, display_name: "Team" }),
      )
      .mockResolvedValueOnce(mockResponse(null, { status: 204 }));

    const granted = await grantSharePermission({ kind: "space", id: "app-1" }, "team", 1);
    await revokeSharePermission({ kind: "space", id: "app-1" }, "a b");

    expect(granted.level).toBe(1);
    const [, put] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(put.method).toBe("PUT");
    expect(JSON.parse(put.body as string)).toEqual({ user_id: "team", level: 1 });
    const [deleteUrl, del] = fetchMock.mock.calls[1] as [string, RequestInit];
    expect(String(deleteUrl)).toMatch(/\/v1\/spaces\/app-1\/permissions\/a%20b$/);
    expect(del.method).toBe("DELETE");
  });

  it("PUTs /v1/sessions/{id}/permissions with user_id and level", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({ user_id: "bob", conversation_id: "conv_abc", level: 2 }),
    );

    const result = await grantPermission("conv_abc", "bob", 2);

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_abc/permissions");
    expect(init.method).toBe("PUT");
    expect(new Headers(init.headers).get("Content-Type")).toBe("application/json");
    expect(JSON.parse(init.body as string)).toEqual({ user_id: "bob", level: 2 });
    expect(result).toEqual({
      user_id: "bob",
      conversation_id: "conv_abc",
      level: 2,
    });
  });

  it.each([
    [1, "read"],
    [2, "edit"],
    [3, "manage"],
  ])("forwards level %i (%s) verbatim", async (level) => {
    fetchMock.mockResolvedValueOnce(mockResponse({ user_id: "u", conversation_id: "c", level }));
    await grantPermission("c", "u", level);
    const init = fetchMock.mock.calls[0][1] as RequestInit;
    expect(JSON.parse(init.body as string).level).toBe(level);
  });

  it("uses the structured error message when present", async () => {
    // The server returns OmnigentError as
    // `{error: {code: "forbidden", message: "..."}}` — surface
    // `message` in the thrown Error so callers display it directly.
    fetchMock.mockResolvedValueOnce(
      mockResponse(
        { error: { code: "forbidden", message: "'rice' needs manage permission" } },
        { ok: false, status: 403 },
      ),
    );
    await expect(grantPermission("conv_abc", "u", 2)).rejects.toThrow(
      "'rice' needs manage permission",
    );
  });

  it("falls back to status text on malformed error body", async () => {
    fetchMock.mockResolvedValueOnce({
      ok: false,
      status: 500,
      statusText: "Internal Server Error",
      json: async () => {
        throw new Error("not json");
      },
    } as unknown as Response);
    await expect(grantPermission("conv_abc", "u", 2)).rejects.toThrow(/500/);
  });

  it("url-encodes the session id", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse({ user_id: "u", conversation_id: "x", level: 1 }));
    await grantPermission("conv with space", "u", 1);
    expect(fetchMock.mock.calls[0][0]).toBe("/v1/sessions/conv%20with%20space/permissions");
  });
});

describe("revokePermission", () => {
  it("DELETEs /v1/sessions/{id}/permissions/{user_id}", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse(null, { status: 204 }));

    await revokePermission("conv_abc", "alice");

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_abc/permissions/alice");
    expect(init.method).toBe("DELETE");
  });

  it("treats 204 as success even though the body is empty", async () => {
    // The server returns 204 No Content on revoke — there's nothing
    // to parse. The helper must not throw.
    fetchMock.mockResolvedValueOnce({
      ok: true,
      status: 204,
      statusText: "No Content",
      json: async () => null,
    } as unknown as Response);
    await expect(revokePermission("c", "u")).resolves.toBeUndefined();
  });

  it("url-encodes both the session id and the user id", async () => {
    // user_ids are emails post-Databricks-Apps integration, which contain
    // `@` — must be percent-encoded so the path doesn't break.
    fetchMock.mockResolvedValueOnce(mockResponse(null, { status: 204 }));
    await revokePermission("conv_abc", "alice@example.com");
    expect(fetchMock.mock.calls[0][0]).toBe(
      "/v1/sessions/conv_abc/permissions/alice%40example.com",
    );
  });

  it("uses the structured error message on 403", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse(
        { error: { code: "forbidden", message: "Cannot modify your own permissions" } },
        { ok: false, status: 403 },
      ),
    );
    await expect(revokePermission("conv_abc", "self")).rejects.toThrow(
      "Cannot modify your own permissions",
    );
  });
});

describe("revokePermission used to leave (self-revoke)", () => {
  it("targets the caller's own id — no special path segment", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse(null, { status: 204 }));

    // Leaving is the same endpoint with yourself as the target; the server
    // allows a self-revoke at read level.
    await revokePermission("conv_abc", "alice@example.com");

    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/sessions/conv_abc/permissions/alice%40example.com");
    expect(init.method).toBe("DELETE");
  });

  it("surfaces the owner-refusal message on 403", async () => {
    // An owner can't leave (it would orphan the session); the sidebar shows
    // this message in its failure toast.
    fetchMock.mockResolvedValueOnce(
      mockResponse(
        {
          error: {
            code: "forbidden",
            message: "Cannot leave a session you own. Delete or archive it instead.",
          },
        },
        { ok: false, status: 403 },
      ),
    );
    await expect(revokePermission("conv_abc", "owner@example.com")).rejects.toThrow(
      "Cannot leave a session you own",
    );
  });
});

describe("automation permissions", () => {
  const automation = { kind: "automation", id: "st_1" } as const;

  it("lists every page of an automation's grants with their display names", async () => {
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({
          permissions: [
            {
              user_id: "alice@example.com",
              scheduled_task_id: "st 1",
              level: 1,
              display_name: "Alice",
            },
          ],
          next_cursor: "alice@example.com",
        }),
      )
      .mockResolvedValueOnce(
        mockResponse({
          permissions: [
            { user_id: "team-b", scheduled_task_id: "st 1", level: 1, display_name: "team-b" },
          ],
          next_cursor: null,
        }),
      );

    const grants = await listAutomationPermissions("st 1");

    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
      "/v1/scheduled-tasks/st%201/permissions",
      "/v1/scheduled-tasks/st%201/permissions?after=alice%40example.com",
    ]);
    expect(grants.managedByAutomation).toBeNull();
    expect(grants.permissions.map((grant) => [grant.user_id, grant.display_name])).toEqual([
      ["alice@example.com", "Alice"],
      ["team-b", "team-b"],
    ]);
  });

  it("shares at read access and surfaces the server's refusal", async () => {
    fetchMock.mockResolvedValueOnce(
      mockResponse({
        user_id: "bob@example.com",
        scheduled_task_id: "st_1",
        level: 1,
        display_name: "Bob",
      }),
    );
    await grantSharePermission(automation, "bob@example.com", 1);
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/scheduled-tasks/st_1/permissions");
    expect(init.method).toBe("PUT");
    expect(JSON.parse(init.body as string)).toEqual({ user_id: "bob@example.com", level: 1 });

    fetchMock.mockResolvedValueOnce(
      mockResponse(
        { error: { code: "invalid_input", message: "Automations cannot be shared publicly" } },
        { ok: false, status: 400 },
      ),
    );
    await expect(grantSharePermission(automation, "__public__", 1)).rejects.toThrow(
      "Automations cannot be shared publicly",
    );
  });

  it("DELETEs one grantee and surfaces a failed revoke", async () => {
    fetchMock.mockResolvedValueOnce(mockResponse(null, { status: 204 }));
    await revokeSharePermission(automation, "bob@example.com");
    const [url, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(url).toBe("/v1/scheduled-tasks/st_1/permissions/bob%40example.com");
    expect(init.method).toBe("DELETE");

    fetchMock.mockResolvedValueOnce(
      mockResponse(
        { error: { code: "internal_error", message: "Could not update the session" } },
        { ok: false, status: 500 },
      ),
    );
    await expect(revokeSharePermission(automation, "bob@example.com")).rejects.toThrow(
      "Could not update the session",
    );
  });

  it.each([
    [
      { id: "st_1", name: "Nightly triage" },
      { id: "st_1", name: "Nightly triage" },
    ],
    [null, null],
    [undefined, null],
  ])(
    "reads a session's managing automation %j as %j from its first page",
    async (marker, expected) => {
      fetchMock
        .mockResolvedValueOnce(
          mockResponse({
            permissions: [{ user_id: "alice", conversation_id: "conv_abc", level: 1 }],
            next_cursor: "alice",
            ...(marker === undefined ? {} : { managed_by_automation: marker }),
          }),
        )
        .mockResolvedValueOnce(
          mockResponse({ permissions: [], next_cursor: null, managed_by_automation: null }),
        );
      const grants = await listPermissions("conv_abc");
      expect(grants.managedByAutomation).toEqual(expected);
      expect(grants.permissions.map((grant) => grant.user_id)).toEqual(["alice"]);
      expect(fetchMock.mock.calls.map(([url]) => url)).toEqual([
        "/v1/sessions/conv_abc/permissions",
        "/v1/sessions/conv_abc/permissions?after=alice",
      ]);
    },
  );
});

describe("workflow permissions", () => {
  const workflow = { kind: "workflow", id: "a".repeat(32) } as const;
  const path = `/v1/workflows/${"a".repeat(32)}/permissions`;

  it("lists every page of a workflow's grants, then shares and unshares one", async () => {
    fetchMock
      .mockResolvedValueOnce(
        mockResponse({
          permissions: [
            {
              user_id: "alice@example.com",
              workflow_id: workflow.id,
              level: 1,
              display_name: "Alice",
            },
          ],
          next_cursor: "alice@example.com",
        }),
      )
      .mockResolvedValueOnce(mockResponse({ permissions: [], next_cursor: null }))
      .mockResolvedValueOnce(
        mockResponse({ user_id: "bob@example.com", workflow_id: workflow.id, level: 1 }),
      )
      .mockResolvedValueOnce(mockResponse(null, { status: 204 }));

    const grants = await listWorkflowPermissions(workflow.id);
    expect(grants.permissions.map((grant) => grant.display_name)).toEqual(["Alice"]);
    await grantSharePermission(workflow, "bob@example.com", 1);
    await revokeSharePermission(workflow, "bob@example.com");

    expect(fetchMock.mock.calls.map(([url, init]) => [url, init?.method ?? "GET"])).toEqual([
      [path, "GET"],
      [`${path}?after=alice%40example.com`, "GET"],
      [path, "PUT"],
      [`${path}/bob%40example.com`, "DELETE"],
    ]);
    expect(JSON.parse(fetchMock.mock.calls[2]![1].body as string)).toEqual({
      user_id: "bob@example.com",
      level: 1,
    });
  });

  it("surfaces the server's refusal of a workflow saved before sharing", async () => {
    const message =
      "This workflow was saved before sharing was available. Clone it, then share the copy.";
    fetchMock.mockResolvedValueOnce(
      mockResponse({ error: { code: "forbidden", message } }, { ok: false, status: 403 }),
    );
    await expect(grantSharePermission(workflow, "bob@example.com", 1)).rejects.toThrow(message);
  });
});

describe("workflowSharingAvailable", () => {
  const sharing = { ...FALLBACK_SERVER_INFO, workflow_sharing: true };
  it.each([
    ["a multi-user server that shares workflows", sharing, true],
    ["a single-user server", { ...sharing, single_user: true }, false],
    ["a server without workflow sharing", FALLBACK_SERVER_INFO, false],
    ["a server still loading", "loading" as const, false],
  ])("answers for %s", (_label, info, expected) => {
    expect(workflowSharingAvailable(info)).toBe(expected);
  });
});

describe("spaceSharingAvailable", () => {
  const sharing = { ...FALLBACK_SERVER_INFO, features: { spaces: true }, space_sharing: true };
  it.each([
    ["a multi-user server that keeps space grants", sharing, true],
    ["a server that says it keeps no space grants", { ...sharing, space_sharing: false }, false],
    ["a server that doesn't say", { ...sharing, space_sharing: undefined }, false],
    ["a single-user server", { ...sharing, single_user: true }, false],
    ["a server without spaces", { ...sharing, features: {} }, false],
    ["a server still loading", "loading" as const, false],
  ])("answers for %s", (_label, info, expected) => {
    expect(spaceSharingAvailable(info)).toBe(expected);
  });
});

describe("canShareAutomation", () => {
  const sharing = { ...FALLBACK_SERVER_INFO, scheduled_task_sharing: true };
  const owner = "alice@example.com";
  it.each([
    ["the owner", sharing, owner, true],
    ["another user", sharing, "bob@example.com", false],
    ["an unresolved viewer", sharing, null, false],
    ["a single-user server", { ...sharing, single_user: true }, owner, false],
    ["a server without automation sharing", FALLBACK_SERVER_INFO, owner, false],
    ["a server still loading", "loading" as const, owner, false],
  ])("answers for %s", (_label, info, viewerId, expected) => {
    expect(canShareAutomation(info, viewerId, owner)).toBe(expected);
  });
});

describe("automationShareDisabledReason", () => {
  const off = { ...FALLBACK_SERVER_INFO, sharing_mode: "off" as const };
  const cloning = { ...FALLBACK_SERVER_INFO, scheduled_task_clone: true };
  it.each([
    ["a shareable automation", FALLBACK_SERVER_INFO, true, undefined],
    ["an older server's automation", FALLBACK_SERVER_INFO, undefined, undefined],
    ["a legacy automation", cloning, false, LEGACY_AUTOMATION_SHARE_REASON],
    [
      "a legacy automation on a server that can't clone",
      FALLBACK_SERVER_INFO,
      false,
      LEGACY_AUTOMATION_RECREATE_REASON,
    ],
    ["sharing off", off, true, SHARING_OFF_REASON],
    ["sharing off and a legacy automation", off, false, SHARING_OFF_REASON],
  ])("explains %s", (_label, info, shareable, expected) => {
    expect(automationShareDisabledReason(info, { shareable })).toBe(expected);
  });
});

describe("sharedAutomationsListed", () => {
  const listed = {
    ...FALLBACK_SERVER_INFO,
    scheduled_task_sharing: true,
    scheduled_task_shared_with_me: true,
  };
  it.each([
    ["a multi-user server that lists them", listed, true],
    ["a single-user server", { ...listed, single_user: true }, false],
    [
      "an older server that shares automations but cannot list them",
      { ...FALLBACK_SERVER_INFO, scheduled_task_sharing: true },
      false,
    ],
    ["a server without automation sharing", FALLBACK_SERVER_INFO, false],
    ["a server still loading", "loading" as const, false],
  ])("answers for %s", (_label, info, expected) => {
    expect(sharedAutomationsListed(info)).toBe(expected);
  });
});

describe("derivePermissionLevel — resolution order", () => {
  function makeSession(permissionLevel: number | null): Session {
    return {
      id: "conv_test",
      agentId: "ag_test",
      agentName: null,
      runnerId: null,
      status: "idle",
      createdAt: 0,
      title: null,
      labels: {},
      items: [],
      pendingElicitations: [],
      permissionLevel,
      parentSessionId: null,
      subAgentName: null,
      kind: "default",
    };
  }

  function makeConv(permissionLevel: number | null): Conversation {
    return {
      id: "conv_test",
      object: "conversation",
      title: null,
      created_at: 0,
      updated_at: 0,
      labels: {},
      permission_level: permissionLevel,
    };
  }

  it("prefers session.permissionLevel over the sidebar row", () => {
    // Authoritative source. Sub-agent (child) sessions only get their
    // level here — the sidebar list filters them out — so this branch
    // is what unblocks interaction with children.
    const session = makeSession(4);
    const sidebar = makeConv(1);
    expect(derivePermissionLevel(session, false, sidebar, "conv_test", true)).toBe(4);
  });

  it("returns null when the session snapshot says null (permissive UI default)", () => {
    // Children currently come back with permission_level=null from the
    // backend because the level helper doesn't delegate to parent. The
    // UI treats null as permissive, so we surface it verbatim.
    const session = makeSession(null);
    expect(derivePermissionLevel(session, false, null, "conv_child", true)).toBeNull();
  });

  it("falls back to the sidebar row when the session snapshot is not yet available", () => {
    // Steady-state path for top-level conversations: the sidebar list
    // has been resolved long before the user picked the chat, so its
    // level renders synchronously while the single-fetch is in flight.
    const sidebar = makeConv(2);
    expect(derivePermissionLevel(null, true, sidebar, "conv_test", true)).toBe(2);
  });

  it("ignores a sidebar row whose level is null and defers to the snapshot fallback", () => {
    // A deployment whose session list is owner-only (the caller's effective
    // level omitted, e.g. the Databricks-managed server) returns rows with
    // permission_level=null. That absence is NOT the permissive null sentinel:
    // we must not conclude from it, so while the single-fetch loads we return
    // null (loading, permissive) rather than reading the row's null as a
    // resolved level — the authoritative snapshot then wins once it lands.
    const sidebar = makeConv(null);
    expect(derivePermissionLevel(null, true, sidebar, "conv_test", true)).toBeNull();
    // And once the snapshot resolves, it — not the null row — decides.
    expect(derivePermissionLevel(makeSession(1), false, sidebar, "conv_test", true)).toBe(1);
  });

  it("returns null while the single-fetch is still loading and the sidebar has no row", () => {
    // Child session case before the single-fetch resolves: don't flash
    // read-only just because the sidebar doesn't know about this conv.
    expect(derivePermissionLevel(null, true, null, "conv_child", true)).toBeNull();
  });

  it("falls back to read-only (1) when nothing knows about the conversation", () => {
    // The conversations list resolved (so we have a snapshot of the
    // user's accessible sessions), but neither the sidebar nor the
    // single-fetch returned a row — likely a deleted or unauthorized
    // conversation. Read-only is the safe default the UI gates on.
    expect(derivePermissionLevel(null, false, null, "conv_unknown", true)).toBe(1);
  });

  it("returns null when there is no conversation id at all", () => {
    // ``/`` (home) — nothing to gate on.
    expect(derivePermissionLevel(null, false, null, undefined, true)).toBeNull();
  });

  it("returns null while the conversations list is still loading", () => {
    // Cold boot. We can't conclude "unknown conversation → read-only"
    // until the sidebar has settled; that would briefly disable the
    // composer on every load.
    expect(derivePermissionLevel(null, false, null, "conv_test", false)).toBeNull();
  });
});

describe("isPermissionLevelPending", () => {
  const session = { permissionLevel: null } as Session;
  const row = (permission_level: number | null) => ({ permission_level }) as Conversation;

  it.each([
    [
      "pending while the snapshot loads and the row has no level",
      null,
      true,
      null,
      "conv_test",
      true,
      true,
    ],
    [
      "pending when the snapshot failed before the list loaded",
      null,
      false,
      null,
      "conv_test",
      false,
      true,
    ],
    [
      "known once the snapshot says null (owner by default)",
      session,
      false,
      null,
      "conv_test",
      true,
      false,
    ],
    ["known when the row carries a level", null, true, row(2), "conv_test", true, false],
    [
      "known when the list loaded without the session (read-only)",
      null,
      false,
      null,
      "conv_test",
      true,
      false,
    ],
    ["not pending without a conversation", null, false, null, undefined, false, false],
    [
      "pending on a new chat's temp id before its session exists",
      null,
      false,
      null,
      "temp:abc",
      true,
      true,
    ],
  ] as const)("%s", (_label, snap, loading, conv, id, listLoaded, pending) => {
    expect(isPermissionLevelPending(snap, loading, conv, id, listLoaded)).toBe(pending);
  });
});

describe("isOwnerLevel — owner boundary", () => {
  it("treats only the owner level as owner", () => {
    expect(isOwnerLevel(LEVEL_OWNER)).toBe(true);
  });

  it("treats read / comment / edit / manage as non-owner", () => {
    // These are the collaborator levels that must NOT be allowed to
    // type into the shared terminal — they attach read-only instead.
    // COMMENT is numerically above OWNER, so a `>=` check would leak here.
    expect(isOwnerLevel(LEVEL_READ)).toBe(false);
    expect(isOwnerLevel(LEVEL_COMMENT)).toBe(false);
    expect(isOwnerLevel(LEVEL_EDIT)).toBe(false);
    expect(isOwnerLevel(LEVEL_MANAGE)).toBe(false);
  });

  it("fails closed on an unknown level", () => {
    expect(isOwnerLevel(99)).toBe(false);
  });

  it("treats null (single-user / unresolved) permissively as owner", () => {
    // Matches derivePermissionLevel/useCanEdit: a null level means
    // permissions are off or still loading, so don't lock the owner out.
    expect(isOwnerLevel(null)).toBe(true);
  });
});

describe("level membership helpers", () => {
  // COMMENT ranks between READ and EDIT but is numerically 5, so each helper
  // is a fixed set — pinned here per level so a regression to `>=` fails.
  it.each([
    // level, isEditorLevel, canCommentLevel, canReadLevel
    [LEVEL_READ, false, false, true],
    [LEVEL_COMMENT, false, true, true],
    [LEVEL_EDIT, true, true, true],
    [LEVEL_MANAGE, true, true, true],
    [LEVEL_OWNER, true, true, true],
    [0, false, false, false],
    [99, false, false, false],
  ] as const)(
    "level %d → editor %s, commenter %s, reader %s",
    (level, editor, commenter, reader) => {
      expect(isEditorLevel(level)).toBe(editor);
      expect(canCommentLevel(level)).toBe(commenter);
      expect(canReadLevel(level)).toBe(reader);
    },
  );

  it("treats null (single-user / unresolved) permissively", () => {
    expect(isEditorLevel(null)).toBe(true);
    expect(canCommentLevel(null)).toBe(true);
    expect(canReadLevel(null)).toBe(true);
  });
});

describe("grantCovers — rank order", () => {
  it("ranks Comment above Read and below Edit, despite its numeric value", () => {
    expect(grantCovers(LEVEL_COMMENT, LEVEL_READ)).toBe(true);
    expect(grantCovers(LEVEL_READ, LEVEL_COMMENT)).toBe(false);
    expect(grantCovers(LEVEL_COMMENT, LEVEL_EDIT)).toBe(false);
    expect(grantCovers(LEVEL_EDIT, LEVEL_COMMENT)).toBe(true);
  });

  it("lets a higher grant cover a lower one, and a grant cover itself", () => {
    expect(grantCovers(LEVEL_OWNER, LEVEL_MANAGE)).toBe(true);
    expect(grantCovers(LEVEL_COMMENT, LEVEL_COMMENT)).toBe(true);
  });
});

describe("authenticatedFetch integration", () => {
  it("all API functions route through authenticatedFetch, not raw fetch", async () => {
    const spy = vi
      .spyOn(identity, "authenticatedFetch")
      .mockResolvedValue(mockResponse({ permissions: [], next_cursor: null }));

    await listPermissions("conv_abc");
    expect(spy).toHaveBeenCalledTimes(1);

    spy.mockResolvedValue(mockResponse({ user_id: "u", conversation_id: "c", level: 1 }));
    await grantPermission("c", "u", 1);
    expect(spy).toHaveBeenCalledTimes(2);

    spy.mockResolvedValue(mockResponse(null, { status: 204 }));
    await revokePermission("c", "u");
    expect(spy).toHaveBeenCalledTimes(3);

    spy.mockRestore();
  });
});

describe("canBrowseWorkspaceFiles", () => {
  const session = (permissionLevel: number | null, shareWorkspaceFiles?: boolean) => ({
    permissionLevel,
    shareWorkspaceFiles,
  });

  it("lets editors read the workspace's files, with or without sharing", () => {
    expect(canBrowseWorkspaceFiles(session(LEVEL_EDIT, false))).toBe(true);
    expect(canBrowseWorkspaceFiles(session(LEVEL_OWNER))).toBe(true);
  });

  it("lets commenters read them whatever the owner shares", () => {
    expect(canBrowseWorkspaceFiles(session(LEVEL_COMMENT, false))).toBe(true);
  });

  it("lets a viewer read them only when the owner shared files", () => {
    expect(canBrowseWorkspaceFiles(session(LEVEL_READ, true))).toBe(true);
    expect(canBrowseWorkspaceFiles(session(LEVEL_READ, false))).toBe(false);
    expect(canBrowseWorkspaceFiles(session(LEVEL_READ))).toBe(false);
  });

  it("reads nothing until the session is known, then follows its level", () => {
    expect(canBrowseWorkspaceFiles(null)).toBe(false);
    expect(canBrowseWorkspaceFiles(undefined)).toBe(false);
    // A loaded session without a level has permissions off, as in single-user mode.
    expect(canBrowseWorkspaceFiles(session(null, false))).toBe(true);
  });
});
