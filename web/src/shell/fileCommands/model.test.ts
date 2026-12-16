import { describe, expect, it } from "vitest";
import { AVAILABLE, HIDDEN, unavailableBecause } from "@/store/paletteCommands";
import {
  FILE_COMMAND_IDS,
  fileCommands,
  fileCommandsById,
  type FileCommandFacts,
  fileShareAvailability,
  type FileShareFacts,
  isShareableWorkspacePath,
  WORKSPACE_FILES_NOT_SHARED_REASON,
  WORKSPACE_SHARING_BLOCKED_REASON,
} from "./model";

function facts(overrides: Partial<FileCommandFacts> = {}): FileCommandFacts {
  return {
    directory: false,
    deleted: false,
    relativePath: "src/main.ts",
    absolutePath: "/repo/src/main.ts",
    openable: true,
    newTabOpenable: true,
    rootable: true,
    linkable: true,
    shareOffered: true,
    share: AVAILABLE,
    revealable: true,
    fileManager: "Finder",
    editors: ["vscode", "cursor"],
    ...overrides,
  };
}

function availableIds(input: FileCommandFacts): string[] {
  return fileCommands(input)
    .filter((command) => command.availability.available)
    .map((command) => command.id);
}

describe("fileCommands", () => {
  it("lists every action once, in full-menu order", () => {
    expect(fileCommands(facts()).map((command) => command.id)).toEqual([...FILE_COMMAND_IDS]);
    expect(Object.keys(fileCommandsById(facts())).sort()).toEqual([...FILE_COMMAND_IDS].sort());
  });

  it("offers everything but the folder root for a local file the surface can open", () => {
    const codeHostLink = { label: "Open in GitHub", url: "https://github.com/a/b/blob/c/d" };
    expect(availableIds(facts({ codeHostLink, previousPath: "src/old.ts" }))).toEqual(
      FILE_COMMAND_IDS.filter((id) => id !== "open-as-root"),
    );
    const byId = fileCommandsById(facts());
    expect(byId.reveal.label).toBe("Show in Finder");
    expect(byId["open-in-cursor"].label).toBe("Open in Cursor");
  });

  it("names the code host action by its link, and hides it without one", () => {
    const linked = fileCommandsById(
      facts({ codeHostLink: { label: "Open in GitHub", url: "https://x/y" } }),
    )["open-on-code-host"];
    expect(linked.label).toBe("Open in GitHub");
    expect(linked.availability).toEqual(AVAILABLE);
    expect(linked.keywords).toEqual(expect.arrayContaining(["github"]));
    expect(fileCommandsById(facts())["open-on-code-host"].availability).toEqual(HIDDEN);
    expect(
      fileCommandsById(facts({ codeHostLink: null }))["open-on-code-host"].availability,
    ).toEqual(HIDDEN);
  });

  it("opens a folder in the file manager but never offers it to the viewer or a link", () => {
    const byId = fileCommandsById(facts({ directory: true }));
    expect(byId.reveal.label).toBe("Open in Finder");
    expect(byId.open.availability).toEqual(HIDDEN);
    expect(byId["open-in-new-tab"].availability).toEqual(HIDDEN);
    expect(byId["open-as-root"].availability).toEqual(AVAILABLE);
    expect(byId["copy-link"].availability).toEqual(HIDDEN);
    expect(byId["copy-path"].availability).toEqual(AVAILABLE);
  });

  it("only copies a deleted file's or folder's paths, and a file's link", () => {
    expect(availableIds(facts({ deleted: true }))).toEqual([
      "copy-path",
      "copy-relative-path",
      "copy-link",
    ]);
    expect(availableIds(facts({ deleted: true, directory: true }))).toEqual([
      "copy-path",
      "copy-relative-path",
    ]);
  });

  it("copies the workspace path as the path until the workspace location loads", () => {
    const byId = fileCommandsById(facts({ absolutePath: null, editors: [], revealable: false }));
    expect(byId["copy-path"].availability).toEqual(AVAILABLE);
    // Both rows would copy the same text.
    expect(byId["copy-relative-path"].availability).toEqual(HIDDEN);
  });

  it("offers an absolute file link outside the workspace without a relative path to copy", () => {
    expect(availableIds(facts({ relativePath: null, absolutePath: "/tmp/notes.md" }))).toEqual([
      "open",
      "open-in-new-tab",
      "copy-path",
      "copy-link",
      "reveal",
      "open-in-vscode",
      "open-in-cursor",
    ]);
  });

  it("has no relative path to copy for the workspace root itself", () => {
    const byId = fileCommandsById(facts({ relativePath: "", directory: true }));
    expect(byId["copy-relative-path"].availability).toEqual(HIDDEN);
  });

  it("hides what this machine or surface can't do", () => {
    expect(
      availableIds(
        facts({
          openable: false,
          newTabOpenable: false,
          rootable: false,
          linkable: false,
          revealable: false,
          editors: ["cursor"],
        }),
      ),
    ).toEqual(["copy-path", "copy-relative-path", "open-in-cursor"]);
  });

  describe("Share file", () => {
    const share = (overrides: Partial<FileCommandFacts> = {}) =>
      fileCommandsById(facts(overrides)).share.availability;

    it("shares a workspace file where the surface offers it and the session can share", () => {
      expect(share()).toEqual(AVAILABLE);
      expect(fileCommandsById(facts()).share.label).toBe("Share file");
    });

    it("is left out where the surface has its own Share item, or there's no session", () => {
      expect(share({ shareOffered: false })).toEqual(HIDDEN);
      expect(share({ linkable: false })).toEqual(HIDDEN);
    });

    it("shares files only, never a folder or a deleted file", () => {
      expect(share({ directory: true })).toEqual(HIDDEN);
      expect(share({ deleted: true })).toEqual(HIDDEN);
    });

    it.each([
      ["outside the workspace", null],
      ["the workspace root", ""],
      ["absolute", "/etc/hosts"],
      ["at home", "~/notes.md"],
      ["a Windows drive", "C:\\notes.md"],
      ["climbing out", "src/../../secret.txt"],
    ])("can't put a path %s in a link", (_case, relativePath) => {
      expect(share({ relativePath })).toEqual(HIDDEN);
    });

    it("takes the session's own answer, such as why it can't be shared", () => {
      const reason = unavailableBecause("Sharing is unavailable from a local server.");
      expect(share({ share: reason })).toEqual(reason);
      expect(share({ share: HIDDEN })).toEqual(HIDDEN);
    });
  });

  it("hides a folder even where the session itself can't be shared", () => {
    const sharingOff = unavailableBecause("Sharing has been disabled for this Omnigent server.");
    expect(
      fileCommandsById(facts({ directory: true, share: sharingOff })).share.availability,
    ).toEqual(HIDDEN);
    expect(
      fileCommandsById(facts({ relativePath: "../x.md", share: sharingOff })).share.availability,
    ).toEqual(HIDDEN);
  });

  it("names shareable workspace paths", () => {
    expect(isShareableWorkspacePath("docs/guide.md")).toBe(true);
    expect(isShareableWorkspacePath("..hidden/a.md")).toBe(true);
    expect(isShareableWorkspacePath("../a.md")).toBe(false);
    expect(isShareableWorkspacePath("a\\..\\b.md")).toBe(false);
  });
});

