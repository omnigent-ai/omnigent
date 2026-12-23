// Guards the fallback that keeps selections and app highlights painted in engines without highlight inheritance.
import { afterEach, describe, expect, it, vi } from "vitest";

const PROBE_COLOR = "rgb(1, 2, 3)";

// The probe result is cached per page load, so each test loads a fresh module.
async function loadProbe() {
  vi.resetModules();
  return (await import("./highlightInheritance")).markMissingHighlightInheritance;
}

interface Engine {
  /** Pseudo-elements whose style a child inherits from its parent's. */
  inherited: string[];
  throws?: boolean;
}

// jsdom has no highlight inheritance, so the engine is simulated. Only the probe's child reports
// the probe color, so reading the parent it styles directly can't pass.
function simulate({ inherited, throws }: Engine) {
  return vi.spyOn(window, "getComputedStyle").mockImplementation((element, pseudo) => {
    if (throws) throw new Error("unsupported pseudo-element");
    const isProbeChild = element.parentElement?.classList.contains("highlight-inheritance-probe");
    return {
      backgroundColor:
        isProbeChild && inherited.includes(pseudo ?? "") ? PROBE_COLOR : "rgba(0, 0, 0, 0)",
    } as CSSStyleDeclaration;
  });
}

afterEach(() => {
  vi.restoreAllMocks();
  delete document.documentElement.dataset.noHighlightInheritance;
});

describe("markMissingHighlightInheritance", () => {
  const both = ["::selection", "::highlight(highlight-inheritance-probe)"];

  it.each<[string, Engine, boolean]>([
    ["no highlight inheritance", { inherited: [] }, true],
    ["inheritance for ::selection only", { inherited: ["::selection"] }, true],
    ["inheritance for ::highlight() only", { inherited: [both[1]] }, true],
    ["full highlight inheritance", { inherited: both }, false],
    ["a probe that throws", { inherited: both, throws: true }, true],
  ])("with %s, marks the root: %s", async (_name, engine, marked) => {
    simulate(engine);
    const markMissingHighlightInheritance = await loadProbe();

    markMissingHighlightInheritance(document.documentElement);

    expect(document.documentElement.hasAttribute("data-no-highlight-inheritance")).toBe(marked);
  });

  it("probes the engine once per page load and removes its probe nodes", async () => {
    const getComputedStyle = simulate({ inherited: both });
    const markMissingHighlightInheritance = await loadProbe();
    const embedRoot = document.body.appendChild(document.createElement("div"));
    try {
      markMissingHighlightInheritance(document.documentElement);
      markMissingHighlightInheritance(embedRoot);

      expect(getComputedStyle).toHaveBeenCalledTimes(both.length);
      expect(embedRoot).not.toHaveAttribute("data-no-highlight-inheritance");
      expect(document.querySelector(".highlight-inheritance-probe")).toBeNull();
      expect(
        [...document.querySelectorAll("style")].some((style) =>
          style.textContent?.includes("highlight-inheritance-probe"),
        ),
      ).toBe(false);
    } finally {
      embedRoot.remove();
    }
  });
});
