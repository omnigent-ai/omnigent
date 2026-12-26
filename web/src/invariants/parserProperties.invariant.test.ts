// Standing invariants for the parsers and encoders that turn text into paths,
// URLs and links. Each test uses a fixed corpus and checks a round trip or a
// rule the output must keep, so no fuzzing dependency is needed.

import { afterEach, describe, expect, it } from "vitest";

import { buildHostFilesystemUrl } from "@/hooks/useHostFilesystem";
import { codeHostBlobUrl } from "@/shell/fileCommands/codeHostFileLink";
import {
  markWorkspaceFileLinks,
  splitWorkspaceFileCitation,
  WORKSPACE_FILE_LINK_ATTR,
} from "@/components/ai-elements/streamdown-security";
import { mentionPillMarkdown, parseMentionPillTitle } from "@/lib/mentionPills";
import { markdownPreviewText } from "@/lib/markdownPreviewText";
import { projectRoutingKey } from "@/lib/routingKey";
import {
  escapeTerminalPath,
  hasRefusedPathCharacter,
  terminalPathsInput,
} from "@/lib/terminalPathWord";
import { findTextRanges, lowerPreservingLength } from "@/lib/textRangeSearch";
import {
  readSessionWorkspaceState,
  saveSessionWorkspaceState,
  SESSION_WORKSPACE_STATE_KEY,
} from "@/lib/sessionWorkspaceState";

const FILE_NAME_CORPUS = [
  "plain.md",
  "My Notes.md",
  "100%.md",
  "a%20b.md",
  "why?.md",
  "tag#1.md",
  "naïve café.txt",
  "日本語.md",
  "emoji 😀.md",
  "back\\slash.md",
  "report.md#L12",
  "report.md%23L12",
];

/** The path segments a filesystem URL names, parsed as fetch would, decoded once. */
function decodedSegmentsAfter(url: string, prefix: string): string[] {
  const parsed = new URL(url, "https://example.test");
  expect(parsed.search).toBe("");
  expect(parsed.hash).toBe("");
  expect(parsed.pathname.startsWith(prefix)).toBe(true);
  return parsed.pathname
    .slice(prefix.length)
    .split("/")
    .map((segment) => decodeURIComponent(segment));
}

describe("filesystem URLs round-trip host and path exactly", () => {
  it.each([
    "/Users/dev/My Notes",
    "/srv/100%/done",
    "/tmp/why?/tag#1",
    "/home/dev/naïve café/日本語",
    "/var/data/emoji 😀/x",
    "/opt/a%2Fb/c",
  ])("keeps every segment of %s", (absolutePath) => {
    const hostId = "host_abc123";
    const url = buildHostFilesystemUrl(hostId, absolutePath);
    const prefix = `/v1/hosts/${hostId}/filesystem/`;

    expect(decodedSegmentsAfter(url, prefix)).toEqual(absolutePath.slice(1).split("/"));
  });

  it.each(FILE_NAME_CORPUS)("keeps the file name %s as one segment", (fileName) => {
    const hostId = "host_abc123";
    const url = buildHostFilesystemUrl(hostId, `/srv/${fileName}`);

    expect(decodedSegmentsAfter(url, `/v1/hosts/${hostId}/filesystem/`)).toEqual(["srv", fileName]);
  });

  it("encodes the host segment so a hostile id stays one path segment", () => {
    const url = buildHostFilesystemUrl("host/a b?c", "/x");

    expect(url).toBe("/v1/hosts/host%2Fa%20b%3Fc/filesystem/x");
  });

  it("maps the empty path to the home route and the root to its trailing-slash route", () => {
    expect(buildHostFilesystemUrl("host_1", "")).toBe("/v1/hosts/host_1/filesystem");
    expect(buildHostFilesystemUrl("host_1", "/")).toBe("/v1/hosts/host_1/filesystem/");
  });

  it("keeps a home-relative path's tilde as the first segment", () => {
    expect(buildHostFilesystemUrl("host_1", "~/projects")).toBe(
      "/v1/hosts/host_1/filesystem/~/projects",
    );
  });

  it("normalizes a Windows drive path to forward slashes with an encoded drive colon", () => {
    const url = buildHostFilesystemUrl("host_1", "C:\\Users\\me\\My Docs");

    expect(url).toBe("/v1/hosts/host_1/filesystem/C%3A/Users/me/My%20Docs");
    expect(decodedSegmentsAfter(url, "/v1/hosts/host_1/filesystem/")).toEqual([
      "C:",
      "Users",
      "me",
      "My Docs",
    ]);
  });

  it("encodes query and fragment delimiters inside Windows path segments", () => {
    const url = buildHostFilesystemUrl("host_1", "C:\\Users\\why?\\tag#1.md");

    expect(decodedSegmentsAfter(url, "/v1/hosts/host_1/filesystem/")).toEqual([
      "C:",
      "Users",
      "why?",
      "tag#1.md",
    ]);
  });

  it("keeps the leading slashes of a UNC path in the route", () => {
    const url = buildHostFilesystemUrl("host_1", "\\\\server\\share\\a b");

    expect(url).toBe("/v1/hosts/host_1/filesystem///server/share/a%20b");
  });
});

