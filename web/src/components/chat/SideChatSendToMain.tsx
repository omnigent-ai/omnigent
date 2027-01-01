import { CornerUpLeftIcon } from "lucide-react";
import { Button } from "@/components/ui/button";

/**
 * "Send to main chat": asks the side chat's own agent to summarise the side chat and message
 * the main session. The prompt goes in as an ordinary side-chat message, so the user sees it
 * and the agent's reply, including why it could not deliver when it has no way to.
 */
export function SideChatSendToMain({ onClick }: { onClick: () => void }) {
  return (
    <div className="flex shrink-0 justify-end px-3 pt-2">
      <Button
        type="button"
        size="sm"
        variant="ghost"
        data-testid="side-chat-send-to-main"
        title="This side chat's agent will summarise it and send the summary to the main chat"
        onClick={onClick}
      >
        <CornerUpLeftIcon aria-hidden="true" className="size-3.5" />
        Send to main chat
      </Button>
    </div>
  );
}
