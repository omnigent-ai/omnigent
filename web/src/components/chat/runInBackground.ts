// Ctrl+B in the composer and the ⌘K command that move a running Claude Code native task to
// the background, as Ctrl+B does in its terminal.

import { SendToBackIcon } from "lucide-react";
import { useMemo } from "react";
import { toast } from "sonner";

import type { ComposerKeyboardEvent } from "@/components/composer/engine/composerInput";
import type { ServerInfo } from "@/lib/capabilities";
import { runInBackground } from "@/lib/sessionsApi";
import { useQuickPickPaletteCommands } from "@/shell/screenCommands/useQuickPickPaletteCommands";
import { HIDDEN, type PaletteCommand } from "@/store/paletteCommands";

export const RUN_IN_BACKGROUND_LABEL = "Run in background";
const RUN_IN_BACKGROUND_EVENT = "run_in_background";

/** Set on the composer while it claims Ctrl+B, so the desktop sidebar toggle leaves it alone. */
export const RUN_IN_BACKGROUND_KEY_OWNER = "data-run-in-background";

/** A Claude Code native turn is running, the viewer may send, and the server relays the event. */
export function canRunInBackground({
  harness,
  working,
  readOnly,
  info,
}: {
  harness: string | null;
  working: boolean;
  readOnly: boolean;
  info: ServerInfo | "loading";
}): boolean {
  return (
    harness === "claude-native" &&
    working &&
    !readOnly &&
    info !== "loading" &&
    !!info.session_event_types?.includes(RUN_IN_BACKGROUND_EVENT)
  );
}

/** Literal Control+B on every platform, as the terminal reads it; ⌘B stays the sidebar's. */
export function isRunInBackgroundKey(
  e: Pick<ComposerKeyboardEvent, "key" | "ctrlKey" | "metaKey" | "altKey" | "shiftKey">,
): boolean {
  return e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey && e.key.toLowerCase() === "b";
}

/** Ask the runner to background the task, reporting a failure as a toast. */
export async function requestRunInBackground(sessionId: string): Promise<void> {
  try {
    await runInBackground(sessionId);
  } catch (error) {
    const detail = error instanceof Error ? error.message : String(error);
    toast.error("Couldn't run in background", { description: detail });
  }
}

/** Offers Run in background in ⌘K while Ctrl+B in the composer would do the same. */
export function useRunInBackgroundPaletteCommand({
  conversationId,
  available,
}: {
  conversationId: string | null;
  available: boolean;
}): void {
  const commands = useMemo<PaletteCommand[]>(
    () =>
      conversationId === null
        ? []
        : [
            {
              id: `conversation.run-in-background:${conversationId}`,
              label: RUN_IN_BACKGROUND_LABEL,
              icon: SendToBackIcon,
              keywords: ["background", "task", "shell", "command", "detach", "ctrl+b"],
              shortcut: "response.runInBackground",
              availability: available ? undefined : HIDDEN,
              run: () => void requestRunInBackground(conversationId),
            },
          ],
    [conversationId, available],
  );
  useQuickPickPaletteCommands(
    `conversation-run-in-background:${conversationId}`,
    "Conversation",
    commands,
  );
}
