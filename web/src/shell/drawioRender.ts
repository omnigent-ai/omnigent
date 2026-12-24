// Draws draw.io diagrams for the file viewer. maxGraph (the successor of the
// mxGraph library draw.io is built on) lays each page out in a container the
// user never sees; the result leaves as standalone SVG text and is shown as an
// image, so no markup from the file stays in the app's DOM.
//
// ponytail: maxGraph only knows mxGraph's core shapes. draw.io's own shapes and
// stencil libraries (`shape=mxgraph.aws4.*`, `cylinder3`, `process`, ...) draw as
// plain rectangles, and placeholders, links and `light-dark()` colors are ignored.
// Upgrade path: register the missing shapes with maxGraph's shape registry.
//
// The file is untrusted, and maxGraph was written for trusted ones: its reader
// acts on more than cells and its painter writes style values into markup. So
// only a rebuilt copy of the cells reaches it, with every style value checked.

import type * as MaxGraph from "@maxgraph/core";
import type { CellStateStyle } from "@maxgraph/core";
import type DOMPurify from "dompurify";

/** A drawn page: its name in the file and standalone SVG text. */
export interface DrawioPage {
  name: string;
  svg: string;
}

/** Most XML, in bytes, a file's compressed pages may inflate to between them. */
export const MAX_DRAWIO_INFLATED_BYTES = 16 * 1024 * 1024;
// ponytail: every page is drawn up front, on the main thread, so a file is held
// to a cell count that draws in a moment. Upgrade path: draw a page when its tab opens.
/** Most cells a file's pages may hold between them. */
export const MAX_DRAWIO_CELLS = 5000;
const MAX_NESTING = 64;
const MAX_COORDINATE = 1_000_000;
const TOO_LARGE = "The diagram is too large to draw.";
const DAMAGED = "The page is damaged.";

/** What is left of a file's size allowance as its pages are read. */
interface Budget {
  bytes: number;
  cells: number;
}

const PAGE_PADDING = 8;
const BLACK = "#000000";
const WHITE = "#ffffff";

// The named styles and defaults of draw.io's standard theme, which files rely on
// (`ellipse;whiteSpace=wrap`) without spelling them out.
const DEFAULT_VERTEX_STYLE: CellStateStyle = {
  // A label draws as a rectangle, with the cell's `image` when it has one.
  shape: "label",
  perimeter: "rectanglePerimeter",
  fontSize: 12,
  fontFamily: "Helvetica",
  fontColor: BLACK,
  align: "center",
  verticalAlign: "middle",
  fillColor: WHITE,
  strokeColor: BLACK,
};
const DEFAULT_EDGE_STYLE: CellStateStyle = {
  shape: "connector",
  endArrow: "classic",
  fontSize: 11,
  fontFamily: "Helvetica",
  fontColor: BLACK,
  align: "center",
  verticalAlign: "middle",
  rounded: true,
  strokeColor: BLACK,
  labelBackgroundColor: WHITE,
};
const TEXT_STYLE: CellStateStyle = {
  fillColor: "none",
  gradientColor: "none",
  strokeColor: "none",
  align: "left",
  verticalAlign: "top",
};
const LABEL_STYLE: CellStateStyle = {
  fontStyle: 1,
  align: "left",
  verticalAlign: "middle",
  spacing: 2,
  spacingLeft: 52,
  imageWidth: 42,
  imageHeight: 42,
  rounded: true,
};
const IMAGE_STYLE: CellStateStyle = {
  shape: "image",
  labelBackgroundColor: WHITE,
  verticalAlign: "top",
  verticalLabelPosition: "bottom",
};
const NAMED_STYLES: Record<string, CellStateStyle> = {
  text: TEXT_STYLE,
  edgeLabel: { ...TEXT_STYLE, labelBackgroundColor: WHITE, fontSize: 11 },
  label: LABEL_STYLE,
  icon: {
    ...LABEL_STYLE,
    align: "center",
    imageAlign: "center",
    verticalLabelPosition: "bottom",
    verticalAlign: "top",
    labelBackgroundColor: WHITE,
    spacing: 0,
    spacingLeft: 0,
    spacingTop: 6,
    fontStyle: 0,
    imageWidth: 48,
    imageHeight: 48,
  },
  swimlane: { shape: "swimlane", fontSize: 12, fontStyle: 1, startSize: 23 },
  group: { verticalAlign: "top", fillColor: "none", strokeColor: "none", gradientColor: "none" },
  ellipse: { shape: "ellipse", perimeter: "ellipsePerimeter" },
  rhombus: { shape: "rhombus", perimeter: "rhombusPerimeter" },
  triangle: { shape: "triangle", perimeter: "trianglePerimeter" },
  line: {
    shape: "line",
    strokeWidth: 4,
    labelBackgroundColor: WHITE,
    verticalAlign: "top",
    spacingTop: 8,
  },
  image: IMAGE_STYLE,
  roundImage: { ...IMAGE_STYLE, perimeter: "ellipsePerimeter" },
  rhombusImage: { ...IMAGE_STYLE, perimeter: "rhombusPerimeter" },
  arrow: { shape: "arrow", edgeStyle: "none" },
};

