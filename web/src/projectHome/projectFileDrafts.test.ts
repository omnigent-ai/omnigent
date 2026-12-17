// Guards sharing of pending submissions across viewers for the same project file draft revision.
import { describe, expect, it, vi } from "vitest";
import { getProjectFileDraftSubmission, submitProjectFileDraft } from "./projectFileDrafts";

describe("project file draft submissions", () => {
  const scope = ["project", "file", "owner@example.test", "revision"] as const;

  it.each([true, false, "rejected"] as const)(
    "shares a pending revision and releases it after %s",
    async (outcome) => {
      let resolve!: (saved: boolean) => void;
      let reject!: (error: Error) => void;
      const pending = new Promise<boolean>((resolveSubmission, rejectSubmission) => {
        resolve = resolveSubmission;
        reject = rejectSubmission;
      });
      const submit = vi.fn(() => pending);
      const duplicate = vi.fn(async () => true);
      const submission = submitProjectFileDraft(...scope, submit);
      expect(getProjectFileDraftSubmission(...scope)).toBe(submission);
      expect(submitProjectFileDraft(...scope, duplicate)).toBe(submission);
      await Promise.resolve();
      expect(submit).toHaveBeenCalledTimes(1);
      expect(duplicate).not.toHaveBeenCalled();

      if (outcome === "rejected") {
        const rejected = expect(submission).rejects.toThrow("POST failed");
        reject(new Error("POST failed"));
        await rejected;
      } else {
        resolve(outcome);
        expect(await submission).toBe(outcome);
      }
      expect(getProjectFileDraftSubmission(...scope)).toBeUndefined();
      expect(await submitProjectFileDraft(...scope, duplicate)).toBe(true);
      expect(duplicate).toHaveBeenCalledTimes(1);
    },
  );

  it.each([
    ["other-project", "file", "owner@example.test", "revision"],
    ["project", "other-file", "owner@example.test", "revision"],
    ["project", "file", "other@example.test", "revision"],
    ["project", "file", "owner@example.test", "newer-revision"],
    ["project", "file", "owner@example.test", undefined],
  ] as const)(
    "keeps submissions separate for %s / %s / %s / %s",
    async (project, file, owner, revision) => {
      const otherScope = [project, file, owner, revision] as const;
      let resolve!: (saved: boolean) => void;
      const pending = new Promise<boolean>((resolveSubmission) => {
        resolve = resolveSubmission;
      });
      const submission = submitProjectFileDraft(...scope, () => pending);
      const other = vi.fn(async () => true);
      expect(await submitProjectFileDraft(...otherScope, other)).toBe(true);
      expect(other).toHaveBeenCalledTimes(1);
      expect(getProjectFileDraftSubmission(...scope)).toBe(submission);
      resolve(true);
      await submission;
    },
  );
});
