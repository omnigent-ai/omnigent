import { parseDiffFromFile, parsePatchFiles, type FileDiffMetadata } from "@pierre/diffs";
import { describe, expect, it, vi } from "vitest";
import { computeMarkdownDiff, type MarkdownDiffResult } from "./markdownDiff";
import type { MarkdownDiffComputer, MarkdownDiffRequest } from "./markdownDiffComputation";
import {
  FULL_TEXT_FAILED_MESSAGE,
  fullTextOf,
  MarkdownDiffStore,
  NO_FULL_TEXT_MESSAGE,
} from "./markdownDiffStore";

const PATH = "README.md";

function fullDiff(before: string | null, after: string | null): FileDiffMetadata {
  return parseDiffFromFile(
    before === null ? null : { name: PATH, contents: before },
    after === null ? null : { name: PATH, contents: after },
    undefined,
    true,
  );
}

function patchDiff(): FileDiffMetadata {
  const patch = [
    `diff --git a/${PATH} b/${PATH}`,
    `--- a/${PATH}`,
    `+++ b/${PATH}`,
    "@@ -1 +1 @@",
    "-Old.",
    "+New.",
    "",
  ].join("\n");
  return parsePatchFiles(patch)[0]!.files[0]!;
}

/** A patch that adds or deletes the whole file, as a pull request's diff lists it. */
function wholeFilePatch(change: "new" | "deleted", lines: readonly string[]): FileDiffMetadata {
  const added = change === "new";
  const patch = [
    `diff --git a/${PATH} b/${PATH}`,
    `${added ? "new" : "deleted"} file mode 100644`,
    added ? "--- /dev/null" : `--- a/${PATH}`,
    added ? `+++ b/${PATH}` : "+++ /dev/null",
    added ? `@@ -0,0 +1,${lines.length} @@` : `@@ -1,${lines.length} +0,0 @@`,
    ...lines.map((line) => `${added ? "+" : "-"}${line}`),
    "",
  ].join("\n");
  return parsePatchFiles(patch)[0]!.files[0]!;
}

/** A computer whose diffs finish when the test says so. */
function manualComputer() {
  const calls: {
    request: MarkdownDiffRequest;
    signal?: AbortSignal;
    finish: (result?: MarkdownDiffResult) => void;
    fail: (error: Error) => void;
  }[] = [];
  const computer: MarkdownDiffComputer = {
    compute: (request, signal) =>
      new Promise((resolve, reject) => {
        signal?.addEventListener("abort", () =>
          reject(new DOMException("cancelled", "AbortError")),
        );
        calls.push({
          request,
          signal,
          finish: (result) => resolve(result ?? computeMarkdownDiff(request.before, request.after)),
          fail: reject,
        });
      }),
    dispose: vi.fn(),
  };
  return { computer, calls };
}

/** Lets queued microtasks and one timer turn run, so loads and publishes finish. */
async function settled() {
  await new Promise<void>((resolve) => {
    setTimeout(resolve, 0);
  });
  await Promise.resolve();
}

describe("fullTextOf", () => {
  it("reads both sides of a full-text diff, with null for a missing side", () => {
    expect(fullTextOf(fullDiff("a\n\nb", "a\n"))).toEqual({ before: "a\n\nb", after: "a\n" });
    expect(fullTextOf(fullDiff(null, "new\n"))).toEqual({ before: null, after: "new\n" });
    expect(fullTextOf(fullDiff("gone\n", null))).toEqual({ before: "gone\n", after: null });
  });
});

