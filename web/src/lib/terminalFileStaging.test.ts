import { describe, expect, it, vi } from "vitest";

import { stageTerminalFiles, type TerminalFileSender } from "./terminalFileStaging";

const file = (name: string, size = 4) => new File(["x".repeat(size)], name);

function sender(answers: Record<string, Awaited<ReturnType<TerminalFileSender>>>) {
  return vi.fn<TerminalFileSender>(async (sent, guard) => {
    guard.onUploadProgress(sent.size, sent.size);
    return answers[sent.name] ?? { ok: true, path: `/staged/${sent.name}` };
  });
}

describe("stageTerminalFiles", () => {
  it("sends each file in turn and answers one line of escaped paths", async () => {
    const send = sender({});
    const progress = vi.fn();

    const outcome = await stageTerminalFiles([file("a.png", 2), file("b b.png", 6)], {
      send,
      signal: new AbortController().signal,
      onProgress: progress,
    });

    expect(outcome).toEqual({ kind: "type", input: "/staged/a.png /staged/b\\ b.png " });
    expect(send.mock.calls.map(([sent]) => sent.name)).toEqual(["a.png", "b b.png"]);
    expect(progress).toHaveBeenLastCalledWith({ index: 1, count: 2, sent: 8, total: 8 });
  });

  it("sends nothing for more than ten files", async () => {
    const send = sender({});

    const outcome = await stageTerminalFiles(
      Array.from({ length: 11 }, (_, index) => file(`${index}.png`)),
      { send, signal: new AbortController().signal },
    );

    expect(outcome).toEqual({ kind: "too-many" });
    expect(send).not.toHaveBeenCalled();
  });

  it("stops at the first refusal and sends nothing after it", async () => {
    const send = sender({
      "b.png": { ok: false, code: "terminal_quota", message: "Too many." },
    });

    const outcome = await stageTerminalFiles([file("a.png"), file("b.png"), file("c.png")], {
      send,
      signal: new AbortController().signal,
    });

    expect(outcome).toEqual({
      kind: "refused",
      code: "terminal_quota",
      message: "Too many.",
      staged: 1,
    });
    expect(send).toHaveBeenCalledTimes(2);
  });

  it("answers cancelled, counting what already arrived", async () => {
    const controller = new AbortController();
    const send = vi.fn<TerminalFileSender>(async (sent) => {
      if (sent.name === "b.png") {
        controller.abort();
        throw new DOMException("aborted", "AbortError");
      }
      return { ok: true, path: `/staged/${sent.name}` };
    });

    const outcome = await stageTerminalFiles([file("a.png"), file("b.png"), file("c.png")], {
      send,
      signal: controller.signal,
    });

    expect(outcome).toEqual({ kind: "cancelled", staged: 1 });
    expect(send).toHaveBeenCalledTimes(2);
  });

  it("refuses to type a staged path a shell word can't carry", async () => {
    const send = sender({ "a.png": { ok: true, path: "/staged/a‮.png" } });

    const outcome = await stageTerminalFiles([file("a.png")], {
      send,
      signal: new AbortController().signal,
    });

    expect(outcome).toEqual({ kind: "unsafe-name", staged: 1 });
  });
});

describe("stageTerminalFiles cancelled mid-file", () => {
  /** A send that reports `loaded` of the file's bytes, then waits until it's cancelled. */
  function sendingUntilCancelled(loaded: (size: number) => number): TerminalFileSender {
    return (sent, guard) =>
      new Promise((_resolve, reject) => {
        guard.onUploadProgress(loaded(sent.size), sent.size);
        guard.signal.addEventListener("abort", () => reject(guard.signal.reason), { once: true });
      });
  }

  it("counts a file sent in full as possibly staged when Cancel comes before the answer", async () => {
    const controller = new AbortController();
    const staging = stageTerminalFiles([file("a.png")], {
      send: sendingUntilCancelled((size) => size),
      signal: controller.signal,
    });
    controller.abort();

    expect(await staging).toEqual({ kind: "cancelled", staged: 1 });
  });

  it("counts nothing when Cancel comes while the bytes are still going", async () => {
    const controller = new AbortController();
    const staging = stageTerminalFiles([file("a.png")], {
      send: sendingUntilCancelled((size) => size - 1),
      signal: controller.signal,
    });
    controller.abort();

    expect(await staging).toEqual({ kind: "cancelled", staged: 0 });
  });
});

describe("stageTerminalFiles across a resend and a failing sender", () => {
  it("counts nothing sent when a busy resend reset the progress before Cancel", async () => {
    const controller = new AbortController();
    const send: TerminalFileSender = (sent, guard) =>
      new Promise((_resolve, reject) => {
        // Every byte went, the server answered busy, and the resend starts from zero.
        guard.onUploadProgress(sent.size, sent.size);
        guard.onUploadProgress(0, null);
        guard.signal.addEventListener("abort", () => reject(guard.signal.reason), { once: true });
      });
    const staging = stageTerminalFiles([file("a.png")], { send, signal: controller.signal });
    controller.abort();

    expect(await staging).toEqual({ kind: "cancelled", staged: 0 });
  });

  it("reports a sender that fails on its own as a failure, not a cancel", async () => {
    const outcome = await stageTerminalFiles([file("a.png"), file("b.png")], {
      send: vi
        .fn<TerminalFileSender>()
        .mockResolvedValueOnce({ ok: true, path: "/staged/a.png" })
        .mockRejectedValueOnce(new Error("socket closed")),
      signal: new AbortController().signal,
    });

    expect(outcome).toEqual({
      kind: "refused",
      code: "failed",
      message: "The file couldn't be added to the terminal.",
      staged: 1,
    });
  });

  // The first file went in full and its answer was lost; the second is a definite refusal.
  it("counts a file sent in full whose answer was lost, but not one the host refused", async () => {
    const lost = { ok: false, code: "failed", message: "Lost.", uncertain: true } as const;
    const lostAnswer = await stageTerminalFiles([file("a.png")], {
      send: sender({ "a.png": lost }),
      signal: new AbortController().signal,
    });
    const refused = await stageTerminalFiles([file("a.png")], {
      send: sender({ "a.png": { ok: false, code: "failed", message: "No room." } }),
      signal: new AbortController().signal,
    });

    expect(lostAnswer).toMatchObject({ kind: "refused", staged: 1 });
    expect(refused).toMatchObject({ kind: "refused", staged: 0 });
  });

  it("sends nothing more once the terminal it was bound to went away", async () => {
    const current = { value: true };
    const send = vi.fn<TerminalFileSender>(async (sent) => {
      current.value = false;
      return { ok: true, path: `/staged/${sent.name}` };
    });

    const outcome = await stageTerminalFiles([file("a.png"), file("b.png")], {
      send,
      signal: new AbortController().signal,
      isCurrent: () => current.value,
    });

    expect(outcome).toEqual({ kind: "abandoned", staged: 1 });
    expect(send).toHaveBeenCalledTimes(1);
  });
});
