import { MethodOptions_IdempotencyLevel } from "@bufbuild/protobuf/wkt";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { WorkspaceService } from "@/gen/omnigent/api/workspace/v1alpha1/workspace_pb";
import {
  pullRequestIntegrations,
  registerPullRequestIntegrations,
  restorePullRequestIntegrations,
} from "@/lib/pullRequestIntegrations";
import { pullRequestNativeStackQueryOptions } from "@/hooks/usePullRequestNativeStack";
import { nativeStackMergeHandoff } from "@/pullRequestPage/nativeStackMerge";
import { pullRequestOwnStackView } from "@/pullRequestPage/usePullRequestStack";

import type { NativeStackAnswer } from "./nativeStack";
import {
  GITHUB_NATIVE_STACK_SOURCE,
  readPullRequestStack,
  readStackSource,
  setStackSourceReadForTests,
  stackSources,
} from "./nativeStackHost";
import {
  GITHUB_NATIVE_SOURCE_ID,
  mergeStackSources,
  type PullRequestStackSource,
  STACK_SOURCE_METHODS,
  type StackSourceAnswer,
} from "./stackSource";

const url = (number: number) => `https://github.com/acme/app/pull/${number}`;
const SELF = { url: url(102), host: "github.com", repository: "acme/app", number: 102 };

/** A stack of 101 and 102, as a source answers it, or no stack for the PR. */
function answerFor(stacked: boolean): StackSourceAnswer {
  const member = (number: number) => ({
    url: url(number),
    number,
    state: "OPEN",
    isDraft: false,
    headRefName: `stack/${number}`,
  });
  const answer: NativeStackAnswer = stacked
    ? {
        stackEntry: { position: 2 },
        stack: {
          id: "STACK_1",
          number: 1,
          size: 2,
          baseRefName: "main",
          entries: {
            hasNextPage: false,
            nodes: [
              { position: 1, pullRequest: member(101) },
              { position: 2, pullRequest: member(102) },
            ],
          },
        },
      }
    : { stackEntry: null, stack: null };
  return { viewer: "octo", answer };
}

/** A source that takes the host's answer as already parsed, or refuses one of another shape. */
const sourceNamed = (id: string, extra: object = {}): PullRequestStackSource => ({
  id,
  hostMethod: "getPullRequestNativeStack",
  fromWire: (wire) =>
    wire && typeof wire === "object" && "answer" in wire ? (wire as StackSourceAnswer) : undefined,
  ...extra,
});

const transport = vi.fn<(sessionId: string, method: string, prUrl: string) => Promise<unknown>>();
let saved = pullRequestIntegrations();
beforeEach(() => {
  saved = pullRequestIntegrations();
  transport.mockReset();
  setStackSourceReadForTests(transport);
});
afterEach(() => {
  restorePullRequestIntegrations(saved);
  setStackSourceReadForTests(null);
});

describe("stack source methods", () => {
  it("allows only methods workspace.proto marks as having no side effects", () => {
    expect(Object.isFrozen(STACK_SOURCE_METHODS)).toBe(true);
    for (const method of STACK_SOURCE_METHODS) {
      expect(WorkspaceService.method[method].idempotency).toBe(
        MethodOptions_IdempotencyLevel.NO_SIDE_EFFECTS,
      );
    }
  });

  it("never registers a source that names a write method, and never calls one forced in", async () => {
    const report = vi.fn();
    const writers = ["mergePullRequest", "enqueuePullRequest", "setPullRequestState"].map(
      (method) => sourceNamed(`writes-${method}`, { hostMethod: method }),
    );
    expect(mergeStackSources([], writers, report)).toEqual([]);
    expect(report).toHaveBeenCalledTimes(3);

    await Promise.all(
      writers.flatMap((writer) => [
        expect(readStackSource(writer, "s1", SELF.url)).rejects.toThrow(/may not call/),
        expect(readPullRequestStack([writer], "s1", SELF)).rejects.toThrow(/may not call/),
      ]),
    );
    expect(transport).not.toHaveBeenCalled();
  });

  it("calls the source's method for the page's session and PR only, whatever else it carries", async () => {
    transport.mockResolvedValue(answerFor(true));
    const source = sourceNamed("example", {
      sessionId: "s2",
      prUrl: url(999),
      read: () => Promise.resolve(answerFor(false)),
    });
    const read = await readStackSource(source, "s1", SELF.url);
    expect(transport.mock.calls).toEqual([
      ["s1", "getPullRequestNativeStack", SELF.url, undefined],
    ]);
    expect(read).toMatchObject({ viewer: "octo", sourceId: "example" });
  });
});

