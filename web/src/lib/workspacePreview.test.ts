import { afterEach, describe, expect, it, vi } from "vitest";

const authenticatedFetch = vi.hoisted(() => vi.fn());
vi.mock("@/lib/identity", () => ({ authenticatedFetch }));

import type { WorkspacePreviewRead, WorkspacePreviewReadResult } from "./nativeBridge";
import { initWorkspacePreviewReads, workspacePreviewUrl } from "./workspacePreview";

function installShell(bridge: Record<string, unknown> | undefined) {
  const target = window as unknown as Record<string, unknown>;
  if (bridge) target.omnigentDesktop = { kind: "electron", ...bridge };
  else delete target.omnigentDesktop;
}

afterEach(() => {
  installShell(undefined);
  authenticatedFetch.mockReset();
});

describe("workspace previews", () => {
  it("answers the shell's reads with the file's bytes or an error status", async () => {
    let read: (request: WorkspacePreviewRead) => void = () => {};
    const reply = vi.fn(async (_result: WorkspacePreviewReadResult) => {});
    installShell({
      onWorkspacePreviewRead: (callback: typeof read) => {
        read = callback;
        return () => {};
      },
      workspacePreviewReadResult: reply,
    });
    initWorkspacePreviewReads();
    authenticatedFetch
      .mockResolvedValueOnce(new Response("h1{}", { status: 200 }))
      .mockResolvedValueOnce(new Response("", { status: 404 }))
      .mockResolvedValueOnce(new Response("", { status: 500 }));

    read({ requestId: "r1", conversationId: "s1", path: "site/style.css" });
    read({ requestId: "r2", conversationId: "s1", path: "site/missing.css" });
    read({ requestId: "r3", conversationId: "s1", path: "site/broken.css" });

    await vi.waitFor(() => expect(reply).toHaveBeenCalledTimes(3));
    expect(authenticatedFetch.mock.calls[0][0]).toBe(
      "/v1/sessions/s1/resources/environments/default/filesystem/site/style.css?download=true",
    );
    const served = reply.mock.calls.find(([answer]) => answer.requestId === "r1")?.[0];
    expect(served?.status).toBe(200);
    expect(new TextDecoder().decode(served?.body)).toBe("h1{}");
    expect(reply).toHaveBeenCalledWith({ requestId: "r2", status: 404 });
    expect(reply).toHaveBeenCalledWith({ requestId: "r3", status: 502 });
  });

  it("builds the preview URL from the shell's origin for the session", async () => {
    const workspacePreviewOrigin = vi.fn(async () => ({
      ok: true,
      origin: "http://p-0123.localhost:4000",
    }));
    installShell({ workspacePreviewOrigin });
    await expect(workspacePreviewUrl("s1", "my site/index.html")).resolves.toBe(
      "http://p-0123.localhost:4000/my%20site/index.html",
    );
    expect(workspacePreviewOrigin).toHaveBeenCalledWith("s1");

    installShell({ workspacePreviewOrigin: async () => ({ ok: false, error: "refused" }) });
    await expect(workspacePreviewUrl("s1", "index.html")).resolves.toBeNull();
  });
});
