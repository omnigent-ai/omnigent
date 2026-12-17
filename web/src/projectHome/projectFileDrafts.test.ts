// Guards project file drafts across concurrent submissions and storage failures.
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  acknowledgeProjectFileDraft,
  acknowledgeProjectFileEditDraft,
  DELETED_PROJECT_FILE_COMMENT,
  readProjectFileDraft,
  submitProjectFileDraft,
  updateProjectFileDraft,
} from "./projectFileDrafts";

it("keeps a refused submission independent of other scopes and newer revisions", async () => {
  const owner = "owner@example.test";
  const refused = submitProjectFileDraft("project", "file", owner, "revision", async () => false);
  const post = async () => true;
  const results = await Promise.all([
    refused,
    submitProjectFileDraft("other-project", "file", owner, "revision", post),
    submitProjectFileDraft("project", "other-file", owner, "revision", post),
    submitProjectFileDraft("project", "file", "other@example.test", "revision", post),
    submitProjectFileDraft("project", "file", owner, "newer-revision", post),
  ]);
  expect(results).toEqual([false, true, true, true, true]);
});

describe("project file drafts during storage failures", () => {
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

  it.each(["POST", "DELETE"])(
    "recovers the saved forms after %s while a newer draft exceeds quota",
    async (method) => {
      const project = `quota-${method}`;
      const scope = [project, "file", owner] as const;
      const saved = updateProjectFileDraft(
        project,
        "file",
        { body: "First", edits: { first: "Edited", other: "Keep edit" } },
        owner,
      );
      const nativeWrite = Storage.prototype.setItem;
      vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (
        this: Storage,
        key,
        value,
      ) {
        if (value.length > 1024) throw new Error("Quota exceeded");
        nativeWrite.call(this, key, value);
      });
      const large = "x".repeat(2048);
      const change =
        method === "POST"
          ? { selection: { start_index: 0, end_index: large.length, anchor_content: large } }
          : { body: large };
      const newer = updateProjectFileDraft(project, "file", change, owner);
      const edits = method === "POST" ? saved.edits : { other: "Keep edit" };
      const editRevisions =
        method === "POST" ? saved.editRevisions : { other: saved.editRevisions?.other };
      if (method === "POST") {
        expect(acknowledgeProjectFileDraft(...scope, saved.revision, saved.body)).toBe(false);
      } else {
        acknowledgeProjectFileEditDraft(...scope, "first", DELETED_PROJECT_FILE_COMMENT);
      }
      expect(readProjectFileDraft(...scope)).toEqual({ ...newer, edits, editRevisions });

      vi.resetModules();
      const refreshed = await import("./projectFileDrafts");
      const recovered = refreshed.readProjectFileDraft(...scope);
      expect(recovered).toMatchObject({
        body: method === "POST" ? "" : saved.body,
        selection: null,
      });
      expect(recovered?.edits).toEqual(edits);
      expect(recovered?.editRevisions).toEqual(editRevisions);
    },
  );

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

  it("merges only changed edits and their acknowledgements from a cold cache", async () => {
    const project = "cold-project";
    const scope = [project, "file", owner] as const;
    const key = JSON.stringify([owner, project, "file"]);
    const storageKey = `omnigent:review-drafts:v1:project-file-comments:${encodeURIComponent(key)}`;
    const comment = {
      body: "Unseen",
      revision: "original",
      selection: { start_index: 1, end_index: 2, anchor_content: "a" },
    };
    const survivors = {
      ...comment,
      edits: { first: "Old edit", second: "Old second", other: "Untouched" },
      editRevisions: { first: "one", second: "two", other: "three" },
    };
    const stored = {
      ...survivors,
      edits: { ...survivors.edits, deleted: "Unseen edit" },
      editRevisions: { ...survivors.editRevisions, deleted: "four" },
    };
    window.sessionStorage.setItem(storageKey, JSON.stringify({ v: 1, key, value: stored }));
    const refusal = refuseRead(storageKey);
    expect(acknowledgeProjectFileEditDraft(...scope, "deleted", DELETED_PROJECT_FILE_COMMENT)).toBe(
      true,
    );
    vi.resetModules();
    const refreshed = await import("./projectFileDrafts");
    const next = refreshed.updateProjectFileDraft(
      project,
      "file",
      { body: comment.body, edits: { first: "New edit", second: "Submitted" } },
      owner,
    );
    expect(refreshed.acknowledgeProjectFileDraft(...scope, next.revision, comment.body)).toBe(true);
    expect(
      refreshed.acknowledgeProjectFileEditDraft(...scope, "second", next.editRevisions?.second),
    ).toBe(true);
    refusal.mockRestore();
    expect(JSON.parse(window.sessionStorage.getItem(storageKey)!).value).toEqual(stored);
    const recovered = refreshed.readProjectFileDraft(...scope);
    expect(recovered).toEqual({
      ...comment,
      edits: { ...survivors.edits, first: "New edit" },
      editRevisions: { ...survivors.editRevisions, first: next.editRevisions?.first },
    });
    expect(JSON.parse(window.sessionStorage.getItem(storageKey)!).value).toEqual(recovered);
    expect(window.sessionStorage.length).toBe(1);
  });
});