describe("fileShareAvailability", () => {
  const SHARED = { path: "/repo", filesShared: true };
  function fileShare(overrides: Partial<FileShareFacts> = {}) {
    return fileShareAvailability({
      owner: true,
      ownerUnknown: false,
      topLevel: true,
      server: { singleUser: false, sharingOff: false, local: false },
      workspace: SHARED,
      restrictedReadOnly: false,
      ...overrides,
    });
  }
  const server = (overrides: Partial<FileShareFacts["server"]>) => ({
    server: { singleUser: false, sharingOff: false, local: false, ...overrides },
  });

  it("shares a file once the owner has shared the workspace's files", () => {
    expect(fileShare()).toEqual(AVAILABLE);
  });

  it("waits for the owner to share the workspace's files, and never turns them on itself", () => {
    expect(fileShare({ workspace: { path: "/repo", filesShared: false } })).toEqual(
      unavailableBecause(WORKSPACE_FILES_NOT_SHARED_REASON),
    );
  });

  it("hides where nobody can share: one user, a sub-agent, or a session without a workspace", () => {
    expect(fileShare(server({ singleUser: true }))).toEqual(HIDDEN);
    expect(fileShare({ topLevel: false })).toEqual(HIDDEN);
    expect(fileShare({ workspace: { path: null, filesShared: true } })).toEqual(HIDDEN);
    expect(fileShare({ workspace: { path: "", filesShared: true } })).toEqual(HIDDEN);
  });

  it("hides for a session with no workspace before any reason the session gives", () => {
    const noWorkspace = { workspace: { path: null, filesShared: false } };
    expect(fileShare({ ...noWorkspace, owner: false })).toEqual(HIDDEN);
    expect(fileShare({ ...noWorkspace, ...server({ sharingOff: true }) })).toEqual(HIDDEN);
    expect(fileShare({ ...noWorkspace, ...server({ local: true }) })).toEqual(HIDDEN);
  });

  it("says why, server reasons first, then the owner, then the workspace", () => {
    expect(fileShare({ ...server({ sharingOff: true, local: true }), owner: false })).toEqual(
      unavailableBecause("Sharing has been disabled for this Omnigent server."),
    );
    expect(fileShare(server({ local: true }))).toEqual(
      unavailableBecause("Sharing is unavailable from a local server."),
    );
    expect(fileShare({ owner: false, workspace: { path: "/repo", filesShared: false } })).toEqual(
      unavailableBecause("Only the session owner can share this session"),
    );
    // Until the snapshot loads, nobody can say whose session it is.
    expect(fileShare({ owner: false, ownerUnknown: true, workspace: null })).toEqual(
      unavailableBecause("Can't tell who owns this session"),
    );
  });

  it("keeps a home-folder workspace private on a read-only server", () => {
    const blocked = unavailableBecause(WORKSPACE_SHARING_BLOCKED_REASON);
    for (const path of ["/", "/root", "/home/someone", "/Users/someone"]) {
      expect(
        fileShare({ restrictedReadOnly: true, workspace: { path, filesShared: true } }),
      ).toEqual(blocked);
    }
    expect(fileShare({ restrictedReadOnly: true })).toEqual(AVAILABLE);
    expect(fileShare({ workspace: { path: "/home/someone", filesShared: true } })).toEqual(
      AVAILABLE,
    );
  });
});
