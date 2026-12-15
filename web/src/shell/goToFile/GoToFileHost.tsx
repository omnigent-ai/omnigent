// Serves the finder's requests: Go to File opens its dialog on Files, a text search on Text.
// Every entry point (the Files page's button, ⌘K, the chords, the New tab page) asks through
// the open session's request.

import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";

import {
  type FileFinderRequest,
  requestFileFinder,
  requestTextSearch,
  requestTextSearchFocus,
  useFileFinderHost,
} from "@/store/fileFinder";

import { handSearchToSearchPage } from "../contentSearchCache";
import type { OpenFileOptions } from "../FileViewerContext";
import { finderModes, GoToFileDialog, type GoToFileMode } from "./GoToFileDialog";
import { useGoToFileCommands } from "./goToFileCommands";

export interface GoToFileHostProps {
  /**
   * The session whose files are searched; null hosts no file search, so every entry point is
   * unavailable.
   */
  sessionId: string | null;
  openFile: (path: string, options?: OpenFileOptions) => void;
  /** Shows the Search page for the session's files, for a text search opened there. */
  showTextSearch: () => void;
  /** Whether the session's files can be searched for text; without it Search Text isn't offered. */
  textSearch: boolean;
}

export interface OpenRequest {
  /** Changes with each opening, so a new request starts the dialog fresh. */
  key: string;
  query: string | undefined;
  mode: GoToFileMode;
}

/**
 * What the dialog shows after `request`. One that brings a query, even an empty one, opens
 * afresh on it. Otherwise a request for the mode showing toggles it closed, and one for the
 * other mode switches to it and keeps what was typed.
 */
export function nextOpenRequest(
  current: OpenRequest | null,
  request: Pick<FileFinderRequest, "id" | "kind" | "query" | "toggle">,
): OpenRequest | null {
  const mode: GoToFileMode = request.kind;
  if (!current || request.query !== undefined) {
    return { key: String(request.id), query: request.query, mode };
  }
  if (current.mode !== mode) return { ...current, mode };
  return request.toggle ? null : current;
}

export function GoToFileHost({
  sessionId,
  openFile,
  showTextSearch,
  textSearch,
}: GoToFileHostProps) {
  const queryClient = useQueryClient();
  const [opened, setOpened] = useState<OpenRequest | null>(null);
  useFileFinderHost(
    sessionId,
    (request) => setOpened((current) => nextOpenRequest(current, request)),
    { textSearch },
  );
  useGoToFileCommands(sessionId, {
    textSearch,
    goToFile: ({ toggle }) => {
      if (sessionId) requestFileFinder(sessionId, { toggle });
    },
    searchText: ({ toggle }) => {
      if (sessionId) requestTextSearch(sessionId, { toggle });
    },
  });
  // A request belongs to the session it came for: one that leaves, even for a moment, drops it.
  const [openedFor, setOpenedFor] = useState(sessionId);
  if (openedFor !== sessionId) {
    setOpenedFor(sessionId);
    setOpened(null);
  }
  if (!opened || !sessionId) return null;
  const modes = finderModes(textSearch);
  // A tab this host can't serve, such as Text where nothing is searchable, shows the first one.
  const mode = modes.includes(opened.mode) ? opened.mode : modes[0];
  return (
    <GoToFileDialog
      key={opened.key}
      sessionId={sessionId}
      open
      onOpenChange={(open) => {
        if (!open) setOpened(null);
      }}
      mode={mode}
      onModeChange={(next) => setOpened((current) => current && { ...current, mode: next })}
      textSearch={textSearch}
      initialQuery={opened.query}
      openFile={openFile}
      openInSearch={(input, result) => {
        // The page shows at once; the search lands once any search it still runs is cancelled.
        void handSearchToSearchPage(queryClient, sessionId, input, result);
        requestTextSearchFocus(sessionId);
        showTextSearch();
      }}
    />
  );
}
