import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { FileContentResponse } from "@/hooks/useFileContent";

// ── Mocks ───────────────────────────────────────────────────────────────────
//
// jsdom has no WebGL, so three.js and its loaders are stubbed. The stubs are
// configurable per test via module-level state so we can drive: which loader
// parses (asserting MIME-selected loader), an empty/degenerate result, a parse
// throw, a post-renderer failure, and a rejected blob read. The renderer stub
// records forceContextLoss/dispose so teardown can be asserted.

interface LoaderBehavior {
  // What the active loader's parse should do.
  mode: "valid" | "empty" | "nan" | "throw";
  // If set, the TrackballControls constructor throws AFTER the renderer is created,
  // exercising the partial-init failure/teardown path.
  trackballThrows: boolean;
  // If set, the parsed object carries a mesh whose material references textures
  // (as a textured 3MF does), so teardown's texture disposal can be asserted.
  texturedMaterial: boolean;
  // Hold the GLTFLoader callback so unmount-before-parse completion is testable.
  deferGltf: boolean;
  // Reuse one texture in multiple material slots to verify deduplicated teardown.
  duplicateTexture: boolean;
}

const behavior: LoaderBehavior = {
  mode: "valid",
  trackballThrows: false,
  texturedMaterial: false,
  deferGltf: false,
  duplicateTexture: false,
};

// Textures the textured-material mesh references; disposed flags are asserted
// by the teardown test to prove the material's textures are freed, not leaked.
interface TextureRecord {
  isTexture: true;
  disposed: boolean;
  disposeCalls: number;
  closed: boolean;
  source: { data: { close: () => void } };
  dispose: () => void;
}
function makeTextureRecord(): TextureRecord {
  const rec: TextureRecord = {
    isTexture: true,
    disposed: false,
    disposeCalls: 0,
    closed: false,
    source: { data: { close: () => {} } },
    dispose: () => {},
  };
  rec.source.data.close = () => {
    rec.closed = true;
  };
  rec.dispose = () => {
    rec.disposed = true;
    rec.disposeCalls += 1;
  };
  return rec;
}
const materialTextures: { map: TextureRecord; normalMap: TextureRecord } = {
  map: makeTextureRecord(),
  normalMap: makeTextureRecord(),
};

// Records so tests can assert which loader ran and that teardown happened.
const parseCalls: string[] = [];
let pendingGltfLoad: (() => void) | null = null;
interface RendererRecord {
  disposed: boolean;
  contextLost: boolean;
  // Constructor `alpha` and the last clear alpha: together they decide whether
  // the canvas paints its own background or lets the pane show through.
  alpha?: boolean;
  clearAlpha?: number;
  statusAtFirstRender?: boolean;
}
let lastRenderer: RendererRecord | null = null;
// The scene's `background`, which three.js paints over the clear color when set.
let lastScene: { background: unknown; children: unknown[] } | null = null;

// The mesh's material, exposed so theme tests can assert its color. Set when
// the STL loader runs (the only format that builds its own material).
let lastMaterial: { color: number } | null = null;
let lastParsedObject: { rotation: { x: number } } | null = null;
let rotationAtBounds: number | null = null;
interface ControlsRecord {
  kind: "orbit" | "trackball";
  instance: { rotateSpeed: number };
  camera: unknown;
  element: HTMLElement;
  cameraPositionOnConstruction: { x: number; y: number; z: number };
  handleResizeCalls: number;
  updateCalls: number;
  disposeCalls: number;
}
let lastControls: ControlsRecord | null = null;
let lastCamera: {
  children: unknown[];
  position: { x: number; y: number; z: number };
} | null = null;
let lastKeyTarget: { parent: unknown; position: { x: number; y: number; z: number } } | null = null;
let resizeControls: (() => void) | null = null;
const resizeCallOrder: string[] = [];
let rotationWrites = 0;

function makeRotation() {
  let x = 0;
  return Object.defineProperty({}, "x", {
    get: () => x,
    set: (value: number) => {
      x = value;
      rotationWrites += 1;
    },
  }) as { x: number };
}

function parsedRotation(): number | null {
  return lastParsedObject?.rotation.x ?? null;
}

function makeParsedObject() {
  // A textured mesh mirrors what a 3MF loader yields: a material whose slots
  // (map, normalMap) hold Texture instances. disposeObject must free those, so
  // dispose() flips the shared records the teardown test asserts.
  const child = behavior.texturedMaterial
    ? {
        geometry: { dispose: () => {} },
        material: {
          map: materialTextures.map,
          normalMap: behavior.duplicateTexture ? materialTextures.map : materialTextures.normalMap,
          dispose: () => {},
        },
      }
    : { geometry: null, material: null };
  // Object3D stand-in. Box3.setFromObject reads boxSpec to decide bounds.
  return {
    boxSpec:
      behavior.mode === "empty"
        ? { empty: true, nan: false }
        : behavior.mode === "nan"
          ? { empty: false, nan: true }
          : { empty: false, nan: false },
    position: { sub: () => {} },
    rotation: makeRotation(),
    traverse: (cb: (child: unknown) => void) => cb(child),
  };
}

function loaderStub(name: string) {
  return class {
    parse() {
      parseCalls.push(name);
      if (behavior.mode === "throw") throw new Error("malformed model");
      return makeParsedObject();
    }
  };
}

vi.mock("three/examples/jsm/loaders/STLLoader.js", () => ({ STLLoader: loaderStub("stl") }));
vi.mock("three/examples/jsm/loaders/3MFLoader.js", () => ({ ThreeMFLoader: loaderStub("3mf") }));
vi.mock("three/examples/jsm/loaders/OBJLoader.js", () => ({ OBJLoader: loaderStub("obj") }));
// GLTFLoader's parse is callback-based rather than sync like the loaders
// above, so its stub invokes onLoad/onError to mirror that contract.
vi.mock("three/examples/jsm/loaders/GLTFLoader.js", () => ({
  GLTFLoader: class {
    parse(
      _data: unknown,
      _path: string,
      onLoad: (gltf: { scene: unknown }) => void,
      onError: (error: unknown) => void,
    ) {
      parseCalls.push("gltf");
      if (behavior.mode === "throw") {
        onError(new Error("malformed model"));
        return;
      }
      const load = () => onLoad({ scene: makeParsedObject() });
      if (behavior.deferGltf) pendingGltfLoad = load;
      else load();
    }
  },
}));

