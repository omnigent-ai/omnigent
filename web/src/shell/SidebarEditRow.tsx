import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { CheckIcon, XIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { INLINE_RENAME_FIELD_PROPS } from "@/lib/inlineRename";

interface SidebarEditRowProps {
  initialTitle: string;
  onCommit: (title: string) => void;
  onCancel: () => void;
  label?: string;
  /** Omit to leave length validation to the server. */
  maxLength?: number;
  inputTestId?: string;
  /** Overrides the left padding so the input lines up with an indented row title. */
  className?: string;
}

/** Shared inline rename: Enter or blur saves once; Escape cancels. */
export function SidebarEditRow({
  initialTitle,
  onCommit,
  onCancel,
  label = "Rename session",
  maxLength,
  inputTestId = "rename-conversation-input",
  className,
}: SidebarEditRowProps) {
  const [value, setValue] = useState(initialTitle);
  const inputRef = useRef<HTMLInputElement>(null);
  // Saving or cancelling ends the edit; a later blur must not save again.
  const settledRef = useRef(false);
  // Enter confirming an IME candidate must not save the rename.
  const isComposingRef = useRef(false);

  useEffect(() => {
    inputRef.current?.focus();
    inputRef.current?.select();
  }, []);

  function handleKeyDown(e: KeyboardEvent<HTMLInputElement>) {
    if (isImeCompositionKeyEvent(e, isComposingRef.current)) return;
    if (e.key === "Enter") {
      e.preventDefault();
      commit();
      return;
    }
    if (e.key === "Escape") {
      e.preventDefault();
      cancel();
    }
  }

  function commit() {
    if (settledRef.current) return;
    settledRef.current = true;
    onCommit(value);
  }

  function cancel() {
    if (settledRef.current) return;
    settledRef.current = true;
    onCancel();
  }

  return (
    // Match the interactive row's responsive box metrics so entering edit mode
    // doesn't shift the list. pl-1 + the input's px-1 align with row titles.
    <div
      className={cn(
        "sidebar-compact-text flex h-8 items-center gap-1 rounded-[var(--radius-otto-sm)] bg-muted pr-1 pl-1 md:h-7",
        className,
      )}
    >
      <input
        ref={inputRef}
        {...INLINE_RENAME_FIELD_PROPS}
        type="text"
        aria-label={label}
        maxLength={maxLength}
        value={value}
        onChange={(e) => setValue(e.target.value)}
        onCompositionStart={() => {
          isComposingRef.current = true;
        }}
        onCompositionEnd={() => {
          isComposingRef.current = false;
        }}
        onKeyDown={handleKeyDown}
        onBlur={commit}
        data-testid={inputTestId}
        className="sidebar-compact-text min-w-0 flex-1 truncate rounded bg-transparent px-1 py-0.5 outline-none md:select-text"
      />
      <Button
        type="button"
        variant="ghost"
        size="icon-xs"
        aria-label="Save rename"
        onMouseDown={(e) => {
          // Prevent the input's blur from firing before the commit.
          e.preventDefault();
        }}
        onClick={commit}
      >
        <CheckIcon className="size-3.5" />
      </Button>
      <Button
        type="button"
        variant="ghost"
        size="icon-xs"
        aria-label="Cancel rename"
        onMouseDown={(e) => e.preventDefault()}
        onClick={cancel}
      >
        <XIcon className="size-3.5" />
      </Button>
    </div>
  );
}
