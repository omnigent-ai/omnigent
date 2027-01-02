// Tests for SessionImage — inline preview for a session image file resource.
//
// Two render paths branch on the host config's `fetcher`:
//   - Standalone (no fetcher): a plain same-origin <img src={path}>.
//   - Embedded (fetcher present): bytes are pulled via authenticatedFetch, turned into
//     an object URL, and rendered with explicit loading/loaded/error states.
//
// `@/lib/host` is mocked so each test controls whether a fetcher is installed
// and what authenticatedFetch resolves to; URL.createObjectURL/revokeObjectURL are
// stubbed because jsdom lacks them.

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const getOmnigentHostConfig = vi.fn();
const authenticatedFetch = vi.fn();
const getCurrentUserId = vi.fn<() => string | null>(() => "viewer");
const getOmnigentHostGeneration = vi.fn(() => 1);
const isAndroidShell = vi.fn(() => false);
const toastError = vi.fn();

vi.mock("@/lib/nativeBridge", () => ({
  isIOSShell: () => false,
  isAndroidShell: () => isAndroidShell(),
}));

vi.mock("sonner", () => ({ toast: { error: (message: string) => toastError(message) } }));

vi.mock("@/lib/host", () => ({
  getOmnigentHostConfig: () => getOmnigentHostConfig(),
  getOmnigentHostGeneration: () => getOmnigentHostGeneration(),
  getEmbedRoot: () => null,
  isDatabricksWorkspace: () => false,
}));

vi.mock("@/lib/identity", () => ({
  authenticatedFetch: (path: string) => authenticatedFetch(path),
  getCurrentUserId: () => getCurrentUserId(),
}));

// The Spinner is a brand glyph that renders nothing meaningful in jsdom; a
// marker keeps the loading-state assertion independent of its internals.
vi.mock("@/components/ui/spinner", () => ({
  Spinner: () => <span data-testid="spinner" />,
}));

import { captureDownloads } from "@/test/downloadTestHelpers";
import type {
  InlineImage as InlineImageComponent,
  SessionImage as SessionImageComponent,
} from "./SessionImage";

// The component caches object URLs in module scope so they survive remounts,
// so each test needs a fresh module instance — otherwise one test's cached
// image satisfies the next test's render and its authenticatedFetch mock never runs.
let SessionImage: typeof SessionImageComponent;
let InlineImage: typeof InlineImageComponent;

let createObjectURL: ReturnType<typeof vi.fn>;
let revokeObjectURL: ReturnType<typeof vi.fn>;

beforeEach(async () => {
  // Import before stubbing: the stub replaces the whole URL global, and the
  // module graph needs the real constructor while it loads.
  vi.resetModules();
  ({ SessionImage, InlineImage } = await import("./SessionImage"));
  createObjectURL = vi.fn(() => "blob:fake-url");
  revokeObjectURL = vi.fn();
  vi.stubGlobal("URL", { createObjectURL, revokeObjectURL });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
  // Also drop queued answers a test left unread, so they don't reach the next test.
  authenticatedFetch.mockReset();
  vi.restoreAllMocks();
  isAndroidShell.mockReturnValue(false);
  getCurrentUserId.mockReset();
  getOmnigentHostGeneration.mockReset();
});