// The real module stays for `fileContentToBlob`; only the uncapped-byte fetch
// is stubbed so large-model tests control it without a network.
const fetchWorkspaceFileBytesMock = vi.hoisted(() => vi.fn());
vi.mock("@/hooks/useFileContent", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  fetchWorkspaceFileBytes: fetchWorkspaceFileBytesMock,
}));

function controlsStub(kind: "orbit" | "trackball") {
  return class {
    rotateSpeed = 1;
    constructor(camera: unknown, element: HTMLElement) {
      if (kind === "trackball" && behavior.trackballThrows) {
        throw new Error("controls init failed");
      }
      const position = (camera as { position: { x: number; y: number; z: number } }).position;
      lastControls = {
        kind,
        instance: this,
        camera,
        element,
        cameraPositionOnConstruction: { x: position.x, y: position.y, z: position.z },
        handleResizeCalls: 0,
        updateCalls: 0,
        disposeCalls: 0,
      };
    }
    handleResize() {
      resizeCallOrder.push("controls.handleResize");
      if (lastControls) lastControls.handleResizeCalls += 1;
    }
    update() {
      if (lastControls) lastControls.updateCalls += 1;
    }
    dispose() {
      if (lastControls) lastControls.disposeCalls += 1;
    }
  };
}

vi.mock("three/examples/jsm/controls/OrbitControls.js", () => ({
  OrbitControls: controlsStub("orbit"),
}));
vi.mock("three/examples/jsm/controls/TrackballControls.js", () => ({
  TrackballControls: controlsStub("trackball"),
}));

vi.mock("three", () => {
  class Vector3 {
    x = 0;
    y = 0;
    z = 0;
    set(x: number, y: number, z: number) {
      this.x = x;
      this.y = y;
      this.z = z;
      return this;
    }
    sub() {
      return this;
    }
  }
  class Box3 {
    min = { x: 0, y: 0, z: 0 };
    max = { x: 1, y: 1, z: 1 };
    private empty = false;
    setFromObject(obj: { boxSpec?: { empty: boolean; nan: boolean } }) {
      lastParsedObject = obj as { rotation: { x: number } };
      rotationAtBounds = (obj as { rotation?: { x: number } }).rotation?.x ?? 0;
      const box = obj.boxSpec ?? { empty: false, nan: false };
      this.empty = box.empty;
      if (box.nan) this.max = { x: NaN, y: 1, z: 1 };
      return this;
    }
    isEmpty() {
      return this.empty;
    }
    getSize() {
      return { x: 1, y: 1, z: 1 };
    }
    getCenter() {
      return { x: 0, y: 0, z: 0 };
    }
  }
  class PerspectiveCamera {
    isPerspectiveCamera = true;
    fov = 45;
    aspect = 1;
    near = 0.1;
    far = 1000;
    position = new Vector3();
    children: unknown[] = [];
    constructor() {
      lastCamera = { children: this.children, position: this.position };
    }
    add(...objects: { parent?: unknown }[]) {
      for (const object of objects) {
        object.parent = this;
        this.children.push(object);
      }
    }
    updateProjectionMatrix() {}
  }
  class WebGLRenderer {
    domElement = document.createElement("canvas");
    // A shared record so tests can assert teardown without aliasing `this`.
    record: RendererRecord = { disposed: false, contextLost: false };
    constructor(opts?: { alpha?: boolean }) {
      this.record.alpha = opts?.alpha;
      lastRenderer = this.record;
    }
    setPixelRatio() {}
    setSize(width: number, height: number) {
      resizeCallOrder.push(`renderer.setSize:${width}x${height}`);
    }
    setClearColor(_color: number, alpha = 1) {
      this.record.clearAlpha = alpha;
    }
    setClearAlpha(alpha: number) {
      this.record.clearAlpha = alpha;
    }
    render() {
      // Whether the loading status was still in the DOM when the first frame drew.
      if (this.record.statusAtFirstRender === undefined) {
        this.record.statusAtFirstRender = document.querySelector('[role="status"]') !== null;
      }
    }
    dispose() {
      this.record.disposed = true;
    }
    forceContextLoss() {
      this.record.contextLost = true;
    }
  }
  class Color {
    hex: unknown;
    constructor(hex?: unknown) {
      this.hex = hex;
    }
  }
  class Scene {
    // Shared with the test so a scene background is observable after the build.
    children: unknown[] = [];
    record: { background: unknown; children: unknown[] } = {
      background: null,
      children: this.children,
    };
    constructor() {
      lastScene = this.record;
    }
    get background() {
      return this.record.background;
    }
    set background(value: unknown) {
      this.record.background = value;
    }
    add(...objects: unknown[]) {
      this.children.push(...objects);
    }
    remove() {}
  }
  class Mesh {
    geometry = null;
    material = null;
    position = new Vector3();
    rotation = makeRotation();
    traverse(cb: (c: unknown) => void) {
      cb(this);
    }
  }
  return {
    Vector3,
    Box3,
    PerspectiveCamera,
    WebGLRenderer,
    Color,
    Scene,
    Mesh,
    MeshStandardMaterial: class {
      color: { setHex: (hex: number) => void };
      constructor(opts?: { color?: number }) {
        const rec = { hex: opts?.color ?? 0 };
        this.color = {
          setHex: (hex: number) => {
            rec.hex = hex;
            if (lastMaterial) lastMaterial.color = hex;
          },
        };
        lastMaterial = { color: rec.hex };
      }
      dispose() {}
    },
    HemisphereLight: class {
      position = new Vector3();
      intensity: number;
      constructor(_sky?: number, _ground?: number, intensity = 1) {
        this.intensity = intensity;
      }
    },
    DirectionalLight: class {
      isDirectionalLight = true;
      position = new Vector3();
      intensity: number;
      parent: unknown = null;
      target = { parent: null as unknown, position: new Vector3() };
      constructor(_color?: number, intensity = 1) {
        this.intensity = intensity;
        lastKeyTarget = this.target;
      }
    },
  };
});

// Theme comes from next-themes; drive it per-test via this mutable holder,
// mirroring the mock pattern in MonacoCodeEditor.test.tsx.
const themeState: { resolvedTheme: string } = { resolvedTheme: "light" };
vi.mock("next-themes", () => ({ useTheme: () => themeState }));

import { modelViewerTheme } from "./codeViewerHelpers";
import { ModelViewer } from "./ModelViewer";

// ── Helpers ───────────────────────────────────────────────────────────────────

function makeData(overrides: Partial<FileContentResponse> = {}): FileContentResponse {
  return {
    object: "session.environment.filesystem.file_content",
    path: "part.stl",
    content_type: null,
    encoding: "base64",
    content: "AAAA",
    bytes: 4,
    truncated: false,
    ...overrides,
  };
}