describe("workspace file citations split without losing the path", () => {
  it.each([
    { text: "src/app.ts:12", path: "src/app.ts", line: 12, hasPosition: true },
    { text: "src/app.ts:12:4", path: "src/app.ts", line: 12, hasPosition: true },
    { text: "notes.md:12-18", path: "notes.md", line: 12, hasPosition: true },
    { text: "C:/work/app.ts:5", path: "C:/work/app.ts", line: 5, hasPosition: true },
    { text: "a b/c d.md#L7", path: "a b/c d.md", line: 7, hasPosition: true },
    { text: "plain.md", path: "plain.md", line: null, hasPosition: false },
    { text: "file.md:0", path: "file.md", line: null, hasPosition: true },
  ])("splits $text", ({ text, path, line, hasPosition }) => {
    const cited = splitWorkspaceFileCitation(text);

    expect(cited.path).toBe(path);
    expect(cited.line).toBe(line);
    expect(cited.hasPosition).toBe(hasPosition);
  });

  it("reads a line range's end only when it follows the start", () => {
    expect(splitWorkspaceFileCitation("f.md:3-9")).toMatchObject({ line: 3, endLine: 9 });
    expect(splitWorkspaceFileCitation("f.md:9-3")).not.toHaveProperty("endLine");
    expect(splitWorkspaceFileCitation("f.md#L5C3-L9C2")).toMatchObject({
      line: 5,
      column: 3,
      endLine: 9,
    });
  });
});

describe("markdown file links keep encoded delimiters encoded", () => {
  /** Run the rehype plugin over one link and return its parked file attribute, if any. */
  function fileAttributeFor(href: string): unknown {
    const link = { type: "element", tagName: "a", properties: { href }, children: [] };
    const root = { type: "element", tagName: "div", properties: {}, children: [link] };
    markWorkspaceFileLinks()(root as never);
    return (link.properties as Record<string, unknown>)[WORKSPACE_FILE_LINK_ATTR];
  }

  it.each([
    { href: "My%20Notes.md", attribute: "My Notes.md" },
    { href: "a%2Fb.md", attribute: "a/b.md" },
    { href: "100%.md", attribute: "100%.md" },
    { href: "report.md#L12", attribute: "report.md#L12" },
    { href: "report.md%23L12", attribute: "report.md%23L12" },
    { href: "name%3Fx.md:4", attribute: "name?x.md:4" },
  ])("resolves $href to the one file it names", ({ href, attribute }) => {
    expect(fileAttributeFor(href)).toBe(attribute);
  });

  it("does not move a link that names no file", () => {
    for (const href of [
      "https://example.com/a.md",
      "mailto:someone@example.com",
      "#section",
      "file.md#section",
      "/c/conv_abc",
      "page.md?download=1",
    ]) {
      expect(fileAttributeFor(href), href).toBeUndefined();
    }
  });
});

describe("code host blob URLs encode each segment and the line range", () => {
  it("keeps a literal percent sign and a literal #L token inside the file name", () => {
    const url = codeHostBlobUrl({
      host: "example.com",
      owner: "owner",
      repo: "repo",
      revision: "main",
      path: "docs/a%23L12.md",
    });

    expect(url).toBe("https://example.com/owner/repo/blob/main/docs/a%2523L12.md");
    expect(url.endsWith("#L12")).toBe(false);
  });

  it("encodes a branch name with a slash segment by segment", () => {
    const url = codeHostBlobUrl({
      host: "example.com",
      owner: "o/x",
      repo: "r",
      revision: "feature/x y",
      path: "dir/My File #1.ts",
      lines: { start: 12, end: 3 },
    });

    expect(url).toBe(
      "https://example.com/o%2Fx/r/blob/feature/x%20y/dir/My%20File%20%231.ts#L3-L12",
    );
  });

  it("uses a single line anchor when the range is one line", () => {
    const url = codeHostBlobUrl({
      host: "example.com",
      owner: "o",
      repo: "r",
      revision: "abc123",
      path: "a.ts",
      lines: { start: 5, end: 5 },
    });

    expect(url.endsWith("#L5")).toBe(true);
  });
});

