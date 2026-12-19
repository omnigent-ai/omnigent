// Composer button that does what Ctrl+B does in a Claude Code native session, for touch screens.

import { SendToBackIcon } from "lucide-react";
import { useRef, useState } from "react";

import { RUN_IN_BACKGROUND_LABEL, requestRunInBackground } from "@/components/chat/runInBackground";
import { KeyboardShortcutTooltip } from "@/components/KeyboardShortcut";
import { Button } from "@/components/ui/button";
import { shortcutKeys } from "@/lib/shortcuts/registry";
import { cn } from "@/lib/utils";

const RUN_IN_BACKGROUND_KEYS = shortcutKeys("response.runInBackground");

export function RunInBackgroundButton({
  sessionId,
  className,
}: {
  sessionId: string;
  className?: string;
}) {
  const [pending, setPending] = useState(false);
  // Guards a double tap that lands before the disabled state renders.
  const pendingRef = useRef(false);
  const run = async () => {
    if (pendingRef.current) return;
    pendingRef.current = true;
    setPending(true);
    try {
      await requestRunInBackground(sessionId);
    } finally {
      pendingRef.current = false;
      setPending(false);
    }
  };
  return (
    <KeyboardShortcutTooltip label={RUN_IN_BACKGROUND_LABEL} keys={RUN_IN_BACKGROUND_KEYS}>
      <Button
        type="button"
        size="icon"
        variant="ghost"
        disabled={pending}
        aria-busy={pending}
        aria-label={RUN_IN_BACKGROUND_LABEL}
        data-composer-action="run-in-background"
        className={cn("size-9 mobile-touch-target md:size-8", className)}
        onClick={() => void run()}
      >
        <SendToBackIcon className="size-4" data-icon-size="16" />
      </Button>
    </KeyboardShortcutTooltip>
  );
}
