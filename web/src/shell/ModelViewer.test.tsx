import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { Profiler } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { FileContentResponse, WorkspaceFileDownloadProgress } from "@/hooks/useFileContent";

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
  // If set, the OrbitControls constructor throws AFTER the renderer is created,
  // exercising the partial-init failure/teardown path.
  orbitThrows: boolean;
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
  orbitThrows: false,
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
  clearColor?: number;
  statusAtFirstRender?: boolean;
}
let lastRenderer: RendererRecord | null = null;

// The mesh's material, exposed so theme tests can assert its color. Set when
// the STL loader runs (the only format that builds its own material).
let lastMaterial: { color: number } | null = null;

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

vi.mock("three/examples/jsm/controls/OrbitControls.js", () => ({
  OrbitControls: class {
    constructor() {
      if (behavior.orbitThrows) throw new Error("orbit init failed");
    }
    enableDamping = false;
    target = { set: () => {} };
    update() {}
    dispose() {}
  },
}));

vi.mock("three", () => {
  class Vector3 {
    x = 0;
    y = 0;
    z = 0;
    set() {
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
    fov = 45;
    aspect = 1;
    near = 0.1;
    far = 1000;
    position = new Vector3();
    updateProjectionMatrix() {}
  }
  class WebGLRenderer {
    domElement = document.createElement("canvas");
    // A shared record so tests can assert teardown without aliasing `this`.
    record: RendererRecord = { disposed: false, contextLost: false };
    constructor() {
      lastRenderer = this.record;
    }
    setPixelRatio() {}
    setSize() {}
    setClearColor(color: number) {
      this.record.clearColor = color;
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
  class Scene {
    add() {}
    remove() {}
  }
  class Mesh {
    geometry = null;
    material = null;
    position = new Vector3();
    traverse(cb: (c: unknown) => void) {
      cb(this);
    }
  }
  return {
    Vector3,
    Box3,
    PerspectiveCamera,
    WebGLRenderer,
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
      position = new Vector3();
      intensity: number;
      constructor(_color?: number, intensity = 1) {
        this.intensity = intensity;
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
  behavior.orbitThrows = false;
  behavior.texturedMaterial = false;
  behavior.deferGltf = false;
  behavior.duplicateTexture = false;
  materialTextures.map = makeTextureRecord();
  materialTextures.normalMap = makeTextureRecord();
  parseCalls.length = 0;
  pendingGltfLoad = null;
  lastRenderer = null;
  lastMaterial = null;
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
    expect(screen.queryByText(/Downloading model/)).toBeNull();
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
    expect(screen.getByRole("status")).toHaveTextContent("Downloading model…");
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
    expect(screen.getByRole("status")).toHaveTextContent("Downloading model…");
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

    expect(screen.getByRole("status")).toHaveTextContent("Downloading model…");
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
        behavior.orbitThrows = true;
        return makeData();
      },
      "part.stl",
      /Unable to render 3D model/,
    ],
    [
      "an unsupported format",
      () => makeData({ path: "part.xyz", content_type: "application/octet-stream" }),
      "part.xyz",
      /Unable to render 3D model/,
    ],
  ])("replaces the status with the error for %s", async (_label, setup, path, message) => {
    render(<ModelViewer data={setup()} path={path} conversationId="conv_1" />);

    expect(await screen.findByText(message)).toBeDefined();
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("skips the parse when the viewer unmounts during the pre-parse paint wait", async () => {
    frames.manual = true;
    const { unmount } = render(
      <ModelViewer data={makeData()} path="part.stl" conversationId="conv_1" />,
    );
    await waitFor(() => expect(frames.queue.length).toBeGreaterThan(0));

    unmount();
    await act(async () => {
      runQueuedFrames();
      await new Promise((resolve) => {
        setTimeout(resolve, 0);
      });
    });

    expect(parseCalls).toHaveLength(0);
    expect(lastRenderer).toBeNull();
  });
});

// Guards the download progress a model past the read cap shows while it streams
// in, and the switch to "Preparing model…" before the parse.
describe("ModelViewer download progress", () => {
  type ProgressCallback = (progress: WorkspaceFileDownloadProgress) => void;

  // Holds each uncapped download open so the test can drive its progress and finish it.
  function holdDownloads() {
    const downloads: { onProgress?: ProgressCallback; resolve: (buffer: ArrayBuffer) => void }[] =
      [];
    fetchWorkspaceFileBytesMock.mockImplementation(
      (_conversationId: string, _path: string, options?: { onProgress?: ProgressCallback }) =>
        new Promise<ArrayBuffer>((resolve) => {
          downloads.push({ onProgress: options?.onProgress, resolve });
        }),
    );
    return downloads;
  }

  it("shows determinate download progress when the total size is known", async () => {
    const downloads = holdDownloads();
    render(
      <ModelViewer data={makeData({ truncated: true })} path="big.3mf" conversationId="conv_1" />,
    );
    expect(screen.getByRole("status")).toHaveTextContent("Downloading model…");
    await waitFor(() => expect(downloads).toHaveLength(1));

    act(() => downloads[0].onProgress?.({ receivedBytes: 512 * 1024, totalBytes: 1024 * 1024 }));

    expect(screen.getByRole("progressbar").getAttribute("aria-valuenow")).toBe("50");
    expect(screen.getByText("50% · 512 KB of 1.0 MB")).toBeDefined();
    // The live region carries only the phase, so each progress step isn't announced.
    expect(screen.getByRole("status").textContent).toBe("Downloading model…");
  });

  it("shows the progress bar from 0% through 100% of the declared size", async () => {
    const downloads = holdDownloads();
    render(
      <ModelViewer data={makeData({ truncated: true })} path="big.3mf" conversationId="conv_1" />,
    );
    await waitFor(() => expect(downloads).toHaveLength(1));

    act(() => downloads[0].onProgress?.({ receivedBytes: 0, totalBytes: 1024 * 1024 }));
    expect(screen.getByRole("progressbar").getAttribute("aria-valuenow")).toBe("0");

    act(() => downloads[0].onProgress?.({ receivedBytes: 1024 * 1024, totalBytes: 1024 * 1024 }));
    expect(screen.getByRole("progressbar").getAttribute("aria-valuenow")).toBe("100");
    expect(screen.getByText("100% · 1.0 MB of 1.0 MB")).toBeDefined();
  });

  it("shows indeterminate download progress when the total size is unknown", async () => {
    const downloads = holdDownloads();
    render(
      <ModelViewer data={makeData({ truncated: true })} path="big.3mf" conversationId="conv_1" />,
    );
    await waitFor(() => expect(downloads).toHaveLength(1));
    act(() => downloads[0].onProgress?.({ receivedBytes: 0, totalBytes: null }));
    expect(screen.queryByText(/received/)).toBeNull();

    act(() => downloads[0].onProgress?.({ receivedBytes: 2 * 1024 * 1024, totalBytes: null }));

    expect(screen.getByRole("status")).toHaveTextContent("Downloading model…");
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(screen.getByText("2.0 MB received")).toBeDefined();
  });

  it("falls back to received bytes when more arrives than the declared size", async () => {
    const downloads = holdDownloads();
    render(
      <ModelViewer data={makeData({ truncated: true })} path="big.3mf" conversationId="conv_1" />,
    );
    await waitFor(() => expect(downloads).toHaveLength(1));

    act(() =>
      downloads[0].onProgress?.({ receivedBytes: 2 * 1024 * 1024, totalBytes: 1024 * 1024 }),
    );

    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(screen.getByText("2.0 MB received")).toBeDefined();
  });

  it("switches to the preparing status and waits for a painted frame before parsing", async () => {
    const downloads = holdDownloads();
    frames.manual = true;
    render(
      <ModelViewer data={makeData({ truncated: true })} path="big.3mf" conversationId="conv_1" />,
    );
    await waitFor(() => expect(downloads).toHaveLength(1));
    act(() => downloads[0].onProgress?.({ receivedBytes: 1024, totalBytes: 1024 }));

    await act(async () => downloads[0].resolve(new ArrayBuffer(8)));
    await waitFor(() => expect(frames.queue.length).toBeGreaterThan(0));

    expect(screen.getByRole("status")).toHaveTextContent("Preparing model…");
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(screen.queryByText(/1\.0 KB/)).toBeNull();
    expect(parseCalls).toHaveLength(0);

    frames.manual = false;
    runQueuedFrames();
    await waitFor(() => expect(parseCalls).toContain("3mf"));
  });

  it("commits the preparing status before requesting the pre-parse frame", async () => {
    const downloads = holdDownloads();
    const textAtFrameRequest: string[] = [];
    vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => {
      textAtFrameRequest.push(document.body.textContent ?? "");
      frames.queue.push(callback);
      return 1;
    });
    render(
      <ModelViewer data={makeData({ truncated: true })} path="big.3mf" conversationId="conv_1" />,
    );
    await waitFor(() => expect(downloads).toHaveLength(1));

    await act(async () => downloads[0].resolve(new ArrayBuffer(8)));

    await waitFor(() => expect(textAtFrameRequest).toHaveLength(1));
    expect(textAtFrameRequest[0]).toContain("Preparing model…");
    expect(textAtFrameRequest[0]).not.toContain("Downloading model…");
  });

  it("re-renders only when the visible download progress changes", async () => {
    const downloads = holdDownloads();
    let commits = 0;
    render(
      <Profiler id="viewer" onRender={() => (commits += 1)}>
        <ModelViewer data={makeData({ truncated: true })} path="big.3mf" conversationId="conv_1" />
      </Profiler>,
    );
    await waitFor(() => expect(downloads).toHaveLength(1));
    const before = commits;

    // 100 chunks (512–521 KB) within one percent, each its own task as in a browser.
    for (let i = 0; i < 100; i += 1) {
      act(() =>
        downloads[0].onProgress?.({ receivedBytes: 512 * 1024 + i * 100, totalBytes: 1024 * 1024 }),
      );
    }
    act(() => downloads[0].onProgress?.({ receivedBytes: 768 * 1024, totalBytes: 1024 * 1024 }));

    expect(commits - before).toBe(2);
    expect(screen.getByText("75% · 768 KB of 1.0 MB")).toBeDefined();
  });

  it("re-renders only when the received byte count shown changes for an unknown size", async () => {
    const downloads = holdDownloads();
    let commits = 0;
    render(
      <Profiler id="viewer" onRender={() => (commits += 1)}>
        <ModelViewer data={makeData({ truncated: true })} path="big.3mf" conversationId="conv_1" />
      </Profiler>,
    );
    await waitFor(() => expect(downloads).toHaveLength(1));
    const before = commits;

    // 100 chunks (20 MiB to 20 MiB + 9.9 KB) that all read "20 MB received".
    for (let i = 0; i < 100; i += 1) {
      act(() =>
        downloads[0].onProgress?.({ receivedBytes: 20 * 1024 * 1024 + i * 100, totalBytes: null }),
      );
    }
    expect(commits - before).toBe(1);

    act(() => downloads[0].onProgress?.({ receivedBytes: 21 * 1024 * 1024, totalBytes: null }));
    expect(commits - before).toBe(2);
    expect(screen.getByText("21 MB received")).toBeDefined();
  });

  it("ignores download progress from a switched-away load", async () => {
    const downloads = holdDownloads();
    const { rerender } = render(
      <ModelViewer data={makeData({ truncated: true })} path="old.3mf" conversationId="conv_1" />,
    );
    await waitFor(() => expect(downloads).toHaveLength(1));
    rerender(
      <ModelViewer
        data={makeData({ path: "new.stl", truncated: true })}
        path="new.stl"
        conversationId="conv_1"
      />,
    );
    await waitFor(() => expect(downloads).toHaveLength(2));

    act(() => downloads[0].onProgress?.({ receivedBytes: 3, totalBytes: 4 }));
    expect(screen.queryByRole("progressbar")).toBeNull();
    expect(screen.getByRole("status")).toHaveTextContent("Downloading model…");

    act(() => downloads[1].onProgress?.({ receivedBytes: 1, totalBytes: 4 }));
    expect(screen.getByRole("progressbar").getAttribute("aria-valuenow")).toBe("25");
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
    // Renderer is created, then OrbitControls throws — the failure path must
    // tear down the already-created renderer (dispose + forceContextLoss)
    // rather than leaking the context until unmount.
    behavior.orbitThrows = true;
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
    // Canvas clear color and STL material track the light theme.
    expect(lastRenderer?.clearColor).toBe(light.background);
    expect(lastMaterial?.color).toBe(light.stlMaterial);
  });

  it("builds the scene from the active dark theme", async () => {
    themeState.resolvedTheme = "dark";
    render(<ModelViewer data={makeData()} path="part.stl" conversationId="conv_1" />);
    await waitFor(() => expect(lastRenderer).not.toBeNull());
    expect(lastRenderer?.clearColor).toBe(dark.background);
    expect(lastMaterial?.color).toBe(dark.stlMaterial);
    // Dark theme brightens the lights so the mesh stays legible.
    expect(dark.background).not.toBe(light.background);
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
    expect(lastRenderer?.clearColor).toBe(light.background);
    const rendererBefore = lastRenderer;
    const parsesBefore = parseCalls.length;

    // Toggle to dark and re-render with the SAME data/path — the scene must
    // recolor in place rather than rebuild (same renderer, no extra parse).
    themeState.resolvedTheme = "dark";
    rerender(<ModelViewer data={stableData} path="part.stl" conversationId="conv_1" />);
    await waitFor(() => expect(lastRenderer?.clearColor).toBe(dark.background));
    expect(lastMaterial?.color).toBe(dark.stlMaterial);
    expect(lastRenderer).toBe(rendererBefore);
    expect(parseCalls.length).toBe(parsesBefore);
  });
});