describe("MarkdownDiffStore", () => {
  it("prepares a requested preview once and reuses it for the same diff", async () => {
    const { computer, calls } = manualComputer();
    const store = new MarkdownDiffStore({ computer });
    const fileDiff = fullDiff("Old.", "New.");
    store.request(PATH, fileDiff);
    store.request(PATH, fileDiff);
    await settled();
    expect(store.states.get(PATH)).toEqual({ status: "loading", previous: undefined });
    expect(calls).toHaveLength(1);
    calls[0]!.finish();
    await settled();
    expect(store.states.get(PATH)).toMatchObject({ status: "ready" });
  });

  it("keeps the shown preview while a refresh loads and ignores the older result", async () => {
    const { computer, calls } = manualComputer();
    const store = new MarkdownDiffStore({ computer });
    store.request(PATH, fullDiff("One.", "Two."));
    await settled();
    calls[0]!.finish();
    await settled();
    const first = store.states.get(PATH);
    store.request(PATH, fullDiff("One.", "Three."));
    await settled();
    store.request(PATH, fullDiff("One.", "Four."));
    await settled();
    expect(calls[1]!.signal?.aborted).toBe(true);
    expect(store.states.get(PATH)).toEqual({
      status: "loading",
      previous: first?.status === "ready" ? first.sections : undefined,
    });
    calls[2]!.finish();
    await settled();
    const latest = store.states.get(PATH);
    expect(latest?.status === "ready" && latest.sections.map((entry) => entry.text)).toEqual([
      "One.",
      "Four.",
    ]);
  });

  it("reuses the prepared preview when a refresh leaves the text unchanged", async () => {
    const { computer, calls } = manualComputer();
    const store = new MarkdownDiffStore({ computer });
    store.request(PATH, fullDiff("Same.", "Text."));
    await settled();
    calls[0]!.finish();
    await settled();
    const prepared = store.states.get(PATH);
    store.request(PATH, fullDiff("Same.", "Text."));
    await settled();
    expect(calls).toHaveLength(1);
    expect(store.states.get(PATH)).toBe(prepared);
  });

  it("shows a failure, keeps the last preview, and prepares it again on retry", async () => {
    const { computer, calls } = manualComputer();
    const store = new MarkdownDiffStore({ computer });
    store.request(PATH, fullDiff("A.", "B."));
    await settled();
    calls[0]!.fail(new Error("The rich diff couldn't be prepared."));
    await settled();
    expect(store.states.get(PATH)).toEqual({
      status: "failed",
      message: "The rich diff couldn't be prepared.",
      previous: undefined,
    });
    store.retry(PATH);
    await settled();
    calls[1]!.finish();
    await settled();
    expect(store.states.get(PATH)).toMatchObject({ status: "ready" });
  });

  it("reports a file beyond the limits as unavailable", async () => {
    const { computer, calls } = manualComputer();
    const store = new MarkdownDiffStore({ computer });
    store.request(PATH, fullDiff("A.", "B."));
    await settled();
    calls[0]!.finish({ status: "tooLarge", message: "Too large." });
    await settled();
    expect(store.states.get(PATH)).toEqual({ status: "unavailable", message: "Too large." });
  });

  it("loads a patch's full text before comparing, and fails when that load fails", async () => {
    const { computer, calls } = manualComputer();
    const loadFullText = vi
      .fn()
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValue({
        oldFile: { name: PATH, contents: "Old.\n\nKept." },
        newFile: { name: PATH, contents: "New.\n\nKept." },
      });
    const store = new MarkdownDiffStore({ computer, loadFullText });
    const fileDiff = patchDiff();
    store.request(PATH, fileDiff);
    await settled();
    expect(store.states.get(PATH)).toMatchObject({
      status: "failed",
      message: FULL_TEXT_FAILED_MESSAGE,
    });
    store.retry(PATH);
    await settled();
    expect(calls[0]!.request).toEqual({ before: "Old.\n\nKept.", after: "New.\n\nKept." });
  });

  it.each([
    ["an added file", "new", true, { before: null, after: "# Title\n\nBody.\n" }],
    ["a deleted file", "deleted", true, { before: "# Title\n\nBody.\n", after: null }],
    [
      "an added file in a review that can't load full text",
      "new",
      false,
      { before: null, after: "# Title\n\nBody.\n" },
    ],
  ] as const)(
    "previews %s from its patch, which holds the whole file, without loading it",
    async (_name, change, withLoader, text) => {
      const { computer, calls } = manualComputer();
      const loadFullText = vi.fn().mockRejectedValue(new Error("no such file at the base"));
      const store = new MarkdownDiffStore({
        computer,
        ...(withLoader ? { loadFullText } : {}),
      });
      const fileDiff = wholeFilePatch(change, ["# Title", "", "Body."]);
      expect(fileDiff.isPartial).toBe(true);
      store.request(PATH, fileDiff);
      await settled();
      expect(loadFullText).not.toHaveBeenCalled();
      expect(calls.map((call) => call.request)).toEqual([text]);
      calls[0]!.finish();
      await settled();
      expect(store.states.get(PATH)).toMatchObject({ status: "ready" });
    },
  );

  it("still loads an added file whose patch leaves lines out", async () => {
    const { computer } = manualComputer();
    const loadFullText = vi.fn().mockRejectedValue(new Error("offline"));
    const store = new MarkdownDiffStore({ computer, loadFullText });
    const fileDiff = wholeFilePatch("new", ["# Title", "", "Body."]);
    fileDiff.hunks[0]!.additionCount += 1; // the patch says the file has a line it doesn't show
    store.request(PATH, fileDiff);
    await settled();
    expect(loadFullText).toHaveBeenCalledOnce();
    expect(store.states.get(PATH)).toMatchObject({
      status: "failed",
      message: FULL_TEXT_FAILED_MESSAGE,
    });
  });

  it("can't preview a patch when the review has no way to load full text", async () => {
    const { computer } = manualComputer();
    const store = new MarkdownDiffStore({ computer });
    store.request(PATH, patchDiff());
    await settled();
    expect(store.states.get(PATH)).toEqual({
      status: "unavailable",
      message: NO_FULL_TEXT_MESSAGE,
    });
  });

  it("prepares the preview again when full text comes back after a patch it couldn't preview", async () => {
    const { computer, calls } = manualComputer();
    const store = new MarkdownDiffStore({ computer });
    const full = fullDiff("Old.", "New.");
    store.request(PATH, full);
    await settled();
    calls[0]!.finish();
    await settled();
    expect(store.states.get(PATH)).toMatchObject({ status: "ready" });

    store.request(PATH, patchDiff());
    await settled();
    expect(store.states.get(PATH)).toEqual({
      status: "unavailable",
      message: NO_FULL_TEXT_MESSAGE,
    });

    // The same full text again doesn't reuse the patch's "unavailable".
    store.request(PATH, full);
    await settled();
    expect(calls).toHaveLength(2);
    calls[1]!.finish();
    await settled();
    expect(store.states.get(PATH)).toMatchObject({ status: "ready" });
  });

  it("cancels work and stops publishing once disposed", async () => {
    const { computer, calls } = manualComputer();
    const store = new MarkdownDiffStore({ computer });
    const listener = vi.fn();
    store.subscribe(listener);
    store.request(PATH, fullDiff("A.", "B."));
    await settled();
    listener.mockClear();
    store.dispose();
    expect(calls[0]!.signal?.aborted).toBe(true);
    expect(computer.dispose).toHaveBeenCalled();
    store.request(PATH, fullDiff("A.", "C."));
    await settled();
    expect(listener).not.toHaveBeenCalled();
  });
});
