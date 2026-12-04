import { useCallback, useEffect, useState } from "react";
import { copyRichText, copyText, type RichTextPayload } from "@/lib/clipboard";

export type CopyLinkStatus = "idle" | "copied" | "failed";

/**
 * Copies a link, or a rich-text payload whose `html` links it; "copied" lasts 2 seconds,
 * "failed" stays until `reset` or the next copy.
 */
export function useCopyLink() {
  const [status, setStatus] = useState<CopyLinkStatus>("idle");

  useEffect(() => {
    if (status !== "copied") return;
    const id = setTimeout(() => setStatus("idle"), 2000);
    return () => clearTimeout(id);
  }, [status]);

  const copy = useCallback(async (payload: string | RichTextPayload) => {
    try {
      await (typeof payload === "string" ? copyText(payload) : copyRichText(payload));
      setStatus("copied");
    } catch (error) {
      console.warn("Failed to copy link", error);
      setStatus("failed");
    }
  }, []);

  const reset = useCallback(() => setStatus("idle"), []);
  return { status, copy, reset };
}
