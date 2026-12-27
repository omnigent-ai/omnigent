import { describe, expect, it, vi } from "vitest";
import type { DesignPage } from "./core/designPlatform";
import type { Answer } from "./desktopBridge";
import { desktopDesignPlatform } from "./desktopDesignPlatform";
import type { DesignOverlay } from "./desktopOverlay";

function fakeOverlay() {
  const request = vi.fn(async (op: string, _args?: Record<string, unknown>): Promise<Answer> => ({
    ok: true,
    result: `{"op":"${op}"}`,
  }));
  return { overlay: { request } as unknown as DesignOverlay, request };
}

const pageOf = async (overlay: DesignOverlay) =>
  (await desktopDesignPlatform(overlay).page("tab_1")) as DesignPage;

describe("desktopDesignPlatform: React", () => {
  it("asks main about React by the element's key", async () => {
    const { overlay, request } = fakeOverlay();
    const page = await pageOf(overlay);
    expect(await page.react!({ key: "e4" })).toBe('{"op":"react"}');
    expect(request).toHaveBeenLastCalledWith("react", { target: { key: "e4" } });
    await page.react!({ key: "e4" }, { brief: true });
    expect(request).toHaveBeenLastCalledWith("react", { target: { key: "e4" }, brief: true });
    await page.reactParent!("e4");
    expect(request).toHaveBeenLastCalledWith("reactParent", { key: "e4" });
    await page.elementRect!("e5");
    expect(request).toHaveBeenLastCalledWith("elementRect", { key: "e5" });
  });

  it("says nothing about React where main refuses to (an older app)", async () => {
    const { overlay, request } = fakeOverlay();
    request.mockRejectedValue(new Error("unknown design tools operation"));
    const page = await pageOf(overlay);
    expect(await page.react!({ key: "e4" })).toBe("null");
    expect(await page.reactParent!("e4")).toBe("null");
    expect(await page.elementRect!("e4")).toBe("null");
  });
});