function makeGlbData(overrides: Partial<FileContentResponse> = {}): FileContentResponse {
  const bytes = new Uint8Array(glbFixture());
  return makeData({
    path: "scene.glb",
    content_type: "model/gltf-binary",
    content: btoa(String.fromCharCode(...bytes)),
    bytes: bytes.byteLength,
    ...overrides,
  });
}

// Deterministic RAF. Each distinct callback runs once, on a macrotask, so the
// viewer's wait for a painted frame resolves while the render loop (which
// re-queues the same function every frame) can't spin. With `frames.manual`,
// callbacks wait in `frames.queue` until the test runs them.
const frames: { manual: boolean; queue: FrameRequestCallback[]; seen: WeakSet<object> } = {
  manual: false,
  queue: [],
  seen: new WeakSet(),
};
function runQueuedFrames(): void {
  const queued = frames.queue.splice(0);
  for (const callback of queued) callback(performance.now());
}
beforeEach(() => {
  behavior.mode = "valid";
  behavior.trackballThrows = false;
  behavior.texturedMaterial = false;
  behavior.deferGltf = false;
  behavior.duplicateTexture = false;
  materialTextures.map = makeTextureRecord();
  materialTextures.normalMap = makeTextureRecord();
  parseCalls.length = 0;
  pendingGltfLoad = null;
  lastRenderer = null;
  lastScene = null;
  lastMaterial = null;
  lastParsedObject = null;
  rotationAtBounds = null;
  lastControls = null;
  lastCamera = null;
  lastKeyTarget = null;
  resizeControls = null;
  resizeCallOrder.length = 0;
  rotationWrites = 0;
  themeState.resolvedTheme = "light";
  fetchWorkspaceFileBytesMock.mockReset();
  fetchWorkspaceFileBytesMock.mockResolvedValue(new ArrayBuffer(8));
  frames.manual = false;
  frames.queue = [];
  frames.seen = new WeakSet();
  vi.stubGlobal(
    "requestAnimationFrame",
    vi.fn((callback: FrameRequestCallback) => {
      if (frames.seen.has(callback)) return 1;
      frames.seen.add(callback);
      frames.queue.push(callback);
      if (!frames.manual) setTimeout(runQueuedFrames, 0);
      return 1;
    }),
  );
  vi.stubGlobal("cancelAnimationFrame", vi.fn());
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(callback: ResizeObserverCallback) {
        resizeControls = () => callback([], this as unknown as ResizeObserver);
      }
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

// Whether the canvas paints its own background: an opaque clear color (three.js
// defaults to opaque unless created with `alpha: true`) or a scene background.
function paintsOwnBackground(record: RendererRecord | null): boolean {
  if (!record) return true;
  return !record.alpha || (record.clearAlpha ?? 0) > 0 || lastScene?.background != null;
}

// `bg-*` classes and inline or computed backgrounds on anything ModelViewer
// renders (canvas, host, wrappers, siblings), which would cover the pane.
function backgroundsPainted(): string[] {
  const found: string[] = [];
  for (const el of document.body.querySelectorAll<HTMLElement>("*")) {
    // Variant and important forms too (`dark:bg-…`, `!bg-…`); jsdom applies no Tailwind.
    found.push(...Array.from(el.classList).filter((c) => /(^|:)!?bg-/.test(c)));
    // Inline values jsdom can't resolve (e.g. `var(--background)`) never reach the computed color.
    const inline = el.style.background || el.style.backgroundColor || el.style.backgroundImage;
    if (inline) found.push(inline);
    const color = getComputedStyle(el).backgroundColor;
    if (color && color !== "transparent" && color !== "rgba(0, 0, 0, 0)") found.push(color);
  }
  return found;
}

// ── Tests ─────────────────────────────────────────────────────────────────────

describe("ModelViewer loader selection (unified with dispatch)", () => {
  it("selects the loader by MIME when the extension is unknown", async () => {
    // A file with no recognizable extension but an OBJ content type must parse
    // through the OBJ loader — proving detection and parsing use one resolver.
    render(
      <ModelViewer
        data={makeData({ path: "blob", content_type: "model/obj" })}
        path="blob"
        conversationId="conv_1"
      />,
    );
    await waitFor(() => expect(parseCalls).toContain("obj"));
    expect(parseCalls).not.toContain("stl");
    expect(screen.queryByText(/Unable to render/)).toBeNull();
  });

  it("selects the 3MF loader by MIME when the extension is absent", async () => {
    // A file with no recognizable extension but a 3MF content type must parse
    // through the 3MF loader — proving detection and parsing use one resolver.
    render(
      <ModelViewer
        data={makeData({ path: "download", content_type: "model/3mf" })}
        path="download"
        conversationId="conv_1"
      />,
    );
    await waitFor(() => expect(parseCalls).toContain("3mf"));
    expect(parseCalls).not.toContain("stl");
    expect(screen.queryByText(/Unable to render/)).toBeNull();
  });

  it("selects the STL loader for a binary .stl (extension fallback)", async () => {
    render(
      <ModelViewer
        data={makeData({ path: "widget.stl", content_type: "application/octet-stream" })}
        path="widget.stl"
        conversationId="conv_1"
      />,
    );
    await waitFor(() => expect(parseCalls).toContain("stl"));
  });

  it("selects the GLTF loader for a .glb (extension fallback)", async () => {
    render(
      <ModelViewer
        data={makeGlbData({ content_type: "application/octet-stream" })}
        path="scene.glb"
        conversationId="conv_1"
      />,
    );
    await waitFor(() => expect(parseCalls).toContain("gltf"));
    expect(parseCalls).not.toContain("stl");
  });

  it("selects the GLTF loader for a utf-8 .gltf (extension fallback)", async () => {
    // JSON glTF arrives as utf-8 text (like ASCII OBJ); it must still reach the
    // GLTF loader rather than a binary-only path.
    render(
      <ModelViewer
        data={makeData({
          path: "scene.gltf",
          content_type: "text/plain",
          encoding: "utf-8",
          content: JSON.stringify({ asset: { version: "2.0" } }),
        })}
        path="scene.gltf"
        conversationId="conv_1"
      />,
    );
    await waitFor(() => expect(parseCalls).toContain("gltf"));
  });

  it("selects the GLTF loader by MIME when the extension is unknown", async () => {
    render(
      <ModelViewer data={makeGlbData({ path: "blob" })} path="blob" conversationId="conv_1" />,
    );
    await waitFor(() => expect(parseCalls).toContain("gltf"));
    expect(parseCalls).not.toContain("stl");
  });
});

describe("ModelViewer print orientation", () => {
  it("rotates STL once before bounds and leaves OBJ unchanged", async () => {
    const { unmount } = render(
      <ModelViewer data={makeData({ path: "part.stl" })} path="part.stl" conversationId="conv_1" />,
    );
    await waitFor(() => expect(lastRenderer).not.toBeNull());
    expect(parseCalls).toEqual(["stl"]);
    expect(parsedRotation()).toBe(-Math.PI / 2);
    expect(rotationAtBounds).toBe(-Math.PI / 2);
    expect(rotationWrites).toBe(1);
    unmount();

    rotationWrites = 0;
    parseCalls.length = 0;
    lastRenderer = null;
    lastParsedObject = null;
    rotationAtBounds = null;
    render(
      <ModelViewer data={makeData({ path: "mesh.obj" })} path="mesh.obj" conversationId="conv_1" />,
    );
    await waitFor(() => expect(lastRenderer).not.toBeNull());
    expect(parseCalls).toEqual(["obj"]);
    expect(parsedRotation()).toBe(0);
    expect(rotationAtBounds).toBe(0);
    expect(rotationWrites).toBe(0);
  });

  it("rotates 3MF once before calculating bounds", async () => {
    render(
      <ModelViewer data={makeData({ path: "part.3mf" })} path="part.3mf" conversationId="conv_1" />,
    );
    await waitFor(() => expect(lastRenderer).not.toBeNull());
    expect(parseCalls).toEqual(["3mf"]);
    expect(parsedRotation()).toBe(-Math.PI / 2);
    expect(rotationAtBounds).toBe(-Math.PI / 2);
    expect(rotationWrites).toBe(1);
  });
});

describe("ModelViewer trackball controls and headlight", () => {
  it("fits before creating trackball controls and resizes controls after the renderer", async () => {
    render(<ModelViewer data={makeData()} path="part.stl" conversationId="conv_1" />);
    const container = screen.getByLabelText("3D preview of part.stl");
    vi.spyOn(container, "getBoundingClientRect").mockReturnValue({
      x: 0,
      y: 0,
      left: 0,
      top: 0,
      right: 400,
      bottom: 900,
      width: 400,
      height: 900,
      toJSON: () => ({}),
    } as DOMRect);
    await waitFor(() => expect(lastControls).not.toBeNull());
    const controls = lastControls;
    if (!controls) throw new Error("TrackballControls were not initialized");

    expect(controls.kind).toBe("trackball");
    expect((controls.camera as { children: unknown[] }).children).toBe(lastCamera?.children);
    expect(controls.cameraPositionOnConstruction).toEqual(lastCamera?.position);
    expect(controls.cameraPositionOnConstruction).not.toEqual({ x: 0, y: 0, z: 0 });
    expect(controls.updateCalls).toBeGreaterThanOrEqual(1);
    expect(
      lastCamera?.children.some(
        (child) => (child as { isDirectionalLight?: boolean }).isDirectionalLight,
      ),
    ).toBe(true);
    expect(lastCamera?.children).toContain(lastKeyTarget);
    expect(lastKeyTarget?.parent).toBe(controls.camera);
    expect(lastKeyTarget?.position).toMatchObject({ x: 0, y: 0, z: -1 });
    expect(
      lastScene?.children.some(
        (child) => (child as { isPerspectiveCamera?: boolean }).isPerspectiveCamera,
      ),
    ).toBe(true);
    expect(lastScene?.background).toBeNull();
    expect(paintsOwnBackground(lastRenderer)).toBe(false);

    const resizeStart = resizeCallOrder.length;
    resizeControls?.();
    expect(resizeCallOrder.slice(resizeStart)).toEqual([
      "renderer.setSize:400x900",
      "controls.handleResize",
    ]);
    expect(controls.handleResizeCalls).toBe(1);
  });

  it("turns the model about once per canvas width of drag", async () => {
    render(<ModelViewer data={makeData()} path="part.stl" conversationId="conv_1" />);
    await waitFor(() => expect(lastControls).not.toBeNull());
    // TrackballControls rotate rotateSpeed radians per half canvas width.
    expect(lastControls?.instance.rotateSpeed).toBe(Math.PI);
  });

  it("disposes its controls on teardown", async () => {
    const { unmount } = render(
      <ModelViewer data={makeData()} path="part.stl" conversationId="conv_1" />,
    );
    await waitFor(() => expect(lastControls).not.toBeNull());
    const controls = lastControls;
    expect(controls?.kind).toBe("trackball");
    unmount();
    expect(controls?.disposeCalls).toBe(1);
  });
});

describe("ModelViewer error states", () => {
  it("shows the error overlay for a malformed model (parse throws)", async () => {
    behavior.mode = "throw";
    render(<ModelViewer data={makeData()} path="part.stl" conversationId="conv_1" />);
    expect(await screen.findByText(/Unable to render 3D model/)).toBeDefined();
  });

  it("shows the error overlay for an empty/degenerate model (blank scene guard)", async () => {
    // OBJLoader can return an empty group for comment-only input; the
    // bounding-box guard must route that to the error UI, not a blank canvas.
    behavior.mode = "empty";
    render(
      <ModelViewer
        data={makeData({ path: "empty.obj" })}
        path="empty.obj"
        conversationId="conv_1"
      />,
    );
    expect(await screen.findByText(/Unable to render 3D model/)).toBeDefined();
  });

  it("shows the error overlay for a model with non-finite bounds", async () => {
    behavior.mode = "nan";
    render(
      <ModelViewer data={makeData({ path: "nan.obj" })} path="nan.obj" conversationId="conv_1" />,
    );
    expect(await screen.findByText(/Unable to render 3D model/)).toBeDefined();
  });

  it("shows the error overlay when the uncapped fetch for a truncated envelope fails", async () => {
    fetchWorkspaceFileBytesMock.mockRejectedValue(new Error("404 Not Found"));
    render(
      <ModelViewer data={makeData({ truncated: true })} path="part.stl" conversationId="conv_1" />,
    );
    expect(await screen.findByText(/Unable to render 3D model/)).toBeDefined();
  });

  it("shows a specific size-limit error for models above 256 MiB", async () => {
    const error = new Error("Workspace file exceeds the 256 MiB preview limit.");
    error.name = "WorkspaceFilePreviewTooLargeError";
    fetchWorkspaceFileBytesMock.mockRejectedValue(error);

    render(
      <ModelViewer data={makeData({ truncated: true })} path="huge.glb" conversationId="conv_1" />,
    );

    expect(await screen.findByText(/256 MiB preview limit/)).toBeDefined();
    expect(screen.queryByText(/truncated by the server/)).toBeNull();
  });

  it("explains that glTF files with relative dependencies are not previewable", async () => {
    const externalGltf = JSON.stringify({
      asset: { version: "2.0" },
      buffers: [{ uri: "triangle.bin", byteLength: 44 }],
    });
    render(
      <ModelViewer
        data={makeData({
          path: "models/scene.gltf",
          encoding: "utf-8",
          content: externalGltf,
        })}
        path="models/scene.gltf"
        conversationId="conv_1"
      />,
    );

    expect(await screen.findByText(/references external files/)).toBeDefined();
    expect(screen.getByText(/download it to view/)).toBeDefined();
  });
});

describe("ModelViewer large models (past the read cap)", () => {
  it("fetches the uncapped stream and renders when the envelope is truncated", async () => {
    render(
      <ModelViewer data={makeData({ truncated: true })} path="part.stl" conversationId="conv_1" />,
    );
    await waitFor(() => expect(parseCalls).toContain("stl"));
    expect(fetchWorkspaceFileBytesMock).toHaveBeenCalledWith(
      "conv_1",
      "part.stl",
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    // The full bytes render, so neither the old truncated-model error nor the
    // generic truncation banner appears.
    expect(screen.queryByText(/too large to preview/)).toBeNull();
    expect(screen.queryByText(/too large to load fully/)).toBeNull();
    expect(screen.queryByText(/Unable to render/)).toBeNull();
  });

  it("reads the JSON envelope (not the download stream) when the file fits", async () => {
    render(<ModelViewer data={makeData()} path="part.stl" conversationId="conv_1" />);
    await waitFor(() => expect(parseCalls).toContain("stl"));
    expect(fetchWorkspaceFileBytesMock).not.toHaveBeenCalled();
  });
});

describe("ModelViewer async cleanup", () => {
  it("does not build a scene when glTF parsing finishes after unmount", async () => {
    behavior.deferGltf = true;
    const { unmount } = render(
      <ModelViewer data={makeGlbData()} path="scene.glb" conversationId="conv_1" />,
    );
    await waitFor(() => expect(pendingGltfLoad).not.toBeNull());

    unmount();
    await act(async () => {
      pendingGltfLoad?.();
      await Promise.resolve();
    });

    expect(lastRenderer).toBeNull();
  });

  it("aborts a pending uncapped fetch when unmounted", async () => {
    let fetchSignal: AbortSignal | undefined;
    fetchWorkspaceFileBytesMock.mockImplementation(
      (_conversationId: string, _path: string, options?: { signal?: AbortSignal }) => {
        fetchSignal = options?.signal;
        return new Promise<ArrayBuffer>((_resolve, reject) => {
          options?.signal?.addEventListener("abort", () => {
            reject(new DOMException("Aborted", "AbortError"));
          });
        });
      },
    );
    const { unmount } = render(
      <ModelViewer data={makeData({ truncated: true })} path="large.stl" conversationId="conv_1" />,
    );
    await waitFor(() => expect(fetchSignal).toBeDefined());

    unmount();

    expect(fetchSignal?.aborted).toBe(true);
  });

  it("aborts the previous uncapped fetch when switching model files", async () => {
    const fetchSignals: AbortSignal[] = [];
    fetchWorkspaceFileBytesMock.mockImplementation(
      (_conversationId: string, path: string, options?: { signal?: AbortSignal }) => {
        if (options?.signal) fetchSignals.push(options.signal);
        if (path === "new.stl") return Promise.resolve(new ArrayBuffer(8));
        return new Promise<ArrayBuffer>((_resolve, reject) => {
          options?.signal?.addEventListener("abort", () => {
            reject(new DOMException("Aborted", "AbortError"));
          });
        });
      },
    );
    const { rerender } = render(
      <ModelViewer data={makeData({ truncated: true })} path="old.stl" conversationId="conv_1" />,
    );
    await waitFor(() => expect(fetchSignals).toHaveLength(1));

    rerender(
      <ModelViewer
        data={makeData({ path: "new.stl", truncated: true })}
        path="new.stl"
        conversationId="conv_1"
      />,
    );

    await waitFor(() => expect(fetchSignals).toHaveLength(2));
    expect(fetchSignals[0].aborted).toBe(true);
    expect(fetchSignals[1].aborted).toBe(false);
    await waitFor(() => expect(parseCalls).toContain("stl"));
  });
});

// Guards the loading status: it covers the blank pane until the first frame,
// and every exit (error, refusal, switch) hands over without leaving it up.
describe("ModelViewer loading state", () => {
  const heldDownload = () => new Promise<ArrayBuffer>(() => {});

  it("waits for a painted frame with the status up before parsing", async () => {
    frames.manual = true;
    render(
      <ModelViewer data={makeData({ path: "part.3mf" })} path="part.3mf" conversationId="conv_1" />,
    );

    // The bytes are read, but the parse waits for the frame that paints the status.
    await waitFor(() => expect(frames.queue.length).toBeGreaterThan(0));
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });
    expect(parseCalls).toHaveLength(0);
    expect(screen.getByRole("status")).toHaveTextContent("Preparing model…");

    frames.manual = false;
    runQueuedFrames();
    await waitFor(() => expect(parseCalls).toContain("3mf"));
    await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
  });

  it("parses without waiting for a frame in a hidden tab", async () => {
    // A hidden tab runs no animation frames, so waiting for one would stall the load.
    const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    try {
      frames.manual = true;
      render(
        <ModelViewer
          data={makeData({ path: "part.3mf" })}
          path="part.3mf"
          conversationId="conv_1"
        />,
      );
      await waitFor(() => expect(parseCalls).toContain("3mf"));
    } finally {
      visibility.mockRestore();
    }
  });

  it("shows a loading status while the model is still downloading", () => {
    fetchWorkspaceFileBytesMock.mockImplementation(heldDownload);
    render(
      <ModelViewer data={makeData({ truncated: true })} path="big.stl" conversationId="conv_1" />,
    );

    expect(screen.getByLabelText("3D preview of big.stl").querySelector("canvas")).toBeNull();
    expect(screen.queryByText(/Unable to render 3D model|preview limit/)).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent("Preparing model…");
  });

  it("keeps the status up for the first frame, then clears it", async () => {
    render(<ModelViewer data={makeData()} path="part.stl" conversationId="conv_1" />);
    expect(screen.getByRole("status")).toHaveTextContent("Preparing model…");

    await waitFor(() => expect(lastRenderer?.statusAtFirstRender).toBe(true));
    await waitFor(() => expect(screen.queryByRole("status")).toBeNull());
    expect(screen.getByLabelText("3D preview of part.stl").querySelector("canvas")).not.toBeNull();
  });

  it("shows the status again when the next model starts loading", async () => {
    const { rerender } = render(
      <ModelViewer data={makeData()} path="part.stl" conversationId="conv_1" />,
    );
    await waitFor(() => expect(screen.queryByRole("status")).toBeNull());

    fetchWorkspaceFileBytesMock.mockImplementation(heldDownload);
    rerender(
      <ModelViewer
        data={makeData({ path: "next.stl", truncated: true })}
        path="next.stl"
        conversationId="conv_1"
      />,
    );

    expect(screen.getByLabelText("3D preview of next.stl").querySelector("canvas")).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent("Preparing model…");
  });

  it("does not let a switched-away load clear the next model's status", async () => {
    let finishOld: ((bytes: ArrayBuffer) => void) | undefined;
    fetchWorkspaceFileBytesMock.mockImplementation((_conversationId: string, path: string) =>
      path === "old.stl"
        ? new Promise<ArrayBuffer>((resolve) => {
            finishOld = resolve;
          })
        : heldDownload(),
    );
    const { rerender } = render(
      <ModelViewer data={makeData({ truncated: true })} path="old.stl" conversationId="conv_1" />,
    );
    await waitFor(() => expect(finishOld).toBeDefined());
    rerender(
      <ModelViewer
        data={makeData({ path: "new.stl", truncated: true })}
        path="new.stl"
        conversationId="conv_1"
      />,
    );

    // The old download lands late; it must neither draw nor end the new load's status.
    await act(async () => {
      finishOld?.(new ArrayBuffer(8));
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });
    });

    expect(screen.getByRole("status")).toHaveTextContent("Preparing model…");
    expect(lastRenderer).toBeNull();
  });

  it.each([
    [
      "a failed parse",
      () => {
        behavior.mode = "throw";
        return makeData();
      },
      "part.stl",
      /Unable to render 3D model/,
    ],
    [
      "a failed download",
      () => {
        fetchWorkspaceFileBytesMock.mockRejectedValue(new Error("404 Not Found"));
        return makeData({ truncated: true });
      },
      "part.stl",
      /Unable to render 3D model/,
    ],
    [
      "the 256 MiB limit",
      () => {
        const error = new Error("Workspace file exceeds the 256 MiB preview limit.");
        error.name = "WorkspaceFilePreviewTooLargeError";
        fetchWorkspaceFileBytesMock.mockRejectedValue(error);
        return makeData({ truncated: true });
      },
      "huge.glb",
      /256 MiB preview limit/,
    ],
    [
      "a glTF with external files",
      () =>
        makeData({
          path: "scene.gltf",
          encoding: "utf-8",
          content: JSON.stringify({
            asset: { version: "2.0" },
            buffers: [{ uri: "triangle.bin", byteLength: 44 }],
          }),
        }),
      "scene.gltf",
      /references external files/,
    ],
    [
      "a GLB with a second JSON chunk",
      () => {
        const binary = modelBinary();
        const bytes = new Uint8Array(
          glbBytes([
            jsonChunk(gltfDocument({ byteLength: binary.byteLength })),
            { type: GLB_BIN, data: binary },
            jsonChunk(gltfDocument({ byteLength: binary.byteLength })),
          ]),
        );
        return makeGlbData({
          content: btoa(String.fromCharCode(...bytes)),
          bytes: bytes.byteLength,
        });
      },
      "scene.glb",
      /Unable to render 3D model/,
    ],
    [
      "a viewer that fails to start",
      () => {
        behavior.trackballThrows = true;
        return makeData();
      },
      "part.stl",
      /Unable to render 3D model/,
    ],
  ])("replaces the status with the error for %s", async (_label, setup, path, message) => {
    render(<ModelViewer data={setup()} path={path} conversationId="conv_1" />);

    expect(await screen.findByText(message)).toBeDefined();
    expect(screen.queryByRole("status")).toBeNull();
  });
});

