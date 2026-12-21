// A PR comment textarea that offers the PR's participants, then the repository's
// collaborators and teams, when the user types `@`.

import { useEffect, useId, useMemo, useRef, useState, type ComponentProps } from "react";
import { UsersIcon } from "lucide-react";
import { Textarea } from "@/components/ui/textarea";
import { Popover, PopoverAnchor, PopoverContent } from "@/components/ui/popover";
import { usePullRequestReviewCandidates } from "@/hooks/usePullRequests";
import { detectMentionAt } from "@/lib/composerMentions";
import {
  insertPullRequestMention,
  pullRequestMentionOptions,
  pullRequestOwner,
  type PullRequestMentionSource,
} from "@/lib/pullRequestMentions";
import { cn } from "@/lib/utils";

/** Keys that move the caret without editing, so they can enter or leave a mention. */
const CARET_KEYS = new Set(["ArrowLeft", "ArrowRight", "Home", "End"]);

type MentionTextareaProps = Omit<ComponentProps<typeof Textarea>, "value" | "onChange"> & {
  value: string;
  onValueChange: (value: string) => void;
};

export function PullRequestMentionTextarea({
  mentions,
  ...props
}: MentionTextareaProps & { mentions?: PullRequestMentionSource }) {
  if (mentions) return <MentionTextarea mentions={mentions} {...props} />;
  const { value, onValueChange, ...rest } = props;
  return (
    <Textarea {...rest} value={value} onChange={(event) => onValueChange(event.target.value)} />
  );
}

function MentionTextarea({
  mentions,
  value,
  onValueChange,
  ...props
}: MentionTextareaProps & { mentions: PullRequestMentionSource }) {
  const listboxId = useId();
  const anchorRef = useRef<HTMLDivElement>(null);
  const pendingCaret = useRef<number | null>(null);
  // Null while the textarea isn't focused. The draft store updates after the input
  // event, so the mention derives from `value` rather than the event's text.
  const [caret, setCaret] = useState<number | null>(null);
  const [dismissedAt, setDismissedAt] = useState<number | null>(null);
  const mention = caret !== null && caret <= value.length ? detectMentionAt(value, caret) : null;
  const [activeIndex, setActiveIndex] = useState(0);
  const candidates = usePullRequestReviewCandidates(
    mentions.conversationId,
    mentions.prUrl,
    mentions.collaborators && mention !== null,
  );
  const options = useMemo(
    () =>
      mention
        ? pullRequestMentionOptions(
            mention.query,
            mentions.participants,
            candidates.data?.data ?? [],
            pullRequestOwner(mentions.prUrl),
          )
        : [],
    [mention, mentions, candidates.data],
  );
  const loading = mentions.collaborators && candidates.isPending && mention !== null;
  const open = mention !== null && mention.start !== dismissedAt && (options.length > 0 || loading);
  const active = Math.min(activeIndex, Math.max(options.length - 1, 0));

  useEffect(() => {
    if (pendingCaret.current === null) return;
    const textarea = anchorRef.current?.querySelector("textarea");
    textarea?.setSelectionRange(pendingCaret.current, pendingCaret.current);
    pendingCaret.current = null;
  }, [value]);

  const track = (text: string, position: number) => {
    const next = detectMentionAt(text, position);
    setCaret(position);
    if (next?.start !== mention?.start || next?.query !== mention?.query) setActiveIndex(0);
    if (next?.start !== dismissedAt) setDismissedAt(null);
  };

  const choose = (handle: string) => {
    if (!mention) return;
    const inserted = insertPullRequestMention(value, mention, handle);
    pendingCaret.current = inserted.caret;
    setCaret(inserted.caret);
    onValueChange(inserted.text);
  };

  return (
    <Popover open={open} onOpenChange={(next) => !next && mention && setDismissedAt(mention.start)}>
      <PopoverAnchor asChild>
        <div ref={anchorRef}>
          <Textarea
            {...props}
            value={value}
            aria-autocomplete="list"
            aria-controls={open ? listboxId : undefined}
            aria-activedescendant={
              open && options.length ? `${listboxId}-option-${active}` : undefined
            }
            onChange={(event) => {
              onValueChange(event.target.value);
              track(event.target.value, event.target.selectionStart);
            }}
            onClick={(event) => {
              track(event.currentTarget.value, event.currentTarget.selectionStart);
            }}
            onKeyUp={(event) => {
              if (CARET_KEYS.has(event.key))
                track(event.currentTarget.value, event.currentTarget.selectionStart);
            }}
            onBlur={() => setCaret(null)}
            onKeyDown={(event) => {
              if (!open || event.nativeEvent.isComposing) return;
              if (event.key === "Escape") {
                event.preventDefault();
                event.stopPropagation();
                setDismissedAt(mention!.start);
              } else if (!options.length) {
                return;
              } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
                event.preventDefault();
                const step = event.key === "ArrowDown" ? 1 : -1;
                setActiveIndex((active + step + options.length) % options.length);
              } else if (
                (event.key === "Enter" || event.key === "Tab") &&
                !event.metaKey &&
                !event.ctrlKey &&
                !event.altKey &&
                !event.shiftKey
              ) {
                event.preventDefault();
                choose(options[active].handle);
              }
            }}
          />
        </div>
      </PopoverAnchor>
      <PopoverContent
        align="start"
        side="bottom"
        className="w-64 gap-0 p-1"
        onOpenAutoFocus={(event) => event.preventDefault()}
        onCloseAutoFocus={(event) => event.preventDefault()}
        onInteractOutside={(event) => {
          if (anchorRef.current?.contains(event.target as Node)) event.preventDefault();
        }}
      >
        {options.length === 0 ? (
          <p className="px-2 py-1.5 text-muted-foreground">Loading people…</p>
        ) : (
          <div id={listboxId} role="listbox" aria-label="People to mention">
            {options.map((option, index) => (
              <div
                key={option.handle}
                id={`${listboxId}-option-${index}`}
                role="option"
                aria-selected={index === active}
                // Keeps the textarea focused while choosing.
                onMouseDown={(event) => event.preventDefault()}
                onMouseEnter={() => setActiveIndex(index)}
                onClick={() => choose(option.handle)}
                className={cn(
                  "flex cursor-default items-center gap-2 rounded-md px-2 py-1",
                  index === active && "bg-muted dark:bg-muted/50",
                )}
              >
                {option.kind === "team" && (
                  <UsersIcon aria-hidden className="size-3.5 shrink-0 text-muted-foreground" />
                )}
                <span className="min-w-0 truncate font-medium">{option.handle}</span>
                {option.name && (
                  <span className="min-w-0 truncate text-muted-foreground">{option.name}</span>
                )}
              </div>
            ))}
          </div>
        )}
      </PopoverContent>
    </Popover>
  );
}
