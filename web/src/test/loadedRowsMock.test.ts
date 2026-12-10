import { expect, it } from "vitest";
import { loadedRowsSelectorMocks } from "./loadedRowsMock";

it("keeps the getter stable while reading the latest cached rows", () => {
  let pages = { pages: [{ data: [{ id: "first" }] }] };
  const hooks = loadedRowsSelectorMocks(() => pages);
  const getSnapshot = hooks.useLoadedConversationsGetter();
  expect(hooks.useLoadedConversationsGetter()).toBe(getSnapshot);
  expect(getSnapshot().rows).toEqual([{ id: "first" }]);
  expect(getSnapshot().rows).toBe(getSnapshot().rows);

  pages = { pages: [{ data: [{ id: "second" }] }] };
  expect(getSnapshot().rows).toEqual([{ id: "second" }]);
  expect(hooks.useLoadedConversationsSelector((snapshot) => snapshot.rows)).toBe(
    getSnapshot().rows,
  );
});
