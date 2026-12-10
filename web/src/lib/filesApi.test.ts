import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("./identity", () => ({ authenticatedFetch: vi.fn() }));

import { authenticatedFetch } from "./identity";
import { deleteSessionFile, uploadFile } from "./filesApi";

afterEach(() => vi.resetAllMocks());

describe("uploadFile transport options", () => {
  it("passes the abort signal and the progress listener to the request", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      new Response(JSON.stringify({ id: "file_2" }), { status: 201 }),
    );
    const controller = new AbortController();
    const onUploadProgress = vi.fn();

    await uploadFile("session_1", new File(["x"], "a.txt"), {
      signal: controller.signal,
      onUploadProgress,
    });

    expect(vi.mocked(authenticatedFetch).mock.calls[0]![1]).toMatchObject({
      signal: controller.signal,
      onUploadProgress,
    });
  });

  it("shares image bytes only when asked", async () => {
    vi.mocked(authenticatedFetch).mockImplementation(
      async () => new Response(JSON.stringify({ id: "file_image" }), { status: 201 }),
    );
    const image = new File(["image"], "image.png", { type: "image/png" });

    await uploadFile("session_1", image, { shareImageBytes: true });
    await uploadFile("session_1", image);

    const [shared, plain] = vi.mocked(authenticatedFetch).mock.calls.map(([, init]) => init);
    expect(shared).toMatchObject({ headers: { "X-Omnigent-Deduplicate-Image": "1" } });
    expect(plain).not.toHaveProperty("headers");
  });
});

describe("uploadFile filenames", () => {
  it.each([
    ["screenshot.png", "screenshot.png"],
    ["", "image.png"],
  ])("uploads %j as %j without renaming the original File", async (name, expected) => {
    const file = new File([new Uint8Array(4)], name, { type: "image/png" });
    vi.mocked(authenticatedFetch).mockResolvedValue(
      new Response(JSON.stringify({ id: "file_1" }), { status: 201 }),
    );

    const uploaded = await uploadFile("session/1", file);

    expect(authenticatedFetch).toHaveBeenCalledWith(
      "/v1/sessions/session%2F1/resources/files",
      expect.objectContaining({ method: "POST", body: expect.any(FormData) }),
    );
    const form = vi.mocked(authenticatedFetch).mock.calls[0]![1]!.body as FormData;
    expect((form.get("file") as File).name).toBe(expected);
    expect(uploaded.filename).toBe(expected);
    expect(file.name).toBe(name);
  });

  it("prefers the server's authoritative filename", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      new Response(
        JSON.stringify({
          id: "file_1",
          name: "resource-name",
          metadata: { filename: "stored.png" },
        }),
        { status: 201 },
      ),
    );
    const uploaded = await uploadFile("session_1", new File([], "", { type: "image/png" }));
    expect(uploaded.filename).toBe("stored.png");
  });
});

describe("deleteSessionFile", () => {
  it("encodes both resource identifiers and accepts an empty response", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(new Response(null, { status: 204 }));

    await expect(deleteSessionFile("session/1", "file/1")).resolves.toBeUndefined();

    expect(authenticatedFetch).toHaveBeenCalledWith(
      "/v1/sessions/session%2F1/resources/files/file%2F1",
      { method: "DELETE" },
    );
  });

  it("preserves the server's deletion error", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      new Response(JSON.stringify({ detail: "Cannot delete this file" }), { status: 403 }),
    );

    await expect(deleteSessionFile("session_1", "file_1")).rejects.toMatchObject({
      message: "Cannot delete this file",
      status: 403,
    });
  });
});
