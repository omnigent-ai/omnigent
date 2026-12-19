// Unknown placement values must keep nested agents reachable in the sidebar.
// Covers the key and choices; storedChoicePreference.test.ts covers shared storage.
import { afterEach, expect, it } from "vitest";
import {
  NESTED_AGENTS_PLACEMENT_STORAGE_KEY,
  readNestedAgentsPlacement,
  writeNestedAgentsPlacement,
} from "./nestedAgentsPlacementPreferences";

afterEach(() => {
  localStorage.clear();
});

it("lists nested agents in the sidebar by default and only accepts a known choice", () => {
  expect(readNestedAgentsPlacement()).toBe("sidebar");
  localStorage.setItem(NESTED_AGENTS_PLACEMENT_STORAGE_KEY, "header");
  expect(readNestedAgentsPlacement()).toBe("sidebar");

  writeNestedAgentsPlacement("title");
  expect(localStorage.getItem(NESTED_AGENTS_PLACEMENT_STORAGE_KEY)).toBe("title");
  expect(readNestedAgentsPlacement()).toBe("title");

  writeNestedAgentsPlacement("sidebar");
  expect(localStorage.getItem(NESTED_AGENTS_PLACEMENT_STORAGE_KEY)).toBeNull();
});
