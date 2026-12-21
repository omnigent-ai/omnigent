// Edit on a sent user message: rewind the chat to just before it where the
// session supports that, otherwise copy its text into the pane's composer.
import { createContext, useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { showToast } from "@/components/ui/toast";

/** A sent user message, as its bubble shows it. */
export interface SentMessage {
  /** The text as sent, with its file and session mention markers. */
  text: string;
  /** The saved prompt item a rewind returns to, e.g. "msg_abc"; absent while pending. */
  itemId?: string;
}

/** How a pane rewinds its session to just before a sent message. */
export interface RewindSentMessage {
  /** Whether a turn is running, which must stop before a rewind. */
  turnRunning: () => boolean;
  /** Continue the chat from just before prompt `itemId`, with it in the new composer. */
  rewind: (itemId: string) => void;
}

/**
 * The handler a user bubble's Edit action calls. `null` (no composer can take
 * the message, e.g. a read-only viewer) hides the action.
 */
export const EditSentMessageContext = createContext<((message: SentMessage) => void) | null>(null);

const COMPOSER_UNAVAILABLE = "The composer can't take a message right now.";
const STOP_BEFORE_REWIND = "Stop the agent before editing a sent message.";

/**
 * Edit a sent message: with `rewindTo` and a saved prompt, confirm and rewind to
 * just before it; otherwise copy its text into the composer, asking about a draft.
 */
export function useEditSentMessage({
  target,
  canAccept,
  hasDraft,
  loadText,
  focusComposer,
  rewindTo = null,
}: {
  target: string | null;
  canAccept: () => boolean;
  hasDraft: () => boolean;
  /** Replace the composer's draft, attachments included, with ``text``. */
  loadText: (text: string) => void;
  focusComposer: () => void;
  /** Set where this session can rewind; `null` copies instead. */
  rewindTo?: RewindSentMessage | null;
}): { editMessage: (message: SentMessage) => void; confirmDialog: ReactNode } {
  const [pending, setPending] = useState<{ target: string | null; message: SentMessage } | null>(
    null,
  );
  const [pendingRewind, setPendingRewind] = useState<{
    target: string | null;
    itemId: string;
  } | null>(null);
  const latestRef = useRef({ target, canAccept, hasDraft, loadText, focusComposer, rewindTo });
  latestRef.current = { target, canAccept, hasDraft, loadText, focusComposer, rewindTo };
  // Set once a message loads, so the closing dialog hands focus to the composer.
  const loadedRef = useRef(false);
  useEffect(
    () => () => {
      setPending(null);
      setPendingRewind(null);
    },
    [target],
  );

  const load = useCallback((message: SentMessage) => {
    const latest = latestRef.current;
    if (!latest.canAccept()) {
      showToast(COMPOSER_UNAVAILABLE);
      return;
    }
    loadedRef.current = true;
    latest.loadText(message.text);
  }, []);

  const editMessage = useCallback(
    (message: SentMessage) => {
      const latest = latestRef.current;
      loadedRef.current = false;
      if (latest.rewindTo !== null && message.itemId !== undefined) {
        if (latest.rewindTo.turnRunning()) showToast(STOP_BEFORE_REWIND);
        else setPendingRewind({ target: latest.target, itemId: message.itemId });
      } else if (!latest.canAccept()) {
        showToast(COMPOSER_UNAVAILABLE);
      } else if (latest.hasDraft()) {
        setPending({ target: latest.target, message });
      } else {
        load(message);
      }
    },
    [load],
  );

  const current = pending !== null && pending.target === target ? pending : null;
  const currentRewind =
    pendingRewind !== null && pendingRewind.target === target ? pendingRewind : null;
  const confirmDialog = (
    <>
      <RewindToMessageDialog
        open={currentRewind !== null}
        onConfirm={() => {
          if (currentRewind === null) return;
          setPendingRewind(null);
          const latest = latestRef.current;
          // A turn started while the dialog was open.
          if (latest.rewindTo === null || latest.rewindTo.turnRunning()) {
            showToast(STOP_BEFORE_REWIND);
            return;
          }
          latest.rewindTo.rewind(currentRewind.itemId);
        }}
        onCancel={() => setPendingRewind(null)}
      />
      <ReplaceDraftDialog
        open={current !== null}
        onCloseAutoFocus={(event) => {
          // The open dialog traps the composer's own focus call.
          if (!loadedRef.current) return;
          event.preventDefault();
          latestRef.current.focusComposer();
        }}
        onConfirm={() => {
          if (current === null) return;
          setPending(null);
          load(current.message);
        }}
        onCancel={() => setPending(null)}
      />
    </>
  );
  return { editMessage, confirmDialog };
}

function RewindToMessageDialog({
  open,
  onConfirm,
  onCancel,
}: {
  open: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  return (
    <Dialog open={open} onOpenChange={(next) => !next && onCancel()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Edit and resend this message?</DialogTitle>
          <DialogDescription>
            The chat continues in a new chat from just before this message, with the message in the
            composer to edit and send. This message and everything after it are left out; the
            original chat keeps them. Workspace files aren't rolled back.
          </DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <Button variant="outline" onClick={onCancel}>
            Cancel
          </Button>
          <Button onClick={onConfirm}>Rewind and edit</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function ReplaceDraftDialog({
  open,
  onCloseAutoFocus,
  onConfirm,
  onCancel,
}: {
  open: boolean;
  onCloseAutoFocus: (event: Event) => void;
  onConfirm: () => void;
  onCancel: () => void;
}) {
  return (
    <Dialog open={open} onOpenChange={(next) => !next && onCancel()}>
      <DialogContent onCloseAutoFocus={onCloseAutoFocus}>
        <DialogHeader>
          <DialogTitle>Replace your draft?</DialogTitle>
          <DialogDescription>
            The composer already has an unsent message. Editing this message replaces that text and
            its attachments.
          </DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <Button variant="outline" onClick={onCancel}>
            Keep draft
          </Button>
          <Button onClick={onConfirm}>Replace draft</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
