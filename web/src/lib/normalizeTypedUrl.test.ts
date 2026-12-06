// @vitest-environment node
import { describe, expect, it } from "vitest";

import { normalizeTypedUrl } from "./normalizeTypedUrl";

describe("normalizeTypedUrl", () => {
  it("leaves an explicit http/https scheme untouched (case-insensitive)", () => {
    expect(normalizeTypedUrl("https://example.com")).toBe("https://example.com");
    expect(normalizeTypedUrl("http://myhost")).toBe("http://myhost");
    expect(normalizeTypedUrl("HTTP://MYHOST/x")).toBe("HTTP://MYHOST/x");
  });

  it("uses http:// for dotless hosts", () => {
    expect(normalizeTypedUrl("myhost")).toBe("http://myhost");
    expect(normalizeTypedUrl("wiki/SomePage")).toBe("http://wiki/SomePage");
    expect(normalizeTypedUrl("wiki/page-123?focus=true")).toBe("http://wiki/page-123?focus=true");
  });

  it("uses https:// for dotted hosts", () => {
    expect(normalizeTypedUrl("example.com")).toBe("https://example.com");
    expect(normalizeTypedUrl("example.com/path?q=1")).toBe("https://example.com/path?q=1");
  });

  it("treats a host:port with no dot as dotless", () => {
    expect(normalizeTypedUrl("localhost:3000/x")).toBe("http://localhost:3000/x");
  });

  it("trims surrounding whitespace", () => {
    expect(normalizeTypedUrl("  example.com  ")).toBe("https://example.com");
  });

  it("keeps file URLs and turns absolute paths into file URLs", () => {
    expect(normalizeTypedUrl("file:///Users/me/site/index.html")).toBe(
      "file:///Users/me/site/index.html",
    );
    expect(normalizeTypedUrl(" /Users/me/My Site/index.html ")).toBe(
      "file:///Users/me/My%20Site/index.html",
    );
    expect(normalizeTypedUrl("C:\\Users\\me\\guide.pdf")).toBe("file:///C:/Users/me/guide.pdf");
    expect(normalizeTypedUrl("d:/docs/guide.pdf")).toBe("file:///d:/docs/guide.pdf");
  });

  it("escapes characters in file names that a URL would read as syntax", () => {
    expect(normalizeTypedUrl("/Users/me/Q3 #1?.html")).toBe("file:///Users/me/Q3%20%231%3F.html");
    expect(normalizeTypedUrl("/Users/me/100%.html")).toBe("file:///Users/me/100%25.html");
    expect(normalizeTypedUrl("C:\\docs\\a#b.pdf")).toBe("file:///C:/docs/a%23b.pdf");
    expect(normalizeTypedUrl("/Users/me/a\\b%5C.html")).toBe("file:///Users/me/a%5Cb%255C.html");
  });

  it("turns a Windows network path into a file URL with its server", () => {
    expect(normalizeTypedUrl("\\\\fileserver\\share\\guide.pdf")).toBe(
      "file://fileserver/share/guide.pdf",
    );
    // A server name a URL can't hold is never dropped in favor of a local path.
    expect(normalizeTypedUrl("\\\\file server\\share\\guide.pdf")).toBe(
      "\\\\file server\\share\\guide.pdf",
    );
  });

  it("does not treat a protocol-relative address as a file path", () => {
    expect(normalizeTypedUrl("//example.com/x")).not.toMatch(/^file:/);
  });
});
