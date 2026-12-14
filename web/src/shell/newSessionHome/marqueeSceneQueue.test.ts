// Guards the marquee scene queue: no scene repeats across a shuffle boundary.
import { expect, it, vi } from "vitest";
import { createMarqueeSceneQueue, MARQUEE_SCENES } from "./marqueeSceneQueue";

// A repeat at the shuffled-bag boundary is easy to overlook during code review.
it("visits every scene once per bag without repeating across refills", () => {
  const random = vi.spyOn(Math, "random").mockReturnValue(0.999);
  try {
    const nextScene = createMarqueeSceneQueue();
    let previousScene: string | undefined;
    for (let cycle = 0; cycle < 3; cycle++) {
      const scenes = MARQUEE_SCENES.map(() => nextScene());
      expect(new Set(scenes)).toEqual(new Set(MARQUEE_SCENES));
      expect(scenes[0]).not.toBe(previousScene);
      previousScene = scenes.at(-1);
      random.mockReturnValueOnce(0);
    }
  } finally {
    random.mockRestore();
  }
});
