import { toast } from "sonner";
import { CODE_EDITORS, launchEditorLink } from "@/lib/editorLinks";
import { isCommandAvailable } from "@/store/paletteCommands";
import { revealInFileManager } from "../RevealInFileManager";
import { copyWithToast } from "./copyWithToast";
import type { FileActionRequest } from "./fileActionStore";
import { openFileShare } from "./fileShareStore";
import { fileCommandsById, isShareableWorkspacePath, OPEN_IN_EDITOR } from "./model";
import { rememberPreferredEditor } from "./preferredEditor";
import { pathToCopy } from "./target";
import {
  fileCommandFacts,
  fileEditorLink,
  type FileCommandEnvironment,
} from "./useFileCommandFacts";

/**
 * A link that opens `path` in session `conversationId`'s viewer,
 * keeping `linkState`'s other query parameters.
 */
export function fileLink(
  conversationId: string,
  path: string,
  rebasePath: (path: string) => string,
  linkState = "",
  origin = window.location.origin,
): string {
  const url = new URL(rebasePath(`/c/${conversationId}`), origin);
  url.search = linkState;
  url.searchParams.set("file", path);
  return url.toString();
}

/** Carry out a shared file action against its current availability. */
export function runFileAction(
  { target, command: id, linkState }: Pick<FileActionRequest, "target" | "command" | "linkState">,
  environment: FileCommandEnvironment,
  rebasePath: (path: string) => string,
) {
  // Recheck availability when the action runs, including session and workspace sharing rules.
  const facts = fileCommandFacts(target, environment, { shareable: true });
  const { availability } = fileCommandsById(facts)[id];
  if (!isCommandAvailable(availability)) {
    if (availability.available === false && availability.reason) toast(availability.reason);
    return;
  }
  const { relativePath, absolutePath, conversationId } = target;
  switch (id) {
    case "copy-path":
    case "copy-relative-path": {
      // Each copies the other's path when its own isn't known, and says which it copied;
      // a repository file's path, such as a pull request's, is its full path.
      const copied = pathToCopy(target, id);
      if (copied?.absolute || (copied && target.repositoryFile && id === "copy-path")) {
        copyWithToast(copied.text, "Copied path", "Couldn't copy the path");
      } else if (copied) {
        copyWithToast(copied.text, "Copied relative path", "Couldn't copy the relative path");
      }
      return;
    }
    case "copy-link": {
      const path = relativePath ?? absolutePath;
      if (path !== null && conversationId !== null) {
        copyWithToast(
          fileLink(conversationId, path, rebasePath, linkState),
          "Link copied",
          "Couldn't copy the link",
        );
      }
      return;
    }
    case "share":
      if (conversationId !== null && isShareableWorkspacePath(relativePath)) {
        openFileShare({ conversationId, relativePath });
      }
      return;
    case "reveal":
      if (target.hostId !== null && absolutePath !== null) {
        revealInFileManager({ hostId: target.hostId, path: absolutePath });
      }
      return;
    default: {
      const editor = CODE_EDITORS.find(({ id: editorId }) => OPEN_IN_EDITOR[editorId] === id);
      const url = editor && fileEditorLink(editor.id, target, environment);
      if (!editor || !url) return;
      rememberPreferredEditor(editor.id);
      launchEditorLink(url);
    }
  }
}
