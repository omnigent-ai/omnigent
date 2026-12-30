import { describe, expect, it } from "vitest";

import { pullRequestAgentAskMessage } from "./pullRequestAgentAsk";

const URL = "https://github.com/acme/app/pull/6000";
const INSTRUCTION =
  "Fix the cause rather than skipping or weakening tests, push to the PR's own branch, and say what changed.";

function run(name: string, url: string | null = null) {
  return { name, bucket: "failing" as const, url };
}

describe("pullRequestAgentAskMessage", () => {
  it("names no message when nothing asks for the agent", () => {
    expect(pullRequestAgentAskMessage({ url: URL })).toBeNull();
  });

  it("names the failing jobs with their run links", () => {
    const message = pullRequestAgentAskMessage({
      url: URL,
      checks: {
        failing: 2,
        runs: [run("e2e", "https://github.com/acme/app/actions/run/1"), run("unit tests")],
      },
    });
    expect(message).toContain(
      "- The CI checks are failing: [`e2e`](https://github.com/acme/app/actions/run/1), `unit tests`.",
    );
  });

  it("names at most ten jobs and counts the rest", () => {
    const message = pullRequestAgentAskMessage({
      url: URL,
      checks: {
        failing: 12,
        runs: Array.from({ length: 12 }, (_, index) => run(`job ${index + 1}`)),
      },
    });
    expect(message).toContain("`job 10`");
    expect(message).not.toContain("`job 11`");
    expect(message).toContain(", and 2 more.");
    // No job names loaded still says the checks fail.
    expect(pullRequestAgentAskMessage({ url: URL, checks: { failing: 3, runs: [] } })).toContain(
      "- The CI checks are failing.\n",
    );
  });

  it("keeps a hostile job name one readable line", () => {
    const message = pullRequestAgentAskMessage({
      url: URL,
      checks: {
        failing: 2,
        runs: [
          run("build\nand\tpublish\trelease"),
          run("weird\u0007control\u001bchars"),
          run("back`tick`name"),
          run("x".repeat(120)),
        ],
      },
    });
    expect(message).toContain("`build and publish release`");
    expect(message).toContain("`back'tick'name`");
    expect(message).toContain(`\`${"x".repeat(80)}…\``);
    // Every name stayed one line: no control character survives inside a span.
    for (const name of message?.match(/`[^`]*`/gu) ?? []) {
      expect(name).toMatch(/^`[^`\p{Control}]*`$/u);
    }
    // Duplicates drop, and only https run URLs become links.
    expect(
      pullRequestAgentAskMessage({
        url: URL,
        checks: {
          failing: 3,
          runs: [run("e2e", "javascript:alert(1)"), run("e2e"), run("e2e"), run(" \n\t ")],
        },
      }),
    ).toContain("- The CI checks are failing: `e2e`, and 2 more.");
  });

  it("asks the base branch be resolved on conflict", () => {
    const message = pullRequestAgentAskMessage({
      url: URL,
      mergeStateStatus: "DIRTY",
      baseRef: "main",
    });
    expect(message?.startsWith(`Please fix this pull request: ${URL}\n`)).toBe(true);
    expect(message).toContain("- The branch conflicts with `main`; resolve the conflict.\n");
    expect(message?.endsWith(INSTRUCTION)).toBe(true);
    expect(pullRequestAgentAskMessage({ url: URL, mergeStateStatus: "DIRTY" })).toContain(
      "- The branch conflicts with the base branch; resolve the conflict.",
    );
    // Other merge states aren't conflicts.
    expect(pullRequestAgentAskMessage({ url: URL, mergeStateStatus: "BLOCKED" })).toBeNull();
  });

  it("counts the unresolved conversations when their number is known", () => {
    expect(pullRequestAgentAskMessage({ url: URL, unresolvedConversations: 1 })).toContain(
      "- The PR has 1 unresolved conversation to answer.\n",
    );
    // A known count stands in for the review verdict, which it already reflects.
    expect(
      pullRequestAgentAskMessage({ url: URL, unresolvedConversations: 2, changesRequested: true }),
    ).not.toContain("reviewer asked for changes");
  });

  it("asks the review feedback be answered when changes were requested", () => {
    expect(pullRequestAgentAskMessage({ url: URL, changesRequested: true })).toBe(
      `Please fix this pull request: ${URL}\n` +
        "- A reviewer asked for changes; there is review feedback to answer on the PR.\n" +
        INSTRUCTION,
    );
  });

  it("carries every problem the PR has, then the instruction", () => {
    const message = pullRequestAgentAskMessage({
      url: URL,
      checks: { failing: 1, runs: [run("e2e")] },
      mergeStateStatus: "DIRTY",
      baseRef: "main",
      unresolvedConversations: 2,
    });
    expect(message?.startsWith(`Please fix this pull request: ${URL}\n`)).toBe(true);
    expect(message).toContain("- The CI checks are failing: `e2e`.\n");
    expect(message).toContain("- The branch conflicts with `main`; resolve the conflict.\n");
    expect(message).toContain("- The PR has 2 unresolved conversations to answer.\n");
    expect(message?.endsWith(INSTRUCTION)).toBe(true);
  });
});
