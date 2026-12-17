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
  const [sending, setSending] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const draftSummary = sideChatSummaryDraft(bubbles);
  if (draftSummary === "") return null;
  const parentAgentId = parent?.agentId ?? null;
  const text = draft?.trim() ?? "";

  const send = async () => {
    if (parentAgentId === null || text === "" || sending) return;
    setSending(true);
    setFailure(null);
    // `send` resolves after handling its own failure, so the flag is set by the time the await
    // returns. The draft stays in the dialog until the message is accepted, so a failed send
    // loses nothing. `external` leaves the main composer's own retry state alone.
    let failed: string | null = null;
    try {
      await useChatStore.getState().send(text, parentAgentId, undefined, {
        pinnedConversationId: parentId,
        external: true,
        onError: (message) => {
          failed = message;
        },
      });
    } catch (error) {
      failed = error instanceof Error ? error.message : String(error);
    }
    setSending(false);
    if (failed !== null) {
      setFailure(failed);
      return;
    }
    setDraft(null);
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
          onClick={() => {
            setFailure(null);
            setDraft(draftSummary);
          }}
        >
          <CornerUpLeftIcon aria-hidden="true" className="size-3.5" />
          Send to main chat
        </Button>
      </div>
      <Dialog open={draft !== null} onOpenChange={(open) => !open && !sending && setDraft(null)}>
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
          {failure !== null && (
            <p
              role="alert"
              data-testid="side-chat-send-to-main-error"
              className="text-sm text-destructive"
            >
              Couldn’t send to the main chat: {failure}
            </p>
          )}
          <DialogFooter>
            <Button type="button" variant="ghost" disabled={sending} onClick={() => setDraft(null)}>
              Cancel
            </Button>
            <Button
              type="button"
              data-testid="side-chat-send-to-main-confirm"
              disabled={parentAgentId === null || text === "" || sending}
              onClick={() => void send()}
            >
              Send
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
