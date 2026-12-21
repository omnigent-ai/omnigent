// Guards inline Space ID metadata, manifest parsing, SDK detection, and equality checks for HTML drafts.

import { describe, expect, it } from "vitest";

import {
  deriveHtmlSpaceName,
  htmlMatchesPublishedSpace,
  htmlUsesSpaceSdk,
  readHtmlSpaceId,
  readHtmlSpaceManifest,
  writeHtmlSpaceId,
} from "./htmlSpaceMetadata";

describe("htmlSpaceMetadata", () => {
  it("reads and writes omnigent-space-id without corrupting formatting, comments, or unrelated meta tags", () => {
    const html = [
      "<!doctype html>",
      "<html>",
      "<head>",
      '  <!-- <meta name="omnigent-space-id" content="commented-id" /> -->',
      '  <meta data-name="omnigent-space-id" name="description" content="keep this" />',
      '  <meta name="description" content=\'Use name="omnigent-space-id" in examples\' />',
      "  <title>Weekly Report</title>",
      "</head>",
      "<body><p>Hello</p></body>",
      "</html>",
    ].join("\n");

    expect(readHtmlSpaceId(html)).toBeNull();

    const withId = writeHtmlSpaceId(html, "abc123def456");
    expect(readHtmlSpaceId(withId)).toBe("abc123def456");
    expect(withId).toContain('<!-- <meta name="omnigent-space-id" content="commented-id" /> -->');
    expect(withId).toContain(
      '<meta data-name="omnigent-space-id" name="description" content="keep this" />',
    );
    expect(withId).toContain(
      '<meta name="description" content=\'Use name="omnigent-space-id" in examples\' />',
    );
    expect(htmlMatchesPublishedSpace(html, withId)).toBe(true);
    // Edits to unrelated meta tags remain detectable during comparison.
    expect(htmlMatchesPublishedSpace(html.replace("keep this", "changed"), withId)).toBe(false);
    expect(htmlMatchesPublishedSpace(html.replace("in examples", "in docs"), withId)).toBe(false);

    const replaced = writeHtmlSpaceId(withId, "fedcba987654");
    expect(readHtmlSpaceId(replaced)).toBe("fedcba987654");
    expect(replaced).not.toContain("abc123def456");
    expect(replaced).toContain(
      '<meta data-name="omnigent-space-id" name="description" content="keep this" />',
    );
    expect(htmlMatchesPublishedSpace(withId, replaced)).toBe(true);
    expect(htmlMatchesPublishedSpace(html, replaced.replace("Hello", "Updated"))).toBe(false);
  });

  it("ignores invalid space IDs when reading and rejects them when writing", () => {
    const bad = '<head><meta name="omnigent-space-id" content="Not Valid/../../x" /></head>';
    expect(readHtmlSpaceId(bad)).toBeNull();
    expect(() => writeHtmlSpaceId("<p>hi</p>", 'bad"id')).toThrow(/Invalid space ID/);
  });

  it("preserves compact HTML, headless documents, CRLF endings, and fragments without synthetic whitespace", () => {
    const compact = "<html><head><title>Compact</title></head><body>Hi</body></html>";
    const compactWithId = writeHtmlSpaceId(compact, "sp_compact");
    expect(readHtmlSpaceId(compactWithId)).toBe("sp_compact");
    expect(htmlMatchesPublishedSpace(compact, compactWithId)).toBe(true);
    // Real whitespace edits still register as modified.
    expect(htmlMatchesPublishedSpace(compact.replace("Hi", "Hi "), compactWithId)).toBe(false);

    const headless = "<html><body>No head</body></html>";
    const headlessWithId = writeHtmlSpaceId(headless, "sp_headless");
    expect(readHtmlSpaceId(headlessWithId)).toBe("sp_headless");
    expect(htmlMatchesPublishedSpace(headless, headlessWithId)).toBe(true);

    const crlf = "<html>\r\n<head>\r\n  <title>CR</title>\r\n</head>\r\n<body>ok</body>\r\n</html>";
    const written = writeHtmlSpaceId(crlf, "space_1");
    expect(written).toContain(
      '<head>\r\n  <meta name="omnigent-space-id" content="space_1" />\r\n',
    );
    expect(htmlMatchesPublishedSpace(crlf.replace(/\r\n/g, "\n"), written)).toBe(true);

    const fragment = "<div>Standalone fragment</div>";
    const fragmentWithId = writeHtmlSpaceId(fragment, "frag_1");
    expect(readHtmlSpaceId(fragmentWithId)).toBe("frag_1");
    expect(htmlMatchesPublishedSpace(fragment, fragmentWithId)).toBe(true);
  });

  it("ignores inert meta-like text inside textarea, slash-form script, and nested template elements", () => {
    const html = [
      "<!doctype html>",
      "<html>",
      "<body>",
      '<textarea><meta name="omnigent-space-id" content="example"></textarea>',
      '<script/>const sample = \'<meta name="omnigent-space-id" content="sp_old" />\';</script>',
      "<template><script>",
      'const tricky = \'</template><meta name="omnigent-space-id" content="sp_example">\';',
      "</script></template>",
      '<template><template><meta name="omnigent-space-id" content="tmpl_id" /></template></template>',
      "</body>",
      "</html>",
    ].join("\n");

    expect(readHtmlSpaceId(html)).toBeNull();

    const written = writeHtmlSpaceId(html, "sp_real");
    expect(readHtmlSpaceId(written)).toBe("sp_real");
    expect(written).toContain(
      '<textarea><meta name="omnigent-space-id" content="example"></textarea>',
    );
    expect(written).toContain(
      '<script/>const sample = \'<meta name="omnigent-space-id" content="sp_old" />\';</script>',
    );
    expect(written).toContain(
      'const tricky = \'</template><meta name="omnigent-space-id" content="sp_example">\';',
    );
    expect(written).toContain(
      '<template><template><meta name="omnigent-space-id" content="tmpl_id" /></template></template>',
    );
    expect(htmlMatchesPublishedSpace(html, written)).toBe(true);
    // Changing either script literal is still detected as an unpublished edit.
    expect(htmlMatchesPublishedSpace(html.replace("sp_old", "sp_changed"), written)).toBe(false);
    expect(htmlMatchesPublishedSpace(html.replace("sp_example", "sp_changed"), written)).toBe(
      false,
    );

    // HTML5 escaped/double-escaped script state (`<!--<script>...</script>` inside a script body).
    const doubleEscaped = [
      '<html><head><meta name="omnigent-space-id" content="sp_old" />',
      "<script><!--<script>",
      'const sample = \'</script><meta name="omnigent-space-id" content="example" />\';',
      "</script></head><body></body></html>",
    ].join("\n");
    const rewritten = writeHtmlSpaceId(doubleEscaped, "sp_new");
    expect(readHtmlSpaceId(rewritten)).toBe("sp_new");
    expect(rewritten).toContain(
      'const sample = \'</script><meta name="omnigent-space-id" content="example" />\';',
    );
    expect(htmlMatchesPublishedSpace(doubleEscaped, rewritten)).toBe(true);
    expect(htmlMatchesPublishedSpace(doubleEscaped.replace("example", "changed"), rewritten)).toBe(
      false,
    );
  });

  it("derives Space names from manifest, then title, then file stem", () => {
    const html = "<html><head><title>  Q4   Summary  </title></head><body></body></html>";
    expect(deriveHtmlSpaceName(html, "reports/q4.html", "Board Name")).toBe("Board Name");
    expect(deriveHtmlSpaceName(html, "reports/q4.html")).toBe("Q4 Summary");
    expect(deriveHtmlSpaceName("<p>No title</p>", "reports/weekly-metrics.HTML")).toBe(
      "weekly-metrics",
    );
    expect(deriveHtmlSpaceName("<p>No title</p>", ".html")).toBe("Untitled space");
  });

  it("detects Space SDK usage only in executable JS references or manifest tags, not strings, comments, or inert scripts", () => {
    expect(htmlUsesSpaceSdk("<p>Mentioning window.omnigent in docs prose</p>")).toBe(false);
    expect(
      htmlUsesSpaceSdk('<script type="application/json">{"hint":"window.omnigent"}</script>'),
    ).toBe(false);
    expect(
      htmlUsesSpaceSdk('<script type="text/x-example">window.omnigent.connect()</script>'),
    ).toBe(false);
    expect(
      htmlUsesSpaceSdk('<script>document.body.textContent = "window.omnigent";</script>'),
    ).toBe(false);
    expect(
      htmlUsesSpaceSdk(
        "<script>// window.omnigent.connect()\n/* omnigent.connect() */\nconst msg = `window.omnigent`;</script>",
      ),
    ).toBe(false);
    expect(
      htmlUsesSpaceSdk("<script>const re = /window.omnigent/g; const s = a / b;</script>"),
    ).toBe(false);
    expect(
      htmlUsesSpaceSdk(
        '<script type="module">const quote = /"/; const space = await window.omnigent.connect();</script>',
      ),
    ).toBe(true);
    expect(
      htmlUsesSpaceSdk(
        "<script>async function init(){ await window.omnigent.connect(); }</script>",
      ),
    ).toBe(true);
    expect(
      htmlUsesSpaceSdk('<script type="module">const c = await window.omnigent.connect();</script>'),
    ).toBe(true);
    expect(
      htmlUsesSpaceSdk(
        '<script type="application/json" id="omnigent-space-manifest">{"capabilities":[]}</script>',
      ),
    ).toBe(true);
  });

  it("parses valid omnigent-space-manifest JSON and reports invalid manifests", () => {
    const valid = `<!doctype html><html><head>
      <script type="application/json" id="omnigent-space-manifest">
      {
        "name": "Todos",
        "capabilities": ["data.read", "data.write"],
        "collections": { "items": { "type": "object", "properties": { "title": { "type": "string" } } } },
        "collection_scopes": { "items": "shared" },
        "collection_defaults": { "items": [{ "id": "i1", "value": { "title": "First" } }] }
      }
      </script>
    </head><body></body></html>`;
    const parsed = readHtmlSpaceManifest(valid);
    expect(parsed.error).toBeNull();
    expect(parsed.manifest).toEqual({
      name: "Todos",
      capabilities: ["data.read", "data.write"],
      collections: { items: { type: "object", properties: { title: { type: "string" } } } },
      collection_scopes: { items: "shared" },
      collection_defaults: { items: [{ id: "i1", value: { title: "First" } }] },
    });

    const brokenJson =
      '<script type="application/json" id="omnigent-space-manifest">{not json</script>';
    expect(readHtmlSpaceManifest(brokenJson).error).toMatch(/invalid JSON/i);

    const unknownCap =
      '<script type="application/json" id="omnigent-space-manifest">{"capabilities":["shell.exec"]}</script>';
    expect(readHtmlSpaceManifest(unknownCap).error).toMatch(/Unknown manifest capability/);
  });
});
