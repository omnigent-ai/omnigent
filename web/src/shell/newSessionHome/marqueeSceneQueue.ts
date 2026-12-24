import { PIXEL_SCENES, type PixelScene } from "@/components/pixelAvatars";

export const MARQUEE_SCENES = PIXEL_SCENES.filter((scene) => scene.id !== "default").map(
  (scene) => scene.id,
);

export function createMarqueeSceneQueue(): () => PixelScene {
  let bag: PixelScene[] = [];
  let index = 0;
  let previousScene: PixelScene | undefined;

  return () => {
    if (index === bag.length) {
      bag = [...MARQUEE_SCENES];
      for (let slot = bag.length - 1; slot > 0; slot--) {
        const other = Math.floor(Math.random() * (slot + 1));
        [bag[slot], bag[other]] = [bag[other], bag[slot]];
      }
      if (bag.length > 1 && bag[0] === previousScene) {
        const other = 1 + Math.floor(Math.random() * (bag.length - 1));
        [bag[0], bag[other]] = [bag[other], bag[0]];
      }
      index = 0;
    }
    previousScene = bag[index++];
    return previousScene;
  };
}
