import type { DiagramPlugin } from "@streamdown/mermaid";

let upstreamLoad: Promise<DiagramPlugin> | null = null;

/** Streamdown's Mermaid plugin, loaded by the first diagram; a failed load is tried again by the next. */
function loadUpstreamMermaid(): Promise<DiagramPlugin> {
  // oxlint-disable-next-line eslint-plugin-promise(prefer-await-to-then)
  upstreamLoad ??= import("@streamdown/mermaid").then(
    (module) => module.mermaid,
    (error: unknown) => {
      upstreamLoad = null;
      throw error;
    },
  );
  return upstreamLoad;
}

// Mermaid loads with the first diagram, not at startup. Rendering is already async, so a
// diagram shows Streamdown's loading state until both the code and the diagram are ready.
export const mermaid: DiagramPlugin = {
  name: "mermaid",
  type: "diagram",
  language: "mermaid",
  getMermaid(config) {
    let renderConfig = config;
    return {
      initialize(next) {
        renderConfig = next;
      },
      async render(id, source) {
        const instance = (await loadUpstreamMermaid()).getMermaid(renderConfig);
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
