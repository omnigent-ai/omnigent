// The tab strip over a preview with several parts: a workbook's sheets, a diagram's pages.

import type { KeyboardEvent } from "react";
import { cn } from "@/lib/utils";

/**
 * One tab per part, in a single row that scrolls sideways. Arrow keys move between tabs.
 *
 * :param label: Names the strip for assistive technology, e.g. ``"Sheets"``.
 * :param names: The tab labels, in order.
 * :param active: Index of the selected tab.
 * :param onChange: Called with the index of the tab the user picks.
 */
export function PreviewTabs({
  label,
  names,
  active,
  onChange,
}: {
  label: string;
  names: string[];
  active: number;
  onChange: (index: number) => void;
}) {
  const moveTab = (event: KeyboardEvent<HTMLDivElement>) => {
    const step = event.key === "ArrowRight" ? 1 : event.key === "ArrowLeft" ? -1 : 0;
    if (!step) return;
    event.preventDefault();
    const next = (active + step + names.length) % names.length;
    onChange(next);
    event.currentTarget.querySelectorAll<HTMLElement>('[role="tab"]')[next]?.focus();
  };

  return (
    <div
      role="tablist"
      aria-label={label}
      onKeyDown={moveTab}
      className="flex shrink-0 gap-1 overflow-x-auto border-b px-2 pt-1.5"
    >
      {names.map((name, index) => (
        <button
          // eslint-disable-next-line react/no-array-index-key
          key={index}
          type="button"
          role="tab"
          aria-selected={index === active}
          tabIndex={index === active ? 0 : -1}
          onClick={() => onChange(index)}
          className={cn(
            "shrink-0 rounded-t-md border border-b-0 px-3 py-1 text-sm",
            index === active
              ? "bg-background font-medium text-foreground"
              : "border-transparent text-muted-foreground hover:text-foreground",
          )}
        >
          {name}
        </button>
      ))}
    </div>
  );
}
