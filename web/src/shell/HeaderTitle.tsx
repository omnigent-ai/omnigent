import { useState, type ReactNode } from "react";
import { ALT_KEY, ARIA_MOD_KEY, MOD_KEY } from "@/components/KeyboardShortcut";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useRenameConversation } from "@/hooks/useConversations";
import { useRenameSessionHotkey } from "@/hooks/useRenameSessionHotkey";
import { cn } from "@/lib/utils";
import { InlineRenameInput } from "./InlineRenameInput";
import { startSidebarRename } from "./sidebarRename";

/**
 * The breadcrumb title as a click-to-rename control (desktop).
 *
 * Clicking the title swaps it for an inline input so the session can be renamed
 * straight from the header — no trip to the kebab menu. Enter commits, Escape
 * cancels, blur commits (matching the sidebar's inline rename). Desktop only
 * and only for owner-managed top-level sessions; mobile keeps the Rename item
 * in the header session menu, since the native shells hide the breadcrumb.
 * An `idle` control (the session family menu) replaces the click target; the
 * rename shortcut still opens the inline input.
 */
export function HeaderTitle({
  conversationId,
  title,
  idle,
}: {
  conversationId: string;
  title: string;
  idle?: ReactNode;
}) {
  const rename = useRenameConversation();
  const [editing, setEditing] = useState(false);
  // The shortcut prefers the session's sidebar row, where users rename several in a row.
  useRenameSessionHotkey(() => {
    if (!startSidebarRename(conversationId)) setEditing(true);
  }, !editing && !rename.isPending);

  if (!editing && idle) return idle;
  if (!editing) {
    return (
      <Tooltip>
        <TooltipTrigger asChild>
          <button
            type="button"
            data-testid="header-title"
            aria-keyshortcuts={`${ARIA_MOD_KEY}+Alt+R`}
            onClick={() => setEditing(true)}
            className="min-w-0 cursor-pointer truncate rounded text-left text-foreground hover:underline focus-visible:underline focus-visible:outline-none"
          >
            {title}
          </button>
        </TooltipTrigger>
        {/* Bottom placement: the header sits at top-0, so a top-side tooltip
            would clip above the viewport edge. */}
        <TooltipContent side="bottom" shortcut={[MOD_KEY, ALT_KEY, "R"]}>
          Rename
        </TooltipContent>
      </Tooltip>
    );
  }

  return (
    <InlineRenameInput
      initialValue={title}
      ariaLabel="Session name"
      testId="header-title-input"
      disabled={rename.isPending}
      onCommit={(next) => {
        const trimmed = next.trim();
        if (trimmed && trimmed !== title) {
          rename.mutate({ id: conversationId, title: trimmed });
        }
        setEditing(false);
      }}
      onCancel={() => setEditing(false)}
      className={cn(
        // Sit flush with the static title: no vertical padding or box border,
        // just a subtle focus ring so edit mode doesn't change the title's
        // height or shift the breadcrumb.
        "min-w-0 w-56 max-w-full truncate rounded-sm bg-transparent px-1 -mx-1 py-0",
        "text-foreground outline-none focus-visible:ring-1 focus-visible:ring-ring/60",
      )}
    />
  );
}
