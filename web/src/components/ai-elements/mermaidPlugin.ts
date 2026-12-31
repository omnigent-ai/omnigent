import type { DiagramPlugin, MermaidConfig } from "@streamdown/mermaid";

let upstreamPromise: Promise<DiagramPlugin> | null = null;

const loadUpstream = (): Promise<DiagramPlugin> => {
  upstreamPromise ??= (async () => {
    try {
      return (await import("@streamdown/mermaid")).mermaid;
    } catch (error) {
      upstreamPromise = null;
      throw error;
    }
  })();
  return upstreamPromise;
};

export async function preloadMermaid(): Promise<void> {
  try {
    await loadUpstream();
  } catch {
    return;
  }
}

export const mermaid: DiagramPlugin = {
  name: "mermaid",
  type: "diagram",
  language: "mermaid",
  getMermaid(config?: MermaidConfig) {
    let current = config;
    return {
      initialize(next) {
        current = next;
      },
      async render(id, source) {
        const instance = (await loadUpstream()).getMermaid(current);
        const result = await instance.render(id, source);
        // Mermaid's sanitizer emits HTML void tags such as <br> in SVG labels.
        // Serialize the sanitized DOM as XML so PNG's image decoder accepts it.
        const container = document.createElement("div");
        container.innerHTML = result.svg;
        return {
          ...result,
          svg: new XMLSerializer().serializeToString(container.firstElementChild!),
        };
      },
    };
  },
};
