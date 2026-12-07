import { useId, type FormEvent, type KeyboardEvent, type Ref, type ReactNode } from "react";
import { PencilIcon, PlusIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";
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
  barPrefix,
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
  /** Desktop bar prefix; phones keep the full editable heading. */
  barPrefix?: string;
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
        className="min-w-0 flex-1 font-semibold"
        onChange={(event) => onChange(event.target.value)}
        onKeyDown={(event) => cancelOnEscape(event, busy, onCancel)}
      />
    );
  }
  const Heading = barPrefix ? "div" : "h2";
  const heading = (
    <Heading
      aria-label={title}
      title={barPrefix ? `${barPrefix} · ${title}` : undefined}
      className={
        barPrefix
          ? "flex min-w-0 flex-1 items-baseline gap-1.5 text-sm text-muted-foreground"
          : "min-w-0 flex-1 text-base leading-snug font-semibold wrap-anywhere"
      }
    >
      {barPrefix && <span className="shrink-0 whitespace-nowrap tabular-nums">{barPrefix} · </span>}
      {canEdit ? (
        <button
          ref={triggerRef}
          type="button"
          aria-label={`Edit title: ${title}`}
          disabled={busy}
          className={cn(
            "group inline-flex max-w-full gap-2 rounded-sm text-left outline-none hover:text-muted-foreground focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50",
            barPrefix ? "min-w-0 items-center font-medium text-foreground" : "items-start",
          )}
          onClick={() => onStart("title")}
        >
          <span className={cn("min-w-0", barPrefix && "truncate")}>{title}</span>
          <PencilIcon aria-hidden className="mt-0.5 size-3.5 shrink-0 text-muted-foreground" />
        </button>
      ) : (
        <span className={cn(barPrefix && "min-w-0 truncate font-medium text-foreground")}>
          {title}
        </span>
      )}
    </Heading>
  );
  return barPrefix ? (
    <>
      <h2 className="sr-only">{title}</h2>
      <Tooltip>
        <TooltipTrigger asChild>{heading}</TooltipTrigger>
        <TooltipContent>
          {barPrefix} · {title}
        </TooltipContent>
      </Tooltip>
    </>
  ) : (
    heading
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
        <h3 className="text-sm font-medium text-muted-foreground">Description</h3>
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
