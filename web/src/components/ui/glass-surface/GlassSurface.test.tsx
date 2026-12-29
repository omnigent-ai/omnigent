import { render } from "@testing-library/react";
import { expect, it } from "vitest";

import GlassSurface from "./GlassSurface";

it("skips the displacement map on frosted glass and builds it when refraction turns on", () => {
  const { container, rerender } = render(<GlassSurface refraction={false} />);
  expect(container.querySelector(".glass-surface--fallback")).toBeInTheDocument();
  expect(container.querySelector("feImage[href]")).toBeNull();

  const map = () => container.querySelector("feImage")?.getAttribute("href");
  rerender(<GlassSurface refraction />);
  const first = map();
  expect(first).toMatch(/^data:image\/svg/);

  rerender(<GlassSurface refraction={false} blur={8} />);
  expect(map()).toBe(first);
  rerender(<GlassSurface refraction blur={8} />);
  expect(map()).toMatch(/^data:image\/svg/);
  expect(map()).not.toBe(first);
});
