// The models /model's inline list offers, above the composer. Not a cmdk list: the message
// input keeps focus and drives the highlight, naming the row through aria-activedescendant.

import { CheckIcon } from "lucide-react";
import { useEffect, useRef } from "react";
import { MobileMenuGlassSurface } from "@/components/MobileMenuGlassSurface";
import { COMPOSER_MENU_SURFACE_CLASS } from "@/components/SlashCommandMenu";
import type { ModelArgumentRow } from "@/lib/modelArgument";
import { cn } from "@/lib/utils";

/** The id of row `index` in the list `listId`, for the input's aria-activedescendant. */
export function slashModelOptionId(listId: string, index: number): string {
  return `${listId}-option-${index}`;
}

const ROW_CLASS = "flex items-center gap-2 rounded-md px-2 py-1 text-ui text-foreground";
const ACTIVE_ROW_CLASS = "bg-muted dark:bg-muted/50";

export function SlashModelMenu({
  listId,
  rows,
  activeIndex,
  onChoose,
}: {
  listId: string;
  rows: readonly ModelArgumentRow[];
  activeIndex: number;
  onChoose: (row: ModelArgumentRow) => void;
}) {
  const listRef = useRef<HTMLDivElement>(null);
  // Keep the highlighted row in view as the arrows move past the visible window; a new
  // row set, or nothing highlighted, starts back at the top.
  useEffect(() => {
    const list = listRef.current;
    if (list === null) return;
    if (activeIndex < 0) {
      list.scrollTop = 0;
      return;
    }
    list.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: "nearest" });
  }, [activeIndex, rows]);
  return (
    <div
      data-testid="slash-model-menu"
      className={cn(COMPOSER_MENU_SURFACE_CLASS, "bottom-full mb-2 overflow-hidden")}
    >
      <MobileMenuGlassSurface />
      {/* How many choices match, for screen readers. */}
      <span role="status" className="sr-only">
        {rows.length === 1 ? "1 model matches" : `${rows.length} models match`}
      </span>
      <div
        ref={listRef}
        id={listId}
        role="listbox"
        aria-label="Choose a model for this session"
        className="max-h-[22rem] min-h-0 overflow-y-auto"
      >
        {rows.map((row, index) => (
          <div
            key={row.value}
            id={slashModelOptionId(listId, index)}
            role="option"
            aria-selected={index === activeIndex}
            data-testid={`slash-model-option-${row.value}`}
            className={cn(ROW_CLASS, "cursor-pointer", index === activeIndex && ACTIVE_ROW_CLASS)}
            // The input keeps focus while a row is clicked.
            onMouseDown={(event) => event.preventDefault()}
            onClick={() => onChoose(row)}
          >
            <span className="flex size-4 shrink-0 items-center justify-center">
              {row.checked && (
                <CheckIcon aria-label="Current" className="size-3.5 text-brand-accent" />
              )}
            </span>
            <span className="shrink-0">{row.label}</span>
            {row.detail && (
              <span className="truncate text-xs leading-4 text-muted-foreground">{row.detail}</span>
            )}
          </div>
        ))}
      </div>
      <div className="mt-1 flex flex-wrap items-center gap-x-3 border-t border-border px-2 pt-1.5 text-xs text-muted-foreground">
        <span>↑↓ choose</span>
        <span>↵ apply</span>
        <span>⇥ complete</span>
        <span>esc close</span>
      </div>
    </div>
  );
}
