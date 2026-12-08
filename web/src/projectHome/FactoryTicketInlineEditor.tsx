import { useId, type FormEvent, type KeyboardEvent, type Ref, type ReactNode } from "react";
import { PencilIcon, PlusIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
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

/** Controlled presentation; the panel owns drafts, writes and explicit focus requests. */
export function FactoryTicketTitle({
  title,
  value,
  formId,
  inputRef,
  onChange,
  canEdit,
  editing,
  busy,
  onStart,
  onCancel,
  triggerRef,
}: InlineEditProps & {
  title: string;
  value: string;
  formId: string;
  inputRef?: Ref<HTMLInputElement>;
  onChange: (value: string) => void;
}) {
  if (canEdit && editing) {
    return (
      <Input
        ref={inputRef}
        aria-label="Title"
        form={formId}
        value={value}
        maxLength={160}
        required
        disabled={busy}
        className="h-auto min-h-9 min-w-0 flex-1 py-1 text-xl font-semibold md:text-xl"
        onChange={(event) => onChange(event.target.value)}
        onKeyDown={(event) => cancelOnEscape(event, busy, onCancel)}
      />
    );
  }
  return (
    <h2
      aria-label={title}
      className="flex min-w-0 items-start gap-2 text-xl leading-snug font-semibold wrap-anywhere"
    >
      {canEdit ? (
        <button
          ref={triggerRef}
          type="button"
          aria-label={`Edit title: ${title}`}
          disabled={busy}
          className="group flex w-full min-w-0 items-start gap-2 rounded-sm text-left outline-none hover:text-muted-foreground focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50"
          onClick={() => onStart("title")}
        >
          <span className="min-w-0 flex-1">{title}</span>
          <PencilIcon aria-hidden className="mt-1 size-4 shrink-0 text-muted-foreground" />
        </button>
      ) : (
        title
      )}
    </h2>
  );
}

export function FactoryTicketDescription({
  description,
  value,
  title,
  formId,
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
  title: string;
  formId: string;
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
          id={formId}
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
            <Button type="submit" size="sm" disabled={!title.trim() || !canSave || busy}>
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
