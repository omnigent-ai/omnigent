import { describe, expect, it } from "vitest";
import { MAX_INLINE_CODE_URL_LENGTH, inlineCodeUrlHref } from "./inlineCodeUrl";

describe("inlineCodeUrlHref", () => {
  it.each([
    ["http://localhost:3000/report#knowledge", "http://localhost:3000/report#knowledge"],
    ["https://example.com/docs?page=2", "https://example.com/docs?page=2"],
    ["HTTPS://Example.com/Path", "HTTPS://Example.com/Path"],
    ["  https://example.com/padded  ", "https://example.com/padded"],
    ["localhost:3000/report", "http://localhost:3000/report"],
    ["localhost:8080", "http://localhost:8080"],
    ["127.0.0.1:5173/#knowledge", "http://127.0.0.1:5173/#knowledge"],
    ["[::1]:8000/status", "http://[::1]:8000/status"],
    ["http://0.0.0.0:3000/", "http://0.0.0.0:3000/"],
  ])("links %j to %j", (text, href) => {
    expect(inlineCodeUrlHref(text)).toBe(href);
  });

  it.each([
    ["javascript:alert(1)"],
    ["data:text/html,<script>alert(1)</script>"],
    ["file:///etc/passwd"],
    ["vbscript:msgbox(1)"],
    ["mailto:a@example.com"],
    ["omnigent://example.com/c/abc"],
    ["ftp://example.com/file"],
    ["https://good.example@bad.example/"],
    ["https://user:pass@example.com/"],
    ["curl http://localhost:3000"],
    ["https://example.com/a b"],
    ["https://evil.example\\.good.example/"],
    ["https://example.com/\u200b"],
    ["https://example.com/\u202egpj.exe"],
    ["https://ex\u00e4mple.com/"],
    ["https://example.com/\u0000"],
    ["http://"],
    ["http:///path"],
    ["localhost"],
    ["localhost/report"],
    ["example.com"],
    ["example.com:443/path"],
    ["config.yaml"],
    ["src/App.tsx"],
    [""],
  ])("keeps %j as code", (text) => {
    expect(inlineCodeUrlHref(text)).toBeNull();
  });

  it("keeps a span over the length cap as code", () => {
    const prefix = "https://example.com/";
    const atCap = prefix + "a".repeat(MAX_INLINE_CODE_URL_LENGTH - prefix.length);
    expect(inlineCodeUrlHref(atCap)).toBe(atCap);
    expect(inlineCodeUrlHref(`${atCap}a`)).toBeNull();
  });
});
