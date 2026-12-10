// @vitest-environment node
import { describe, expect, it } from "vitest";
import { formatTabTitle, ownServerName, sanitizeServerName } from "./serverNames";

describe("sanitizeServerName", () => {
  it("strips control/bidi chars, collapses whitespace, and caps length", () => {
    expect(sanitizeServerName("  Acme\t\nEngineering\u202e  ")).toBe("Acme Engineering");
    expect(sanitizeServerName("   ")).toBeNull();
    expect(sanitizeServerName(42)).toBeNull();
    expect(sanitizeServerName("a".repeat(100))).toHaveLength(80);
  });
});

describe("formatTabTitle", () => {
  it("appends the server name when distinct from the title", () => {
    expect(formatTabTitle("Fix login bug", "Acme Staging")).toBe("Fix login bug · Acme Staging");
    expect(formatTabTitle("Omnigent", "Acme Staging")).toBe("Omnigent · Acme Staging");
    expect(formatTabTitle("Acme Staging", "Acme Staging")).toBe("Acme Staging");
    expect(formatTabTitle("Omnigent", null)).toBe("Omnigent");
    expect(formatTabTitle("Omnigent", "   ")).toBe("Omnigent");
  });
});

describe("ownServerName", () => {
  const names = { "https://omni.example": "Acme" };

  it("looks a name up by the URL's origin", () => {
    expect(ownServerName(names, "https://omni.example/c/1?x=1")).toBe("Acme");
  });

  it("is null for other origins, bad URLs, and no names", () => {
    expect(ownServerName(names, "https://other.example/")).toBeNull();
    expect(ownServerName(names, "not a url")).toBeNull();
    expect(ownServerName(undefined, "https://omni.example/")).toBeNull();
    // Inherited keys never count as names.
    expect(ownServerName(names, "https://constructor")).toBeNull();
  });
});