describe("SessionImage (standalone, no host fetcher)", () => {
  beforeEach(() => {
    getOmnigentHostConfig.mockReturnValue({ fetcher: undefined });
  });

  it("renders a plain same-origin <img> pointing at the raw path", () => {
    // WHY: without a host fetcher the component must skip the byte-fetch path
    // and emit a direct <img src={path}>, never calling authenticatedFetch.
    render(<SessionImage path="/v1/sessions/a/files/x/content" alt="diagram" className="c" />);
    const img = screen.getByRole("img", { name: "diagram" });
    expect(img).toHaveAttribute("src", "/v1/sessions/a/files/x/content");
    expect(img).toHaveClass("c");
    expect(authenticatedFetch).not.toHaveBeenCalled();
  });

  it("keeps the image source when the path's bytes fail to arrive", () => {
    // A fetched path can fail transiently, so keep it available for retry.
    render(<SessionImage path="/v1/sessions/a/files/gone/content" alt="diagram" />);
    const img = screen.getByRole("img", { name: "diagram" });
    fireEvent.error(img);

    expect(screen.getByRole("img", { name: "diagram" })).toHaveAttribute(
      "src",
      "/v1/sessions/a/files/gone/content",
    );
  });

  it("reloads an image the rate limiter refused once the page's recovery gets it through", async () => {
    // The browser loads the <img> itself, so one authenticated read learns it was a 429;
    // the page's rate-limit recovery then reads it again and the image loads again.
    const { runRateLimitRecoveries } = await import("@/lib/throttleWindow");
    authenticatedFetch
      .mockResolvedValueOnce(new Response(null, { status: 429 }))
      .mockResolvedValueOnce(new Response("x", { status: 200 }));
    render(<SessionImage path="/v1/sessions/a/files/x/content" alt="diagram" />);
    fireEvent.error(screen.getByRole("img", { name: "diagram" }));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));
    expect(screen.getByRole("img", { name: "diagram" })).toHaveAttribute(
      "src",
      "/v1/sessions/a/files/x/content",
    );

    expect(await runRateLimitRecoveries()).toBe(false);
    await waitFor(() =>
      expect(screen.getByRole("img", { name: "diagram" })).toHaveAttribute(
        "src",
        "/v1/sessions/a/files/x/content?reload=1",
      ),
    );
    // Loaded, so the recovery has nothing left to retry.
    await runRateLimitRecoveries();
    expect(authenticatedFetch).toHaveBeenCalledTimes(2);
  });

  it("leaves an image that failed for another reason as it is", async () => {
    const { runRateLimitRecoveries } = await import("@/lib/throttleWindow");
    authenticatedFetch.mockResolvedValue(new Response(null, { status: 404 }));
    render(<SessionImage path="/v1/sessions/a/files/gone/content" alt="diagram" />);
    fireEvent.error(screen.getByRole("img", { name: "diagram" }));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(1));

    await runRateLimitRecoveries();
    expect(authenticatedFetch).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("img", { name: "diagram" })).toHaveAttribute(
      "src",
      "/v1/sessions/a/files/gone/content",
    );
  });

  it("loads a readable image once more, then leaves one that still fails as it is", async () => {
    // A readable answer may mean the limit lifted between the image's refused load and
    // its read, so it loads once more; failing again after that, it doesn't decode.
    const { runRateLimitRecoveries } = await import("@/lib/throttleWindow");
    authenticatedFetch.mockResolvedValue(new Response("x", { status: 200 }));
    render(<SessionImage path="/v1/sessions/a/files/x/content" alt="diagram" />);
    fireEvent.error(screen.getByRole("img", { name: "diagram" }));
    await waitFor(() =>
      expect(screen.getByRole("img", { name: "diagram" })).toHaveAttribute(
        "src",
        "/v1/sessions/a/files/x/content?reload=1",
      ),
    );

    fireEvent.error(screen.getByRole("img", { name: "diagram" }));
    await waitFor(() => expect(authenticatedFetch).toHaveBeenCalledTimes(2));
    await runRateLimitRecoveries();
    expect(authenticatedFetch).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("img", { name: "diagram" })).toHaveAttribute(
      "src",
      "/v1/sessions/a/files/x/content?reload=1",
    );
  });

  it("leaves nothing behind when a refused image goes away before its read answers", async () => {
    const { runRateLimitRecoveries } = await import("@/lib/throttleWindow");
    let answer!: (res: Response) => void;
    authenticatedFetch.mockReturnValueOnce(
      new Promise<Response>((resolve) => {
        answer = resolve;
      }),
    );
    const { unmount } = render(
      <SessionImage path="/v1/sessions/a/files/x/content" alt="diagram" />,
    );
    fireEvent.error(screen.getByRole("img", { name: "diagram" }));
    unmount();
    answer(new Response(null, { status: 429 }));
    // Let the read's answer reach the component, as it would after the page moved on.
    await new Promise((resolve) => {
      setTimeout(resolve, 0);
    });

    // The image is gone, so the page's recovery has nothing of it to read again.
    await runRateLimitRecoveries();
    expect(authenticatedFetch).toHaveBeenCalledTimes(1);
  });

  it("keeps the image while the path is unresolved", () => {
    // WHY: no session loaded yet means nothing has failed — a stray error on
    // the src-less <img> must not latch and strand the slot on a chip.
    render(<SessionImage path={undefined} alt="pending" />);
    const img = screen.getByRole("img", { name: "pending" });
    fireEvent.error(img);

    expect(screen.getByRole("img", { name: "pending" }).tagName).toBe("IMG");
  });

  it("downloads a user attachment from the file path its image loads", () => {
    const clicked = captureDownloads();
    render(
      <SessionImage
        path="/v1/sessions/a/resources/files/x/content"
        alt="shot.png"
        variant="userAttachment"
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Download image: shot.png" }));

    expect(clicked).toEqual([["/v1/sessions/a/resources/files/x/content", "shot.png"]]);
    expect(authenticatedFetch).not.toHaveBeenCalled();
  });

  it("reports a failed download once the slow response arrives", async () => {
    // The Android shell saves through the app's transport, which can fail.
    isAndroidShell.mockReturnValue(true);
    let respond: (response: { ok: boolean; status: number; statusText: string }) => void = () => {};
    authenticatedFetch.mockReturnValue(
      new Promise((resolve) => {
        respond = resolve;
      }),
    );
    render(
      <SessionImage
        path="/v1/sessions/a/resources/files/x/content"
        alt="shot.png"
        variant="userAttachment"
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Download image: shot.png" }));
    expect(authenticatedFetch).toHaveBeenCalledWith("/v1/sessions/a/resources/files/x/content");
    expect(toastError).not.toHaveBeenCalled();

    respond({ ok: false, status: 503, statusText: "Service Unavailable" });
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Download failed"));
  });

  it("reserves a square for a user attachment before its session path resolves", () => {
    render(<SessionImage path={undefined} alt="pending" variant="userAttachment" />);

    expect(screen.getByRole("status", { name: "Loading image: pending" })).toHaveClass("size-20");
    expect(screen.getByTestId("spinner")).toBeInTheDocument();
  });
});

