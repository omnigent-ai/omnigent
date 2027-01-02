import type { PixelArtwork, PixelDetail, SeededPixelIdentity } from "./types";
import atlas from "./atlas.generated.json" with { type: "json" };
import { refineSeededCells } from "./seeded-refinements";

export const PIXEL_VERSION = atlas.version;
export const PIXEL_SPECIES = Object.freeze([...atlas.species]);
export const PIXEL_COLORS = Object.freeze([...atlas.colors]);
export const PIXEL_DETAILS = Object.freeze([16, 12, 8]);
export const REPRESENTATIVE_SEEDS = Object.freeze([...atlas.representatives]);
const decoded = new Map<string | number, PixelArtwork>();

/** The byte-to-trait mapping is identical to the supplied Python generator. */
export async function createPixelIdentity(seed: string): Promise<SeededPixelIdentity> {
  const text = String(seed);
  const digest = await globalThis.crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  const h = new Uint8Array(digest);
  const speciesIndex = h[0] % atlas.species.length;
  const colorIndex = h[1] % atlas.colors.length;
  return {
    seed: text,
    species: atlas.species[speciesIndex],
    color: atlas.colors[colorIndex],
    name: `${atlas.colors[colorIndex]} ${atlas.species[speciesIndex]}`,
    variant: ((speciesIndex * 4 + (h[2] % 4)) * 4 + (h[3] % 4)) * 2 + Number(h[4] % 2 === 0),
    colors: atlas.palettes[colorIndex],
    background: atlas.backgrounds[(colorIndex + 4 + (h[5] % 5)) % atlas.colors.length],
  };
}

export function getSeededPixelArtwork(identity: SeededPixelIdentity, detail: PixelDetail = 16) {
  const level = PIXEL_DETAILS.indexOf(detail);
  if (level === -1) throw new RangeError("Pixel detail must be 16, 12 or 8.");
  const index = atlas.variants[identity.variant][level];
  const key = identity.seed === "agent-2" ? `${index}:sundae-v1` : index;
  if (!decoded.has(key)) {
    const [n, encoded] = atlas.sprites[index] as [number, string];
    let cells: string[] = [];
    for (let i = 0; i < encoded.length; i += 2) {
      cells.push(...Array(parseInt(encoded[i], 36)).fill(encoded[i + 1]));
    }
    cells = refineSeededCells(identity, detail, cells);
    const pad = Math.floor(n / 8);
    const paths: Record<string, string> = {};
    for (let y = 0; y < n; y++) {
      for (let x = 0; x < n;) {
        const role = cells[y * n + x],
          start = x;
        while (x < n && cells[y * n + x] === role) x++;
        if (role !== ".")
          paths[role] =
            (paths[role] || "") + `M${start + pad} ${y + pad}h${x - start}v1h-${x - start}Z`;
      }
    }
    decoded.set(key, { n, pad, tile: n + pad * 2, cells, paths });
  }
  return decoded.get(key)!;
}
