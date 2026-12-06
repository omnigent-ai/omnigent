import { useLayoutEffect, useState } from "react";
import { omitIncompleteLocalReviewComment } from "@/lib/localReviewComments";

export const USER_MESSAGE_PREVIEW_LINES = 15;
// Bound Markdown parsing until the user asks to read the full prompt.
const PREVIEW_CHARACTER_LIMIT = 12_000;
const MAX_REMEMBERED_MESSAGES = 1_000;
const expandedMessages = new Map<string, boolean>();

function rememberExpansion(key: string, expanded: boolean) {
  expandedMessages.delete(key);
  expandedMessages.set(key, expanded);
  if (expandedMessages.size > MAX_REMEMBERED_MESSAGES) {
    expandedMessages.delete(expandedMessages.keys().next().value!);
  }
}

function readExpansion(key: string, optimisticKey: string | undefined) {
  return (
    expandedMessages.get(key) ??
    (optimisticKey === undefined ? undefined : expandedMessages.get(optimisticKey))
  );
}

/** A height-limited prompt preview with disclosure choices remembered until reload. */
export function useUserMessageCollapse(
  sessionId: string | null,
  messageId: string,
  text: string,
  optimisticMessageId?: string,
) {
  const key = JSON.stringify(["message", sessionId, messageId]);
  // Pending ids are unique within the page, including during session creation.
  const optimisticKey =
    optimisticMessageId === undefined
      ? undefined
      : JSON.stringify(["pending", optimisticMessageId]);
  const [expanded, setExpanded] = useState(() => readExpansion(key, optimisticKey) ?? false);
  const [content, setContent] = useState<HTMLDivElement | null>(null);
  const [overflows, setOverflows] = useState(false);

  useLayoutEffect(() => {
    const remembered = readExpansion(key, optimisticKey);
    setExpanded(remembered ?? false);
    if (sessionId !== null && remembered !== undefined) rememberExpansion(key, remembered);
  }, [key, optimisticKey, sessionId]);

  useLayoutEffect(() => {
    if (!content) return;
    const measure = () => {
      const lineHeight = Number.parseFloat(getComputedStyle(content).lineHeight);
      setOverflows(content.scrollHeight > USER_MESSAGE_PREVIEW_LINES * lineHeight + 1);
    };
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(measure);
    observer.observe(content);
    return () => observer.disconnect();
  }, [content, text, expanded]);

  const truncated = text.length > PREVIEW_CHARACTER_LIMIT;
  const isCollapsed = !expanded;
  // Avoid ending a sliced preview halfway through an emoji.
  const visibleText =
    isCollapsed && truncated
      ? omitIncompleteLocalReviewComment(
          text.slice(0, PREVIEW_CHARACTER_LIMIT).replace(/[\uD800-\uDBFF]$/, ""),
        )
      : text;

  function toggle() {
    const next = !expanded;
    if (sessionId !== null) rememberExpansion(key, next);
    if (optimisticKey !== undefined) rememberExpansion(optimisticKey, next);
    setExpanded(next);
  }

  return {
    contentRef: setContent,
    isCollapsed,
    canExpand: overflows || truncated,
    visibleText,
    toggle,
  };
}
