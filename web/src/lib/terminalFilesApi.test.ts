import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("./identity", () => ({ authenticatedFetch: vi.fn() }));

import { authenticatedFetch } from "./identity";
import { sendTerminalFile } from "./terminalFilesApi";

afterEach(() => {
  vi.resetAllMocks();
  vi.useRealTimers();
});

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

describe("sendTerminalFile", () => {
  it("sends the file's bytes with its name percent-encoded and answers the staged path", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(json(200, { path: "/staged/a b.png" }));
    const file = new File(["png"], "a b+(1).png");
    const controller = new AbortController();
    const onUploadProgress = vi.fn();

    const sent = await sendTerminalFile("conv/1", "terminal_bash_s1", file, {
      signal: controller.signal,
      onUploadProgress,
    });

    expect(sent).toEqual({ ok: true, path: "/staged/a b.png" });
    const [path, init] = vi.mocked(authenticatedFetch).mock.calls[0]!;
    expect(path).toBe("/v1/sessions/conv%2F1/resources/terminals/terminal_bash_s1/files");
    expect(init).toMatchObject({
      method: "POST",
      body: file,
      headers: {
        "Content-Type": "application/octet-stream",
        "X-Omnigent-Filename": "a%20b%2B(1).png",
      },
      signal: controller.signal,
      onUploadProgress,
    });
  });

  it("names a pasted image that has no name as the composer does", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(json(200, { path: "/staged/image.png" }));

    await sendTerminalFile("conv_1", "terminal_bash_s1", new File(["png"], ""));

    const headers = vi.mocked(authenticatedFetch).mock.calls[0]![1]!.headers as Record<
      string,
      string
    >;
    expect(headers["X-Omnigent-Filename"]).toBe("image.png");
  });

  it("answers the server's refusal code and message", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      json(409, { detail: { code: "sandbox_unsupported", message: "Not in this sandbox." } }),
    );

    expect(await sendTerminalFile("conv_1", "terminal_bash_s1", new File(["x"], "a.png"))).toEqual({
      ok: false,
      code: "sandbox_unsupported",
      message: "Not in this sandbox.",
    });
  });

  it("asks to update a server that doesn't have the route", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(json(404, { detail: "Not Found" }));

    const sent = await sendTerminalFile("conv_1", "terminal_bash_s1", new File(["x"], "a.png"));

    expect(sent).toMatchObject({ ok: false, code: "server_outdated" });
  });

  it.each([
    ["a non-absolute path", json(200, { path: "staged/a.png" })],
    ["no path", json(200, {})],
    ["a body that isn't JSON", new Response("oops", { status: 500 })],
  ])("answers failed for %s", async (_case, response) => {
    vi.mocked(authenticatedFetch).mockResolvedValue(response);

    const sent = await sendTerminalFile("conv_1", "terminal_bash_s1", new File(["x"], "a.png"));

    // No answer says what happened, so the file may be there.
    expect(sent).toEqual({
      ok: false,
      code: "failed",
      message: expect.any(String),
      uncertain: true,
    });
  });

  it("answers a refusal the server gave a code as certain", async () => {
    vi.mocked(authenticatedFetch).mockResolvedValue(
      json(409, { detail: { code: "failed", message: "No room." } }),
    );

    const sent = await sendTerminalFile("conv_1", "terminal_bash_s1", new File(["x"], "a.png"));

    expect(sent).toEqual({ ok: false, code: "failed", message: "No room." });
  });

  it("answers failed when the network fails, and rejects when cancelled", async () => {
    vi.mocked(authenticatedFetch).mockRejectedValueOnce(new TypeError("Failed to fetch"));
    expect(await sendTerminalFile("conv_1", "terminal_bash_s1", new File(["x"], "a.png"))).toEqual({
      ok: false,
      code: "failed",
      message: expect.any(String),
      uncertain: true,
    });

    const controller = new AbortController();
    controller.abort();
    vi.mocked(authenticatedFetch).mockRejectedValueOnce(new DOMException("aborted", "AbortError"));
    await expect(
      sendTerminalFile("conv_1", "terminal_bash_s1", new File(["x"], "a.png"), {
        signal: controller.signal,
      }),
    ).rejects.toThrow("aborted");
  });

  it("waits and tries again while another of the session's files is in flight", async () => {
    vi.useFakeTimers();
    vi.mocked(authenticatedFetch)
      .mockResolvedValueOnce(json(429, { detail: { code: "busy", message: "Busy." } }))
      .mockResolvedValueOnce(json(200, { path: "/staged/a.png" }));

    const sending = sendTerminalFile("conv_1", "terminal_bash_s1", new File(["x"], "a.png"));
    await vi.advanceTimersByTimeAsync(1_000);

    expect(await sending).toEqual({ ok: true, path: "/staged/a.png" });
    expect(authenticatedFetch).toHaveBeenCalledTimes(2);
  });

  it("gives up after a few busy answers", async () => {
    vi.useFakeTimers();
    vi.mocked(authenticatedFetch).mockImplementation(async () =>
      json(429, { detail: { code: "busy", message: "Another file is still being added." } }),
    );

    const sending = sendTerminalFile("conv_1", "terminal_bash_s1", new File(["x"], "a.png"));
    await vi.advanceTimersByTimeAsync(10_000);

    expect(await sending).toMatchObject({ ok: false, code: "busy" });
    expect(authenticatedFetch).toHaveBeenCalledTimes(6);
  });
});

describe("sendTerminalFile progress across a busy resend", () => {
  it("reports the resend from zero, so an earlier full upload isn't counted as staged", async () => {
    vi.useFakeTimers();
    vi.mocked(authenticatedFetch)
      .mockResolvedValueOnce(json(429, { detail: { code: "busy", message: "Busy." } }))
      .mockResolvedValueOnce(json(200, { path: "/staged/a.png" }));
    const onUploadProgress = vi.fn();

    const sending = sendTerminalFile("conv_1", "terminal_bash_s1", new File(["x"], "a.png"), {
      onUploadProgress,
    });
    await vi.advanceTimersByTimeAsync(1_000);
    await sending;

    expect(onUploadProgress).toHaveBeenCalledWith(0, null);
    vi.useRealTimers();
  });
});
