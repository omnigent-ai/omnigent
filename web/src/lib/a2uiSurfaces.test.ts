import { describe, expect, it } from "vitest";

import { readOpenSurfaces, reconcileOpenSurfaces, type OpenSurface } from "./a2uiSurfaces";

const surface = (instanceId: string, overrides: Partial<OpenSurface> = {}): OpenSurface => ({
  instanceId,
  surfaceId: instanceId,
  revision: 1,
  title: instanceId,
  producer: { kind: "tool", name: "my-agent" },
  interactive: true,
  consumedComponentIds: [],
  consumedRevision: 1,
  ...overrides,
});

describe("readOpenSurfaces", () => {
  it("reads an absent or null list as unknown, and an empty one as none open", () => {
    expect(readOpenSurfaces(undefined)).toBeUndefined();
    expect(readOpenSurfaces(null)).toBeUndefined();
    expect(readOpenSurfaces([])).toEqual([]);
  });
});

describe("reconcileOpenSurfaces", () => {
  it("takes consumption the snapshot saw during the gap", () => {
    const before = [surface("a")];
    const snapshot = [surface("a", { consumedComponentIds: ["submit"] })];

    expect(reconcileOpenSurfaces(snapshot, before, before)).toEqual(snapshot);
  });

  it("keeps the newer of the snapshot's and the live revision and consumption", () => {
    const before = [surface("a")];
    const live = [
      surface("a", {
        revision: 3,
        consumedRevision: 3,
        consumedComponentIds: ["next"],
      }),
    ];
    const snapshot = [surface("a", { revision: 2, consumedRevision: 2 })];

    expect(reconcileOpenSurfaces(snapshot, before, live)).toEqual(live);
  });

  it("merges consumption at the same revision", () => {
    const before = [surface("a")];
    const live = [surface("a", { consumedComponentIds: ["submit"] })];
    const snapshot = [surface("a", { consumedComponentIds: ["cancel"] })];

    expect(reconcileOpenSurfaces(snapshot, before, live)[0]!.consumedComponentIds).toEqual([
      "cancel",
      "submit",
    ]);
  });

  it("opens surfaces created during the gap and drops ones closed in it", () => {
    const before = [surface("closed_in_gap")];

    expect(reconcileOpenSurfaces([surface("created_in_gap")], before, before)).toEqual([
      surface("created_in_gap"),
    ]);
  });

  it("keeps live changes from during the read: a surface created, and one closed", () => {
    const before = [surface("closed_live")];
    const live = [surface("created_live")];
    const snapshot = [surface("closed_live")];

    expect(reconcileOpenSurfaces(snapshot, before, live)).toEqual([surface("created_live")]);
  });

  it("drops a listed surface seen closing live during the read", () => {
    expect(reconcileOpenSurfaces([surface("a"), surface("b")], [], [], ["a"])).toEqual([
      surface("b"),
    ]);
  });

  it("keeps live surfaces the snapshot lacks when the list before the read is unknown", () => {
    const live = [surface("live")];

    expect(reconcileOpenSurfaces([surface("listed")], undefined, live)).toEqual([
      surface("listed"),
      surface("live"),
    ]);
  });

  it("returns the live list itself when the snapshot matches it", () => {
    const live = [surface("a", { consumedComponentIds: ["submit"] })];
    const snapshot = [surface("a", { consumedComponentIds: ["submit"] })];

    expect(reconcileOpenSurfaces(snapshot, live, live)).toBe(live);
  });

  it("returns the live list itself when nothing is open", () => {
    const live: OpenSurface[] = [];

    expect(reconcileOpenSurfaces([], [], live)).toBe(live);
  });
});
