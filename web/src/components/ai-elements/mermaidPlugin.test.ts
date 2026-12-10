import { beforeEach, expect, it, vi } from "vitest";

const upstream = vi.hoisted(() => ({
  getMermaid: vi.fn(),
  render: vi.fn(),
  initialize: vi.fn(),
  loads: 0,
}));

const SVG = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"></svg>';

/** A fresh copy of the plugin, whose upstream loads count in `upstream.loads`. */
async function freshPlugin(failingLoads = 0) {
  vi.resetModules();
  vi.doMock("@streamdown/mermaid", () => {
    upstream.loads += 1;
    if (upstream.loads <= failingLoads)
      throw new Error("Failed to fetch dynamically imported module");
    return { mermaid: { getMermaid: upstream.getMermaid } };
  });
  return (await import("./mermaidPlugin")).mermaid;
}

function mockUpstreamRender(svg = SVG, extra: Record<string, unknown> = {}) {
  upstream.getMermaid.mockReturnValue({ render: upstream.render, initialize: upstream.initialize });
  upstream.render.mockResolvedValue({ svg, ...extra });
}

beforeEach(() => {
  vi.clearAllMocks();
  upstream.loads = 0;
});

it("keeps sanitized HTML labels valid XML while preserving the Mermaid render contract", async () => {
  const mermaid = await freshPlugin();
  const bindFunctions = vi.fn();
  mockUpstreamRender(
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 50"><foreignObject><div><p>Client<br>Second line &amp; 日本語</p></div></foreignObject></svg>',
    { bindFunctions },
  );

  const config = { theme: "dark" } as const;
  const source = 'flowchart LR\n  A["Client<br/>Second line & 日本語"]';
  const result = await mermaid.getMermaid(config).render("diagram", source);
  expect(upstream.getMermaid).toHaveBeenCalledWith(config);
  expect(upstream.render).toHaveBeenCalledWith("diagram", source);
  expect(result).toMatchObject({ bindFunctions });

  const svg = new DOMParser().parseFromString(result.svg, "image/svg+xml");
  expect(svg.querySelector("parsererror")).toBeNull();
  expect(svg.documentElement.getAttribute("viewBox")).toBe("0 0 100 50");
  expect(svg.querySelector("br")?.namespaceURI).toBe("http://www.w3.org/1999/xhtml");
  expect(svg.querySelector("p")?.textContent).toBe("ClientSecond line & 日本語");
});

it("loads Mermaid once, for the first diagrams and every diagram after them", async () => {
  const mermaid = await freshPlugin();
  mockUpstreamRender();
  const light = mermaid.getMermaid({ theme: "default" });
  const dark = mermaid.getMermaid({ theme: "dark" });
  expect(upstream.loads).toBe(0);

  // Two diagrams start rendering before Mermaid's code has loaded.
  const first = await Promise.all([
    light.render("light", "flowchart LR\n  A --> B"),
    dark.render("dark", "flowchart LR\n  B --> C"),
  ]);
  await mermaid.getMermaid().render("later", "flowchart LR\n  C --> D");
  expect(upstream.loads).toBe(1);
  expect(upstream.getMermaid.mock.calls).toEqual([
    [{ theme: "default" }],
    [{ theme: "dark" }],
    [undefined],
  ]);
  const diagram = { svg: expect.stringContaining('viewBox="0 0 10 10"') };
  expect(first).toEqual([diagram, diagram]);
  expect(upstream.render.mock.calls.map(([id]) => id)).toEqual(["light", "dark", "later"]);
});

it("renders with the config given to initialize", async () => {
  const mermaid = await freshPlugin();
  mockUpstreamRender();
  const instance = mermaid.getMermaid({ theme: "default" });
  instance.initialize({ theme: "dark" });

  await instance.render("diagram", "flowchart LR\n  A --> B");
  expect(upstream.getMermaid).toHaveBeenCalledWith({ theme: "dark" });
});

it("fails a diagram whose code doesn't load, and tries the import again for the next", async () => {
  const mermaid = await freshPlugin(1);
  mockUpstreamRender();

  await expect(mermaid.getMermaid().render("first", "flowchart LR")).rejects.toThrow();
  await expect(mermaid.getMermaid().render("second", "flowchart LR")).resolves.toMatchObject({
    svg: expect.stringContaining("<svg"),
  });
  expect(upstream.loads).toBe(2);
});
