import { Client } from "@maxgraph/core";
import { beforeAll, describe, expect, it, vi } from "vitest";
import checkout from "./__fixtures__/checkout.drawio?raw";
import { MAX_DRAWIO_CELLS, MAX_DRAWIO_INFLATED_BYTES, renderDrawioPages } from "./drawioRender";

// jsdom has no SVGForeignObjectElement, so maxGraph would place labels beside the
// SVG as it does for browsers without foreignObject. Draw them as browsers do.
beforeAll(() => {
  Client.NO_FO = false;
});

const FIRST_PAGE_MODEL = `<mxGraphModel background="#fafafa"><root>
  <mxCell id="0"/>
  <mxCell id="1" parent="0"/>
  <mxCell id="start" value="&lt;b&gt;Start&lt;/b&gt;&lt;img src=x onerror=alert(1)&gt;" style="rounded=1;whiteSpace=wrap;html=1;" vertex="1" parent="1">
    <mxGeometry x="30" y="20" width="120" height="60" as="geometry"/>
  </mxCell>
  <UserObject label="Wrapped &lt;i&gt;plain&lt;/i&gt;" link="https://example.com" id="end">
    <mxCell style="ellipse;fillColor=default;" vertex="1" parent="1">
      <mxGeometry x="300" y="200" width="120" height="70" as="geometry"/>
    </mxCell>
  </UserObject>
  <mxCell id="edge" style="edgeStyle=orthogonalEdgeStyle;strokeColor=#1f4e79;" edge="1" parent="1" source="start" target="end">
    <mxGeometry relative="1" as="geometry"/>
  </mxCell>
  <mxCell id="remote" style="shape=image;image=https://example.com/pixel.png;" vertex="1" parent="1">
    <mxGeometry x="10" y="300" width="40" height="40" as="geometry"/>
  </mxCell>
  <mxCell id="group" style="group" vertex="1" parent="1">
    <mxGeometry x="200" y="300" width="100" height="60" as="geometry"/>
  </mxCell>
  <mxCell id="member" value="Member" style="rounded=0;" vertex="1" parent="group">
    <mxGeometry x="10" y="10" width="80" height="40" as="geometry"/>
  </mxCell>
</root></mxGraphModel>`;

const SECOND_PAGE_MODEL = `<mxGraphModel><root>
  <mxCell id="0"/>
  <mxCell id="1" parent="0"/>
  <mxCell id="only" value="Compressed page" style="rounded=0;" vertex="1" parent="1">
    <mxGeometry x="0" y="0" width="160" height="40" as="geometry"/>
  </mxCell>
</root></mxGraphModel>`;

/** draw.io's compressed page text: base64 of raw-deflated, URI-encoded XML. */
async function compressPage(xml: string): Promise<string> {
  const deflated = new Response(encodeURIComponent(xml)).body!.pipeThrough(
    new CompressionStream("deflate-raw"),
  );
  const bytes = new Uint8Array(await new Response(deflated).arrayBuffer());
  return btoa(String.fromCharCode(...bytes));
}

describe("renderDrawioPages", () => {
  it("draws each page, plain or compressed, as standalone SVG", async () => {
    const file = `<mxfile><diagram name="Flow" id="a">${FIRST_PAGE_MODEL}</diagram><diagram id="b">${await compressPage(SECOND_PAGE_MODEL)}</diagram></mxfile>`;

    const pages = await renderDrawioPages(file);

    expect(pages.map((page) => page.name)).toEqual(["Flow", "Page 2"]);
    const [flow, compressed] = pages.map((page) =>
      new DOMParser().parseFromString(page.svg, "image/svg+xml"),
    );
    expect(flow.documentElement.localName).toBe("svg");
    expect(flow.documentElement.getAttribute("viewBox")).toMatch(/^-?\d+ -?\d+ \d+ \d+$/);
    expect(flow.documentElement.getAttribute("style")).toBe("background:#fafafa");
    // The named `ellipse` style resolves to its shape, in the theme's default fill.
    expect(flow.querySelector("ellipse")?.getAttribute("fill")).toBe("#ffffff");
    // The edge is routed between the two shapes in its own color.
    expect(flow.querySelector('path[stroke="#1f4e79"]')).not.toBeNull();
    expect(compressed.documentElement.textContent).toContain("Compressed page");
    // Nothing remains in the app's DOM once the pages are drawn.
    expect(document.body.childElementCount).toBe(0);
  });

  it("keeps a formatted label's markup but none of its scripts or remote images", async () => {
    const [page] = await renderDrawioPages(
      `<mxfile><diagram>${FIRST_PAGE_MODEL}</diagram></mxfile>`,
    );

    expect(page.svg).toContain("<b>Start</b>");
    expect(page.svg).not.toContain("<img");
    // A label that isn't marked `html=1` is text, so its tags show as written.
    expect(page.svg).toContain("Wrapped &lt;i&gt;plain&lt;/i&gt;");
    expect(page.svg).not.toContain("example.com");
    // Neither the remote picture nor a fold icon on the group: no image is requested.
    expect(page.svg).not.toContain("<image");
    expect(page.svg).toContain("Member");
  });

  it("draws a saved file whose second page is compressed", async () => {
    const [flow, legend] = await renderDrawioPages(checkout);

    expect([flow.name, legend.name]).toEqual(["Checkout", "Legend"]);
    expect(flow.svg).toContain("<b>Cart</b>");
    // A plain label's line break survives, and its picture is embedded, not fetched.
    expect(flow.svg).toMatch(/as text<br\s*\/?>and its line breaks/);
    expect(flow.svg).toContain("data:image/svg+xml");
    expect(legend.svg).toContain("background:#fffbe6");
    expect(legend.svg).toContain("Forward path");
  });

  it("draws a file that is a bare graph model", async () => {
    const [page] = await renderDrawioPages(SECOND_PAGE_MODEL);

    expect(page.name).toBe("Page 1");
    expect(page.svg).toContain("Compressed page");
  });

  it("draws a picture stored in the file on an ordinary shape", async () => {
    // draw.io writes base64 without its marker, since `;` separates style entries.
    const [page] = await renderDrawioPages(
      model(vertex("logo", "", "rounded=1;image=data:image/png,iVBORw0KGgo=;")),
    );

    expect(page.svg).toContain('href="data:image/png;base64,iVBORw0KGgo');
  });

  it.each(["<svg xmlns='http://www.w3.org/2000/svg'/>", "not xml", "<mxfile/>"])(
    "rejects %s",
    async (content) => {
      await expect(renderDrawioPages(content)).rejects.toThrow();
    },
  );
});

