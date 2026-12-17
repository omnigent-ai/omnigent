import { render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import {
  BRAND_HARNESSES,
  HARNESS_BRAND_COLORS,
  HarnessBrandIcon,
  harnessDisplayName,
} from "./harnessBrand";

vi.mock("@lobehub/icons/es/ClaudeCode/components/Color", () => ({
  default: ({ size }: { size?: number }) => <svg data-brand="claude" width={size} />,
}));
vi.mock("@lobehub/icons/es/Codex/components/Color", () => ({
  default: ({ size }: { size?: number }) => <svg data-brand="codex" width={size} />,
}));
vi.mock("@lobehub/icons/es/Cursor/components/Mono", () => ({
  default: ({ size }: { size?: number }) => <svg data-brand="cursor" width={size} />,
}));

describe("harnessBrand", () => {
  it("keeps onboarding brand list scoped to local import harnesses", () => {
    expect(BRAND_HARNESSES).toEqual(["claude", "codex", "cursor"]);
  });

  it("renders the Copilot SVG glyph at the requested size", () => {
    const { container } = render(<HarnessBrandIcon harness="copilot" size={24} />);
    const svg = container.querySelector("svg");
    expect(svg).not.toBeNull();
    expect(svg?.getAttribute("width")).toBe("24");
    expect(svg?.getAttribute("height")).toBe("24");
    expect(svg?.getAttribute("viewBox")).toBe("0 0 24 24");
  });

  it("exposes display names and brand colors including Copilot", () => {
    expect(harnessDisplayName("claude")).toBe("Claude Code");
    expect(harnessDisplayName("codex")).toBe("Codex");
    expect(harnessDisplayName("cursor")).toBe("Cursor");
    expect(harnessDisplayName("copilot")).toBe("Copilot");
    expect(HARNESS_BRAND_COLORS.copilot).toMatch(/^#[0-9A-Fa-f]{6}$/);
  });
});