describe("ModelViewer error recovery (container stays mounted)", () => {
  it("recovers when props change from invalid to valid", async () => {
    // Start malformed → error overlay shown.
    behavior.mode = "throw";
    const { rerender } = render(
      <ModelViewer data={makeData()} path="bad.stl" conversationId="conv_1" />,
    );
    expect(await screen.findByText(/Unable to render 3D model/)).toBeDefined();

    // A later valid model must render — only possible if the canvas container
    // (and its ref) stayed mounted under the overlay through the error state.
    behavior.mode = "valid";
    rerender(
      <ModelViewer data={makeData({ path: "good.stl" })} path="good.stl" conversationId="conv_1" />,
    );
    await waitFor(() => expect(screen.queryByText(/Unable to render 3D model/)).toBeNull());
    // The first (failed) parse already logged "stl", so wait for the new scene itself.
    await waitFor(() => expect(lastRenderer).not.toBeNull());
  });
});

describe("ModelViewer teardown", () => {
  it("releases the renderer/WebGL context on a post-init failure (no leak)", async () => {
    // Renderer is created, then TrackballControls throws — the failure path must
    // tear down the already-created renderer (dispose + forceContextLoss)
    // rather than leaking the context until unmount.
    behavior.trackballThrows = true;
    render(<ModelViewer data={makeData()} path="part.stl" conversationId="conv_1" />);
    await waitFor(() => expect(lastRenderer).not.toBeNull());
    await waitFor(() => expect(lastRenderer?.contextLost).toBe(true));
    expect(lastRenderer?.disposed).toBe(true);
    // And the user sees the error UI.
    expect(await screen.findByText(/Unable to render 3D model/)).toBeDefined();
  });

  it("releases the renderer/WebGL context on unmount", async () => {
    const { unmount } = render(
      <ModelViewer data={makeData()} path="part.stl" conversationId="conv_1" />,
    );
    await waitFor(() => expect(lastRenderer).not.toBeNull());
    expect(lastRenderer?.contextLost).toBe(false);
    unmount();
    expect(lastRenderer?.contextLost).toBe(true);
    expect(lastRenderer?.disposed).toBe(true);
  });

  it("disposes the material's textures on unmount (no GPU texture leak)", async () => {
    // A textured 3MF's material references textures (map, normalMap). Disposing
    // only the material would leak those GPU allocations, so teardown must free
    // each texture the material holds.
    behavior.texturedMaterial = true;
    const { unmount } = render(
      <ModelViewer data={makeData({ path: "part.3mf" })} path="part.3mf" conversationId="conv_1" />,
    );
    await waitFor(() => expect(lastRenderer).not.toBeNull());
    expect(materialTextures.map.disposed).toBe(false);
    unmount();
    expect(materialTextures.map.disposed).toBe(true);
    expect(materialTextures.normalMap.disposed).toBe(true);
  });

  it("closes and disposes a shared ImageBitmap texture exactly once", async () => {
    behavior.texturedMaterial = true;
    behavior.duplicateTexture = true;
    const { unmount } = render(
      <ModelViewer data={makeData({ path: "part.3mf" })} path="part.3mf" conversationId="conv_1" />,
    );
    await waitFor(() => expect(lastRenderer).not.toBeNull());

    unmount();

    expect(materialTextures.map.closed).toBe(true);
    expect(materialTextures.map.disposeCalls).toBe(1);
  });
});

