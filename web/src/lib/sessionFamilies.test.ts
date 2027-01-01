// @vitest-environment node
import { describe, expect, it } from "vitest";
import type { Conversation } from "@/hooks/useConversations";
import {
  EVERY_SESSION_FAMILY_COLLAPSED,
  continuesSessionFamily,
  heldFolderRows,
  isIndentedSibling,
  isSessionPinned,
  mergeNestOrder,
  orderSessionFamilies,
  savedNestPlace,
} from "./sessionFamilies";

const member = (id: string, created_at: number, representative_id = "a") =>
  ({ id, created_at, family: { id: "family", representative_id, pinned: false } }) as Conversation;

describe("session families", () => {
  it("recognizes consecutive family members without joining standalone rows", () => {
    const parent = member("parent", 1);
    const nested = member("nested", 2);
    expect(continuesSessionFamily(nested, parent)).toBe(true);
    expect(continuesSessionFamily(parent, nested)).toBe(true);
    expect(
      continuesSessionFamily({ ...nested, family: { ...nested.family!, id: "other" } }, parent),
    ).toBe(false);
    for (const family of [null, undefined]) {
      const standalone = { id: "standalone", family } as Conversation;
      expect(continuesSessionFamily(standalone, parent)).toBe(false);
      expect(continuesSessionFamily(parent, standalone)).toBe(false);
      expect(continuesSessionFamily(standalone, standalone)).toBe(false);
    }
  });

  it("keeps family position, promotes the canonical representative and never nests twice", () => {
    const [a, b, c] = [member("a", 1), member("b", 2), member("c", 3)];
    const standalone = { id: "x", created_at: 4 } as Conversation;
    expect(orderSessionFamilies([standalone, c, a, b]).map((row) => row.id)).toEqual([
      "x",
      "a",
      "c",
      "b",
    ]);
    expect([a, b, c].map(isIndentedSibling)).toEqual([false, true, true]);
    const promoted = [member("c", 3, "b"), member("b", 2, "b")];
    expect(orderSessionFamilies(promoted).map((row) => row.id)).toEqual(["b", "c"]);
    expect(isIndentedSibling(promoted[1])).toBe(false);
    expect(orderSessionFamilies([b])).toEqual([b]);
    // Nested members keep the sorted order they arrive in, or a separate member order.
    expect(orderSessionFamilies([standalone, b, a, c]).map((row) => row.id)).toEqual([
      "x",
      "a",
      "b",
      "c",
    ]);
    expect(
      orderSessionFamilies([b, standalone, a, c], undefined, [c, b, a]).map((row) => row.id),
    ).toEqual(["a", "c", "b", "x"]);
    expect(
      orderSessionFamilies([b, standalone, a, c], undefined, [{ ...b }]).map((row) => row.id),
    ).toEqual(["a", "b", "c", "x"]);
    // Removal reaches the list before the server's replacement metadata.
    expect(orderSessionFamilies([c, standalone, b]).map((row) => row.id)).toEqual(["b", "c", "x"]);
    expect(b.family?.representative_id).toBe("a");
    const collapsed = new Set(["family"]);
    expect(orderSessionFamilies([standalone, c, a, b], collapsed).map((row) => row.id)).toEqual([
      "x",
      "a",
    ]);
    expect(orderSessionFamilies([c, standalone, b], collapsed).map((row) => row.id)).toEqual([
      "b",
      "x",
    ]);
    const pinned = { ...c, labels: { "omnigent.pinned": "1" } };
    expect(orderSessionFamilies([b, pinned, a], collapsed).map((row) => row.id)).toEqual(["a"]);
    expect(isSessionPinned(pinned, new Set(["c"]))).toBe(false);
    expect(isSessionPinned({ ...pinned, family: { ...pinned.family!, pinned: true } })).toBe(true);
    expect(isSessionPinned({ ...a, labels: { "omnigent.pinned": "50" } })).toBe(true);
    expect(isSessionPinned(b, new Set(["a"]))).toBe(true);
  });

  it("lists unplaced nested sessions first, then the saved order under the parent", () => {
    const placed = (id: string, created_at: number, position: number | null) => {
      const row = member(id, created_at);
      return { ...row, family: { ...row.family!, position } } as Conversation;
    };
    const [a, b, c, d] = [
      member("a", 1),
      placed("b", 2, 1),
      placed("c", 3, 0),
      placed("d", 4, null),
    ];
    const draft = { ...member("draft", 5), nested_draft_source_id: "a" } as Conversation;
    expect(orderSessionFamilies([d, c, b, a, draft]).map((row) => row.id)).toEqual([
      "a",
      "draft",
      "d",
      "c",
      "b",
    ]);
    expect(savedNestPlace(b)).toBe(1);
    expect(savedNestPlace(d)).toBeNull();
  });

  it("holds the open session's family under a collapsed folder", () => {
    const [a, b, c] = [member("a", 1), member("b", 2), member("c", 3)];
    const standalone = { id: "x", created_at: 4 } as Conversation;
    const rows = [standalone, a, c, b];
    const ids = (held: Conversation[]) => held.map((row) => row.id);
    const none = new Set<string>();
    expect(ids(heldFolderRows(rows, "b", none))).toEqual(["a", "c", "b"]);
    expect(ids(heldFolderRows([standalone, b, a, c], "b", none))).toEqual(["a", "b", "c"]);
    expect(ids(heldFolderRows(rows, "x", none))).toEqual(["x"]);
    expect(heldFolderRows(rows, "missing", none)).toEqual([]);
    const collapsed = new Set(["family"]);
    expect(ids(heldFolderRows(rows, "a", collapsed))).toEqual(["a", "c", "b"]);
    expect(ids(heldFolderRows(rows, "b", collapsed))).toEqual(["b"]);
  });

  it("lists only family heads, holding the head for an open nested session, when every family collapses", () => {
    const [a, b, c] = [member("a", 1), member("b", 2), member("c", 3)];
    const standalone = { id: "x", created_at: 4 } as Conversation;
    const rows = [standalone, a, c, b];
    const ids = (held: Conversation[]) => held.map((row) => row.id);
    expect(ids(orderSessionFamilies(rows, EVERY_SESSION_FAMILY_COLLAPSED))).toEqual(["x", "a"]);
    expect(ids(heldFolderRows(rows, "b", EVERY_SESSION_FAMILY_COLLAPSED))).toEqual(["a"]);
    expect(ids(heldFolderRows(rows, "x", EVERY_SESSION_FAMILY_COLLAPSED))).toEqual(["x"]);
    const draft = { ...member("temp:draft", 5), nested_draft_source_id: "a" };
    const creating = { ...member("temp:creating", 6), provisional: true };
    const withDrafts = [...rows, draft, creating];
    expect(ids(orderSessionFamilies(withDrafts, EVERY_SESSION_FAMILY_COLLAPSED))).toEqual([
      "x",
      "a",
      "temp:creating",
      "temp:draft",
    ]);
    expect(ids(heldFolderRows(withDrafts, "b", EVERY_SESSION_FAMILY_COLLAPSED))).toEqual([
      "a",
      "temp:creating",
      "temp:draft",
    ]);
  });
});

// The same cases as the server's merge_family_order, so both save one order.
describe("mergeNestOrder", () => {
  it.each([
    ["all", { a: 0, b: 1, c: 2 }, ["c", "a", "b"], { c: 0, a: 1, b: 2 }],
    ["unlisted keeps place", { a: 0, b: 1, c: 2 }, ["b", "a"], { b: 0, a: 1, c: 2 }],
    [
      "unplaced listed lead",
      { d: null, a: 0, b: 1, c: 2 },
      ["b", "d", "a"],
      { b: 0, d: 1, a: 2, c: 3 },
    ],
    ["unplaced unlisted stay", { h: null, a: 0, b: 1 }, ["b", "a"], { h: null, b: 0, a: 1 }],
    ["clear", { a: 0, b: 1 }, [], { a: null, b: null }],
  ] as const)("%s", (_name, places, order, expected) => {
    const merged = mergeNestOrder(new Map(Object.entries(places)), order);
    expect(Object.fromEntries(merged)).toEqual(expected);
  });
});
