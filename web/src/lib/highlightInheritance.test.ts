import { afterEach, describe, expect, it, vi } from "vitest";

// The probe result is cached per page load, so each test loads a fresh module.
async function loadProbe() {
  vi.resetModules();
  return (await import("./highlightInheritance")).markMissingHighlightInheritance;
}

// jsdom has no highlight inheritance, so an inheriting engine is simulated by
// reporting the probe color on the child for the listed pseudo-elements.
function reportInherited(pseudos: string[]) {
  return vi.spyOn(window, "getComputedStyle").mockImplementation(
    (_element, pseudo) =>
      ({
        backgroundColor: pseudos.includes(pseudo ?? "") ? "rgb(1, 2, 3)" : "rgba(0, 0, 0, 0)",
      }) as CSSStyleDeclaration,
  );
}

afterEach(() => {
  vi.restoreAllMocks();
  delete document.documentElement.dataset.noHighlightInheritance;
});

describe("markMissingHighlightInheritance", () => {
  it("marks the root in an engine without highlight inheritance", async () => {
    reportInherited([]);
    const markMissingHighlightInheritance = await loadProbe();

    markMissingHighlightInheritance(document.documentElement);

    expect(document.documentElement.dataset.noHighlightInheritance).toBe("true");
  });

  it("leaves the root unmarked when ::selection and ::highlight() both inherit", async () => {
    reportInherited(["::selection", "::highlight(highlight-inheritance-probe)"]);
    const markMissingHighlightInheritance = await loadProbe();

    markMissingHighlightInheritance(document.documentElement);

    expect(document.documentElement).not.toHaveAttribute("data-no-highlight-inheritance");
  });

  it.each([["::selection"], ["::highlight(highlight-inheritance-probe)"]])(
    "marks the root when only %s inherits",
    async (pseudo) => {
      reportInherited([pseudo]);
      const markMissingHighlightInheritance = await loadProbe();

      markMissingHighlightInheritance(document.documentElement);

      expect(document.documentElement.dataset.noHighlightInheritance).toBe("true");
    },
  );

  it("probes once per page load and removes its probe nodes", async () => {
    const getComputedStyle = reportInherited([
      "::selection",
      "::highlight(highlight-inheritance-probe)",
    ]);
    const markMissingHighlightInheritance = await loadProbe();
    const embedRoot = document.body.appendChild(document.createElement("div"));

    markMissingHighlightInheritance(document.documentElement);
    markMissingHighlightInheritance(embedRoot);

    // One probe reads both pseudo-elements once; the second root reuses the result.
    expect(getComputedStyle).toHaveBeenCalledTimes(2);
    expect(embedRoot).not.toHaveAttribute("data-no-highlight-inheritance");
    expect(document.querySelector(".highlight-inheritance-probe")).toBeNull();
    expect(
      [...document.querySelectorAll("style")].some((style) =>
        style.textContent?.includes("highlight-inheritance-probe"),
      ),
    ).toBe(false);
    embedRoot.remove();
  });
});
