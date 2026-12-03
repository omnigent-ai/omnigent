// Ticket text as Markdown. File paths in it open in the given session's file viewer;
// callers pass a session only once the viewer can read it, else paths stay plain text.

import { useMemo, type ReactNode } from "react";
import { ProseMarkdown } from "@/components/blocks/ChatMarkdown";
import { useWorkspaceEnvironment } from "@/hooks/useWorkspaceChangedFiles";
import { useNavigate } from "@/lib/routing";
import { getSessionSharePath } from "@/lib/shareLink";
import { cn } from "@/lib/utils";
import { FileViewerContext, type OpenFileOptions } from "@/shell/FileViewerContext";
import { citedFilePosition } from "@/shell/filePositionState";

const NEVER_CHANGED = () => false;

/** The session route that opens *path* in its file viewer, at the cited position if any. */
export function ticketFileHref(sessionId: string, path: string, options?: OpenFileOptions): string {
  const params = new URLSearchParams({ file: path });
  const position = citedFilePosition(options);
  if (position) {
    params.set("line", String(position.line));
    if (position.column) params.set("column", String(position.column));
    if (position.endLine) params.set("endLine", String(position.endLine));
  }
  return `${getSessionSharePath(encodeURIComponent(sessionId))}?${params}`;
}

/** Resolves file paths in its Markdown against *sessionId*'s workspace, as the chat does. */
function TicketFileLinks({
  sessionId,
  children,
}: {
  sessionId: string | null | undefined;
  children: ReactNode;
}) {
  const navigate = useNavigate();
  const environment = useWorkspaceEnvironment(sessionId ?? undefined);
  const value = useMemo(
    () =>
      sessionId
        ? {
            openFile: (path: string, options?: OpenFileOptions) =>
              void navigate(ticketFileHref(sessionId, path, options)),
            openGithubTab: () => void navigate(getSessionSharePath(encodeURIComponent(sessionId))),
            isChangedPath: NEVER_CHANGED,
            conversationId: sessionId,
            workspaceRoot: environment.data?.root ?? null,
            workspaceHome: environment.data?.home ?? null,
          }
        : null,
    [sessionId, navigate, environment.data],
  );
  return <FileViewerContext.Provider value={value}>{children}</FileViewerContext.Provider>;
}

/** Ticket Markdown whose file paths open in *sessionId*'s file viewer. */
export function TicketMarkdown({
  children,
  sessionId,
  className,
}: {
  children: string;
  sessionId?: string | null;
  className?: string;
}) {
  return (
    <TicketFileLinks sessionId={sessionId}>
      <ProseMarkdown className={cn("text-sm wrap-anywhere", className)}>{children}</ProseMarkdown>
    </TicketFileLinks>
  );
}