const model = (cells: string) =>
  `<mxGraphModel><root><mxCell id="0"/><mxCell id="1" parent="0"/>${cells}</root></mxGraphModel>`;
const vertex = (id: string, value: string, style: string, parent = "1", inner = "") =>
  `<mxCell id="${id}" value="${value}" style="${style}" vertex="1" parent="${parent}"><mxGeometry width="120" height="60" as="geometry"/>${inner}</mxCell>`;

describe("renderDrawioPages on a hostile file", () => {
  it("draws nothing that loads from outside the file", async () => {
    const open = vi.spyOn(XMLHttpRequest.prototype, "open");
    const label =
      "&lt;img src=&quot;https://example.com/a.png&quot;&gt;&lt;p style=&quot;background-image:url(https://example.com/b.png)&quot;&gt;Kept&lt;/p&gt;&lt;a href=&quot;https://example.com/c&quot;&gt;link&lt;/a&gt;";
    const [page] = await renderDrawioPages(
      model(
        vertex("label", label, "html=1;") +
          vertex("indicator", "", "shape=label;indicatorImage=https://example.com/d.png;") +
          vertex(
            "font",
            "Text",
            "fontFamily=x&quot;&gt;&lt;img src=https://example.com/e.png&gt;;",
          ) +
          vertex("paint", "", "fillColor=url(https://example.com/f.svg#g);") +
          // maxGraph's reader would fetch an included file.
          vertex("include", "", "", "1", '<include name="https://example.com/h.xml"/>'),
      ),
    );

    expect(page.svg).toContain("Kept");
    expect(page.svg).toContain("link");
    expect(page.svg).not.toContain("example.com");
    expect(page.svg).not.toMatch(/<img|<image|url\(/);
    expect(open).not.toHaveBeenCalled();
  });

  it.each([
    ["cells that are each other's parent", vertex("a", "", "", "b") + vertex("b", "", "", "a")],
    ["a cell that is its own parent", vertex("a", "", "", "a")],
    ["something that isn't a cell", "<include name='other.xml'/>"],
    ["two cells with one id", vertex("a", "", "") + vertex("a", "", "")],
  ])("rejects %s", async (_name, cells) => {
    await expect(renderDrawioPages(model(cells))).rejects.toThrow("The page is damaged.");
  });

  it("draws around connectors that join themselves, each other or nothing", async () => {
    const edge = (id: string, source: string, target: string) =>
      `<mxCell id="${id}" edge="1" parent="1" source="${source}" target="${target}"><mxGeometry relative="1" as="geometry"/></mxCell>`;
    const [page] = await renderDrawioPages(
      model(
        vertex("box", "Box", "") +
          edge("e1", "e1", "gone") +
          edge("e2", "e3", "box") +
          edge("e3", "e2", "box"),
      ),
    );

    expect(page.svg).toContain("Box");
  });

  it("ignores sizes no drawing could have", async () => {
    const [page] = await renderDrawioPages(
      model(
        '<mxCell id="huge" vertex="1" parent="1"><mxGeometry width="1e300" height="40" as="geometry"/></mxCell>',
      ),
    );

    const svg = new DOMParser().parseFromString(page.svg, "image/svg+xml").documentElement;
    expect(Number(svg.getAttribute("width"))).toBeLessThan(100);
  });

  it("rejects a file with too many cells across its pages", async () => {
    const cells = Array.from({ length: MAX_DRAWIO_CELLS / 2 }, (_, index) =>
      vertex(`c${index}`, "", ""),
    ).join("");

    await expect(
      renderDrawioPages(
        `<mxfile><diagram>${model(cells)}</diagram><diagram>${model(cells)}</diagram></mxfile>`,
      ),
    ).rejects.toThrow("too large");
  });

  it("rejects compressed pages that together inflate past the allowance", async () => {
    // Each page is within the allowance alone; a few bytes of the file inflate to megabytes.
    const padded = await compressPage(
      `${SECOND_PAGE_MODEL}<!--${"a".repeat(MAX_DRAWIO_INFLATED_BYTES * 0.6)}-->`,
    );

    await expect(
      renderDrawioPages(
        `<mxfile><diagram>${padded}</diagram><diagram>${padded}</diagram></mxfile>`,
      ),
    ).rejects.toThrow("too large");
  });
});