describe("SessionImage (embedded, host fetcher present)", () => {
  beforeEach(() => {
    getOmnigentHostConfig.mockReturnValue({ fetcher: () => {} });
  });

  it.each(["standalone", "unknown viewer", "non-image", "object URL error"])(
    "keeps uploads working without a cached preview (%s)",
    async (reason) => {
      const { uploadFile } = await import("@/lib/filesApi");
      if (reason === "standalone") getOmnigentHostConfig.mockReturnValue({});
      if (reason === "unknown viewer") getCurrentUserId.mockReturnValue(null);
      if (reason === "object URL error") {
        createObjectURL.mockImplementationOnce(() => {
          throw new Error("Cannot create preview");
        });
      }
      const type = reason === "non-image" ? "text/plain" : "image/png";
      const file = new File(["photo"], "attachment", { type });
      authenticatedFetch.mockResolvedValueOnce(
        Response.json({ id: "f", session_id: "s", metadata: { bytes: file.size } }),
      );
      await expect(uploadFile("s", file)).resolves.toMatchObject({ id: "f" });
      expect(createObjectURL).toHaveBeenCalledTimes(reason === "object URL error" ? 1 : 0);
    },
  );

  it("paints a confirmed upload immediately only for its exact session and file", async () => {
    const { uploadFile } = await import("@/lib/filesApi");
    const photo = new File(["photo"], "image.png", { type: "image/png" });
    authenticatedFetch
      .mockResolvedValueOnce(
        Response.json({ id: "file/1", session_id: "s/1", metadata: { bytes: photo.size } }),
      )
      .mockReturnValue(new Promise(() => {}));
    await uploadFile("s/1", photo);

    const path = "/v1/sessions/s%2F1/resources/files/file%2F1/content";
    const { rerender } = render(
      <SessionImage path={path} alt="image.png" variant="userAttachment" />,
    );
    expect(authenticatedFetch).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("img", { name: "image.png" })).toHaveAttribute("src", "blob:fake-url");
    expect(createObjectURL.mock.calls[0]![0]).toBe(photo);

    for (const other of [path.replace("s%2F1", "s2"), path.replace("file%2F1", "file2")]) {
      rerender(<SessionImage path={other} alt="image.png" variant="userAttachment" />);
      expect(authenticatedFetch).toHaveBeenLastCalledWith(other);
      expect(screen.getByRole("status")).toBeInTheDocument();
    }
  });

  it.each([
    ["compressed", { session_id: "s", metadata: { bytes: 2 } }],
    ["missing stored size", { session_id: "s" }],
    ["different session", { session_id: "other", metadata: { bytes: 5 } }],
  ])("downloads the stored image when the upload is %s", async (_, resource) => {
    const { uploadFile } = await import("@/lib/filesApi");
    const photo = new File(["photo"], "image.png", { type: "image/png" });
    authenticatedFetch
      .mockResolvedValueOnce(Response.json({ id: "f", ...resource }))
      .mockResolvedValueOnce(new Response("ok"));
    await uploadFile("s", photo);

    const path = "/v1/sessions/s/resources/files/f/content";
    render(<SessionImage path={path} alt="image.png" variant="userAttachment" />);
    await screen.findByRole("img", { name: "image.png" });
    expect(authenticatedFetch).toHaveBeenLastCalledWith(path);
    expect(createObjectURL.mock.calls[0]![0].size).toBe(2);
  });

  it("does not reuse uploaded bytes across viewers or host mounts", async () => {
    const { uploadFile } = await import("@/lib/filesApi");
    const photo = new File(["photo"], "image.png", { type: "image/png" });
    authenticatedFetch
      .mockResolvedValueOnce(Response.json({ id: "f", session_id: "s", metadata: { bytes: 5 } }))
      .mockReturnValue(new Promise(() => {}));
    await uploadFile("s", photo);
    const path = "/v1/sessions/s/resources/files/f/content";
    const { rerender } = render(<SessionImage path={path} alt="image.png" />);
    expect(screen.getByRole("img")).toHaveAttribute("src", "blob:fake-url");

    getCurrentUserId.mockReturnValue("other");
    rerender(<SessionImage path={path} alt="image.png" />);
    expect(screen.getByRole("status")).toBeInTheDocument();
    getCurrentUserId.mockReturnValue("viewer");
    getOmnigentHostGeneration.mockReturnValue(2);
    rerender(<SessionImage path={path} alt="image.png" />);
    expect(screen.getByRole("status")).toBeInTheDocument();
    expect(authenticatedFetch).toHaveBeenCalledTimes(3);
  });

  it("revokes a removed upload's preview", async () => {
    const { uploadFile, deleteSessionFile } = await import("@/lib/filesApi");
    const photo = new File(["photo"], "image.png", { type: "image/png" });
    authenticatedFetch
      .mockResolvedValueOnce(Response.json({ id: "f", session_id: "s", metadata: { bytes: 5 } }))
      .mockResolvedValueOnce(new Response(null, { status: 204 }))
      .mockReturnValue(new Promise(() => {}));
    await uploadFile("s", photo);
    await deleteSessionFile("s", "f");
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:fake-url");
    render(<SessionImage path="/v1/sessions/s/resources/files/f/content" alt="image.png" />);
    expect(screen.getByRole("status")).toBeInTheDocument();
  });

  it("shows the loading placeholder before the fetch resolves", () => {
    // WHY: while bytes are in flight the embedded path must render the
    // role="status" placeholder (with spinner), not an <img>.
    authenticatedFetch.mockReturnValue(new Promise(() => {}));
    render(<SessionImage path="/p" alt="pic" />);
    expect(screen.getByRole("status", { name: "Loading image" })).toBeInTheDocument();
    expect(screen.getByTestId("spinner")).toBeInTheDocument();
  });

  it("renders the object-URL <img> once the blob loads", async () => {
    // WHY: a successful fetch must create an object URL from the blob and swap
    // the placeholder for an <img src> pointing at it.
    const blob = new Blob(["x"]);
    authenticatedFetch.mockResolvedValue({ ok: true, blob: () => Promise.resolve(blob) });
    render(<SessionImage path="/p" alt="pic" className="cls" />);
    const img = await screen.findByRole("img", { name: "pic" });
    expect(img).toHaveAttribute("src", "blob:fake-url");
    expect(img).toHaveClass("cls");
    expect(createObjectURL).toHaveBeenCalledWith(blob);
    expect(authenticatedFetch).toHaveBeenCalledWith("/p");
  });

  it("keeps a user attachment square while its bytes load", async () => {
    let resolveFetch: (response: { ok: boolean; blob: () => Promise<Blob> }) => void = () => {};
    authenticatedFetch.mockImplementation(
      () =>
        new Promise<{ ok: boolean; blob: () => Promise<Blob> }>((resolve) => {
          resolveFetch = resolve;
        }),
    );
    render(<SessionImage path="/thumbnail" alt="shot.png" variant="userAttachment" />);

    const placeholder = screen.getByRole("status", { name: "Loading image: shot.png" });
    expect(placeholder).toHaveClass("size-20");

    resolveFetch({ ok: true, blob: () => Promise.resolve(new Blob(["x"])) });
    const image = await screen.findByRole("img", { name: "shot.png" });
    expect(image.closest("div")).toHaveClass("size-20");
    expect(image).toHaveClass("max-h-20", "max-w-20", "object-contain");
    expect(screen.getByRole("button", { name: "Zoom image: shot.png" })).toHaveClass("size-20");
  });

  it("downloads the fetched bytes without a second request", async () => {
    let resolveFetch: (response: { ok: boolean; blob: () => Promise<Blob> }) => void = () => {};
    authenticatedFetch.mockImplementation(
      () =>
        new Promise<{ ok: boolean; blob: () => Promise<Blob> }>((resolve) => {
          resolveFetch = resolve;
        }),
    );
    const clicked = captureDownloads();
    render(<SessionImage path="/thumbnail" alt="shot.png" variant="userAttachment" />);
    expect(screen.queryByRole("button", { name: "Download image: shot.png" })).toBeNull();

    const bytes = new Blob(["x"], { type: "image/png" });
    resolveFetch({ ok: true, blob: () => Promise.resolve(bytes) });
    fireEvent.click(await screen.findByRole("button", { name: "Download image: shot.png" }));

    // Saved from the held bytes, so evicting the cached URL can't break it.
    expect(createObjectURL).toHaveBeenCalledTimes(2);
    expect(createObjectURL).toHaveBeenLastCalledWith(bytes);
    expect(clicked).toEqual([["blob:fake-url", "shot.png"]]);
    expect(authenticatedFetch).toHaveBeenCalledOnce();
  });

  it("keeps a failed user attachment in the same square", async () => {
    authenticatedFetch.mockResolvedValue({ ok: false, status: 404 });
    render(<SessionImage path="/gone" alt="gone.png" variant="userAttachment" />);

    const fallback = await screen.findByRole("img", { name: "gone.png" });
    expect(fallback).toHaveClass("size-20");
    expect(fallback).toHaveTextContent("gone.png");
    expect(screen.queryByRole("button", { name: "Zoom image: gone.png" })).toBeNull();
  });

  it("renders the error fallback when the response is not ok", async () => {
    // WHY: a non-ok HTTP response must reject and drop into the error state —
    // a labelled role="img" fallback chip rather than a broken <img>.
    authenticatedFetch.mockResolvedValue({ ok: false, status: 404 });
    render(<SessionImage path="/missing" alt="gone" />);
    await waitFor(() => {
      const fallback = screen.getByRole("img", { name: "gone" });
      expect(fallback).not.toHaveAttribute("src");
      expect(fallback).toHaveTextContent("gone");
    });
  });

  it("renders the error fallback when the fetch rejects", async () => {
    // WHY: a network rejection (vs. an HTTP error) must land in the same error
    // fallback rather than surfacing an unhandled rejection.
    authenticatedFetch.mockRejectedValue(new Error("boom"));
    render(<SessionImage path="/p" alt="broken" />);
    await waitFor(() => {
      expect(screen.getByRole("img", { name: "broken" })).toHaveTextContent("broken");
    });
  });

  it("renders the error fallback immediately when no path is given", async () => {
    // WHY: an undefined path can't be fetched, so the effect must short-circuit
    // straight to the error state without ever calling authenticatedFetch.
    render(<SessionImage path={undefined} alt="nopath" />);
    await waitFor(() => {
      expect(screen.getByRole("img", { name: "nopath" })).toBeInTheDocument();
    });
    expect(authenticatedFetch).not.toHaveBeenCalled();
  });

  it("reuses the cached object URL across remounts instead of refetching", async () => {
    // WHY: a file id addresses immutable bytes, so re-opening a session must
    // repaint from the cached blob — refetching megabytes per remount is what
    // made transcripts slow. The URL therefore has to survive unmount.
    const blob = new Blob(["x"]);
    authenticatedFetch.mockResolvedValue({ ok: true, blob: () => Promise.resolve(blob) });
    const first = render(<SessionImage path="/cached" alt="pic" />);
    await screen.findByRole("img", { name: "pic" });
    first.unmount();
    expect(revokeObjectURL).not.toHaveBeenCalled();

    render(<SessionImage path="/cached" alt="pic" />);
    // Paints straight from cache — no placeholder frame, no second download.
    expect(screen.getByRole("img", { name: "pic" })).toHaveAttribute("src", "blob:fake-url");
    expect(authenticatedFetch).toHaveBeenCalledTimes(1);
  });

  it("shares one download between concurrent mounts of the same path", async () => {
    // WHY: the same attachment can mount twice in a frame (a switch back while
    // the first fetch is still open); both must join the in-flight request.
    const blob = new Blob(["x"]);
    authenticatedFetch.mockResolvedValue({ ok: true, blob: () => Promise.resolve(blob) });
    render(
      <>
        <SessionImage path="/shared" alt="one" />
        <SessionImage path="/shared" alt="two" />
      </>,
    );
    await screen.findByRole("img", { name: "one" });
    await screen.findByRole("img", { name: "two" });
    expect(authenticatedFetch).toHaveBeenCalledTimes(1);
    expect(createObjectURL).toHaveBeenCalledTimes(1);
  });

  it("evicts and revokes the oldest image once the cache bound is passed", async () => {
    // WHY: cached URLs deliberately outlive their components, so without a
    // bound a long session would leak every image it ever rendered.
    const blob = new Blob(["x"]);
    authenticatedFetch.mockResolvedValue({ ok: true, blob: () => Promise.resolve(blob) });
    const created: string[] = [];
    createObjectURL.mockImplementation(() => {
      const url = `blob:evict-${created.length}`;
      created.push(url);
      return url;
    });
    // One past the 32-entry bound, so the first of these must fall out. They
    // cache in mount order, since each fetch resolves in the order it started.
    const paths = Array.from({ length: 33 }, (_, i) => `/evict-${i}`);
    render(
      <>
        {paths.map((path, i) => (
          <SessionImage key={path} path={path} alt={`pic-${i}`} />
        ))}
      </>,
    );
    await waitFor(() => expect(screen.getAllByRole("img")).toHaveLength(33));
    expect(revokeObjectURL).toHaveBeenCalledWith(created[0]);
    expect(revokeObjectURL).toHaveBeenCalledTimes(1);
  });
});

