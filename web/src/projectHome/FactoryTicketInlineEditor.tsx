import {
  useId,
  useRef,
  type FormEvent,
  type KeyboardEvent,
  type MouseEvent,
  type Ref,
  type ReactNode,
} from "react";
import { CheckIcon, PencilIcon, PlusIcon, XIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { INLINE_RENAME_FIELD_PROPS } from "@/lib/inlineRename";
import { TicketMarkdown } from "./FactoryTicketMarkdown";

export type TicketEditField = "title" | "description";

interface InlineEditProps {
  canEdit: boolean;
  editing: boolean;
  busy: boolean;
  onStart: (field: TicketEditField) => void;
  onCancel: () => void;
  triggerRef?: Ref<HTMLButtonElement>;
}

function cancelOnEscape(event: KeyboardEvent, busy: boolean, onCancel: () => void) {
  if (event.key !== "Escape" || event.nativeEvent.isComposing || busy) return;
  event.preventDefault();
  event.stopPropagation();
  onCancel();
}

/** Keeps focus in the title field while its ✓ or ✕ is pressed, so blur doesn't save first. */
function keepFieldFocus(event: MouseEvent) {
  event.preventDefault();
}

/**
 * Controlled presentation; the panel owns drafts, writes and explicit focus requests. Like
 * session renaming, Enter, ✓ or leaving the field saves, and Escape or ✕ cancels.
 */
export function FactoryTicketTitle({
  title,
  value,
  inputRef,
  error,
  onChange,
  onCommit,
  canEdit,
  editing,
  busy,
  onStart,
  onCancel,
  triggerRef,
}: InlineEditProps & {
  title: string;
  value: string;
  inputRef?: Ref<HTMLInputElement>;
  error?: string;
  onChange: (value: string) => void;
  onCommit: () => void;
}) {
  const errorId = useId();
  // Enter confirming an IME candidate must not save the title.
  const composing = useRef(false);
  if (canEdit && editing) {
    return (
      <div className="flex min-w-0 flex-col gap-2">
        {/* Negative margins offset the padding, so the text stays where the heading's was. */}
        <div
          className="-my-1 -ml-2 flex min-w-0 items-center gap-1 rounded-md bg-muted pr-1 pl-2"
          onBlur={(event) => {
            if (!event.currentTarget.contains(event.relatedTarget)) onCommit();
          }}
        >
          <input
            ref={inputRef}
            {...INLINE_RENAME_FIELD_PROPS}
            type="text"
            aria-label="Title"
            aria-describedby={error ? errorId : undefined}
            aria-invalid={error ? true : undefined}
            value={value}
            maxLength={160}
            required
            disabled={busy}
            className="min-w-0 flex-1 bg-transparent py-1 text-xl leading-snug font-semibold outline-none disabled:opacity-50"
            onChange={(event) => onChange(event.target.value)}
            onCompositionStart={() => {
              composing.current = true;
            }}
            onCompositionEnd={() => {
              composing.current = false;
            }}
            onKeyDown={(event) => {
              if (isImeCompositionKeyEvent(event, composing.current)) return;
              if (event.key === "Enter") {
                event.preventDefault();
                onCommit();
                return;
              }
              cancelOnEscape(event, busy, onCancel);
            }}
          />
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label="Save title"
            title="Save title"
            disabled={busy}
            onMouseDown={keepFieldFocus}
            onClick={onCommit}
          >
            <CheckIcon />
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label="Cancel title edit"
            title="Cancel"
            disabled={busy}
            onMouseDown={keepFieldFocus}
            onClick={onCancel}
          >
            <XIcon />
          </Button>
        </div>
        {error && (
          <p id={errorId} role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}
      </div>
    );
  }
  return (
    <div className="flex min-w-0 items-start gap-2">
      <h2 className="min-w-0 flex-1 text-xl leading-snug font-semibold wrap-anywhere">{title}</h2>
      {canEdit && (
        <Button
          ref={triggerRef}
          type="button"
          variant="ghost"
          size="icon-sm"
          aria-label="Edit title"
          title="Edit title"
          disabled={busy}
          className="shrink-0 text-muted-foreground"
          onClick={() => onStart("title")}
        >
          <PencilIcon />
        </Button>
      )}
    </div>
  );
}

export function FactoryTicketDescription({
  description,
  value,
  inputRef,
  sessionId,
  projectId,
  renderMediaEditor,
  saving,
  canSave = true,
  error,
  onChange,
  onSave,
  canEdit,
  editing,
  busy,
  onStart,
  onCancel,
  triggerRef,
}: InlineEditProps & {
  description: string;
  value: string;
  inputRef?: Ref<HTMLTextAreaElement>;
  sessionId?: string | null;
  projectId?: string;
  renderMediaEditor?: (editor: ReactNode) => ReactNode;
  saving: boolean;
  canSave?: boolean;
  error?: string;
  onChange: (value: string) => void;
  onSave: (event: FormEvent) => void;
}) {
  const hintId = useId();
  const errorId = useId();
  const empty = !description.trim();
  const descriptionInput = (
    <Textarea
      ref={inputRef}
      aria-label="Description"
      aria-describedby={error ? `${hintId} ${errorId}` : hintId}
      value={value}
      maxLength={3000}
      rows={6}
      placeholder="Describe the work…"
      disabled={busy}
      onChange={(event) => onChange(event.target.value)}
    />
  );
  return (
    <section aria-label="Description" className="flex min-w-0 flex-col gap-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-base font-semibold">Description</h3>
        {canEdit && !editing && !empty && (
          <Button
            ref={triggerRef}
            type="button"
            variant="ghost"
            size="sm"
            aria-label="Edit description"
            disabled={busy}
            onClick={() => onStart("description")}
          >
            <PencilIcon aria-hidden /> Edit
          </Button>
        )}
      </div>
      {canEdit && editing ? (
        <form
          onSubmit={onSave}
          onKeyDown={(event) => cancelOnEscape(event, busy, onCancel)}
          className="flex min-w-0 flex-col gap-3"
          aria-busy={saving}
        >
          {renderMediaEditor ? renderMediaEditor(descriptionInput) : descriptionInput}
          <div className="flex flex-wrap items-center justify-end gap-2">
            <p id={hintId} className="mr-auto text-xs text-muted-foreground">
              Markdown supported
            </p>
            <Button type="button" variant="outline" size="sm" disabled={busy} onClick={onCancel}>
              Cancel
            </Button>
            <Button type="submit" size="sm" disabled={!canSave || busy}>
              {saving ? "Saving…" : "Save"}
            </Button>
          </div>
        </form>
      ) : (
        <div data-testid="factory-ticket-description" className="min-w-0">
          {!empty ? (
            <TicketMarkdown sessionId={sessionId} projectId={projectId}>
              {description}
            </TicketMarkdown>
          ) : canEdit ? (
            <Button
              ref={triggerRef}
              type="button"
              variant="outline"
              size="sm"
              disabled={busy}
              onClick={() => onStart("description")}
            >
              <PlusIcon aria-hidden /> Add description
            </Button>
          ) : (
            <p className="text-sm text-muted-foreground">No description</p>
          )}
        </div>
      )}
      {error && (
        <p id={errorId} role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
    </section>
  );
}
