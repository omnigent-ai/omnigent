import type { KeyboardEvent } from "react";
import { hasCommandModifier } from "@/lib/hotkeys";
import { isImeCompositionKeyEvent } from "@/lib/ime";

/** Submits a ticket form on Cmd+Enter on a Mac, Ctrl+Enter elsewhere. */
export function submitOnCommandEnter(event: KeyboardEvent<HTMLTextAreaElement | HTMLInputElement>) {
  if (
    event.key !== "Enter" ||
    !hasCommandModifier(event) ||
    event.altKey ||
    event.shiftKey ||
    event.repeat ||
    isImeCompositionKeyEvent(event)
  ) {
    return;
  }
  event.preventDefault();
  event.currentTarget.form?.requestSubmit();
}
