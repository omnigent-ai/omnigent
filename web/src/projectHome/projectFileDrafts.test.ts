// Guards sharing of pending submissions across viewers for the same project file draft revision.
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  acknowledgeProjectFileDraft,
  acknowledgeProjectFileEditDraft,
  getProjectFileDraftSubmission,
  readProjectFileDraft,
  submitProjectFileDraft,
  updateProjectFileDraft,
} from "./projectFileDrafts";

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

describe("project file drafts during read refusal", () => {
  const owner = "owner@example.test";
  const nativeRead = Storage.prototype.getItem;

  afterEach(() => {
    vi.restoreAllMocks();
    window.sessionStorage.clear();
  });

  function refuseRead(storageKey: string) {
    return vi.spyOn(Storage.prototype, "getItem").mockImplementation(function (
      this: Storage,
      entryKey,
    ) {
      if (entryKey === storageKey) throw new Error("Storage read refused");
      return nativeRead.call(this, entryKey);
    });
  }

  it("persists acknowledgements immediately for a fully loaded draft", () => {
    const scope = ["project", "file", owner] as const;
    const submitted = updateProjectFileDraft(
      "project",
      "file",
      { body: "First", edits: { other: "Keep edit" } },
      owner,
    );
    const storageKey = window.sessionStorage.key(0)!;
    expect(JSON.parse(window.sessionStorage.getItem(storageKey)!).value.body).toBe("First");
    refuseRead(storageKey);
    expect(acknowledgeProjectFileDraft(...scope, submitted.revision, "First")).toBe(true);
    expect(JSON.parse(nativeRead.call(window.sessionStorage, storageKey)!).value).toMatchObject({
      body: "",
      edits: submitted.edits,
      editRevisions: submitted.editRevisions,
    });
    expect(acknowledgeProjectFileEditDraft(...scope, "other", submitted.editRevisions?.other)).toBe(
      true,
    );
    expect(nativeRead.call(window.sessionStorage, storageKey)).toBeNull();
  });

  it("persists updates to a loaded draft across refresh while reads fail", async () => {
    const project = "loaded-project";
    const saved = updateProjectFileDraft(
      project,
      "file",
      { body: "First", edits: { other: "Keep" } },
      owner,
    );
    expect(readProjectFileDraft(project, "file", owner)).toEqual(saved);
    const refusal = refuseRead(window.sessionStorage.key(0)!);
    const updated = updateProjectFileDraft(project, "file", { body: "Second" }, owner);
    vi.resetModules();
    const refreshed = await import("./projectFileDrafts");
    refusal.mockRestore();
    expect(refreshed.readProjectFileDraft(project, "file", owner)).toEqual({
      ...saved,
      body: "Second",
      revision: updated.revision,
    });
  });

  const partialAcknowledgements = [
    "POST",
    "PATCH",
    "different body",
    "different revision",
    "different selection",
    "different edit revision",
    "retry write",
  ];
  it.each(partialAcknowledgements)(
    "recovers a partial acknowledgement after refresh: %s",
    async (scenario) => {
      const project = `refresh-${scenario}`;
      const scope = [project, "file", owner] as const;
      const body = scenario === "different body" ? "Unrelated" : "First";
      const selection =
        scenario === "different selection"
          ? { start_index: 1, end_index: 3, anchor_content: "ab" }
          : null;
      const saved = updateProjectFileDraft(
        project,
        "file",
        { body, selection, edits: { first: "Edited", other: "Keep edit" } },
        owner,
      );
      const storageKey = window.sessionStorage.key(0)!;
      vi.resetModules();
      const cold = await import("./projectFileDrafts");
      const refusal = refuseRead(storageKey);
      const editing = scenario === "PATCH" || scenario === "different edit revision";
      const form = editing ? { edits: { first: "Edited" } } : { body: "First" };
      // A mounted form can supply its own revision without knowing the other drafts.
      const fallback = scenario.endsWith("revision")
        ? undefined
        : {
            body: "First",
            revision: saved.revision,
            selection: null,
            edits: { first: "Edited" },
            editRevisions: { first: saved.editRevisions!.first },
          };
      const submitted = cold.updateProjectFileDraft(project, "file", form, owner, fallback);
      expect(submitted.edits.other).toBeUndefined();
      if (!editing) {
        expect(cold.acknowledgeProjectFileDraft(...scope, submitted.revision, "First")).toBe(true);
      } else {
        expect(
          cold.acknowledgeProjectFileEditDraft(...scope, "first", submitted.editRevisions?.first),
        ).toBe(true);
      }
      expect(JSON.parse(nativeRead.call(window.sessionStorage, storageKey)!).value).toEqual(saved);

      vi.resetModules();
      let refreshed = await import("./projectFileDrafts");
      refusal.mockRestore();
      if (scenario === "retry write") {
        const refusedWrite = vi.spyOn(Storage.prototype, "setItem").mockImplementationOnce(() => {
          throw new Error("Storage write refused");
        });
        expect(refreshed.readProjectFileDraft(...scope)?.body).toBe("");
        refusedWrite.mockRestore();
        expect(JSON.parse(window.sessionStorage.getItem(storageKey)!).value).toEqual(saved);
        vi.resetModules();
        refreshed = await import("./projectFileDrafts");
      }
      const recovered = refreshed.readProjectFileDraft(...scope);
      if (scenario.startsWith("different")) {
        expect(recovered).toEqual(saved);
      } else if (!editing) {
        expect(recovered).toMatchObject({
          body: "",
          selection: null,
          edits: saved.edits,
          editRevisions: saved.editRevisions,
        });
      } else {
        expect(recovered).toEqual({
          ...saved,
          edits: { other: "Keep edit" },
          editRevisions: { other: saved.editRevisions?.other },
        });
      }
      expect(JSON.parse(window.sessionStorage.getItem(storageKey)!).value).toEqual(recovered);
      expect(window.sessionStorage.length).toBe(1);
    },
  );

  it("keeps an acknowledgement scoped to its file and project for identical bodies", async () => {
    const project = "scoped-project";
    const body = "Same comment";
    const scope = [project, "file", owner] as const;
    const saved = updateProjectFileDraft(project, "file", { body }, owner);
    const storageKey = window.sessionStorage.key(0)!;
    const sibling = updateProjectFileDraft(project, "sibling", { body }, owner);
    const other = updateProjectFileDraft("other-project", "file", { body }, owner);

    vi.resetModules();
    const cold = await import("./projectFileDrafts");
    const refusal = refuseRead(storageKey);
    const submitted = cold.updateProjectFileDraft(project, "file", { body }, owner, saved);
    expect(cold.acknowledgeProjectFileDraft(...scope, submitted.revision, body)).toBe(true);
    refusal.mockRestore();

    vi.resetModules();
    const refreshed = await import("./projectFileDrafts");
    expect(window.sessionStorage.length).toBe(4);
    const beforeRecovery = { ...window.sessionStorage };
    expect(refreshed.readProjectFileDraft(project, "sibling", owner)).toEqual(sibling);
    expect(refreshed.readProjectFileDraft("other-project", "file", owner)).toEqual(other);
    expect({ ...window.sessionStorage }).toEqual(beforeRecovery);
    expect(refreshed.readProjectFileDraft(...scope)).toBeNull();
    expect(window.sessionStorage.length).toBe(2);
  });

  it("merges only changed edits and their acknowledgements from a cold cache", () => {
    const project = "cold-project";
    const key = JSON.stringify([owner, project, "file"]);
    const storageKey = `omnigent:review-drafts:v1:project-file-comments:${encodeURIComponent(key)}`;
    const comment = {
      body: "Unseen",
      revision: "original",
      selection: { start_index: 1, end_index: 2, anchor_content: "a" },
    };
    const value = {
      ...comment,
      edits: { first: "Old edit", second: "Old second", other: "Untouched" },
      editRevisions: { first: "one", second: "two", other: "three" },
    };
    window.sessionStorage.setItem(storageKey, JSON.stringify({ v: 1, key, value }));
    const refusal = refuseRead(storageKey);
    const next = updateProjectFileDraft(
      project,
      "file",
      { body: comment.body, edits: { first: "New edit", second: "Submitted" } },
      owner,
    );
    expect(acknowledgeProjectFileDraft(project, "file", owner, next.revision, comment.body)).toBe(
      true,
    );
    expect(
      acknowledgeProjectFileEditDraft(project, "file", owner, "second", next.editRevisions?.second),
    ).toBe(true);
    refusal.mockRestore();
    expect(JSON.parse(window.sessionStorage.getItem(storageKey)!).value).toEqual(value);
    const recovered = readProjectFileDraft(project, "file", owner);
    expect(recovered).toEqual({
      ...comment,
      edits: { ...value.edits, first: "New edit" },
      editRevisions: { ...value.editRevisions, first: next.editRevisions?.first },
    });
    expect(JSON.parse(window.sessionStorage.getItem(storageKey)!).value).toEqual(recovered);
  });
});
