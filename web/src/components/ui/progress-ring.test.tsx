import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import { ProgressRing, progressRingArc } from "./progress-ring";

afterEach(cleanup);

const CIRCUMFERENCE = 2 * Math.PI * 6;
const arc = () => document.querySelector('[data-slot="progress-ring-arc"]');

describe("progressRingArc", () => {
  it("is the share of the ring's length, clamped to an empty and a full ring", () => {
    expect(progressRingArc(0, 4)).toBe(0);
    expect(progressRingArc(1, 4)).toBeCloseTo(CIRCUMFERENCE / 4);
    expect(progressRingArc(4, 4)).toBeCloseTo(CIRCUMFERENCE);
    expect(progressRingArc(9, 4)).toBeCloseTo(CIRCUMFERENCE);
    expect(progressRingArc(-1, 4)).toBe(0);
  });

  it("has no arc without a positive maximum", () => {
    expect(progressRingArc(1, 0)).toBe(0);
    expect(progressRingArc(1, Number.NaN)).toBe(0);
  });
});

describe("ProgressRing", () => {
  it("reads as a progress bar with its value, named by its label", () => {
    render(<ProgressRing value={2} max={5} aria-label="2 of 5 files viewed" />);
    const ring = screen.getByRole("progressbar", { name: "2 of 5 files viewed" });
    expect(ring).toHaveAttribute("aria-valuenow", "2");
    expect(ring).toHaveAttribute("aria-valuemax", "5");
    expect(arc()).toHaveAttribute("stroke-dasharray", `${progressRingArc(2, 5)} ${CIRCUMFERENCE}`);
  });

  it("paints no arc at zero, where a round end would still show a dot", () => {
    render(<ProgressRing value={0} max={5} aria-label="Nothing yet" />);
    expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "0");
    expect(arc()).toBeNull();
  });

  it("keeps its reported value within the maximum", () => {
    render(<ProgressRing value={7} max={5} aria-label="Overfull" />);
    expect(screen.getByRole("progressbar")).toHaveAttribute("aria-valuenow", "5");
  });
});
