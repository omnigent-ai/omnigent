// Image decoding for tests: jsdom loads no images, so `decode()` never gives one a size. This
// fake decodes a canvas's own data URL back to that canvas, so code compositing onto a real
// canvas paints the real content, and keeps each canvas it encodes for reading its pixels.

import { vi } from "vitest";

/** A PNG's pixel size, read from its header. */
export async function pngSize(source: Blob | string): Promise<{ width: number; height: number }> {
  const bytes =
    typeof source === "string"
      ? Uint8Array.from(atob(source.slice(source.indexOf(",") + 1)), (char) => char.charCodeAt(0))
      : new Uint8Array(await source.arrayBuffer());
  const header = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  return { width: header.getUint32(16), height: header.getUint32(20) };
}

// Each canvas by the data URL it encoded to, for decoding back.
const sources = new Map<string, HTMLCanvasElement>();

export class DecodedImage {
  src = "";
  naturalWidth = 0;
  naturalHeight = 0;

  async decode(): Promise<void> {
    const { width, height } = await pngSize(this.src);
    this.naturalWidth = width;
    this.naturalHeight = height;
  }
}

/** What a test using {@link fakeImageDecoding} can inspect. */
export interface ImageDecodingRecord {
  /** Each canvas encoded with `toBlob`, for reading its pixels. */
  encoded: HTMLCanvasElement[];
}

/** Stub `Image` with {@link DecodedImage} until `vi.unstubAllGlobals()`; see the file comment. */
export function fakeImageDecoding(): ImageDecodingRecord {
  vi.stubGlobal("Image", DecodedImage);
  sources.clear();
  const context = document.createElement("canvas").getContext("2d");
  if (!context) throw new Error("This test needs a canvas 2D context.");
  const contextPrototype = Object.getPrototypeOf(context) as CanvasRenderingContext2D;
  const record: ImageDecodingRecord = { encoded: [] };

  const toDataURL = HTMLCanvasElement.prototype.toDataURL;
  vi.spyOn(HTMLCanvasElement.prototype, "toDataURL").mockImplementation(function (
    this: HTMLCanvasElement,
    ...args: unknown[]
  ) {
    const url = (toDataURL as (...all: unknown[]) => string).apply(this, args);
    sources.set(url, this);
    return url;
  });
  const toBlob = HTMLCanvasElement.prototype.toBlob;
  vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation(function (
    this: HTMLCanvasElement,
    ...args: unknown[]
  ) {
    record.encoded.push(this);
    (toBlob as (...all: unknown[]) => void).apply(this, args);
  });
  const drawImage = contextPrototype.drawImage;
  vi.spyOn(contextPrototype, "drawImage").mockImplementation(function (
    this: CanvasRenderingContext2D,
    image: unknown,
    ...rest: unknown[]
  ) {
    if (!(image instanceof DecodedImage)) {
      (drawImage as (...all: unknown[]) => void).call(this, image, ...rest);
      return;
    }
    const source = sources.get(image.src);
    if (!source) throw new Error("Only a canvas's own data URL can be decoded in this test.");
    // Through the context's own drawImage, which takes canvas elements (unlike this one).
    (this.drawImage as (...all: unknown[]) => void).call(this, source, ...rest);
  });
  return record;
}

/** The RGBA of one pixel of `canvas`. */
export function pixelAt(canvas: HTMLCanvasElement, x: number, y: number): number[] {
  const context = canvas.getContext("2d");
  if (!context) throw new Error("This test needs a canvas 2D context.");
  return [...context.getImageData(x, y, 1, 1).data];
}