describe("mention pills round-trip the sent mention", () => {
  /** Recover the title and label that a rendered mention link carries. */
  function parseLink(markdown: string): { label: string; title: string } {
    const match = /^\[(.*)\]\(#mention "([^"]*)"\)$/s.exec(markdown);
    expect(match).not.toBeNull();
    return { label: match![1]!, title: match![2]! };
  }

  it.each([
    "plain.md",
    'quote "inside".md',
    "percent 100%.md",
    "naïve café/日本語.txt",
    "markdown *star* _under_ [brackets] `tick` ~tilde~ |pipe| #hash <angle>.md",
    "back\\slash.md",
  ])("restores the file path %j from its title", (path) => {
    const { label, title } = parseLink(mentionPillMarkdown({ kind: "file", path }));

    expect(parseMentionPillTitle(title)).toEqual({ kind: "file", path, isDir: false });
    // The label's escapes unwind to the displayed text, with the @ sign.
    expect(label.replace(/\\(.)/g, "$1")).toBe(`@${path}`);
  });

  it("marks a trailing slash as a directory and strips it from the path", () => {
    const { title } = parseLink(mentionPillMarkdown({ kind: "file", path: "src/lib/" }));

    expect(parseMentionPillTitle(title)).toEqual({ kind: "file", path: "src/lib", isDir: true });
  });

  it("parses a line span on a file mention", () => {
    const { title } = parseLink(mentionPillMarkdown({ kind: "file", path: "src/app.ts:3-9" }));

    expect(parseMentionPillTitle(title)).toEqual({
      kind: "file",
      path: "src/app.ts",
      isDir: false,
      lineSpan: "3-9",
    });
  });

  it("restores a session mention's id and subagent flag", () => {
    const { title } = parseLink(
      mentionPillMarkdown({ kind: "session", id: "conv_abc-1", title: "Plan", isSubagent: true }),
    );

    expect(parseMentionPillTitle(title)).toEqual({
      kind: "session",
      id: "conv_abc-1",
      isSubagent: true,
    });
  });

  it("returns null for an ordinary link title or a malformed file escape", () => {
    expect(parseMentionPillTitle("just a tooltip")).toBeNull();
    expect(parseMentionPillTitle(undefined)).toBeNull();
    expect(parseMentionPillTitle("omnigent-mention:file:%E0%A4%A")).toBeNull();
  });
});

describe("terminal path words", () => {
  /** A test-local reader of one shell word: each backslash escape stands for its character. */
  function unescapeShellWord(word: string): string {
    return word.replace(/\\(.)/gsu, "$1");
  }

  it.each([
    "/tmp/plain/file.txt",
    "/tmp/it's here.txt",
    '/tmp/say "hi".md',
    "~/home dir",
    "=cmd-like",
    "#hash and spaces",
    "a$b`c`!d&e|f;g(h)i<j>k*l?m[n]o{p}q",
    "/tmp/naïve café/日本語 😀.md",
    "back\\slash",
    "e\u0301-combining.md",
  ])("round-trips %j through one shell word", (path) => {
    const word = escapeTerminalPath(path);

    expect(word).not.toBeNull();
    expect(unescapeShellWord(word!)).toBe(path);
  });

  it("escapes leading tilde and equals sign, which shells expand", () => {
    expect(escapeTerminalPath("~/x")).toBe("\\~/x");
    expect(escapeTerminalPath("=x")).toBe("\\=x");
  });

  it("keeps non-ASCII characters unescaped and unnormalized", () => {
    expect(escapeTerminalPath("café")).toBe("café");
    expect(escapeTerminalPath("e\u0301")).toBe("e\u0301");
  });

  it.each([
    { scenario: "an empty path", path: "" },
    { scenario: "a newline", path: "a\nb" },
    { scenario: "a carriage return", path: "a\rb" },
    { scenario: "a NUL control", path: "a\u0000b" },
    { scenario: "a DEL control", path: "a\u007fb" },
    { scenario: "a C1 control", path: "a\u0085b" },
    { scenario: "a line separator", path: "a\u2028b" },
    { scenario: "a paragraph separator", path: "a\u2029b" },
    { scenario: "a right-to-left override", path: "/tmp/\u202Eexe.txt" },
    { scenario: "a zero-width space", path: "a\u200Bb" },
    { scenario: "a lone high surrogate", path: "a\uD800b" },
    { scenario: "a lone low surrogate", path: "a\uDC00b" },
  ])("refuses $scenario", ({ path }) => {
    expect(escapeTerminalPath(path)).toBeNull();
  });

  it("flags only the refused characters", () => {
    expect(hasRefusedPathCharacter("plain 日本語.md")).toBe(false);
    expect(hasRefusedPathCharacter("a\u202Eb")).toBe(true);
  });

  it("joins several words with spaces and a trailing space, or refuses the whole batch", () => {
    expect(terminalPathsInput(["a b", "c"])).toBe("a\\ b c ");
    expect(terminalPathsInput([])).toBeNull();
    expect(terminalPathsInput(["ok", "bad\nname"])).toBeNull();
  });
});

describe("case-insensitive text search keeps offsets aligned", () => {
  it.each(["İstanbul", "ΣΊΣΥΦΟΣ", "😀😁😂", "𐐀𐐁 abc", "Straße ǅ"])(
    "preserves UTF-16 length for %s",
    (text) => {
      expect(lowerPreservingLength(text)).toHaveLength(text.length);
    },
  );

  it("keeps a dotted capital I whose lowercase form is two code units", () => {
    expect(lowerPreservingLength("İ")).toBe("İ");
    expect(lowerPreservingLength("ABC")).toBe("abc");
  });

  it("lowercases a Greek capital sigma to a single code unit", () => {
    expect(lowerPreservingLength("Σ")).toBe("σ");
  });
});

describe("text range search over rendered content", () => {
  let container: HTMLElement;

  function render(html: string): HTMLElement {
    container = document.createElement("div");
    container.innerHTML = html;
    document.body.append(container);
    return container;
  }

  afterEach(() => {
    container?.remove();
  });

  it("returns ranges whose text is the matched original text, not the query", () => {
    const root = render("<p>Σίσυφος and İstanbul</p>");

    const sigma = findTextRanges(root, "σίσυφος");
    expect(sigma.map((range) => range.toString())).toEqual(["Σίσυφος"]);

    const dotted = findTextRanges(root, "İstanbul");
    expect(dotted.map((range) => range.toString())).toEqual(["İstanbul"]);
  });

  it("matches a surrogate-pair character without splitting it", () => {
    const root = render("<p>a😀b😀c</p>");

    const matches = findTextRanges(root, "😀b");

    expect(matches.map((range) => range.toString())).toEqual(["😀b"]);
  });

  it("matches inline text that spans several elements within one block", () => {
    const root = render("<p>hello <em>wor</em>ld</p>");

    const matches = findTextRanges(root, "world");

    expect(matches.map((range) => range.toString())).toEqual(["world"]);
  });

  it("does not match across a block boundary", () => {
    const root = render("<p>one</p><p>two</p>");

    expect(findTextRanges(root, "e\nt")).toEqual([]);
    expect(findTextRanges(root, "two").map((range) => range.toString())).toEqual(["two"]);
  });

  it("returns no ranges for an empty query", () => {
    expect(findTextRanges(render("<p>text</p>"), "")).toEqual([]);
  });
});

describe("persisted workspace tabs with prototype-named keys", () => {
  afterEach(() => {
    window.localStorage.clear();
  });

  it("keeps prototype-named tab IDs as own entries without touching Object.prototype", () => {
    // Raw JSON: an object literal with a __proto__ key would set the prototype, not an own key.
    window.localStorage.setItem(
      SESSION_WORKSPACE_STATE_KEY,
      '[{"id":"conv_proto","state":{"openBrowsers":["__proto__","constructor","toString","hasOwnProperty"],' +
        '"browserPages":{"__proto__":{"url":"https://example.com/a","owner":"owner"},' +
        '"constructor":{"url":"https://example.com/b","owner":"owner"},' +
        '"toString":{"url":"https://example.com/c","owner":"owner"},' +
        '"hasOwnProperty":{"url":"https://example.com/d","owner":"owner"}}}}]',
    );

    const state = readSessionWorkspaceState("conv_proto");

    expect(Object.keys(state.browserPages!).sort()).toEqual(
      ["__proto__", "constructor", "hasOwnProperty", "toString"].sort(),
    );
    expect(Object.getPrototypeOf(state.browserPages)).toBeNull();
    expect(state.openBrowsers).toEqual(["__proto__", "constructor", "toString", "hasOwnProperty"]);
    expect(Object.hasOwn(Object.prototype, "owner")).toBe(false);
    expect(({} as Record<string, unknown>).url).toBeUndefined();
  });

  it("writes prototype-named tabs back out with their own entries intact", () => {
    window.localStorage.setItem(
      SESSION_WORKSPACE_STATE_KEY,
      '[{"id":"conv_src","state":{"openBrowsers":["__proto__"],' +
        '"browserPages":{"__proto__":{"url":"https://example.com/a","owner":"owner"}}}}]',
    );
    const original = readSessionWorkspaceState("conv_src");

    expect(
      saveSessionWorkspaceState("conv_copy", {
        openBrowsers: original.openBrowsers,
        browserPages: original.browserPages,
      }),
    ).toBe(true);

    const copied = readSessionWorkspaceState("conv_copy");
    expect(Object.keys(copied.browserPages!)).toEqual(["__proto__"]);
    expect(copied.browserPages!.__proto__).toEqual({
      url: "https://example.com/a",
      owner: "owner",
    });
    expect(Object.hasOwn(Object.prototype, "owner")).toBe(false);
  });
});

describe("project routing keys", () => {
  it.each([
    ["/v1/projects/proj_123/factory", "GET", "proj_123"],
    ["/v1/projects/proj_123/tickets/tkt_9/seen", "POST", "proj_123"],
    ["/v1/projects/proj_123/tickets/tkt_9", "PATCH", "proj_123"],
    ["/v1/projects/proj_123/tickets/tkt_9/sessions/sess_1", "PUT", "proj_123"],
    ["/v1/projects/proj_123/tickets/tkt_9/sessions/sess_1", "DELETE", "proj_123"],
  ])("returns the project for %s %s", (url, method, expected) => {
    expect(projectRoutingKey(url, method)).toBe(expected);
  });

  it("accepts a lowercase verb", () => {
    expect(projectRoutingKey("/v1/projects/proj_123/factory", "get")).toBe("proj_123");
  });

  it("reads the project from a base-prefixed absolute URL", () => {
    expect(projectRoutingKey("https://example.com/api/2.0/omnigent/v1/projects/p1/factory")).toBe(
      "p1",
    );
  });

  it("strips the query and fragment before matching", () => {
    expect(projectRoutingKey("/v1/projects/p1/factory?next=/v1/projects/p2#x")).toBe("p1");
  });

  it("decodes a percent-encoded ordinary identifier", () => {
    expect(projectRoutingKey("/v1/projects/proj%20a/factory")).toBe("proj a");
  });

  it.each([
    { scenario: "an unknown route", url: "/v1/projects/p1/unknown", method: "GET" },
    { scenario: "a route with the wrong verb", url: "/v1/projects/p1/factory", method: "POST" },
    { scenario: "a non-project route", url: "/v1/sessions/conv_1", method: "GET" },
    { scenario: "an unsupported verb", url: "/v1/projects/p1/factory", method: "DELETE" },
  ])("returns null for $scenario", ({ url, method }) => {
    expect(projectRoutingKey(url, method)).toBeNull();
  });
});

describe("markdown preview text is plain, bounded and deterministic", () => {
  it("reads CRLF and LF sources the same way", () => {
    expect(
      markdownPreviewText("**Inputs:** the pull request\r\n\r\n- Fix the tests\r\n- Push"),
    ).toBe(markdownPreviewText("**Inputs:** the pull request\n\n- Fix the tests\n- Push"));
  });

  it("keeps the text of links, emphasis and code, and drops the syntax", () => {
    const preview = markdownPreviewText("See [the docs](https://example.com) and `run()` now.");

    expect(preview).toBe("See the docs and run() now.");
  });

  it("keeps the text of a fenced code block without its fences", () => {
    const preview = markdownPreviewText("Run:\n\n```sh\nmake test\n```\n\nThen stop.");

    expect(preview).not.toContain("```");
    expect(preview).toContain("make test");
    expect(preview).toContain("Then stop.");
  });

  it("returns empty text for a source with no text", () => {
    expect(markdownPreviewText("\n\n---\n\n")).toBe("");
  });

  it("bounds the output of an oversized source and is deterministic about it", () => {
    const oversized = "word ".repeat(20_000);

    const first = markdownPreviewText(oversized);
    const second = markdownPreviewText(oversized);

    expect(first).toBe(second);
    expect(first.length).toBeLessThanOrEqual(2_000);
    expect(first.length).toBeGreaterThan(0);
  });
});
