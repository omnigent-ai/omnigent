import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  askTerminalLocalPaths,
  resetTerminalLocalPathsForTests,
  terminalLocalPathsAvailable,
} from "./terminalLocalPaths";

type Bridge = Record<string, unknown>;

function installShell(bridge: Bridge | null): void {
  if (bridge === null) delete (window as { omnigentDesktop?: unknown }).omnigentDesktop;
  else (window as { omnigentDesktop?: unknown }).omnigentDesktop = { kind: "electron", ...bridge };
}

/** A shell with both methods and the feature; `answer` is what main replies. */
function capableShell(answer: unknown = { ok: true, paths: ["/Users/example/shot one.png"] }) {
  const ask = vi.fn(async () => answer);
  const cancel = vi.fn();
  installShell({
    terminalLocalPaths: ask,
    cancelTerminalLocalPaths: cancel,
    getDesktopFeatures: async () => ({ terminalLocalPaths: { version: 1 } }),
  });
  return { ask, cancel };
}

const shot = () => new File(["png"], "shot one.png", { type: "image/png" });

beforeEach(() => resetTerminalLocalPathsForTests());
afterEach(() => installShell(null));

describe("terminalLocalPathsAvailable", () => {
  it("is available in a shell with both methods and the feature", async () => {
    capableShell();
    await expect(terminalLocalPathsAvailable()).resolves.toBe(true);
  });

  // Older and partial shells: each missing piece means the page keeps today's notice.
  it.each([
    ["a browser", null],
    ["an older shell with neither method nor feature", { getDesktopFeatures: async () => ({}) }],
    [
      "a shell with the methods but no feature",
      {
        terminalLocalPaths: vi.fn(),
        cancelTerminalLocalPaths: vi.fn(),
        getDesktopFeatures: async () => ({}),
      },
    ],
    [
      "a shell with the feature but no methods",
      { getDesktopFeatures: async () => ({ terminalLocalPaths: { version: 1 } }) },
    ],
    [
      "a shell missing the cancel method",
      {
        terminalLocalPaths: vi.fn(),
        getDesktopFeatures: async () => ({ terminalLocalPaths: { version: 1 } }),
      },
    ],
    [
      "a shell with the feature at version 0",
      {
        terminalLocalPaths: vi.fn(),
        cancelTerminalLocalPaths: vi.fn(),
        getDesktopFeatures: async () => ({ terminalLocalPaths: { version: 0 } }),
      },
    ],
    [
      "a shell whose feature list fails",
      {
        terminalLocalPaths: vi.fn(),
        cancelTerminalLocalPaths: vi.fn(),
        getDesktopFeatures: async () => {
          throw new Error("ipc failed");
        },
      },
    ],
  ])("isn't available in %s", async (_case, bridge) => {
    vi.spyOn(console, "warn").mockImplementation(() => {});
    installShell(bridge);
    await expect(terminalLocalPathsAvailable()).resolves.toBe(false);
  });
});

describe("askTerminalLocalPaths", () => {
  it("asks for the Files on the gesture's host and types their escaped paths", async () => {
    const { ask } = capableShell({
      ok: true,
      paths: ["/Users/example/shot one.png", "/Users/example/Some Folder"],
    });
    const files = [shot(), new File([], "Some Folder")];

    const answer = await askTerminalLocalPaths(files, {
      sessionHostId: "host_local",
      signal: new AbortController().signal,
    });

    expect(answer).toEqual({
      kind: "type",
      input: "/Users/example/shot\\ one.png /Users/example/Some\\ Folder ",
    });
    expect(ask).toHaveBeenCalledWith({
      requestId: expect.stringMatching(/^[A-Za-z0-9_-]{1,64}$/),
      sessionHostId: "host_local",
      files,
    });
  });

  it("types nothing when a path has a character a terminal can't take", async () => {
    capableShell({ ok: true, paths: ["/Users/example/evil‮gnp.exe"] });

    await expect(
      askTerminalLocalPaths([shot()], {
        sessionHostId: "host_local",
        signal: new AbortController().signal,
      }),
    ).resolves.toEqual({ kind: "unsafe-name" });
  });

  it.each([
    ["not_local", "unavailable"],
    ["no_path", "unavailable"],
    ["unsupported_platform", "unavailable"],
    ["unavailable", "unavailable"],
    ["changed", "abandoned"],
    ["cancelled", "abandoned"],
    ["untrusted_sender", "failed"],
    ["invalid_request", "failed"],
    ["duplicate_request", "failed"],
    ["something_new", "failed"],
  ])("reads the shell's %s as %s", async (refused, kind) => {
    capableShell({ ok: false, refused });

    const answer = await askTerminalLocalPaths([shot()], {
      sessionHostId: "host_local",
      signal: new AbortController().signal,
    });

    expect(answer).toEqual({ kind });
  });

  it.each([
    ["no answer", null],
    ["a non-object", "yes"],
    ["paths that aren't strings", { ok: true, paths: [42] }],
    ["fewer paths than items", { ok: true, paths: [] }],
  ])("reads %s from the shell as a failure", async (_case, reply) => {
    capableShell(reply);

    await expect(
      askTerminalLocalPaths([shot()], {
        sessionHostId: "host_local",
        signal: new AbortController().signal,
      }),
    ).resolves.toEqual({ kind: "failed" });
  });

  it("reads a shell with no handler as unavailable", async () => {
    installShell({});

    await expect(
      askTerminalLocalPaths([shot()], {
        sessionHostId: "host_local",
        signal: new AbortController().signal,
      }),
    ).resolves.toEqual({ kind: "unavailable" });
  });

  it("cancels the shell's request when the drop is abandoned while it waits", async () => {
    let settle: (value: unknown) => void = () => {};
    const cancel = vi.fn();
    installShell({
      terminalLocalPaths: vi.fn(
        () =>
          new Promise((resolve) => {
            settle = resolve;
          }),
      ),
      cancelTerminalLocalPaths: cancel,
    });
    const controller = new AbortController();

    const pending = askTerminalLocalPaths([shot()], {
      sessionHostId: "host_local",
      signal: controller.signal,
    });
    controller.abort();
    settle({ ok: true, paths: ["/Users/example/shot one.png"] });

    await expect(pending).resolves.toEqual({ kind: "abandoned" });
    expect(cancel).toHaveBeenCalledWith(expect.stringMatching(/^[A-Za-z0-9_-]+$/));
  });

  it("asks nothing for a drop already abandoned", async () => {
    const { ask } = capableShell();
    const controller = new AbortController();
    controller.abort();

    await expect(
      askTerminalLocalPaths([shot()], { sessionHostId: "host_local", signal: controller.signal }),
    ).resolves.toEqual({ kind: "abandoned" });
    expect(ask).not.toHaveBeenCalled();
  });
});