describe("InlineImage (data: URI carried by the transcript)", () => {
  const GOOD_PNG =
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";
  const BAD_PNG = "data:image/png;base64,garbage";

  it("renders the data URI as a zoomable image", () => {
    render(<InlineImage src={GOOD_PNG} alt="shot.png" className="c" />);
    const img = screen.getByRole("img", { name: "shot.png" });
    expect(img).toHaveAttribute("src", GOOD_PNG);
    expect(img).toHaveClass("c");
    expect(screen.getByRole("button", { name: "Zoom image: shot.png" })).toContainElement(img);
  });

  it("swaps a corrupt data URI for the unavailable-image chip", () => {
    // WHY: a truncated/corrupt data URI from an imported transcript used to
    // leave the browser's broken-image glyph in the transcript. It must
    // collapse to the same compact chip the embedded fetch failure shows.
    render(<InlineImage src={BAD_PNG} alt="broken.png" />);
    fireEvent.error(screen.getByRole("img", { name: "broken.png" }));

    const chip = screen.getByRole("img", { name: "broken.png" });
    expect(chip).not.toHaveAttribute("src");
    expect(chip).toHaveTextContent("broken.png");
  });

  it("keeps the square footprint when an inline user attachment cannot decode", () => {
    render(<InlineImage src={BAD_PNG} alt="broken.png" variant="userAttachment" />);
    const image = screen.getByRole("img", { name: "broken.png" });
    expect(image.closest("div")).toHaveClass("size-20");
    expect(image).toHaveClass("max-h-20", "max-w-20");

    fireEvent.error(image);
    expect(screen.getByRole("img", { name: "broken.png" })).toHaveClass("size-20");
  });

  it("drops the lightbox affordance once the image has failed", () => {
    // WHY: the failed preview stayed clickable, opening a full-screen viewer on
    // an image that never decoded.
    render(<InlineImage src={BAD_PNG} alt="broken.png" />);
    expect(screen.getByRole("button", { name: "Zoom image: broken.png" })).toBeInTheDocument();

    fireEvent.error(screen.getByRole("img", { name: "broken.png" }));

    expect(screen.queryByRole("button", { name: "Zoom image: broken.png" })).toBeNull();
  });

  it("retries when a new src replaces the failed one", () => {
    // WHY: the error state is keyed by source, so re-rendering the same slot
    // with different bytes must attempt the new image rather than stay a chip.
    const { rerender } = render(<InlineImage src={BAD_PNG} alt="shot.png" />);
    fireEvent.error(screen.getByRole("img", { name: "shot.png" }));
    expect(screen.getByRole("img", { name: "shot.png" })).not.toHaveAttribute("src");

    rerender(<InlineImage src={GOOD_PNG} alt="shot.png" />);
    expect(screen.getByRole("img", { name: "shot.png" })).toHaveAttribute("src", GOOD_PNG);
  });
});
