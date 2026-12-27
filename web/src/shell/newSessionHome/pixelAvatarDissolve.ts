import type { PixelAvatarDefinition } from "@/components/pixelAvatars";

export const AVATAR_DISSOLVE_MS = 650;
export const AVATAR_DISSOLVE_STEPS = 12;

// The package's public component transitions scenes, but not avatar identities.
// Keep identity changes consistent with the package's scene dissolve.
export function createAvatarDissolveFrames(from: PixelAvatarDefinition, to: PixelAvatarDefinition) {
  const tile = Math.max(from.frames[16].tile, to.frames[16].tile);
  const colors: Record<string, string> = {};
  const readPixels = (avatar: PixelAvatarDefinition, prefix: string) => {
    const art = avatar.frames[16];
    const offset = Math.floor((tile - art.tile) / 2);
    for (const [role, color] of Object.entries(avatar.colors)) colors[prefix + role] = color;
    return art.cells
      .flatMap((role, index) =>
        role === "."
          ? []
          : [
              {
                x: (index % art.n) + art.pad,
                y: Math.floor(index / art.n) + art.pad,
                role,
              },
            ],
      )
      .concat(art.overflow ?? [])
      .map((pixel) => ({
        x: pixel.x + offset,
        y: pixel.y + offset,
        role: prefix + pixel.role,
      }));
  };
  const outgoing = readPixels(from, "from_");
  const incoming = readPixels(to, "to_");

  return Array.from({ length: AVATAR_DISSOLVE_STEPS + 1 }, (_, step): PixelAvatarDefinition => {
    if (step === 0) return from;
    if (step === AVATAR_DISSOLVE_STEPS) return to;
    const progress = step / AVATAR_DISSOLVE_STEPS;
    const arriving = progress > 0.54;
    const cells = Array<string>(tile * tile).fill(".");
    if (progress < 0.46 || arriving) {
      const time = arriving ? (progress - 0.54) / 0.46 : progress / 0.46;
      for (const { x, y, role } of arriving ? incoming : outgoing) {
        const noise =
          ((Math.imul(x + 1, 374761393) ^ Math.imul(y + 1, 668265263)) >>> 0) / 4294967296;
        const local = Math.max(0, Math.min(1, (time - noise * 0.66) / 0.34));
        if (
          arriving ? local === 0 || local < noise * 0.75 : local >= 1 || local > 0.25 + noise * 0.75
        )
          continue;
        const movement = arriving ? 1 - local : local;
        const travel = Math.round(movement * Math.max(2, tile * 0.14));
        const scatter = Math.round(movement * (1 + noise * 2)) * ((x + y) % 2 ? 1 : -1);
        const px = x + scatter,
          py = y - travel;
        if (px >= 0 && px < tile && py >= 0 && py < tile) cells[py * tile + px] = role;
      }
    }
    const paths: Record<string, string> = {};
    for (let y = 0; y < tile; y++) {
      for (let x = 0; x < tile;) {
        const role = cells[y * tile + x],
          start = x;
        while (x < tile && cells[y * tile + x] === role) x++;
        if (role !== ".")
          paths[role] = (paths[role] ?? "") + `M${start} ${y}h${x - start}v1h-${x - start}Z`;
      }
    }
    const avatar = arriving ? to : from;
    return {
      ...avatar,
      colors,
      frames: {
        ...avatar.frames,
        16: { n: tile, pad: 0, tile, cells, paths, placement: avatar.frames[16].placement },
      },
    };
  });
}
