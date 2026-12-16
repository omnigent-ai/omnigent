import { useEffect, useState, useSyncExternalStore } from "react";
import type { AnyBlock } from "@/lib/blocks";
import { authenticatedFetch } from "@/lib/identity";

const preference = "omnigent:prompt-suggestions";

function readEnabled() {
  try {
    return localStorage.getItem(preference) !== "off";
  } catch {
    return true;
  }
}

let enabled = readEnabled();
function subscribe(onChange: () => void) {
  const sync = () => {
    enabled = readEnabled();
    onChange();
  };
  window.addEventListener("storage", sync);
  window.addEventListener(preference, onChange);
  return () => {
    window.removeEventListener("storage", sync);
    window.removeEventListener(preference, onChange);
  };
}
export function useSuggestionsEnabled() {
  return useSyncExternalStore(subscribe, () => enabled);
}

export function setSuggestionsEnabled(next: boolean) {
  enabled = next;
  try {
    localStorage.setItem(preference, next ? "on" : "off");
  } catch {
    /* This tab only. */
  }
  window.dispatchEvent(new Event(preference));
}

export function latestReply(blocks: readonly AnyBlock[]): string | null {
  for (let i = blocks.length - 1; i >= 0; i--) {
    const block = blocks[i]!;
    if (block.ctx.depth > 0) continue;
    if (block.type === "response_end" && block.status === "completed") continue;
    if (
      block.type !== "text_done" ||
      block.interrupted ||
      block.previewInterrupted ||
      block.phase === "commentary" ||
      block.phase === "partial_answer"
    )
      return null;
    return block.ctx.itemId;
  }
  return null;
}

const dismissed = new Set<string>();

export function usePromptSuggestion(session: string | null, reply: string | null) {
  const active = useSuggestionsEnabled();
  const key = active && session && reply ? JSON.stringify([session, reply]) : null;
  const [offer, setOffer] = useState<{ key: string; text: string } | null>(null);

  useEffect(() => {
    setOffer(null);
    if (!key || !session || !reply || dismissed.has(key)) return;
    const controller = new AbortController();
    const fetchHint = async () => {
      try {
        const res = await authenticatedFetch(
          `/v1/sessions/${encodeURIComponent(session)}/ui/prompt-suggestion`,
          {
            method: "POST",
            retryRateLimited: true,
            replaces: `session:${session}:prompt-suggestion`,
            signal: controller.signal,
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ reply_id: reply }),
          },
        );
        if (!res.ok) return;
        const body: unknown = await res.json();
        if (
          !controller.signal.aborted &&
          body &&
          typeof body === "object" &&
          "text" in body &&
          typeof body.text === "string" &&
          body.text
        ) {
          setOffer({ key, text: body.text });
        }
      } catch {
        /* Optional hint. Offline, cancelled and old servers need no error UI. */
      }
    };
    // Let queued sends, native idle transitions and restored drafts settle first.
    // A minimized desktop window may still be hidden when the delay expires.
    const fetchWhenVisible = () => {
      if (document.hidden) {
        document.addEventListener("visibilitychange", fetchWhenVisible);
        return;
      }
      document.removeEventListener("visibilitychange", fetchWhenVisible);
      void fetchHint();
    };
    const timer = window.setTimeout(fetchWhenVisible, 650);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", fetchWhenVisible);
      controller.abort();
    };
  }, [key, session, reply]);

  return {
    text: key && key === offer?.key && !dismissed.has(key) ? offer.text : null,
    dismiss: () => {
      if (!key) return;
      dismissed.add(key);
      if (dismissed.size > 128) dismissed.delete(dismissed.values().next().value!);
      setOffer(null);
    },
  };
}
