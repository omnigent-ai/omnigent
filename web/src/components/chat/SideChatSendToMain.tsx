import { useState } from "react";
import { CornerUpLeftIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Textarea } from "@/components/ui/textarea";
import { showToast } from "@/components/ui/toast";
import { useSession } from "@/hooks/useSession";
import type { Bubble } from "@/lib/renderItems";
import { sideChatSummaryDraft } from "@/lib/sideChat";
import { useChatStore } from "@/store/chatStore";

/**
 * "Send to main chat": shows a short summary of the side chat for the user to edit,
 * then posts it to the main chat as an ordinary message. Nothing is sent without the
 * user confirming the text.
 */
export function SideChatSendToMain({
  parentId,
  bubbles,
}: {
  parentId: string;
  bubbles: readonly Bubble[];
}) {
  const { session: parent } = useSession(parentId);
  const [draft, setDraft] = useState<string | null>(null);
  const draftSummary = sideChatSummaryDraft(bubbles);
  if (draftSummary === "") return null;
  const parentAgentId = parent?.agentId ?? null;
  const text = draft?.trim() ?? "";

  const send = () => {
    if (parentAgentId === null || text === "") return;
    setDraft(null);
    void useChatStore.getState().send(text, parentAgentId, undefined, {
      pinnedConversationId: parentId,
      onError: (message) => showToast(`Couldn’t send to the main chat: ${message}`),
    });
    showToast("Sent to the main chat");
  };

  return (
    <>
      <div className="flex shrink-0 justify-end px-3 pt-2">
        <Button
          type="button"
          size="sm"
          variant="ghost"
          data-testid="side-chat-send-to-main"
          onClick={() => setDraft(draftSummary)}
        >
          <CornerUpLeftIcon aria-hidden="true" className="size-3.5" />
          Send to main chat
        </Button>
      </div>
      <Dialog open={draft !== null} onOpenChange={(open) => !open && setDraft(null)}>
        <DialogContent className="sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>Send to main chat</DialogTitle>
            <DialogDescription>
              Edit the summary below. It is posted to the main chat as your message.
            </DialogDescription>
          </DialogHeader>
          <Textarea
            aria-label="Summary to send to the main chat"
            data-testid="side-chat-send-to-main-text"
            className="max-h-[50vh] min-h-32"
            value={draft ?? ""}
            onChange={(event) => setDraft(event.target.value)}
          />
          <DialogFooter>
            <Button type="button" variant="ghost" onClick={() => setDraft(null)}>
              Cancel
            </Button>
            <Button
              type="button"
              data-testid="side-chat-send-to-main-confirm"
              disabled={parentAgentId === null || text === ""}
              onClick={send}
            >
              Send
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
