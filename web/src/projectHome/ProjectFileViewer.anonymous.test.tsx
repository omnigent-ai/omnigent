// Anonymous identities must not acquire another author's project-comment controls.
import { screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { serve, mount, view, comment, writes } from "./projectFileViewerTestUtils";

it.each([1, 2])("keeps anonymous comment controls restricted at level %s", async (level) => {
  const state = await serve(null);
  state.comments = [
    { ...comment, created_by: level === 1 ? null : "other@example.test" } as typeof comment,
  ];
  mount(view(level));
  await screen.findByText("Review this");
  expect(screen.queryByRole("button", { name: "Edit comment" })).toBeNull();
  expect(screen.queryByRole("button", { name: "Delete comment" })).toBeNull();
  expect(!!screen.queryByLabelText("File comment")).toBe(level === 2);
  expect(writes(state)).toEqual([]);
});
