import { afterEach, describe, expect, it, vi } from "vitest";

import { askShell, resetWorkspaceFastTrackForTests } from "./workspaceFastTrack";

const REQUEST = {
  url: "/v1/sessions/conv_local/resources/environments/default/repository-context",
  desktopOnly: true,
};

const answered = async () => ({ ok: true, status: 200, body: {}, route: "workspace-helper" });

/** A shell that answers when `finish` is called, listing `capabilities`, with or without cancel. */
function holdingShell(capabilities: string[], { cancel = true }: { cancel?: boolean } = {}) {
  let finish: (value: unknown) => void = () => {};
  const workspaceRequest = vi.fn(
    (_request: { requestId?: string }) =>
      new Promise((resolve) => {
        finish = resolve;
      }),
  );
  const cancelWorkspaceRequest = vi.fn(async () => ({ ok: true }));
  (window as unknown as Record<string, unknown>).omnigentDesktop = {
    kind: "electron",
    workspaceRequest,
    ...(cancel ? { cancelWorkspaceRequest } : {}),
    getDesktopFeatures: async () => ({
      workspaceFastTrack: true,
      workspaceFastTrackCapabilities: capabilities,
    }),
  };
  return { workspaceRequest, cancelWorkspaceRequest, finish: (value: unknown) => finish(value) };
}

afterEach(() => {
  delete (window as unknown as Record<string, unknown>).omnigentDesktop;
  resetWorkspaceFastTrackForTests();
});

describe("askShell", () => {
  it("names each cancellable request afresh, so a cancel reaches only its own", async () => {
    const shell = holdingShell(["cancel_requests"]);
    const controller = new AbortController();
    const first = askShell(REQUEST, controller.signal);
    await vi.waitFor(() => expect(shell.workspaceRequest).toHaveBeenCalledTimes(1));
    const { requestId } = shell.workspaceRequest.mock.lastCall![0];
    expect(requestId).toMatch(/^[A-Za-z0-9_-]{1,64}$/);
    controller.abort();
    await expect(first).rejects.toMatchObject({ name: "AbortError" });
    expect(shell.cancelWorkspaceRequest).toHaveBeenCalledWith({ requestId });
    // The late answer changes nothing.
    shell.finish(await answered());

    const second = askShell(REQUEST, new AbortController().signal);
    await vi.waitFor(() => expect(shell.workspaceRequest).toHaveBeenCalledTimes(2));
    shell.finish(await answered());
    await second;
    const secondId = shell.workspaceRequest.mock.lastCall![0].requestId;
    expect(secondId).toBeDefined();
    expect(secondId).not.toBe(requestId);
  });

  it.each([
    ["the capability without the method", ["cancel_requests"], false],
    ["the method without the capability", [], true],
  ])("sends no request ID, and no cancel, with %s", async (_label, capabilities, cancel) => {
    const shell = holdingShell(capabilities, { cancel });
    const controller = new AbortController();
    const pending = askShell(REQUEST, controller.signal);
    await vi.waitFor(() => expect(shell.workspaceRequest).toHaveBeenCalled());
    expect(shell.workspaceRequest.mock.lastCall![0]).not.toHaveProperty("requestId");
    controller.abort();
    await expect(pending).rejects.toMatchObject({ name: "AbortError" });
    expect(shell.cancelWorkspaceRequest).not.toHaveBeenCalled();
    shell.finish(await answered());
  });
});
