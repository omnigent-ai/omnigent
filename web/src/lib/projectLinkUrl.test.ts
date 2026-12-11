import { expect, it } from "vitest";
import { projectLinkName, safeProjectLinkUrl } from "./projectLinkUrl";

it.each([
  null,
  undefined,
  "",
  "/document",
  "//example.com/document",
  "javascript:alert(1)",
  "https://",
  "https://example.com:invalid/doc",
  "https://person:password@example.com/doc",
  "https://person@example.com/doc",
  " https://example.com/doc",
  "https://example.com/doc name",
  "https://example.com\\doc",
  "https://example.com/doc\u0000",
  "https://example.com/doc\u007f",
])("refuses unsafe stored destination %j", (destination) => {
  expect(safeProjectLinkUrl(destination)).toBeNull();
});

it("derives an optional link name locally without changing the destination", () => {
  expect(projectLinkName("https://example.com/document")).toBe("example.com");
  expect(projectLinkName("https://example.com/document", "  Planning doc  ")).toBe("Planning doc");
  expect(projectLinkName("javascript:alert(1)")).toBe("Link");
});

it.each([
  "https://example.com/doc?view=edit#section",
  "HTTP://example.com:8080/Document%20name",
  "https://example.com/文書",
])("preserves safe stored destination %s", (destination) => {
  expect(safeProjectLinkUrl(destination)).toBe(destination);
});
