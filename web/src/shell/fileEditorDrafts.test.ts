import { afterEach, expect, it } from "vitest";
import {
  claimFileDraft,
  clearFileDraft,
  isCurrentFileDraft,
  rememberFileDraft,
} from "./fileEditorDrafts";

afterEach(() => {
  clearFileDraft("session_a", "file.ts");
  clearFileDraft("session_b", "file.ts");
});

it("warns while retained drafts exist and only clears the matching owner", () => {
  const beforeUnload = () => {
    const event = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(event);
    return event.defaultPrevented;
  };
  const first = rememberFileDraft("session_a", "file.ts", {
    content: "draft",
    baseline: "base",
    external: null,
  });
  const second = rememberFileDraft("session_a", "file.ts", {
    content: "new draft",
    baseline: "base",
    external: null,
  });
  rememberFileDraft("session_b", "file.ts", { content: "other", baseline: "base", external: null });
  expect(beforeUnload()).toBe(true);

  clearFileDraft("session_a", "file.ts", first);
  expect(isCurrentFileDraft("session_a", "file.ts", second)).toBe(true);
  expect(claimFileDraft("session_a", "file.ts")).toBe(second);
  expect(claimFileDraft("session_a", "file.ts")).toBeUndefined();
  clearFileDraft("session_a", "file.ts", second);
  expect(beforeUnload()).toBe(true);
  clearFileDraft("session_b", "file.ts");
  expect(beforeUnload()).toBe(false);
});