// What a formatted label may hold: text formatting, lists and tables. Nothing that loads.
const LABEL_MARKUP = {
  ALLOWED_TAGS:
    "b i u s strike del em strong small big sub sup br hr p div span font center blockquote pre code tt ul ol li h1 h2 h3 h4 h5 h6 table thead tbody tfoot tr td th caption".split(
      " ",
    ),
  ALLOWED_ATTR:
    "style color face size align valign colspan rowspan width height border cellpadding cellspacing bgcolor dir".split(
      " ",
    ),
};
// CSS that can fetch (`url()`, `image-set()`, `@import`) or hide that it does (escapes).
const FETCHING_CSS = /url|image|src|[\\@]/i;
// Style values are colors, numbers, names and point lists; maxGraph writes them into markup as is.
const PLAIN_STYLE_VALUE = /^[\w #.,%()[\]+-]*$/;
const EMBEDDED_IMAGE = /^data:image\/(?:png|jpe?g|gif|webp|bmp|svg\+xml),[\w%+/=.~!*()-]*$/;
const POINT_ROLES = ["sourcePoint", "targetPoint", "offset"];

/**
 * A style entry's value if it is safe to draw, else ``undefined``.
 *
 * :param key: The style key, e.g. ``"fillColor"``.
 * :param value: Its parsed value, e.g. ``"#dae8fc"``, ``2`` or ``["ellipse"]``.
 */
function safeStyleValue(key: string, value: unknown): unknown {
  // Base style names: looked up in the stylesheet, never drawn.
  if (Array.isArray(value)) return value.filter((name) => PLAIN_STYLE_VALUE.test(String(name)));
  if (typeof value !== "string") return value;
  // "default" is the theme's color.
  if (value === "default") return undefined;
  if (key === "image" || key === "indicatorImage") {
    // Only a picture inside the file: one elsewhere would be requested while drawing.
    if (!EMBEDDED_IMAGE.test(value)) return undefined;
    // draw.io leaves `;base64` out, as `;` separates style entries; URI-encoded SVG has none.
    return value.startsWith("data:image/svg+xml,%3C") ? value : value.replace(",", ";base64,");
  }
  return PLAIN_STYLE_VALUE.test(value) && !/url\s*\(/i.test(value) ? value : undefined;
}

function copyNumbers(from: Element, to: Element): void {
  for (const name of ["x", "y", "width", "height"]) {
    const value = Number(from.getAttribute(name) ?? NaN);
    if (Math.abs(value) <= MAX_COORDINATE) to.setAttribute(name, String(value));
  }
}

function copyPoint(from: Element, role: string | null): Element {
  const point = from.ownerDocument.createElement("mxPoint");
  copyNumbers(from, point);
  if (role) point.setAttribute("as", role);
  return point;
}

function copyGeometry(from: Element): Element {
  const geometry = from.ownerDocument.createElement("mxGeometry");
  copyNumbers(from, geometry);
  geometry.setAttribute("as", "geometry");
  if (from.getAttribute("relative") === "1") geometry.setAttribute("relative", "1");
  for (const child of from.children) {
    const role = child.getAttribute("as");
    if (child.localName === "mxPoint" && role && POINT_ROLES.includes(role)) {
      geometry.append(copyPoint(child, role));
    } else if (child.localName === "Array" && role === "points") {
      const points = from.ownerDocument.createElement("Array");
      points.setAttribute("as", "points");
      for (const point of child.children) {
        if (point.localName === "mxPoint") points.append(copyPoint(point, null));
      }
      geometry.append(points);
    }
  }
  return geometry;
}

/**
 * A page's cells rebuilt from the parts a drawing needs, as model XML.
 *
 * :param root: The page's ``<root>`` element.
 * :param budget: The file's remaining allowance; its cell count is spent here.
 * :raises Error: When the page holds something other than cells, its cells nest in
 *   a loop or too deeply, or the file has too many.
 */
function copyCells(root: Element, budget: Budget): string {
  const copy = root.ownerDocument.createElement("root");
  const parents = new Map<string, string | null>();
  for (const child of root.children) {
    // draw.io wraps a cell that carries metadata in an element holding its id and label.
    const wrapped = child.localName === "UserObject" || child.localName === "object";
    const cell = wrapped
      ? Array.from(child.children).find((each) => each.localName === "mxCell")
      : child.localName === "mxCell" && child;
    const id = child.getAttribute("id");
    if (!cell || !id || parents.has(id)) throw new Error(DAMAGED);
    if (--budget.cells < 0) throw new Error(TOO_LARGE);
    const cellCopy = root.ownerDocument.createElement("mxCell");
    for (const name of [
      "style",
      "parent",
      "source",
      "target",
      "vertex",
      "edge",
      "connectable",
      "visible",
      "collapsed",
    ]) {
      const value = cell.getAttribute(name);
      if (value !== null) cellCopy.setAttribute(name, value);
    }
    cellCopy.setAttribute("id", id);
    cellCopy.setAttribute("value", child.getAttribute(wrapped ? "label" : "value") ?? "");
    const geometry = Array.from(cell.children).find((each) => each.localName === "mxGeometry");
    if (geometry) cellCopy.append(copyGeometry(geometry));
    copy.append(cellCopy);
    parents.set(id, cell.getAttribute("parent"));
  }
  // maxGraph follows parents without end, so a loop would hang the tab.
  for (const start of parents.keys()) {
    let depth = 0;
    for (let id: string | null | undefined = start; id; id = parents.get(id)) {
      if (++depth > MAX_NESTING) throw new Error(DAMAGED);
    }
  }
  return `<mxGraphModel>${new XMLSerializer().serializeToString(copy)}</mxGraphModel>`;
}

/**
 * One page's cells as model XML, and the page color the file names, if any.
 * A page holds either an `<mxGraphModel>` element or draw.io's compressed text:
 * base64 of raw-deflated, URI-encoded XML.
 */
async function readPage(
  page: Element,
  budget: Budget,
): Promise<{ rootXml: string; background: string }> {
  let model: Element | null =
    page.localName === "mxGraphModel" ? page : page.querySelector("mxGraphModel");
  if (!model) {
    const compressed = Uint8Array.from(atob((page.textContent ?? "").trim()), (char) =>
      char.charCodeAt(0),
    );
    const capped = new TransformStream<Uint8Array, Uint8Array>({
      transform(chunk, controller) {
        budget.bytes -= chunk.length;
        if (budget.bytes < 0) controller.error(new Error(TOO_LARGE));
        else controller.enqueue(chunk);
      },
    });
    const inflated = new Response(compressed)
      .body!.pipeThrough(new DecompressionStream("deflate-raw"))
      .pipeThrough(capped);
    const xml = decodeURIComponent(await new Response(inflated).text());
    model = new DOMParser().parseFromString(xml, "text/xml").querySelector("mxGraphModel");
  }
  const root = model?.querySelector("root");
  if (!root) throw new Error("The page has no diagram.");
  // Only the cells: the model's own attributes are editor state (grid, page size).
  return { rootXml: copyCells(root, budget), background: model?.getAttribute("background") ?? "" };
}

/**
 * Draw one page as standalone SVG text.
 *
 * :param maxgraph: The lazily loaded maxGraph module.
 * :param sanitize: Cleans a formatted label's markup, from {@link labelSanitizer}.
 * :param rootXml: The page's cells, from {@link readPage}.
 * :param background: The page's color, e.g. ``"#fafafa"``; anything else draws white.
 */
function drawPage(
  { Graph, ModelXmlSerializer, stringUtils }: typeof MaxGraph,
  sanitize: (label: string) => string,
  rootXml: string,
  background: string,
): string {
  // Labels are measured by the browser, so the graph needs a laid-out container.
  const container = document.createElement("div");
  container.style.cssText = "position:fixed;left:-99999px;top:0;visibility:hidden";
  document.body.append(container);
  // No plugins: nothing in the drawn image is interactive.
  const graph = new Graph(container, undefined, []);
  try {
    graph.setEnabled(false);
    // Nothing collapses in a picture, and the fold icons would be fetched from the app's origin.
    graph.options.foldingEnabled = false;
    const stylesheet = graph.getStylesheet();
    stylesheet.putDefaultVertexStyle(DEFAULT_VERTEX_STYLE);
    stylesheet.putDefaultEdgeStyle(DEFAULT_EDGE_STYLE);
    for (const [name, style] of Object.entries(NAMED_STYLES)) {
      stylesheet.putCellStyle(name, style);
    }
    // Every label draws as HTML, the only form that wraps. A formatted label
    // (`html=1`) is the file's own markup and is sanitized; the rest is plain text.
    graph.setHtmlLabels(true);
    graph.convertValueToString = (cell) => {
      const label = String(cell.getValue() ?? "");
      return (graph.getCurrentCellStyle(cell) as Record<string, unknown>).html === 1
        ? sanitize(label)
        : // Line breaks stay as they are: maxGraph turns them into <br>.
          stringUtils.htmlEntities(label, false);
    };
    const model = graph.getDataModel();
    graph.batchUpdate(() => {
      new ModelXmlSerializer(model).import(rootXml);
      for (const cell of Object.values(model.cells ?? {})) {
        const kept = Object.entries(cell.getStyle())
          .map(([key, value]) => [key, safeStyleValue(key, value)])
          .filter(([, value]) => value !== undefined);
        cell.setStyle(Object.fromEntries(kept));
      }
    });

    const bounds = graph.getGraphBounds();
    const width = Math.ceil(bounds.width) + 2 * PAGE_PADDING;
    const height = Math.ceil(bounds.height) + 2 * PAGE_PADDING;
    const svg = container.querySelector("svg");
    if (!svg) throw new Error("The diagram could not be drawn.");
    svg.setAttribute(
      "viewBox",
      `${Math.floor(bounds.x) - PAGE_PADDING} ${Math.floor(bounds.y) - PAGE_PADDING} ${width} ${height}`,
    );
    svg.setAttribute("width", String(width));
    svg.setAttribute("height", String(height));
    // draw.io draws on a white page unless the file names a color; the default
    // black strokes would vanish on a dark theme otherwise.
    svg.setAttribute(
      "style",
      `background:${/^#[0-9a-f]{3,8}$/i.test(background) ? background : WHITE}`,
    );
    return new XMLSerializer().serializeToString(svg);
  } finally {
    graph.destroy();
    container.remove();
  }
}

/**
 * A cleaner for formatted labels, on its own DOMPurify so its hook stays out of the app's.
 *
 * :param purify: The lazily loaded DOMPurify module.
 */
function labelSanitizer(purify: typeof DOMPurify): (label: string) => string {
  const own = purify(window);
  own.addHook("uponSanitizeAttribute", (_node, attribute) => {
    if (attribute.attrName === "style" && FETCHING_CSS.test(attribute.attrValue)) {
      attribute.keepAttr = false;
    }
  });
  return (label) => own.sanitize(label, LABEL_MARKUP);
}

/**
 * Draw every page of a draw.io file.
 *
 * :param content: The file's text, e.g. ``"<mxfile><diagram name=\"Page-1\">...</diagram></mxfile>"``.
 * :returns: One entry per page, in file order.
 * :raises Error: When the text isn't a draw.io file, a page can't be read, or the file is too large.
 */
export async function renderDrawioPages(content: string): Promise<DrawioPage[]> {
  const file = new DOMParser().parseFromString(content, "text/xml").documentElement;
  if (file.localName !== "mxGraphModel" && file.localName !== "mxfile") {
    throw new Error("This is not a draw.io diagram.");
  }
  const pages =
    file.localName === "mxGraphModel" ? [file] : Array.from(file.querySelectorAll("diagram"));
  if (pages.length === 0) throw new Error("The file has no pages.");
  const budget = { bytes: MAX_DRAWIO_INFLATED_BYTES, cells: MAX_DRAWIO_CELLS };
  const [maxgraph, { default: purify }, models] = await Promise.all([
    import("@maxgraph/core"),
    import("dompurify"),
    Promise.all(pages.map((page) => readPage(page, budget))),
  ]);
  const sanitize = labelSanitizer(purify);
  return pages.map((page, index) => ({
    name: page.getAttribute("name") || `Page ${index + 1}`,
    svg: drawPage(maxgraph, sanitize, models[index].rootXml, models[index].background),
  }));
}