function modelBinary(): Uint8Array {
  const bytes = new Uint8Array(44);
  new Float32Array(bytes.buffer, 0, 9).set([0, 0, 0, 1, 0, 0, 0, 1, 0]);
  new Uint16Array(bytes.buffer, 36, 3).set([0, 1, 2]);
  return bytes;
}

function gltfDocument(buffer: Record<string, unknown>): Record<string, unknown> {
  return {
    asset: { version: "2.0" },
    scene: 0,
    scenes: [{ nodes: [0] }],
    nodes: [{ mesh: 0 }],
    meshes: [{ primitives: [{ attributes: { POSITION: 0 }, indices: 1 }] }],
    buffers: [buffer],
    bufferViews: [
      { buffer: 0, byteOffset: 0, byteLength: 36, target: 34962 },
      { buffer: 0, byteOffset: 36, byteLength: 6, target: 34963 },
    ],
    accessors: [
      {
        bufferView: 0,
        componentType: 5126,
        count: 3,
        type: "VEC3",
        min: [0, 0, 0],
        max: [1, 1, 0],
      },
      { bufferView: 1, componentType: 5123, count: 3, type: "SCALAR" },
    ],
  };
}

function embeddedGltfFixture(): ArrayBuffer {
  const binary = modelBinary();
  const encoded = btoa(String.fromCharCode(...binary));
  return new TextEncoder().encode(
    JSON.stringify(
      gltfDocument({
        byteLength: binary.byteLength,
        uri: `data:application/octet-stream;base64,${encoded}`,
      }),
    ),
  ).buffer;
}

