// Carries out file actions requested from any surface: menus, toolbar buttons,
// and ⌘K ask through `requestFileAction`, and this one host re-checks the action
// against the target's current facts, then runs it.

import { useEffect } from "react";
import { PermissionsModal } from "@/components/PermissionsModal";
import { useRebasePath } from "@/lib/routing";
import { setFileShareOpen, useFileShareStore } from "./fileShareStore";
import {
  claimFileAction,
  type FileActionRequest,
  nextFileActionRequest,
  useFileActionStore,
  useRegisterFileActionHost,
} from "./fileActionStore";
import { useFocusedFile } from "./focusedFile";
import { useFileCommandsForTarget } from "./useFileCommands";
import { useFileCommandEnvironment } from "./useFileCommandFacts";
import { useFilePaletteCommands } from "./useFilePaletteCommands";
import { runFileAction } from "./runFileAction";

export { fileLink } from "./runFileAction";

/** Offers the focused Files row's or file link's actions in ⌘K. */
function useFocusedFilePaletteCommands() {
  const target = useFocusedFile();
  // The row or link opens its file itself, so Open isn't offered for it.
  const commands = useFileCommandsForTarget(target, { shareable: true });
  useFilePaletteCommands("focused", commands, target !== null);
}

/** Runs each requested action, and offers the focused Files row's actions in ⌘K. */
export function FileActionHost() {
  useRegisterFileActionHost();
  useFocusedFilePaletteCommands();
  const request = useFileActionStore(nextFileActionRequest);
  return (
    <>
      {request && <FileActionRunner key={request.key} request={request} />}
      <FileShareDialog />
    </>
  );
}

/** The Share dialog for the file Share file was asked for; it never turns on workspace file sharing. */
function FileShareDialog() {
  const { target, open } = useFileShareStore();
  if (!target) return null;
  return (
    <PermissionsModal
      key={`${target.conversationId}:${target.relativePath}`}
      sessionId={target.conversationId}
      filePath={target.relativePath}
      enablesWorkspaceSharing={false}
      open={open}
      onOpenChange={setFileShareOpen}
    />
  );
}

function FileActionRunner({ request }: { request: FileActionRequest }) {
  const { target } = request;
  const rebasePath = useRebasePath();
  const environment = useFileCommandEnvironment(target.hostId, target.conversationId);

  useEffect(() => {
    // StrictMode runs this effect twice; only the first run claims the request.
    if (!claimFileAction(request)) return;
    runFileAction(request, environment, rebasePath);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- runs once per request
  }, []);

  return null;
}
