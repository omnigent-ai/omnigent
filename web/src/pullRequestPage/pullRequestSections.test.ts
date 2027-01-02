// @vitest-environment node
import { describe, expect, it } from "vitest";

import type { PullRequestChangedFile } from "@/newPullRequestPage/hooks/usePullRequests";

import {
  changedFilesTabCount,
  changesTabCount,
  pullRequestLineTotals,
  pullRequestPageSections,
} from "./pullRequestSections";

const file = (path: string) =>
  ({
    path,
    name: path,
    status: "modified",
    lines_added: 1,
    lines_removed: 0,
  }) as unknown as PullRequestChangedFile;

describe("changedFilesTabCount", () => {
  it("is unknown until the changed files are read, or where they can't be", () => {
    expect(changedFilesTabCount(undefined)).toEqual({});
    expect(changedFilesTabCount({ available: false, data: [] })).toEqual({});
  });

  it("counts GitHub's total where it gives one, even when the list was cut short", () => {
    expect(
      changedFilesTabCount({ available: true, data: [file("a")], has_more: true, total_count: 7 }),
    ).toEqual({ count: 7 });
  });

  it("counts the listed files, as a lower bound when the list was cut short", () => {
    expect(changedFilesTabCount({ available: true, data: [file("a"), file("b")] })).toEqual({
      count: 2,
    });
    expect(
      changedFilesTabCount({ available: true, data: [file("a"), file("b")], has_more: true }),
    ).toEqual({ count: 2, partial: true });
    expect(changedFilesTabCount({ available: true, data: [] })).toEqual({ count: 0 });
  });
});

describe("changesTabCount", () => {
  it("counts GitHub's file total from the PR's first read, before the files are read", () => {
    expect(changesTabCount({ changed_files: 4 }, undefined)).toEqual({ count: 4 });
  });

  it("keeps GitHub's PR total once the files are read, even where the list counts others", () => {
    expect(
      changesTabCount(
        { changed_files: 4 },
        { available: true, data: [file("a"), file("b")], has_more: true },
      ),
    ).toEqual({ count: 4 });
  });

  it("counts the changed files where the PR's read has no total", () => {
    const data = { available: true, data: [file("a"), file("b")] };
    expect(changesTabCount({}, data)).toEqual({ count: 2 });
    expect(changesTabCount({ changed_files: null }, data)).toEqual({ count: 2 });
    expect(changesTabCount({ changed_files: -1 }, undefined)).toEqual({});
  });
});

describe("pullRequestLineTotals", () => {
  const fromFiles = () => ({ added: 9, removed: 9 });

  it("shows GitHub's totals from the PR's first read, without waiting for the files", () => {
    expect(pullRequestLineTotals({ additions: 120, deletions: 7 }, () => undefined)).toEqual({
      added: 120,
      removed: 7,
    });
    // GitHub's totals win over the files' own sums, so the header doesn't change as they load.
    expect(pullRequestLineTotals({ additions: 120, deletions: 7 }, fromFiles)).toEqual({
      added: 120,
      removed: 7,
    });
    expect(pullRequestLineTotals({ additions: 0, deletions: 0 }, fromFiles)).toEqual({
      added: 0,
      removed: 0,
    });
  });

  it("sums the changed files where the PR's read lacks either total", () => {
    expect(pullRequestLineTotals({}, fromFiles)).toEqual({ added: 9, removed: 9 });
    expect(pullRequestLineTotals({ additions: 120, deletions: null }, fromFiles)).toEqual({
      added: 9,
      removed: 9,
    });
    expect(pullRequestLineTotals({ additions: 1.5, deletions: 2 }, () => undefined)).toBe(
      undefined,
    );
  });
});

describe("pullRequestPageSections", () => {
  it("gives Changes its count once known", () => {
    const sections = pullRequestPageSections({
      tabs: {
        shown: "summary",
        select: () => {},
        commits: { shown: true, count: 3 },
        changes: { count: 12 },
      },
    });
    expect(sections.map(({ id, count }) => [id, count])).toEqual([
      ["summary", undefined],
      ["commits", 3],
      ["changes", 12],
    ]);
  });
});
