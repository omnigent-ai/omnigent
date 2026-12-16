import { type FormEvent, type KeyboardEvent, useId, useState } from "react";
import { MessageSquareIcon, PencilIcon, SendIcon } from "lucide-react";

import { Label } from "@/components/scheduled/Label";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import type { WorkflowStep } from "@/lib/workflowGraphLayout";

// The server's limit on a step's name, which a plan's name shares.
const STEP_NAME_MAX_CHARS = 80;

/** A step's new name and description, trimmed; an empty description is `null`. */
export interface WorkflowStepEdit {
  name: string;
  goal: string | null;
}

type StepDialogTab = "edit" | "comment";

export interface WorkflowStepDialogProps {
  step: WorkflowStep;
  /** Its position in the plan, e.g. `2` for "Step 2 of 5". */
  number: number;
  total: number;
  onClose: () => void;
  /** Why the step can't be edited here, e.g. while a proposal is unsaved; commenting still works. */
  editDisabledReason?: string;
  /** Saves the step; the dialog closes only after it succeeds. */
  onSave: (edit: WorkflowStepEdit) => Promise<unknown>;
  /** Hands the comment to the workflow's planning chat. */
  onComment: (comment: string) => void;
}

/**
 * One step of a saved workflow, opened from its graph: edit its name and
 * description, or comment on it for the planning chat to revise.
 */
