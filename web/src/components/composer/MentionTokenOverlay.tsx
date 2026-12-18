import { forwardRef, type ReactNode, type RefObject, useLayoutEffect, useMemo } from "react";

import { findMentionTokens } from "@/lib/composerMentions";
import {
  isComposerTextarea,
  type ComposerTextTarget,
  type ComposerTokenAt,
} from "@/components/composer/engine/composerInput";

/**
 * Pill look for an inline ``@`` token in the composer mirror. Background, ring
 * and color only: anything that changes glyph width (weight, padding) would
 * shift the mirror out of line with the textarea above it.
 */
export const MENTION_TOKEN_CLASS =
  "rounded-[4px] bg-brand-accent/10 text-brand-accent ring-2 ring-brand-accent/10";

/** ``text`` with each tagged token wrapped in a pill span. */
export function renderMentionTokens(text: string, tokens: readonly string[]): ReactNode {
  const ranges = findMentionTokens(text, tokens);
  if (ranges.length === 0) return text;
  const parts: ReactNode[] = [];
  let at = 0;
  for (const range of ranges) {
    parts.push(text.slice(at, range.start));
    parts.push(
      <span key={range.start} data-testid="composer-mention-token" className={MENTION_TOKEN_CLASS}>
        {range.token}
      </span>,
    );
    at = range.end;
  }
  parts.push(text.slice(at));
  return parts;
}

const NO_TOKEN_RANGES: readonly { start: number; end: number }[] = [];

/**
 * Draft ranges of the tagged tokens in ``text``, for the composer's highlight
 * layer to draw as pills. The array keeps its identity while no token moves.
 */
export function useMentionTokenRanges(
  text: string,
  tokens: readonly string[],
  enabled = true,
): readonly { start: number; end: number }[] {
  const key = enabled
    ? findMentionTokens(text, tokens)
        .map((range) => `${range.start}:${range.end}`)
        .join(",")
    : "";
  return useMemo(() => {
    if (!key) return NO_TOKEN_RANGES;
    return key.split(",").map((pair) => {
      const [start, end] = pair.split(":").map(Number);
      return { start, end };
    });
  }, [key]);
}

/**
 * Draft range of the command, skill or shell token a composer highlight tints, for the
 * highlight layer: a command starts after the draft's leading whitespace, `!` at its offset.
 */
export function useComposerTokenAccent(
  text: string,
  token: string | ComposerTokenAt | null,
): { start: number; end: number } | null {
  const start =
    token === null
      ? -1
      : typeof token === "string"
        ? (text.match(/^\s*/)?.[0].length ?? 0)
        : token.start;
  const end =
    token === null ? -1 : start + (typeof token === "string" ? token : token.token).length;
  return useMemo(() => (start < 0 ? null : { start, end }), [start, end]);
}

/**
 * Pin a mirror overlay to its textarea's box and scroll position while
 * ``active``. The input area also holds the textarea's line-box descent, which
 * would otherwise cut the mirror's scroll range short. Only a textarea has a
 * mirror; other engines paint their own text.
 */
export function useComposerMirrorAlignment(
  overlayRef: RefObject<HTMLDivElement | null>,
  textareaRef: RefObject<ComposerTextTarget | null>,
  active: boolean,
  // The textarea node, passed when an engine switch can replace it so alignment re-binds.
  textareaNode: ComposerTextTarget | null = null,
) {
  useLayoutEffect(() => {
    const overlay = overlayRef.current;
    const target = textareaRef.current;
    if (!active || !overlay || !target || !isComposerTextarea(target)) return;
    const textarea = target;
    const align = () => {
      overlay.style.top = `${textarea.offsetTop}px`;
      overlay.style.height = `${textarea.offsetHeight}px`;
      overlay.scrollTop = textarea.scrollTop;
    };
    align();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(align);
    observer.observe(textarea);
    return () => observer.disconnect();
  }, [overlayRef, textareaRef, active, textareaNode]);
}

/** Classes that hand glyph painting to the mirror; the caret stays visible. */
export const MIRRORED_TEXTAREA_CLASS = "text-transparent caret-foreground";

/**
 * Mirror drawn behind a composer textarea, with the same typography so
 * wrapping matches. Mount it in ``ChatComposer``'s ``inputBackdrop`` slot.
 */
export const ComposerMirror = forwardRef<HTMLDivElement, { children: ReactNode }>(
  function ComposerMirror({ children }, ref) {
    return (
      <div
        ref={ref}
        aria-hidden
        data-testid="composer-highlight-overlay"
        className="composer-input-text pointer-events-none absolute inset-x-0 overflow-hidden whitespace-pre-wrap break-words px-3 text-ui text-foreground max-md:px-4"
      >
        {children}
      </div>
    );
  },
);
