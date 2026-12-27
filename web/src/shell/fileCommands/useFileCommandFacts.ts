// A target's file command facts, derived the same way for ⌘K, every file menu,
// and the host that carries the actions out. What depends on the session's host
// is read once as an environment, so a surface listing many files (a diff
// review) derives each file's facts without a hook per file.

import { QueryClient, QueryClientContext, useQuery } from "@tanstack/react-query";
import { useContext, useMemo } from "react";
import { useHostSshTarget } from "@/hooks/useHostSshTarget";
import { sessionQueryOptions } from "@/hooks/useSession";
import { isSingleUserMode } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { CODE_EDITORS, editorLink, type CodeEditor } from "@/lib/editorLinks";
import { isAndroidShell, isIOSShell, supportsFileReveal } from "@/lib/nativeBridge";
import { useDesktopHostId } from "@/lib/desktopHostId";
import { isOwnerLevel } from "@/lib/permissionsApi";
import { isCurrentServerLocal } from "@/lib/serverOrigin";
import type { Session } from "@/lib/types";
import { HIDDEN, type CommandAvailability } from "@/store/paletteCommands";
import { fileManagerName } from "../RevealInFileManager";
import { type FileCommandFacts, fileShareAvailability } from "./model";
import type { FileCommandTarget } from "./target";

/** What the facts read from the app and the session's host, shared by its files. */
export interface FileCommandEnvironment {
  /** The session's host is this machine. */
  local: boolean;
  /** The SSH alias that reaches the session's remote host, if any. */
  sshTarget: string | null;
  /** The files belong to a session, so a link can point into it. */
  linkable: boolean;
  /** The desktop app can show files in the file manager. */
  revealSupported: boolean;
  fileManager: string;
  /** Whether the viewer can share the session's workspace files, and why not. */
  share: CommandAvailability;
}

/** The editor link for `target`, or `null` when `editor` can't open it from here. */
export function fileEditorLink(
  editor: CodeEditor,
  target: FileCommandTarget,
  environment: Pick<FileCommandEnvironment, "local" | "sshTarget">,
): string | null {
  if (!target.absolutePath || (!environment.local && !environment.sshTarget)) return null;
  return editorLink(
    editor,
    target.absolutePath,
    environment.local ? null : environment.sshTarget,
    target.directory,
  );
}

/** How the asking surface can open files, which only it knows. */
export interface SurfaceOpenFacts {
  openable?: boolean;
  newTabOpenable?: boolean;
  rootable?: boolean;
  /** The surface offers Share file: its files are the session's workspace files. */
  shareable?: boolean;
}

/** The facts for `target` in `environment`; the open facts are the surface's own answer. */
export function fileCommandFacts(
  target: FileCommandTarget,
  environment: FileCommandEnvironment,
  {
    openable = false,
    newTabOpenable = false,
    rootable = false,
    shareable = false,
  }: SurfaceOpenFacts = {},
): FileCommandFacts {
  return {
    directory: target.directory,
    deleted: target.deleted,
    relativePath: target.relativePath,
    absolutePath: target.absolutePath,
    openable,
    newTabOpenable,
    rootable,
    linkable: environment.linkable,
    shareOffered: shareable,
    share: environment.share,
    revealable: environment.local && environment.revealSupported && target.absolutePath !== null,
    fileManager: environment.fileManager,
    editors: CODE_EDITORS.flatMap(({ id }) =>
      fileEditorLink(id, target, environment) ? [id] : [],
    ),
  };
}

/**
 * The environment for session `conversationId`'s files on `hostId`. Editors open this
 * machine's files directly and a remote host's over SSH; a phone opens neither.
 */
export function useFileCommandEnvironment(
  hostId: string | null,
  conversationId: string | null,
): FileCommandEnvironment {
  const desktopHostId = useDesktopHostId();
  const mobile = isAndroidShell() || isIOSShell();
  const local = !mobile && hostId !== null && hostId === desktopHostId;
  const sshTarget = useHostSshTarget(
    !mobile && !local ? hostId : null,
    conversationId ?? undefined,
  );
  const share = useFileShareAvailability(conversationId);
  return useMemo(
    () => ({
      local,
      sshTarget,
      linkable: conversationId !== null,
      revealSupported: supportsFileReveal(),
      fileManager: fileManagerName(),
      share,
    }),
    [local, sshTarget, conversationId, share],
  );
}

/** Stands in where no query client is mounted, so the cache read below reads nothing. */
const NO_QUERY_CLIENT = new QueryClient();

/**
 * Whether the viewer can share a file of session `conversationId`: its Share rules, then its workspace's.
 * It reads the session's snapshot as the open session already loaded it, and never fetches.
 */
function useFileShareAvailability(conversationId: string | null): CommandAvailability {
  const client = useContext(QueryClientContext);
  const { data: session } = useQuery<Session>(
    // useSession's options with fetching off, so a refetch that picks up these options still fetches.
    { ...sessionQueryOptions(client ? conversationId : null), enabled: false },
    client ?? NO_QUERY_CLIENT,
  );
  const serverInfo = useServerInfo();
  const snapshot = session && session.id === conversationId ? session : null;
  const singleUser = isSingleUserMode(serverInfo);
  const sharingOff = serverInfo !== "loading" && serverInfo.sharing_mode === "off";
  const restrictedReadOnly =
    serverInfo !== "loading" && serverInfo.sharing_mode === "restricted_read_only";
  const local = isCurrentServerLocal();
  return useMemo(() => {
    if (conversationId === null) return HIDDEN;
    // Until the snapshot loads, whose session it is stays unknown, so Share waits.
    return fileShareAvailability({
      owner: singleUser || (!!snapshot && isOwnerLevel(snapshot.permissionLevel)),
      ownerUnknown: !snapshot,
      topLevel: snapshot ? snapshot.parentSessionId == null : undefined,
      server: { singleUser, sharingOff, local },
      workspace: snapshot
        ? { path: snapshot.workspace, filesShared: snapshot.shareWorkspaceFiles === true }
        : null,
      restrictedReadOnly,
    });
  }, [conversationId, snapshot, singleUser, sharingOff, restrictedReadOnly, local]);
}

/** The facts for `target`; the open facts are the surface's own answer, as only it knows what it shows. */
export function useFileCommandFacts(
  target: FileCommandTarget | null,
  {
    openable = false,
    newTabOpenable = false,
    rootable = false,
    shareable = false,
  }: SurfaceOpenFacts = {},
): FileCommandFacts | null {
  const environment = useFileCommandEnvironment(
    target?.hostId ?? null,
    target?.conversationId ?? null,
  );
  return useMemo(
    () =>
      target
        ? fileCommandFacts(target, environment, { openable, newTabOpenable, rootable, shareable })
        : null,
    [target, environment, openable, newTabOpenable, rootable, shareable],
  );
}
