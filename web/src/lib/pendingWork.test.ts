import { afterEach, describe, expect, it, vi } from "vitest";
import { unloadBlocked } from "@/test/unloadBlocked";
import {
  pendingFileName,
  pendingWorkItems,
  registerPendingWork,
  resetPendingWork,
} from "./pendingWork";

afterEach(() => {
  resetPendingWork();
});

describe("pending work", () => {
  it("asks before leaving only while work is registered", () => {
    expect(unloadBlocked()).toBe(false);
    const release = registerPendingWork({ kind: "file", name: "notes.md" });
    expect(unloadBlocked()).toBe(true);
    release();
    expect(unloadBlocked()).toBe(false);
  });

  it("keeps asking until the last of several registrations is released", () => {
    const first = registerPendingWork({ kind: "file", name: "a.md" });
    const second = registerPendingWork({ kind: "file", name: "a.md" });
    const third = registerPendingWork({ kind: "agent", name: "research" });
    expect(pendingWorkItems()).toEqual([
      { kind: "file", name: "a.md" },
      { kind: "agent", name: "research" },
    ]);
    first();
    first();
    third();
    expect(unloadBlocked()).toBe(true);
    expect(pendingWorkItems()).toEqual([{ kind: "file", name: "a.md" }]);
    second();
    expect(unloadBlocked()).toBe(false);
    expect(pendingWorkItems()).toEqual([]);
  });

  it("tells a nameless item apart from a named one of the same kind, and keeps no empty name", () => {
    registerPendingWork({ kind: "file" });
    registerPendingWork({ kind: "file", name: "" });
    registerPendingWork({ kind: "file", name: "a.md" });
    registerPendingWork({ kind: "agent", name: "a.md" });
    expect(pendingWorkItems()).toEqual([
      { kind: "file" },
      { kind: "file", name: "a.md" },
      { kind: "agent", name: "a.md" },
    ]);
  });

  it("keeps only the kind and name of what was registered", () => {
    registerPendingWork({ kind: "file", name: "a.md", path: "/home/someone/a.md" } as never);
    expect(pendingWorkItems()).toEqual([{ kind: "file", name: "a.md" }]);
  });

  it("holds one beforeunload listener from the first registration to the last release", () => {
    const add = vi.spyOn(window, "addEventListener");
    const remove = vi.spyOn(window, "removeEventListener");
    const unloadCalls = (spy: typeof add) =>
      spy.mock.calls.filter(([type]) => type === "beforeunload");
    const first = registerPendingWork({ kind: "file", name: "a.md" });
    const second = registerPendingWork({ kind: "agent", name: "research" });
    const third = registerPendingWork({ kind: "file", name: "a.md" });
    first();
    third();
    expect(unloadCalls(add)).toHaveLength(1);
    expect(unloadCalls(remove)).toHaveLength(0);
    second();
    expect(unloadCalls(remove)).toHaveLength(1);
    expect(unloadCalls(remove)[0]![1]).toBe(unloadCalls(add)[0]![1]);
    add.mockRestore();
    remove.mockRestore();
  });

  it("doesn't let a release from before a reset drop work registered after it", () => {
    const stale = registerPendingWork({ kind: "file", name: "a.md" });
    resetPendingWork();
    registerPendingWork({ kind: "file", name: "b.md" });
    stale();
    expect(unloadBlocked()).toBe(true);
  });
});

describe("a pending file's name", () => {
  it.each([
    ["notes.md", "notes.md"],
    ["docs/notes.md", "notes.md"],
    ["/home/someone/docs/notes.md", "notes.md"],
    ["C:\\Users\\someone\\notes.md", "notes.md"],
    ["\\\\server\\share\\a.txt", "a.txt"],
    ["a\\b/c.md", "c.md"],
    ["docs/", "docs"],
    ["docs\\\\", "docs"],
    ["C:notes.md", "notes.md"],
    ["\\\\server\\share\\docs\\", "docs"],
    ["//server/share/a.txt", "a.txt"],
    ["dir/a:b.md", "a:b.md"],
    ["/dir/C:", "C:"],
  ])("is the last segment of %j", (path, name) => {
    expect(pendingFileName(path)).toBe(name);
  });

  it.each([
    "",
    "/",
    "\\",
    "C:",
    "C:\\",
    "C:/",
    ".",
    "..",
    "docs/..",
    "a/./",
    "\\\\server",
    "\\\\server\\share",
    "\\\\server\\share\\",
    "//server/share",
    "//server/share/",
  ])("is nothing, rather than a path, for %j", (path) => {
    expect(pendingFileName(path)).toBeUndefined();
  });
});
