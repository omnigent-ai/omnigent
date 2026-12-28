import {
  useCallback,
  useEffect,
  useRef,
  useState,
  type FormEvent,
  type KeyboardEvent,
} from "react";
import { Loader2Icon, SparklesIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  type Conversation,
  suggestSessionTitle,
  useRenameConversation,
} from "@/hooks/useConversations";
import { USER_SESSION_TITLE_MAX_CHARS } from "@/lib/sessionTitles";

/** Why no suggestion arrived, in the user's terms. */
const SUGGEST_REASON_MESSAGES: Record<string, string> = {
  not_top_level: "Sub-agent sessions can't be retitled.",
  unsupported: "This agent can't suggest titles.",
  inactive: "Suggestions aren't available while this session is stopped.",
  generation_failed: "Couldn't suggest a title for this session.",
};
const SUGGEST_FAILED = "Couldn't suggest a title for this session.";

/** Renames a session from a dialog, for surfaces without an inline title editor. */
export function RenameSessionDialog({
  conversation,
  open,
  onOpenChange,
  inputTestId = "rename-session-input",
  autoSuggest = false,
}: {
  conversation: Conversation;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  inputTestId?: string;
  /** Ask for a suggestion as the dialog opens, for the "Suggest title" action. */
  autoSuggest?: boolean;
}) {
  const rename = useRenameConversation();
  const [title, setTitle] = useState(conversation.title ?? "");
  const [suggesting, setSuggesting] = useState(false);
  const [suggestError, setSuggestError] = useState<string | null>(null);
  const [hasSuggestion, setHasSuggestion] = useState(false);
  const nameField = useRef<HTMLInputElement>(null);
  // Held so closing the dialog abandons a call nobody is waiting for.
  const pending = useRef<AbortController | null>(null);
  // Fires the opening suggestion once per open, even if the title prop changes.
  const autoSuggested = useRef(false);

  const requestSuggestion = useCallback(async () => {
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    setSuggesting(true);
    setSuggestError(null);
    try {
      const suggestion = await suggestSessionTitle(conversation.id, controller.signal);
      if (controller.signal.aborted) return;
      if (suggestion.title) {
        setTitle(suggestion.title);
        setHasSuggestion(true);
        return;
      }
      setSuggestError(SUGGEST_REASON_MESSAGES[suggestion.reason ?? ""] ?? SUGGEST_FAILED);
    } catch {
      if (!controller.signal.aborted) setSuggestError(SUGGEST_FAILED);
    } finally {
      if (pending.current === controller) {
        pending.current = null;
        setSuggesting(false);
      }
    }
  }, [conversation.id]);

  useEffect(() => {
    if (open) {
      // Only once per open: a title arriving from the server must not retrigger it.
      if (autoSuggest && !autoSuggested.current) {
        autoSuggested.current = true;
        void requestSuggestion();
      }
      return;
    }
    autoSuggested.current = false;
    pending.current?.abort();
    pending.current = null;
    setSuggesting(false);
    setSuggestError(null);
    setHasSuggestion(false);
    setTitle(conversation.title ?? "");
  }, [conversation.title, open, autoSuggest, requestSuggestion]);

  useEffect(() => () => pending.current?.abort(), []);

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const trimmed = title.trim();
    if (trimmed && trimmed !== (conversation.title ?? "")) {
      rename.mutate({ id: conversation.id, title: trimmed });
    }
    onOpenChange(false);
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        // The name starts selected, so typing replaces it and → moves to its end to append.
        onOpenAutoFocus={(event) => {
          event.preventDefault();
          nameField.current?.focus();
          nameField.current?.select();
        }}
      >
        <form onSubmit={submit}>
          <DialogHeader>
            <DialogTitle>Rename session</DialogTitle>
            <DialogDescription>Choose a short name that is easy to find later.</DialogDescription>
          </DialogHeader>
          <input
            ref={nameField}
            aria-label="Session name"
            data-testid={inputTestId}
            maxLength={USER_SESSION_TITLE_MAX_CHARS}
            // Empty and read-only while generating, so a suggestion can never
            // land on top of something the user typed in the meantime.
            value={suggesting ? "" : title}
            placeholder={suggesting ? "Generating suggestion…" : undefined}
            disabled={suggesting}
            onChange={(event) => setTitle(event.target.value)}
            onKeyDown={(event: KeyboardEvent<HTMLInputElement>) => {
              if (event.key === "Escape") onOpenChange(false);
            }}
            className="mt-4 h-9 w-full rounded-md border border-input bg-transparent px-3 text-sm outline-none focus-visible:border-ring focus-visible:ring-2 focus-visible:ring-ring/50 disabled:opacity-60"
          />
          <div className="mt-2 flex flex-col items-start gap-1">
            <Button
              type="button"
              variant="outline"
              size="sm"
              data-testid="suggest-session-title"
              disabled={suggesting}
              onClick={() => void requestSuggestion()}
            >
              {suggesting ? (
                <Loader2Icon className="size-3.5 animate-spin" aria-hidden />
              ) : (
                <SparklesIcon className="size-3.5" aria-hidden />
              )}
              {hasSuggestion ? "Regenerate" : "Suggest title"}
            </Button>
            {suggestError && (
              <p data-testid="suggest-session-title-error" className="text-sm text-destructive">
                {suggestError}
              </p>
            )}
          </div>
          <DialogFooter className="mt-4 border-t-0 bg-transparent mobile-app:flex-col-reverse mobile-app:gap-1">
            <Button
              type="button"
              variant="ghost"
              className="mobile-touch-target mobile-app:w-full"
              onClick={() => onOpenChange(false)}
            >
              Cancel
            </Button>
            <Button
              type="submit"
              className="mobile-touch-target mobile-app:w-full"
              disabled={!title.trim() || rename.isPending || suggesting}
            >
              Rename
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
