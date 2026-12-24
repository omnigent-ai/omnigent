// Commit-order flashes and remounts at wrap boundaries are easy to miss in a static code review.
import { Profiler } from "react";
import { act, cleanup, render } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { HomeAvatarMarquee } from "./HomeAvatarMarquee";

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it("dissolves scenes without a target-still flash and keeps the same SVGs through wrapping and pauses", async () => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval"] });
  let now = 0;
  let nextFrameId = 0;
  const frames = new Map<number, FrameRequestCallback>();
  vi.spyOn(performance, "now").mockImplementation(() => now);
  vi.spyOn(window, "requestAnimationFrame").mockImplementation((callback) => {
    const id = ++nextFrameId;
    frames.set(id, callback);
    return id;
  });
  vi.spyOn(window, "cancelAnimationFrame").mockImplementation((id) => {
    frames.delete(id);
  });
  vi.spyOn(HTMLElement.prototype, "clientWidth", "get").mockImplementation(function (
    this: HTMLElement,
  ) {
    return this.classList.contains("home-avatar-marquee") ? 320 : 0;
  });
  const observers = new Set<VisibilityObserver>();
  class VisibilityObserver {
    readonly targets = new Set<Element>();
    private readonly callback: IntersectionObserverCallback;
    constructor(callback: IntersectionObserverCallback) {
      this.callback = callback;
      observers.add(this);
    }
    observe(target: Element) {
      this.targets.add(target);
    }
    unobserve(target: Element) {
      this.targets.delete(target);
    }
    disconnect() {
      observers.delete(this);
      this.targets.clear();
    }
    emit(target: Element, visible: boolean) {
      if (this.targets.has(target)) {
        this.callback(
          [{ target, isIntersecting: visible } as IntersectionObserverEntry],
          this as unknown as IntersectionObserver,
        );
      }
    }
  }
  vi.stubGlobal("IntersectionObserver", VisibilityObserver);
  const container = document.createElement("div");
  document.body.appendChild(container);
  const changes: { from: string; to: string; display: string; paths: string[] }[] = [];
  const previousScenes = new WeakMap<SVGSVGElement, string>();
  const commit = () => {
    for (const svg of container.querySelectorAll<SVGSVGElement>("[data-pixel-avatar]")) {
      const scene = svg.dataset.marqueeScene!;
      const previous = previousScenes.get(svg);
      if (previous !== undefined && previous !== scene) {
        const foreground = svg.querySelector<SVGGElement>("[data-pixel-action]")!;
        changes.push({
          from: previous,
          to: scene,
          display: foreground.style.display,
          paths: [...foreground.querySelectorAll("path")].map((path) => path.getAttribute("d")!),
        });
      }
      previousScenes.set(svg, scene);
    }
  };
  const { unmount } = render(
    <Profiler id="marquee" onRender={commit}>
      <HomeAvatarMarquee />
    </Profiler>,
    { container },
  );
  const svgs = () => [...container.querySelectorAll<SVGSVGElement>("[data-pixel-avatar]")];
  const originalNodes = svgs();
  expect(originalNodes).toHaveLength(16);
  const expectSameNodes = () => {
    const current = svgs();
    expect(current).toHaveLength(originalNodes.length);
    current.forEach((svg, index) => expect(svg).toBe(originalNodes[index]));
  };
  const viewport = container.querySelector<HTMLDivElement>(".home-avatar-marquee")!;
  const visibility = async (visible: boolean) => {
    await act(async () => {
      for (const observer of [...observers]) observer.emit(viewport, visible);
    });
  };
  const advance = async (milliseconds: number) => {
    now += milliseconds;
    await act(async () => {
      vi.advanceTimersByTime(milliseconds);
      const pending = [...frames.values()];
      frames.clear();
      for (const callback of pending) callback(now);
    });
  };

  await visibility(true);
  expect(viewport).toHaveAttribute("data-playing", "true");
  const firstEntry = changes.find((change) => change.to !== "default")!;
  // Profiler runs after layout commits and before the renderer's passive animation effect.
  expect(firstEntry).toBeDefined();
  expect(firstEntry.display).toBe("none");
  expect(firstEntry.paths.every((path) => path === "")).toBe(true);
  await advance(0);
  await advance(700);
  expect(
    originalNodes.some((svg) =>
      [...svg.querySelectorAll("[data-action-role]")].some((path) => path.getAttribute("d")),
    ),
  ).toBe(true);

  await advance(1800);
  const departure = changes.find((change) => change.to === "default")!;
  expect(departure.display).not.toBe("none");
  expect(departure.paths.some(Boolean)).toBe(true);
  const entries = () => changes.filter((change) => change.to !== "default");
  expect(entries()).toHaveLength(1);
  await advance(719);
  expect(entries()).toHaveLength(1);
  await advance(1);
  expect(entries()).toHaveLength(2);
  expect(entries()[1].display).toBe("none");
  expect(entries()[1].paths.every((path) => path === "")).toBe(true);
  expectSameNodes();

  await advance((16 * 68 * 1000) / 13.823);
  expectSameNodes();
  const positions = () => originalNodes.map((svg) => svg.parentElement!.style.transform);
  await visibility(false);
  expect(viewport).toHaveAttribute("data-playing", "false");
  const stoppedPositions = positions();
  await advance(2000);
  expect(positions()).toEqual(stoppedPositions);
  expectSameNodes();
  await visibility(true);
  await advance(0);
  expect(positions()).toEqual(stoppedPositions);

  vi.spyOn(document, "hidden", "get").mockReturnValue(true);
  await act(async () => document.dispatchEvent(new Event("visibilitychange")));
  expect(viewport).toHaveAttribute("data-playing", "false");
  const hiddenPositions = positions();
  await advance(2000);
  expect(positions()).toEqual(hiddenPositions);
  unmount();
  await advance(1000);
  expect(container.childElementCount).toBe(0);
  expect(frames.size).toBe(0);
  expect(observers.size).toBe(0);
  container.remove();
});
