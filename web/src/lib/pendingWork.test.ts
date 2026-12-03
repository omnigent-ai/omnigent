import { afterEach, describe, expect, it } from "vitest";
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
  ])("is the last segment of %j", (path, name) => {
    expect(pendingFileName(path)).toBe(name);
  });

  it.each(["", "/", "\\", "C:", "C:\\", "C:/", ".", "..", "docs/..", "a/./"])(
    "is nothing, rather than a path, for %j",
    (path) => {
      expect(pendingFileName(path)).toBeUndefined();
    },
  );
});
