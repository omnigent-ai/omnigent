import type { RefObject } from "react";
import {
  composerTargetElement,
  type ComposerTextTarget,
} from "@/components/composer/engine/composerInput";
import { getEmbedRoot } from "./host";
import { isTextEntry } from "./hotkeys";

interface ListeningMic {
  inputRef?: RefObject<ComposerTextTarget | null>;
  embedded: boolean;
}

const listeningMics = new Map<HTMLButtonElement, ListeningMic>();

export function registerListeningMic(button: HTMLButtonElement, mic: ListeningMic) {
  listeningMics.set(button, mic);
  return () => listeningMics.delete(button);
}

/** Prefer the focused take. Only neutral page focus falls back to the newest visible take. */
export function dictationKeyOwner(event: KeyboardEvent) {
  const path = event.composedPath();
  const target = path[0];
  let latest: HTMLButtonElement | undefined;
  for (const [button, { inputRef, embedded }] of listeningMics) {
    const root = embedded ? getEmbedRoot() : null;
    if (embedded && (!root || !path.includes(root))) continue;
    if (
      button.disabled ||
      button.closest("[inert], [hidden]") ||
      button.checkVisibility?.() === false
    )
      continue;
    if (
      path.includes(button) ||
      (inputRef?.current && path.includes(composerTargetElement(inputRef.current)))
    )
      return button;
    latest = button;
  }
  if (
    target instanceof HTMLElement &&
    (isTextEntry(target) ||
      target.closest('button, a[href], select, [role="textbox"], .xterm, .monaco-editor'))
  )
    return undefined;
  return latest;
}

// A stop can complete or unmount its composer before the physical key is released.
export function consumeDictationRepeats(embedded: boolean) {
  const controller = new AbortController();
  const options = { capture: true, signal: controller.signal };
  const release = () => controller.abort();
  const root = embedded ? getEmbedRoot() : null;
  window.addEventListener(
    "keyup",
    (event) => {
      if (event.key === "Enter") release();
    },
    options,
  );
  window.addEventListener("blur", release, { signal: controller.signal });
  window.addEventListener(
    "keydown",
    (event) => {
      if (event.key !== "Enter") return;
      if (!event.repeat) return release();
      if (root && !event.composedPath().includes(root)) return;
      event.preventDefault();
      event.stopPropagation();
    },
    options,
  );
}
