import { useEffect, useRef, useState, type KeyboardEvent } from "react";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { INLINE_RENAME_FIELD_PROPS } from "@/lib/inlineRename";

interface InlineRenameInputProps {
  initialValue: string;
  ariaLabel: string;
  /** Called once, with how the edit ended: Enter or leaving the field. */
  onCommit: (value: string, via: "enter" | "blur") => void;
  onCancel: () => void;
  className?: string;
  disabled?: boolean;
  maxLength?: number;
  testId?: string;
}

/**
 * Borderless inline rename field. Focuses and selects its text on mount;
 * Enter or blur commits, Escape cancels. The Enter that confirms an IME
 * candidate does not commit, and the blur after Enter or Escape is ignored.
 */
export function InlineRenameInput({
  initialValue,
  ariaLabel,
  onCommit,
  onCancel,
  className,
  disabled,
  maxLength,
  testId,
}: InlineRenameInputProps) {
  const [value, setValue] = useState(initialValue);
  const inputRef = useRef<HTMLInputElement>(null);
  const finishedRef = useRef(false);
  const isComposingRef = useRef(false);

  useEffect(() => {
    inputRef.current?.focus();
    inputRef.current?.select();
  }, []);

  function handleKeyDown(event: KeyboardEvent<HTMLInputElement>) {
    if (isImeCompositionKeyEvent(event, isComposingRef.current)) return;
    if (event.key === "Enter") {
      event.preventDefault();
      finishedRef.current = true;
      onCommit(value, "enter");
      return;
    }
    if (event.key === "Escape") {
      event.preventDefault();
      finishedRef.current = true;
      onCancel();
    }
  }

  return (
    <input
      ref={inputRef}
      {...INLINE_RENAME_FIELD_PROPS}
      type="text"
      aria-label={ariaLabel}
      data-testid={testId}
      value={value}
      disabled={disabled}
      maxLength={maxLength}
      onChange={(event) => setValue(event.target.value)}
      onCompositionStart={() => {
        isComposingRef.current = true;
      }}
      onCompositionEnd={() => {
        isComposingRef.current = false;
      }}
      onKeyDown={handleKeyDown}
      onBlur={() => {
        if (finishedRef.current) return;
        finishedRef.current = true;
        onCommit(value, "blur");
      }}
      className={className}
    />
  );
}