const GLB_JSON = 0x4e4f534a;
const GLB_BIN = 0x004e4942;

/** Packs GLB chunks in order, padding each to 4 bytes as the spec requires. */
function glbBytes(chunks: { type: number; data: Uint8Array }[]): ArrayBuffer {
  const padded = chunks.map(({ type, data }) => {
    const bytes = new Uint8Array(Math.ceil(data.byteLength / 4) * 4).fill(
      type === GLB_JSON ? 0x20 : 0,
    );
    bytes.set(data);
    return { type, bytes };
  });
  const totalLength = 12 + padded.reduce((sum, { bytes }) => sum + 8 + bytes.byteLength, 0);
  const out = new Uint8Array(totalLength);
  const view = new DataView(out.buffer);
  view.setUint32(0, 0x46546c67, true);
  view.setUint32(4, 2, true);
  view.setUint32(8, totalLength, true);
  let offset = 12;
  for (const { type, bytes } of padded) {
    view.setUint32(offset, bytes.byteLength, true);
    view.setUint32(offset + 4, type, true);
    out.set(bytes, offset + 8);
    offset += 8 + bytes.byteLength;
  }
  return out.buffer;
}

function jsonChunk(document: unknown): { type: number; data: Uint8Array } {
  return { type: GLB_JSON, data: new TextEncoder().encode(JSON.stringify(document)) };
}