describe("registering stack sources", () => {
  it("reports and skips an entry that isn't a source, keeping the rest", () => {
    const report = vi.fn();
    const example = sourceNamed("example");
    const entries = [null, undefined, "example", example] as unknown as PullRequestStackSource[];
    expect(mergeStackSources([], entries, report)).toEqual([example]);
    expect(report).toHaveBeenCalledTimes(3);
    expect(report).toHaveBeenCalledWith(expect.stringMatching(/isn't a source/));
  });

  it("keeps GitHub's id for GitHub's own source, first, and one source per id", () => {
    const report = vi.fn();
    const example = sourceNamed("example");
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      registerPullRequestIntegrations({
        stackSources: [
          sourceNamed(GITHUB_NATIVE_SOURCE_ID),
          example,
          sourceNamed("example", { fromWire: () => undefined }),
        ],
      });
      expect(error).toHaveBeenCalledWith(expect.stringMatching(/reserved/));
      expect(error).toHaveBeenCalledWith(expect.stringMatching(/another source has its id/));
    } finally {
      error.mockRestore();
    }
    // The first source with an id is the one kept, its parser too.
    expect(stackSources()).toEqual([GITHUB_NATIVE_STACK_SOURCE, example]);
    expect(stackSources()[1]).toBe(example);
    expect(stackSources()[0]).toBe(GITHUB_NATIVE_STACK_SOURCE);
    expect(mergeStackSources([], [sourceNamed(GITHUB_NATIVE_SOURCE_ID)], report)).toEqual([]);
    expect(report).toHaveBeenCalledWith(expect.stringMatching(/reserved/));
  });

  it("refuses GitHub's id on a later registration too, and replaces only the source re-registered", () => {
    const first = sourceNamed("example");
    const other = sourceNamed("other");
    const reloaded = sourceNamed("example", { fromWire: () => undefined });
    const spoof = sourceNamed(GITHUB_NATIVE_SOURCE_ID, { fromWire: () => answerFor(true) });
    const error = vi.spyOn(console, "error").mockImplementation(() => {});
    try {
      registerPullRequestIntegrations({ stackSources: [first, other] });
      registerPullRequestIntegrations({ stackSources: [spoof, reloaded] });
      expect(stackSources()).toEqual([GITHUB_NATIVE_STACK_SOURCE, reloaded, other]);
      expect(error).toHaveBeenCalledWith(expect.stringMatching(/reserved/));
    } finally {
      error.mockRestore();
    }
  });
});

describe("readPullRequestStack", () => {
  it("reads sources in order and stops at the first that says the PR is stacked", async () => {
    const asked: string[] = [];
    const answering = (id: string, answer: unknown): PullRequestStackSource =>
      sourceNamed(id, {
        fromWire: () => {
          asked.push(id);
          return answer as StackSourceAnswer | undefined;
        },
      });
    transport.mockResolvedValue(null);
    const read = await readPullRequestStack(
      [
        answering("first", answerFor(false)),
        answering("malformed", undefined),
        answering("second", answerFor(true)),
        answering("third", answerFor(true)),
      ],
      "s1",
      SELF,
    );
    expect(asked).toEqual(["first", "malformed", "second"]);
    // Every source names the same method, so the host is asked once.
    expect(transport).toHaveBeenCalledTimes(1);
    expect(read?.sourceId).toBe("second");
  });

  it("stamps every source's answer with when the shared call was sent", async () => {
    let now = 1_000;
    const clock = vi.spyOn(Date, "now").mockImplementation(() => now);
    try {
      transport.mockImplementation(async () => {
        now = 5_000;
        return null;
      });
      const answering = (id: string, stacked: boolean) =>
        sourceNamed(id, { fromWire: () => answerFor(stacked) });
      const read = await readPullRequestStack(
        [answering("first", false), answering("second", true)],
        "s1",
        SELF,
      );
      expect(transport).toHaveBeenCalledTimes(1);
      expect(read).toMatchObject({ sourceId: "second", readAt: 1_000 });
    } finally {
      clock.mockRestore();
    }
  });

  it("answers with the first source's answer where none stacks the PR", async () => {
    transport.mockResolvedValue(answerFor(false));
    const read = await readPullRequestStack([sourceNamed("a"), sourceNamed("b")], "s1", SELF);
    expect(read?.sourceId).toBe("a");
  });

  it("fails when the first source can't answer, so no later source decides", async () => {
    transport.mockRejectedValueOnce(new Error("deadline")).mockResolvedValue(answerFor(true));
    await expect(
      readPullRequestStack([sourceNamed("a"), sourceNamed("b")], "s1", SELF),
    ).rejects.toThrow("deadline");
    expect(transport).toHaveBeenCalledTimes(1);
  });

  it("keeps an earlier source's answer when a later source fails", async () => {
    transport.mockResolvedValue(answerFor(false));
    const failing = sourceNamed("b", {
      fromWire: () => {
        throw new Error("malformed");
      },
    });
    const read = await readPullRequestStack([sourceNamed("a"), failing], "s1", SELF);
    expect(read?.sourceId).toBe("a");
    // A host without stacks is an answer too, which a later failure leaves standing.
    transport.mockResolvedValue({ supported: false });
    await expect(readPullRequestStack([sourceNamed("a"), failing], "s1", SELF)).resolves.toBe(
      undefined,
    );
    await expect(readPullRequestStack([failing, sourceNamed("a")], "s1", SELF)).rejects.toThrow(
      "malformed",
    );
  });

  it("reads no source whose method the session's route doesn't serve", () => {
    registerPullRequestIntegrations({ stackSources: [sourceNamed("example")] });
    const served = (getPullRequestNativeStack: boolean) =>
      pullRequestNativeStackQueryOptions(
        "s1",
        SELF.url,
        "rev",
        { getPullRequestNativeStack },
        "u1",
      );
    expect(served(false).readable).toBe(false);
    expect(served(true).readable).toBe(true);
    expect(served(true).options.queryKey).toContain("example");
  });
});

describe("a registered source's stack", () => {
  const PR = { url: SELF.url, body: null, head_ref: "stack/102" };
  const viewOf = (sourceId: string | undefined) =>
    pullRequestOwnStackView({
      pr: PR,
      native: { read: { ...answerFor(true), sourceId }, members: null, failed: false },
      describedMembers: { kind: "unavailable" },
      selectInPlace: () => true,
    });

  it("shows and moves through the stack, but merges here, never handing off to GitHub", () => {
    const view = viewOf("example");
    expect(view?.previous.kind).toBe("go");
    expect(view?.parse.format).toBe("example");
    expect(nativeStackMergeHandoff(view, SELF.url)).toBeNull();
  });

  it("hands off to GitHub only for GitHub's own source", () => {
    expect(nativeStackMergeHandoff(viewOf(GITHUB_NATIVE_SOURCE_ID), SELF.url)).toEqual({
      url: SELF.url,
      unmergedBelow: 1,
    });
    expect(nativeStackMergeHandoff(viewOf(undefined), SELF.url)).not.toBeNull();
  });
});
