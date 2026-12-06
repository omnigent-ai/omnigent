// Workspace previews: the desktop shell serves a session's workspace files to its
// Browser tabs from a loopback origin, so an HTML file's relative stylesheets,
// scripts and images load (web/electron/src/workspacePreview.js). The shell asks
// this page for each file, which it reads with the session's own permissions.

import { fetchWorkspaceFileDownload } from "@/hooks/useFileContent";
import { browseLocationBase } from "@/hooks/useWorkspaceChangedFiles";
import { electronApi, supportsBrowser, type WorkspacePreviewReadResult } from "./nativeBridge";

/** Whether this shell can open `path`, a workspace file, as a workspace preview. */
export function canPreviewWorkspaceFile(path: string): boolean {
  return (
    !!electronApi()?.workspacePreviewOrigin &&
    supportsBrowser() &&
    browseLocationBase(path) === null
  );
}

/**
 * The preview URL for a workspace file, e.g.
 * ``http://p-<token>.localhost:<port>/site/index.html``, or null when the
 * shell can't serve this session's workspace.
 *
 * :param conversationId: The session whose workspace holds the file.
 * :param path: Workspace-relative file path, e.g. ``"site/index.html"``.
 */
export async function workspacePreviewUrl(
  conversationId: string,
  path: string,
): Promise<string | null> {
  const result = await electronApi()?.workspacePreviewOrigin?.(conversationId);
  if (!result?.ok || !result.origin) return null;
  return `${result.origin}/${path.split("/").map(encodeURIComponent).join("/")}`;
}

async function readForPreview(
  conversationId: string,
  path: string,
): Promise<Omit<WorkspacePreviewReadResult, "requestId">> {
  try {
    const response = await fetchWorkspaceFileDownload(conversationId, path);
    if (!response.ok) {
      void response.body?.cancel().catch(() => {});
      return { status: response.status === 403 || response.status === 404 ? response.status : 502 };
    }
    return { status: 200, body: new Uint8Array(await response.arrayBuffer()) };
  } catch {
    return { status: 502 };
  }
}

/** Answer the shell's file reads for this page's workspace previews; a no-op elsewhere. */
export function initWorkspacePreviewReads(): void {
  const api = electronApi();
  if (!api?.onWorkspacePreviewRead || !api.workspacePreviewReadResult) return;
  api.onWorkspacePreviewRead(({ requestId, conversationId, path }) => {
    void readForPreview(conversationId, path)
      .then((result) => api.workspacePreviewReadResult?.({ requestId, ...result }))
      .catch(() => {});
  });
}