function glbFixture(): ArrayBuffer {
  const binary = modelBinary();
  return glbBytes([
    jsonChunk(gltfDocument({ byteLength: binary.byteLength })),
    { type: GLB_BIN, data: binary },
  ]);
}

/**
 * Serves data: URLs (the loader fetches embedded buffers too) and refuses any
 * other request, returning the network URLs the loader asked for.
 */
function stubNetworkFetch(): () => string[] {
  const fetchSpy = vi.spyOn(globalThis, "fetch");
  fetchSpy.mockClear().mockImplementation(async (input) => {
    const url = input instanceof Request ? input.url : String(input);
    if (!url.startsWith("data:")) throw new Error("network disabled in tests");
    const payload = atob(url.slice(url.indexOf(",") + 1));
    return new Response(Uint8Array.from(payload, (char) => char.charCodeAt(0)));
  });
  return () =>
    fetchSpy.mock.calls
      .map(([input]) => (input instanceof Request ? input.url : String(input)))
      .filter((url) => !url.startsWith("data:"));
}

describe("ModelViewer real GLTFLoader fixtures", () => {
  async function loadRealParser() {
    vi.resetModules();
    vi.doUnmock("three");
    vi.doUnmock("three/examples/jsm/loaders/GLTFLoader.js");
    const module = await import("./ModelViewer");
    return (
      module as unknown as {
        parseModel: (
          format: "gltf",
          buffer: ArrayBuffer,
          theme: ReturnType<typeof modelViewerTheme>,
        ) => Promise<{ object: { traverse: (callback: (child: unknown) => void) => void } }>;
      }
    ).parseModel;
  }

  it.each([
    ["embedded glTF", embeddedGltfFixture],
    ["binary GLB", glbFixture],
  ])("parses a minimal valid %s with the real loader", async (_label, fixture) => {
    const parseModel = await loadRealParser();
    const parsed = await parseModel("gltf", fixture(), modelViewerTheme("light"));
    let meshCount = 0;
    parsed.object.traverse((child) => {
      if ((child as { isMesh?: boolean }).isMesh) meshCount += 1;
    });
    expect(meshCount).toBe(1);
  });

  // GLTFLoader would resolve each of these against the app origin and fetch it
  // with the user's credentials; preview must refuse before the loader runs.
  // One row per branch of three's LoaderUtils.resolveURL, plus non-string uris.
  it.each([
    ["a relative buffer uri", { buffers: [{ uri: "triangle.bin", byteLength: 42 }] }],
    [
      "an absolute https buffer uri",
      { buffers: [{ uri: "https://example.com/a.bin", byteLength: 42 }] },
    ],
    ["a blob buffer uri", { buffers: [{ uri: "blob:https://example.com/1234", byteLength: 42 }] }],
    ["a data: buffer uri without a comma", { buffers: [{ uri: "data:triangle", byteLength: 42 }] }],
    ["a null buffer uri", { buffers: [{ uri: null, byteLength: 42 }] }],
    ["a numeric buffer uri", { buffers: [{ uri: 5, byteLength: 42 }] }],
    ["a null buffer entry", { buffers: [null] }],
    ["a second buffer without a uri", { extraBuffer: { byteLength: 4 } }],
    ["an image with a relative uri", { images: [{ uri: "texture.png" }] }],
    ["an image with neither uri nor bufferView", { images: [{ mimeType: "image/png" }] }],
    // Only an image a material samples reaches three's image loader.
    ["a textured material with an https image", { texturedImage: "https://example.com/t.png" }],
  ])("refuses a glTF with %s and fetches nothing", async (_label, change) => {
    const networkRequests = stubNetworkFetch();
    const parseModel = await loadRealParser();
    const document = JSON.parse(new TextDecoder().decode(embeddedGltfFixture())) as {
      buffers: unknown[];
      images?: unknown[];
      meshes: { primitives: Record<string, unknown>[] }[];
      materials?: unknown[];
      textures?: unknown[];
    };
    if ("buffers" in change) document.buffers = change.buffers;
    if ("extraBuffer" in change) document.buffers.push(change.extraBuffer);
    if ("images" in change) document.images = change.images;
    if ("texturedImage" in change) {
      document.meshes[0].primitives[0].material = 0;
      document.materials = [{ pbrMetallicRoughness: { baseColorTexture: { index: 0 } } }];
      document.textures = [{ source: 0 }];
      document.images = [{ uri: change.texturedImage }];
    }
    const bytes = new TextEncoder().encode(JSON.stringify(document)).buffer;

    await expect(parseModel("gltf", bytes, modelViewerTheme("light"))).rejects.toThrow(
      /references external files/,
    );
    expect(networkRequests()).toEqual([]);
  });

  // GLTFLoader keeps the last JSON chunk it reads, so every GLB layout other
  // than one leading JSON chunk could hide a document the check never saw.
  it.each([
    [
      "a second JSON chunk with an external buffer",
      /exactly one JSON chunk/,
      () => {
        const binary = modelBinary();
        return glbBytes([
          jsonChunk(gltfDocument({ byteLength: binary.byteLength })),
          { type: GLB_BIN, data: binary },
          jsonChunk(
            gltfDocument({
              uri: "https://example.com/triangle.bin",
              byteLength: binary.byteLength,
            }),
          ),
        ]);
      },
    ],
    [
      "its JSON chunk after the BIN chunk",
      /exactly one JSON chunk/,
      () => {
        const binary = modelBinary();
        return glbBytes([
          { type: GLB_BIN, data: binary },
          jsonChunk(
            gltfDocument({
              uri: "https://example.com/triangle.bin",
              byteLength: binary.byteLength,
            }),
          ),
        ]);
      },
    ],
    [
      "a second buffer without a uri",
      /references external files/,
      () => {
        const binary = modelBinary();
        const document = gltfDocument({ byteLength: binary.byteLength });
        (document.buffers as unknown[]).push({ byteLength: 4 });
        return glbBytes([jsonChunk(document), { type: GLB_BIN, data: binary }]);
      },
    ],
  ])("refuses a GLB with %s and fetches nothing", async (_label, expectedError, fixture) => {
    const networkRequests = stubNetworkFetch();
    const parseModel = await loadRealParser();

    // The check's own error proves the refusal came before the loader ran.
    await expect(parseModel("gltf", fixture(), modelViewerTheme("light"))).rejects.toThrow(
      expectedError,
    );
    expect(networkRequests()).toEqual([]);
  });
});