export function WorkflowStepDialog({
  step,
  number,
  total,
  onClose,
  editDisabledReason,
  onSave,
  onComment,
}: WorkflowStepDialogProps) {
  const [tab, setTab] = useState<StepDialogTab>(editDisabledReason ? "comment" : "edit");
  const [name, setName] = useState(step.name);
  const [goal, setGoal] = useState(step.goal ?? "");
  const [comment, setComment] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const nameId = useId();
  const goalId = useId();
  const commentId = useId();
  const reasonId = useId();

  const edit: WorkflowStepEdit = { name: name.trim(), goal: goal.trim() || null };
  const edited = edit.name !== step.name.trim() || edit.goal !== (step.goal?.trim() || null);
  const canSave = !editDisabledReason && edited && edit.name !== "" && !saving;
  const canComment = comment.trim() !== "" && !saving;

  const confirmDiscard = () => window.confirm("Discard your changes to this step?");
  const close = () => {
    if (saving) return;
    const unsaved = edited || comment.trim() !== "";
    if (unsaved && !confirmDiscard()) return;
    onClose();
  };
  const save = async (event: FormEvent | KeyboardEvent) => {
    event.preventDefault();
    if (!canSave) return;
    // Saving closes the dialog, which would drop an unsent comment.
    if (comment.trim() !== "" && !confirmDiscard()) return;
    setSaving(true);
    setError(null);
    try {
      await onSave(edit);
      onClose();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Try again.");
      setSaving(false);
    }
  };
  const send = (event: FormEvent | KeyboardEvent) => {
    event.preventDefault();
    if (!canComment) return;
    // Sending closes the dialog, which would drop an unsaved edit.
    if (edited && !confirmDiscard()) return;
    onComment(comment.trim());
    onClose();
  };
  // Cmd/Ctrl+Enter submits the field's form, as in the workflow's other editors.
  const submitOnShortcut =
    (submit: (event: KeyboardEvent) => void) => (event: KeyboardEvent<HTMLTextAreaElement>) => {
      if (isImeCompositionKeyEvent(event)) return;
      if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) submit(event);
    };

  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open) close();
      }}
    >
      <DialogContent
        className="max-h-[85dvh] grid-rows-[auto_1fr] sm:max-w-lg"
        data-testid="workflow-step-dialog"
      >
        <DialogHeader>
          <DialogTitle className="break-words">{step.name}</DialogTitle>
          <DialogDescription>
            Step {number} of {total}
          </DialogDescription>
        </DialogHeader>
        <Tabs
          value={tab}
          onValueChange={(value) => setTab(value as StepDialogTab)}
          className="min-h-0"
          componentId="workflows.step.tab"
        >
          <TabsList aria-label="Step action" className="w-full">
            <TabsTrigger value="edit" data-testid="workflow-step-edit-tab">
              <PencilIcon aria-hidden="true" />
              Edit
            </TabsTrigger>
            <TabsTrigger value="comment" data-testid="workflow-step-comment-tab">
              <MessageSquareIcon aria-hidden="true" />
              Comment
            </TabsTrigger>
          </TabsList>

          <TabsContent value="edit" className="min-h-0">
            <form className="flex flex-col gap-4" onSubmit={(event) => void save(event)}>
              {editDisabledReason && (
                <p id={reasonId} role="status" className="text-sm text-muted-foreground">
                  {editDisabledReason}
                </p>
              )}
              <fieldset
                disabled={!!editDisabledReason || saving}
                aria-describedby={editDisabledReason ? reasonId : undefined}
                className="flex min-w-0 flex-col gap-4"
              >
                <div className="flex flex-col gap-1.5">
                  <Label htmlFor={nameId}>Name</Label>
                  <Input
                    id={nameId}
                    value={name}
                    onChange={(event) => setName(event.currentTarget.value)}
                    maxLength={STEP_NAME_MAX_CHARS}
                    aria-invalid={edit.name === "" || undefined}
                    className="text-ui focus-visible:ring-0"
                    data-testid="workflow-step-name"
                    componentId="workflows.step.name"
                  />
                </div>
                <div className="flex flex-col gap-1.5">
                  <Label htmlFor={goalId}>Description</Label>
                  <Textarea
                    id={goalId}
                    value={goal}
                    onChange={(event) => setGoal(event.currentTarget.value)}
                    onKeyDown={submitOnShortcut((event) => void save(event))}
                    rows={8}
                    placeholder="What the step reads, does and produces, in Markdown"
                    className="min-h-32 resize-y font-mono text-sm focus-visible:ring-0"
                    data-testid="workflow-step-goal"
                    componentId="workflows.step.goal"
                  />
                </div>
              </fieldset>
              {error && (
                <p role="alert" className="text-sm text-destructive">
                  Couldn’t save the step. {error}
                </p>
              )}
              <DialogFooter>
                <Button type="button" variant="outline" disabled={saving} onClick={close}>
                  Cancel
                </Button>
                <Button
                  type="submit"
                  disabled={!canSave}
                  loading={saving}
                  data-testid="workflow-step-save"
                  componentId="workflows.step.save"
                >
                  Save step
                </Button>
              </DialogFooter>
            </form>
          </TabsContent>

          <TabsContent value="comment" className="min-h-0">
            <form className="flex flex-col gap-4" onSubmit={send}>
              <div className="flex flex-col gap-1.5">
                <Label htmlFor={commentId}>What should change?</Label>
                <Textarea
                  id={commentId}
                  value={comment}
                  onChange={(event) => setComment(event.currentTarget.value)}
                  onKeyDown={submitOnShortcut(send)}
                  rows={5}
                  placeholder="Rerun the test three times before fixing it"
                  className="min-h-28 resize-y text-ui focus-visible:ring-0"
                  data-testid="workflow-step-comment"
                  componentId="workflows.step.comment"
                />
                <p className="text-xs text-muted-foreground">
                  The planning chat revises the step, and you review its proposal before saving it.
                </p>
              </div>
              <DialogFooter>
                <Button type="button" variant="outline" disabled={saving} onClick={close}>
                  Cancel
                </Button>
                <Button
                  type="submit"
                  disabled={!canComment}
                  data-testid="workflow-step-send-comment"
                  componentId="workflows.step.send_comment"
                >
                  <SendIcon aria-hidden="true" className="size-4" />
                  Send to planning chat
                </Button>
              </DialogFooter>
            </form>
          </TabsContent>
        </Tabs>
      </DialogContent>
    </Dialog>
  );
}