describe("ModelViewer theme awareness", () => {
  const light = modelViewerTheme("light");
  const dark = modelViewerTheme("dark");

  it("builds the scene from the active light theme", async () => {
    themeState.resolvedTheme = "light";
    render(<ModelViewer data={makeData()} path="part.stl" conversationId="conv_1" />);
    await waitFor(() => expect(lastRenderer).not.toBeNull());
    // The canvas is transparent and no wrapper paints its own background, so
    // the pane's theme token shows through; the STL material tracks the theme.
    expect(paintsOwnBackground(lastRenderer)).toBe(false);
    expect(backgroundsPainted()).toEqual([]);
    expect(lastMaterial?.color).toBe(light.stlMaterial);
  });

  it("builds the scene from the active dark theme", async () => {
    themeState.resolvedTheme = "dark";
    render(<ModelViewer data={makeData()} path="part.stl" conversationId="conv_1" />);
    await waitFor(() => expect(lastRenderer).not.toBeNull());
    expect(paintsOwnBackground(lastRenderer)).toBe(false);
    expect(backgroundsPainted()).toEqual([]);
    expect(lastMaterial?.color).toBe(dark.stlMaterial);
    // Dark theme brightens the lights so the mesh stays legible.
    expect(dark.ambientIntensity).toBeGreaterThan(light.ambientIntensity);
    expect(dark.keyIntensity).toBeGreaterThan(light.keyIntensity);
  });

  it("updates the live scene when the theme toggles (no reload)", async () => {
    themeState.resolvedTheme = "light";
    // Reuse ONE data object across renders: the build effect keys on
    // [data, path], so a fresh object would rebuild and mask the in-place path.
    const stableData = makeData();
    const { rerender } = render(
      <ModelViewer data={stableData} path="part.stl" conversationId="conv_1" />,
    );
    await waitFor(() => expect(lastRenderer).not.toBeNull());
    expect(paintsOwnBackground(lastRenderer)).toBe(false);
    const rendererBefore = lastRenderer;
    const parsesBefore = parseCalls.length;

    // Toggle to dark and re-render with the SAME data/path — the scene must
    // recolor in place rather than rebuild (same renderer, no extra parse).
    themeState.resolvedTheme = "dark";
    rerender(<ModelViewer data={stableData} path="part.stl" conversationId="conv_1" />);
    await waitFor(() => expect(lastMaterial?.color).toBe(dark.stlMaterial));
    // The toggle must not paint an opaque per-mode color over the pane.
    expect(paintsOwnBackground(lastRenderer)).toBe(false);
    expect(backgroundsPainted()).toEqual([]);
    expect(lastRenderer).toBe(rendererBefore);
    expect(parseCalls.length).toBe(parsesBefore);
  });
});
